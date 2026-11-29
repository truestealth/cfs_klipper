"""Own Klipper scheduling while borrowing the stock CFS transport and objects."""

import importlib
import logging
import os

from .errors import ErrorHandler, format_error
from .native import FrameError, StaleReplyError, WirePayloadError, build_request
from .operations import OperationCancelled
from .protocol import EarlyStateReplyError


class LifecycleStopped(RuntimeError):
    """A cooperative callback no longer belongs to the current lifecycle."""


class MechanicalAdmissionError(RuntimeError):
    """The live CFS context cannot safely own a mechanical action."""


class Lifecycle:
    def __init__(self, box, printer, families=None, address_table=None,
                 port_exists=os.path.exists, current_dispatch=None,
                 startup_refresh=None, move_head=None, stage6=None, passive=False):
        self.box, self.printer = box, printer
        self.passive = passive
        self.families, self.address_table = families, address_table
        self.port_exists, self.current_dispatch = port_exists, current_dispatch
        self.startup_refresh = startup_refresh if startup_refresh is not None else box.startup_refresh
        self.move_head = move_head if move_head is not None else box.loading.move_head
        self.stage6 = stage6 if stage6 is not None else box.loading.stage6
        self.reactor = printer.get_reactor()
        self.running = self.registered = False
        self.is_shutdown = True
        self._generation = 0
        self._timer = None
        self._print_trial_timer = None
        self._callbacks = set()
        self._initial_wait_done = False
        self.address = 0
        self.counters = [5] * 4
        self._versions = None
        self._initialized = {}
        self.last_error = None

    def register(self):
        """Register functional base commands before macro rename_existing runs."""
        if self.registered:
            return
        box = self.box
        box.gcode = self.printer.lookup_object("gcode")
        box.register_data_commands(box.gcode, self.printer.lookup_object("webhooks"))
        box.register_native_commands(box.gcode)
        box.register_host_commands(self.printer)
        box.gcode.register_command("BOX_CREATE_CONNECT", box.cmd_create_connect)
        box.gcode.register_command("DO_AFTER_PAUSE", box.cmd_do_after_pause)
        box.gcode.register_command("CFS_PRINT_START_GUARD", box.cmd_print_start_guard)
        if self.passive:
            box.gcode.register_command("CFS_OBSERVE_EARLY", box.cmd_observe_early)
            box.gcode.register_command("CFS_TEST_PRELOAD", box.cmd_test_preload)
            box.gcode.register_command("CFS_TEST_LOAD", lambda gcmd: box.cmd_test_material(gcmd, "LOAD"))
            box.gcode.register_command("CFS_TEST_UNLOAD", lambda gcmd: box.cmd_test_material(gcmd, "UNLOAD"))
            box.gcode.register_command("CFS_TEST_TOOL_CHANGE", box.cmd_test_tool_change)
            box.gcode.register_command("CFS_TEST_PRINT_ARM", box.cmd_test_print_arm)
            box.gcode.register_command("CFS_TEST_PRINT_CONTROL", box.cmd_test_print_control)
            box.gcode.register_command("CFS_TEST_PRINT_DISARM", box.cmd_test_print_disarm)
        self.printer.register_event_handler("klippy:ready", self.ready)
        self.printer.register_event_handler("klippy:shutdown", self.shutdown)
        self.printer.register_event_handler("box:extrude_process_stage7", self.head_event)
        self.registered = True

    def ready(self):
        if self.running:
            return
        generation = self._generation
        try:
            box = self.box
            # Resolve dependencies before starting any extension-owned work.
            for name in ("toolhead", "gcode_move", "print_stats", "virtual_sdcard"):
                setattr(box, name, self.printer.lookup_object(name))
            self.head_sensor = None
            if box.boxcfg.filament_sensor is not None:
                self.head_sensor = self.printer.lookup_object(
                    "filament_switch_sensor " + box.boxcfg.filament_sensor)
            if self.address_table is None:
                self.address_table = importlib.import_module(
                    "extras.auto_addr_wrapper").addr_manager_table_mb
            if len(self.address_table) != 4:
                raise ValueError("the retained address table must contain four CFS entries")
            if self.current_dispatch is None:
                self.current_dispatch = importlib.import_module("greenlet").getcurrent
            if not callable(self.current_dispatch):
                raise ValueError("the Klipper dispatch reader must be callable")
            self.errors = ErrorHandler(box, box.gcode, self.reactor, box.print_stats,
                                       box.virtual_sdcard, self.current_dispatch)
            box.bind_native(self.printer, families=self.families, effect_handlers={
                "report_error": self.report_error,
                "record_error": self.record_error,
                "timeout_process": self.timeout_process,
                "state_events": self.observe_state_event,
                "schedule_tighten_up": self.schedule_tighten_up,
                "run_gcode": self.run_gcode,
            })
            if self._versions is not None:
                # Keep replacement fingerprints/family revocations across ready cycles.
                box.device_versions = self._versions
            self._versions = box.device_versions
            # No is_connected projection: presence comes from the address table.
            self.serial_port = box.native.native.serial_port
            self._generation += 1
            generation = self._generation
            self.is_shutdown = False
            self.running = True
            box.cut_sensor.activate()
            self.address, self.counters = 0, [5] * 4
            self._initialized.clear()
            self._initial_wait_done = False
            if self.passive:
                logging.info("CFS admission ready: identity and telemetry only; host actions blocked")
            else:
                box.printing.bind_start_checkpoint()
                box.recovery.bind_resume()
                logging.info("CFS ready: normal Box commands enabled")
            self.printer.send_event("box:ready")
            self.check(generation)
            self._timer = self.reactor.register_timer(
                lambda eventtime: self._heartbeat(eventtime, generation), self.reactor.monotonic())
        except Exception:
            if generation == self._generation:
                self.shutdown()
            raise

    def check(self, generation=None):
        if (not self.running or self.is_shutdown or self.printer.is_shutdown()
                or (generation is not None and generation != self._generation)):
            raise LifecycleStopped("CFS lifecycle stopped or changed")

    def shutdown(self):
        trial = getattr(self.box, "print_trial", None)
        if trial is not None:
            trial.cancel()
        self.running, self.is_shutdown = False, True
        self.box.recovery.unbind_resume()
        self.box.printing.unbind_start_checkpoint()
        self.box.resume.shutdown()
        # These describe extension-owned work, which cannot survive shutdown.
        # Error/source hints remain available for explicit recovery after ready.
        self.box.inside_auto_refill = False
        self.box.inside_extrusion_all_materials = False
        if self.box.cut_sensor is not None:
            self.box.cut_sensor.invalidate()
        self._generation += 1
        if self._timer is not None:
            self.reactor.unregister_timer(self._timer)
            self._timer = None
        if self._print_trial_timer is not None:
            self.reactor.unregister_timer(self._print_trial_timer)
            self._print_trial_timer = None
        for timer in tuple(self._callbacks):
            self.reactor.unregister_timer(timer)
        self._callbacks.clear()
        self._initialized.clear()
        self._versions = self.box.device_versions
        for address in range(1, 5):
            if self.box.box_state.get_Tn_data(address, "state") == "connect":
                self.box.box_state.modify_Tn_data(address, "disconnect", "state")
        self.box.box_state.modify_Tn_data(0, "disconnect", uppart="state")
        self.box.unbind_native()

    def watch_print_trial(self):
        """Revoke one job on expiry/termination without issuing cleanup motion."""
        self.check()
        if self._print_trial_timer is not None:
            return
        generation = self._generation

        def poll(eventtime):
            if not self.running or generation != self._generation:
                if self._print_trial_timer is not None:
                    self.reactor.unregister_timer(self._print_trial_timer)
                self._print_trial_timer = None
                return self.reactor.NEVER
            if not self.box.print_trial.poll():
                self.box._pause_trial_file()
                if self._print_trial_timer is not None:
                    self.reactor.unregister_timer(self._print_trial_timer)
                self._print_trial_timer = None
                return self.reactor.NEVER
            return eventtime + 1.0

        self._print_trial_timer = self.reactor.register_timer(poll, self.reactor.monotonic() + 1.0)

    def schedule(self, callback):
        """Schedule removable own work, never a borrowed native timer."""
        self.check()
        generation = self._generation
        trial = getattr(self.box, "print_trial", None)
        scope = trial.capture() if trial is not None else None
        print_token = trial._token if scope is not None else None
        holder = []

        def run(eventtime):
            timer = holder[0]
            if timer in self._callbacks:
                self._callbacks.discard(timer)
                self.reactor.unregister_timer(timer)
            if self.running and generation == self._generation:
                if scope is None:
                    callback(eventtime)
                else:
                    try:
                        with scope():
                            callback(eventtime)
                    except (RuntimeError, ValueError):
                        if trial._token is None or trial._token is print_token:
                            self.box._pause_trial_file()
                        logging.exception("CFS print callback stopped")
            return self.reactor.NEVER

        timer = self.reactor.register_timer(run, self.reactor.monotonic())
        holder.append(timer)
        self._callbacks.add(timer)

    def online(self, address):
        return self.address_table[address - 1].online == 1

    def head_present(self):
        """Preserve the stock no-sensor True fallback without claiming a reading."""
        if self.head_sensor is None:
            return True
        return self.head_sensor.runout_helper.filament_present == 1

    def _request(self, address, command, data=b""):
        self.check()
        self.box.print_state = self.box.print_stats.state
        return self.box.send_native(build_request(address, command, data))

    def _poll_state(self, address):
        versions = self.box.device_versions
        if not (self.passive and versions.observation_only(address)):
            return self._request(address, "GET_BOX_STATE")
        guard = self._report_guard(operation=False)
        device = versions.generation(address)
        try:
            return self._request(address, "GET_BOX_STATE")
        except (EarlyStateReplyError, FrameError, StaleReplyError) as error:
            guard()
            if isinstance(error, StaleReplyError) and not (
                    self.box.box_state.get_Tn_data(address, "state") == "disconnect"
                    and versions.get(address) is None and versions.generation(address) != device
                    and not self.online(address) and self.port_exists(self.serial_port)):
                raise
            logging.info("CFS rejected early poll addr=%d: %s", address, error)
            return None

    def disconnect(self, address):
        self._initialized.pop(address, None)
        self.box.box_state.modify_Tn_data(address, "disconnect", "state")
        self.box.invalidate_device(address)
        self.counters[address - 1] = 5

    def guard_device(self, address):
        """Stop a request if its previously connected address disappeared."""
        if (self.box.box_state.get_Tn_data(address, "state") == "connect"
                and (not self.online(address) or not self.port_exists(self.serial_port))):
            self.disconnect(address)

    def get_connect_state(self):
        """Initialize new devices and return fresh ordinary early polls from this scan."""
        guard = self._report_guard(operation=False)
        guard()
        early_polls = {}
        for address in range(1, 5):
            guard()
            state = self.box.box_state.get_Tn_data(address, "state")
            early = self.box.device_versions.observation_only(address)
            if not self.online(address) or not self.port_exists(self.serial_port):
                if state == "connect" or early:
                    self.disconnect(address)
                continue
            if (early and not self.passive and self._initialized.get(address)
                    == self.box.device_versions.generation(address)):
                # The address owner may republish connect while its MCU stays online.
                self.box.box_state.modify_Tn_data(address, "disconnect", "state")
                continue
            if state not in ("None", "disconnect"):
                # A newly confirmed family/version needs startup even when
                # the address was already present. Unknown profiles stay gated.
                if (state != "connect" or self._initialized.get(address)
                        == self.box.device_versions.generation(address)):
                    continue
            self.box.box_state.modify_Tn_data(address, "connect", "state")
            self.counters[address - 1] = 5
            # Deliberately identify first: 0A decoding needs this device's layout.
            self.box.invalidate_device(address)
            try:
                self._request(address, "GET_VERSION_SN")
            except (WirePayloadError, FrameError) as error:
                logging.info("CFS rejected identity addr=%d: %s", address, error)
            guard()
            if self.box.device_versions.get(address) is None:
                if self.box.box_state.get_Tn_data(address, "state") != "disconnect":
                    self.disconnect(address)
                continue
            if self.box.device_versions.profile(address) is None:
                if self.box.device_versions.observation_only(address):
                    if self.passive:
                        device = self.box.device_versions.generation(address)
                        result = self._poll_state(address)
                        guard()
                        if device != self.box.device_versions.generation(address):
                            continue
                        frame = self.box.last_replies.get(address)
                        if result is True and frame is not None and frame.status == 0:
                            early_polls[address] = device
                    else:
                        self.box.box_state.modify_Tn_data(address, "disconnect", "state")
                self._initialized[address] = self.box.device_versions.generation(address)
                continue
            first = self._request(address, "GET_BOX_STATE")
            guard()
            mode = self.box.box_state.get_box_mode(address)
            if first is None or mode not in ("0", "1", "2", "3", "4", "5"):
                self._request(address, "GET_BOX_STATE")
                generation = self.box.device_versions.generation(address)
                self.reactor.pause(self.reactor.monotonic() + 0.5)
                guard()
                if generation != self.box.device_versions.generation(address):
                    raise LifecycleStopped("CFS changed while reading its mode")
                mode = self.box.box_state.get_box_mode(address)
            # Reported mode encoding differs from SET_BOX_MODE's action byte.
            if not self.passive and mode != "1":
                self._request(address, "SET_BOX_MODE", b"\x00\x01")
                guard()
            if self.passive:
                logging.info("CFS skipped automatic mode/preload setup addr=%d mode=%s reason=passive admission",
                             address, mode)
            self.preloading_permission(address)
            guard()
            if not self.passive and self.box.preloading_poweron and self.head_present() is False:
                if not callable(self.startup_refresh):
                    raise RuntimeError("CFS power-on preload/refresh is not implemented")
                device = self.box.device_versions.generation(address)
                self.startup_refresh(address)
                guard()
                if device != self.box.device_versions.generation(address):
                    raise LifecycleStopped("CFS changed during power-on refresh")
            elif self.passive or state == "None":
                # Admission refreshes live labels from a fresh presence mask
                # even when the retained address owner already wrote connect.
                result = self._request(address, "GET_FILAMENT_SENSOR_STATE", b"\x00")
                guard()
                frame = self.box.last_replies.get(address)
                if result is True and frame is not None and frame.status == 0:
                    mask = self.box.box_state.get_Tn_inner_data(
                        address, "filament_sensor", subpart="material")
                    self.box.box_state.sync_tn_data("T%d" % address, mask)
                    self.box._schedule_groups(build_request(address, "GET_RFID", b"\x0f"))
            if (self.box.device_versions.profile(address) is not None
                    and self.box.box_state.get_Tn_data(address, "state") == "connect"):
                # This records a completed host startup attempt, not motion.
                self._initialized[address] = self.box.device_versions.generation(address)
        return early_polls

    def preloading_permission(self, address):
        if self.passive:
            return None
        state = self.box.print_stats.state
        if state in ("printing", "pause"):
            return None
        action = 1 if self.box.preloading_en else 0
        return self._request(address, "SET_PRE_LOADING", bytes((15, action)))

    def aggregate_state(self):
        state = self.box.box_state.Tn_data
        connected = any(state["T%d" % address]["state"] == "connect" for address in range(1, 5))
        if not connected:
            was_connected = state["state"] == "connect"
            state["state"] = "disconnect"
            if (not self.passive and (was_connected or not any(
                    self.box.device_versions.observation_only(address) for address in range(1, 5)))):
                self.box.set_head_runout_enabled(1)
        elif state["state"] in ("None", "disconnect"):
            state["state"] = "connect"
            if not self.passive:
                self.box.set_head_runout_enabled(1 - state.get("enable", 1))

    def _heartbeat(self, eventtime, generation=None):
        generation = self._generation if generation is None else generation
        try:
            self.check(generation)
            if not self._initial_wait_done:
                for _ in range(0 if self.passive else 10):
                    if self.box.preloading_poweron is not None:
                        break
                    self.reactor.pause(self.reactor.monotonic() + 0.5)
                    self.check(generation)
                self._initial_wait_done = True
            early_polls = self.get_connect_state()
            self.check(generation)
            self.address = self.address % 4 + 1
            address = self.address
            device = self.box.device_versions.generation(address)
            if (self.box.box_state.get_Tn_data(address, "state") == "connect"
                    and self.box.heart_process_enable[address - 1]
                    and early_polls.get(address) != device
                    and (self.box.device_versions.profile(address) is not None
                         or self.passive and self.box.device_versions.observation_only(address))):
                result = self._poll_state(address)
                self.check(generation)
                if device == self.box.device_versions.generation(address):
                    self.counters[address - 1] = self.counters[address - 1] - 1 if result is None else 5
                    if self.counters[address - 1] <= 0:
                        if self.box.device_versions.observation_only(address):
                            self.disconnect(address)
                        else:
                            self.timeout_process(address)
            self.aggregate_state()
            self.check(generation)
            return self.reactor.monotonic() + 1
        except (LifecycleStopped, OperationCancelled):
            return self.reactor.NEVER
        except Exception:
            # Match the recovered terminal exception path; no automatic restart.
            logging.exception("CFS heartbeat terminated")
            return self.reactor.NEVER

    def _report_guard(self, address=None, operation=True):
        generation, binding = self._generation, self.box._binding_generation
        device = self.box.device_versions.generation(address) if address else None
        serial = self.box.operations._serial
        active_operation = operation and self.box.operations.active
        trial = getattr(self.box, "print_trial", None)
        print_guard = trial.context_guard() if trial is not None else None

        def check():
            self.check(generation)
            if print_guard is not None:
                print_guard()
            if (binding != self.box._binding_generation or
                    (operation and serial != self.box.operations._serial) or
                    (address is not None and device != self.box.device_versions.generation(address))):
                raise LifecycleStopped("CFS context changed during a cooperative action")
            if active_operation:
                # Explicit result/error branches consume changed errors; a
                # different target or device cannot inherit the old action.
                self.box.operations._check(serial, check_error=False)
        return check

    def report_error(self, key, facts):
        self.box.print_state = self.box.print_stats.state
        if self.passive and not self._owns_print_dispatch():
            # Admission reports preserve recovery hints; they must not pause,
            # restore motion, or change temperatures as the full reporter can.
            guard = self._report_guard(facts.get("address"), operation=False)
            guard()
            message = format_error(key, facts)
            if self.last_error != message:
                logging.info("CFS suppressed error recovery actions addr=%s key=%s reason=passive admission",
                             facts.get("address"), key)
                self.box.gcode.respond_raw(message)
                guard()
                # Retained virtual SD treats box.last_err as a pause request.
                # Admission diagnostics must not activate that indirect path.
                self.last_error = message
            return
        self.errors.report_error(key, facts, check_context=self._report_guard(facts.get("address")))

    def observe_state_event(self, address, data):
        """Retain slot events separately from ordinary state observations."""
        self.check()
        self.box.slot_events[address] = {
            "data": bytes(data), "generation": self.box.device_versions.generation(address),
        }
        if not self.passive or self._owns_print_dispatch():
            self.box.events.process(address, data)
        else:
            logging.info("CFS ignored slot event actions: passive admission address=%d status=0x30 data=%s",
                         address, self.box.slot_events[address]["data"].hex())

    def record_error(self, reason, context):
        guard = self._report_guard(context.get("addr"))
        guard()
        if self.passive and not self._owns_print_dispatch():
            # Retain the source/reason without enabling a sensor from an
            # unsolicited runout report during the observation-only startup.
            context = dict(context, filament_sensor_enable=False)
        self.errors.record_error(reason, context)
        guard()

    def schedule_tighten_up(self):
        if not self.passive or self._owns_print_dispatch():
            self.box.runout.schedule_tighten_up()
        else:
            logging.info("CFS ignored tighten-up callback: passive admission")

    def run_gcode(self, script):
        guard = self._report_guard(operation=False)
        guard()
        if self.passive and not self._owns_print_dispatch():
            logging.info("CFS ignored automatic G-code: passive admission script=%r", script)
            return
        self.box.gcode.run_script_from_command(script)
        guard()

    def timeout_process(self, address):
        state = self.box.box_state.get_Tn_data(address, "state")
        if state != "connect" and self.box.native.is_connected:
            return None
        guard = self._report_guard(address)
        self.report_error("key_timeout", {"address": address})
        guard()
        if state == "connect":
            self.disconnect(address)
            return self.box.device_versions.generation(address)
        return None

    def do_after_pause(self):
        if self.passive and not self._owns_print_dispatch():
            logging.info("CFS rejected host command DO_AFTER_PAUSE: passive admission")
            raise RuntimeError("CFS admission mode blocks pause actions")
        guard = self._report_guard()
        guard()
        dispatch = self.current_dispatch()
        self.box.dispatch = dispatch
        while (self.box.print_stats.state != "paused" and
               dispatch != self.box.virtual_sdcard.work_handler_dispatch):
            self.reactor.pause(self.reactor.monotonic() + 1)
            guard()
        guard()
        self.box.gcode.run_script_from_command("WAIT_PAUSE")

    def head_event(self):
        if not self.running:
            logging.info("CFS ignored box:extrude_process_stage7: lifecycle is not ready")
            return
        print_head, print_token = False, None
        try:
            if self.passive:
                if self.box.material_trial.active:
                    self.box.material_trial.head_event()
                elif (getattr(self.box, "print_trial", None) is not None
                      and self.box.print_trial.active and self.box.operations.active
                      and self.box.filament_sensor_enable and not self.box.extrude_process_stage7_flag):
                    print_head, print_token = True, self.box.print_trial._token
                    with self.box.print_trial.execution("head"):
                        self.box.operations.head(self.move_head, self.stage6)
                else:
                    logging.info("CFS ignored box:extrude_process_stage7: passive admission "
                                 "operation=%s sensor_enabled=%s stage7_done=%s",
                                 self.box.operations.active, self.box.filament_sensor_enable,
                                 self.box.extrude_process_stage7_flag)
                return
            self.box.operations.head(self.move_head, self.stage6)
        except OperationCancelled as error:
            logging.info("CFS ignored box:extrude_process_stage7: %s", error)
            return
        except (RuntimeError, ValueError):
            if not print_head:
                raise
            trial = self.box.print_trial
            if trial._token is None or trial._token is print_token:
                trial.cancel()
                self.box._pause_trial_file()
            logging.exception("CFS print head callback stopped")

    def _owns_print_dispatch(self):
        trial = getattr(self.box, "print_trial", None)
        return trial is not None and trial.owns_dispatch()
