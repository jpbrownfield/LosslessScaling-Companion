import asyncio
import io
import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from companion.services import debug_profiler as debug
from companion.services.gpu_telemetry import WindowsGpuTelemetry
from companion.services.live_performance import stream_frames


class FrameTests(unittest.TestCase):
    def test_private_stream_filters_same_name_copies_and_uses_displayed_output(self):
        rates = debug.FrameRates(42, 43)
        process = Mock(stdout=io.StringIO(
            "warning: test\nApplication,ProcessID,SwapChainAddress,FrameTime,DisplayedTime\n"
            "Game.exe,42,1,20,NA\nGame.exe,42,1,20,NA\nGame.exe,42,2,100,NA\n"
            "Game.exe,41,1,1,1\nLosslessScaling.exe,43,3,5,10\n"
            "LosslessScaling.exe,43,3,5,NA\nLosslessScaling.exe,43,3,5,NaN\n"))
        session = {"exe": "pm", "name": "private", "stop": threading.Event()}
        with patch("companion.services.live_performance.subprocess.Popen", return_value=process), \
                patch("companion.services.live_performance.subprocess.run") as cleanup:
            stream_frames(session, [], threading.Lock(), rates.add)
        now = debug.time.monotonic()
        self.assertEqual(rates.fps(42, now), 50)
        self.assertEqual(rates.fps(43, now), 100)
        self.assertIsNone(rates.fps(41, now))
        self.assertIsNone(rates.fps(42, now + 2))
        self.assertIn("private", cleanup.call_args.args[0])

    def test_legacy_capture_headers(self):
        rates = debug.FrameRates(1, 2)
        rates.add({"ProcessID": "1", "MsBetweenPresents": "8.333", "MsBetweenDisplayChange": "NA"}, 5)
        rates.add({"ProcessID": "2", "MsBetweenPresents": "2", "MsBetweenDisplayChange": "4.167"}, 5)
        self.assertEqual((rates.fps(1, 5), rates.fps(2, 5)), (120, 240))

    def test_permission_error_is_visible_without_a_retry_loop(self):
        with patch.object(debug, "WindowsGpuTelemetry"):
            sampler = debug.DebugSampler(Mock())
        process = Mock(stdout=io.StringIO("error: failed to start trace session: access denied.\n"))
        process.poll.return_value = 6
        with patch("companion.services.live_performance.subprocess.Popen", return_value=process) as launch, \
                patch("companion.services.live_performance.subprocess.run"):
            sampler._frames(42, "Game.exe", 43)
            sampler.worker.join(1)
            sampler.retry_after = 0
            self.assertIn("access denied", sampler._frames(42, "Game.exe", 43)[2])
            launch.assert_called_once()
            self.assertIn("Game.exe", launch.call_args.args[0])
            self.assertIn("LosslessScaling.exe", launch.call_args.args[0])
            sampler.close()


class AdapterTests(unittest.TestCase):
    def test_identical_models_busiest_engine_per_process_and_adapter(self):
        engines = WindowsGpuTelemetry.aggregate_engines([
            ("pid_42_luid_0xffffffff_0x01_phys_0_eng_0", 78),
            ("pid_42_luid_0xffffffff_0x01_phys_0_eng_1", 20),
            ("pid_42_luid_0x00_0x02_phys_0_eng_1", 6),
            ("pid_43_luid_0x00_0x02_phys_0_eng_1", 51),
            ("pid_44_luid_0x00_0x03_phys_0_eng_1", 99),
        ])
        with patch.object(WindowsGpuTelemetry, "_open"):
            telemetry = WindowsGpuTelemetry()
        telemetry._adapter_utilization = engines["adapters"]
        telemetry._process_adapters = engines["process_adapters"]
        with patch.object(telemetry, "sample_by_pid", return_value=engines["processes"]):
            samples = telemetry.sample_adapters(42, 43)
        device = {"luidHigh": 0, "luidLow": 2, "description": "Same"}
        inventory = {"enumAdapters1": [dict(device, luidHigh=-1, luidLow=1), device,
                                       dict(device, luidLow=3, isSoftware=True), dict(device, luidLow=4)]}
        rows = debug.gpu_rows(inventory, samples, 42, 43, device)
        self.assertEqual([(r["game"], r["ls"], r["rendering"]) for r in rows],
                         [(78, 0, False), (6, 51, True)])
        self.assertEqual(len(set(r["id"] for r in rows)), 2)
        activity = {"0xffffffff_0x01_0": {42: 0, 43: 0, 99: 93}, "0x00_0x02_0": {42: 0, 43: 7}}
        active = debug.gpu_rows(inventory, activity, 42, 43, device)
        self.assertEqual([(r["index"], r["ls"]) for r in active], [(1, 7)])
        self.assertEqual(debug.gpu_rows(inventory, activity, None, None, device), [])

    def test_scaling_owner_and_actual_rtss_readback(self):
        profile = NS(id="game", rtss=NS(enabled=True, managed_target_process="Game.exe",
                                       managed_install_path="RTSS", limit_mode="inherit"))
        state = NS(current_active_profile=None, is_scaling_active=True, scaling_target_pid=42,
                   scaling_owner_profile_id="game", dynamic_limiter_status={"profileId": "game", "message": "Adjusted"})
        cfg = NS(rtss_frame_limiting_enabled=True, rtss_default_limit_mode="dynamic",
                 gpu_inventory_snapshot={"displays": [{"deviceName": r"\\.\DISPLAY2", "name": "Monitor"}]})
        server = Mock(state=state, config=cfg)
        server.profile_manager.get_profile_by_id.return_value = profile
        server.automation._adapter_report_process.return_value = (43, 123.0)
        server.automation._scaling_output_display.return_value = r"\\.\DISPLAY2"
        server.rtss_manager._running_root.return_value = Path("RTSS")
        server.rtss_manager.read_limiter.side_effect = [(72, 3), (65, 0)]
        device = {"luidHigh": 0, "luidLow": 1, "description": "RTX"}
        with patch.object(debug, "WindowsGpuTelemetry"), patch.object(debug.psutil, "Process") as process, \
                patch.object(debug.adapter_report, "load_latest", return_value={
                    "enumAdapters1": [device], "device": device}) as report:
            process.return_value.name.return_value = "game.exe"
            sampler = debug.DebugSampler(server)
            sampler._frames = Mock(return_value=(72, 144, "Live"))
            sampler.telemetry.sample_adapters.return_value = {"0x0_0x1_0": {42: 53, 43: 41}}
            sample = sampler.sample()
            sampler._frames.assert_called_once_with(42, "game.exe", 43)
            self.assertEqual(report.call_args.kwargs, {"pid": 43, "created_after": 123.0})
            self.assertEqual(sample["renderingGpu"], "RTX")
            self.assertEqual(sample["outputDisplay"], "Monitor (DISPLAY2)")
            self.assertEqual(sample["rtss"], {"limit": 72, "mode": "dynamic",
                                              "method": "nvidia_reflex", "message": "Adjusted"})
            profile.rtss.limit_mode = "static"
            self.assertEqual(sampler.sample()["rtss"], {"limit": 65, "mode": "static",
                                                        "method": "async", "message": ""})
            server.rtss_manager._running_root.return_value = None
            self.assertIsNone(sampler.sample()["rtss"])
            server.rtss_manager._running_root.return_value = Path("RTSS")
            profile.rtss.managed_target_process = "Other.exe"
            self.assertIsNone(sampler.sample()["rtss"])
            sampler.close()

    def test_no_ambiguous_idle_target_or_unverified_presentmon(self):
        with patch.object(debug, "WindowsGpuTelemetry"), patch.object(debug.psutil, "process_iter") as processes:
            sampler = debug.DebugSampler(NS(state=NS(is_scaling_active=False), _presentmon_executable=lambda: None))
            profile = NS(target_process="game.exe", target_processes=[])
            process = Mock(pid=42)
            process.name.return_value = "Game.exe"
            processes.return_value = [process, process]
            self.assertEqual(sampler._target(profile), (None, None))
            processes.return_value = [process]
            self.assertEqual(sampler._target(profile), (42, "game.exe"))
            self.assertIn("Install PresentMon", sampler._frames(42, "game.exe", None)[2])
            self.assertIsNone(sampler.worker)
            sampler.close()


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_share_until_last_viewer_and_ignore_renewal_after_shutdown(self):
        profiler = debug.DebugProfiler(None)
        delivered = asyncio.Event()
        first, second = Mock(send=AsyncMock()), Mock(send=AsyncMock(side_effect=lambda _: delivered.set()))
        with patch.object(debug, "DebugSampler") as create:
            sampler = create.return_value
            sampler.cancelled = threading.Event()
            sampler.sample.return_value = {"sourceFps": 50}
            profiler.watch(first, True)
            task = profiler.task
            profiler.watch(first, True)
            profiler.watch(second, True)
            await asyncio.wait_for(delivered.wait(), 2)
            self.assertEqual(json.loads(first.send.call_args.args[0]), {"type": "DEBUG_PROFILE", "sourceFps": 50})
            profiler.watch(first, False)
            sampler.cancel.assert_not_called()
            profiler.watch(second, False)
            sampler.cancel.assert_called_once()
            await asyncio.wait_for(task, 2)
            create.assert_called_once()
            sampler.close.assert_called_once()
            await profiler.stop()
            profiler.watch(first, True)
            self.assertIsNone(profiler.task)

    async def test_expired_view_never_starts_monitoring(self):
        profiler = debug.DebugProfiler(None)
        with patch.object(debug, "DebugSampler") as create:
            profiler.watch("client", True)
            profiler.viewers["client"] = 1
            await asyncio.wait_for(profiler.task, 1)
            create.assert_not_called()
            self.assertFalse(profiler.viewers)
