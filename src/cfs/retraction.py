"""Complete box-side unloading and the separate explicit-source diagnostic."""

from math import isfinite

from .firmware import BASELINE_VERSION
from .native import FrameError, build_request


class Retraction:
    def __init__(self, box):
        self.box = box

    def _calls(self, addresses, *, unknown_source=None, check_source_hint=True):
        # Keep every sampled device generation, including earlier addresses in
        # an inferred-source scan, through all subsequent cooperative effects.
        if unknown_source is None:
            guards = [self.box.host_guard()]
            guards.extend(self.box.host_guard(address) for address in addresses)
        else:
            guards = [self.box.mechanics_guard(*addresses, unknown_source=unknown_source,
                                              check_source_hint=check_source_hint)]

        def call(function, *args, **kwargs):
            for guard in guards:
                guard()
            result = function(*args, **kwargs)
            for guard in guards:
                guard()
            return result
        return call

    def _unresolved_source_addresses(self):
        return [address for address in range(1, 5)
                if self.box.box_state.get_Tn_data(address, "state") == "connect"]

    def _verify_returned_early_sources(self):
        box = self.box
        if (getattr(box.lifecycle, "passive", None) is not False
                or not box.device_versions.has_unresolved_early_source()
                or not box.has_actual_head_sensor()):
            return
        addresses = box.device_versions.confirmed_early_source_addresses()
        if not addresses:
            return
        call = self._calls(addresses, unknown_source=False, check_source_hint=False)

        def sample(call, address, command, data=b"", width=1, index=0):
            # Clearance cannot dispatch the fault or slot-event effects of a normal read.
            request = build_request(address, command, data, timeout=2)
            try:
                frame = call(box.native.exchange, request, retries_en=False,
                             retry_errors=False, check_context=lambda: call(lambda: None))
            except (FrameError, OSError):
                return None
            if frame is not None and frame.status == 0 and len(frame.data) == width:
                return frame.data[index]

        for address in addresses:
            self.path_cleared(call, address, sample=sample)

    def _send(self, call, address, command, data=b""):
        return call(self.box.send_native, build_request(address, command, data))

    def _idle(self, call, address):
        return self._send(call, address, "SET_BOX_MODE", b"\x00\x01")

    def _retract(self, call, address, slot, trigger, report_error=True):
        return call(self.box.communication_retrude_process, address, slot,
                    trigger, report_err=report_error)

    def _sample(self, call, address, command, data=b"", width=1, index=0):
        previous = self.box.last_replies.get(address)
        request = build_request(address, command, data)
        result = call(self.box.send_native, request)
        frame = self._normal_reply(address, request.command, width, previous, result)
        return None if frame is None else frame.data[index]

    def _normal_reply(self, address, command, width, previous, result):
        frame = self.box.last_replies.get(address)
        # Sensor events, timeouts and retained cache values cannot identify an
        # unknown source or select a buffer-relief operation.
        if (result is not True or frame is None or frame is previous
                or frame.command != command
                or frame.status != 0 or len(frame.data) != width):
            return None
        return frame

    def _masks(self, call, address):
        connections = self._sample(call, address, "GET_FILAMENT_SENSOR_STATE", b"\x01")
        material = self._sample(call, address, "GET_FILAMENT_SENSOR_STATE", b"\x00")
        if connections is None or material is None:
            return None
        return connections, material

    def _error(self, call, key, address=None, slot=None, report_error=True):
        if report_error:
            facts = {}
            if address is not None:
                facts["address"] = address
                facts["request_address"] = address
            if slot is not None:
                facts["slot"] = slot
            call(self.box.lifecycle.report_error, key, facts)
        return False

    def _remember_address(self, address, report_error):
        if report_error:
            self.box.error_tnn["addr"] = address
        return False

    def _wait(self, call, address):
        return (call(self.box.wait_box_preloading, addr=address)
                or self.box.is_use_ending_material)

    def _e_move(self, call, command):
        for script in ("G91", command, "G90"):
            call(self.box.gcode.run_script_from_command, script)

    def _finish(self, call, report_error):
        box = self.box
        box.last_cmd_tmp = box.last_cmd
        call(box.update_filament_pos, box.last_cmd, None)
        box.last_cmd = None
        # This is the original bookkeeping order. A present head still fails
        # after clearing last_cmd; that field is not physical unloading proof.
        if call(box.get_filament_sensor_detect):
            return self._error(call, "key_retrude_err4", report_error=report_error)
        return True

    def box_retrude_material(self, report_error=True):
        box = self.box
        if box.last_cmd is None or box._source_from_restore:
            self._verify_returned_early_sources()
        if box.last_cmd is not None:
            content = box.box_state.get_Tnn_content(box.last_cmd)
            call = self._calls([content["addr"]], unknown_source=False)
            return self._known(call, content, report_error)
        addresses = self._unresolved_source_addresses()
        call = self._calls(addresses, unknown_source=True)
        if call(box.get_filament_sensor_detect):
            return self._unknown_head(call, addresses, report_error)
        for address in addresses:
            masks = self._masks(call, address)
            if masks is None:
                return False
            connections, material = masks
            for slot in "ABCD":
                if not connections & material & (1 << "ABCD".index(slot)):
                    continue
                if not self._wait(call, address):
                    # This branch stores the address even with reporting off.
                    return self._remember_address(address, True)
                if self._idle(call, address) is False:
                    return self._remember_address(address, True)
                if self._retract(call, address, slot, "MATERIAL", report_error) is False:
                    return self._remember_address(address, report_error)
        return True

    def _unknown_head(self, call, addresses, report_error):
        box, cfg = self.box, self.box.boxcfg
        heater = call(box.toolhead.extruder.get_heater)
        if heater.can_extrude is not True:
            call(box.gcode.run_script_from_command, "M109 S%.2f" % cfg.Tn_extrude_temp)
        for address in addresses:
            masks = self._masks(call, address)
            if masks is None:
                return False
            connections, material = masks
            if not connections:
                continue
            if not self._wait(call, address):
                return False
            if self._idle(call, address) is False:
                return False
            result = self._retract(call, address, "0", "BUFFER", report_error)
            if result is False:
                if call(box.get_filament_sensor_detect):
                    self._error(call, "key_retrude_err3", report_error=report_error)
                    return self._remember_address(address, report_error)
                self._idle(call, address)
                for slot in "ABCD":
                    bit = 1 << "ABCD".index(slot)
                    if connections & material & bit:
                        result = self._retract(call, address, slot, "MATERIAL", report_error)
                        if result is False:
                            return self._remember_address(address, report_error)
                    elif connections & bit and not material & bit:
                        self._error(call, "key_material_err", address, slot, report_error)
                        self._remember_address(address, report_error)
                        return result
                # Continue scanning after cleanup. The final head observation,
                # not the earlier shared BUFFER result, selects the tail.
                continue
            heater = call(box.toolhead.extruder.get_heater)
            if heater.can_extrude is not True:
                call(box.quickly_wait_heating, cfg.Tn_extrude_temp)
            for slot in "ABCD":
                if not connections & material & (1 << "ABCD".index(slot)):
                    continue
                call(box.Tn_Extrude, -20, cfg.Tn_retrude_velocity, cfg.Tn_extrude_temp)
                self._e_move(call, "G1 E-30 F2400")
                if self._retract(call, address, slot, "MATERIAL", report_error) is False:
                    return self._remember_address(address, report_error)
                return True
        if call(box.get_filament_sensor_detect):
            return self._error(call, "key_sensor_err", report_error=report_error)
        return self._finish(call, report_error)

    def _known(self, call, content, report_error):
        box = self.box
        address, slot = content["addr"], content["num"]
        if getattr(box.lifecycle, "passive", None) is False:
            profile = box.device_versions.profile(address)
            if profile is not None and profile.version == BASELINE_VERSION:
                return self._known_baseline(call, address, slot, report_error)
        trial = getattr(box, "material_trial", None)
        printing = getattr(box, "print_trial", None)
        if (printing is not None and printing.active
                and printing.owns_phase("UNLOAD", "BOX_RETRUDE_MATERIAL")):
            trial = printing
        coordinated = (trial is not None and trial.owns_phase("UNLOAD", "BOX_RETRUDE_MATERIAL")
                       and not trial._unknown_source)
        if not self._wait(call, address):
            return False
        if self._idle(call, address) is False:
            return False
        velocity, unused_percent = call(box.get_flush_velocity, box.last_cmd, box.last_cmd, withdrawal=True)
        unused_old, unused_new, temperature = call(box.get_flush_temp, box.last_cmd, box.last_cmd)
        if call(box.get_filament_sensor_detect):
            buffered = self._retract(call, address, slot, "BUFFER", report_error)
            # Ordinary callers retain the ignored assist result; the owned
            # coordinated trial stops before submitting another head move.
            assisted = call(box.Tn_Extrude, -20, velocity, temperature)
            if coordinated and assisted is False:
                trial.cancel()
                raise RuntimeError("owned coordinated unload did not complete its blocking head assist")
            if buffered is False:
                if call(box.get_filament_sensor_detect):
                    return self._error(call, "key_retrude_err3", report_error=report_error)
                if self._idle(call, address) is False:
                    return False
            if coordinated:
                call(trial._bounded_profile, True)
            self._e_move(call, "G0 E-30 F600" if coordinated else "G0 E-30 F2400")
            if coordinated:
                # Submit the finite three-second tail without waiting for it;
                # the synchronous native call must not rely on a flush timer.
                call(box.toolhead.flush_step_generation)
        result = self._retract(call, address, slot, "MATERIAL", False)
        if result is not False:
            if coordinated:
                call(box.gcode.run_script_from_command, "M400")
            return self._finish(call, report_error)
        if coordinated:
            trial.cancel()
            raise RuntimeError("owned coordinated unload did not complete MATERIAL")
        if not report_error:
            return False

        self._idle(call, address)
        buffer = self._sample(call, address, "GET_BUFFER_STATE")
        if buffer is None:
            return False
        if buffer != 1:
            call(box.communication_extrude_process, address, slot, stage=0)
            call(box.gcode.run_script_from_command, "G91\n G0 E5 F60\n G90")
            call(box.communication_extrude_process, address, slot, stage=6)
            if self._sample(call, address, "GET_BUFFER_STATE") is None:
                return False
        call(box.make_material_loose)
        if self._idle(call, address) is False:
            return False
        if call(box.get_filament_sensor_detect):
            for unused in range(3):
                result = self._retract(call, address, slot, "BUFFER")
                if result is False:
                    if box.error == "state_err":
                        return False
                    if call(box.get_filament_sensor_detect):
                        return self._error(call, "key_retrude_err3")
                    if self._idle(call, address) is False:
                        return False
                    break
                if not call(box.get_filament_sensor_detect):
                    break
                if call(box.Tn_Extrude, box.boxcfg.Tn_retrude, velocity, temperature) is False:
                    call(box.box_state.clear_e_err)
                    return False
        self._e_move(call, "G0 E-10 F60")
        if self._retract(call, address, slot, "MATERIAL") is False:
            return False
        return self._finish(call, report_error)

    def _known_baseline(self, call, address, slot, report_error):
        """Return the loaded first-generation filament and verify it cleared."""
        box = self.box
        source = box.last_cmd

        def acknowledged(command, action, *args):
            previous = box.last_replies.get(address)
            result = action(call, address, *args)
            return self._normal_reply(address, command, 0, previous, result) is not None

        if not self._wait(call, address) or not acknowledged(0x04, self._idle):
            return False
        if call(box.get_filament_sensor_detect):
            submit = getattr(box.toolhead, "flush_step_generation", None)
            if not callable(submit):
                raise RuntimeError("coordinated withdrawal needs Klipper step submission")
            if not acknowledged(0x11, self._retract, slot, "BUFFER", report_error):
                return self._error(call, "key_retrude_err3", report_error=report_error)
            temperature = call(box.get_flush_temp, source, source)[2]
            extrusion, speed = self._withdraw_scales(call)
            if call(box.Tn_Extrude, -20 / extrusion, [360 / speed], temperature) is not True:
                return False
            actual_heater = call(box.toolhead.extruder.get_heater)
            if actual_heater.can_extrude is not True:
                raise RuntimeError("coordinated withdrawal needs a hot extruder")
            extrusion, speed = self._withdraw_scales(call)
            self._e_move(call, "G0 E%.2f F%.2f" % (-30 / extrusion, 600 / speed))
            # Submit the short head move before waiting for the CFS motor.
            call(submit)
        if not acknowledged(0x11, self._retract, slot, "MATERIAL", report_error):
            return False
        call(box.gcode.run_script_from_command, "M400")
        if not self.path_cleared(call, address) or source != box.last_cmd:
            return self._error(call, "key_retrude_err4", report_error=report_error)
        box.last_cmd_tmp = source
        call(box.update_filament_pos, source, None)
        box.last_cmd = None
        return True

    def path_cleared(self, call, address, *, sample=None):
        """Require fresh idle, connection, buffer and head observations."""
        box = self.box
        profile = box.device_versions.require_supported(address)
        if sample is None:
            sample = self._sample
        mode = sample(call, address, "GET_BOX_STATE", width=profile.state_data_length, index=3)
        connections = sample(call, address, "GET_FILAMENT_SENSOR_STATE", b"\x01")
        buffer = sample(call, address, "GET_BUFFER_STATE")
        cleared = (mode == 0 and connections == 0 and buffer == 2
                   and call(box.get_filament_sensor_detect) is False)
        if cleared and box.has_actual_head_sensor():
            box.device_versions.clear_verified_early_source(address)
        return cleared

    def _withdraw_scales(self, call):
        box = self.box
        status = call(box.gcode_move.get_status, call(box._reactor.monotonic))
        scales = status["extrude_factor"], status["speed_factor"]
        if not all(type(value) in (int, float) and isfinite(value) and value > 0 for value in scales):
            raise ValueError("coordinated withdrawal needs valid extrusion and speed factors")
        return scales

    def retrude_material_with_tnn(self, tnn=None):
        """Run the distinct diagnostic route, retaining its ignored returns.

        Its normal tail clears source bookkeeping even after a false sender
        result. This is command compatibility, never evidence of a clear path.
        """
        box, cfg = self.box, self.box.boxcfg
        content = box.box_state.get_Tnn_content(tnn) if tnn is not None else None
        source = box.box_state.Tnn_content.get(box.last_cmd)
        if source is None or box._source_from_restore:
            self._verify_returned_early_sources()
        if content is not None:
            addresses = [content["addr"]]
            if source is not None:
                addresses.append(source["addr"])
        else:
            addresses = self._unresolved_source_addresses()
        call = self._calls(addresses, unknown_source=source is None or content is None)
        call(box.motion.go_to_extrude_pos)
        if call(box.get_filament_sensor_detect):
            call(box.Tn_Extrude, cfg.Tn_retrude, cfg.Tn_retrude_velocity, cfg.Tn_extrude_temp)
            self._e_move(call, "G0 E-15 F120")
        if tnn is None:
            for address in addresses:
                self._idle(call, address)
                self._retract(call, address, "0", "MATERIAL")
        else:
            content = call(box.box_state.get_Tnn_content, tnn)
            address = content["addr"]
            self._idle(call, address)
            self._send(call, address, "CTRL_CONNECTION_MOTOR_ACTION", b"\x00")
            self._retract(call, address, content["num"], "MATERIAL")
        box.last_cmd_tmp = box.last_cmd
        box.last_cmd = None
