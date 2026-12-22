import tempfile
import unittest
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.state import AppState
from companion.services.process_lasso_monitor import (
    _LOG_FOLDER_ARGUMENT_RE,
    ProcessLassoLogTailer,
    ProcessLassoScalingMonitor,
    parse_performance_mode_line,
)
from companion.services.process_watcher import ProcessInfo, ProcessWatcher


class ProcessLassoRuntimePathTests(unittest.TestCase):
    def test_only_lasso_command_lines_are_read_and_inaccessible_instances_are_skipped(self):
        unrelated = Mock()
        unrelated.name.return_value = "game.exe"
        inaccessible = Mock()
        inaccessible.name.return_value = "processlasso.exe"
        inaccessible.as_dict.side_effect = OSError(127, "Command line unavailable")
        lasso = Mock()
        lasso.name.return_value = "ProcessGovernor.exe"
        lasso.as_dict.return_value = {"cmdline": ["ProcessGovernor.exe", "/LogFolder=C:/LassoLogs"],
                                     "exe": "C:/ProcessLasso/ProcessGovernor.exe"}
        with patch("companion.services.process_lasso_monitor.psutil.process_iter",
                   return_value=[unrelated, inaccessible, lasso]):
            paths = list(ProcessLassoLogTailer.runtime_paths())
        unrelated.as_dict.assert_not_called()
        self.assertIn(Path("C:/LassoLogs/processlasso.log"), paths)


class ProcessLassoWindowTests(unittest.TestCase):
    def test_visible_window_is_preferred_over_an_earlier_hidden_window(self):
        native = Mock()
        native.IsWindowVisible.side_effect = lambda hwnd: hwnd == 100
        native.IsIconic.return_value = False
        native.GetWindowTextLengthW.return_value = 4
        native.GetWindowThreadProcessId.side_effect = lambda _hwnd, pointer: setattr(pointer._obj, 'value', 4312)

        def window_rect(_hwnd, pointer):
            pointer._obj.right = 800
            pointer._obj.bottom = 600

        def enumerate_windows(callback, _extra):
            for hwnd in (99, 100):
                if not callback(hwnd, 0):
                    break

        native.GetWindowRect.side_effect = window_rect
        native.EnumWindows.side_effect = enumerate_windows
        with patch('companion.services.process_watcher.user32', native):
            self.assertEqual(ProcessWatcher._visible_hwnd_for_pid(4312, include_hidden=True), 100)

    def test_hidden_and_minimized_windows_are_eligible_only_for_explicit_lookup(self):
        for minimized in (False, True):
            with self.subTest(minimized=minimized):
                native = Mock()
                native.IsWindowVisible.return_value = False
                native.IsIconic.return_value = minimized
                native.GetWindowTextLengthW.return_value = 4

                def owner_pid(_hwnd, pointer):
                    pointer._obj.value = 4312

                def window_rect(_hwnd, pointer):
                    pointer._obj.right = 160 if minimized else 800
                    pointer._obj.bottom = 28 if minimized else 600

                native.GetWindowThreadProcessId.side_effect = owner_pid
                native.GetWindowRect.side_effect = window_rect
                native.EnumWindows.side_effect = lambda callback, _extra: callback(99, 0)
                with patch('companion.services.process_watcher.user32', native):
                    self.assertIsNone(ProcessWatcher._visible_hwnd_for_pid(4312))
                    self.assertEqual(ProcessWatcher._visible_hwnd_for_pid(4312, include_hidden=True), 99)
                    self.assertIsNone(ProcessWatcher._visible_hwnd_for_pid(9999, include_hidden=True))

    def test_process_lookup_includes_hidden_windows_and_pins_the_requested_pid(self):
        entries = [
            {"pid": 9999, "name": "Game.exe", "exePath": "C:/Other/Game.exe"},
            {"pid": 4312, "name": "Game.exe", "exePath": "C:/Games/Game.exe"},
        ]
        native = Mock()
        native.GetWindowTextLengthW.return_value = 4
        native.GetWindowTextW.side_effect = lambda _hwnd, buffer, _length: setattr(buffer, 'value', 'Game')
        with patch('companion.services.process_watcher.user32', native), \
                patch.object(ProcessWatcher, 'list_running_executables', return_value=entries) as processes, \
                patch.object(ProcessWatcher, '_visible_hwnd_for_pid', return_value=99) as windows:
            target = ProcessWatcher.find_window_for_process(process_name='GAME.EXE', pid=4312)
        processes.assert_called_once_with(visible_windows_only=False, filter_system=False, unique_names=False)
        windows.assert_called_once_with(4312, include_hidden=True)
        self.assertEqual((target.pid, target.hwnd, target.title), (4312, 99, 'Game'))

    def test_dashboard_groups_names_but_pid_lookup_includes_all_instances(self):
        processes = [SimpleNamespace(info={"pid": pid, "name": "Game.exe", "exe": "Game.exe"})
                     for pid in (9999, 4312)]
        native = Mock()
        native.GetWindowTextLengthW.return_value = 4
        with patch("companion.services.process_watcher.psutil.process_iter", return_value=processes), \
                patch.object(ProcessWatcher, "get_processes_with_visible_windows", return_value={4312: "Game"}), \
                patch.object(ProcessWatcher, "_visible_hwnd_for_pid", return_value=99), \
                patch("companion.services.process_watcher.user32", native):
            self.assertEqual(len(ProcessWatcher.list_running_executables(False)), 1)
            window = ProcessWatcher.find_window_for_process(process_name="game.exe", pid=4312)
            self.assertEqual(window.pid, 4312)

    def test_restoration_precedes_foreground_verification(self):
        for minimized, visible in ((True, True), (False, False)):
            with self.subTest(minimized=minimized, visible=visible):
                watcher = ProcessWatcher(Mock(), AppState())
                native = Mock()
                native.IsWindow.return_value = True
                native.IsIconic.return_value = minimized
                native.IsWindowVisible.return_value = visible
                native.GetWindowThreadProcessId.side_effect = lambda _hwnd, pointer: setattr(pointer._obj, 'value', 4312)

                def focused(pid, hwnd):
                    native.ShowWindow.assert_called_once_with(99, 9)
                    return (pid, hwnd) == (4312, 99)

                with patch('companion.services.process_watcher.user32', native), \
                        patch.object(watcher, 'focus_window_identity', side_effect=focused):
                    self.assertTrue(watcher.focus_window(ProcessInfo(4312, 'Game.exe', 'C:/Games/Game.exe', 'Game', 99), restore_hidden=True))
                self.assertEqual(watcher.state.current_foreground_hwnd, 99)

    def test_reused_window_handle_is_never_restored(self):
        watcher = ProcessWatcher(Mock(), AppState())
        native = Mock()
        native.IsWindow.return_value = True
        native.GetWindowThreadProcessId.side_effect = lambda _hwnd, pointer: setattr(pointer._obj, 'value', 9999)
        with patch('companion.services.process_watcher.user32', native), \
                patch.object(watcher, 'focus_window_identity') as focus:
            self.assertFalse(watcher.focus_window(ProcessInfo(4312, 'Game.exe', 'C:/Games/Game.exe', 'Game', 99), restore_hidden=True))
        native.ShowWindow.assert_not_called()
        focus.assert_not_called()


class ProcessLassoParserTests(unittest.TestCase):
    def test_parses_started_csv_event_and_adjacent_pid(self):
        event = parse_performance_mode_line(
            '"2026-09-05 12:00:00","Game.exe","4312","Performance Mode engaged"'
        )
        self.assertIsNotNone(event)
        self.assertTrue(event.active)
        self.assertEqual(event.process_name, "Game.exe")
        self.assertEqual(event.pid, 4312)

    def test_parses_ended_event_with_explicit_pid(self):
        event = parse_performance_mode_line(
            '"Performance Mode disengaged for Game.exe (PID: 4312)"'
        )
        self.assertIsNotNone(event)
        self.assertFalse(event.active)
        self.assertEqual(event.pid, 4312)
        self.assertEqual(event.process_name, "Game.exe")
        self.assertFalse(event.pid_is_hint)

    def test_ignores_unrelated_log_entry(self):
        self.assertIsNone(parse_performance_mode_line('"Game.exe","priority changed"'))

    def test_tailer_starts_at_eof_and_reads_only_appended_records(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "prolasso.log"
            path.write_text('"Old.exe","Performance Mode engaged"\n', encoding="utf-8")
            events = []
            tailer = ProcessLassoLogTailer(events.append)
            self.assertEqual(tailer.poll(str(path)), 0)
            with path.open("a", encoding="utf-8") as stream:
                stream.write('"Game.exe","4312","Performance Mode engaged"\n')
            self.assertEqual(tailer.poll(str(path)), 1)
            self.assertEqual([event.process_name for event in events], ["Game.exe"])

    def test_auto_detection_uses_registry_log_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "prolasso.log"
            path.write_text("", encoding="utf-8")
            with (
                patch.object(ProcessLassoLogTailer, "runtime_paths", return_value=iter(())),
                patch.object(
                    ProcessLassoLogTailer,
                    "registry_paths",
                    return_value=iter((path,)),
                ),
            ):
                self.assertEqual(ProcessLassoLogTailer.resolve_path(None), path)

    def test_auto_detection_finds_current_processlasso_log_name(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder)
            path = local / "ProcessLasso" / "processlasso.log"
            path.parent.mkdir()
            path.write_text("", encoding="utf-8")
            with (
                patch.object(ProcessLassoLogTailer, "runtime_paths", return_value=iter(())),
                patch.object(ProcessLassoLogTailer, "registry_paths", return_value=iter(())),
                patch.dict(os.environ, {"LOCALAPPDATA": str(local), "APPDATA": "", "PROGRAMDATA": ""}),
            ):
                self.assertEqual(ProcessLassoLogTailer.resolve_path(None), path)

    def test_auto_detection_prefers_newest_live_log(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            current = root / "processlasso.log"
            legacy = root / "prolasso.log"
            current.write_text("current", encoding="utf-8")
            legacy.write_text("legacy", encoding="utf-8")
            os.utime(legacy, (1, 1))
            os.utime(current, (2, 2))
            self.assertEqual(ProcessLassoLogTailer.resolve_path(str(root)), current)

    def test_log_folder_command_line_supports_quoted_paths(self):
        match = _LOG_FOLDER_ARGUMENT_RE.search(
            'ProcessGovernor.exe /LogFolder="C:\\Process Lasso\\Logs"'
        )
        self.assertEqual(match.group(1), r"C:\Process Lasso\Logs")


class ProcessLassoScalingTests(unittest.TestCase):
    @staticmethod
    def make_event(active=True, pid=4312):
        verb = "engaged" if active else "disengaged"
        return parse_performance_mode_line(
            f'"Game.exe","{pid}","Performance Mode {verb}"'
        )

    def test_explicit_profile_takes_priority_over_default(self):
        profile = Profile(id="game", name="Game", target_process="Game.exe")
        default = Profile(id="default-game", name="Game Default", is_default=True, auto_scale=False)
        config = SimpleNamespace(
            process_lasso_performance_mode_scaling=True,
            process_lasso_log_path=None,
            profiles=[default, profile],
        )
        manager = SimpleNamespace(
            config=config,
            match_target_profile=Mock(return_value=profile),
        )
        state = AppState()
        watcher = Mock()
        window = ProcessInfo(4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99)
        watcher.find_window_for_process.return_value = window
        watcher.focus_window.return_value = True
        automation = Mock()

        def activate(selected, _path, **_kwargs):
            state.current_active_profile = selected

        automation.activate_profile.side_effect = activate
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)
        monitor._handle_event(
            parse_performance_mode_line(
                '"Game.exe","4312","Performance Mode engaged"'
            )
        )

        automation.set_scaling.assert_called_once_with(
            True,
            profile,
            reason="process_lasso_performance_mode:4312",
            target_pid=4312,
            target_hwnd=99,
        )
        self.assertFalse(default.auto_scale)

    def test_unprofiled_performance_mode_process_uses_default_without_changing_auto_scale(self):
        default = Profile(id="default-game", name="Game Default", is_default=True, auto_scale=False)
        specific = Profile(id="other", name="Other", target_process="Other.exe", auto_scale=True)
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
                profiles=[default, specific],
            ),
            match_target_profile=Mock(return_value=None),
        )
        state = AppState()
        watcher = Mock()
        window = ProcessInfo(4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99)
        watcher.find_window_for_process.return_value = window
        watcher.focus_window.return_value = True
        automation = Mock()
        automation.activate_profile.side_effect = (
            lambda selected, _path, **_kwargs: setattr(state, "current_active_profile", selected)
        )
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)

        monitor._handle_event(self.make_event())

        automation.activate_profile.assert_called_once_with(
            default,
            window.exe_path,
            target_pid=4312,
            target_hwnd=99,
            suppress_auto_scale=True,
            source="Process Lasso",
        )
        automation.set_scaling.assert_called_once_with(
            True,
            default,
            reason="process_lasso_performance_mode:4312",
            target_pid=4312,
            target_hwnd=99,
        )
        watcher.find_window_for_process.assert_called_once_with(process_name="Game.exe", pid=4312)
        watcher.focus_window.assert_called_once_with(window, restore_hidden=True)
        self.assertFalse(default.auto_scale)
        self.assertTrue(specific.auto_scale)

    def test_performance_mode_exit_does_not_unscale(self):
        config = SimpleNamespace(
            process_lasso_performance_mode_scaling=True,
            process_lasso_log_path=None,
        )
        manager = SimpleNamespace(config=config)
        state = AppState()
        state.is_scaling_active = True
        state.scaling_trigger = "process_lasso_performance_mode:4312"
        automation = Mock()
        monitor = ProcessLassoScalingMonitor(manager, state, Mock(), automation)
        monitor._owned_triggers["game.exe"] = state.scaling_trigger

        monitor._handle_event(
            parse_performance_mode_line(
                '"Game.exe","Performance Mode disengaged"'
            )
        )

        automation.set_scaling.assert_not_called()
        self.assertNotIn("game.exe", monitor._owned_triggers)

    def test_already_auto_scaled_profile_does_not_emit_second_hotkey(self):
        profile = Profile(
            id="game", name="Game", target_process="Game.exe", auto_scale=True
        )
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
            ),
            match_target_profile=Mock(return_value=profile),
        )
        state = AppState()
        state.current_active_profile = profile
        state.is_scaling_active = True
        state.scaling_trigger = "focus"
        state.scaling_target_pid = 4312
        watcher = Mock()
        watcher.find_window_for_process.return_value = ProcessInfo(
            4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99
        )
        automation = Mock()
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)

        monitor._handle_event(self.make_event())

        automation.activate_profile.assert_not_called()
        automation.set_scaling.assert_not_called()
        watcher.focus_window.assert_not_called()
        self.assertFalse(monitor._pending_events)
        self.assertEqual(state.scaling_trigger, "focus")

    def test_default_profile_does_not_consume_another_games_performance_mode_event(self):
        default = Profile(id="default-game", name="Game Default", is_default=True)
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
                profiles=[default],
            ),
            match_target_profile=Mock(return_value=None),
        )
        state = AppState()
        state.current_active_profile = default
        state.is_scaling_active = True
        state.scaling_target_pid = 9999
        watcher = Mock()
        watcher.find_window_for_process.return_value = ProcessInfo(
            4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99
        )
        automation = Mock()
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)

        monitor._handle_event(self.make_event())

        self.assertIn("4312", monitor._pending_events)
        automation.activate_profile.assert_not_called()
        automation.set_scaling.assert_not_called()

    def test_event_before_visible_window_is_retried_instead_of_lost(self):
        profile = Profile(id="game", name="Game", target_process="Game.exe")
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
            ),
            match_target_profile=Mock(return_value=profile),
        )
        state = AppState()
        watcher = Mock()
        watcher.find_window_for_process.return_value = None
        watcher.focus_window.return_value = True
        automation = Mock()

        def activate(selected, _path, **_kwargs):
            state.current_active_profile = selected

        def scale(_active, _profile, **kwargs):
            state.is_scaling_active = True
            state.scaling_trigger = kwargs["reason"]
            return True

        automation.activate_profile.side_effect = activate
        automation.set_scaling.side_effect = scale
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)
        event = self.make_event()

        monitor._handle_event(event)
        self.assertIn(event.key, monitor._pending_events)
        automation.set_scaling.assert_not_called()

        watcher.find_window_for_process.return_value = ProcessInfo(
            4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99
        )
        monitor._pending_events[event.key].retry_at = 0
        monitor._retry_pending_events()

        automation.set_scaling.assert_called_once()
        self.assertFalse(monitor._pending_events)
        self.assertEqual(
            state.scaling_trigger, "process_lasso_performance_mode:4312"
        )

    def _missing_target(self, foreground):
        state = AppState()
        default = Profile(name="Game Default", is_default=True, auto_scale=False)
        manager = SimpleNamespace(config=SimpleNamespace(profiles=[default]),
                                  match_target_profile=Mock(return_value=None))
        watcher = Mock()
        watcher.find_window_for_process.return_value = None
        watcher.get_foreground_window_info.return_value = foreground
        watcher.focus_window.return_value = True
        automation = Mock()
        automation.activate_profile.side_effect = lambda profile, *a, **kw: setattr(
            state, "current_active_profile", profile)
        return ProcessLassoScalingMonitor(manager, state, watcher, automation)

    def test_foreground_same_name_corrects_only_an_unverified_column_for_a_unique_instance(self):
        window = ProcessInfo(15080, "Hemingway-Win64-Shipping.exe", "", "Game", 99)
        monitor = self._missing_target(window)
        event = parse_performance_mode_line('"hemingway-win64-shipping.exe",17,"Performance Mode engaged"')
        self.assertTrue(event.pid_is_hint)
        with patch.object(monitor, "_only_named_process", return_value=False):
            self.assertFalse(monitor._attempt_activation(event))
        with patch.object(monitor, "_only_named_process", return_value=True):
            explicit = parse_performance_mode_line('"hemingway-win64-shipping.exe","Performance Mode engaged PID: 17"')
            self.assertFalse(monitor._attempt_activation(explicit))
            monitor.automation.activate_profile.assert_not_called()
            self.assertTrue(monitor._attempt_activation(event))
        monitor.automation.set_scaling.assert_called_once_with(
            True, monitor.profile_manager.config.profiles[0], reason="process_lasso_performance_mode:15080",
            target_pid=15080, target_hwnd=99)

    def test_launcher_handoff_requires_a_verified_parent_and_uses_the_game_profile(self):
        window = ProcessInfo(14124, "sp26-cod.exe", "C:/Game/sp26-cod.exe", "Game", 900)
        monitor = self._missing_target(window)
        game = Profile(name="Actual game", target_process=window.name)
        monitor.profile_manager.match_target_profile.return_value = game
        event = parse_performance_mode_line('"cod.exe","Performance Mode engaged PID: 4312"')
        parent = Mock(pid=4312)
        parent.name.return_value = "cod.exe"
        with patch("companion.services.process_lasso_monitor.psutil.Process") as process:
            process.return_value.parents.return_value = []
            self.assertFalse(monitor._attempt_activation(event))
            parent.pid = 234
            process.return_value.parents.return_value = [parent]
            self.assertFalse(monitor._attempt_activation(event))
            monitor.automation.set_scaling.assert_not_called()
            parent.pid = 4312
            self.assertTrue(monitor._attempt_activation(event))
        monitor.process_watcher.focus_window.assert_called_once_with(window, restore_hidden=True)
        monitor.automation.set_scaling.assert_called_once_with(
            True, game, reason="process_lasso_performance_mode:4312", target_pid=14124, target_hwnd=900)

    def test_slow_game_does_not_scale_an_unrelated_foreground_and_can_start_after_15_seconds(self):
        monitor = self._missing_target(ProcessInfo(101, "browser.exe", "", "Browser", 900))
        event = self.make_event()
        with patch("companion.services.process_lasso_monitor.time.monotonic", return_value=100):
            monitor._handle_event(event)
        monitor.automation.activate_profile.assert_not_called()
        monitor.process_watcher.get_foreground_window_info.return_value = ProcessInfo(4312, "Game.exe", "", "Game", 77)
        with patch("companion.services.process_lasso_monitor.time.monotonic", return_value=155):
            monitor._retry_pending_events()
        monitor.automation.set_scaling.assert_called_once()
        self.assertFalse(monitor._pending_events)

    def test_performance_mode_exit_cancels_pending_start(self):
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
            )
        )
        state = AppState()
        watcher = Mock()
        watcher.find_window_for_process.return_value = None
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, Mock())
        start = self.make_event()

        monitor._handle_event(start)
        self.assertIn(start.key, monitor._pending_events)
        monitor._handle_event(self.make_event(active=False))

        self.assertFalse(monitor._pending_events)

    def test_unconfirmed_hotkey_is_not_retried_as_an_ambiguous_toggle(self):
        profile = Profile(id="game", name="Game", target_process="Game.exe")
        manager = SimpleNamespace(
            config=SimpleNamespace(
                process_lasso_performance_mode_scaling=True,
                process_lasso_log_path=None,
            ),
            match_target_profile=Mock(return_value=profile),
        )
        state = AppState()
        watcher = Mock()
        watcher.find_window_for_process.return_value = ProcessInfo(
            4312, "Game.exe", r"C:\Games\Game.exe", "Game", 99
        )
        watcher.focus_window.return_value = True
        automation = Mock()
        automation.activate_profile.side_effect = (
            lambda selected, _path, **_kwargs: setattr(
                state, "current_active_profile", selected
            )
        )
        automation.set_scaling.return_value = False
        monitor = ProcessLassoScalingMonitor(manager, state, watcher, automation)

        monitor._handle_event(self.make_event())
        monitor._retry_pending_events()

        automation.set_scaling.assert_called_once()
        self.assertFalse(monitor._pending_events)


if __name__ == "__main__":
    unittest.main()
