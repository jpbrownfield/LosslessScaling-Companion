import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.profile_manager import ProfileManager
from companion.services.adaptive_benchmark import cap_enforcement_preflight, capture_metrics, headroom_recovery, presentmon_trial_evidence, source_cap_check
from companion.services.rtss_manager import RtssProfileManager
from scripts.benchmark_lossless_scaling import diagnostic_load_cycle, main, select_shader_load


class CapPreflightTests(unittest.TestCase):
    def test_isolated_valid_intervals_cannot_verify_a_cap(self):
        rows = [{"ProcessID": "100", "TimeInSeconds": str(i / 120),
                 "FrameTime": str(1000 / 120) if i == 400 else "NA"} for i in range(960)]
        with patch("companion.services.adaptive_benchmark.PresentMonCapture") as capture, \
                patch("companion.services.adaptive_benchmark.read_presentmon_csv", return_value=rows):
            capture.return_value.csv_files.return_value = ["frames.csv"]
            rtss = Mock()
            rtss.read_limit.return_value = 120
            result = cap_enforcement_preflight(rtss=rtss, profile=Mock(), presentmon=None,
                directory=".", process_names=["game.exe"], source_pid=100, fixed_cap=120, minimum=30)
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["initial"]["timed_intervals"], 1)
        rtss.apply_profile.assert_not_called()

    def test_static_cap_check_requires_timed_source_coverage(self):
        timing = dict(timed_intervals=1500, rows=1500, covered_seconds=25, frame_time_seconds=25,
                      span_seconds=29.99, source_fps=59.99)
        for fps, status in [(59.99, "within tolerance"), (52, "below cap"), (80, "above cap")]:
            timing["source_fps"] = fps
            self.assertEqual(source_cap_check(timing, 60, 30, 5)["status"], status)
        timing["covered_seconds"] = 3
        self.assertEqual(source_cap_check(timing, 60, 30, 5)["status"], "inconclusive")

    def test_ls_rows_cannot_substitute_for_missing_source_frames(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root/'ls-only.csv'
            path.write_text('Application,ProcessID,TimeInMs,MsBetweenPresents\n'+
                            '\n'.join(f'LosslessScaling.exe,200,{i*4},4' for i in range(2000)))
            with patch('companion.services.adaptive_benchmark.PresentMonCapture') as capture:
                capture.return_value.csv_files.return_value = [path]
                rtss = Mock()
                rtss.read_limit.return_value = 240
                result = cap_enforcement_preflight(rtss=rtss, profile=Mock(), presentmon=root/'p.exe',
                    directory=root, process_names=['LSBenchmark.exe', 'LosslessScaling.exe'],
                    source_pid=100, fixed_cap=240, minimum=30)
            self.assertEqual(result['status'], 'inconclusive')
            self.assertIn('no source frames', result['reason'])
            self.assertEqual(result['initial']['observed_process_rows'], {'200': 2000})
            self.assertEqual(result['initial']['raw_rows'], 0)
            self.assertFalse(result['runtime_enforcement_verified'])
            capture.assert_called_once_with(root/'p.exe', root/'cap-baseline', process_id=100)
            rtss.apply_profile.assert_not_called()

    def run_preflight(self, root, rates, *, seconds=8., fail_capture=None, fixed_cap=240, step_fps=None):
        limit = [fixed_cap]
        rtss = Mock()
        rtss.read_limit.side_effect = lambda _: limit[0]
        rtss.apply_profile.side_effect = lambda *_, **kw: limit.__setitem__(0, kw['framerate_limit'])
        captures = []

        def capture_factory(_exe, directory, *, process_id):
            self.assertEqual(process_id, 100)
            index = len(captures)
            capture = Mock()
            captures.append(capture)
            path = root / (Path(directory).name + '.csv')
            rate = rates[index]
            # Match the legacy schema in the uploaded diagnostic, including BOM.
            path.write_text('\ufeffProcessID,CPUStartTimeInMs,TimeInMs,MsBetweenPresents\n' +
                '\n'.join(f'100,{i*1000/rate},{i*1000/rate+1},{1000/rate}'
                          for i in range(int(seconds*rate))), encoding='utf-8')
            capture.csv_files.return_value = [path]
            if fail_capture == index:
                capture.wait.side_effect = RuntimeError('fixture ETW failure')
            return capture

        with patch('companion.services.adaptive_benchmark.PresentMonCapture', side_effect=capture_factory):
            try:
                result = cap_enforcement_preflight(rtss=rtss, profile=Mock(), presentmon=root/'p.exe',
                    directory=root, process_names=['game.exe'], source_pid=100, fixed_cap=fixed_cap,
                    minimum=30, step_fps=step_fps)
            finally:
                self.assertEqual(limit[0], fixed_cap)
                for capture in captures:
                    capture.stop.assert_called_once()
        return result, rtss, captures

    def test_sweep_keeps_measuring_below_an_unmet_starting_cap(self):
        caps = list(range(120, 29, -10))
        with tempfile.TemporaryDirectory() as folder:
            result, rtss, captures = self.run_preflight(
                Path(folder), [100, *[min(100, c) for c in caps[1:]], 100], fixed_cap=120, step_fps=10)
        self.assertEqual(result['status'], 'pass')
        self.assertEqual([step['requested_cap'] for step in result['steps']], caps)
        self.assertFalse(result['steps'][0]['runtime_enforced'])
        self.assertTrue(all(step['runtime_enforced'] for step in result['steps'][2:]))
        self.assertAlmostEqual(result['restored']['measured_fps'], 100)
        self.assertEqual(len(captures), 11)
        self.assertEqual([call.kwargs['framerate_limit'] for call in rtss.apply_profile.call_args_list],
                         [*caps[1:], 120])

    def test_sweep_restores_initial_cap_when_capture_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(RuntimeError, 'fixture ETW failure'):
                self.run_preflight(Path(folder), [120, 110], fixed_cap=120, step_fps=10, fail_capture=1)

    def test_measured_initial_reduced_and_restored_caps_are_required(self):
        with tempfile.TemporaryDirectory() as folder:
            result, rtss, captures = self.run_preflight(Path(folder), [240, 216, 240])
        self.assertEqual(result['status'], 'pass')
        self.assertTrue(result['runtime_enforcement_verified'])
        self.assertAlmostEqual(result['initial']['measured_fps'], 240)
        self.assertAlmostEqual(result['after_fps'], 216)
        self.assertTrue(result['restored']['runtime_enforced'])
        self.assertEqual(len(captures), 3)
        self.assertEqual([c.kwargs['framerate_limit'] for c in rtss.apply_profile.call_args_list], [216, 240])

    def test_ignored_initial_cap_stops_after_first_short_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            result, rtss, captures = self.run_preflight(Path(folder), [440])
        self.assertEqual(result['status'], 'fail')
        self.assertFalse(result['runtime_enforcement_verified'])
        self.assertIn('hook attachment', result['reason'])
        self.assertEqual(len(captures), 1)
        rtss.apply_profile.assert_not_called()

    def test_underpowered_or_short_capture_cannot_pass(self):
        for rate, seconds in ((25, 8), (240, 1)):
            with self.subTest(rate=rate, seconds=seconds), tempfile.TemporaryDirectory() as folder:
                result, rtss, captures = self.run_preflight(Path(folder), [rate] * 3, seconds=seconds)
                self.assertEqual(result['status'], 'inconclusive')
                self.assertFalse(result['runtime_enforcement_verified'])

    def test_ignored_reduction_or_restoration_cannot_pass(self):
        for rates in ([240, 240, 240], [240, 216, 216]):
            with self.subTest(rates=rates), tempfile.TemporaryDirectory() as folder:
                result, _, _ = self.run_preflight(Path(folder), rates)
                self.assertEqual(result['status'], 'fail')
                self.assertFalse(result['runtime_enforcement_verified'])

    def test_capture_exception_restores_cap_and_closes_all_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(RuntimeError, 'fixture ETW failure'):
                self.run_preflight(Path(folder), [240, 216], fail_capture=1)

    def test_uploaded_timestamp_aliases_preserve_warmup_and_duration(self):
        for column in ('CPUStartTimeInMs', 'TimeInMs', 'CPUStartQPCTimeInMs'):
            with self.subTest(column=column), tempfile.TemporaryDirectory() as folder:
                path = Path(folder)/'frames.csv'
                path.write_text(f'ProcessID,{column},MsBetweenPresents\n100,0,999\n'
                                '100,1000,999\n100,2000,10\n100,3000,10\n')
                metrics = capture_metrics([path], 100)
                self.assertEqual(metrics['rows'], 2)
                self.assertEqual(metrics['span_seconds'], 3)
                self.assertEqual(metrics['metrics']['frame_time_ms']['mean'], 10)

    def test_legacy_qpc_header_aligns_native_trials_without_using_relative_time(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'qpc.csv'
            lines = ['ProcessID,SwapChainAddress,TimeInSeconds,CPUStartQPCTimeInMs,MsBetweenPresents,MsBetweenDisplayChange']
            for start, cap, slow in ((10000, 100, True), (20000, 90, False)):
                for i in range(cap*2):
                    lines.append(f'100,0x1,0,{start+i*1000/cap},{1000/cap},10')
                for i in range(200):
                    interval = 18 if slow and i%5 == 0 else 10
                    lines.append(f'200,0xabc,0,{start+i*10},{interval},{interval}')
            path.write_text('\n'.join(lines))
            decision = {'pacing': {'swapchain': 0xabc}, 'comparison': {
                'beforeWindows': [[10000, 12000]], 'afterWindows': [[20000, 22000]],
                'previousLimit': 100, 'proposedLimit': 90}}
            result = presentmon_trial_evidence([path], 100, 200, [decision])[0]
            self.assertEqual(result['status'], 'pass')
            self.assertTrue(result['cap_enforced'])
            # Relative CSV time must never be mistaken for the native QPC clock.
            path.write_text('\n'.join(lines).replace('CPUStartQPCTimeInMs', 'UnrelatedTime'))
            self.assertEqual(presentmon_trial_evidence([path], 100, 200, [decision])[0]['status'], 'inconclusive')


class HeadroomPressureTests(unittest.TestCase):
    def test_cycle_releases_pressure_before_spikes_and_restores_selected_load(self):
        for selected in (16, 128, 4096):
            phases = diagnostic_load_cycle(selected)
            self.assertTrue(all(16 <= load <= 4096 for _, _, load in phases))
            self.assertLess(phases[0][2], phases[1][2])
            self.assertEqual(phases[0][2], phases[2][2])
            self.assertGreaterEqual(phases[3][0] - phases[2][0], 60)
            self.assertEqual(sum(label == "spike" for _, label, _ in phases), 3)
            self.assertEqual(phases[-1][1:], ("fixed", selected))

    @patch("scripts.benchmark_lossless_scaling.time.sleep")
    def test_pressure_search_holds_selected_load(self, _sleep):
        loads = []
        def set_load(value):
            loads.append(value)
            return True
        result = select_shader_load(64, 20, set_load,
                                    lambda: {"gpu_headroom_percent": max(0, 80 - loads[-1] / 2)})
        self.assertEqual(result["status"], "pressure_observed")
        self.assertEqual(result["shader_load"], loads[-1])
        self.assertEqual(loads, [64, 128])
        result = select_shader_load(64, 20, set_load, lambda: {"gpu_headroom_percent": 90})
        self.assertEqual(result["status"], "unexercised")
        self.assertLessEqual(max(loads), 4096)

    def test_recovery_requires_pressure_source_response_and_sustained_reserve(self):
        samples = [{"elapsed_seconds": i, "current_limit": 120 if i < 10 else 100,
                    "gpu_headroom_percent": 6 if i <= 10 else 21} for i in range(60)]
        headroom = {"settling_seconds": 30, "sustained_target_reached": True,
                    "settling_headroom_percent": {"median": 21}}
        before = {"sufficient_evidence": True, "requested_cap": 120, "measured_fps": 118}
        after = {"sufficient_evidence": True, "requested_cap": 100, "measured_fps": 100,
                 "runtime_enforced": True}
        def check(rows=samples, summary=headroom, final=after):
            return headroom_recovery(rows, summary, before, final, 20)["status"]
        self.assertEqual(check(), "pass")
        self.assertEqual(check([dict(s, current_limit=120) for s in samples]), "unexercised")
        self.assertEqual(check(final=dict(after, measured_fps=120)), "fail")
        self.assertEqual(check(final=dict(after, sufficient_evidence=False)), "inconclusive")
        self.assertEqual(check(summary=dict(headroom, sustained_target_reached=False)), "fail")


class BenchmarkPrelaunchTests(unittest.TestCase):
    def test_profile_precedes_launch_and_preflight_gates_long_capture_with_cleanup(self):
        for stage in ('launch_failure', 'preflight_failure', 'inconclusive', 'preflight_pass'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                workload = root/'LSBenchmark.exe'
                workload.write_bytes(b'fixture')
                settings = root/'Settings.xml'
                managers = [ProfileManager(root/'config'), ProfileManager(root/'limiter')]
                manager = managers[0]
                manager.config.lossless_scaling_exe_path = str(root/'LosslessScaling.exe')
                manager.config.lossless_settings_xml_path = str(settings)
                rtss = RtssProfileManager()
                rtss_root = root/'rtss'
                profiles = rtss_root/'Profiles'
                profiles.mkdir(parents=True)
                profile_path = profiles/'LSBenchmark.exe.cfg'
                original = '[Framerate]\nLimit=72\nLimitDenominator=1\nSyncLimiter=2\n[Hooking]\nEnableOSD=0\n'
                profile_path.write_text(original)
                process = Mock(pid=100)
                process.poll.return_value = None
                process.wait.return_value = 0
                events = []

                def set_detection(install, process_name, level):
                    self.assertEqual(install, rtss_root)
                    self.assertEqual(process_name, 'LSBenchmark.exe')
                    self.assertEqual(level, 3)
                    events.append('detection')
                    profile_path.write_text(profile_path.read_text() + '; fixture High detection\n')

                def launch(*_, **kw):
                    self.assertEqual('; fixture High detection' in profile_path.read_text(), stage == 'launch_failure')
                    self.assertEqual(rtss._get_value(profile_path.read_text(), 'Framerate', 'Limit'), 240)
                    self.assertEqual(kw['startupinfo'].wShowWindow, 1)
                    events.append('launch')
                    if stage == 'launch_failure':
                        raise RuntimeError('fixture launch failure')
                    return process

                def preflight(**kw):
                    events.append('preflight')
                    self.assertEqual(kw['fixed_cap'], 240)
                    return {'status': {'preflight_pass': 'pass', 'inconclusive': 'inconclusive'}.get(stage, 'fail'),
                            'reason': 'fixture cap ignored', 'initial': {'measured_fps': 440}}

                def long_capture(*_):
                    events.append('long_capture')
                    raise RuntimeError('fixture reached long capture')

                inspector, capture = Mock(), Mock()
                patches = [
                    patch('scripts.benchmark_lossless_scaling.ProfileManager', side_effect=managers),
                    patch('scripts.benchmark_lossless_scaling.ProcessWatcher'),
                    patch('scripts.benchmark_lossless_scaling.LosslessScalingInspector', inspector),
                    patch('scripts.benchmark_lossless_scaling.AutomationController'),
                    patch('scripts.benchmark_lossless_scaling.resolve_presentmon', return_value=root/'p.exe'),
                    patch('scripts.benchmark_lossless_scaling.RtssProfileManager', return_value=rtss),
                    patch.object(rtss, 'detect_install', return_value=rtss_root),
                    patch.object(rtss, 'status', return_value={'installed': True, 'running': True}),
                    patch.object(rtss, '_notify_rtss', return_value=True),
                    patch.object(rtss, '_set_detection_level', side_effect=set_detection),
                    patch('companion.services.managed_runtime.ManagedRuntime', return_value=Mock(settings=settings)),
                    patch('scripts.benchmark_lossless_scaling.external_dll_search'),
                    patch('scripts.benchmark_lossless_scaling.subprocess.Popen', side_effect=launch),
                    patch('scripts.benchmark_lossless_scaling.find_largest_window', return_value=123),
                    patch('scripts.benchmark_lossless_scaling.focus_window', return_value=True),
                    patch('scripts.benchmark_lossless_scaling.find_process_id', return_value=200),
                    patch('companion.services.adapter_report.configured_process', return_value=(200, 1.)),
                    patch('scripts.benchmark_lossless_scaling.DynamicLimiterController'),
                    patch('scripts.benchmark_lossless_scaling.select_shader_load', return_value={}),
                    patch('scripts.benchmark_lossless_scaling.measure_source_cap', return_value={}),
                    patch('companion.services.adaptive_benchmark.cap_enforcement_preflight', side_effect=preflight),
                    patch('scripts.benchmark_lossless_scaling.PresentMonCapture', capture),
                ]
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    inspector.return_value.detect_lossless_scaling_overlay_window.return_value = (False, None)
                    capture.return_value.start.side_effect = long_capture
                    result = main(['--benchmark-exe', str(workload), '--dynamic-limiter', '--duration', '300', '--maximum-fps', '240',
                                   '--yes', '--report-dir', str(root/'reports'),
                                   *(['--rtss-high-detection'] if stage == 'launch_failure' else [])])
                self.assertEqual(result, 4 if stage == 'inconclusive' else 2)
                expected = ['detection', 'launch'] if stage == 'launch_failure' else ['launch']
                if stage != 'launch_failure':
                    expected.append('preflight')
                if stage == 'preflight_pass':
                    expected.extend(['preflight', 'long_capture'])
                report = json.loads(next((root/'reports').glob('*/result.json')).read_text())
                self.assertEqual(events, expected, report.get('error'))
                # Real profile writes and rollback preserve the user's existing keys.
                self.assertEqual(profile_path.read_text(), original)
                self.assertTrue(report['rtss_profile_restored'])
                if stage == 'launch_failure':
                    self.assertTrue(report['rtss_detection_restored'])
                    self.assertEqual(report['rtss_detection'], {'process': 'LSBenchmark.exe', 'level': 3})
                else:
                    self.assertEqual(report['rtss_prelaunch']['detection'], 'configured')
                if stage == 'inconclusive':
                    self.assertEqual(report['dynamic_limiter_benchmark']['status'], 'inconclusive')
                self.assertEqual(report['rtss_prelaunch']['stored_cap'], 240)
                if stage == 'preflight_failure':
                    self.assertIn('before the long test', report['error'])
                    self.assertEqual(report['cap_response']['status'], 'fail')


if __name__ == '__main__':
    unittest.main()
