"""Early preparation uses the real activation path with all OS actions mocked."""
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.reshade_profiles import BUILTIN_PROFILES, ReshadeProfileService


class ProfilePreparationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manager = ProfileManager(Path(directory.name))
        self.profile = Profile(id="game", name="Game", target_process="game.exe", auto_scale=True)
        self.profile.graphics.reshade.enabled = True
        self.manager.config.profiles = [self.profile]
        self.manager.config.lossless_scaling_exe_path = "C:/Managed/LS/LosslessScaling.exe"
        self.manager.config.lossless_control_configured = True
        self.state = AppState()
        self.watcher = Mock(lossless_launch_generation=0)
        self.watcher.foreground_window_identity.return_value = (0, 0)
        self.watcher._visible_hwnd_for_pid.return_value = None
        self.watcher.window_identity_valid.return_value = True
        self.watcher.scaling_output_present.return_value = False
        self.running = False
        self.watcher.check_is_lossless_scaling_running.side_effect = lambda: self.running
        self.watcher.launch_lossless_scaling.side_effect = self.launch
        self.watcher.stop_lossless_scaling.side_effect = self.stop
        self.owner = AutomationController(self.manager, self.state, self.watcher,
                                          hotkey_trigger=Mock(return_value=True), overlay_indicator=Mock(), window_manager=Mock())
        self.owner.addon_configs.capture = Mock()
        self.owner.resolve_deployment_files = Mock(return_value=[])
        self.owner._desired_gpu_route = Mock(return_value={"lsGpuId": 1, "lsDisplayId": 1})
        self.owner.lossless_settings.gpu_route_changes_required = Mock(return_value=False)
        self.owner.deployment_manager.needs_change = Mock(return_value=True)
        self.owner.deployment_manager.runtime_packages_need_state = Mock(return_value=False)
        self.owner._apply_profile_transition = Mock(side_effect=self.apply)
        self.owner._trigger_profile_runtime_actions = Mock()
        self.service = self.owner.profile_preparation
        self.addCleanup(self.service.stop)
        # Most cases drive the real queue deterministically without a worker.
        self.service._worker = Mock()
        self.process = Mock()
        self.process.name.return_value = "game.exe"
        self.process.as_dict.return_value = {"pid": 42, "name": "game.exe", "exe": "C:/Games/game.exe", "create_time": 100.}
        self.process.is_running.return_value = True
        self.process.create_time.return_value = 100.
        self.addCleanup(patch.stopall)
        patch("companion.services.profile_preparation.psutil.process_iter", return_value=[self.process]).start()
        patch("companion.services.profile_preparation.psutil.Process", return_value=self.process).start()

    def launch(self, **_):
        self.running = True
        self.watcher.lossless_launch_generation += 1
        return True

    def stop(self):
        self.running = False
        return True

    def apply(self, _previous, profile, *_args, **_kwargs):
        self.state.current_active_profile = profile
        return False

    def run_pending(self):
        job, self.service._pending = self.service._pending, None
        self.assertIsNotNone(job)
        self.service._running_job = job
        try:self.service._prepare(*job)
        finally:self.service._running_job = None
        return job

    def window(self):
        self.watcher._visible_hwnd_for_pid.return_value = 82

    def test_pid_stages_assets_then_first_window_warms_without_scaling(self):
        self.service.poll()
        self.run_pending()
        self.owner.resolve_deployment_files.assert_called_once()
        self.assertEqual(self.owner.resolve_deployment_files.call_args.kwargs,
                         {"resolve_output_monitor": False, "provision_assets": False})
        self.owner._desired_gpu_route.assert_not_called()
        self.watcher.launch_lossless_scaling.assert_not_called()
        self.owner._apply_profile_transition.assert_not_called()
        self.service.poll()
        self.assertIsNone(self.service._pending)
        self.window()
        self.service.poll()
        self.run_pending()
        self.watcher.launch_lossless_scaling.assert_called_once_with(force=True)
        options = self.owner._apply_profile_transition.call_args.kwargs
        self.assertFalse(options["park_runtime"])
        self.assertFalse(options["trigger_runtime_actions"])
        self.assertFalse(options["notify_overlay"])
        self.assertFalse(options["provision_assets"])
        self.owner._trigger_profile_runtime_actions.assert_not_called()
        self.owner.hotkey_trigger.assert_not_called()
        self.watcher.focus_window_identity.assert_not_called()
        self.assertFalse(self.state.is_scaling_active)
        self.assertTrue(self.service.is_prepared(self.profile, 42, 82))
        self.service.poll()
        self.assertIsNone(self.service._pending)

    def test_idle_host_is_restarted_once_with_the_final_profile(self):
        self.running = True
        self.window()
        self.service.poll(); self.run_pending()
        self.watcher.stop_lossless_scaling.assert_called_once_with()
        self.watcher.launch_lossless_scaling.assert_called_once_with(force=True)
        self.service.poll()
        self.assertIsNone(self.service._pending)

    def test_prepared_manual_scale_keeps_host_loaded_and_still_confirms_the_hotkey(self):
        self.profile.auto_scale = False
        self.manager.config.override_lossless_hotkey = True
        self.window(); self.service.poll(); self.run_pending()
        self.owner._live_deployment_stale = Mock(return_value=False)
        self.owner._verify_gpu_after_scaling = Mock(return_value="confirmed")
        self.owner._wait_for_ls_ready = Mock(return_value=True)
        self.owner._confirm_scaling_state = Mock(return_value=True)
        self.watcher.get_foreground_window_info.return_value = SimpleNamespace(
            pid=42, hwnd=82, name="game.exe", exe_path="C:/Games/game.exe")
        self.assertTrue(self.owner.handle_override_hotkey())
        self.watcher.launch_lossless_scaling.assert_called_once()
        self.watcher.stop_lossless_scaling.assert_not_called()
        self.owner._apply_profile_transition.assert_called_once()
        self.owner.hotkey_trigger.assert_called_once()
        self.owner._confirm_scaling_state.assert_called_once()

    def test_background_warmup_preserves_focus_autoscale_for_the_prepared_process(self):
        self.window(); self.service.poll(); self.run_pending()
        self.owner._trigger_profile_runtime_actions.assert_not_called()
        self.owner.activate_profile(self.profile, "C:/Games/game.exe", source="process match",
                                    target_pid=42, target_hwnd=83)
        self.owner._trigger_profile_runtime_actions.assert_called_once_with(
            self.profile, reshade_swapped=False, target_pid=42, target_hwnd=83, suppress_auto_scale=False)

    def test_failed_stop_is_throttled_without_applying_or_relaunching(self):
        self.running = True
        self.watcher.stop_lossless_scaling.side_effect = lambda: False
        self.window(); self.service.poll(); self.run_pending()
        self.service.poll()
        self.assertIsNone(self.service._pending)
        self.watcher.stop_lossless_scaling.assert_called_once()
        self.watcher.launch_lossless_scaling.assert_not_called()
        self.owner._apply_profile_transition.assert_not_called()

    def test_real_worker_runs_both_stages_and_stops_without_touching_windows(self):
        self.service._worker = None
        assets, launched = threading.Event(), threading.Event()
        self.owner.resolve_deployment_files.side_effect = lambda *_a, **_kw: assets.set() or []
        def launch(**kwargs):
            result = self.launch(**kwargs)
            launched.set()
            return result
        self.watcher.launch_lossless_scaling.side_effect = launch
        try:
            self.service.poll()
            self.assertTrue(assets.wait(3))
            with self.owner._lock:pass  # complete the first stage's receipt
            self.window(); self.service.poll()
            self.assertTrue(launched.wait(3))
            with self.owner._lock:pass
            self.assertTrue(self.service.is_prepared(self.profile, 42, 82))
        finally:
            self.service.stop()
            self.service._worker.join(3)
        self.assertFalse(self.service._worker.is_alive())
        self.watcher.focus_window_identity.assert_not_called()
        self.owner.hotkey_trigger.assert_not_called()

    def test_active_scaling_and_maintenance_do_not_even_enumerate_processes(self):
        with patch("companion.services.profile_preparation.psutil.process_iter") as discover:
            for flag in ("is_scaling_active", "benchmark_mode_active", "update_in_progress", "gpu_mapping_in_progress"):
                setattr(self.state, flag, True)
                self.service.poll()
                setattr(self.state, flag, False)
            self.owner.profile_changes_blocked = lambda: True
            self.service.poll()
        discover.assert_not_called()

    def test_an_external_capture_is_protected_even_before_state_reconciliation(self):
        self.window(); self.service.poll()
        self.watcher.scaling_output_present.return_value = True
        self.run_pending()
        self.owner.resolve_deployment_files.assert_not_called()
        self.owner._apply_profile_transition.assert_not_called()
        self.watcher.stop_lossless_scaling.assert_not_called()

    def test_stale_requests_never_launch_or_apply(self):
        for change in ("exit", "pid_reused", "cancel", "active", "settings", "removed", "window_reused"):
            with self.subTest(change=change):
                self.setUpForStaleCase()
                if change == "exit":self.process.is_running.return_value = False
                elif change == "pid_reused":self.process.create_time.return_value = 101.
                elif change == "cancel":self.service.cancel()
                elif change == "active":self.state.is_scaling_active = True
                elif change == "settings":self.profile.custom_notes = "changed"
                elif change == "removed":self.manager.config.profiles = []
                elif change == "window_reused":self.watcher.window_identity_valid.return_value = False
                # Retain the already dequeued request to simulate a waiting worker.
                self.service._prepare(*self.stale_job)
                self.owner._apply_profile_transition.assert_not_called()
                self.watcher.launch_lossless_scaling.assert_not_called()

    def setUpForStaleCase(self):
        self.state.is_scaling_active = False
        self.profile.custom_notes = None
        self.manager.config.profiles = [self.profile]
        self.process.is_running.return_value = True
        self.process.create_time.return_value = 100.
        self.watcher.window_identity_valid.return_value = True
        self.service._finished.clear()
        self.service.cancel()
        self.window(); self.service.poll()
        self.stale_job, self.service._pending = self.service._pending, None

    def test_cancellation_while_stopping_ls_prevents_deployment_and_relaunch(self):
        self.running = True
        self.window()
        def stop_and_cancel():
            self.running = False
            self.service.cancel()
            return True
        self.watcher.stop_lossless_scaling.side_effect = stop_and_cancel
        self.service.poll(); self.run_pending()
        self.owner._apply_profile_transition.assert_not_called()
        self.watcher.launch_lossless_scaling.assert_not_called()

    def test_in_flight_request_is_not_queued_twice_and_failed_assets_are_throttled(self):
        self.service.poll()
        job, self.service._pending = self.service._pending, None
        self.service._running_job = job
        self.service.poll()
        self.assertIsNone(self.service._pending)
        self.service._running_job = None
        self.owner.resolve_deployment_files.side_effect = RuntimeError("missing model")
        self.service._prepare(*job)
        self.service.poll()
        self.assertIsNone(self.service._pending)

    def test_new_game_pid_takes_priority_over_an_existing_foreground_browser(self):
        browser = Profile(id="browser", name="Browser", target_process="chrome.exe")
        self.manager.config.profiles.append(browser)
        process = Mock()
        process.name.return_value = "chrome.exe"
        process.as_dict.return_value = {"pid": 50, "name": "chrome.exe", "exe": "C:/chrome.exe", "create_time": 200.}
        self.watcher.foreground_window_identity.return_value = (50, 90)
        with patch("companion.services.profile_preparation.psutil.process_iter", return_value=[process, self.process]):
            self.assertEqual(self.service.discover().profile_id, self.profile.id)

    def test_model_binding_during_activation_does_not_cancel_its_own_warmup(self):
        original = self.apply
        def bind_model(*args, **kwargs):
            self.profile.graphics.neural_render.runtime_asset_sha256 = "a"*64
            return original(*args, **kwargs)
        self.owner._apply_profile_transition.side_effect = bind_model
        self.window(); self.service.poll(); self.run_pending()
        self.assertTrue(self.service.is_prepared(self.profile, 42, 82))
        self.service.poll()
        self.assertIsNone(self.service._pending)


class StartupReadinessTests(unittest.TestCase):
    def controller(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        watcher = Mock()
        watcher.lossless_scaling_ui_ready.return_value = True
        owner = AutomationController(ProfileManager(Path(directory.name)), AppState(), watcher)
        return owner, watcher

    def test_warmed_instance_does_not_pay_another_four_seconds(self):
        owner, watcher = self.controller()
        watcher.lossless_scaling_instance.return_value = (42, 90.)
        with patch("companion.services.automation.time.time", return_value=100.), \
                patch("companion.services.automation.time.monotonic", return_value=50.), \
                patch("companion.services.automation.time.sleep") as sleep:
            self.assertTrue(owner._wait_for_ls_ready())
        sleep.assert_not_called()

    def test_partially_warmed_and_replaced_instances_keep_the_minimum_uptime(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                owner, watcher = self.controller()
                elapsed = [0.]
                watcher.lossless_scaling_instance.side_effect = lambda: ((43, 100.5) if replaced and elapsed[0] >= .5 else (42, 98.))
                with patch("companion.services.automation.time.time", side_effect=lambda: 100.+elapsed[0]), \
                        patch("companion.services.automation.time.monotonic", side_effect=lambda: 50.+elapsed[0]), \
                        patch("companion.services.automation.time.sleep", side_effect=lambda seconds: elapsed.__setitem__(0, elapsed[0]+seconds)):
                    self.assertTrue(owner._wait_for_ls_ready())
                self.assertEqual(elapsed[0], 4.5 if replaced else 2.)

    def test_old_process_must_still_have_a_responsive_ui(self):
        owner, watcher = self.controller()
        elapsed = [0.]
        watcher.lossless_scaling_instance.return_value = (42, 0.)
        watcher.lossless_scaling_ui_ready.side_effect = lambda pid: elapsed[0] >= 2.
        with patch("companion.services.automation.time.time", return_value=100.), \
                patch("companion.services.automation.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("companion.services.automation.time.sleep", side_effect=lambda s: elapsed.__setitem__(0, elapsed[0]+s)):
            self.assertTrue(owner._wait_for_ls_ready(timeout=3.))
        self.assertEqual(elapsed[0], 2.)

    def test_unresponsive_ui_times_out_even_with_an_old_process(self):
        owner, watcher = self.controller()
        elapsed = [0.]
        watcher.lossless_scaling_instance.return_value = (42, 0.)
        watcher.lossless_scaling_ui_ready.return_value = False
        with patch("companion.services.automation.time.time", return_value=100.), \
                patch("companion.services.automation.time.monotonic", side_effect=lambda: elapsed[0]), \
                patch("companion.services.automation.time.sleep", side_effect=lambda s: elapsed.__setitem__(0, elapsed[0]+s)):
            self.assertFalse(owner._wait_for_ls_ready(timeout=1.))


class CachedPreparationAssetsTests(unittest.TestCase):
    def test_background_resolution_does_not_retry_builtin_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = ProfileManager(Path(directory))
            profile = BUILTIN_PROFILES[0].model_copy(deep=True)
            manager.config.reshade_profiles = [profile]
            service = ReshadeProfileService(manager)
            with patch.object(service, "_ensure_builtin_profiles") as provision, \
                    patch.object(service, "_sync_profile_hdr_peak"), \
                    patch("companion.services.reshade_profiles.urllib.request.urlopen") as download:
                self.assertIsNone(service.config_path(profile.id, provision=False))
                with self.assertRaisesRegex(ValueError, "not provisioned"):
                    service.deployment_files(profile.id, provision=False)
            provision.assert_not_called()
            download.assert_not_called()
