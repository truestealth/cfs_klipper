"""Replay saved recovery phases without treating normal returns as completion."""

from copy import deepcopy
import logging
from math import isfinite
from dataclasses import dataclass
from typing import Callable, Optional

from .errors import _ERRORS


_MACRO_ERRORS = frozenset("macro_" + name for name in (
    "cut_err", "retrude_err", "box_extrude_err", "extruder_extrude_err", "flush_err"))
_LOAD_ERRORS = ("box_extrude_err", "filament_err", "extruder_extrude_err", "flush_err")


@dataclass
class PausedTool:
    job: object
    position: int
    logical: str
    source: Optional[str]
    target: str
    check_device: Callable[[], None]
    ready: bool = False
    startup_tail: Optional[str] = None
    startup_blocked: bool = False
    startup_tail_started: bool = False
    pause_state: Optional[dict] = None
    pause_snapshot: Optional[dict] = None
    pause_frame: Optional[tuple] = None


class Recovery:
    def __init__(self, box):
        self.box = box
        self.paused_tool = None
        self._retry_resume_check = None
        self._resume_binding = None
        self._resuming = False

    def bind_resume(self):
        """Guard the configured RESUME before its Z moves are rendered."""
        self.unbind_resume()
        macro = self.box._printer.lookup_object("gcode_macro RESUME", None)
        template = getattr(macro, "template", None)
        original = getattr(template, "run_gcode_from_command", None)
        if not callable(original):
            return

        def resume(context=None):
            pending = self.paused_tool
            if pending is None:
                return original(context)
            if self._resuming:
                raise self.box.gcode.error("CFS resume is already in progress")
            self._resuming = True
            try:
                return self._resume_pending(pending, original, context)
            except (OSError, TypeError, ValueError, RuntimeError, KeyError, AttributeError) as error:
                raise self.box.gcode.error(str(error)) from error
            finally:
                self._resuming = False

        template.run_gcode_from_command = resume
        self._resume_binding = template, original, resume

    def unbind_resume(self):
        if self._resume_binding is not None:
            template, original, resume = self._resume_binding
            if template.run_gcode_from_command is resume:
                template.run_gcode_from_command = original
            self._resume_binding = None

    def begin_print(self):
        """Retire an old pause record when a separately opened job starts."""
        pending = self.paused_tool
        if pending is not None and (pending.job is not self.box.virtual_sdcard.current_file
                                    or pending.job.closed):
            self.paused_tool = None

    def _resume_frame(self):
        box, move = self.box, self.box.gcode_move
        mesh = box._printer.lookup_object("bed_mesh", None)
        active_mesh = getattr(mesh, "z_mesh", None)
        return (getattr(move, "move_transform", None), active_mesh,
                tuple(getattr(move, "base_position", ())[:3]),
                tuple(getattr(move, "homing_position", ())[:3]),
                tuple(getattr(active_mesh, "mesh_offsets", ())[:2]))

    def _calls(self, check=None, *, mechanics=False, participants=(), known_source=None):
        """Allow child phase ownership while retaining the saved device identities."""
        box = self.box
        checks = [box.lifecycle._report_guard(operation=False)]
        context = box.error_tnn
        tools = [box.last_cmd, context.get("last_tnn"), context.get("tnn"), *participants]
        virtual = context.get("vtnn")
        if virtual in box.box_state.Tnn_map:
            tools.append(box.box_state.Tnn_map[virtual])
        addresses = {box.box_state.Tnn_content[tool]["addr"] for tool in tools
                     if tool in box.box_state.Tnn_content}
        if context.get("addr") in range(1, 5):
            addresses.add(context["addr"])
        if mechanics:
            checks.append(box.mechanics_guard(
                *sorted(addresses), operation=False,
                unknown_source=box.last_cmd not in box.box_state.Tnn_content and known_source is None))
        else:
            checks.extend(box.lifecycle._report_guard(address, operation=False)
                          for address in addresses)
        if check is not None:
            checks.append(check)

        def call(function, *args, **kwargs):
            for check in checks:
                check()
            result = function(*args, **kwargs)
            for check in checks:
                check()
            return result

        for check in checks:
            check()
        return call

    def save_paused_tool(self, job, position, logical):
        box = self.box
        target = box.error_tnn["tnn"]
        if (job is None or position is None or job is not box.virtual_sdcard.current_file
                or job.closed or box.error not in _LOAD_ERRORS
                or target is None or box.box_state.Tnn_map.get(logical) != target):
            return
        source = box.error_tnn["last_tnn"]
        addresses = {box.box_state.get_Tnn_content(tool)["addr"]
                     for tool in (source, target) if tool is not None}
        guards = [box.lifecycle._report_guard(address, operation=False) for address in addresses]

        def check_device():
            for guard in guards:
                guard()

        # NOTE: virtual SD advances past the failed tool command on pause.
        # Clearing the error must leave this job's incomplete change pending.
        move = getattr(box, "gcode_move", None)
        state = getattr(move, "saved_states", {}).get("PAUSE_STATE")
        self.paused_tool = PausedTool(job, position, logical, source, target, check_device,
                                      pause_state=state if isinstance(state, dict) else None,
                                      pause_snapshot=deepcopy(state) if isinstance(state, dict) else None,
                                      pause_frame=self._resume_frame() if isinstance(state, dict) else None)

    def _check_paused_tool(self, pending):
        box = self.box
        pending.check_device()
        if (self.paused_tool is not pending or pending.job is not box.virtual_sdcard.current_file
                or pending.job.closed or box.print_stats.state != "paused"
                or box.virtual_sdcard.file_position != pending.position
                or box.box_state.Tnn_map.get(pending.logical) != pending.target):
            raise RuntimeError("CFS paused tool no longer matches the job position or mapping")

    def _head_has_target(self, target):
        box = self.box
        return (target is not None and box.has_actual_head_sensor()
                and box.get_filament_sensor_detect() is True and box.last_cmd == target
                and not box._source_from_restore)

    def note_manual_purge(self, target):
        """Accept completed host purge evidence only for the exact paused target."""
        pending = self.paused_tool
        if (pending is None or target != pending.target or self.box.error is not None
                or pending.job is not self.box.virtual_sdcard.current_file
                or self.box.print_stats.state != "paused"):
            return
        check = lambda: self._check_paused_tool(pending)
        call = self._calls(check, mechanics=True, participants=(pending.source, pending.target),
                           known_source=pending.source)
        if call(self._head_has_target, target):
            pending.ready = True

    def _resume_pending(self, pending, original, context):
        box = self.box
        if pending.startup_blocked or pending.startup_tail_started:
            raise RuntimeError("CFS startup did not finish safely. Restart the print.")
        tail_commands = []
        if pending.startup_tail is not None:
            for line in pending.startup_tail.splitlines():
                text = line.partition(";")[0].strip()
                if text:
                    tail_commands.append(text.split()[0].upper())
        handlers = getattr(box.gcode, "ready_gcode_handlers", {})
        tail_handlers = {command: handlers.get(command) for command in tail_commands}
        if any(not callable(handler) for handler in tail_handlers.values()):
            raise RuntimeError("CFS paused startup commands are no longer registered")
        check = lambda: self._check_paused_tool(pending)
        check()
        pause = box._printer.lookup_object("pause_resume", None)
        if (pause is None or not pause.is_paused or not pause.sd_paused
                or pause.v_sd is not box.virtual_sdcard or not callable(pause.send_resume_command)):
            raise RuntimeError("CFS resume requires the original virtual SD pause")
        parameters = box._printer.lookup_object("gcode_macro PRINTER_PARAM", None)
        if (parameters is None or type(parameters.variables.get("z_safe_pause")) not in (int, float)
                or not isfinite(parameters.variables["z_safe_pause"])):
            raise RuntimeError("CFS resume requires the retained Z-clearance setting")

        move = box.gcode_move
        saved, snapshot, frame = pending.pause_state, pending.pause_snapshot, pending.pause_frame
        if saved is None or not callable(getattr(move, "position_with_transform", None)):
            raise RuntimeError("CFS resume requires the original saved PAUSE_STATE and motion frame")
        if (tuple(snapshot.get("base_position", ())[:3]) != frame[2]
                or tuple(snapshot.get("homing_position", ())[:3]) != frame[3]
                or any(len(values) != 3 for values in frame[2:4])
                or (frame[1] is not None and len(frame[4]) != 2)
                or any(type(value) not in (int, float) or not isfinite(value)
                       for values in frame[2:] for value in values)):
            raise RuntimeError("CFS original pause coordinate frame is unavailable")

        def checked_pause():
            check()
            if any(handlers.get(command) is not handler for command, handler in tail_handlers.items()):
                raise RuntimeError("CFS paused startup commands changed while resuming")
            if move.saved_states.get("PAUSE_STATE") is not saved or saved != snapshot:
                raise RuntimeError("CFS saved PAUSE_STATE changed while resuming")
            current_frame = self._resume_frame()
            if (any(current_frame[index] is not frame[index] for index in (0, 1))
                    or current_frame[2:] != frame[2:]):
                raise RuntimeError("CFS pause coordinate frame or mesh changed while resuming")
            status = box.toolhead.get_status(box.lifecycle.reactor.monotonic())
            if (set(status["homed_axes"]) != set("xyz") or not box.has_actual_head_sensor()):
                raise RuntimeError("CFS resume requires a head filament sensor and homed XYZ")
            sensor = box.cut_sensor
            if sensor.switch_pin and (not sensor.active or sensor.cut_present != 0):
                raise RuntimeError("CFS resume requires a released cutter switch")

        call = self._calls(checked_pause, mechanics=True, participants=(pending.source, pending.target),
                           known_source=pending.source)
        safe_y, = box.motion._positions("safe_pos_y")
        bounds = []
        for axis in "xyz":
            config = box.boxcfg.config.getsection("stepper_" + axis)
            bounds.append((config.getfloat("position_min"), config.getfloat("position_max")))

        def xyz(position):
            values = tuple(position[:3]) if isinstance(position, (list, tuple)) else ()
            if (len(values) != 3 or not all(
                    type(value) in (int, float) and isfinite(value)
                    and type(low) in (int, float) and isfinite(low)
                    and type(high) in (int, float) and isfinite(high)
                    and low <= value <= high for value, (low, high) in zip(values, bounds))):
                raise RuntimeError("CFS resume position is outside configured XYZ travel")
            return values

        target = xyz(saved.get("last_position"))
        if (type(safe_y) not in (int, float) or not isfinite(safe_y)
                or not bounds[1][0] <= target[1] <= safe_y <= bounds[1][1]):
            raise RuntimeError("CFS saved pause position is outside safe Y travel")
        clearance = max(25., target[2] + 2.)

        def current_pose():
            current = xyz(move.last_position)
            physical = xyz(call(box.toolhead.get_position))
            if max(abs(a - b) for a, b in zip(current[:2], physical[:2])) > .05:
                raise RuntimeError("CFS commanded and live XY disagree")
            lift = max(0., clearance - min(current[2], physical[2]))
            if max(current[2], physical[2]) + lift > bounds[2][1]:
                raise RuntimeError("CFS resume needs room to raise Z before moving XY")
            return current, lift

        def run(command):
            if call(box.gcode.run_script_from_command, command) is False:
                raise RuntimeError("CFS resume positioning did not complete")

        def move_relative(command):
            run("G91")
            run(command)
            run("G90")
            run("M400")

        def raise_to_clearance():
            current, lift = current_pose()
            if lift:
                move_relative("G0 Z%.4f F600" % lift)
                current, lift = current_pose()
            if lift > .05:
                raise RuntimeError("CFS could not confirm safe Z clearance")
            return current

        current_pose()
        if box.error is not None and (box.error not in _LOAD_ERRORS or box.error_tnn["tnn"] != pending.target):
            raise RuntimeError("CFS resume is blocked by another error")
        if not call(box.is_material_available, pending.target):
            raise RuntimeError("CFS %s is empty. Insert filament and press Resume." % pending.target)
        head_present = call(box.get_filament_sensor_detect)
        if not call(self._head_has_target, pending.target):
            pending.ready = False
            if head_present is not False or box.last_cmd not in (None, pending.target):
                raise RuntimeError("CFS cannot confirm the filament in the head for %s." % pending.target)
            kind = "filament"
        else:
            kind = "extruder"
        if not pending.ready:
            if any(abs(value) > .0001 for value in frame[2][:2]):
                raise RuntimeError("CFS needs unshifted XY to reach the configured purge tray")
            tray_x, tray_y = box.motion._positions("extrude_pos_x", "extrude_pos_y")
            xyz((tray_x, tray_y, clearance))
            run("M400")
            raise_to_clearance()
            if call(box.motion.go_to_extrude_pos) is False:
                raise RuntimeError("CFS could not reach the purge tray")
            at_tray, lift = current_pose()
            if lift > .05 or any(abs(a - b) > .05 for a, b in zip(at_tray[:2], (tray_x, tray_y))):
                raise RuntimeError("CFS could not confirm the purge tray at safe Z")
            if self._material_retry(kind, (pending.source, pending.target), checked_pause) is not True:
                raise RuntimeError("CFS %s could not finish loading and purging" % pending.target)
            if box.error is not None or not call(self._head_has_target, pending.target):
                raise RuntimeError("CFS %s did not retain head-sensor confirmation" % pending.target)
            pending.ready = True

        def verify():
            if box.error is not None or not call(self._head_has_target, pending.target):
                raise RuntimeError("CFS %s lost head-sensor confirmation or reported another error" % pending.target)

        verify()
        run("M400")
        current = raise_to_clearance()
        if current[1] > safe_y:
            move_relative("G0 Y%.4f F6000" % (safe_y - current[1]))
        current, remaining_lift = current_pose()
        if current[1] > safe_y + .05 or remaining_lift > .05:
            raise RuntimeError("CFS could not confirm safe travel before XY restoration")
        dx, dy = target[0] - current[0], target[1] - current[1]
        if abs(dx) > .0001 or abs(dy) > .0001:
            move_relative("G0 X%.4f Y%.4f F6000" % (dx, dy))
        current, remaining_lift = current_pose()
        if remaining_lift > .05 or any(abs(a - b) > .05 for a, b in zip(current[:2], target[:2])):
            raise RuntimeError("CFS could not confirm saved XY at safe Z")
        verify()
        run("G90")

        native_send = pause.send_resume_command
        sent = False

        def verify_hotend():
            heater = call(box.toolhead.extruder.get_heater)
            target = getattr(heater, "target_temp", getattr(heater, "target", None))
            if (heater.can_extrude is not True or type(target) not in (int, float)
                    or not isfinite(target) or target <= 0
                    or target < heater.min_extrude_temp):
                raise RuntimeError("CFS resume requires a hot extruder with a working temperature target")

        def planned_e():
            position = call(box.toolhead.get_position)
            value = position[3] if len(position) >= 4 else None
            if type(value) not in (int, float) or not isfinite(value):
                raise RuntimeError("CFS could not read the startup purge extrusion position")
            return value

        def finish_resume():
            nonlocal sent
            if sent:
                raise RuntimeError("CFS already resumed the paused job")
            verify()
            verify_hotend()
            run("M400")
            restored = xyz(call(move.position_with_transform))
            if (any(abs(a - b) > .05 for a, b in zip(restored, target))
                    or any(abs(a - b) > .05 for a, b in zip(xyz(move.last_position), target))):
                raise RuntimeError("CFS native resume did not restore the saved XYZ")
            if pending.startup_tail is not None:
                pending.startup_tail_started = True
                if pending.startup_tail:
                    start_e = planned_e() if "_USER_INITIAL_PURGE" in tail_handlers else None
                    run(pending.startup_tail)
                    run("M400")
                    if start_e is not None and planned_e() <= start_e:
                        raise RuntimeError("CFS startup purge did not advance filament. Restart the print.")
                verify()
                verify_hotend()
            result = native_send()
            if result is False or pause.sd_paused:
                raise RuntimeError("CFS native resume did not restart virtual SD")
            sent = True
            return result

        def send_resume():
            try:
                return finish_resume()
            except (OSError, TypeError, ValueError, RuntimeError, KeyError, AttributeError) as error:
                raise box.gcode.error(str(error)) from error

        previous_clearance = parameters.variables["z_safe_pause"]
        pause.send_resume_command = send_resume
        self._retry_resume_check = verify
        try:
            # Stock RESUME_BASE owns persistence after the SD handoff.
            parameters.variables = dict(parameters.variables, z_safe_pause=0)
            result = original(context)
            if result is False or not sent or pause.is_paused:
                raise RuntimeError("CFS native resume did not finish")
        finally:
            if not sent and parameters.variables.get("z_safe_pause") == 0:
                parameters.variables = dict(parameters.variables, z_safe_pause=previous_clearance)
            self._retry_resume_check = None
            if pause.send_resume_command is send_resume:
                pause.send_resume_command = native_send
        self.paused_tool = None
        return result

    def confirm_paused_resume(self):
        if self._retry_resume_check is not None:
            self._retry_resume_check()
            return True
        if self.paused_tool is not None:
            raise RuntimeError("CFS pending work requires the guarded RESUME command")
        return False

    def _resume_after_retry(self, call, target, check):
        """Keep the same sensor and job gate through the retained RESUME hook."""
        box = self.box
        if target is None:
            return False
        if call(box.gcode.run_script_from_command, "M400") is False:
            return False

        def head_confirmed():
            check()
            detected = call(self._head_has_target, target)
            check()
            return detected

        if not head_confirmed():
            call(box.gcode.respond_info, "CFS %s needs confirmation from the head sensor before resuming." % target)
            return False

        def verify():
            if not head_confirmed():
                raise RuntimeError("CFS %s lost head-sensor confirmation before resuming" % target)

        self._retry_resume_check = verify
        try:
            box.gcode.run_script_from_command("RESUME")
        finally:
            self._retry_resume_check = None
        return True

    def _retry_paused_tool(self, pending):
        self._check_paused_tool(pending)
        if self._resume_binding is None:
            raise RuntimeError("CFS pending work requires the configured RESUME macro")
        self.box.gcode.run_script_from_command("RESUME")
        return self.paused_tool is None

    def clear_err(self):
        """Clear host bookkeeping without changing filament or refill state."""
        box = self.box
        box.error = box.last_err = None
        box.error_next_macro = []
        for key in ("last_tnn", "tnn", "addr", "vtnn"):
            box.error_tnn[key] = None

    def error_clear(self):
        box = self.box
        if self._retry_resume_check is not None:
            self._retry_resume_check()
        call = self._calls()
        reason, context = box.error, box.error_tnn
        if reason not in _ERRORS:
            logging.warning("Unknown CFS error: %s", reason)
            call(self.clear_err)
            return
        if box.material_auto_refill_flag:
            box.material_auto_refill_flag = False
        address, stop_on_false = None, False
        if reason in ("retrude_err", "macro_retrude_err"):
            source = context["last_tnn"]
            address = (box.box_state.get_Tnn_content(source)["addr"]
                       if source is not None else context["addr"] or None)
            stop_on_false = True
        elif reason == "print_end_err":
            address = box.box_state.get_Tnn_content(context["last_tnn"])["addr"]
            stop_on_false = True
        elif reason in ("box_extrude_err", "extruder_extrude_err", "filament_err",
                        "empty_print", "macro_box_extrude_err", "macro_extruder_extrude_err"):
            if context["tnn"] is not None:
                address = box.box_state.get_Tnn_content(context["tnn"])["addr"]
        elif reason == "state_err":
            address = context["addr"]
        if address is not None:
            result = call(box.communication_set_box_mode, address, "IDLE")
            if stop_on_false and result is False:
                return False
        call(self.clear_err)

    def cmd_error_clear(self, gcmd):
        self.error_clear()

    def cmd_Tnn_retry_process(self, gcmd):
        try:
            self.Tnn_retry_process()
        except (OSError, ValueError, RuntimeError) as error:
            raise gcmd.error(str(error)) from error

    def Tnn_retry_process(self):
        box = self.box
        if self._retry_resume_check is not None or self._resuming:
            return False
        pending = self.paused_tool
        if pending is not None:
            return self._retry_paused_tool(pending)
        if (box.error is None and getattr(box.lifecycle, "passive", None) is False
                and getattr(getattr(box, "virtual_sdcard", None), "current_file", None) is not None):
            return False
        call = self._calls(mechanics=True)
        sd = getattr(box, "virtual_sdcard", None)
        job = getattr(sd, "current_file", None)
        position = getattr(sd, "file_position", None)
        was_paused = box.print_stats.state == "paused"

        def check_job():
            if (not was_paused or box.print_stats.state != "paused"
                    or getattr(box, "virtual_sdcard", None) is not sd
                    or getattr(sd, "current_file", None) is not job or getattr(sd, "file_position", None) != position
                    or (job is not None and job.closed)):
                raise RuntimeError("CFS Retry no longer matches the paused job position")
            if box.error is not None:
                raise RuntimeError("CFS retry is blocked by another error")

        if box.error is not None:
            call(box.gcode.respond_info, "Tnn_retry_process: %s" % box.error)
        logging.info("error: %s, tnn: %s, last_tnn: %s, addr: %s", box.error,
                     box.error_tnn["tnn"], box.error_tnn["last_tnn"], box.error_tnn["addr"])
        if call(box.if_in_resume):
            return
        last_error = box.last_err
        if box.last_err and "key847" not in box.last_err:
            box.last_err = None
        if box.material_auto_refill_flag:
            box.material_auto_refill_flag = False
        address = box.error_tnn.get("addr")
        if address is not None:
            if call(box.wait_box_preloading, addr=address) is False and address in range(1, 5):
                return False
            # The preload wait can report a different error and participants.
            previous = call
            call = self._calls(lambda: previous(lambda: None), mechanics=True)

        reason = box.error
        target = box.error_tnn["tnn"]
        result = None
        if reason == "cut_err":
            virtual = box.error_tnn["vtnn"]
            target = box.box_state.Tnn_map.get(virtual)
            if target is None:
                return False
            context, commands = dict(box.error_tnn), box.error_next_macro
            try:
                call(self.clear_err)
                result = call(box.Tn_action, virtual, resume_refill=False) is True
            finally:
                if result is not True and box.error is None:
                    box.error = reason
                    box.error_tnn.update(context)
                    box.last_err = last_error
                    box.error_next_macro = commands
        elif reason in _MACRO_ERRORS:
            if not box.error_next_macro:
                target = None
            result = call(self.macro_err_retry_process)
        elif reason in ("retrude_err", "box_extrude_err", "extruder_extrude_err",
                        "flush_err", "filament_err", "empty_print", "print_end_err"):
            if reason == "filament_err":
                if call(box.gcode.run_script_from_command, "WAIT_EXTRUSION_ALL_MATERIALS") is False:
                    return False
            elif reason == "empty_print":
                if target is None or call(box.motion.go_to_extrude_pos) is False:
                    return False
            result = call(getattr(self, reason + "_retry_process"))
        else:
            target = None
        if result is False:
            if box.error is not None:
                call(box.set_cool_temp)
            return False
        if call(box.do_after_extrude) is False:
            return False
        if box.error is None:
            if reason != "print_end_err" and was_paused and box.print_stats.state == "paused":
                self._resume_after_retry(call, target, check_job)
        else:
            call(box.set_cool_temp)

    def print_end_err_retry_process(self):
        box, call = self.box, self._calls(mechanics=True)
        source = box.error_tnn["last_tnn"]
        if source:
            address = box.box_state.get_Tnn_content(source)["addr"]
            if call(box.communication_set_box_mode, address, "IDLE") is False:
                return False
        call(self.clear_err)
        if call(box.gcode.run_script_from_command, "END_PRINT") is False:
            return False

    def macro_err_retry_process(self):
        box, call = self.box, self._calls(mechanics=True)
        commands = list(box.error_next_macro)
        source, target, address = (box.error_tnn[key] for key in ("last_tnn", "tnn", "addr"))
        tool = target or source
        if tool:
            address = box.box_state.get_Tnn_content(tool)["addr"]
        if address:
            if call(box.communication_set_box_mode, address, "IDLE") is False:
                return False
        call(self.clear_err)
        for command in commands:
            if call(box.gcode.run_script_from_command, command) is False or box.error is not None:
                return False
        if call(box.gcode.run_script_from_command, "M400") is False:
            return False

    def empty_print_retry_process(self):
        box, call = self.box, self._calls(mechanics=True)
        target = box.error_tnn["tnn"]
        if target is None:
            call(self.clear_err)
            return
        content = box.box_state.get_Tnn_content(target)
        if (call(box.communication_set_box_mode, content["addr"], "IDLE") is False
                or call(box.communication_set_box_mode, content["addr"], "PRINT", num=content["num"]) is False):
            return False
        temperature = call(box.get_material_target_temp, target)
        if call(box.quickly_wait_heating, temperature) is False:
            return False
        call(self.clear_err)

    def _stage(self, call, previous_tool, target, reason, function, *args, **kwargs):
        if call(function, *args, **kwargs) is False:
            call(self.box.lifecycle.record_error, reason, {"last_tnn": previous_tool, "tnn": target})
            return False
        return True

    def flush_err_retry_process(self):
        box, call = self.box, self._calls(mechanics=True)
        source, target = box.error_tnn["last_tnn"], box.error_tnn["tnn"]
        if target is None:
            return False
        content = box.box_state.get_Tnn_content(target)
        if (call(box.communication_set_box_mode, content["addr"], "IDLE") is False
                or call(box.communication_set_box_mode, content["addr"], "PRINT", num=content["num"]) is False):
            return False
        call(box.motion.go_to_extrude_pos)
        call(self.clear_err)
        if not self._stage(call, source, target, "flush_err", box.material_change_flush, source, target):
            return False
        call(box.motion.z_restore)
        call(box.gcode.run_script_from_command, "G92 E0")
        call(box.gcode.run_script_from_command, "G90")
        call(box.motion.restore_printer_accel)
        return True

    def _material_retry(self, kind, tools=None, check=None):
        box = self.box
        source, target = box.error_tnn["last_tnn"], box.error_tnn["tnn"]
        if tools is not None:
            source, target = tools
        if target is None and (kind != "extruder" or source is None):
            return
        call = self._calls(check, mechanics=True, participants=(source, target),
                           known_source=source if tools is not None else None)
        returned_source = box.last_cmd
        if kind == "retrude":
            if source is not None and returned_source is not None and source != returned_source:
                raise RuntimeError("CFS retry source no longer matches the filament in the head")
            address = (box.error_tnn["addr"] if source is None else
                       box.box_state.get_Tnn_content(source)["addr"])
        else:
            address = box.box_state.get_Tnn_content(target)["addr"]
        if tools is not None and kind == "extruder":
            mode = call(box.communication_set_box_mode, address, "PRINT",
                        num=box.box_state.get_Tnn_content(target)["num"])
        else:
            mode = call(box.communication_set_box_mode, address, "IDLE")
        if mode is False:
            return False
        if kind == "retrude" and call(box.get_filament_sensor_detect):
            if call(box.move_to_cut) is False:
                return False
            call(box.motion.go_to_extrude_pos)
        call(self.clear_err)
        if kind == "retrude":
            if not self._stage(call, source, target, "retrude_err", box.box_retrude_material):
                return False
        if kind == "box":
            call(box.motion.go_to_extrude_pos)
        if kind != "extruder":
            evidence = returned_source if kind == "retrude" else source if tools is not None else None
            load_options = {"source": evidence} if evidence is not None else {}
            if not self._stage(call, source, target, "box_extrude_err", box.box_extrude_material, target, **load_options):
                return False
        if tools is not None and not call(self._head_has_target, target):
            call(box.gcode.respond_info, "CFS %s did not reach the head sensor." % target)
            return False
        if kind == "box":
            call(box.motion.go_to_extrude_pos)
        if not self._stage(call, source, target, "extruder_extrude_err", box.extruder_extrude, target):
            return False
        if not self._stage(call, source, target, "flush_err", box.material_change_flush, source, target):
            return False
        for command in ("G92 E0", "G90", "M400"):
            call(box.gcode.run_script_from_command, command)
        return True

    def filament_err_retry_process(self):
        return self._material_retry("filament")

    def box_extrude_err_retry_process(self):
        return self._material_retry("box")

    def extruder_extrude_err_retry_process(self):
        return self._material_retry("extruder")

    def retrude_err_retry_process(self):
        return self._material_retry("retrude")
