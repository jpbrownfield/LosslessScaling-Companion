"""Confirmation failures must not become repeated toggle or profile-restart loops."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.overlay_indicator import OverlayIndicator, null_presenter
from companion.services.process_watcher import ProcessInfo
from companion.services.ls_inspector import LosslessScalingInspector


class ScalingRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manager = ProfileManager(Path(directory.name))
        self.default = Profile(id="native-default", name="Default", is_default=True)
        self.effects = Profile(id="effects", name="ReShade and DLSS 5", target_process="old-game.exe")
        self.effects.graphics.reshade.enabled = True
        self.effects.addon_config = {"addons": {"DLSSNR02": {"_enabled": True}}}
        self.manager.config.profiles = [self.default, self.effects]
        self.manager.config.override_lossless_hotkey = True
        self.manager.config.lossless_scaling_exe_path = "C:/LS/LosslessScaling.exe"
        self.state = AppState()
        self.state.current_active_profile = self.effects
        self.running = True
        self.events = []
        self.watcher = Mock(lossless_launch_generation=0)
        self.watcher.check_is_lossless_scaling_running.side_effect = lambda: self.running
        self.watcher.stop_lossless_scaling.side_effect = self.stop
        self.watcher.launch_lossless_scaling.side_effect = self.launch
        self.watcher.get_foreground_window_info.return_value = ProcessInfo(42, "game.exe", "C:/game.exe", "Game", 82)
        self.automation = AutomationController(self.manager, self.state, self.watcher,
            hotkey_trigger=Mock(side_effect=lambda **_: self.events.append("key") or True),
            gpu_router=Mock(), overlay_indicator=OverlayIndicator(presenter=null_presenter()))
        self.automation._live_deployment_stale = Mock(return_value=False)
        self.automation._runtime_providers = Mock(return_value=set())
        self.automation._verify_gpu_after_scaling = Mock(return_value="confirmed")
        self.automation._confirm_scaling_state = Mock(return_value=False)
        self.automation._wait_for_ls_ready = Mock(side_effect=lambda: self.events.append("ready") or True)
        self.automation.activate_profile = Mock(return_value=True)

    def test_hotkey_can_scale_after_host_rewrites_its_deployed_config(self):
        exe = self.manager.config_dir / "LosslessScaling.exe"
        exe.write_bytes(b"test host")
        self.manager.config.lossless_scaling_exe_path = str(exe)
        source = self.automation.addon_configs.materialize(self.default, reshade_enabled=False)
        files = [dict(relative_path="addons/config.json", source_path=str(source),
                      role="addon_manager_config", source_package="generated/echo-addon-config/default")]
        self.automation.resolve_deployment_files = Mock(return_value=files)
        self.automation._live_deployment_stale = AutomationController._live_deployment_stale.__get__(self.automation)
        self.automation._confirm_scaling_state.return_value = True

        def activate(*_args, **_kwargs):
            self.automation.deployment_manager.apply(
                profile_id=self.default.id, lossless_scaling_exe=str(exe), files=files)
            live = exe.parent / "addons/config.json"
            config = json.loads(live.read_text())
            config["addons"]["DLSSNR02"]["modelPath"] = str(exe.parent / "nvngx_dlssnr.dll")
            live.write_text(json.dumps(config, indent=4), encoding="utf-8")
            self.state.current_active_profile = self.default
            return True

        self.automation.activate_profile.side_effect = activate
        self.assertTrue(self.automation.handle_override_hotkey())
        self.automation.activate_profile.assert_called_once()
        self.assertEqual(self.events, ["key"])
        self.assertEqual(self.state.scaling_control_status["state"], "confirmed")
        self.assertEqual(self.automation.overlay_indicator._state.border.state, "active")

    def test_repeated_deployment_failure_clears_hotkey_border_without_toggling(self):
        self.automation._live_deployment_stale.return_value = True
        for _ in range(2):
            self.assertFalse(self.automation.handle_override_hotkey())
            self.assertEqual(self.state.scaling_control_status["state"], "error")
            self.assertIsNone(self.automation.overlay_indicator._state.border.state)
        self.automation.hotkey_trigger.assert_not_called()

    def test_foreground_hotkey_rejection_clears_pending_border(self):
        self.watcher.get_foreground_window_info.return_value = None
        self.assertFalse(self.automation.handle_override_hotkey())
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)
        self.automation.hotkey_trigger.assert_not_called()

    def test_foreground_hotkey_exception_clears_pending_border(self):
        self.automation.activate_profile.side_effect = OSError("deployment unavailable")
        with self.assertRaisesRegex(OSError, "deployment unavailable"):
            self.automation.handle_override_hotkey()
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)
        self.automation.hotkey_trigger.assert_not_called()

    def test_failed_profile_activation_does_not_attempt_scaling(self):
        self.automation.activate_profile.return_value = False
        self.assertFalse(self.automation.handle_override_hotkey())
        self.automation.hotkey_trigger.assert_not_called()
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)

    def test_failed_saved_addon_activation_does_not_attempt_scaling(self):
        self.automation.addon_configs.has_pending = Mock(side_effect=[True, False])
        self.automation.activate_profile.return_value = False
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="focus",
                                                   target_pid=42, target_hwnd=82))
        self.automation.hotkey_trigger.assert_not_called()

    def test_automatic_deployment_failure_clears_pending_border(self):
        self.automation._live_deployment_stale.return_value = True
        self.automation.overlay_indicator.set_border("pending", anchor_hwnd=82, immediate=True)
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="focus",
                                                   target_pid=42, target_hwnd=82))
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)
        self.automation.hotkey_trigger.assert_not_called()

    def test_unconfirmed_focus_activation_restarts_and_refreshes_before_retry(self):
        def refresh(*_args, **_kwargs):
            self.assertFalse(self.running)
            self.events.append("refresh")
            return True

        self.automation.activate_profile = Mock(side_effect=refresh)
        self.automation._confirm_scaling_state.side_effect = [False, True]
        self.assertTrue(self.automation.set_scaling(True, self.effects, reason="focus",
                        target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["key", "stop", "refresh", "launch", "ready", "key"])
        self.automation.activate_profile.assert_called_once_with(
            self.effects, force=True, suppress_auto_scale=True, for_scaling=True,
            target_pid=42, target_hwnd=82)
        self.assertFalse(self.automation._scaling_confirmation_failed)

    def test_unconfirmed_activation_does_not_retry_on_a_different_window(self):
        self.watcher.target_is_foreground.return_value = False
        self.automation.activate_profile = Mock()
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="focus",
                         target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["key", "stop"])
        self.automation.activate_profile.assert_not_called()
        self.assertFalse(self.automation._scaling_confirmation_failed)

    def test_unconfirmed_activation_restarts_at_most_once(self):
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="focus",
                         target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["key", "stop", "launch", "ready", "key"])
        self.assertTrue(self.automation._scaling_confirmation_failed)
        notices = [entry for entry in self.automation.overlay_indicator._state.current
               if entry.text.startswith("Auto-scaling failed.")]
        self.assertEqual(len(notices), 1)
        self.assertIn(self.state.scaling_control_status["message"], notices[0].text)
        self.assertIn("Scale Now", notices[0].text)
        self.assertAlmostEqual(notices[0].expires_at - notices[0].created_at, 10.0)

    def _start_with_overlay(self, observations, focus=False):
        self.automation._confirm_scaling_state = AutomationController._confirm_scaling_state.__get__(self.automation)
        self.automation.scaling_state_probe = Mock(side_effect=observations)
        if isinstance(focus, list):
            self.watcher.maintain_scaling_target_foreground.side_effect = focus
        else:
            self.watcher.maintain_scaling_target_foreground.return_value = focus
        return self.automation.set_scaling(True, self.effects, reason="manual", force=True,
                                           target_pid=42, target_hwnd=82)

    def test_overlay_focus_does_not_discard_ls_confirmation(self):
        self.assertTrue(self._start_with_overlay([
            {"isActive": True, "detectionSource": "log_file", "pid": 42, "hwnd": 82}]))
        self.assertEqual(self.events, ["key"])
        self.assertEqual((self.state.scaling_target_pid, self.state.scaling_target_hwnd), (42, 82))

    def test_foreground_helper_is_ignored_until_focus_returns(self):
        self.assertTrue(self._start_with_overlay([
            {"isActive": True, "detectionSource": "win32_window_hook", "pid": 91, "hwnd": 33},
            {"isActive": True, "detectionSource": "win32_window_hook", "pid": 42, "hwnd": 82}],
            focus=[False, True]))
        self.assertEqual(self.events, ["key"])
        self.assertEqual(self.automation.scaling_state_probe.call_count, 2)

    def test_focus_moves_between_foreground_check_and_probe(self):
        self.assertTrue(self._start_with_overlay([
            {"isActive": True, "detectionSource": "win32_window_hook", "pid": 91, "hwnd": 33},
            {"isActive": True, "detectionSource": "log_file", "pid": 42, "hwnd": 82}],
            focus=True))
        self.assertEqual(self.events, ["key"])

    def test_focus_timeout_never_sends_a_second_toggle_or_stops_ls(self):
        self.automation.FOCUS_GRACE_SECONDS = 0
        self.assertFalse(self._start_with_overlay([
            {"isActive": True, "detectionSource": "win32_window_hook", "pid": 91, "hwnd": 33}]))
        self.assertEqual(self.events, ["key"])
        self.assertIn("lost focus", self.state.scaling_control_status["message"])
        self.assertTrue(self.running)

    def test_game_replaces_window_while_confirmation_is_pending(self):
        self.watcher.window_identity_valid.return_value = True
        self.assertTrue(self._start_with_overlay([
            {"isActive": True, "detectionSource": "log_file", "pid": 42, "hwnd": 83}]))
        self.watcher.window_identity_valid.assert_called_once_with(42, 83)
        self.assertEqual(self.state.scaling_target_hwnd, 83)
        self.assertEqual(self.events, ["key"])

    def test_retry_toast_reports_startup_failure_instead_of_generic_timeout(self):
        self.automation._wait_for_ls_ready.side_effect = None
        self.automation._wait_for_ls_ready.return_value = False
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="manual",
                                                   target_pid=42, target_hwnd=82))
        notices = [line.text for line in self.automation.overlay_indicator._state.current
                   if line.text.startswith("Scaling failed.")]
        self.assertEqual(notices, ["Scaling failed. Lossless Scaling did not become ready after launch"])
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)

    def test_retry_toast_reports_last_confirmation_evidence_once(self):
        self.automation.scaling_state_probe = lambda: None
        self.automation.scaling_confirmation_diagnostics = Mock()
        self.automation._confirm_scaling_state.side_effect = lambda *_args, **_kwargs: (
            AutomationController._confirm_scaling_state(self.automation, True, timeout=0))
        for evidence, expected in (
            ({"confirmationIssue": "Lossless Scaling reported error 3."}, "reported error 3"),
            ({"logState": False, "baselineSequence": 1, "currentSequence": 2}, "stopped during startup"),
            ({"logState": False, "baselineSequence": 1, "currentSequence": 1}, "No LS start event"),
        ):
            with self.subTest(evidence=evidence):
                self.automation._reset_scaling_to_idle()
                self.automation.scaling_confirmation_diagnostics.return_value = evidence
                self.assertFalse(self.automation.set_scaling(True, self.effects, reason="manual",
                                                           target_pid=42, target_hwnd=82))
                notices = [line.text for line in self.automation.overlay_indicator._state.current
                           if line.text.startswith("Scaling failed.")]
                self.assertEqual(len(notices), 1)
                self.assertIn(expected, notices[0])
                self.assertIn(expected, self.state.scaling_control_status["message"])

    def test_unconfirmed_activation_does_not_launch_if_refresh_fails(self):
        self.automation.activate_profile.return_value = False
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="focus",
                         target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["key", "stop"])
        self.assertTrue(self.automation._scaling_confirmation_failed)

    def test_unconfirmed_activation_rechecks_focus_after_startup_before_retrying(self):
        self.watcher.target_is_foreground.side_effect = [True, False]
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason="manual",
                         target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["key", "stop", "launch", "ready"])
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.assertEqual(self.state.scaling_control_status["state"], "idle")
        self.assertTrue(any("changed or lost focus" in line.text
                            for line in self.automation.overlay_indicator._state.current))
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)

    def test_browser_start_rechecks_focus_before_moving_a_window_after_cold_launch(self):
        self.running = False
        self.default.native_scaling_settings["OutputDisplayId"] = "1"
        self.watcher.maintain_scaling_target_foreground.return_value = False
        self.automation.window_manager = Mock()
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="browser_video",
                                                     target_pid=42, target_hwnd=82))
        self.assertEqual(self.events, ["launch", "ready"])
        self.automation.window_manager.move_window_to_display.assert_not_called()
        self.watcher.focus_window_identity.assert_not_called()
        self.assertEqual(self.state.scaling_control_status["state"], "idle")

    def test_retry_can_restore_focus_from_lossless_scaling_after_startup(self):
        self.watcher.maintain_scaling_target_foreground.return_value = True
        self.watcher.target_is_foreground.side_effect = [True, True]
        self.automation._confirm_scaling_state.side_effect = [False, True]
        self.assertTrue(self.automation.set_scaling(True, self.effects, reason="manual",
                        target_pid=42, target_hwnd=82))
        self.watcher.maintain_scaling_target_foreground.assert_called_once_with(42, 82)
        self.assertEqual(self.events, ["key", "stop", "launch", "ready", "key"])

    def stop(self):
        self.events.append("stop")
        self.running = False
        return True

    def launch(self, **_):
        self.events.append("launch")
        self.running = True
        self.watcher.lossless_launch_generation += 1
        return True

    def fail_start(self, reason="manual"):
        self.assertFalse(self.automation.set_scaling(True, self.effects, reason=reason,
            target_pid=42, target_hwnd=82))
        self.assertTrue(self.automation._scaling_confirmation_failed)
        self.assertEqual(self.events, ["key", "stop", "launch", "ready", "key"])

    def assert_silent_log_activation_confirms(self, reason):
        log = self.manager.config_dir / "LosslessScaling.log"
        log.write_text("", encoding="utf-8")
        inspector = LosslessScalingInspector(custom_log_path=str(log))
        self.automation.scaling_state_probe = inspector.probe_scaling_observation
        self.automation.scaling_confirmation_begin = inspector.begin_scaling_confirmation
        self.automation.scaling_confirmation_end = inspector.end_scaling_confirmation
        self.automation._confirm_scaling_state = AutomationController._confirm_scaling_state.__get__(self.automation)
        with patch.object(inspector, "detect_lossless_scaling_overlay_window", return_value=(False, None)) as detect, \
                patch("companion.services.ls_inspector.user32") as windows, \
                patch("companion.services.ls_inspector.psutil.Process") as process:
            windows.GetForegroundWindow.return_value = 82
            windows.GetWindowThreadProcessId.side_effect = lambda hwnd, pid: setattr(pid._obj, "value", 42)
            windows.GetWindowTextLengthW.return_value = 4
            windows.GetWindowTextW.side_effect = lambda hwnd, text, size: setattr(text, "value", "Game")
            process.return_value.name.return_value = "game.exe"
            process.return_value.exe.return_value = "C:/game.exe"

            def activate(**_):
                self.events.append("key")
                detect.return_value = (True, 123)
                return True

            self.automation.hotkey_trigger = Mock(side_effect=activate)
            self.assertTrue(self.automation.set_scaling(True, self.effects, reason=reason,
                            target_pid=42, target_hwnd=82))
        self.assertTrue(self.state.is_scaling_active)
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.assertEqual(self.state.scaling_control_status["state"], "confirmed")
        self.assertEqual(self.events, ["key"])

    def test_auto_scale_confirms_new_presentation_even_when_event_log_is_silent(self):
        self.assert_silent_log_activation_confirms("focus")

    def test_override_hotkey_confirms_new_presentation_even_when_event_log_is_silent(self):
        self.assert_silent_log_activation_confirms("override_hotkey")

    def test_failure_pauses_later_automatic_requests_across_profiles_and_targets(self):
        self.fail_start("focus")
        self.events.clear()
        for reason in ("focus", "browser_video", "process_lasso_performance_mode:game"):
            for profile, pid in ((self.effects, 42), (self.default, 43)):
                with self.subTest(reason=reason, profile=profile.id):
                    self.assertFalse(self.automation.set_scaling(True, profile, reason=reason,
                        target_pid=pid, target_hwnd=82, force=True))
        self.assertEqual(self.events, [])
        self.assertEqual(self.state.scaling_control_status["state"], "error")
        for reason in ("display_gpu_handoff", "display_gpu_handoff_recovery", "profile_edit"):
            self.assertFalse(self.automation.set_scaling(True, self.default, reason=reason, force=True))
        self.assertEqual(self.events, [])

    def test_default_hotkey_after_effects_failure_stops_before_applying_and_restarting(self):
        self.fail_start()
        self.events.clear()

        def apply(profile, *_args, **_kwargs):
            self.assertFalse(self.running, "the ambiguous host must be stopped before Default is applied")
            self.events.append("apply Default")
            self.state.current_active_profile = profile

        self.automation.activate_profile = Mock(side_effect=apply)
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.handle_override_hotkey())
        self.assertEqual(self.events, ["stop", "apply Default", "launch", "ready", "key"])
        self.assertEqual(self.automation.activate_profile.call_args.args[0].id, self.default.id)
        self.assertTrue(self.state.is_scaling_active)
        self.assertFalse(self.automation._scaling_confirmation_failed)

    def test_second_failed_explicit_attempt_pauses_again_without_recursive_recovery(self):
        self.fail_start()
        self.events.clear()
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["stop", "launch", "ready", "key", "stop", "launch", "ready", "key"])
        self.assertTrue(self.automation._scaling_confirmation_failed)
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="focus", force=True))
        self.assertEqual(self.events.count("key"), 2)

    def configure_rebuild(self):
        self.manager.config.lossless_source_exe_path = "C:/Steam/LS/LosslessScaling.exe"
        self.manager.managed_runtime = Mock()
        self.deployment_ready = False

        def rebuild(*_args):
            self.events.append("rebuild")
            self.deployment_ready = False

        def apply(*_args, **_kwargs):
            self.events.append("apply")
            self.deployment_ready = True
            return True

        self.manager.managed_runtime.rebuild.side_effect = rebuild
        self.automation.activate_profile = Mock(side_effect=apply)
        self.automation.resolve_deployment_files = Mock(return_value=[])
        self.automation.deployment_manager = Mock()
        self.automation.deployment_manager.needs_change.side_effect = lambda *_a, **_k: not self.deployment_ready

    def three_failed_starts(self):
        for _ in range(3):
            self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.automation._consecutive_failed_starts, 3)

    def test_three_failed_starts_rebuild_on_next_explicit_request_once_per_streak(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.manager.managed_runtime.rebuild.assert_not_called()
        self.events.clear()
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="focus", force=True))
        self.assertEqual(self.events, [])
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["stop", "rebuild", "apply", "launch", "ready", "key",
                           "stop", "apply", "launch", "ready", "key"])
        self.manager.managed_runtime.rebuild.assert_called_once()
        self.events.clear()
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["stop", "launch", "ready", "key", "stop", "apply", "launch", "ready", "key"])
        self.manager.managed_runtime.rebuild.assert_called_once()
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.automation._consecutive_failed_starts, 0)
        self.assertFalse(self.automation._clone_rebuild_attempted)

    def test_stopping_does_not_rebuild_or_erase_three_failed_starts(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.events.clear()
        self.assertTrue(self.automation.set_scaling(False, reason="manual"))
        self.assertEqual(self.events, ["stop"])
        self.assertEqual(self.automation._consecutive_failed_starts, 3)
        self.events.clear()
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["rebuild", "apply", "launch", "ready", "key",
                           "stop", "apply", "launch", "ready", "key"])

    def test_failed_stop_or_rebuild_never_launches_or_emits_a_key(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.events.clear()
        self.watcher.stop_lossless_scaling.side_effect = lambda: False
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.manager.managed_runtime.rebuild.assert_not_called()
        self.assertEqual(self.events, [])
        self.watcher.stop_lossless_scaling.side_effect = self.stop
        self.manager.managed_runtime.rebuild.side_effect = OSError("clone locked")
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["stop"])
        self.assertTrue(self.automation._scaling_confirmation_failed)
        self.assertTrue(self.automation._clone_rebuild_attempted)

    def test_rebuild_requires_profile_deployment_before_any_launch(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.events.clear()
        self.automation.deployment_manager.needs_change.side_effect = None
        self.automation.deployment_manager.needs_change.return_value = True
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["stop", "rebuild", "apply"])
        self.assertTrue(self.automation._clone_rebuild_pending)

    def test_foreground_recovery_applies_selected_profile_once(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.events.clear()
        self.automation.activate_profile.reset_mock()
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.handle_override_hotkey())
        self.assertEqual(self.events, ["stop", "rebuild", "apply", "launch", "ready", "key"])
        self.automation.activate_profile.assert_called_once()
        self.assertEqual(self.automation.activate_profile.call_args.args[0].id, self.default.id)

    def test_success_resets_streak_and_controlled_tests_do_not_count(self):
        self.fail_start()
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.automation._consecutive_failed_starts, 0)
        self.automation._consecutive_failed_starts = 2
        self.automation._clone_rebuild_attempted = True
        self.automation.reconcile_observed_scaling_state(True)
        self.assertEqual(self.automation._consecutive_failed_starts, 0)
        self.assertFalse(self.automation._clone_rebuild_attempted)
        self.automation._verifying_route = True
        self.automation._record_scaling_failure(True)
        self.assertEqual(self.automation._consecutive_failed_starts, 0)

    def test_startup_failure_counts_without_sending_a_toggle(self):
        self.running = False
        self.watcher.launch_lossless_scaling.side_effect = lambda **_: False
        for index in range(3):
            self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
            self.assertEqual(self.automation._consecutive_failed_starts, index + 1)
        self.automation.hotkey_trigger.assert_not_called()

    def test_controlled_test_cannot_trigger_a_clone_rebuild(self):
        self.configure_rebuild()
        self.three_failed_starts()
        self.events.clear()
        self.automation._verifying_route = True
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="route_test", force=True))
        self.manager.managed_runtime.rebuild.assert_not_called()
        self.assertEqual(self.events, ["stop", "launch", "ready", "key"])
        self.assertEqual(self.automation._consecutive_failed_starts, 3)

    def test_debug_rebuild_stops_active_scaling_and_leaves_profile_ready_for_next_start(self):
        self.configure_rebuild()
        self.state.is_scaling_active = True
        self.state.scaling_target_pid, self.state.scaling_target_hwnd = 42, 82
        saved = self.manager.config.model_dump()
        result = self.automation.rebuild_cloned_installation()
        self.assertTrue(result["settingsPreserved"])
        self.assertEqual(self.events, ["stop", "rebuild"])
        self.assertFalse(self.state.is_scaling_active)
        self.assertIsNone(self.state.scaling_target_pid)
        self.assertTrue(self.automation._clone_rebuild_pending)
        self.assertEqual(self.manager.config.model_dump(), saved)
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.events.clear()
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.set_scaling(True, self.default, reason="manual", force=True))
        self.assertEqual(self.events, ["apply", "launch", "ready", "key"])

    def test_debug_rebuild_refuses_busy_work_and_preserves_files_if_stop_fails(self):
        self.configure_rebuild()
        for flag in ("update_in_progress", "benchmark_mode_active", "gpu_mapping_in_progress"):
            setattr(self.state, flag, True)
            with self.subTest(flag=flag), self.assertRaises(RuntimeError):
                self.automation.rebuild_cloned_installation()
            setattr(self.state, flag, False)
        self.assertEqual(self.events, [])
        self.watcher.stop_lossless_scaling.side_effect = lambda: False
        with self.assertRaisesRegex(RuntimeError, "Could not stop"):
            self.automation.rebuild_cloned_installation()
        self.manager.managed_runtime.rebuild.assert_not_called()
        self.assertTrue(self.automation._scaling_confirmation_failed)

    def test_confirmation_timeout_is_written_to_live_and_persistent_logs_with_evidence(self):
        import logging
        from companion.services.runtime_logging import configure_runtime_logging, runtime_log_buffer
        root = logging.getLogger()
        previous = list(root.handlers)
        path = configure_runtime_logging(self.manager.config_dir)
        try:
            before = runtime_log_buffer().snapshot()
            self.automation.scaling_state_probe = lambda: None
            self.automation.scaling_confirmation_diagnostics = lambda: {"requiresFreshLog": True, "currentSequence": 0}
            self.automation._confirm_scaling_state.side_effect = lambda *_args, **_kwargs: AutomationController._confirm_scaling_state(
                self.automation, True, timeout=0.001)
            self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual", force=True))
            entries = runtime_log_buffer().snapshot(before["cursor"], before["session"])["entries"]
            errors = [item["message"] for item in entries if item["level"] == "ERROR"]
            self.assertTrue(any("Scaling not confirmed" in item and "last observation=None" in item for item in errors))
            self.assertTrue(any("requiresFreshLog" in item for item in errors))
            self.assertIn("Scaling not confirmed", path.read_text(encoding="utf-8"))
            self.assertEqual(self.state.scaling_control_status["state"], "error")
        finally:
            for handler in list(root.handlers):
                if handler not in previous and getattr(handler, "baseFilename", None) == str(path):
                    root.removeHandler(handler)
                    handler.close()

    def test_failed_or_exceptional_recovery_stop_never_emits_another_toggle(self):
        for outcome in (False, OSError("process unavailable")):
            with self.subTest(outcome=outcome):
                self.automation._scaling_confirmation_failed = True
                self.watcher.stop_lossless_scaling.side_effect = outcome if isinstance(outcome, Exception) else None
                self.watcher.stop_lossless_scaling.return_value = False
                self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual"))
                self.automation.hotkey_trigger.assert_not_called()
                self.assertTrue(self.automation._scaling_confirmation_failed)
                self.assertEqual(self.state.scaling_control_status["state"], "error")

    def test_stop_after_ambiguous_start_does_not_send_a_toggle_even_when_state_says_idle(self):
        self.automation._scaling_confirmation_failed = True
        self.assertTrue(self.automation.set_scaling(False, reason="manual"))
        self.assertEqual(self.events, ["stop"])
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.automation.hotkey_trigger.assert_not_called()

    def test_profile_change_launch_waits_once_and_uses_cold_start_confirmation_timeout(self):
        self.watcher.lossless_launch_generation = 1
        self.automation._confirm_scaling_state.return_value = True
        self.assertTrue(self.automation.set_scaling(True, self.default, reason="manual"))
        self.assertEqual(self.events, ["ready", "key"])
        self.assertEqual(self.automation._confirm_scaling_state.call_args.kwargs["timeout"], 15)
        self.state.mark_scaling_toggled(False)
        self.events.clear()
        self.assertTrue(self.automation.set_scaling(True, self.default, reason="manual"))
        self.assertEqual(self.events, ["key"])
        self.assertEqual(self.automation._confirm_scaling_state.call_args.kwargs["timeout"], 5)

    def test_profile_restart_that_does_not_become_ready_cannot_send_the_scale_key(self):
        self.watcher.lossless_launch_generation = 1
        self.automation._wait_for_ls_ready.return_value = False
        self.automation._wait_for_ls_ready.side_effect = None
        self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual"))
        self.automation.hotkey_trigger.assert_not_called()
        self.automation._confirm_scaling_state.assert_not_called()

    def test_fresh_native_activation_resolves_the_failure_without_forcing_a_restart(self):
        self.automation._scaling_confirmation_failed = True
        self.automation._failed_scaling_expected_active = True
        self.automation.reconcile_observed_scaling_state(True, {"pid": 42, "hwnd": 82,
            "processName": "game.exe", "detectionSource": "log_file"})
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.assertTrue(self.state.is_scaling_active)
        self.assertEqual(self.events, [])

    def test_automatic_start_finishing_during_manual_preparation_does_not_toggle_again(self):
        def prepare(*_args, **_kwargs):
            self.state.is_scaling_active = True
            self.state.scaling_target_pid, self.state.scaling_target_hwnd = 42, 82
            return True
        self.automation.activate_profile.side_effect = prepare
        self.assertTrue(self.automation.handle_override_hotkey())
        self.automation.hotkey_trigger.assert_not_called()
        self.assertEqual(self.automation.overlay_indicator._state.border.state, "active")

    def test_late_overlay_cannot_adopt_explorer_after_a_failed_game_start(self):
        self.assertFalse(self.automation.set_scaling(
            True, self.default, reason="override_hotkey", target_pid=42, target_hwnd=82))
        self.assertEqual(self.automation._pending_scaling_target, (42, 82))
        self.manager.config.minimize_other_windows_on_scale = True
        self.automation.window_manager = Mock()
        self.watcher.recent_unscaled_foreground_target.return_value = ProcessInfo(
            99, "explorer.exe", "C:/Windows/explorer.exe", "Files", 999)
        self.automation.reconcile_observed_scaling_state(True, {
            "pid": 99, "hwnd": 999, "processName": "explorer.exe",
            "detectionSource": "win32_window_hook"})
        self.assertTrue(self.state.is_scaling_active)
        self.assertIsNone(self.state.scaling_target_pid)
        self.assertFalse(self.state.scaling_target_verified_for_minimization)
        self.automation.window_manager.minimize_others_on_target_monitor.assert_not_called()
        self.watcher.recent_unscaled_foreground_target.assert_not_called()
        self.assertIsNone(self.automation.overlay_indicator._state.border.state)
        self.automation.reconcile_observed_scaling_state(True, {
            "pid": 42, "hwnd": 82, "processName": "game.exe", "detectionSource": "log_file"})
        self.assertEqual(self.state.scaling_target_pid, 42)
        self.automation.window_manager.minimize_others_on_target_monitor.assert_called_once_with(82, target_pid=42)

    def test_held_modifiers_defer_without_emitting_or_recording_an_ambiguous_toggle(self):
        self.automation.hotkey_trigger = None
        with patch("companion.services.automation.InputSimulator.wait_for_hotkey_release", return_value=False), \
                patch("companion.services.automation.InputSimulator.trigger_hotkey") as trigger:
            self.assertFalse(self.automation.set_scaling(True, self.default, reason="manual"))
        trigger.assert_not_called()
        self.assertFalse(self.automation._scaling_confirmation_failed)
        self.assertIn("Release Ctrl", self.state.scaling_control_status["message"])

    def test_focus_is_checked_again_after_waiting_for_key_release(self):
        self.automation.hotkey_trigger = None
        self.watcher.maintain_scaling_target_foreground.return_value = False
        with patch("companion.services.automation.InputSimulator.wait_for_hotkey_release", return_value=True), \
                patch("companion.services.automation.InputSimulator.trigger_hotkey") as trigger:
            self.assertFalse(self.automation.set_scaling(
                True, self.default, reason="manual", target_pid=42, target_hwnd=82))
        trigger.assert_not_called()

    def test_failed_deactivation_also_pauses_automatic_handoffs_until_idle_is_observed(self):
        self.state.is_scaling_active = True
        self.state.scaling_target_pid, self.state.scaling_target_hwnd = 42, 82
        self.assertFalse(self.automation.set_scaling(False, self.effects,
            reason="display_gpu_handoff", force=True))
        self.assertTrue(self.automation._scaling_confirmation_failed)
        self.assertFalse(self.automation.set_scaling(False, self.default,
            reason="display_gpu_handoff", force=True))
        self.assertEqual(self.events, ["key"])
        self.automation.reconcile_observed_scaling_state(True, {"pid": 42, "hwnd": 82,
            "processName": "game.exe", "detectionSource": "log_file"})
        self.assertTrue(self.automation._scaling_confirmation_failed)
        self.automation.reconcile_observed_scaling_state(False)
        self.assertFalse(self.automation._scaling_confirmation_failed)
