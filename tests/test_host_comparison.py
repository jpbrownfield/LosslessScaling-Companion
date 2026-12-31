import json
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.services.automation import AutomationController
from companion.services.benchmark_metrics import summarize_presentmon_rows
from companion.services.host_comparison import run_host_comparison, verify_host
from scripts import benchmark_lossless_scaling as runner
from scripts.benchmark_lossless_scaling import parse_args


class HostComparisonTests(unittest.TestCase):
    def test_profile_opt_out_bypasses_saved_effects(self):
        profile = Profile(id="demo", name="Game")
        self.assertTrue(profile.addon_manager_enabled)
        profile.addon_manager_enabled = False
        profile.graphics.reshade.enabled = True
        profile.graphics.special_k.enabled = True
        profile.addon_config = {"addons": {"DLSSNR02": {"_enabled": True}}}
        saved = profile.model_dump()
        profile = Profile.model_validate(saved)
        owner = Mock()
        self.assertEqual(AutomationController.resolve_deployment_files(owner, profile), [])
        self.assertEqual(AutomationController._runtime_providers(owner, profile), set())
        owner.addon_configs.materialize.assert_not_called()
        self.assertEqual(profile.model_dump(), saved)

    def test_capture_uses_external_timing_and_restores_both_installations(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
                path = Path(folder)
                (path / "workload-adapter.json").write_text(json.dumps({"adapter": "GPU", "adapterLuid": "01"}))
                csv = path / "frames.csv"
                csv.write_text("ProcessID,FrameTime,CPUStartTime\n" +
                               "".join(f"{pid},{ms},{stamp}\n" for pid, ms in [(1, 10), (2, 5)]
                                       for stamp in range(0, 3000, ms)))
                manager = Mock()
                manager.config.asset_store_path = folder
                manager.config.lossless_scaling_exe_path = "LosslessScaling.exe"
                setup = Mock(gpu={"deviceId": "pci-1", "name": "GPU"}, adapter_display="display")
                setup.verify_output_display.return_value = {"actual": "display"}
                workload = Mock(pid=1)
                workload.poll.return_value = None
                inspector = Mock()
                inspector.detect_lossless_scaling_overlay_window.side_effect = [
                    (False, None), (False, None), (True, 12), (True, 12), (False, None)]
                capture = Mock()
                capture.csv_files.return_value = [csv]
                rtss = Mock(side_effect=AssertionError("Host comparison must not require RTSS"))
                stack.enter_context(patch.multiple(
                    runner, subprocess=Mock(Popen=Mock(return_value=workload), STARTUPINFO=Mock(return_value=Mock(dwFlags=0)),
                                            STARTF_USESHOWWINDOW=1),
                    external_dll_search=nullcontext, ctypes=Mock(), ProcessWatcher=Mock(),
                    LosslessScalingInspector=Mock(return_value=inspector), AutomationController=Mock(),
                    find_largest_window=Mock(return_value=11), focus_window=Mock(return_value=True),
                    SingleGpuSetup=Mock(return_value=setup), RtssProfileManager=rtss,
                    time=Mock(monotonic=Mock(side_effect=range(100))), find_process_id=Mock(return_value=2),
                    PresentMonCapture=Mock(return_value=capture), GpuSampleRecorder=Mock(return_value=Mock(samples=[]))))
                stack.enter_context(patch("companion.services.adapter_report.configured_process", return_value=(2, 0)))
                verify = stack.enter_context(patch("companion.services.host_comparison.verify_host", return_value="verified"))
                args = parse_args(["--host-comparison", "--input-probes", "0", "--duration", "3", "--warmup", "1"])
                report = runner._capture(args, manager, path / "LSBenchmark.exe", True,
                                         {"device": "display", "left": 0, "top": 0}, path / "PresentMon.exe",
                                         None, path, None, None, host_enabled=enabled)
                self.assertEqual(report["exit_code"], 0, report.get("error"))
                store = runner.AutomationController.call_args.kwargs["asset_store"]
                self.assertEqual(store.root, path.resolve())
                self.assertIs(store.managed_runtime, manager.managed_runtime)
                self.assertEqual(verify.call_count, 2)
                self.assertIs(setup.profile.addon_manager_enabled, enabled)
                self.assertEqual([item["rows"] for item in report["presentmon_captures"]], [200, 400])
                setup.restore.assert_called_once()
                rtss.assert_not_called()

    def test_matched_passes(self):
        self.assertTrue(parse_args(["--host-comparison"]).host_comparison)
        progress = Mock()
        result = run_host_comparison(self.trial, progress)
        self.assertEqual(result["status"], "complete")
        self.assertEqual([row["mode"] for row in result["trials"]], ["stock", "host", "host", "stock"])
        self.assertEqual(progress.call_count, 4)
        self.assertEqual(result["stock"]["source"]["fps"], 100)
        self.assertEqual(result["host"]["scaled"]["fps"], 200)
        self.assertAlmostEqual(result["host"]["source"]["low"], 1000/11)
        self.assertEqual(result["stock"]["source"]["variance_ms2"], 1)

    @staticmethod
    def trial(enabled, name):
        streams = [summarize_presentmon_rows(
            [{"ProcessID": str(pid), "FrameTime": str(ms)} for ms in times])
            for pid, times in [(1, [9, 11] * 100), (2, [5] * 400)]]
        return {"exit_code": 0, "settings_restored": True, "workload_adapter": {"adapterLuid": "01"},
                "verified_host": "host" if enabled else "stock", "scaling_gpu_id": "pci-1",
                "output_display": {"actual": "display1"}, "duration_seconds": 3, "warmup_seconds": 1,
                "benchmark_pid": 1, "lossless_scaling_pid": 2, "presentmon_captures": streams}

    def test_incomplete_or_mismatched_trials_cannot_report_a_delta(self):
        for bad in ({"settings_restored": False}, {"scaling_gpu_id": "pci-2"},
                    {"lossless_scaling_pid": 3}, {"duration_seconds": 30}):
            trial = Mock(side_effect=[self.trial(False, ""), {**self.trial(True, ""), **bad}])
            result = run_host_comparison(trial)
            self.assertEqual(result["status"], "inconclusive")
            self.assertNotIn("stock", result)
            self.assertEqual(trial.call_count, 2)

    @patch("companion.services.host_comparison.runtime_status")
    def test_host_identity_and_optional_addons(self, status):
        owner = Mock()
        receipt = owner.deployment_manager._read_manifest
        receipt.return_value = {"files": []}
        status.return_value = {"available": False}
        self.assertEqual(verify_host(owner, (1, 0), False), "stock")
        receipt.return_value = {"files": [{"role": "addon_manager_host"}]}
        with self.assertRaises(RuntimeError):
            verify_host(owner, (1, 0), False)
        with self.assertRaises(RuntimeError):
            verify_host(owner, (1, 0), True)
        status.return_value = {"available": True, "pid": 1, "hostVersion": "build",
                               "addons": [{"id": "LSC-AdapterReport", "loaded": True}]}
        self.assertEqual(verify_host(owner, (1, 0), True), "build")
        status.return_value["addons"].append({"id": "DLSSNR02", "loaded": True})
        with self.assertRaises(RuntimeError):
            verify_host(owner, (1, 0), True)
