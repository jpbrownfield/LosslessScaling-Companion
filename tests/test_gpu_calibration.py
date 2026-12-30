"""GPU calibration drills: identify LS GPU indices via the benchmark workload.

Covers AutomationController.calibrate_gpu_map without touching real
hardware: single-GPU short-circuit, missing-tool errors, scaling-active
refusal, and a two-GPU success path that persists the calibrated map.
"""
import tempfile
import copy
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.gpu_router import GpuRouter
from companion.services.ls_settings import LosslessSettingsXml


def bind_live_title(settings):
    """Mock settings still resolve titles like the real reader."""
    settings.resolve_live_title = LosslessSettingsXml.resolve_live_title
    return settings


RTX_3090 = r"PCI\VEN_10DE&DEV_2203&SUBSYS_50901462"
RTX_5050 = r"PCI\VEN_10DE&DEV_2D83&SUBSYS_53811462"


def two_gpu_inventory():
    return {
        "gpus": [
            {"deviceId": RTX_3090, "name": "NVIDIA GeForce RTX 3090 Ti",
             "vendor": "NVIDIA", "lsGpuId": 1,
             "connectedDisplays": ["Generic PnP Monitor"]},
            {"deviceId": RTX_5050, "name": "NVIDIA GeForce RTX 5050",
             "vendor": "NVIDIA", "lsGpuId": 2,
             "connectedDisplays": ["Alienware AW2725Q"]},
        ],
        "displays": [
            {"deviceName": r"\\.\DISPLAY1", "name": "Generic PnP Monitor",
             "deviceId": RTX_3090, "gpuDeviceId": RTX_3090,
             "lsDisplayId": 1, "primary": True},
            {"deviceName": r"\\.\DISPLAY2", "name": "Alienware AW2725Q",
             "deviceId": RTX_5050, "gpuDeviceId": RTX_5050,
             "lsDisplayId": 2, "primary": False},
        ],
    }


def one_gpu_inventory():
    inventory = two_gpu_inventory()
    return {"gpus": inventory["gpus"][:1], "displays": inventory["displays"][:1]}


def make_automation(inventory):
    manager = ProfileManager(Path(tempfile.mkdtemp()))
    router = GpuRouter(
        lambda: [{"deviceName": d["deviceName"], "name": d["name"],
                  "deviceId": d["deviceId"], "primary": d.get("primary", False)}
                 for d in inventory["displays"]],
        lambda hwnd: r"\\.\DISPLAY1",
    )
    state = AppState()
    watcher = Mock()
    watcher.check_is_lossless_scaling_running.return_value = False
    watcher.stop_lossless_scaling.return_value = True
    watcher.launch_lossless_scaling.return_value = True
    settings = bind_live_title(Mock())
    def live_settings():
        snapshot = copy.deepcopy(settings.read.return_value)
        if isinstance(snapshot, dict) and settings.update_gpu_route.call_args:
            title, gpu, display = settings.update_gpu_route.call_args.args
            for row in snapshot.get('profiles', []):
                if row['Title'] == title:
                    row.update(PreferredGpuId=str(gpu), OutputDisplayId=str(display))
        return snapshot
    settings.read.side_effect = live_settings
    automation = AutomationController(
        manager, state, watcher, gpu_router=router, lossless_settings=settings,
    )
    automation.deployment_manager = Mock()
    automation.deployment_manager.needs_change.return_value = False
    automation.window_manager = Mock()
    automation.window_manager.move_window_to_display.return_value = True
    router._window_device_resolver = lambda hwnd: (
        automation.window_manager.move_window_to_display.call_args.args[1]
        if automation.window_manager.move_window_to_display.call_args else r'\\.\DISPLAY1')
    watcher.scaling_output_display.side_effect = lambda: router._window_device_resolver(9876)
    automation.activate_profile = Mock()
    automation.set_scaling = Mock(return_value=True)
    automation._wait_for_ls_ready = Mock(return_value=True)
    return automation, manager, state, watcher, settings


def settings_snapshot(manager):
    default = next(
        (item for item in manager.config.profiles if item.is_default),
        manager.config.profiles[0],
    )
    title = (getattr(default, "lossless_profile_title", None)
             or getattr(default, "name", None) or "Default")
    return {"profiles": [{"Title": title, "PreferredGpuId": "1",
                           "OutputDisplayId": "1"}]}


class CalibrateGpuMapTests(unittest.TestCase):
    def test_single_gpu_returns_unnecessary_without_launching(self):
        inventory = one_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        automation.gpu_router = GpuRouter(lambda: [], lambda hwnd: None)
        with patch.object(GpuRouter, "detect", return_value=inventory):
            with patch("subprocess.Popen") as popen:
                result = automation.calibrate_gpu_map("C:/tools/LSBenchmark.exe")
        self.assertEqual(result["state"], "unnecessary")
        popen.assert_not_called()

    def test_scaling_active_refuses_calibration(self):
        inventory = two_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        state.is_scaling_active = True
        with patch.object(GpuRouter, "detect", return_value=inventory):
            with self.assertRaisesRegex(RuntimeError, "Stop the current scaling"):
                automation.calibrate_gpu_map("C:/tools/LSBenchmark.exe")

    def test_missing_presentmon_raises(self):
        inventory = two_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        automation.presentmon_provider = lambda: None
        workload = Path(tempfile.mkdtemp()) / "LSBenchmark.exe"
        workload.write_bytes(b"fake")
        with patch.object(GpuRouter, "detect", return_value=inventory):
            with self.assertRaisesRegex(RuntimeError, "PresentMon"):
                automation.calibrate_gpu_map(workload)

    def test_two_gpu_success_persists_map_and_restores_route(self):
        inventory = two_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        automation.presentmon_provider = lambda: Path("C:/tools/PresentMon.exe")
        workload = Path(tempfile.mkdtemp()) / "LSBenchmark.exe"
        workload.write_bytes(b"fake")
        settings.read.return_value = settings_snapshot(manager)
        settings.update_gpu_route.return_value = True
        # Both slots produce frames, but each renders on a different GPU.
        automation._verify_active_route = Mock(return_value=True)
        def current_report():
            if not settings.update_gpu_route.call_args:
                return None
            slot = settings.update_gpu_route.call_args.args[1]
            return {"device": {"vendorId": 0x10DE,
                               "deviceId": 0x2203 if slot == 1 else 0x2D83}}
        automation._current_adapter_report = Mock(side_effect=current_report)
        progress_calls = []

        fake_process = Mock()
        fake_process.pid = 4242
        with patch.object(GpuRouter, "detect", return_value=inventory), \
                patch("subprocess.Popen", return_value=fake_process), \
                patch("companion.services.performance_benchmark.find_largest_window",
                      return_value=9876), \
                patch("companion.services.performance_benchmark.focus_window",
                      return_value=True):
            result = automation.calibrate_gpu_map(
                workload,
                progress=lambda stage, detail: progress_calls.append((stage, detail)),
            )

        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["gpuCount"], 2)
        self.assertEqual(len(result["mapped"]), 2)
        self.assertTrue(progress_calls)
        stages = [stage for stage, _ in progress_calls]
        self.assertIn("starting", stages)
        self.assertIn("done", stages)
        # Calibrated map persisted keyed by stable PCI identity.
        stored = dict(manager.config.ls_gpu_id_map or {})
        self.assertIn(RTX_3090, stored)
        self.assertIn(RTX_5050, stored)
        self.assertEqual(stored[RTX_3090], 1)
        self.assertEqual(stored[RTX_5050], 2)
        self.assertIsNotNone(manager.config.ls_gpu_map_fingerprint)
        # Original Default route restored after the sweep.
        restored = [call for call in settings.update_gpu_route.call_args_list
                    if call.args[1:] == (1, 1)]
        self.assertTrue(restored, settings.update_gpu_route.call_args_list)
        # Scaling left idle and the workload cleaned up.
        self.assertFalse(state.is_scaling_active)
        fake_process.terminate.assert_called_once()
        self.assertEqual(result["tried"], 2)
        self.assertEqual(automation._verify_active_route.call_args_list,
                         [unittest.mock.call(quick=True), unittest.mock.call(quick=True)])

    def test_prepared_first_route_uses_existing_process_and_one_workload(self):
        inventory = two_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        automation.presentmon_provider = lambda: Path("PresentMon.exe")
        workload = manager.config_dir / "LSBenchmark.exe"
        workload.write_bytes(b"fake")
        settings.read.return_value = settings_snapshot(manager)
        watcher.check_is_lossless_scaling_running.return_value = True
        automation._verify_active_route = Mock(return_value=True)
        automation._calibration_report = Mock(side_effect=[
            {"device": {"vendorId": 0x10DE, "deviceId": dev}} for dev in (0x2203, 0x2D83)])
        with patch.object(GpuRouter, "detect", return_value=inventory), \
                patch("subprocess.Popen") as launch, \
                patch("companion.services.performance_benchmark.find_largest_window", return_value=9876), \
                patch("companion.services.performance_benchmark.focus_window", return_value=True):
            result = automation.calibrate_gpu_map(workload)
        launch.assert_called_once()
        self.assertIn("--vsync", launch.call_args.args[0])
        self.assertEqual(result["state"], "ok")
        self.assertEqual(settings.update_gpu_route.call_args_list[0].args[1:], (2, 2))
        self.assertEqual(watcher.launch_lossless_scaling.call_count, 2)  # second display and restore
        self.assertEqual(automation._calibration_report.call_count, 2)

    def test_failed_sweep_reports_failure(self):
        inventory = two_gpu_inventory()
        automation, manager, state, watcher, settings = make_automation(inventory)
        automation.presentmon_provider = lambda: Path("C:/tools/PresentMon.exe")
        workload = Path(tempfile.mkdtemp()) / "LSBenchmark.exe"
        workload.write_bytes(b"fake")
        settings.read.return_value = settings_snapshot(manager)
        settings.update_gpu_route.return_value = True
        automation._verify_active_route = Mock(return_value=False)

        fake_process = Mock()
        fake_process.pid = 4242
        with patch.object(GpuRouter, "detect", return_value=inventory), \
                patch("subprocess.Popen", return_value=fake_process), \
                patch("companion.services.performance_benchmark.find_largest_window",
                      return_value=9876), \
                patch("companion.services.performance_benchmark.focus_window",
                      return_value=True):
            result = automation.calibrate_gpu_map(workload)

        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["mapped"], {})

    def run_flowing_calibration(self, report_for_slot, initial_report=None, output_for_slot=None,
                                native_output_reset=None, unchanged_first_route=False, inventory=None, host_only=False, stock=False):
        inventory = inventory if inventory is not None else two_gpu_inventory()
        automation, manager, _, _, settings = make_automation(inventory)
        default = next(profile for profile in manager.config.profiles if profile.is_default)
        if stock:
            default.addon_manager_enabled = False
        automation.presentmon_provider = lambda: Path("PresentMon.exe")
        workload = manager.config_dir / "LSBenchmark.exe"
        workload.write_bytes(b"fake")
        settings.read.return_value = settings_snapshot(manager)
        settings.update_gpu_route.return_value = True
        if unchanged_first_route:
            settings.update_gpu_route.side_effect = lambda title, gpu, output: (gpu, output) != (1, 1)
        if native_output_reset:
            read = settings.read.side_effect
            def reset_settings():
                snapshot = read()
                for row in snapshot['profiles']:
                    row['OutputDisplayId'] = str(native_output_reset(int(row['OutputDisplayId'])))
                return snapshot
            settings.read.side_effect = reset_settings
        automation._verify_active_route = Mock(return_value=True)
        if host_only:
            automation.asset_store.list_packages = Mock(return_value=[{
                "provider": "ls-addon-manager", "files": [{"relative_path": "lossless-scaling-deployment.json"}]}])
            automation.presentmon_provider = None
            automation._calibration_host_frames = Mock(return_value=True)

        def report():
            if not settings.update_gpu_route.call_args:
                return initial_report
            return report_for_slot(settings.update_gpu_route.call_args.args[1])

        automation._current_adapter_report = Mock(side_effect=report)
        if output_for_slot:
            automation.process_watcher.scaling_output_display.side_effect = lambda: output_for_slot(
                settings.update_gpu_route.call_args.args[2])
        with patch.object(GpuRouter, "detect", return_value=inventory), \
                patch("subprocess.Popen"), \
                patch("companion.services.performance_benchmark.find_largest_window", return_value=9876), \
                patch("companion.services.performance_benchmark.focus_window", return_value=True):
            result = automation.calibrate_gpu_map(workload)
        self.assertIsNone(automation._calibration_hwnd)
        self.assertTrue(automation.activate_profile.call_args.kwargs["for_scaling"])
        if stock:
            self.assertTrue(automation.activate_profile.call_args_list[0].args[0].addon_manager_enabled)
            self.assertIs(automation.activate_profile.call_args.args[0], default)
            self.assertFalse(default.addon_manager_enabled)
        if host_only:
            automation._verify_active_route.assert_not_called()
        return result, manager

    def test_stock_default_temporarily_enables_reports_during_calibration(self):
        result, _ = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE, "deviceId": 0x2203 if slot == 1 else 0x2D83}},
            host_only=True, stock=True)
        self.assertEqual(result["state"], "ok")

    def test_two_gpu_calibration_with_host_only_still_requires_device_evidence(self):
        result, _ = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE, "deviceId": 0x2203 if slot == 1 else 0x2D83}},
            host_only=True)
        self.assertEqual(result["state"], "ok")
        result, manager = self.run_flowing_calibration(lambda slot: None, host_only=True)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(manager.config.ls_gpu_id_map, {})

    @staticmethod
    def shared_gpu_inventory():
        inventory = two_gpu_inventory()
        inventory["gpus"] = inventory["gpus"][:1]
        inventory["displays"][1].update(gpuDeviceId=RTX_3090, deviceId=RTX_3090)
        return inventory

    def test_one_gpu_calibrates_each_display_with_reversed_output_numbers(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE, "deviceId": 0x2203}},
            inventory=self.shared_gpu_inventory(),
            output_for_slot=lambda slot: r"\\.\DISPLAY2" if slot == 1 else r"\\.\DISPLAY1")
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["gpuCount"], 1)
        self.assertEqual(result["displayCount"], 2)
        self.assertEqual(result["mapped"], {RTX_3090: 1})
        self.assertEqual(result["mappedDisplays"], {r"\\.\DISPLAY1": 2, r"\\.\DISPLAY2": 1})
        self.assertEqual(manager.config.ls_display_id_map, result["mappedDisplays"])

    def test_one_gpu_never_reports_complete_when_second_display_cannot_be_verified(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE, "deviceId": 0x2203}},
            inventory=self.shared_gpu_inventory(), output_for_slot=lambda slot: r"\\.\DISPLAY1")
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["mappedDisplays"], {r"\\.\DISPLAY1": 1})
        self.assertIsNone(manager.config.ls_gpu_map_fingerprint)

    def test_calibration_status_requires_all_displays_even_with_one_gpu(self):
        from companion.services.gpu_router import inventory_fingerprint

        inventory = self.shared_gpu_inventory()
        automation, manager, *_ = make_automation(inventory)
        with patch.object(GpuRouter, "detect", return_value=inventory):
            self.assertEqual(automation.gpu_map_status()["state"], "missing")
            manager.config.ls_gpu_id_map = {RTX_3090: 1}
            manager.config.ls_gpu_map_fingerprint = inventory_fingerprint(inventory)
            manager.config.ls_display_id_map = {r"\\.\DISPLAY1": 2}
            self.assertEqual(automation.gpu_map_status()["state"], "missing")
            manager.config.ls_display_id_map[r"\\.\DISPLAY2"] = 1
            status = automation.gpu_map_status()
        self.assertEqual(status["state"], "ok")
        self.assertEqual(status["mappedDisplays"], 2)

    def test_frames_on_3090_never_validate_5050(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE, "deviceId": 0x2203}})
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["mapped"], {RTX_3090: 1})
        self.assertNotIn(RTX_5050, manager.config.ls_gpu_id_map)

    def test_unavailable_presentmon_stops_repeated_relaunches(self):
        with patch.object(AutomationController, "_scale_until_frames", return_value=None):
            result, manager = self.run_flowing_calibration(lambda slot: None)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["tried"], 2)
        self.assertIn("PresentMon", result["detail"])
        self.assertEqual(manager.config.ls_gpu_id_map, {})

    def test_frames_without_device_report_do_not_change_map(self):
        result, manager = self.run_flowing_calibration(lambda slot: None)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(manager.config.ls_gpu_id_map, {})
        self.assertEqual(result["tried"], 2)
        self.assertIn("Adapter Report", result["detail"])

    def test_cold_start_uses_high_saved_slot_but_still_verifies_device(self):
        inventory = two_gpu_inventory()
        inventory["gpus"][1]["lsGpuId"] = 6
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE,
                                     "deviceId": 0x2D83 if slot == 6 else 0x2203}},
            inventory=inventory)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["tried"], 2)
        self.assertEqual(manager.config.ls_gpu_id_map[RTX_5050], 6)

    def test_cold_start_discovers_high_slot_from_first_running_report(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE,
                                     "deviceId": 0x2D83 if slot == 6 else 0x2203},
                          "lsAdapterNames": ["NVIDIA GeForce RTX 3090 Ti"] * 5 + ["NVIDIA GeForce RTX 5050"]})
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["tried"], 2)
        self.assertEqual(manager.config.ls_gpu_id_map[RTX_5050], 6)

    def test_refresh_live_device_before_using_startup_report(self):
        automation, *_ = make_automation(two_gpu_inventory())
        automation._adapter_report_process = Mock(return_value=(42, 123.0))
        automation._current_adapter_report = Mock()
        live = {"device": {"vendorId": 0x10DE, "deviceId": 0x2D83}}
        with patch("companion.services.adapter_report.request_runtime_report", return_value=live):
            self.assertEqual(automation._calibration_report(), live)
        automation._current_adapter_report.assert_not_called()

    def test_duplicate_3090_entries_do_not_hide_5050_at_slot_six(self):
        names = ["NVIDIA GeForce RTX 3090 Ti"] * 5 + ["NVIDIA GeForce RTX 5050"]
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE,
                                    "deviceId": 0x2D83 if slot == 6 else 0x2203}},
            initial_report={"lsAdapterNames": names})
        self.assertEqual(result["state"], "ok")
        self.assertEqual(manager.config.ls_gpu_id_map[RTX_5050], 6)

    def test_ghost_adapter_sweep_can_continue_to_a_reordered_output(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {"device": {"vendorId": 0x10DE,
                                    "deviceId": 0x2D83 if slot == 6 else 0x2203}},
            initial_report={"lsAdapterNames": ["3090"] * 5 + ["5050"]},
            output_for_slot=lambda slot: r"\\.\DISPLAY2" if slot == 1 else r"\\.\DISPLAY1")
        self.assertEqual(result["state"], "ok")
        self.assertEqual(manager.config.ls_gpu_id_map[RTX_5050], 6)
        self.assertEqual(result["mappedDisplays"], {r"\\.\DISPLAY1": 2, r"\\.\DISPLAY2": 1})

    def test_output_monitor_is_verified_independently_of_rendering_gpu(self):
        # Both GPU slots render frames, but native output numbering is the
        # reverse of Windows enumeration / the stale saved calibration.
        result, manager = self.run_flowing_calibration(
            lambda slot: {'device': {'vendorId': 0x10DE, 'deviceId': 0x2D83 if slot == 2 else 0x2203}},
            output_for_slot=lambda slot: r'\\.\DISPLAY2' if slot == 1 else r'\\.\DISPLAY1')
        self.assertEqual(result['state'], 'ok')
        self.assertEqual(result['tried'], 3)  # second display reuses the observed output slot
        self.assertEqual(manager.config.ls_display_id_map, {r'\\.\DISPLAY1': 2, r'\\.\DISPLAY2': 1})
        self.assertEqual(manager.config.ls_gpu_id_map[RTX_5050], 2)

    def test_frames_on_wrong_monitor_never_validate_5050_output(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {'device': {'vendorId': 0x10DE, 'deviceId': 0x2D83 if slot == 2 else 0x2203}},
            output_for_slot=lambda slot: r'\\.\DISPLAY1')
        self.assertEqual(result['state'], 'partial')
        self.assertNotIn(r'\\.\DISPLAY2', manager.config.ls_display_id_map)
        self.assertNotIn(RTX_5050, manager.config.ls_gpu_id_map)

    def test_frames_without_output_window_do_not_validate_display_map(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {'device': {'vendorId': 0x10DE, 'deviceId': 0x2D83 if slot == 2 else 0x2203}},
            output_for_slot=lambda slot: None)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(manager.config.ls_display_id_map, {})

    def test_unchanged_initial_route_is_still_tested(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {'device': {'vendorId': 0x10DE, 'deviceId': 0x2D83 if slot == 2 else 0x2203}},
            unchanged_first_route=True)
        self.assertEqual(result['state'], 'ok')
        self.assertEqual(manager.config.ls_display_id_map[r'\\.\DISPLAY1'], 1)

    def test_native_reset_output_index_is_not_saved_as_calibration(self):
        result, manager = self.run_flowing_calibration(
            lambda slot: {'device': {'vendorId': 0x10DE, 'deviceId': 0x2D83 if slot == 2 else 0x2203}},
            output_for_slot=lambda slot: r'\\.\DISPLAY1' if slot == 3 else None,
            native_output_reset=lambda slot: 0 if slot == 3 else slot)
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(manager.config.ls_display_id_map, {})


class CalibrationExclusivityTests(unittest.TestCase):
    """Calibration/benchmark runs own LS: automatic starts refuse, stops pass."""

    def make_guarded_automation(self):
        manager = ProfileManager(Path(tempfile.mkdtemp()))
        state = AppState()
        watcher = Mock()
        watcher.check_is_lossless_scaling_running.return_value = True
        watcher.stop_lossless_scaling.return_value = True
        watcher.launch_lossless_scaling.return_value = True
        settings = bind_live_title(Mock())
        trigger = Mock(return_value=False)
        automation = AutomationController(
            manager, state, watcher, lossless_settings=settings,
            hotkey_trigger=trigger,
        )
        automation.deployment_manager = Mock()
        automation.deployment_manager.needs_change.return_value = False
        state.benchmark_mode_active = True
        return automation, state, trigger

    def test_default_monitor_cannot_move_calibration_window_on_start_or_retry(self):
        for reason in ("gpu_calibration", "gpu_calibration_retry"):
            automation, state, trigger = self.make_guarded_automation()
            automation.window_manager = Mock()
            automation._profile_gpu_route_ids = Mock(return_value=(1, 1))
            automation.gpu_router.route_for_ls_ids = Mock(return_value={"deviceName": "DISPLAY1"})
            automation._calibration_hwnd = 9876
            automation.set_scaling(True, reason=reason, force=True, target_pid=42, target_hwnd=9876)
            trigger.assert_called_once()
            automation.window_manager.move_window_to_display.assert_not_called()

    def test_automatic_start_refused_while_flagged(self):
        automation, state, trigger = self.make_guarded_automation()
        self.assertFalse(
            automation.set_scaling(True, reason="focus", force=True))
        trigger.assert_not_called()

    def test_benchmark_and_calibration_starts_allowed(self):
        for reason in ("performance_benchmark", "gpu_calibration",
                       "gpu_calibration_probe"):
            automation, state, trigger = self.make_guarded_automation()
            automation.set_scaling(True, reason=reason, force=True)
            trigger.assert_called_once()

    def test_stops_always_allowed_while_flagged(self):
        automation, state, trigger = self.make_guarded_automation()
        state.is_scaling_active = True
        automation.set_scaling(False, reason="focus", force=True)
        # A graceful stop still emits the toggle hotkey while flagged.
        trigger.assert_called_once()

    def test_diagnostics_can_start_only_their_own_window_and_profile(self):
        for reason in ("focus", "override_hotkey", "experimental_addon_test:diagnostic"):
            automation, state, trigger = self.make_guarded_automation()
            profile = automation.profile_manager.config.profiles[0]
            state.diagnostic_scaling_target = (42, 82, profile.id)
            automation.set_scaling(True, profile, reason=reason, force=True, target_pid=42, target_hwnd=82)
            trigger.assert_called_once()

    def test_diagnostic_ownership_does_not_allow_other_targets_or_requests(self):
        for pid, hwnd, profile_id, reason in (
            (43, 82, "same", "focus"), (42, 83, "same", "override_hotkey"),
            (42, 82, "other", "focus"), (42, 82, "same", "manual"),
        ):
            automation, state, trigger = self.make_guarded_automation()
            profile = automation.profile_manager.config.profiles[0]
            state.diagnostic_scaling_target = (42, 82, profile.id if profile_id == "same" else "different")
            self.assertFalse(automation.set_scaling(True, profile, reason=reason, force=True, target_pid=pid, target_hwnd=hwnd))
            trigger.assert_not_called()

    def test_override_on_unrelated_window_does_not_apply_a_profile_during_diagnostics(self):
        automation, state, trigger = self.make_guarded_automation()
        automation.profile_manager.config.override_lossless_hotkey = True
        profile = automation.profile_manager.config.profiles[0]
        state.diagnostic_scaling_target = (42, 82, profile.id)
        automation.process_watcher.get_foreground_window_info.return_value = SimpleNamespace(pid=43, hwnd=83)
        automation.activate_profile = Mock()
        self.assertFalse(automation.handle_override_hotkey())
        automation.activate_profile.assert_not_called()
        trigger.assert_not_called()


class ScaleUntilFramesTests(unittest.TestCase):
    """Lost hotkeys resend once when starved; flowing captures never resend."""

    def make_automation(self):
        manager = ProfileManager(Path(tempfile.mkdtemp()))
        state = AppState()
        watcher = Mock()
        automation = AutomationController(
            manager, state, watcher,
            lossless_settings=bind_live_title(Mock()))
        return automation

    def test_calibration_prefers_bound_host_and_falls_back_on_restart_or_missing_pipe(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=True)
        automation._verify_active_route = Mock(return_value=None)
        instance = (130, 900)
        automation._adapter_report_process = Mock(return_value=instance)
        with patch("companion.services.ls_inspector.LosslessScalingInspector.detect_lossless_scaling_overlay_window",
                   return_value=(True, 90)), \
                patch("companion.services.addon_host.benchmark_frames_flowing", return_value=True) as flowing:
            self.assertTrue(automation._scale_until_frames(Mock(), "gpu_calibration", 42, 82))
            flowing.assert_called_once_with(instance, 42, 82, 90, automation.ROUTE_HEALTHY_FPS)
            automation._verify_active_route.assert_not_called()
            automation._adapter_report_process.side_effect = [instance, (130, 901), instance]
            self.assertIsNone(automation._scale_until_frames(Mock(), "gpu_calibration", 42, 82))
            automation._verify_active_route.assert_called_once_with(quick=True)
            flowing.side_effect = OSError("no pipe")
            automation._verify_active_route.return_value = True
            self.assertTrue(automation._scale_until_frames(Mock(), "gpu_calibration", 42, 82))
            self.assertEqual(automation._verify_active_route.call_count, 2)
            self.assertEqual(automation.set_scaling.call_count, 3)

    def test_confirmed_scaling_accepted_without_resend(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=True)
        automation._verify_active_route = Mock(return_value=True)
        profile = Mock()
        self.assertTrue(automation._scale_until_frames(
            profile, "gpu_calibration", 42, 82))
        self.assertEqual(automation.set_scaling.call_count, 1)

    def test_delayed_frames_recheck_capture_without_toggling_confirmed_session_off(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=True)
        automation._verify_active_route = Mock(side_effect=[False, True])
        self.assertTrue(automation._scale_until_frames(Mock(), "gpu_calibration", 42, 82))
        self.assertEqual(automation._verify_active_route.call_args_list,
                         [unittest.mock.call(quick=True), unittest.mock.call()])
        automation.set_scaling.assert_called_once()

    def test_starved_scaling_resends_once_then_succeeds(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=False)
        automation._verify_active_route = Mock(side_effect=[False, True])
        profile = Mock()
        self.assertTrue(automation._scale_until_frames(
            profile, "gpu_calibration", 42, 82))
        self.assertEqual(automation.set_scaling.call_count, 2)
        reasons = [call.kwargs.get("reason", call.args[1] if len(call.args) > 1 else "")
                   for call in automation.set_scaling.call_args_list]
        self.assertTrue(any("retry" in str(reason) for reason in reasons))

    def test_starved_twice_gives_up(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=False)
        automation._verify_active_route = Mock(return_value=False)
        profile = Mock()
        self.assertFalse(automation._scale_until_frames(
            profile, "gpu_calibration", 42, 82))
        self.assertEqual(automation.set_scaling.call_count, 2)

    def test_unknown_verification_never_resends(self):
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=False)
        automation._verify_active_route = Mock(return_value=None)
        profile = Mock()
        self.assertFalse(automation._scale_until_frames(
            profile, "gpu_calibration", 42, 82))
        self.assertEqual(automation.set_scaling.call_count, 1)

    def test_probe_blind_but_flowing_counts_as_success(self):
        # Hotkey worked (frames flow) but the overlay probe missed it:
        # accepting must not resend, which would toggle a live session off.
        automation = self.make_automation()
        automation.set_scaling = Mock(return_value=False)
        automation._verify_active_route = Mock(return_value=True)
        profile = Mock()
        self.assertTrue(automation._scale_until_frames(
            profile, "gpu_calibration", 42, 82))
        self.assertEqual(automation.set_scaling.call_count, 1)

    def test_wait_for_ls_ready(self):
        automation = self.make_automation()
        automation.process_watcher.lossless_scaling_instance.return_value = (42, 0.)
        automation.process_watcher.lossless_scaling_ui_ready.return_value = True
        automation.process_watcher.check_is_lossless_scaling_running.return_value = True
        self.assertTrue(
            automation._wait_for_ls_ready(min_uptime_seconds=0, timeout=2))
        automation.process_watcher.check_is_lossless_scaling_running.return_value = False
        automation.process_watcher.lossless_scaling_instance.return_value = None
        self.assertFalse(
            automation._wait_for_ls_ready(min_uptime_seconds=0, timeout=1))


class LiveTitleTests(unittest.TestCase):
    """LS renames profiles on save; route reads must follow the live title."""

    def test_settings_route_survives_ls_rename(self):
        manager = ProfileManager(Path(tempfile.mkdtemp()))
        state = AppState()
        automation = AutomationController(
            manager, state, Mock(),
            lossless_settings=bind_live_title(Mock()))
        automation.lossless_settings.read.return_value = {"profiles": [
            {"Title": "Default", "PreferredGpuId": "2",
             "OutputDisplayId": "2"}]}
        self.assertEqual(automation._settings_route("New Game"), (2, 2))


if __name__ == "__main__":
    unittest.main()
