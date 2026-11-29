import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cfs.printing import Printing
from cfs.lifecycle import LifecycleStopped
import test_host_actions


class State:
    def __init__(self):
        self.Tnn_map = {"T1A": "T2A", "T2A": "T1A"}
        self.enabled = None

    def get_Tn_data(self, address, part):
        return "connect" if address in (1, 3) else "disconnect"

    def modify_Tn_data(self, address, value, uppart=None):
        self.enabled = value


class PrintingTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.state = State()
        self.sd = SimpleNamespace(current_file=None, print_file_name_path="file.json",
                                  get_first_Tn=lambda default: "T0")
        self.move = SimpleNamespace(recordPrintFileName=lambda *a, **kw: self.calls.append((a, kw)))
        objects = {"virtual_sdcard": self.sd, "gcode_move": self.move}
        self.box = SimpleNamespace(
            box_state=self.state, preloading_en=True, start_print_retraction_distance=0,
            host_guard=lambda: lambda: None,
            lifecycle=SimpleNamespace(_report_guard=lambda **kw: lambda: None),
            communication_set_pre_loading=lambda *a, **kw: self.calls.append((a, kw)),
            communication_tighten_up_enable=lambda *a: self.calls.append(a),
            store=SimpleNamespace(cleanup_recovery=lambda: True),
            gcode=SimpleNamespace(run_script_from_command=lambda s: self.calls.append(s)),
            set_head_runout_enabled=lambda value: self.calls.append(("sensor", value)),
            _printer=SimpleNamespace(lookup_object=objects.__getitem__))
        self.printing = Printing(self.box)

    def test_start_and_end_connected_units_and_cleanup(self):
        self.printing.cmd_box_start_print(None)
        self.assertEqual(self.calls, [((1, "CLOSE"), {"force": True}), (1, "DISABLE"),
                                      ((3, "CLOSE"), {"force": True}), (3, "DISABLE")])
        self.calls.clear()
        self.printing.cmd_box_end_print(None)
        self.assertEqual(self.calls, [((1, "OPEN"), {"force": True}), (1, "ENABLE"),
                                      ((3, "OPEN"), {"force": True}), (3, "ENABLE"),
                                      ("sensor", 0)])
        self.assertEqual(self.state.Tnn_map, {"T1A": "T1A", "T2A": "T2A"})
        self.assertEqual(self.state.enabled, 1)

    def test_disabled_preload_and_cleanup_failure(self):
        self.box.preloading_en = False
        self.printing.cmd_box_start_print(None)
        self.assertEqual(self.calls, [])
        self.box.store.cleanup_recovery = lambda: False
        with self.assertRaises(OSError):
            self.printing.cmd_box_end_print(None)
        self.assertEqual(self.calls, [(1, "ENABLE"), (3, "ENABLE")])
        self.assertIsNone(self.state.enabled)

    def test_first_tool_and_metadata(self):
        command = SimpleNamespace(get_int=lambda name, default: 8)
        self.printing.cmd_box_start_print_extrude_material(command)
        self.assertEqual(self.box.start_print_retraction_distance, 8)
        self.assertEqual(self.calls, ["T0"])
        self.calls.clear()
        self.sd.get_first_Tn = lambda default: None
        self.printing.cmd_box_start_print_extrude_material(command)
        self.assertEqual(self.calls, [])
        self.printing.record_tn_cur_tnn("T1A")
        self.assertEqual(self.calls, [(("file.json", ""), {"tn_cur_tnn": "T1A"})])
        self.sd.current_file = SimpleNamespace(name="model.gcode")
        self.printing.record_tn_cur_tnn("T2B")
        self.assertEqual(self.calls[-1], (("file.json", "model.gcode"), {"tn_cur_tnn": "T2B"}))

    def test_missing_first_tool_does_not_read_parameter(self):
        for first in (None, False, ""):
            self.sd.get_first_Tn = lambda default, first=first: first
            command = SimpleNamespace(get_int=lambda *args: self.fail("parameter read"))
            self.printing.cmd_box_start_print_extrude_material(command)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.box.start_print_retraction_distance, 0)

    def test_start_parameter_name_and_default(self):
        seen = []
        command = SimpleNamespace(get_int=lambda *args: seen.append(args) or args[1])
        self.printing.cmd_box_start_print_extrude_material(command)
        self.assertEqual(seen, [("START_PRINT", 0)])
        self.assertEqual(self.box.start_print_retraction_distance, 0)

    def test_metadata_record_failure_logged_but_lookup_failure_propagates(self):
        self.move.recordPrintFileName = lambda *a, **kw: (_ for _ in ()).throw(OSError("write"))
        with self.assertLogs(level="ERROR"):
            self.printing.record_tn_cur_tnn("T1A")
        self.box._printer.lookup_object = lambda name: (_ for _ in ()).throw(KeyError(name))
        with self.assertRaises(KeyError):
            self.printing.record_tn_cur_tnn("T1A")

    def test_marker_remove_failure_propagates(self):
        self.box.flushing_sign = "marker"
        with patch("cfs.printing.os.path.exists", return_value=True), patch(
                "cfs.printing.os.remove", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self.printing.has_flushing_sign()

    def test_marker_is_consumed_once(self):
        with tempfile.TemporaryDirectory() as directory:
            self.box.flushing_sign = os.path.join(directory, "marker")
            self.assertFalse(self.printing.has_flushing_sign())
            with open(self.box.flushing_sign, "w") as marker:
                marker.write("1")
            self.assertTrue(self.printing.has_flushing_sign())
            self.assertFalse(self.printing.has_flushing_sign())


class PrintingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_host_actions.HostActionTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.make_box()
        self.fixture.ready(identify=True)
        self.box = self.fixture.box
        self.printing = Printing(self.box)
        self.sd = self.fixture.printer.objects["virtual_sdcard"]
        self.sd.get_first_Tn = lambda default: "T0"
        self.fixture.gcode.scripts.clear()

    def test_nested_operation_serial_change_and_shutdown(self):
        box = self.box
        def complete_nested(script):
            if script == "T0":
                box.operations.begin(None, "T1A", 1)
                box.operations.cancel()
        self.fixture.gcode.on_script = complete_nested
        serial = box.operations._serial
        self.printing.cmd_box_start_print_extrude_material(test_host_actions.HostCommand({"START_PRINT": "8"}))
        self.assertGreater(box.operations._serial, serial)
        self.assertEqual(box.start_print_retraction_distance, 8)
        self.assertFalse(box.operations.active)
        self.fixture.gcode.on_script = lambda script: self.fixture.printer.send_event("klippy:shutdown")
        with self.assertRaises(LifecycleStopped):
            self.printing.cmd_box_start_print_extrude_material(test_host_actions.HostCommand())

    def test_start_and_end_printing_state_preload_policy(self):
        box = self.box
        calls = []
        box.feeding._send = lambda address, command, data, **kw: calls.append((address, command, data)) or True
        box.preloading_en = True
        box.print_stats.state = "printing"
        self.printing.cmd_box_start_print(None)
        # Feeding suppresses preload even with force while printing; tighten remains.
        self.assertEqual([c[1] for c in calls], ["TIGHTEN_UP_ENABLE"])
        calls.clear()
        box.print_stats.state = "pause"
        self.printing.cmd_box_end_print(None)
        self.assertEqual([c[1] for c in calls], ["SET_PRE_LOADING", "TIGHTEN_UP_ENABLE"])
        self.assertEqual(calls[0][2], bytes((15, 1)))
        calls.clear()
        box.preloading_en = False
        self.printing.cmd_box_start_print(None)
        self.assertEqual(calls, [])
        self.printing.cmd_box_end_print(None)
        self.assertEqual([c[1] for c in calls], ["TIGHTEN_UP_ENABLE"])

    def test_end_uses_configured_head_and_omits_absent_sensor(self):
        self.box.preloading_en = False
        self.box.communication_tighten_up_enable = lambda *args: True
        self.box.boxcfg.filament_sensor = "custom_head"
        self.printing.cmd_box_end_print(None)
        self.assertIn("SET_FILAMENT_SENSOR SENSOR=custom_head ENABLE=0", self.fixture.gcode.scripts)
        self.fixture.gcode.scripts.clear()
        self.box.boxcfg.filament_sensor = None
        self.printing.cmd_box_end_print(None)
        self.assertFalse(any("SET_FILAMENT_SENSOR" in command for command in self.fixture.gcode.scripts))

    def test_shutdown_in_preload_stops_later_effects(self):
        self.box.preloading_en = True
        self.box.print_stats.state = "pause"
        def stop(*args, **kwargs):
            self.fixture.printer.send_event("klippy:shutdown")
        self.box.communication_set_pre_loading = stop
        self.box.communication_tighten_up_enable = lambda *args: self.fail("tighten after shutdown")
        with self.assertRaises(LifecycleStopped):
            self.printing.cmd_box_start_print(None)
        self.assertEqual(self.box.box_state.Tnn_map["T1A"], "T1A")

    def test_failed_cleanup_preserves_disk_after_live_map_reset(self):
        box = self.box
        box.preloading_en = False
        box.communication_tighten_up_enable = lambda *args: True
        box.box_state.Tnn_map["T1A"] = "T1B"
        self.assertTrue(box.store.save_mapping(box.box_state.Tnn_map))
        before = box.store.path.read_bytes()
        with patch.object(box.store, "_write_document", side_effect=OSError("denied")):
            with self.assertLogs(level="ERROR"), self.assertRaises(OSError):
                self.printing.cmd_box_end_print(None)
        self.assertEqual(box.box_state.Tnn_map["T1A"], "T1A")
        self.assertEqual(box.store.path.read_bytes(), before)
        self.assertEqual(json.loads(before)["tnn_map"]["T1A"], "T1B")
        self.assertFalse(any("SET_FILAMENT_SENSOR" in command for command in self.fixture.gcode.scripts))


class StartupCheckpointTests(unittest.TestCase):
    phase = "  BOX_START_PRINT_EXTRUDE_MATERIAL START_PRINT=5 ; first tool\n"
    tail = ("\n_USER_INITIAL_PURGE EXTRUDER_TEMP=215.0 BED_TEMP=65.0\n"
            "SET_VELOCITY_LIMIT ACCEL=12000\n")

    def setUp(self):
        self.contexts, self.scripts, self.delegated = [], [], []
        self.owner = object()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        prefix = b"; model.gcode\r\n"
        start = b" START_PRINT INITIAL_TOOL=2 ; a comment with T2\r\n"
        path = Path(folder.name) / "model.gcode"
        path.write_bytes(prefix + start + b"M83\nT2\n")
        job = path.open("r", encoding="utf-8", newline="")
        self.addCleanup(job.close)
        self.sd = SimpleNamespace(cmd_from_sd=True, work_handler_dispatch=self.owner, current_file=job,
                                  file_position=len(prefix), next_file_position=len(prefix + start),
                                  must_pause_work=False)
        self.script = "WAIT_TEMP_END\n" + self.phase + self.tail
        outer = self

        class Template:
            def run_gcode_from_command(self, context=None):
                outer.delegated.append(context)
                outer.scripts.append(self.render(context))

            def render(self, context):
                outer.contexts.append(context)
                return outer.script

        self.template = Template()
        self.box = SimpleNamespace(
            virtual_sdcard=self.sd, print_stats=SimpleNamespace(state="printing"),
            lifecycle=SimpleNamespace(current_dispatch=lambda: self.owner,
                                      _report_guard=lambda **kw: lambda: None),
            recovery=SimpleNamespace(paused_tool=None),
            _printer=SimpleNamespace(lookup_object=lambda name, default: SimpleNamespace(template=self.template)),
            gcode=SimpleNamespace(run_script_from_command=self.scripts.append, error=ValueError))
        self.printing = Printing(self.box)
        self.printing.bind_start_checkpoint()
        self.addCleanup(self.printing.unbind_start_checkpoint)

    def pause_in_prefix(self, script):
        self.scripts.append(script)
        if script.startswith(self.phase.rstrip("\n")):
            self.sd.must_pause_work = True
            self.box.recovery.paused_tool = SimpleNamespace(job=self.sd.current_file,
                position=self.sd.next_file_position, startup_tail=None, startup_blocked=False)

    def test_first_tool_pause_defers_only_captured_tail(self):
        self.box.gcode.run_script_from_command = self.pause_in_prefix
        original_cursor = self.sd.current_file.tell()
        context = {"params": {"INITIAL_TOOL": "2"}}
        self.template.run_gcode_from_command(context)
        self.assertEqual(self.contexts, [context])
        self.assertEqual(self.scripts, ["WAIT_TEMP_END", self.phase.rstrip("\n")])
        self.assertEqual(self.box.recovery.paused_tool.startup_tail, self.tail)
        self.assertFalse(self.box.recovery.paused_tool.startup_blocked)
        self.assertEqual(self.sd.current_file.tell(), original_cursor)

    def test_success_keeps_original_order_and_no_marker_runs_once(self):
        self.template.run_gcode_from_command({})
        self.assertEqual("\n".join(self.scripts), self.script)
        self.script = "; BOX_START_PRINT_EXTRUDE_MATERIAL\nWAIT_TEMP_END\n"
        self.scripts.clear()
        self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, [self.script])
        self.assertEqual(len(self.contexts), 2)

    def test_duplicate_or_malformed_marker_rejected_before_effects(self):
        for phase in (self.phase + self.phase, "BOX_START_PRINT_EXTRUDE_MATERIAL G28\n"):
            self.script = "WAIT_TEMP_END\n" + phase
            with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "standalone"):
                self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, [])

    def test_empty_or_unsupported_tail_is_never_dispatched_on_pause(self):
        self.box.gcode.run_script_from_command = self.pause_in_prefix
        for tail, expected in (("", ""), ("G28", None),
                               ("SET_VELOCITY_LIMIT ACCEL=8000\n" + self.tail, None)):
            self.script = self.phase + tail
            with self.subTest(tail=tail):
                self.sd.must_pause_work = False
                self.template.run_gcode_from_command({})
                pending = self.box.recovery.paused_tool
                self.assertEqual(pending.startup_tail, expected)
                self.assertIs(pending.startup_blocked, expected is None)
        self.assertEqual(self.scripts, [self.phase.rstrip("\n")] * 3)

    def test_no_matching_recovery_stops_the_worker_without_running_tail(self):
        def pause(script):
            self.pause_in_prefix(script)
            if self.box.recovery.paused_tool is not None:
                self.box.recovery.paused_tool.position += 1
        self.box.gcode.run_script_from_command = pause
        with self.assertRaisesRegex(ValueError, "paused before completing"):
            self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, ["WAIT_TEMP_END", self.phase.rstrip("\n")])
        self.assertIsNone(self.box.recovery.paused_tool.startup_tail)

    def test_non_sd_and_wrong_worker_delegate_original(self):
        context = {}
        self.sd.cmd_from_sd = False
        self.template.run_gcode_from_command(context)
        self.sd.cmd_from_sd = True
        self.sd.work_handler_dispatch = object()
        self.template.run_gcode_from_command(context)
        self.assertEqual(self.delegated, [context] * 2)
        self.assertEqual(self.scripts, [self.script] * 2)

    def test_unverified_nested_start_fails_closed_if_cfs_marker_present(self):
        self.sd.file_position, self.sd.next_file_position = self.sd.next_file_position, self.sd.next_file_position + 4
        with self.assertRaisesRegex(ValueError, "top-level SD"):
            self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, [])
        self.script = "WAIT_TEMP_END"
        self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, [self.script])

    def test_unreadable_sd_command_cannot_execute_start_effects(self):
        with patch("cfs.printing.open", side_effect=OSError("file replaced"), create=True):
            with self.assertRaisesRegex(ValueError, "top-level SD"):
                self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, [])

    def test_prefix_pause_skips_the_first_tool(self):
        def pause(script):
            self.scripts.append(script)
            self.sd.must_pause_work = True
        self.box.gcode.run_script_from_command = pause
        with self.assertRaisesRegex(ValueError, "paused before beginning"):
            self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, ["WAIT_TEMP_END"])

    def test_guard_failure_is_a_gcode_error_and_skips_the_first_tool(self):
        def fail_after_prefix():
            if self.scripts:
                raise RuntimeError("lifecycle stopped")
        self.box.lifecycle._report_guard = lambda **kw: fail_after_prefix
        with self.assertRaisesRegex(ValueError, "lifecycle stopped"):
            self.template.run_gcode_from_command({})
        self.assertEqual(self.scripts, ["WAIT_TEMP_END"])

    def test_bind_is_idempotent_and_unbind_preserves_other_hooks(self):
        hooked = self.template.run_gcode_from_command
        self.printing.bind_start_checkpoint()
        self.assertIs(self.template.run_gcode_from_command, hooked)
        self.printing.unbind_start_checkpoint()
        self.assertNotIn("run_gcode_from_command", vars(self.template))
        alternate = self.scripts.append
        self.template.run_gcode_from_command = alternate
        self.printing.bind_start_checkpoint()
        self.printing.unbind_start_checkpoint()
        self.assertIs(self.template.run_gcode_from_command, alternate)
        self.printing.bind_start_checkpoint()
        self.template.run_gcode_from_command = self.fail
        self.printing.unbind_start_checkpoint()
        self.assertEqual(self.template.run_gcode_from_command, self.fail)


if __name__ == "__main__":
    unittest.main()
