from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.main import CompanionApplication
from companion.services.automation import AutomationController
from companion.services.ls_inspector import ScaledTargetInfo


class ScalingWindowObservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        manager = ProfileManager(Path(temporary.name) / "config")
        manager.config.minimize_other_windows_on_scale = True
        self.windows = Mock()
        state = AppState()
        self.automation = AutomationController(manager, state, window_manager=self.windows)
        self.app = SimpleNamespace(state=state, profile_manager=manager, automation=self.automation)

    def observe(self, **kwargs):
        CompanionApplication._observe_scaling_target(self.app, ScaledTargetInfo(**kwargs))

    def test_late_log_identity_reaches_minimizer_once_from_monitor_loop(self):
        with patch.object(self.automation, "reconcile_observed_scaling_state",
                          wraps=self.automation.reconcile_observed_scaling_state) as reconcile:
            self.observe(is_active=True, source="win32_window_hook", pid=99,
                         process_name="LosslessScaling.exe", hwnd=999)
            self.windows.minimize_others_on_target_monitor.assert_not_called()
            for _ in range(10):
                self.observe(is_active=True, source="log_file", pid=42, process_name="Game.exe", hwnd=456)
            self.assertEqual(reconcile.call_count, 2)
            self.windows.minimize_others_on_target_monitor.assert_called_once_with(456, target_pid=42)

    def test_foreground_overlay_never_replaces_a_confirmed_game(self):
        self.observe(is_active=True, source="log_file", pid=42, hwnd=456, process_name="bf6.exe")
        for name, pid, hwnd in [("NVIDIA Overlay.exe", 99, 999), ("bf6.exe", 42, 457)]:
            self.observe(is_active=True, source="win32_window_hook", pid=pid, hwnd=hwnd, process_name=name)
            target = self.app.state.current_scaled_target
            self.assertEqual((target["pid"], target["hwnd"], target["processName"]), (42, 456, "bf6.exe"))
        self.windows.minimize_others_on_target_monitor.assert_called_once()

    def test_new_window_requires_ls_evidence_and_live_ownership_even_with_minimize_disabled(self):
        self.app.profile_manager.config.minimize_other_windows_on_scale = False
        self.automation.process_watcher = Mock()
        check = self.automation.process_watcher.window_identity_valid
        check.side_effect = [False, True]
        self.observe(is_active=True, source="log_file", pid=42, hwnd=456)
        self.observe(is_active=True, source="log_file", pid=42, hwnd=500)
        self.assertEqual(self.app.state.scaling_target_hwnd, 456)
        self.observe(is_active=True, source="log_file", pid=42, hwnd=501)
        self.assertEqual(self.app.state.scaling_target_hwnd, 501)
        self.assertEqual(self.app.state.current_scaled_target["hwnd"], 501)
        check.assert_called_with(42, 501)
        self.windows.minimize_others_on_target_monitor.assert_not_called()

    def test_transient_output_loss_recovers_but_sustained_loss_ends_session(self):
        self.observe(is_active=True, source="log_file", pid=42, hwnd=456)
        with patch("companion.services.automation.time.monotonic", return_value=10) as now:
            self.observe(is_active=False, source="overlay_absent")
            self.assertTrue(self.app.state.is_scaling_active)
            self.assertEqual(self.app.state.current_scaled_target["pid"], 42)
            now.return_value = 11
            self.observe(is_active=True, source="overlay_window")
            now.return_value = 12
            self.observe(is_active=False, source="overlay_absent")
            self.assertTrue(self.app.state.is_scaling_active)
            now.return_value = 14
            self.observe(is_active=False, source="overlay_absent")
            self.assertFalse(self.app.state.is_scaling_active)

    def test_explicit_stop_exit_and_manual_hotkey_bypass_grace(self):
        for source in ("log_file", "process_state", "overlay_absent"):
            with self.subTest(source=source):
                self.observe(is_active=True, source="log_file", pid=42, hwnd=456)
                if source == "overlay_absent":
                    self.automation.observe_native_scaling_hotkey(42, 456)
                self.observe(is_active=False, source=source)
                self.assertFalse(self.app.state.is_scaling_active)

    def test_unknown_observation_cannot_stop_active_scaling(self):
        self.observe(is_active=True, source="log_file", pid=42, hwnd=456)
        self.observe(is_active=False, source="unknown")
        self.assertTrue(self.app.state.is_scaling_active)

    def test_changed_verified_source_is_applied_without_a_false_idle_transition(self):
        self.observe(is_active=True, source="log_file", pid=42, hwnd=456)
        self.observe(is_active=True, source="log_file", pid=43, hwnd=457)
        self.assertEqual(self.windows.minimize_others_on_target_monitor.call_count, 2)
        self.windows.minimize_others_on_target_monitor.assert_called_with(457, target_pid=43)

    def test_disabled_setting_does_not_add_source_polling(self):
        self.app.profile_manager.config.minimize_other_windows_on_scale = False
        with patch.object(self.automation, "reconcile_observed_scaling_state",
                          wraps=self.automation.reconcile_observed_scaling_state) as reconcile:
            for _ in range(10):
                self.observe(is_active=True, source="win32_window_hook", pid=99, hwnd=999)
            self.assertEqual(reconcile.call_count, 1)
        self.windows.minimize_others_on_target_monitor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
