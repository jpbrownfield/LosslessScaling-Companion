import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.profile_manager import ProfileManager
from companion.services.limiter_checks import check_load_cycle, simulate_limiter_restart
from companion.services.addon_host import bind_benchmark_output
from companion.services.rtss_comparison import observe_route, run_comparison
from companion.services.rtss_manager import RtssProfileManager
from scripts import benchmark_lossless_scaling as benchmark


SOURCE = {"name": "Game GPU", "vendor": "NVIDIA", "deviceId": "a", "lsGpuId": 1}
SECOND = {"name": "Scaling GPU", "vendor": "AMD", "deviceId": "b", "lsGpuId": 2}
INVENTORY = {"gpus": [SOURCE, SECOND], "displays": [{"deviceName": "screen", "gpuDeviceId": "a"}]}


def capture(case, name):
    return {
        "workload_adapter": {"adapter": case["source"]["name"]},
        "unscaled_cap_response": {"runtime_enforcement_verified": True},
        "exit_code": 0, "duration_seconds": 30, "method_verified": True,
        "settings_restored": True, "rtss_detection_restored": True,
        "verified_route": {"verified": True, "adapterLuid": "0:1",
                           "presentation": {"presentationLuid": "0:2" if case["route"] == "dual" else "0:1",
                                            "refreshHz": 120}},
        "source_cap_check": {"measured_fps": 59.98, "requested_cap": 60, "runtime_enforced": True},
        "scaled_cap_response": {"runtime_enforcement_verified": True},
        "bound_output": {"swapchain_verified": True, "span_seconds": 29.9, "rows": 3000, "dropped_frames": 1,
                         "metrics": {"displayed_time_ms": {"count": 2999, "p95": 8.4, "p99": 9.2},
                                     "displayed_fps": {"average": 119.9}}},
        "software_visible_latency_ms": {"median": 20 if case["method"] == "async" else 16, "count": 10},
    }


class ComparisonTests(unittest.TestCase):
    def test_matrix_entry_point_applies_methods_and_restores_exact_rtss_profile(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            manager = ProfileManager(root / "settings")
            manager.config.addon_manager_enabled = True
            settings = root / "private.xml"
            manager.config.lossless_settings_xml_path = str(settings)
            manager.config.lossless_scaling_exe_path = str(root / "LosslessScaling.exe")
            workload = root / "LSBenchmark.exe"
            workload.touch()
            rtss = RtssProfileManager()
            path = root / "Profiles" / "LSBenchmark.exe.cfg"
            path.parent.mkdir()
            original = b"[Framerate]\r\nLimit=144\r\nSyncLimiter=1\r\n"
            path.write_bytes(original)
            methods = []

            def launch(command, **kwargs):
                name = command[command.index("--adapter-name") + 1]
                report = Path(command[command.index("--adapter-report") + 1])
                report.write_text(json.dumps({"adapter": name, "adapterLuid": "0:1"}))
                methods.append(rtss._get_value(path.read_text(), "Framerate", "SyncLimiter"))
                process = Mock(pid=100)
                process.poll.return_value = None
                return process

            def metrics(paths, pid, *args, **kwargs):
                if pid == 100:
                    return dict(source_fps=60, rows=1500, timed_intervals=1500, covered_seconds=25,
                                frame_time_seconds=25, span_seconds=29.9)
                return capture({"source": SOURCE, "route": "single", "method": "async"}, "")["bound_output"]

            def verified(case, *args, **kwargs):
                return {"verified": True, "adapterLuid": "0:1", "presentation": {
                    "presentationLuid": "0:1" if case["route"] == "single" else "0:2",
                    "refreshHz": 120, "swapchain": 55}}

            fake_clock = Mock()
            fake_clock.monotonic.side_effect = iter(range(0, 10000, 40))
            setup = Mock()
            setup.return_value.verify_output_display.return_value = {"verified": True}
            inspector = Mock()
            inspector.return_value.detect_lossless_scaling_overlay_window.return_value = (False, None)
            recorder = Mock()
            recorder.return_value.samples = []
            for name, value in {
                "time": fake_clock, "ProcessWatcher": Mock(), "AutomationController": Mock(),
                "LosslessScalingInspector": inspector, "SingleGpuSetup": setup,
                "external_dll_search": Mock(return_value=ExitStack()), "observe_route": verified,
                "monitor_workload_bounds": Mock(return_value=dict(left=0, top=0, width=1920, height=1080, device="screen")),
                "ProfileManager": Mock(side_effect=lambda folder=None: ProfileManager(folder) if folder else manager),
                "resolve_presentmon": Mock(return_value=root / "PresentMon.exe"),
                "RtssProfileManager": Mock(return_value=rtss), "find_largest_window": Mock(return_value=123),
                "find_process_id": Mock(return_value=200), "focus_window": Mock(return_value=True),
                "PresentMonCapture": Mock(), "GpuSampleRecorder": recorder, "capture_metrics": metrics,
                "measure_visible_marker": Mock(return_value={"sent": True, "latency_ms": 15}),
                "summarize_presentmon_files": Mock(return_value=[]),
            }.items():
                stack.enter_context(patch.object(benchmark, name, value))
            for item in (
                patch.object(benchmark.ctypes, "windll"),
                patch.object(benchmark.subprocess, "Popen", side_effect=launch),
                patch.object(rtss, "detect_install", return_value=root),
                patch.object(rtss, "status", return_value={"installed": True, "running": True}),
                patch.object(rtss, "_notify_rtss", return_value=True), patch.object(rtss, "_set_detection_level"),
                patch("companion.services.gpu_router.GpuRouter.detect", return_value=INVENTORY),
                patch("companion.services.managed_runtime.ManagedRuntime", return_value=Mock(settings=settings)),
                patch("companion.services.adapter_report.configured_process", return_value=(200, 1.)),
                patch("companion.services.adaptive_benchmark.cap_enforcement_preflight",
                      return_value={"status": "pass", "runtime_enforcement_verified": True}),
            ):
                stack.enter_context(item)
            code = benchmark.main(["--yes", "--rtss-matrix", "--benchmark-exe", str(workload),
                                   "--maximum-fps", "60", "--report-dir", str(root / "reports")])
            result = json.loads(next((root / "reports").glob("*/result.json")).read_text())
            self.assertEqual(code, 0, result)
            self.assertEqual(methods, [0, 3] * 4 + [3])
            self.assertEqual(setup.return_value.restore.call_count, 8)
            self.assertEqual(path.read_bytes(), original)

    def test_binding_uses_native_pid_window_and_context_layout(self):
        import struct
        with patch("companion.services.addon_host._read_pipe") as pipe, \
                patch("companion.services.addon_host.validate_status",
                      return_value={"presentationPacing": {"controlProtocol": 1}}):
            context = bind_benchmark_output((99, 1.), 100, 2**33, 2**34)
            packet = pipe.call_args.kwargs["acknowledge"]({})
            self.assertEqual(struct.unpack("<4sIQQQ", packet), (b"B\0\0\0", 100, 2**33, 2**34, context))

    def test_profile_selection_without_measured_steps_is_inconclusive(self):
        def trial(case, name):
            report = capture(case, name)
            report.pop("unscaled_cap_response")
            return report
        result = run_comparison(INVENTORY, "screen", trial)
        self.assertEqual(result["fallback_control"]["status"], "inconclusive")
        self.assertEqual(result["status"], "inconclusive")
        single = {**INVENTORY, "gpus": [SOURCE]}
        self.assertEqual(run_comparison(single, "screen", trial)["fallback_control"]["status"], "skipped")

    def test_matched_pairs_and_unavailable_second_gpu(self):
        result = run_comparison(INVENTORY, "screen", capture)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["fallback_control"]["status"], "pass")
        self.assertEqual(result["fallback_control"]["gpu"], "Scaling GPU")
        self.assertEqual(len(result["rows"]), 8)
        for row in result["rows"][1::2]:
            self.assertEqual(row["delta_vs_async"]["latency_ms"], -4)
            self.assertEqual(row["fallback"], "unobserved")
        single = {**INVENTORY, "gpus": [{**SOURCE, "vendor": "AMD"}]}
        result = run_comparison(single, "screen", capture)
        self.assertEqual(result["rows"][1]["fallback"], "cap verified")
        self.assertEqual([item["status"] for item in result["rows"][4:]], ["skipped"] * 4)

    def test_unverified_route_missing_latency_and_drift_prevent_comparison(self):
        for key in ("verified_route", "software_visible_latency_ms", "method_verified"):
            def trial(case, name):
                report = capture(case, name)
                report.pop(key)
                return report
            result = run_comparison(INVENTORY, "screen", trial)
            self.assertEqual(result["status"], "inconclusive")
            self.assertNotIn("delta_vs_async", result["rows"][1])

        def drift(case, name):
            report = capture(case, name)
            if case["method"] == "async":
                report["verified_route"]["presentation"]["refreshHz"] = 144
            return report
        self.assertEqual(run_comparison(INVENTORY, "screen", drift)["status"], "inconclusive")

    def test_cleanup_failure_stops_the_suite(self):
        result = run_comparison(INVENTORY, "screen", lambda *_: {"exit_code": 3})
        self.assertEqual(result["status"], "fail")
        self.assertEqual(len(result["rows"]), 1)

    def test_observed_dual_path_requires_distinct_luids_and_correct_api(self):
        case = {"route": "dual", "source": SOURCE, "scaling": SECOND, "api": "DXGI"}
        source = {"adapter": SOURCE["name"], "adapterLuid": "0:1"}
        host = {"pid": 10, "capture": {"adapterSource": "capture_frame", "captures": 10,
                    "configured": True, "frameGeneration": 1, "captureApi": 0, "adapter": SECOND["name"],
                    "observationVersion": 2, "adapterLuid": "0:2"},
                "presentationPacing": {"identityVerified": True, "context": 9, "sourcePid": 1,
                    "sourceWindow": 2, "outputWindow": 3, "ageMs": 1, "swapchain": 55,
                    "presentationLuid": "0:2"}}
        with patch("companion.services.rtss_comparison.bind_benchmark_output", return_value=9), \
                patch("companion.services.rtss_comparison.runtime_status", return_value=host):
            verified = observe_route(case, source, "ls", (10, 1), 1, 2, 3)
            self.assertTrue(verified["verified"])
            host["capture"].update(runtimeVersion="3.3.0.0", captureApi=1, frameGeneration=2)
            self.assertTrue(observe_route(case, source, "ls", (10, 1), 1, 2, 3)["verified"])
            # The comparison uses a fixed LSFG 3 baseline, even on LS 3.3.
            for field, bad in (("adapterLuid", "0:1"), ("captureApi", 0), ("frameGeneration", 1)):
                invalid = {**host, "capture": {**host["capture"], field: bad}}
                with patch("companion.services.rtss_comparison.runtime_status", return_value=invalid), \
                        patch("companion.services.rtss_comparison.time.monotonic", side_effect=[0, 1, 7]), \
                        patch("companion.services.rtss_comparison.time.sleep"), self.assertRaises(RuntimeError):
                    observe_route(case, source, "ls", (10, 1), 1, 2, 3)


class LimiterChecksTests(unittest.TestCase):
    def test_isolated_restart_uses_saved_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            result = simulate_limiter_restart(Path(directory))
        self.assertEqual(result["saved_fps"], 114)
        self.assertEqual(result["restart_fps"], 114)
        self.assertEqual(set(result["checks"].values()), {"pass"})

    def test_live_checks_distinguish_missing_early_and_successful_decisions(self):
        def row(phase, limit, headroom, state="calibrated", saved=None):
            return dict(load_phase=phase, current_limit=limit, gpu_headroom_percent=headroom,
                        state=state, representative_gameplay=True, learned_limit=saved)

        samples = [row("pressure", 97, 3, "calibrating")]
        samples += [row("pressure", 97, 14)] * 5 + [row("pressure", 97, 14, saved=97)]
        samples += [row("release", 97, 22, saved=97)] * 5 + [row("release", 98, 22, "recovering", 97)]
        samples += [row("spike", 98, 2, "sampling", 97), row("light", 98, 15, saved=97)] * 3
        self.assertEqual(set(check_load_cycle(samples, 15, 100, 30).values()), {"pass"})
        self.assertEqual(set(check_load_cycle([], 15, 100, 30).values()), {"inconclusive"})
        samples[1] = row("pressure", 96, 14, "calibrating", 96)
        samples[7] = row("release", 98, 22, "recovering", 97)
        samples[-1] = row("light", 95, 4, "calibrating", 97)
        verdict = check_load_cycle(samples, 15, 100, 30)
        for name in ("tolerance", "delayed_learning", "upward_recovery", "spike_resistance"):
            self.assertEqual(verdict[name], "fail")
