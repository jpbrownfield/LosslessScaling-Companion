import unittest
import json
import os
import uuid
from pathlib import Path
import tempfile
from unittest.mock import patch

from companion.services.single_instance import SingleInstanceGuard


def _unique(prefix="test"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class SingleInstanceGuardTests(unittest.TestCase):
    def test_ls_startup_recheck_runs_once_and_expires_after_a_long_pause(self):
        import threading
        from unittest.mock import Mock, call
        from companion.core.state import AppState
        from companion.main import CompanionApplication

        for ticks, expected in [([9, 10, 11, 30], 1), ([60, 61], 0)]:
            with self.subTest(ticks=ticks), patch("companion.main.time") as clock, \
                    patch("companion.main.maintain_runtime_logs"), patch("companion.main.threading.Thread"):
                app = CompanionApplication()
                app.simulation_mode = False
                app.profile_manager = Mock(repair_session=False)
                app.profile_manager.config.auto_launch_lossless_scaling = True
                app.profile_manager.config.lossless_control_configured = False
                app.state = AppState()
                app.automation = Mock(_lock=threading.RLock())
                app._settings_backup_ready = True
                app._instance_guard = None
                app.tray = Mock()
                app.hotkey_listener = Mock()
                app.process_watcher = Mock()
                app.process_watcher.close_manual_lossless_instances.side_effect = [True, False]
                app.process_lasso_monitor = Mock()
                app.ls_inspector = Mock()
                app.dynamic_limiter = Mock()
                app._observe_scaling_target = Mock()
                clock.monotonic.return_value = 0
                app._run()
                startup = app.process_watcher.start_lossless_runtime
                startup.assert_called_once_with()
                self.assertEqual(app._ls_startup_recheck_at, 10)
                for tick in ticks:
                    app.running = True
                    clock.monotonic.return_value = tick
                    clock.sleep.side_effect = lambda _: setattr(app, "running", False)
                    app._run_process_monitor()
                    if tick < 10:
                        startup.assert_called_once_with()
                    if tick <= 10:
                        app.tray._notify.assert_not_called()
                self.assertEqual(startup.call_args_list, [call()] + [call(recheck=True)] * expected)
                app.tray._notify.assert_called_once_with(
                    "Running Lossless Scaling manually will conflict with LS Companion. "
                    "Please close LS companion if you want to use Lossless Scaling manually."
                )

    def test_update_reopens_dashboard_only_after_server_starts(self):
        from unittest.mock import AsyncMock, Mock
        from companion.main import CompanionApplication

        for reopen in (True, False):
            app = CompanionApplication()
            app.running = True
            app.server = AsyncMock()
            app.tray = Mock()
            events = []

            async def ready():
                events.append("listening")
                if not reopen:
                    app.running = False

            def dashboard(*args):
                events.append("dashboard")
                app.running = False

            app.server.start.side_effect = ready
            app.tray._open_dashboard.side_effect = dashboard
            argv = ["Companion.exe"] + (["--reopen-dashboard"] if reopen else [])
            with patch("sys.argv", argv):
                app._run_async_server()
            self.assertEqual(events, ["listening", "dashboard"] if reopen else ["listening"])

    def test_second_launch_signals_owner_before_touching_profile_storage(self):
        from companion.main import CompanionApplication
        with patch("companion.main.SingleInstanceGuard") as factory, patch("companion.main.ProfileManager") as manager:
            guard = factory.return_value
            guard.acquire.return_value = False
            CompanionApplication().start()
            guard.request_dashboard.assert_called_once_with()
            manager.assert_not_called()
            guard.release.assert_not_called()

    def test_initialization_failure_releases_guard(self):
        from companion.main import CompanionApplication
        with patch("companion.main.SingleInstanceGuard") as factory, patch("companion.main.ProfileManager") as manager:
            guard = factory.return_value
            def fail(config_dir):
                guard.acquire.assert_called_once_with()
                raise OSError("unreadable settings")
            manager.side_effect = fail
            with self.assertRaisesRegex(OSError, "unreadable"):
                CompanionApplication().start()
            guard.release.assert_called_once_with()

    def test_dashboard_request_is_pid_bound_and_consumed_once(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.single_instance._lock_file_path", return_value=Path(directory) / "companion.lock"
        ):
            owner = SingleInstanceGuard("activation-test")
            self.assertTrue(owner.acquire())
            try:
                requester = SingleInstanceGuard("activation-test")
                requester.holder_pid = os.getpid()
                self.assertTrue(requester.request_dashboard())
                self.assertTrue(owner.consume_dashboard_request())
                self.assertFalse(owner.consume_dashboard_request())
                path = Path(directory) / "companion.activate"
                path.write_text(json.dumps({"pid": -1}), encoding="utf-8")
                self.assertFalse(owner.consume_dashboard_request())
            finally:
                owner.release()

    def test_second_acquire_fails_while_first_is_held(self):
        name = _unique("hold")
        first = SingleInstanceGuard(name)
        self.assertTrue(first.acquire())
        try:
            second = SingleInstanceGuard(name)
            self.assertFalse(second.acquire())
            self.assertIsNotNone(second.holder_pid)
        finally:
            first.release()

    def test_acquire_succeeds_after_release(self):
        name = _unique("release")
        guard = SingleInstanceGuard(name)
        self.assertTrue(guard.acquire())
        guard.release()
        again = SingleInstanceGuard(name)
        self.assertTrue(again.acquire())
        again.release()

    def test_simulation_and_production_use_separate_guards(self):
        production = SingleInstanceGuard("companion")
        simulation = SingleInstanceGuard("simulation-test")
        self.assertNotEqual(production.mutex_name, simulation.mutex_name)
        if not production.acquire():
            self.skipTest("LS Companion is already running; production mutex is held")
        try:
            self.assertTrue(simulation.acquire())
            simulation.release()
        finally:
            production.release()


if __name__ == "__main__":
    unittest.main()
