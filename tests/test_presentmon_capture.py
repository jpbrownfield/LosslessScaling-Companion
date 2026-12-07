import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from companion.services import performance_benchmark as benchmark


class PresentMonCaptureTests(unittest.TestCase):
    def test_pid_filter_does_not_depend_on_name_lookup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root/'PresentMon.exe'
            exe.touch()
            capture = benchmark.PresentMonCapture(exe, root/'capture', process_id=100)
            command = capture.command(['LSBenchmark.exe', 'LosslessScaling.exe'], 8)
            self.assertEqual(command[command.index('--process_id')+1], '100')
            self.assertNotIn('--process_name', command)
            self.assertIn('--multi_csv', command)
            self.assertEqual(capture.command([], 8), command)
            for pid in (True, 0, -1, '100', 1.5):
                with self.subTest(pid=pid), self.assertRaises(ValueError):
                    benchmark.PresentMonCapture(exe, root/'capture', process_id=pid)

    def test_capture_keeps_exact_command_output_and_exit_status(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root/'PresentMon.exe'
            exe.touch()
            capture = benchmark.PresentMonCapture(exe, root/'capture', process_id=100)
            process = Mock(pid=200)
            process.poll.return_value = None
            process.wait.return_value = 0

            def launch(command, **kwargs):
                kwargs['stdout'].write(b'fixture recorder output\n')
                kwargs['stderr'].write('fixture warning'.encode('utf-16'))
                return process

            with patch.object(benchmark.subprocess, 'Popen', side_effect=launch) as popen, patch.object(benchmark.time, 'sleep'):
                capture.start(['game.exe'], 8)
                process.poll.return_value = 0
                capture.wait(20)
                capture.stop()
            manifest = json.loads((capture.output_dir/'presentmon-capture.json').read_text())
            self.assertEqual(manifest['command'], popen.call_args.args[0])
            self.assertEqual((manifest['targetPid'], manifest['recorderPid'], manifest['returnCode']), (100, 200, 0))
            self.assertEqual(capture._read_stderr(), 'fixture warning')
            self.assertIn('fixture recorder output', (capture.output_dir/'presentmon.stdout.log').read_text())
            self.assertIsNone(capture._stdout_stream)
            self.assertIsNone(capture._stderr_stream)

    def test_utf16_startup_failure_is_readable_and_streams_close(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root/'PresentMon.exe'
            exe.touch()
            capture = benchmark.PresentMonCapture(exe, root/'capture')
            process = Mock(pid=200)
            process.poll.return_value = 6

            def launch(*_, **kwargs):
                kwargs['stderr'].write('Access denied: ETW trace session'.encode('utf-16'))
                return process

            with patch.object(benchmark.subprocess, 'Popen', side_effect=launch), patch.object(benchmark.time, 'sleep'):
                with self.assertRaisesRegex(RuntimeError, 'Access denied: ETW trace session'):
                    capture.start(['game.exe'], 8)
            self.assertIsNone(capture._stderr_stream)
            self.assertIsNone(capture._stdout_stream)
            self.assertEqual(json.loads((capture.output_dir/'presentmon-capture.json').read_text())['returnCode'], 6)


class WorkloadEvidenceTests(unittest.TestCase):
    def test_close_only_targets_the_owned_window_without_activation(self):
        user = Mock()

        def owner(hwnd, pointer):
            pointer._obj.value = 100 if hwnd == 123 else 999
            return 7

        user.GetWindowThreadProcessId.side_effect = owner
        with patch.object(benchmark, 'user32', user):
            self.assertFalse(benchmark.request_workload_close(100, 456))
            user.PostMessageW.assert_not_called()
            self.assertTrue(benchmark.request_workload_close(100, 123))
            user.PostMessageW.assert_called_once_with(123, 0x0010, 0, 0)
        user.SetForegroundWindow.assert_not_called()

    def test_render_logs_are_bound_to_the_workload_and_cannot_certify_cap_enforcement(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'workload.log'
            rows = [{'kind': 'workload_presentation', 'version': 1, 'pid': pid,
                     'stage': 'finished', 'calls': 200, 'submitted': 0, 'occluded': 200} for pid in (100, 999)]
            path.write_text('unrelated log\n'+json.dumps(rows[0])+'\n'+json.dumps(rows[1])+'\n{partial')
            evidence = benchmark.workload_presentation_evidence(path, 100)
            self.assertTrue(evidence['available'])
            self.assertEqual(evidence['snapshots'], [rows[0]])
            self.assertIn('not delivered FPS', evidence['scope'])
            self.assertNotIn('runtime_enforced', evidence)
