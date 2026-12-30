import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import psutil

from companion.services.ls_inspector import LosslessScalingInspector


class LosslessScalingInspectorTests(unittest.TestCase):
    def test_confirmation_debug_snapshot_exposes_stale_evidence_and_log_paths(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "_candidate_log_files", return_value=[]):
            inspector.begin_scaling_confirmation(True)
            inspector._confirmation_requires_log = True
            snapshot = inspector.confirmation_debug_snapshot()
        self.assertEqual(snapshot["addonLogs"], [str(log)])
        self.assertEqual(snapshot["logs"], [])
        self.assertTrue(snapshot["requiresFreshLog"])
        self.assertEqual(snapshot["baselineSequence"], snapshot["currentSequence"])
        self.assertFalse(snapshot["stableOverlay"])
        self.assertIn("lastTarget", snapshot)

    def echo_inspector(self, history=""):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        log = root / "logs/LSAddonManager.log"
        log.parent.mkdir()
        log.write_text(history, encoding="utf-8")
        with patch.object(LosslessScalingInspector, "_candidate_log_files", return_value=[]):
            inspector = LosslessScalingInspector(lossless_exe_path=str(root / "LosslessScaling.exe"))
        return inspector, log

    @staticmethod
    def echo_line(status=2, *, error=0, stamp=None):
        stamp = stamp or datetime.now()
        return f"[{stamp.strftime('%H:%M:%S.%f')[:-3]}] [INFO] [Core] Scaling status {status} (window 0000000000211812, 1280x720 -> 3840x2160, resized 0, scale 3.00, error {error})\n"

    def test_echo_fresh_events_confirm_actual_target_then_stop(self):
        inspector, log = self.echo_inspector()
        identity = dict(pid=42, process_name="game.exe", exe_path="C:/game.exe", window_title="Game")
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)
        ), patch.object(inspector, "_echo_target_identity", return_value=identity):
            inspector.begin_scaling_confirmation(True)
            with log.open("a", encoding="utf-8") as stream:
                stream.write(self.echo_line())
            observation = inspector.probe_scaling_observation()
            self.assertTrue(observation["isActive"])
            self.assertEqual(observation["pid"], 42)
            self.assertEqual(observation["exePath"], "C:/game.exe")
            self.assertEqual(observation["hwnd"], 0x211812)
            self.assertEqual(observation["detectionSource"], "log_file")
            inspector.end_scaling_confirmation()
            inspector.begin_scaling_confirmation(False)
            self.assertIsNone(inspector.probe_scaling_state())
            with log.open("a", encoding="utf-8") as stream:
                stream.write(self.echo_line(0))
            self.assertFalse(inspector.probe_scaling_state())
            self.assertIsNone(inspector.inspect_current_scaling_target().hwnd)

    def test_foreground_detection_preserves_window_handle_for_overlay(self):
        with patch.object(LosslessScalingInspector, "_candidate_log_files", return_value=[]):
            inspector = LosslessScalingInspector()
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)
        ), patch(
            "companion.services.ls_inspector.user32"
        ) as windows, patch("companion.services.ls_inspector.psutil.Process") as process:
            windows.GetForegroundWindow.return_value = 82
            windows.GetWindowThreadProcessId.side_effect = lambda hwnd, pid: setattr(pid._obj, "value", 42)
            windows.GetWindowTextLengthW.return_value = 4
            windows.GetWindowTextW.side_effect = lambda hwnd, text, size: setattr(text, "value", "Game")
            process.return_value.name.return_value = "game.exe"
            process.return_value.exe.return_value = "C:/game.exe"
            inspector.inspect_current_scaling_target()
            observation = inspector.inspect_current_scaling_target().to_dict()
        self.assertEqual(observation["hwnd"], 82)
        self.assertEqual(observation["pid"], 42)

    def test_echo_history_and_replayed_stale_events_are_ignored(self):
        inspector, log = self.echo_inspector(self.echo_line())
        self.assertIsNone(inspector._log_state)
        log.write_text(self.echo_line(stamp=datetime.now() - timedelta(minutes=10)), encoding="utf-8")
        inspector._parse_echo_updates()
        self.assertIsNone(inspector._log_state)

    def test_echo_countdown_pause_and_addon_chatter_do_not_confirm(self):
        inspector, log = self.echo_inspector()
        with log.open("a", encoding="utf-8") as stream:
            stream.write(self.echo_line(3) + self.echo_line(1) + "[INFO] [Addon] Scaling started; PID=42\nNrEngine ready\n")
        self.assertFalse(inspector._parse_echo_updates())
        self.assertIsNone(inspector._log_state)

    def test_echo_same_size_rewrite_and_partial_event_are_handled(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "_echo_target_identity", return_value=dict(pid=42, process_name="game.exe")):
            line = self.echo_line()
            log.write_text(line[:-1], encoding="utf-8")
            self.assertFalse(inspector._parse_echo_updates())
            with log.open("a", encoding="utf-8") as stream:
                stream.write("\n")
            self.assertTrue(inspector._parse_echo_updates())
            self.assertTrue(inspector._log_state)
            log.write_text(self.echo_line(0), encoding="utf-8")
            self.assertTrue(inspector._parse_echo_updates())
            self.assertFalse(inspector._log_state)

    def test_echo_errors_or_invalid_target_cannot_confirm_activation(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "_echo_target_identity", return_value=None):
            log.write_text(self.echo_line(), encoding="utf-8")
            self.assertFalse(inspector._parse_echo_updates())
        with log.open("a", encoding="utf-8") as stream:
            stream.write(self.echo_line(error=3))
        inspector._parse_echo_updates()
        self.assertIs(inspector._log_state, False)

    def test_protected_game_can_confirm_without_executable_path(self):
        inspector, log = self.echo_inspector()

        def owner(hwnd, pid):
            pid._obj.value = 42
            return 1

        with patch("companion.services.ls_inspector.user32") as windows, \
                patch("companion.services.ls_inspector.psutil.Process") as process, \
                patch.object(inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)):
            windows.GetWindowThreadProcessId.side_effect = owner
            windows.GetWindowTextLengthW.return_value = 0
            process.return_value.name.return_value = "bf6.exe"
            process.return_value.exe.side_effect = psutil.AccessDenied(42)
            inspector.begin_scaling_confirmation(True)
            log.write_text(self.echo_line(), encoding="utf-8")
            event = inspector.probe_scaling_observation()
            self.assertTrue(event["isActive"])
            self.assertEqual((event["pid"], event["hwnd"], event["processName"]), (42, 0x211812, "bf6.exe"))
            self.assertIsNone(event["exePath"])
            process.return_value.name.return_value = "LosslessScaling.exe"
            self.assertIsNone(inspector._echo_target_identity(0x211812))
            process.return_value.name.side_effect = psutil.AccessDenied(42)
            with patch("companion.services.process_identity.windows_process_names", return_value={42: "bf6.exe"}):
                self.assertEqual(inspector._echo_target_identity(0x211812)["process_name"], "bf6.exe")

    def test_core_errors_explain_only_the_current_request_and_never_confirm_it(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)):
            inspector.begin_scaling_confirmation(True)
            log.write_text(self.echo_line(error=3) + self.echo_line(0), encoding="utf-8")
            self.assertFalse(inspector.probe_scaling_state())
            self.assertIn("error 3", inspector.confirmation_debug_snapshot()["confirmationIssue"])
            inspector.end_scaling_confirmation()
            inspector.begin_scaling_confirmation(True)
            self.assertIsNone(inspector.confirmation_debug_snapshot()["confirmationIssue"])
            with log.open("a", encoding="utf-8") as stream:
                stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                stream.write(f"[{stamp}] [ERROR] [Core] Scaling blocked. Select WGC.\n")
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertIn("Select WGC", inspector.confirmation_debug_snapshot()["confirmationIssue"])

    def test_echo_temporary_pause_does_not_release_active_session(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "_echo_target_identity", return_value=dict(pid=42, process_name="game.exe")):
            log.write_text(self.echo_line(), encoding="utf-8")
            inspector._parse_echo_updates()
            with log.open("a", encoding="utf-8") as stream:
                stream.write(self.echo_line(1))
            self.assertFalse(inspector._parse_echo_updates())
            self.assertTrue(inspector._log_state)

    def test_echo_log_does_not_block_overlay_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "LSAddonManager.log"
            log.write_text("Addon Manager starting\nApplySettings: scalingMode=0\n", encoding="utf-8")
            with patch("companion.services.ls_inspector.glob.glob", return_value=[str(log)]):
                inspector = LosslessScalingInspector()
                self.assertEqual(inspector._candidate_log_files(), [])
                inspector.begin_scaling_confirmation(True)
                with patch.object(inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)):
                    self.assertIsNone(inspector.probe_scaling_state())
                    self.assertTrue(inspector.probe_scaling_state())

    def test_restart_discards_old_addon_stop_before_confirming_default_overlay(self):
        inspector, log = self.echo_inspector()
        log.write_text(self.echo_line(0), encoding="utf-8")
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)
        ):
            self.assertTrue(inspector._parse_echo_updates())
            self.assertFalse(inspector._log_state)
            inspector.begin_scaling_confirmation(True)
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertIsNone(inspector.probe_scaling_state())
            # A ReShade/DLSS host may stop between monitor ticks. The new
            # process must not inherit its old state or log requirement.
            inspector.reset_runtime_state()
            inspector.begin_scaling_confirmation(True)
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertTrue(inspector.probe_scaling_state())

    def test_existing_log_history_is_not_replayed_as_current_state(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "LosslessScaling.log"
            log_path.write_text("Scaling started for window: Old Game\n", encoding="utf-8")
            inspector = LosslessScalingInspector(custom_log_path=str(log_path))

            self.assertIsNone(inspector.parse_log_updates())
            self.assertIsNone(inspector._log_state)

    def test_new_log_transitions_are_authoritative_over_overlay(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "LosslessScaling.log"
            log_path.write_text("", encoding="utf-8")
            inspector = LosslessScalingInspector(custom_log_path=str(log_path))

            with log_path.open("a", encoding="utf-8") as stream:
                stream.write("Scaling started; PID=42; Proc=game.exe\n")
            with patch.object(
                inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)
            ):
                self.assertTrue(inspector.probe_scaling_state())

            with log_path.open("a", encoding="utf-8") as stream:
                stream.write("Scaling stopped\n")
            with patch.object(
                inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)
            ):
                inspector.inspect_current_scaling_target(fallback_foreground=False)
                target = inspector.inspect_current_scaling_target(fallback_foreground=False)

            self.assertFalse(target.is_active)
            self.assertEqual(target.source, "log_file")
            self.assertTrue(inspector._overlay_stable_present)

    def test_scaling_transition_is_written_to_companion_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "LosslessScaling.log"
            log_path.write_text("", encoding="utf-8")
            inspector = LosslessScalingInspector(custom_log_path=str(log_path))

            with log_path.open("a", encoding="utf-8") as stream:
                stream.write("Scaling session: active; PID=42; Proc=game.exe\n")

            with self.assertLogs("LSCompanion.LSInspector", level="INFO") as logs:
                inspector.parse_log_updates()

            self.assertTrue(any("state=active" in message for message in logs.output))
            self.assertTrue(any("LosslessScaling.log" in message for message in logs.output))

    def test_existing_presentation_requires_a_new_event_when_event_log_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "LosslessScaling.log"
            log_path.write_text("", encoding="utf-8")
            inspector = LosslessScalingInspector(custom_log_path=str(log_path))
            with patch.object(
                inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)
            ):
                inspector.begin_scaling_confirmation(True)
                self.assertIsNone(inspector.probe_scaling_state())
                self.assertIsNone(inspector.probe_scaling_state())

                with log_path.open("a", encoding="utf-8") as stream:
                    stream.write("Started Lossless Scaling\n")
                self.assertTrue(inspector.probe_scaling_state())

            inspector.end_scaling_confirmation()

    def test_new_presentation_confirms_when_existing_log_stays_silent(self):
        inspector, log = self.echo_inspector()
        log.write_text(self.echo_line(0), encoding="utf-8")
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)
        ) as detect:
            self.assertTrue(inspector._parse_echo_updates())
            inspector.begin_scaling_confirmation(True)
            detect.return_value = (True, 123)
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertTrue(inspector.probe_scaling_state())
            inspector.end_scaling_confirmation()
            self.assertTrue(inspector.probe_scaling_state())

    def test_presentation_disappearance_confirms_stop_when_log_stays_silent(self):
        inspector, log = self.echo_inspector()
        log.write_text(self.echo_line(), encoding="utf-8")
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "_echo_target_identity", return_value=dict(pid=42, process_name="game.exe")
        ), patch.object(inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)) as detect:
            self.assertTrue(inspector._parse_echo_updates())
            inspector.begin_scaling_confirmation(False)
            detect.return_value = (False, None)
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertFalse(inspector.probe_scaling_state())
            inspector.end_scaling_confirmation()
            self.assertFalse(inspector.probe_scaling_state())

    def test_fresh_stop_event_is_not_overridden_by_new_presentation(self):
        inspector, log = self.echo_inspector()
        with patch.object(inspector, "_candidate_log_files", return_value=[]), patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)
        ) as detect:
            inspector.begin_scaling_confirmation(True)
            log.write_text(self.echo_line(0), encoding="utf-8")
            detect.return_value = (True, 123)
            self.assertFalse(inspector.probe_scaling_state())
            self.assertFalse(inspector.probe_scaling_state())

    def test_overlay_is_debounced_fallback_when_no_event_log_exists(self):
        inspector = LosslessScalingInspector(custom_log_path="missing.log")
        with patch.object(
            inspector, "detect_lossless_scaling_overlay_window", return_value=(True, 123)
        ):
            self.assertIsNone(inspector.probe_scaling_state())
            self.assertTrue(inspector.probe_scaling_state())


if __name__ == "__main__":
    unittest.main()
