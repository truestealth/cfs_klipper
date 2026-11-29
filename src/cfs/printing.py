"""Print lifecycle and retained virtual-SD metadata integration."""

import logging
import os
import re


_START_TOOL = "BOX_START_PRINT_EXTRUDE_MATERIAL"
_TOOL_LINE = re.compile(rf"{_START_TOOL}(?:[ \t]+START_PRINT=[+-]?[0-9]+)?", re.I)
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_PURGE_LINE = re.compile(
    rf"_USER_INITIAL_PURGE[ \t]+EXTRUDER_TEMP={_NUMBER}[ \t]+BED_TEMP={_NUMBER}", re.I)
_ACCEL_LINE = re.compile(rf"SET_VELOCITY_LIMIT[ \t]+ACCEL=({_NUMBER})", re.I)
_MISSING = object()


def _start_command(line):
    """Find a line's command name, including Klipper's optional line number."""
    command = re.match(r"(?:N[0-9]+\s*)?([A-Z_][A-Z_0-9]*)", line, re.I)
    return command[1].upper() if command else None


def _can_resume_startup(tail):
    lines = [line.partition(";")[0].strip() for line in tail.split("\n")]
    commands = [line for line in lines if line]
    if commands:
        accel = _ACCEL_LINE.fullmatch(commands[-1])
        if accel and 0 < float(accel[1]) < float("inf"):
            commands.pop()
    return not commands or (len(commands) == 1 and _PURGE_LINE.fullmatch(commands[0]) is not None)


class Printing:
    def __init__(self, box):
        self.box = box
        self._start_checkpoint = None

    def bind_start_checkpoint(self):
        if self._start_checkpoint is not None:
            return
        macro = self.box._printer.lookup_object("gcode_macro START_PRINT", None)
        template = getattr(macro, "template", None)
        original = getattr(template, "run_gcode_from_command", None)
        if not callable(original) or not callable(getattr(template, "render", None)):
            return
        previous = vars(template).get("run_gcode_from_command", _MISSING)

        def run(context=None):
            box = self.box
            sd = box.virtual_sdcard
            if (not getattr(sd, "cmd_from_sd", False) or box.print_stats.state != "printing"
                    or sd.work_handler_dispatch is None
                    or box.lifecycle.current_dispatch() != sd.work_handler_dispatch):
                return original(context)
            job, start, end = sd.current_file, sd.file_position, sd.next_file_position
            return self._run_start_checkpoint(template.render(context), sd, job, start, end)

        template.run_gcode_from_command = run
        self._start_checkpoint = template, run, previous

    def unbind_start_checkpoint(self):
        checkpoint, self._start_checkpoint = self._start_checkpoint, None
        if checkpoint is None:
            return
        template, run, previous = checkpoint
        if template.run_gcode_from_command is run:
            if previous is _MISSING:
                del template.run_gcode_from_command
            else:
                template.run_gcode_from_command = previous

    @staticmethod
    def _is_file_start(job, start, end):
        if job is None or job.closed:
            return False
        if type(start) is not int or type(end) is not int or not 0 < end - start <= 4096 or start < 0:
            return False
        try:
            with open(job.name, "rb") as reader:
                if not os.path.samestat(os.fstat(job.fileno()), os.fstat(reader.fileno())):
                    return False
                # Preserve virtual SD's buffered read cursor.
                reader.seek(start)
                line = reader.read(end - start).decode("utf-8")
        except (OSError, ValueError):
            return False
        return (line.endswith("\n") and line.count("\n") == 1
                and _start_command(line.partition(";")[0].strip()) == "START_PRINT")

    def _run_start_checkpoint(self, script, sd, job, start, end):
        box = self.box
        gcode = box.gcode
        lines = script.split("\n")
        markers = [(index, command) for index, line in enumerate(lines)
                   for command in (line.partition(";")[0].strip(),)
                   if _start_command(command) == _START_TOOL]
        if not markers:
            return gcode.run_script_from_command(script)
        if not self._is_file_start(job, start, end):
            raise gcode.error("CFS START_PRINT needs the current top-level SD command")
        if len(markers) != 1 or _TOOL_LINE.fullmatch(markers[0][1]) is None:
            raise gcode.error("CFS START_PRINT needs one standalone first-tool command")
        try:
            active = box.lifecycle._report_guard(operation=False)
        except RuntimeError as exc:
            raise gcode.error(str(exc)) from exc

        def check():
            try:
                active()
            except RuntimeError as exc:
                raise gcode.error(str(exc)) from exc
            if (sd.current_file is not job or job.closed or sd.file_position != start
                    or sd.next_file_position != end):
                raise gcode.error("CFS START_PRINT lost its SD file position")

        index = markers[0][0]
        check()
        if not sd.must_pause_work and index:
            gcode.run_script_from_command("\n".join(lines[:index]))
        check()
        if sd.must_pause_work:
            raise gcode.error("CFS START_PRINT paused before beginning the first tool")
        previous_pause = box.recovery.paused_tool
        gcode.run_script_from_command(lines[index])
        tail = "\n".join(lines[index + 1:])
        check()
        if not sd.must_pause_work:
            if tail:
                return gcode.run_script_from_command(tail)
            return
        pending = box.recovery.paused_tool
        if pending is None or pending is previous_pause or pending.job is not job or pending.position != end:
            raise gcode.error("CFS START_PRINT paused before completing the first tool")
        # The SD worker advances past START_PRINT even when the nested tool
        # requests a pause. Retry owns only this same rendered completion tail.
        if _can_resume_startup(tail):
            pending.startup_tail = tail
        else:
            pending.startup_blocked = True
            logging.warning("CFS START_PRINT retry blocked by an unsupported startup tail")

    def cmd_box_start_print(self, gcmd):
        box = self.box
        guard = box.host_guard()
        for address in range(1, 5):
            if box.box_state.get_Tn_data(address, "state") == "connect" and box.preloading_en:
                box.communication_set_pre_loading(address, "CLOSE", force=True)
                guard()
                box.communication_tighten_up_enable(address, "DISABLE")
                guard()

    def cmd_box_end_print(self, gcmd):
        box = self.box
        guard = box.host_guard()
        for address in range(1, 5):
            if box.box_state.get_Tn_data(address, "state") == "connect":
                if box.preloading_en:
                    box.communication_set_pre_loading(address, "OPEN", force=True)
                    guard()
                box.communication_tighten_up_enable(address, "ENABLE")
                guard()
        for tool in box.box_state.Tnn_map:
            box.box_state.Tnn_map[tool] = tool
        if not box.store.cleanup_recovery():
            raise OSError("Unable to clear CFS recovery metadata")
        guard()
        box.box_state.modify_Tn_data(0, 1, uppart="enable")
        box.set_head_runout_enabled(0)
        guard()

    def cmd_box_start_print_extrude_material(self, gcmd):
        box = self.box
        guard = box.lifecycle._report_guard(operation=False)
        guard()
        virtual_sd = box._printer.lookup_object("virtual_sdcard")
        guard()
        first = virtual_sd.get_first_Tn(None)
        guard()
        if first:
            box.start_print_retraction_distance = gcmd.get_int("START_PRINT", 0)
            box.gcode.run_script_from_command(str(first))
            guard()

    def record_tn_cur_tnn(self, tnn):
        box = self.box
        virtual_sd = box._printer.lookup_object("virtual_sdcard")
        gcode_move = box._printer.lookup_object("gcode_move")
        try:
            name = virtual_sd.current_file.name if virtual_sd.current_file else ""
            gcode_move.recordPrintFileName(virtual_sd.print_file_name_path, name, tn_cur_tnn=tnn)
        except Exception:
            logging.exception("Could not record CFS tool metadata")

    def has_flushing_sign(self):
        if os.path.exists(self.box.flushing_sign):
            os.remove(self.box.flushing_sign)
            return True
        return False
