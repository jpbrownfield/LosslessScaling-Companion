import asyncio
import tempfile
import unittest
import urllib.request
import json
import threading
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.server import CompanionWebSocketServer
from companion.services.process_watcher import ProcessInfo
from companion.core.models import RtssLimiterConfig
from companion.services.ls_settings import LosslessSettingsXml


class FakeRtssManager:
    def __init__(self):
        self.configured_path = None
        self.removed = []
        self.applied = []

    def status(self, configured_path=None):
        return {"installed": True, "path": "C:/RTSS", "running": True, "downloadUrl": "https://example.test"}

    @staticmethod
    def _target_process(profile):
        return profile.target_process

    def apply_profile(self, profile, previous=None, configured_path=None, framerate_limit=None):
        profile.rtss.managed_target_process = profile.target_process
        profile.rtss.managed_install_path = configured_path or "C:/RTSS"
        self.applied.append(profile.id)

    def remove_profile(self, profile, configured_path=None):
        self.removed.append(profile.id)
        return True

    @staticmethod
    def clear_metadata(profile):
        profile.rtss.managed_target_process = None


class FakeStartupManager:
    TASK_NAME = "LosslessScalingHelper"

    def is_enabled(self):
        return False

    def set_enabled(self, enabled):
        return {"enabled": enabled, "taskName": self.TASK_NAME}


class ServerTests(unittest.IsolatedAsyncioTestCase):
    class FakeWebSocket:
        def __init__(self):
            self.messages = []

        async def send(self, message):
            self.messages.append(message)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.manager = ProfileManager(Path(self.temp_dir.name))
        self.state = AppState()
        self.automation = AutomationController(self.manager, self.state)
        self.server = CompanionWebSocketServer(self.manager, self.state, automation=self.automation)

    def tearDown(self):
        self.temp_dir.cleanup()

    async def test_automatic_display_calibration_requires_recent_mismatch_and_desktop_activity(self):
        exe = Path(self.temp_dir.name) / "LosslessScaling.exe"
        exe.touch()
        self.server.config.lossless_scaling_exe_path = str(exe)
        self.server.process_watcher = Mock()
        self.server.process_watcher.check_is_lossless_scaling_running.return_value = False
        self.assertTrue(self.server.config.automatic_display_calibration)
        with patch.object(self.automation, "gpu_map_status") as check, \
                patch.object(self.server, "_recent_desktop_input", return_value=True) as active, \
                patch.object(self.server, "_embedded_benchmark_executable", return_value=exe), \
                patch.object(self.server, "_presentmon_executable", return_value=exe), \
                patch.object(self.automation, "calibrate_gpu_map", return_value={"state": "partial"}) as run, \
                patch.object(self.automation.overlay_indicator, "set_display_calibration") as toast:
            await self.server._maybe_calibrate_displays()
            check.assert_not_called()
            self.server.config.automatic_display_calibration = False
            self.automation._note_display_error()
            self.assertIsNone(self.automation.display_calibration_error_at)
            self.server.config.automatic_display_calibration = True
            self.automation._note_display_error()
            active.return_value = False
            await self.server._maybe_calibrate_displays()
            active.return_value = True
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.automation.display_calibration_error_at)
            self.automation._note_display_error()
            self.automation.display_calibration_error_at -= 61
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.automation.display_calibration_error_at)
            self.automation._note_display_error()
            await self.server._maybe_calibrate_displays()
            await self.server._gpu_calibration_task
            await self.server._maybe_calibrate_displays()
            run.assert_called_once()
            self.assertEqual([call.args for call in toast.call_args_list], [(True,), (False,)])
            self.assertFalse(self.state.benchmark_mode_active)

    async def test_manual_and_automatic_calibration_can_use_host_without_presentmon(self):
        self.server.process_watcher = Mock()
        self.server.process_watcher.check_is_lossless_scaling_running.return_value = False
        self.server.config.lossless_scaling_exe_path = str(Path(self.temp_dir.name) / "LosslessScaling.exe")
        Path(self.server.config.lossless_scaling_exe_path).touch()
        with patch.object(self.automation, "addon_host_available", return_value=True), \
                patch.object(self.server, "_presentmon_executable", return_value=None) as presentmon, \
                patch.object(self.server, "_embedded_benchmark_executable", return_value=Path("test.exe")), \
                patch.object(self.server, "_recent_desktop_input", return_value=True), \
                patch.object(self.automation.overlay_indicator, "set_display_calibration"), \
                patch.object(self.automation, "calibrate_gpu_map", return_value={"state": "ok"}) as run:
            websocket = self.FakeWebSocket()
            self.server.client_authority[websocket] = "dashboard"
            await self.server.process_message(websocket, '{"type":"CALIBRATE_GPUS"}')
            await self.server._gpu_calibration_task
            self.automation._note_display_error()
            await self.server._maybe_calibrate_displays()
            await self.server._gpu_calibration_task
            self.assertEqual(run.call_count, 2)
            presentmon.assert_not_called()

    async def test_wrong_monitor_interrupts_live_scaling_before_calibration(self):
        watcher = self.server.process_watcher = self.automation.process_watcher = Mock()
        watcher.check_is_lossless_scaling_running.return_value = True
        watcher.scaling_output_display.return_value = r"\\.\DISPLAY1"
        self.automation.hotkey_trigger = Mock(return_value=True)
        self.automation._verify_gpu_after_scaling = Mock(return_value="verified")
        self.automation._live_deployment_stale = Mock(return_value=False)
        self.automation._desired_gpu_route = Mock(return_value={
            "lsGpuId": 6, "lsDisplayId": 2, "deviceName": r"\\.\DISPLAY2"})
        self.assertFalse(self.automation.set_scaling(
            True, reason="manual", force=True, target_pid=42, target_hwnd=82))
        self.assertTrue(self.state.is_scaling_active)
        self.assertIn("wrong monitor", self.state.scaling_control_status["message"])
        during_run = []

        def calibrate(*args, **kwargs):
            during_run.append((self.state.is_scaling_active, self.state.benchmark_mode_active))
            return {"state": "ok"}

        with patch.object(self.server, "_recent_desktop_input", return_value=True), \
                patch.object(self.server, "_embedded_benchmark_executable", return_value=Path("test.exe")), \
                patch.object(self.server, "_presentmon_executable", return_value=Path("pm.exe")), \
                patch.object(self.automation, "calibrate_gpu_map", side_effect=calibrate), \
                patch.object(self.automation, "set_scaling", wraps=self.automation.set_scaling) as stop, \
                patch.object(self.automation.overlay_indicator, "set_display_calibration") as toast:
            await self.server._maybe_calibrate_displays()
            await self.server._gpu_calibration_task
            await self.server._maybe_calibrate_displays()
            stop.assert_called_once_with(False, None, reason="gpu_calibration_takeover", force=True)
            self.assertEqual(during_run, [(False, True)])
            self.assertEqual([call.args for call in toast.call_args_list], [(True,), (False,)])
            self.assertFalse(self.state.benchmark_mode_active)
            self.assertIsNone(self.automation.display_calibration_error_at)

    async def test_automatic_calibration_protects_live_session_when_ineligible(self):
        self.server.process_watcher = Mock()
        self.state.is_scaling_active = True
        self.state.scaling_target_hwnd = 82
        with patch.object(self.server, "_recent_desktop_input", return_value=True) as active, \
                patch.object(self.server, "_embedded_benchmark_executable", return_value=Path("test.exe")), \
                patch.object(self.server, "_presentmon_executable", return_value=None) as presentmon, \
                patch.object(self.automation, "set_scaling") as stop:
            self.automation._note_display_error()
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.server._gpu_calibration_task)
            presentmon.return_value = Path("pm.exe")
            self.server.config.automatic_display_calibration = False
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.automation.display_calibration_error_at)
            self.server.config.automatic_display_calibration = True
            self.automation._note_display_error()
            active.return_value = False
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.automation.display_calibration_error_at)
            active.return_value = True
            self.automation._note_display_error()
            self.state.scaling_target_hwnd = 83
            await self.server._maybe_calibrate_displays()
            self.assertIsNone(self.server._gpu_calibration_task)
            self.assertTrue(self.state.is_scaling_active)
            stop.assert_not_called()

    async def test_automatic_calibration_aborts_if_scaling_does_not_stop(self):
        self.server.process_watcher = Mock()
        self.state.is_scaling_active = True
        self.automation._note_display_error()
        with patch.object(self.server, "_recent_desktop_input", return_value=True), \
                patch.object(self.server, "_embedded_benchmark_executable", return_value=Path("test.exe")), \
                patch.object(self.server, "_presentmon_executable", return_value=Path("pm.exe")), \
                patch.object(self.automation, "set_scaling", return_value=True) as stop, \
                patch.object(self.automation, "calibrate_gpu_map") as run:
            await self.server._maybe_calibrate_displays()
            await self.server._gpu_calibration_task
            await self.server._maybe_calibrate_displays()
            stop.assert_called_once()
            run.assert_not_called()
            self.assertIn("could not be stopped", self.server._gpu_calibration_status["error"])
            self.assertFalse(self.state.benchmark_mode_active)
            self.assertIsNone(self.server._gpu_calibration_task)

    async def test_general_settings_reads_overlap_without_blocking_event_loop(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        main_thread = threading.get_ident()
        startup_started = threading.Event()
        settings_started = threading.Event()
        workers = []

        def startup_status():
            workers.append(threading.get_ident())
            startup_started.set()
            if not settings_started.wait(2):
                raise RuntimeError("Settings collection did not run concurrently")
            return True

        def settings_payload():
            workers.append(threading.get_ident())
            settings_started.set()
            if not startup_started.wait(2):
                raise RuntimeError("Startup query did not run concurrently")
            return {"addonManagerEnabled": True}

        with patch.object(self.server.startup_manager, "is_enabled", side_effect=startup_status), \
                patch.object(self.server, "_control_settings_payload", side_effect=settings_payload):
            await self.server.process_message(websocket, '{"type":"GET_GENERAL_SETTINGS"}')

        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "GENERAL_SETTINGS")
        self.assertTrue(response["runAtStartup"])
        self.assertEqual(response["controlSettings"], {"addonManagerEnabled": True})
        self.assertEqual(len(workers), 2)
        self.assertNotIn(main_thread, workers)

    async def test_profile_icons_are_authenticated_and_bound_to_saved_profile_ids(self):
        profile = self.manager.create_profile_from_process("Game.exe", "Existing game")
        with patch.object(self.server.profile_icons, "png", return_value=b"png") as extract:
            forbidden = await self.server.process_http_request(f"/profile-icon/{profile.id}.png", {})
            self.assertEqual(forbidden[0], 403)
            missing = await self.server.process_http_request(
                f"/profile-icon/missing.png?token={self.server.dashboard_token}&path=C:/secret.exe", {})
            self.assertEqual(missing[0], 404)
            extract.assert_not_called()
            response = await self.server.process_http_request(
                f"/profile-icon/{profile.id}.png?token={self.server.dashboard_token}", {})
            self.assertEqual(response[0], 200)
            self.assertEqual(dict(response[1])["Content-Type"], "image/png")
            self.assertEqual(response[2], b"png")
            self.assertEqual(extract.call_args.args[0].id, profile.id)

    async def test_profile_icons_run_outside_event_loop_and_missing_icons_use_fallback(self):
        profile = self.manager.create_profile_from_process("Game.exe", "Existing game")
        main_thread = threading.get_ident()
        workers = []
        def extract(*args):
            workers.append(threading.get_ident())
            return None
        with patch.object(self.server.profile_icons, "png", side_effect=extract):
            response = await self.server.process_http_request(
                f"/profile-icon/{profile.id}.png?token={self.server.dashboard_token}", {})
        self.assertEqual(response[0], 404)
        self.assertNotEqual(workers, [main_thread])
        self.assertEqual(len(workers), 1)

    async def test_existing_profile_icon_version_changes_when_its_target_changes(self):
        profile = self.manager.create_profile_from_process("Game.exe", "Existing game")
        def version():
            return next(item["iconVersion"] for item in self.server._profile_summaries() if item["id"] == profile.id)
        before = version()
        profile.target_executable_path = "C:/Games/Another.exe"
        self.assertNotEqual(version(), before)

    async def test_runtime_logs_require_dashboard_authority(self):
        for authority in ("readonly", "extension"):
            websocket = self.FakeWebSocket()
            self.server.client_authority[websocket] = authority
            await self.server.process_message(websocket, '{"type":"GET_RUNTIME_LOGS"}')
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            self.assertNotIn("entries", json.loads(websocket.messages[-1]))

    async def test_uninstall_requires_dashboard_confirmation_and_hands_off_without_relaunch(self):
        websocket = self.FakeWebSocket()
        self.server.on_installer_launched = Mock()
        self.server.startup_manager = FakeStartupManager()
        self.server.process_watcher = Mock()
        self.server.process_watcher.check_is_lossless_scaling_running.return_value = True
        self.automation.nvidia_profile_manager = Mock()
        self.automation.gloam_integration = Mock()
        with patch("companion.services.maintenance.registered_uninstaller") as locate, \
                patch("companion.services.maintenance.start_uninstall") as launch:
            for authority, confirmation in (("extension", True), ("readonly", True), ("dashboard", "true"),
                                             ("dashboard", False)):
                self.server.client_authority[websocket] = authority
                await self.server.process_message(websocket, json.dumps(
                    {"type": "UNINSTALL_COMPANION", "confirmUninstall": confirmation}))
            locate.assert_not_called()
            await self.server.process_message(websocket, json.dumps(
                {"type": "UNINSTALL_COMPANION", "confirmUninstall": True}))
            await asyncio.sleep(0)
            launch.assert_called_once_with(locate.return_value, self.manager.config_dir)
            self.server.on_installer_launched.assert_called_once()
            self.server.process_watcher.stop_lossless_scaling.assert_called_once()
            self.server.process_watcher.launch_lossless_scaling.assert_not_called()
            self.automation.nvidia_profile_manager.restore_managed_changes.assert_called_once()

    async def test_locked_trim_hands_off_one_restart(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.on_installer_launched = Mock()
        with patch.object(self.automation, "trim_profile_backups", return_value={"retryLocked": True}), \
                patch("sys.frozen", True, create=True), patch("companion.services.maintenance.restart_for_trim") as restart:
            for _ in range(2):
                await self.server.process_message(websocket, '{"type":"TRIM_PROFILE_BACKUPS"}')
            await asyncio.sleep(0)
        restart.assert_called_once()
        self.server.on_installer_launched.assert_called_once()
        self.assertTrue(self.server.last_trim_result["restarting"])

    async def test_only_dashboard_can_request_profile_backup_trim(self):
        ws = self.FakeWebSocket()
        with patch.object(self.server.automation, "trim_profile_backups", return_value={"removed": 2, "skipped": 0}) as trim:
            for authority in ("readonly", "extension"):
                self.server.client_authority[ws] = authority
                await self.server.process_message(ws, '{"type":"TRIM_PROFILE_BACKUPS"}')
                self.assertEqual(json.loads(ws.messages[-1])["type"], "ERROR")
            trim.assert_not_called()
            self.server.client_authority[ws] = "dashboard"
            await self.server.process_message(ws, '{"type":"TRIM_PROFILE_BACKUPS"}')
            self.assertEqual(json.loads(ws.messages[-1]), {"type": "PROFILE_BACKUPS_TRIMMED", "removed": 2, "skipped": 0})
            trim.assert_called_once()

    async def test_clean_install_requires_dashboard_and_explicit_boolean_confirmation(self):
        for authority, confirmation in (("readonly", True), ("extension", True),
                                        ("dashboard", None), ("dashboard", "true")):
            websocket = self.FakeWebSocket()
            self.server.client_authority[websocket] = authority
            await self.server.process_message(websocket, json.dumps({
                "type": "CLEAN_INSTALL", "confirmCleanInstall": confirmation}))
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            self.assertIsNone(self.server.clean_install_task)

    async def test_clean_install_rejects_editors_and_other_maintenance(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        for field in ("benchmark_mode_active", "update_in_progress"):
            setattr(self.state, field, True)
            await self.server.process_message(websocket, '{"type":"CLEAN_INSTALL","confirmCleanInstall":true}')
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            self.assertIsNone(self.server.clean_install_task)
            setattr(self.state, field, False)
        self.server._editing_clients.add(websocket)
        await self.server.process_message(websocket, '{"type":"CLEAN_INSTALL","confirmCleanInstall":true}')
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
        self.assertIsNone(self.server.clean_install_task)

    async def test_clean_install_runs_in_background_blocks_stale_requests_and_retains_completion(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        started, release = threading.Event(), threading.Event()
        workers = []
        def reset(automation, cleanup):
            workers.append(threading.get_ident())
            started.set()
            release.wait(5)
            return {"ok": True, "settingsReset": True, "message": "Reset complete"}
        with patch('companion.services.clean_install.clean_install', side_effect=reset) as run:
            try:
                await self.server.process_message(websocket, '{"type":"CLEAN_INSTALL","confirmCleanInstall":true}')
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertTrue(json.loads(websocket.messages[-1])["busy"])
                operation_id = json.loads(websocket.messages[-1])["operationId"]
                self.assertNotEqual(workers, [threading.get_ident()])
                self.assertEqual(self.server._active_mutations, 1)
                for action in ('CLEAN_INSTALL', 'REBUILD_CLONED_INSTALLATION', 'SAVE_GENERAL_SETTINGS', 'GET_GRAPHICS_STATUS'):
                    await self.server.process_message(websocket, json.dumps({'type': action}))
                    self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
                for action in ('GET_RUNTIME_LOGS', 'GET_CLEAN_INSTALL_STATUS'):
                    await asyncio.wait_for(self.server.process_message(websocket, json.dumps({'type': action})), 1)
                    self.assertNotEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            finally:
                release.set()
                await asyncio.wait_for(self.server.clean_install_task, 2)
            run.assert_called_once()
        self.assertTrue(self.server.clean_install_status['success'])
        self.assertEqual(self.server.clean_install_status['operationId'], operation_id)
        self.assertEqual(self.server._active_mutations, 0)
        self.assertEqual(self.server._active_requests, 0)
        self.assertTrue(any(json.loads(item).get('settingsReset') for item in websocket.messages))

    async def test_clean_install_cleans_integrations_and_retains_failure_status(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.startup_manager = Mock()
        self.server.startup_manager.set_enabled.return_value = {'enabled': False}
        self.server.rtss_manager = FakeRtssManager()
        self.manager.config.profiles[0].rtss.managed_profile_created = True
        def reset(automation, cleanup):
            cleanup()
            raise OSError('copy failed')
        with patch('companion.services.clean_install.clean_install', side_effect=reset), patch.object(
            self.automation.nvidia_profile_manager, 'restore_managed_changes') as nvidia, patch.object(
            self.automation.gloam_integration, 'close') as gloam:
            await self.server.process_message(websocket, '{"type":"CLEAN_INSTALL","confirmCleanInstall":true}')
            await self.server.clean_install_task
        nvidia.assert_called_once()
        gloam.assert_called_once()
        self.server.startup_manager.set_enabled.assert_called_once_with(False)
        self.assertEqual(self.server.rtss_manager.removed, [self.manager.config.profiles[0].id])
        self.assertFalse(self.server.clean_install_status['success'])
        self.assertIn('copy failed', self.server.clean_install_status['message'])
        self.assertEqual(self.server._active_mutations, 0)

    async def test_clone_rebuild_requires_dashboard_and_rejects_live_tests(self):
        for authority in ("readonly", "extension", "dashboard"):
            websocket = self.FakeWebSocket()
            self.server.client_authority[websocket] = authority
            self.state.benchmark_mode_active = authority == "dashboard"
            with patch.object(self.automation, "rebuild_cloned_installation") as rebuild:
                await self.server.process_message(websocket, '{"type":"REBUILD_CLONED_INSTALLATION"}')
                self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
                rebuild.assert_not_called()

    async def test_clone_rebuild_runs_in_background_and_logs_remain_readable(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        started, release = threading.Event(), threading.Event()
        workers = []

        def rebuild():
            workers.append(threading.get_ident())
            started.set()
            release.wait(5)
            return {"settingsPreserved": True, "message": "Rebuilt; settings preserved"}

        with patch.object(self.automation, "rebuild_cloned_installation", side_effect=rebuild) as run:
            try:
                await self.server.process_message(websocket, '{"type":"REBUILD_CLONED_INSTALLATION"}')
                self.assertTrue(json.loads(websocket.messages[-1])["busy"])
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertEqual(self.server._active_mutations, 1)
                self.assertEqual(self.server._active_requests, 1)
                self.assertNotEqual(workers, [threading.get_ident()])
                await self.server.process_message(websocket, '{"type":"REBUILD_CLONED_INSTALLATION"}')
                self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
                self.state.scaling_control_status = {"state": "error", "message": "Scaling did not confirm"}
                await asyncio.wait_for(self.server.process_message(websocket, '{"type":"GET_RUNTIME_LOGS"}'), 1)
                result = json.loads(websocket.messages[-1])
                self.assertEqual(result["type"], "RUNTIME_LOGS")
                self.assertTrue(result["cloneRebuild"]["busy"])
                self.assertEqual(result["scalingControl"]["state"], "error")
            finally:
                release.set()
                if self.server.clone_rebuild_task:
                    await asyncio.wait_for(self.server.clone_rebuild_task, 2)
            run.assert_called_once()
        self.assertTrue(self.server.clone_rebuild_status["success"])
        self.assertTrue(self.server.clone_rebuild_status["settingsPreserved"])
        self.assertEqual(self.server._active_mutations, 0)
        self.assertEqual(self.server._active_requests, 0)

    async def test_clone_rebuild_failure_is_retained_for_debug_polling(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        with patch.object(self.automation, "rebuild_cloned_installation", side_effect=OSError("clone locked")):
            await self.server.process_message(websocket, '{"type":"REBUILD_CLONED_INSTALLATION"}')
            await self.server.clone_rebuild_task
        await self.server.process_message(websocket, '{"type":"GET_RUNTIME_LOGS"}')
        result = json.loads(websocket.messages[-1])
        self.assertFalse(result["cloneRebuild"]["busy"])
        self.assertFalse(result["cloneRebuild"]["success"])
        self.assertIn("clone locked", result["cloneRebuild"]["message"])
        self.assertTrue(any("Requested clone rebuild failed" in item["message"] for item in result["entries"]))

    async def test_debug_profiling_is_dashboard_only_and_can_stop_while_busy(self):
        websocket = self.FakeWebSocket()
        message = '{"type":"SET_DEBUG_PROFILING","enabled":true}'
        with patch.object(self.server.debug_profiler, "watch") as watch:
            await self.server.process_message(websocket, message)
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            watch.assert_not_called()
            self.server.client_authority[websocket] = "dashboard"
            await self.server.process_message(websocket, message)
            watch.assert_called_once_with(websocket, True)
            self.state.gpu_mapping_in_progress = True
            await asyncio.wait_for(self.server.process_message(websocket, message.replace("true", "false")), 1)
            watch.assert_called_with(websocket, False)

    async def test_runtime_logs_remain_readable_during_gpu_mapping_and_updates(self):
        import logging
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.state.gpu_mapping_in_progress = True
        self.state.update_in_progress = True
        logging.getLogger("LSCompanion.ServerTest").warning("test GPU target unavailable")
        await asyncio.wait_for(self.server.process_message(websocket, '{"type":"GET_RUNTIME_LOGS"}'), 1)
        result = json.loads(websocket.messages[-1])
        self.assertEqual(result["type"], "RUNTIME_LOGS")
        self.assertTrue(any(entry["message"] == "test GPU target unavailable" for entry in result["entries"]))
        self.assertIn("companion.log", result["path"])
        await self.server.process_message(websocket, json.dumps({"type": "GET_RUNTIME_LOGS", "since": result["cursor"], "session": result["session"]}))
        self.assertEqual(json.loads(websocket.messages[-1])["entries"], [])
        self.assertEqual(self.server._active_requests, 0)

    async def test_runtime_logs_reject_invalid_cursors(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        for value in (-1, "100", True):
            await self.server.process_message(websocket, json.dumps({"type": "GET_RUNTIME_LOGS", "since": value}))
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")

    async def test_editor_request_waits_for_idle_gpu_transaction_without_losing_message(self):
        from unittest.mock import AsyncMock
        websocket = self.FakeWebSocket()
        self.server._process_message = AsyncMock()
        self.state.gpu_mapping_in_progress = True
        raw = '{"type":"SET_PROFILE_EDITING","editing":true}'
        request = asyncio.create_task(self.server.process_message(websocket, raw))
        try:
            await asyncio.sleep(0.08)
            self.server._process_message.assert_not_called()
            self.state.gpu_mapping_in_progress = False
            await asyncio.wait_for(request, 1)
            self.server._process_message.assert_awaited_once_with(websocket, raw)
            self.assertEqual(self.server._active_mutations, 0)
        finally:
            self.state.gpu_mapping_in_progress = False
            if not request.done():
                request.cancel()

    async def test_server_shutdown_cancels_and_drains_gpu_probe_worker(self):
        started, finished = threading.Event(), threading.Event()
        def check():
            started.set()
            self.server.gpu_index_refresh.stopping.wait(2)
            finished.set()
        self.server.gpu_index_task = asyncio.create_task(self.server._run_background_thread(check))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        await self.server.stop()
        self.assertTrue(finished.is_set())
        self.assertFalse(self.server._background_thread_tasks)

    def test_origin_allowlist(self):
        self.assertTrue(self.server.is_origin_allowed(None))
        self.assertFalse(self.server.is_origin_allowed("null"))
        self.assertTrue(self.server.is_origin_allowed("chrome-extension://abc123"))
        self.assertTrue(self.server.is_origin_allowed("http://127.0.0.1:24892"))
        self.assertTrue(self.server.is_origin_allowed("http://localhost:24892"))
        self.assertFalse(self.server.is_origin_allowed("https://malicious.example"))

    async def test_profile_validation_errors_identify_the_field_and_request(self):
        profile = self.manager.create_profile_from_process("validation.exe")
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        data = profile.model_dump()
        data["rtss"]["framerate_limit"] = 5000
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": data, "requestId": "invalid-limit",
        }))
        error = json.loads(websocket.messages[-1])
        self.assertEqual(error["profileId"], profile.id)
        self.assertEqual(error["requestId"], "invalid-limit")
        self.assertEqual(error["validationErrors"][0]["path"], ["rtss", "framerate_limit"])
        self.assertEqual(self.manager.get_profile_by_id(profile.id).rtss.framerate_limit, 60)

    async def test_recovery_action_requires_dashboard_authority_and_stopped_scaling(self):
        websocket = self.FakeWebSocket()
        self.server.automation.deployment_manager.retry_recovery = Mock()
        await self.server.process_message(websocket, '{"type":"RETRY_DEPLOYMENT_RECOVERY"}')
        self.server.automation.deployment_manager.retry_recovery.assert_not_called()
        self.server.client_authority[websocket] = "dashboard"
        self.state.is_scaling_active = True
        await self.server.process_message(websocket, '{"type":"RETRY_DEPLOYMENT_RECOVERY"}')
        self.server.automation.deployment_manager.retry_recovery.assert_not_called()
        error = next(json.loads(item) for item in reversed(websocket.messages) if json.loads(item)["type"] == "ERROR")
        self.assertIn("Stop scaling", error["message"])

    async def test_saved_setting_repairs_are_reported_and_automation_stays_paused(self):
        data = self.manager.config.model_dump()
        data["port"] = "bad"
        self.manager.config_file.write_text(json.dumps(data), encoding="utf-8")
        manager = ProfileManager(self.manager.config_dir)
        automation = AutomationController(manager, self.state)
        server = CompanionWebSocketServer(manager, self.state, automation=automation)
        websocket = self.FakeWebSocket()
        server.client_authority[websocket] = "dashboard"
        await server.process_message(websocket, '{"type":"GET_NOTIFICATIONS"}')
        notifications = json.loads(websocket.messages[-1])["notifications"]
        self.assertEqual(notifications["settingsIssues"][0]["path"], ["port"])
        self.assertTrue(notifications["repairSession"])
        with patch("companion.services.automation.InputSimulator.trigger_hotkey") as hotkey:
            self.assertFalse(automation.set_scaling(True, reason="test"))
            hotkey.assert_not_called()
        await server.process_message(websocket, '{"type":"REPAIR_SETTING","path":["port"],"value":24892}')
        notifications = json.loads(websocket.messages[-1])["notifications"]
        self.assertTrue(notifications["restartRequired"])
        self.assertEqual(notifications["settingsIssues"], [])
        self.assertEqual(manager.config.port, 24892)
        self.assertEqual(server.config.port, 24892)
        self.assertEqual(json.loads(manager.config_file.read_text())["port"], 24892)

    async def test_editor_preserves_newer_overlay_edits_to_unrelated_fields(self):
        profile = self.manager.create_profile_from_process("game.exe")
        profile.addon_config = {"global": {}, "addons": {"FutureAddon": {"gain": 5, "level": 2}}}
        baseline = self.server._profile_editor_data(profile)["addon_config"]
        draft = json.loads(json.dumps(baseline))
        draft["addons"]["FutureAddon"]["level"] = 8
        profile.addon_config["addons"]["FutureAddon"]["gain"] = 11
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_ADDON_CONFIG", "profileId": profile.id, "generation": 7,
            "config": draft, "addonBaseline": baseline,
        }))
        saved = self.manager.get_profile_by_id(profile.id).addon_config["addons"]["FutureAddon"]
        self.assertEqual(saved["gain"], 11)
        self.assertEqual(saved["level"], 8)

    async def test_profile_autosave_preserves_overlay_tuning_and_selection(self):
        from companion.core.models import ReshadeConfig
        from companion.services.reshade_profiles import BUILTIN_PROFILES

        self.manager.config.reshade_profiles = list(BUILTIN_PROFILES)
        first, second = BUILTIN_PROFILES[:2]
        profile = self.manager.create_profile_from_process("game.exe")
        profile.reshade = ReshadeConfig(enabled=True, managed_profile_id=first.id)
        profile.addon_config = {"global": {}, "addons": {"Example": {"gain": 1}}}
        draft = self.server._profile_editor_data(profile)
        draft["auto_scale"] = True
        profile.addon_config["addons"]["Example"]["gain"] = 2
        profile.reshade.managed_profile_id = second.id
        profile.reshade_overrides = {first.id: {"Shader.fx": {"Gain": "0.7"}}}
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": draft, "addonBaseline": draft["addon_config"],
            "reshadeBaseline": first.id,
        }))
        response = next(json.loads(item)["profile"] for item in websocket.messages
                        if json.loads(item)["type"] == "PROFILE_SAVED")
        self.assertTrue(response["auto_scale"])
        self.assertEqual(response["addon_config"]["addons"]["Example"]["gain"], 2)
        self.assertEqual(response["reshade"]["managed_profile_id"], second.id)
        self.assertEqual(response["reshade_overrides"], profile.reshade_overrides)

    async def test_addon_editor_saves_inactive_profile_without_switching_or_enabling_defaults(self):
        profile = self.manager.create_profile_from_process("game.exe")
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.automation.activate_profile = Mock()
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_ADDON_CONFIG", "profileId": profile.id, "generation": 7,
            "config": {"global": {"future": 12}, "addons": {"FutureAddon": {"gain": "0.5"}}},
        }))
        result = next(json.loads(message) for message in websocket.messages if json.loads(message)["type"] == "ADDON_CONFIG_SAVED")
        saved = self.manager.get_profile_by_id(profile.id)
        self.assertEqual(result["generation"], 7)
        self.assertTrue(result["pending"])
        self.assertEqual(saved.addon_config["addons"]["FutureAddon"]["gain"], "0.5")
        self.assertFalse(saved.addon_config["addons"]["DLSSNR02"]["_enabled"])
        self.assertEqual(saved.graphics.neural_render.implementation, "disabled")
        self.assertEqual(saved.auto_scale, profile.auto_scale)
        self.automation.activate_profile.assert_not_called()

    async def test_addon_editor_queues_active_profile_changes_and_protects_them_from_live_config(self):
        profile = self.manager.create_profile_from_process("game.exe")
        self.state.current_active_profile = profile
        self.state.is_scaling_active = True
        self.automation.activate_profile = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_ADDON_CONFIG", "profileId": profile.id,
            "config": {"global": {}, "addons": {"DLSSNR02": {"_enabled": False}}},
        }))
        self.automation.activate_profile.assert_not_called()
        self.assertTrue(self.automation.addon_configs.has_pending(self.state.current_active_profile))
        self.automation.reconcile_pending_addon_settings()
        self.automation.activate_profile.assert_not_called()
        self.state.is_scaling_active = False
        self.automation.reconcile_pending_addon_settings()
        self.automation.activate_profile.assert_called_once_with(
            self.state.current_active_profile, force=True, suppress_auto_scale=True,
        )

    async def test_both_profile_save_endpoints_attach_previously_downloaded_neural_model(self):
        from tests.test_neural_toggle import x64_image

        source = Path(self.temp_dir.name) / "nvngx_dlssnr.dll"
        source.write_bytes(x64_image())
        model = self.automation.asset_store.import_file(str(source))
        profile = self.manager.create_profile_from_process("game.exe")
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        addons = {"global": {}, "addons": {"DLSSNR02": {"_enabled": True}}}
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_ADDON_CONFIG", "profileId": profile.id, "generation": 1, "config": addons,
        }))
        response = next(json.loads(item) for item in websocket.messages
                        if json.loads(item)["type"] == "ADDON_CONFIG_SAVED")
        self.assertEqual(response["neuralRender"]["runtime_asset_sha256"], model["sha256"])
        self.assertTrue(response["config"]["addons"]["DLSSNR02"]["_enabled"])

        payload = self.manager.get_profile_by_id(profile.id).model_dump(mode="json")
        payload["graphics"]["neural_render"]["runtime_asset_sha256"] = None
        payload["native_scaling_settings"].update(CaptureApi="WGC", FrameGeneration="OFF", ScalingType="NIS")
        websocket.messages.clear()
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": payload,
        }))
        response = next(json.loads(item) for item in websocket.messages
                        if json.loads(item)["type"] == "PROFILE_SAVED")
        self.assertEqual(response["profile"]["graphics"]["neural_render"]["runtime_asset_sha256"], model["sha256"])
        self.assertEqual(response["profile"]["native_scaling_settings"]["CaptureApi"], "WGC")

    async def test_profile_list_is_lightweight_and_detail_is_loaded_on_request(self):
        profile = self.manager.create_profile_from_process("game.exe")
        profile.addon_config = {"addons": {"Example": {"setting": "private detail"}}}
        websocket = self.FakeWebSocket()

        await self.server.process_message(websocket, '{"type":"GET_PROFILE_SUMMARIES"}')
        summaries = json.loads(websocket.messages[-1])
        self.assertEqual(summaries["type"], "PROFILE_SUMMARIES")
        listed = next(item for item in summaries["profiles"] if item["id"] == profile.id)
        self.assertEqual(listed["name"], profile.name)
        self.assertNotIn("addon_config", listed)

        await self.server.process_message(websocket, json.dumps({
            "type": "GET_PROFILE_DETAILS", "generation": 2,
        }))
        preload = json.loads(websocket.messages[-1])
        self.assertEqual(preload["type"], "PROFILE_DETAILS")
        self.assertEqual(preload["generation"], 2)
        self.assertEqual(
            next(item for item in preload["profiles"] if item["id"] == profile.id)["addon_config"],
            self.automation.addon_configs.effective(profile, reshade_enabled=False),
        )

        await self.server.process_message(websocket, json.dumps({
            "type": "GET_PROFILE_DETAIL", "profileId": profile.id, "action": "edit",
        }))
        detail = json.loads(websocket.messages[-1])
        self.assertEqual(detail["type"], "PROFILE_DETAIL")
        self.assertEqual(detail["action"], "edit")
        self.assertEqual(detail["profile"]["addon_config"], self.automation.addon_configs.effective(profile, reshade_enabled=False))

    async def test_profile_reads_and_settings_do_not_wait_for_scaling_confirmation(self):
        profile = self.manager.create_profile_from_process("game.exe")
        acquired, release = threading.Event(), threading.Event()
        def scaling_request():
            with self.automation._lock:
                acquired.set()
                release.wait(5.)
        worker = threading.Thread(target=scaling_request)
        worker.start()
        try:
            self.assertTrue(acquired.wait(1.))
            websocket = self.FakeWebSocket()
            with patch.object(self.automation, "capture_active_addon_config") as capture, \
                    patch.object(self.automation.gpu_router, "detect") as detect:
                await asyncio.wait_for(self.server.process_message(websocket, json.dumps({
                    "type": "GET_PROFILE_DETAILS", "generation": 2})), timeout=1.)
                await asyncio.wait_for(self.server.process_message(websocket, json.dumps({
                    "type": "GET_PROFILE_DETAIL", "profileId": profile.id})), timeout=1.)
                self.assertEqual(self.automation.refresh_gpu_selections(wait=False),
                                 self.manager.config.gpu_inventory_snapshot)
            capture.assert_not_called()
            detect.assert_not_called()
            self.assertEqual([json.loads(m)["type"] for m in websocket.messages],
                             ["PROFILE_DETAILS", "PROFILE_DETAIL"])
        finally:
            release.set()
            worker.join(2.)

    async def test_dashboard_can_open_proxy_menu(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.proxy_menu = Mock()
        self.server.proxy_menu.open.return_value = {"opened": True, "focused": True}
        self.state.is_scaling_active = True

        with patch("companion.services.server.addon_runtime_status", return_value={"available": True, "headless": False, "pid": 123}):
            await self.server.process_message(
                websocket, json.dumps({"type": "OPEN_PROXY_MENU"})
            )

        self.server.proxy_menu.open.assert_called_once_with(123)
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "PROXY_MENU_OPENED")

    async def test_gloam_hdr_checkbox_persists_and_rejects_non_boolean_values(self):
        self.server.startup_manager = FakeStartupManager()
        self.server.reshade_profiles.sync_all_configs = Mock()
        self.automation.gloam_integration.poll = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.assertFalse(self.server._control_settings_payload()["gloamHdrEnabled"])
        for value in (True, False):
            await self.server.process_message(websocket, json.dumps({"type": "SAVE_GENERAL_SETTINGS", "gloamHdrEnabled": value}))
            response = json.loads(websocket.messages[-1])
            self.assertEqual(response["type"], "GENERAL_SETTINGS_SAVED", response)
            self.assertEqual(response["controlSettings"]["gloamHdrEnabled"], value)
            self.assertEqual(ProfileManager(self.manager.config_dir).config.gloam_hdr_enabled, value)
        await self.server.process_message(websocket, json.dumps({"type": "SAVE_GENERAL_SETTINGS", "gloamHdrEnabled": "true"}))
        self.assertIn("checkbox", websocket.messages[-1])
        self.assertFalse(self.manager.config.gloam_hdr_enabled)

    async def test_sunshine_gpu_checkbox_defaults_on_and_persists_off(self):
        self.server.startup_manager = FakeStartupManager()
        self.server.reshade_profiles.sync_all_configs = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.assertTrue(self.server._control_settings_payload()["sunshineMatchEncoderGpu"])
        for value in (False, None, True):
            message = {"type": "SAVE_GENERAL_SETTINGS"}
            if value is not None:
                message["sunshineMatchEncoderGpu"] = value
            await self.server.process_message(websocket, json.dumps(message))
            expected = value is True
            response = json.loads(websocket.messages[-1])
            self.assertEqual(response["type"], "GENERAL_SETTINGS_SAVED", response)
            self.assertEqual(response["controlSettings"]["sunshineMatchEncoderGpu"], expected)
            self.assertEqual(ProfileManager(self.manager.config_dir).config.sunshine_match_encoder_gpu, expected)
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS", "sunshineMatchEncoderGpu": "false"}))
        self.assertIn("checkbox", websocket.messages[-1])
        self.assertTrue(self.manager.config.sunshine_match_encoder_gpu)

    async def test_general_settings_save_configures_editable_hotkey_override(self):
        self.server.startup_manager = FakeStartupManager()
        self.server.hotkey_listener = Mock()
        self.server.reshade_profiles.sync_all_configs = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS",
            "runAtStartup": False,
            "smartAutoScaleEnabled": True,
            "defaultProfileAutoScale": True,
            "snapNearFullscreenWindowsToMonitor": False,
            "rtssDefaultStaticFramerateLimit": 144,
            "automaticDisplayCalibration": False,
            "reshadeOverlayHotkey": "f8",
            "overrideLosslessHotkey": True,
            "overrideHotkey": {"modifiers": ["ctrl", "shift"], "key": "g"},
        }))

        self.assertTrue(self.manager.config.override_lossless_hotkey)
        self.assertEqual(self.manager.config.override_hotkey.modifiers, ["ctrl", "shift"])
        self.assertEqual(self.manager.config.override_hotkey.key, "g")
        self.assertEqual(self.manager.config.global_hotkey.modifiers, [])
        self.assertEqual(self.manager.config.global_hotkey.key, "f24")
        self.assertEqual(self.manager.config.rtss_default_static_framerate_limit, 144)
        self.assertEqual(self.manager.config.reshade_overlay_hotkey, "f8")
        self.assertFalse(
            self.manager.config.snap_near_fullscreen_windows_to_monitor
        )
        response = json.loads(websocket.messages[-1])
        self.assertTrue(response["controlSettings"]["overrideLosslessHotkey"])
        self.assertFalse(response["controlSettings"]["automaticDisplayCalibration"])
        self.assertFalse(ProfileManager(self.manager.config_dir).config.automatic_display_calibration)
        self.assertEqual(
            response["controlSettings"]["rtssDefaultStaticFramerateLimit"], 144
        )
        self.assertEqual(response["controlSettings"]["reshadeOverlayHotkey"], "f8")
        self.assertFalse(
            response["controlSettings"]["snapNearFullscreenWindowsToMonitor"]
        )
        self.server.reshade_profiles.sync_all_configs.assert_called_once_with()
        self.server.hotkey_listener.refresh.assert_called_once_with()

    async def test_combination_picker_settings_persist_and_reject_unsupported_reshade_win_modifier(self):
        self.server.startup_manager = FakeStartupManager()
        self.server.hotkey_listener = Mock()
        self.server.reshade_profiles.sync_all_configs = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS", "reshadeOverlayHotkey": "ctrl+alt+f9",
            "overrideLosslessHotkey": True,
            "overrideHotkey": {"modifiers": ["ctrl", "shift"], "key": "="},
        }))
        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "GENERAL_SETTINGS_SAVED")
        self.assertEqual(response["controlSettings"]["reshadeOverlayHotkey"], "ctrl+alt+f9")
        saved = ProfileManager(self.manager.config_dir).config
        self.assertEqual(saved.reshade_overlay_hotkey, "ctrl+alt+f9")
        self.assertEqual(saved.override_hotkey.key, "=")
        self.assertEqual(saved.override_hotkey.modifiers, ["ctrl", "shift"])
        self.server.reshade_profiles.sync_all_configs.assert_called_once_with()
        for invalid in ("win+f9", "ctrl+ctrl+f9"):
            await self.server.process_message(websocket, json.dumps({
                "type": "SAVE_GENERAL_SETTINGS", "reshadeOverlayHotkey": invalid,
            }))
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            self.assertEqual(self.manager.config.reshade_overlay_hotkey, "ctrl+alt+f9")

    async def test_general_overlay_toggle_persists_and_preserves_omitted_preference(self):
        self.server.startup_manager = FakeStartupManager()
        self.automation.overlay_indicator = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        for fields, expected in (({"overlayIndicatorEnabled": False}, False),
                                 ({}, False), ({"overlayIndicatorEnabled": True}, True)):
            await self.server.process_message(websocket, json.dumps({
                "type": "SAVE_GENERAL_SETTINGS", "runAtStartup": False, **fields,
            }))
            response = json.loads(websocket.messages[-1])
            self.assertEqual(response["type"], "GENERAL_SETTINGS_SAVED")
            self.assertEqual(response["controlSettings"]["overlayIndicatorEnabled"], expected)
            self.assertEqual(ProfileManager(self.manager.config_dir).config.overlay_indicator_enabled, expected)
        self.assertEqual(self.automation.overlay_indicator.tick.call_count, 3)

    async def test_overlay_shortcuts_persist_and_duplicate_or_reshade_keys_are_rejected(self):
        self.server.startup_manager = FakeStartupManager()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        desired = {"overlay_toggle": "ctrl+home", "profile_editor": "ctrl+f9", "addon_manager": "insert",
                   "performance_graph": "=", "special_k_panel": "-"}
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS", "overlayHotkeys": desired,
        }))
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "GENERAL_SETTINGS_SAVED")
        self.assertEqual(self.server._control_settings_payload()["overlayHotkeys"], desired)
        self.assertEqual(ProfileManager(self.manager.config_dir).config.overlay_hotkeys, desired)
        for invalid in ({**desired, "profile_editor": "insert"}, {**desired, "profile_editor": "end"}):
            await self.server.process_message(websocket, json.dumps({
                "type": "SAVE_GENERAL_SETTINGS", "overlayHotkeys": invalid,
            }))
            self.assertEqual(json.loads(websocket.messages[-1])["type"], "ERROR")
            self.assertEqual(self.manager.config.overlay_hotkeys, desired)

    async def test_companion_end_and_reshade_home_shortcuts_save_together(self):
        self.server.startup_manager = FakeStartupManager()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS",
            "overlayHotkeys": {"overlay_toggle": "end"},
            "reshadeOverlayHotkey": "home",
        }))
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "GENERAL_SETTINGS_SAVED")
        saved = ProfileManager(self.manager.config_dir).config
        self.assertEqual(saved.overlay_hotkeys["overlay_toggle"], "end")
        self.assertEqual(saved.reshade_overlay_hotkey, "home")

    async def test_changing_reshade_menu_key_queues_safe_reload_for_active_scaling(self):
        from companion.core.models import Profile, ReshadeConfig
        self.server.startup_manager = FakeStartupManager()
        self.server.reshade_profiles.sync_all_configs = Mock()
        profile = Profile(name="Game", reshade=ReshadeConfig(enabled=True))
        self.manager.add_or_update_profile(profile)
        self.state.current_active_profile = profile
        self.state.is_scaling_active = True
        self.state.scaling_target_pid, self.state.scaling_target_hwnd = 42, 82
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS", "overlayHotkeys": {"overlay_toggle": "end"},
            "reshadeOverlayHotkey": "home",
        }))
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "GENERAL_SETTINGS_SAVED")
        self.assertTrue(self.automation.addon_configs.has_pending(profile))
        self.assertTrue(self.automation.profile_reload_pending(profile.id))
        self.assertTrue(self.state.is_scaling_active)

    async def test_general_gpu_edit_applies_route_once_and_unrelated_saves_do_not_reload(self):
        self.server.startup_manager = FakeStartupManager()
        self.automation.apply_general_gpu_settings = Mock()
        self.automation.gpu_router.detect = Mock(return_value={
            "gpus": [{"deviceId": "5050", "name": "RTX 5050", "lsGpuId": 6}],
            "displays": [], "hasNvidia": True,
        })
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        message = {"type": "SAVE_GENERAL_SETTINGS", "autoRouteGpuToDisplay": False,
                   "preferredScalingGpuDeviceId": "5050", "preferredScalingGpuName": "RTX 5050"}
        await self.server.process_message(websocket, json.dumps(message))
        self.assertEqual(json.loads(websocket.messages[-1])["type"], "GENERAL_SETTINGS_SAVED")
        self.automation.apply_general_gpu_settings.assert_called_once_with()
        await self.server.process_message(websocket, json.dumps(message))
        self.automation.apply_general_gpu_settings.assert_called_once_with()
        message.update(autoRouteGpuToDisplay=True)
        await self.server.process_message(websocket, json.dumps(message))
        self.assertEqual(self.automation.apply_general_gpu_settings.call_count, 2)
        self.assertIsNone(self.manager.config.preferred_scaling_gpu_device_id)

    def test_benchmark_requires_embedded_workload_and_verified_presentmon(self):
        payload = Path(self.temp_dir.name) / "benchmark-tools"
        payload.mkdir()
        workload = payload / "LSBenchmark.exe"
        workload.write_bytes(b"workload")
        (payload / "PresentMon-2.5.1-x64.exe").write_bytes(b"presentmon")
        presentmon_hash = "b" * 64

        def package(provider, filename, digest):
            return {
                "provider": provider,
                "payload_path": str(payload),
                "archive_sha256": digest,
                "files": [{
                    "relative_path": filename,
                    "sha256": digest,
                    "architecture": "x64",
                }],
                "source": {"verification": {
                    "publisher_digest_verified": True,
                    "publisher_sha256": digest,
                    "calculated_sha256": digest,
                }},
            }

        packages = [package("presentmon", "PresentMon-2.5.1-x64.exe", presentmon_hash)]
        self.server.asset_store = Mock()
        self.server.asset_store.list_packages.return_value = packages
        self.server.asset_store.sha256.return_value = presentmon_hash

        with patch.object(self.server, "_embedded_benchmark_executable", return_value=workload):
            self.assertTrue(self.server._benchmark_status_payload()["ready"])
        packages[0]["source"]["verification"]["publisher_digest_verified"] = False
        with patch.object(self.server, "_embedded_benchmark_executable", return_value=workload):
            self.assertFalse(self.server._benchmark_status_payload()["ready"])

    def test_benchmark_launch_uses_default_profile_without_calibration(self):
        command = self.server._benchmark_launch_command(
            Path("C:/tools/LSBenchmark.exe"),
            Path("C:/tools/PresentMon-2.5.1-x64.exe"),
        )
        self.assertIn("--use-default-profile", command)
        self.assertIn("--duration", command)
        self.assertEqual(command[command.index("--duration") + 1], "30")
        self.assertIn("--report-dir", command)
        self.assertNotIn("--dynamic-limiter", command)
        self.assertNotIn("--minimum-fps", command)
        self.assertNotIn("--maximum-fps", command)

    def test_dynamic_benchmark_launch_uses_monitor_resolution_and_requested_target(self):
        default = next(profile for profile in self.manager.config.profiles if profile.is_default)
        default.rtss.limit_method = "nvidia_reflex"
        command = self.server._benchmark_launch_command(
            Path('C:/tools/LSBenchmark.exe'), Path('C:/tools/PresentMon.exe'),
            dynamic_limiter=True, target_percent=25,
        )
        self.assertIn('--dynamic-limiter', command)
        self.assertIn('--rtss-load-cycle', command)
        self.assertIn('--monitor-resolution', command)
        self.assertEqual(command[command.index('--rtss-method') + 1], 'nvidia_reflex')
        self.assertNotIn('--use-default-profile', command)
        self.assertEqual(command[command.index('--duration') + 1], '300')
        self.assertEqual(command[command.index('--gpu-headroom') + 1], '25')

    def test_comparison_uses_same_static_cap_for_all_methods(self):
        default = next(profile for profile in self.manager.config.profiles if profile.is_default)
        default.rtss.framerate_limit = 73
        command = self.server._benchmark_launch_command(Path('LSBenchmark.exe'), Path('PresentMon.exe'), comparison=True)
        self.assertIn('--rtss-matrix', command)
        self.assertNotIn('--dynamic-limiter', command)
        self.assertEqual(command[command.index('--maximum-fps') + 1], '73')
        matrix = {'status': 'pass', 'rows': []}
        self.assertEqual(self.server._benchmark_result_summary({'rtss_comparison': matrix})['comparison'], matrix)

    def test_host_comparison_has_no_rtss_or_default_profile_dependency(self):
        command = self.server._benchmark_launch_command(
            Path("LSBenchmark.exe"), Path("PresentMon.exe"), host_comparison=True)
        self.assertIn("--host-comparison", command)
        self.assertFalse({"--dynamic-limiter", "--rtss-matrix", "--use-default-profile"}.intersection(command))
        result = {"status": "inconclusive", "reason": "No frames"}
        self.assertEqual(self.server._benchmark_result_summary({"host_comparison": result})["hostComparison"], result)

    def test_only_current_headroom_calibration_is_reused_for_dynamic_limits(self):
        from companion.core.models import Profile
        profile = Profile(name='Game', rtss=RtssLimiterConfig(limit_mode='dynamic', learned_framerate_limit=60))
        self.assertEqual(self.server._rtss_limit_for_profile(profile), 240)
        profile.rtss.calibration_policy_version = 1
        self.assertEqual(self.server._rtss_limit_for_profile(profile), 60)

    def test_dynamic_benchmark_summary_retains_trace_and_convergence(self):
        trace = [{'elapsed_seconds': 30, 'current_limit': 100, 'lossless_gpu_percent': 25}]
        result = self.server._benchmark_result_summary({
            'dynamic_limiter_benchmark': {'status': 'pass', 'target_percent': 25},
            'limiter_status_samples': trace, 'workload_resolution': {'width': 3840, 'height': 2160},
        })
        self.assertEqual(result['limiterTrace'], trace)
        self.assertEqual(result['dynamicLimiter']['target_percent'], 25)
        self.assertEqual(result['workloadResolution']['width'], 3840)

    async def test_dynamic_benchmark_streams_live_progress_and_restores_previous_profile(self):
        websocket = self.FakeWebSocket()
        self.server.clients.add(websocket)
        received = asyncio.Event()
        original_send = websocket.send

        async def send(message):
            await original_send(message)
            if json.loads(message).get('type') == 'DYNAMIC_LIMITER_PROGRESS':
                received.set()

        websocket.send = send

        def run(_arguments, *, progress_callback):
            progress_callback({'type': 'DYNAMIC_LIMITER_PROGRESS', 'sample': {'current_limit': 91}})
            return 0

        with patch('companion.services.server.run_performance_benchmark', side_effect=run), \
                patch.object(self.automation, 'activate_profile') as restore, \
                patch.object(self.server, '_load_latest_benchmark_result'), \
                patch.object(self.server, '_benchmark_status_payload', return_value={'type': 'BENCHMARK_STATUS'}):
            await self.server._run_benchmark(['--dynamic-limiter'])
            await asyncio.wait_for(received.wait(), 2)
        restore.assert_called_once()
        self.assertFalse(self.state.benchmark_mode_active)

    async def test_failed_host_preflight_preserves_idle_deployment_and_hides_old_results(self):
        websocket = self.FakeWebSocket()
        self.server.clients.add(websocket)
        self.state.benchmark_mode_active = True
        self.server._last_benchmark_result = {"duration_seconds": 30}
        self.server._last_benchmark_report_path = Path("previous/result.json")
        with patch.object(self.automation, "activate_profile") as restore, \
                patch.object(self.server, "_load_latest_benchmark_result"), \
                patch.object(self.server, "_benchmark_status_payload", return_value={"type": "BENCHMARK_STATUS",
                                                                                   "result": {"averageFps": 80}}):
            await self.server._run_benchmark(["--host-comparison", "--no-scale"])
        restore.assert_not_called()
        self.assertFalse(self.state.benchmark_mode_active)
        payload = json.loads(websocket.messages[-1])
        self.assertIsNone(payload["result"])
        self.assertEqual(payload["lastExitCode"], 2)
        self.assertIn("Host comparison requires", payload["lastError"])

    def test_benchmark_summary_prefers_scaled_output_and_visible_latency(self):
        summary = self.server._benchmark_result_summary({
            "duration_seconds": 30,
            "benchmark_pid": 10,
            "lossless_scaling_pid": 20,
            "software_visible_latency_ms": {"mean": 18.25},
            "presentmon_captures": [
                {"process_id": 10, "application": "LSBenchmark.exe", "metrics": {
                    "displayed_fps": {"average": 120.0},
                }},
                {"process_id": 20, "application": "LosslessScaling.exe", "metrics": {
                    "displayed_fps": {"average": 237.5},
                    "display_latency_ms": {"mean": 6.5},
                }},
            ],
        })
        self.assertEqual(summary["averageFps"], 237.5)
        self.assertEqual(summary["averageLatencyMs"], 18.25)
        self.assertEqual(summary["captureProcess"], "LosslessScaling.exe")

    async def test_dashboard_runs_diagnostics_and_broadcasts_result(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.clients.add(websocket)
        expected = {
            "type": "DIAGNOSTICS_RESULT",
            "running": False,
            "counts": {"pass": 1, "warn": 0, "fail": 0},
            "results": [{"id": "runtime", "name": "Runtime", "status": "pass", "summary": "ok"}],
        }
        self.server.diagnostic_runner.run = Mock(return_value=expected)

        await self.server.process_message(websocket, json.dumps({"type": "RUN_DIAGNOSTICS"}))
        task = self.server.diagnostics_task
        self.assertIsNotNone(task)
        await task

        payloads = [json.loads(message) for message in websocket.messages]
        self.assertTrue(any(item.get("running") is True for item in payloads))
        self.assertIn(expected, payloads)

    async def test_live_diagnostics_do_not_take_over_a_running_benchmark(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.state.benchmark_mode_active = True
        self.server.diagnostic_runner.run = Mock()
        await self.server.process_message(websocket, json.dumps({"type": "RUN_DIAGNOSTICS"}))
        self.assertIsNone(self.server.diagnostics_task)
        self.server.diagnostic_runner.run.assert_not_called()
        self.assertIn("finish before running live diagnostics", websocket.messages[-1])

    async def test_diagnostic_archive_download_requires_dashboard_token(self):
        self.server.diagnostic_runner.root.mkdir(parents=True)
        archive = self.server.diagnostic_runner.root / "diagnostics.zip"
        archive.write_bytes(b"diagnostics")
        self.server._last_diagnostics_archive = archive.resolve()

        forbidden = await self.server.process_http_request(
            "/diagnostics/download?token=wrong", {},
        )
        allowed = await self.server.process_http_request(
            f"/diagnostics/download?token={self.server.dashboard_token}", {},
        )

        self.assertEqual(forbidden[0], 403)
        self.assertEqual(allowed[0], 200)
        self.assertEqual(allowed[2], b"diagnostics")

    async def test_dashboard_checks_downloads_and_launches_companion_update(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.clients.add(websocket)
        status = {
            "type": "COMPANION_UPDATE_STATUS",
            "currentVersion": "1.0.0",
            "latestVersion": "1.1.0",
            "updateAvailable": True,
            "downloaded": False,
        }
        self.server.companion_updater = Mock()
        self.server.companion_updater.check.return_value = status
        self.server.companion_updater.download.return_value = {
            "type": "COMPANION_UPDATE_DOWNLOADED", "version": "1.1.0",
        }
        self.server.companion_updater.launch_installer.return_value = {
            "type": "COMPANION_INSTALLER_LAUNCHED", "version": "1.1.0",
        }
        self.server.on_installer_launched = Mock()

        await self.server.process_message(websocket, json.dumps({"type": "GET_COMPANION_UPDATE"}))
        await self.server.process_message(websocket, json.dumps({
            "type": "DOWNLOAD_COMPANION_UPDATE", "version": "1.1.0",
        }))
        await self.server.process_message(websocket, json.dumps({
            "type": "INSTALL_COMPANION_UPDATE", "version": "1.1.0",
        }))
        await asyncio.sleep(0)

        payloads = [json.loads(message) for message in websocket.messages]
        self.assertIn(status, payloads)
        self.assertTrue(any(item["type"] == "COMPANION_UPDATE_DOWNLOAD_STARTED" for item in payloads))
        self.assertTrue(any(item["type"] == "COMPANION_UPDATE_DOWNLOADED" for item in payloads))
        self.assertTrue(any(item["type"] == "COMPANION_INSTALLER_LAUNCHED" for item in payloads))
        self.server.on_installer_launched.assert_called_once_with()

    @patch("companion.services.server.dashboard_window_handle", return_value=1234)
    async def test_dashboard_can_download_and_launch_update_in_one_operation(self, handle):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.clients.add(websocket)
        self.server.companion_updater = Mock()

        def download(version, *, progress_callback):
            progress_callback(5, 10)
            progress_callback(10, 10)
            return {"type": "COMPANION_UPDATE_DOWNLOADED", "version": version}

        self.server.companion_updater.download.side_effect = download
        self.server.companion_updater.launch_installer.return_value = {
            "type": "COMPANION_INSTALLER_LAUNCHED", "version": "1.1.0",
        }
        self.server.on_installer_launched = Mock()

        await self.server.process_message(websocket, json.dumps({
            "type": "APPLY_COMPANION_UPDATE", "version": "1.1.0",
        }))
        await asyncio.sleep(0)

        payloads = [json.loads(message) for message in websocket.messages]
        types = [item["type"] for item in payloads]
        self.assertIn("COMPANION_UPDATE_DOWNLOAD_STARTED", types)
        self.assertIn("COMPANION_UPDATE_DOWNLOAD_PROGRESS", types)
        self.assertIn("COMPANION_UPDATE_DOWNLOADED", types)
        self.assertIn("COMPANION_INSTALLER_STARTING", types)
        self.assertIn("COMPANION_INSTALLER_LAUNCHED", types)
        self.server.companion_updater.launch_installer.assert_called_once_with("1.1.0", automatic=True, reopen_dashboard=True)
        self.server.on_installer_launched.assert_called_once_with()

    async def test_tray_can_download_and_launch_detected_update(self):
        self.server.companion_update_status = {
            "type": "COMPANION_UPDATE_STATUS",
            "currentVersion": "1.0.0",
            "latestVersion": "1.1.0",
            "updateAvailable": True,
            "downloaded": False,
        }
        self.server.companion_updater = Mock()
        self.server.companion_updater.download.return_value = {
            "type": "COMPANION_UPDATE_DOWNLOADED", "version": "1.1.0",
        }
        expected = {
            "type": "COMPANION_INSTALLER_LAUNCHED", "version": "1.1.0",
        }
        self.server.companion_updater.launch_installer.return_value = expected
        self.server.on_installer_launched = Mock()

        result = await self.server.apply_companion_update("1.1.0")
        await asyncio.sleep(0)

        self.assertEqual(result, expected)
        self.server.companion_updater.download.assert_called_once_with("1.1.0", progress_callback=ANY)
        self.server.companion_updater.launch_installer.assert_called_once_with("1.1.0", automatic=True, reopen_dashboard=False)
        self.server.on_installer_launched.assert_called_once_with()

    async def test_dashboard_can_import_a_detected_graphics_source(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        package = {"provider": "reshade", "version": "6.8.0"}
        self.server.graphics_source_importer = Mock()
        self.server.graphics_source_importer.stage.return_value = package

        await self.server.process_message(websocket, json.dumps({
            "type": "IMPORT_GRAPHICS_SOURCE",
            "provider": "reshade",
            "operationId": "test-operation",
        }))

        self.server.graphics_source_importer.stage.assert_called_once_with(
            "reshade", "test-operation"
        )
        self.assertEqual(next(json.loads(item) for item in websocket.messages if json.loads(item)["type"] == "GRAPHICS_RELEASE_STAGED"), {
            "type": "GRAPHICS_RELEASE_STAGED", "package": package,
        })

    def test_startup_detection_accepts_only_release_digest_matched_presentmon(self):
        home = Path(self.temp_dir.name) / "user"
        downloads = home / "Downloads"
        downloads.mkdir(parents=True)
        candidate = downloads / "PresentMon-2.5.1-x64.exe"
        candidate.write_bytes(b"official-presentmon")
        digest = "c" * 64
        self.server.asset_store = Mock()
        self.server.asset_store.list_packages.return_value = []
        self.server.asset_store.pe_architecture.return_value = "x64"
        self.server.asset_store.sha256.return_value = digest
        self.server.release_manager = Mock()
        self.server.release_manager.check.return_value = [{
            "assets": [{"name": candidate.name, "digest": f"sha256:{digest}"}],
        }]

        with patch("companion.services.server.Path.home", return_value=home):
            detected = self.server._discover_official_presentmon()

        self.assertEqual(detected, (candidate.resolve(), digest))

    async def test_gpu_routing_and_rtx_hdr_settings_are_saved(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.startup_manager = FakeStartupManager()
        device_id = r"PCI\VEN_10DE&DEV_2C02"
        self.automation.gpu_router = Mock()
        self.automation.gpu_router.detect.return_value = {
            "gpus": [{
                "deviceId": device_id,
                "name": "NVIDIA GeForce RTX 5080",
                "vendor": "NVIDIA",
                "lsGpuId": 1,
                "connectedDisplays": [r"\\.\DISPLAY1"],
            }],
            "displays": [],
            "hasNvidia": True,
        }
        self.automation.nvidia_profile_manager = Mock()
        self.automation.nvidia_profile_manager.set_lossless_scaling_rtx_hdr.return_value = True

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS",
            "runAtStartup": False,
            "smartAutoScaleEnabled": True,
            "preferredScalingGpuDeviceId": device_id,
            "autoRouteGpuToDisplay": False,
            "nvidiaRtxHdrEnabled": True,
            "reshadeHdrPeakNits": 1400,
            "reshadeSdrWhiteNits": 500,
            "reshadeMonitorSdrWhiteNits": {"MONITOR-A": 450},
        }))

        self.assertEqual(self.manager.config.preferred_scaling_gpu_device_id, device_id)
        self.assertEqual(self.manager.config.preferred_scaling_gpu_name, "NVIDIA GeForce RTX 5080")
        self.assertFalse(self.manager.config.auto_route_gpu_to_display)
        self.assertTrue(self.manager.config.nvidia_rtx_hdr_enabled)
        self.assertEqual(self.manager.config.reshade_hdr_peak_nits, 1400)
        self.assertEqual(self.manager.config.reshade_sdr_white.default_nits, 500)
        self.assertEqual(self.manager.config.reshade_sdr_white.monitors, {"monitor-a": 450})
        self.automation.nvidia_profile_manager.set_lossless_scaling_rtx_hdr.assert_called_once()
        response = json.loads(websocket.messages[-1])
        self.assertTrue(response["controlSettings"]["hasNvidiaGpu"])
        self.assertEqual(response["controlSettings"]["reshadeHdr"]["resolvedNits"], 1400)

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_GENERAL_SETTINGS",
            "runAtStartup": False,
            "smartAutoScaleEnabled": True,
            "preferredScalingGpuDeviceId": device_id,
            "autoRouteGpuToDisplay": True,
            "nvidiaRtxHdrEnabled": True,
        }))

        self.assertIsNone(self.manager.config.preferred_scaling_gpu_device_id)
        self.assertTrue(self.manager.config.auto_route_gpu_to_display)

    async def test_new_profile_payload_inherits_omitted_default_settings(self):
        default = self.manager.ensure_lossless_default_profile({
            "Title": "Default",
            "ScalingType": "LS1",
        })
        default.graphics.special_k.enabled = True
        default.graphics.special_k.hdr_peak_brightness_nits = 1400
        self.manager.config.rtss_default_static_framerate_limit = 165
        self.manager.save_config()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE",
            "profile": {
                "name": "New Game",
                "target_process": "new-game.exe",
            },
        }))

        created = self.manager.match_target_profile(process_name="new-game.exe")
        self.assertIsNotNone(created)
        self.assertFalse(created.is_default)
        self.assertTrue(created.graphics.special_k.enabled)
        self.assertEqual(created.graphics.special_k.hdr_peak_brightness_nits, 1400)
        self.assertEqual(created.native_scaling_settings["ScalingType"], "LS1")
        self.assertEqual(created.rtss.framerate_limit, 165)

    async def test_rtss_autosaved_draft_then_megabonk_creates_real_limiter_file(self):
        from companion.services.rtss_manager import RtssProfileManager

        client = self.FakeWebSocket()
        self.server.client_authority[client] = "dashboard"
        root = Path(self.temp_dir.name) / "RTSS"
        root.mkdir()
        (root / "RTSS.exe").touch()
        (root / "RTSSHooks64.dll").touch()
        self.server.rtss_manager = RtssProfileManager(str(root))
        self.manager.config.rtss_frame_limiting_enabled = True
        self.manager.config.rtss_install_path = str(root)

        async def save(profile):
            client.messages.clear()
            await self.server.process_message(client, json.dumps({"type": "SAVE_PROFILE", "profile": profile}))
            replies = [json.loads(m) for m in client.messages]
            self.assertFalse([r for r in replies if r["type"] == "ERROR"], replies[:1])
            return next(r["profile"] for r in replies if r["type"] == "PROFILE_SAVED")

        draft = {"name": "Megabonk", "rtss": {"enabled": True, "limit_mode": "static", "framerate_limit": 72}}
        saved = await save(draft)
        await save({**draft, "name": "Other draft"})
        self.assertFalse((root / "Profiles").exists())
        saved = await save({**saved, "target_process": "megabonk.exe", "target_processes": ["megabonk.exe"]})
        path = root / "Profiles" / "megabonk.exe.cfg"
        self.assertIn("Limit=72", path.read_text())
        stored = self.manager.get_profile_by_id(saved["id"])
        self.assertEqual(stored.rtss.managed_target_process, "megabonk.exe")
        self.assertTrue(stored.rtss.managed_profile_created)
        self.assertEqual(len(list(path.parent.glob("*.cfg"))), 1)

    async def test_targetless_autosaved_draft_is_returned_without_rtss_application(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.rtss_manager = FakeRtssManager()
        self.manager.config.rtss_frame_limiting_enabled = True

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE",
            "requestId": "autosave-1",
            "profile": {
                "name": "",
                "rtss": {"enabled": True},
            },
        }))

        saved = next(
            json.loads(message) for message in websocket.messages
            if json.loads(message).get("type") == "PROFILE_SAVED"
        )
        self.assertEqual(saved["requestId"], "autosave-1")
        self.assertEqual(saved["profile"]["name"], "Untitled Profile")
        self.assertIsNone(saved["profile"]["lossless_profile_title"])
        self.assertEqual(self.server.rtss_manager.applied, [])

    async def test_profile_save_updates_matching_native_lossless_settings(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.ls_settings = Mock()
        self.server.ls_settings.path.is_file.return_value = True
        self.server.ls_settings.upsert_profile.return_value = True

        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE",
            "profile": {
                "name": "Native Settings Game",
                "target_process": "native-settings.exe",
                "lossless_profile_title": "Default",
                "native_scaling_settings": {
                    "CaptureApi": "DXGI",
                    "MaxFrameLatency": "1",
                    "QueueTarget": "0",
                },
            },
        }))

        self.server.ls_settings.upsert_profile.assert_called_once_with(
            "Native Settings Game",
            {
                "CaptureApi": "DXGI",
                "MaxFrameLatency": "1",
                "QueueTarget": "0",
                "Path": "native-settings.exe",
            },
            template_title=None,
        )

    async def test_active_profile_save_defers_native_write_and_restart_until_editing_ends(self):
        profile = self.manager.create_profile_from_process("active-edit.exe")
        profile.lossless_profile_title = profile.name
        self.state.current_active_profile = profile
        self.state.mark_scaling_toggled(True)
        self.state.scaling_target_pid = 42
        self.state.scaling_target_hwnd = 99
        watcher = Mock()
        self.automation.process_watcher = self.server.process_watcher = watcher
        self.server.ls_settings = Mock()
        self.server.ls_settings.path.is_file.return_value = True
        self.automation.activate_profile = Mock()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(websocket, json.dumps({
            "type": "SET_EDITOR_ACTIVITY", "editing": True,
        }))
        payload = profile.model_dump(mode="json")
        payload["native_scaling_settings"]["ScalingType"] = "FSR"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": payload,
        }))
        response = next(json.loads(item) for item in websocket.messages if json.loads(item)["type"] == "PROFILE_SAVED")
        self.assertTrue(response["restartPending"])
        pending = self.automation._pending_profile_restart
        self.automation.reconcile_pending_addon_settings()
        watcher.stop_lossless_scaling.assert_not_called()
        watcher.maintain_scaling_target_foreground.assert_not_called()
        self.server.ls_settings.upsert_profile.assert_not_called()
        self.automation.activate_profile.assert_not_called()
        self.assertTrue(self.state.is_scaling_active)
        # An identical autosave must not schedule another reload.
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": response["profile"],
        }))
        self.assertIs(self.automation._pending_profile_restart, pending)

    async def test_default_alias_save_updates_only_existing_native_default(self):
        native = self.manager.ensure_lossless_default_profile({
            "Title": "True Native Default",
            "Path": "",
            "ScalingType": "LS1",
        })
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.ls_settings = Mock()
        self.server.ls_settings.path.is_file.return_value = True
        self.server.ls_settings.update_profile.return_value = True

        payload = native.model_dump(mode="json")
        payload["name"] = "Attempted Rename"
        payload["lossless_profile_title"] = "Attempted Duplicate"
        payload["auto_scale"] = True
        payload["native_scaling_settings"]["ScalingType"] = "FSR"
        await self.server.process_message(websocket, json.dumps({
            "type": "SAVE_PROFILE", "profile": payload,
        }))

        saved = self.manager.get_profile_by_id(native.id)
        self.assertEqual(saved.name, "Game Default")
        self.assertEqual(saved.lossless_profile_title, "True Native Default")
        self.assertFalse(saved.auto_scale)
        self.server.ls_settings.update_profile.assert_called_once_with(
            "True Native Default", {"ScalingType": "FSR"}
        )
        self.server.ls_settings.upsert_profile.assert_not_called()

    async def test_dashboard_is_served_over_local_http(self):
        self.manager.config.port = 0
        await self.server.start()
        try:
            port = self.server.server.sockets[0].getsockname()[1]
            response = await asyncio.to_thread(
                urllib.request.urlopen,
                f"http://127.0.0.1:{port}/dashboard",
            )
            body = response.read().decode("utf-8")
            self.assertIn("LS Companion", body)
            self.assertIn('id="addProfileBtn"', body)
            self.assertNotIn('id="settingsToggleBtn"', body)
            self.assertNotIn('id="runtimeInfo"', body)
            self.assertIn('id="statusPill" class="status-pill inactive"', body)
            self.assertIn('>Connecting to Companion…</div>', body)
            self.assertIn('data-dashboard-panel="profiles"', body)
            self.assertIn('data-dashboard-panel="general"', body)
            self.assertIn('data-dashboard-panel="help"', body)
            self.assertIn('id="helpPanel"', body)
            self.assertIn('data-dashboard-panel="lossless-addons"', body)
            self.assertIn('data-dashboard-panel="performance-benchmark"', body)
            self.assertIn('data-dashboard-panel="testing"', body)
            self.assertNotIn('<header>', body)
            self.assertIn('id="dashboard-subsections-lossless-addons"', body)
            self.assertIn('class="runtime-status"', body)
            self.assertIn("window.scrollTo({ top: 0, behavior: window.matchMedia", body)
            self.assertIn('id="profilesPanel"', body)
            self.assertIn('id="generalSettingsPanel"', body)
            self.assertIn('id="losslessAddonsPanel"', body)
            self.assertIn('id="performanceBenchmarkPanel"', body)
            self.assertIn('id="testingPanel"', body)
            self.assertIn('id="runDiagnosticsBtn"', body)
            self.assertIn('id="downloadDiagnosticsBtn"', body)
            self.assertIn('id="companionUpdateNotice"', body)
            self.assertIn('id="downloadCompanionUpdateBtn"', body)
            self.assertIn('id="installCompanionUpdateBtn"', body)
            self.assertIn('id="companionReleaseLink"', body)
            self.assertIn('const majorDashboardPanels = [profilesPanel, generalSettingsPanel, losslessAddonsPanel, helpPanel, performanceBenchmarkPanel, testingPanel]', body)
            self.assertIn("setRuntimeStatus('LS Not Found', 'not-found')", body)
            self.assertIn("setRuntimeStatus('LS Active', 'active')", body)
            self.assertIn('candidate.hidden = candidate !== panel', body)
            self.assertNotIn('id="settingsArea" class="settings-area hidden"', body)
            self.assertNotIn('id="saveControlSettingsBtn"', body)
            self.assertIn('id="browseProcessLassoLogBtn"', body)
            self.assertIn('id="browseRtssInstallBtn"', body)
            self.assertIn('id="preferredScalingGpu"', body)
            self.assertIn("Match Application Monitor GPU", body)
            self.assertNotIn('id="autoRouteAppDisplayGpu"', body)
            self.assertNotIn('id="defaultProfileAutoScale"', body)
            self.assertIn('id="rtssDefaultGpuTargetGroup"', body)
            self.assertIn("Default Limiting Mode", body)
            self.assertIn('id="overrideHotkeyKey"', body)
            self.assertNotIn('id="overrideHotkeyCtrl"', body)
            self.assertNotIn("issued a new session token", body)
            self.assertIn('id="targetType"', body)
            self.assertIn('id="targetValue"', body)
            self.assertIn('id="browseTargetProgramBtn"', body)
            self.assertIn('onclick="cloneProfile(', body)
            self.assertIn('id="profileAutosaveStatus"', body)
            self.assertIn('profile-item${invalid ? \' invalid-profile\' : \'\'}', body)
            self.assertNotIn('>Save Profile</button>', body)
            self.assertNotIn('>Save ReShade Profile</button>', body)
            self.assertNotIn('id="losslessProfileTitle"', body)
            self.assertIn('class="modal-content profile-editor-content"', body)
            self.assertIn('[hidden] { display: none !important; }', body)
            self.assertIn('class="app-sidebar"', body)
            self.assertIn('id="mainContent" class="app-main"', body)
            self.assertIn('aria-current', body)
            self.assertIn(
                '#profileModal { background: rgba(24,26,30,.96); backdrop-filter: none; }',
                body,
            )
            self.assertIn('body.profile-editor-open > .app-sidebar', body)
            self.assertIn('data-native-key="CaptureApi"', body)
            self.assertIn('data-native-key="MaxFrameLatency"', body)
            self.assertIn('data-native-key="QueueTarget"', body)
            self.assertIn('id="nativeFrameGenerationType"', body)
            self.assertIn('data-native-key="LSFG3Multiplier" data-native-default="2" type="number" min="1" max="20" step="1"', body)
            self.assertIn('id="nativeLsfgTargetRow"', body)
            self.assertIn("control.dataset.nativeAvailable = String(available)", body)
            self.assertIn("if (control.dataset.nativeAvailable !== 'true') return", body)
            self.assertIn('id="nativeAdditionalSettingsGroup"', body)
            self.assertIn('id="reshadeShaderSearch"', body)
            self.assertIn('id="browseReshadePresetBtn"', body)
            self.assertNotIn('id="reshadePresetPath"', body)
            self.assertIn("pendingProfileReshadeImport = true", body)
            self.assertIn('id="importReshadePresetBtn"', body)
            self.assertNotIn('class="addon-badge ready">HDR Installer</span>', body)
            self.assertNotIn('id="dlss5Enabled"', body)
            self.assertIn('id="addonEditorCards"', body)
            self.assertNotIn('id="echoConfigJson"', body)
            self.assertNotIn('id="neuralUpdatePolicy"', body)
            self.assertNotIn('id="neuralRuntimeHash"', body)
            self.assertNotIn('id="smartAutoScaleEnabled"', body)
            self.assertIn("integration-status detected", body)
            self.assertIn("integration-status missing", body)
            self.assertIn("Uninstall LS Companion and delete its data", body)
            self.assertIn("type: 'UNINSTALL_COMPANION', confirmUninstall: true", body)
            self.assertIn("Lossless Scaling Add-ons", body)
            self.assertIn('data-addon-install="ls-addon-manager"', body)
            self.assertIn("? 'Up to date'", body)
            self.assertIn('function updateAddonInstallButtons()', body)
            self.assertNotIn("NEURAL_RENDER_BUNDLE_STAGED", body)
            self.assertNotIn("latestAddonVersions['lossless-proxy']", body)
            self.assertIn('function updateAddonDownloadLinks()', body)
            self.assertNotIn('id="selectDlssnrRuntimeBtn"', body)
            self.assertIn("FriedSnowman Addon Suite", body)
            self.assertIn("Open advanced add-on panel", body)
            self.assertIn("Community Runtime Warning", body)
            self.assertIn("Download Full Add-On build", body)
            self.assertIn('data-addon-download="reshade"', body)
            self.assertIn('data-addon-download="special-k"', body)
            self.assertNotIn('data-addon-import=', body)
            self.assertNotIn('Import downloaded runtime', body)
            self.assertNotIn('Import installed runtime', body)
            self.assertIn('addonAutoImportInFlight', body)
            self.assertIn("type: 'IMPORT_GRAPHICS_SOURCE', provider", body)
            self.assertIn('id="addonUpdateNotice"', body)
            self.assertIn('download.dataset.componentDownload = item.provider', body)
            self.assertNotIn('id="graphicsProvider"', body)
            self.assertNotIn('id="manualAssetPath"', body)
            self.assertNotIn("Expected SHA-256", body)
            self.assertNotIn("Lossless Scaling Profiles", body)
            self.assertIn(self.server.dashboard_token, body)
            self.assertNotIn("__COMPANION_TOKEN__", body)
        finally:
            await self.server.stop()

    async def test_dashboard_settings_view_is_served_with_query_string(self):
        self.manager.config.port = 0
        await self.server.start()
        try:
            port = self.server.server.sockets[0].getsockname()[1]
            response = await asyncio.to_thread(
                urllib.request.urlopen,
                f"http://127.0.0.1:{port}/dashboard?view=settings",
            )
            body = response.read().decode("utf-8")
            self.assertIn('id="settingsArea"', body)
        finally:
            await self.server.stop()

    async def test_server_stop_drains_startup_detection_worker(self):
        worker_started = threading.Event()
        allow_worker_to_finish = threading.Event()
        cache_path = self.server.release_manager.cache_path

        def delayed_detection():
            worker_started.set()
            allow_worker_to_finish.wait(timeout=2)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text("{}", encoding="utf-8")
            return None

        with patch.object(
            self.server, "_discover_official_presentmon", side_effect=delayed_detection
        ):
            self.server.PRESENTMON_STARTUP_DELAY_SECONDS = 0
            self.server.presentmon_detection_task = asyncio.create_task(
                self.server._detect_presentmon_on_startup()
            )
            self.assertTrue(await asyncio.to_thread(worker_started.wait, 1))
            stop_task = asyncio.create_task(self.server.stop())
            try:
                await asyncio.sleep(0.05)
                self.assertFalse(stop_task.done())
            finally:
                allow_worker_to_finish.set()
            await stop_task

        self.assertTrue(cache_path.is_file())

    async def test_dashboard_icon_is_served_as_png(self):
        self.manager.config.port = 0
        await self.server.start()
        try:
            port = self.server.server.sockets[0].getsockname()[1]
            response = await asyncio.to_thread(
                urllib.request.urlopen,
                f"http://127.0.0.1:{port}/favicon.png",
            )
            self.assertEqual(response.headers.get_content_type(), "image/png")
            self.assertEqual(response.read()[:8], b"\x89PNG\r\n\x1a\n")
        finally:
            await self.server.stop()

    async def test_dashboard_can_open_configuration_folder(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        with patch("companion.services.server.os.startfile") as startfile:
            await self.server.process_message(
                websocket,
                json.dumps({"type": "OPEN_CONFIG_FOLDER"}),
            )

        startfile.assert_called_once_with(str(self.manager.config_dir.resolve()))
        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "CONFIG_FOLDER_OPENED")

    async def test_dashboard_can_browse_allowlisted_general_setting_paths(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        with patch(
            "companion.services.server.choose_general_setting_path",
            return_value=r"C:\Logs\prolasso.log",
        ) as picker:
            await self.server.process_message(
                websocket,
                json.dumps({"type": "BROWSE_GENERAL_PATH", "kind": "process_lasso_log"}),
            )

        picker.assert_called_once()
        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "GENERAL_PATH_SELECTED")
        self.assertEqual(response["kind"], "process_lasso_log")
        self.assertEqual(response["path"], r"C:\Logs\prolasso.log")

    async def test_dashboard_can_browse_for_profile_program(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        with patch(
            "companion.services.server.choose_general_setting_path",
            return_value=r"C:\Games\Example\game.exe",
        ) as picker:
            await self.server.process_message(
                websocket,
                json.dumps({
                    "type": "BROWSE_GENERAL_PATH",
                    "kind": "program_executable",
                    "currentPath": r"C:\Games\Example\old.exe",
                }),
            )

        picker.assert_called_once_with(
            "program_executable", r"C:\Games\Example\old.exe"
        )
        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "GENERAL_PATH_SELECTED")
        self.assertEqual(response["kind"], "program_executable")
        self.assertEqual(response["path"], r"C:\Games\Example\game.exe")

    async def test_dashboard_rejects_unknown_general_setting_picker(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        await self.server.process_message(
            websocket,
            json.dumps({"type": "BROWSE_GENERAL_PATH", "kind": "arbitrary_file"}),
        )
        self.assertIn("Unsupported settings path picker", websocket.messages[-1])

    async def test_dashboard_selects_valid_x64_dlssnr_runtime(self):
        runtime = Path(self.temp_dir.name) / "nvngx_dlssnr.dll"
        image = bytearray(0x86)
        image[0:2] = b"MZ"
        image[0x3C:0x40] = (0x80).to_bytes(4, "little")
        image[0x80:0x84] = b"PE\0\0"
        image[0x84:0x86] = (0x8664).to_bytes(2, "little")
        runtime.write_bytes(image)
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        with patch("companion.services.server.choose_dlssnr_runtime", return_value=str(runtime)):
            await self.server.process_message(
                websocket, json.dumps({"type": "SELECT_DLSSNR_RUNTIME"})
            )

        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "DLSSNR_RUNTIME_SELECTED")
        self.assertEqual(response["asset"]["architecture"], "x64")
        self.assertEqual(response["asset"]["filename"], "nvngx_dlssnr.dll")

    async def test_dashboard_installs_latest_addon_without_asset_selection(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.release_manager = Mock()
        self.server.release_manager.check.return_value = [{
            "version": "v2.0",
            "assets": [
                {"name": "Source.zip"},
                {"name": "LSAddonManager-v2.0-x64.zip"},
            ],
        }]
        self.server.release_manager.stage_release.return_value = {
            "provider": "ls-addon-manager", "version": "v2.0"
        }

        await self.server.process_message(websocket, json.dumps({
            "type": "INSTALL_LATEST_GRAPHICS_ADDON",
            "provider": "ls-addon-manager",
            "operationId": "operation123",
        }))

        self.server.release_manager.stage_release.assert_called_once_with(
            "ls-addon-manager", "v2.0", "LSAddonManager-v2.0-x64.zip", "operation123",
            channel="stable", progress_callback=ANY,
        )
        self.assertEqual(
            next(json.loads(item)["type"] for item in websocket.messages if json.loads(item)["type"] == "GRAPHICS_RELEASE_STAGED"), "GRAPHICS_RELEASE_STAGED"
        )

    async def test_manager_install_can_include_nvidia_model_and_survives_failed_download(self):
        from companion.services.release_providers import RhiDlssNrReleaseProvider as nr

        for offline in (False, True):
            with self.subTest(offline=offline):
                client = self.FakeWebSocket()
                self.server.client_authority[client] = "dashboard"
                releases = self.server.release_manager = Mock()
                releases.check.return_value = [{"version": "build-11-lsc.1", "assets": [{"name": "host.zip"}]}]
                host = {"provider": "ls-addon-manager", "version": "build-11-lsc.1"}
                releases.stage_release.side_effect = [host, OSError("offline") if offline else {"provider": nr.provider_id}]
                await self.server.process_message(client, json.dumps({
                    "type": "INSTALL_LATEST_GRAPHICS_ADDON", "provider": "ls-addon-manager",
                    "operationId": "host-nr", "acceptCommunityRuntime": True,
                }))
                self.assertEqual(releases.stage_release.call_count, 2)
                self.assertEqual(releases.stage_release.call_args.args, (nr.provider_id, nr.version, nr.archive, "host-nr"))
                self.assertTrue(self.server.config.addon_manager_enabled)
                self.assertEqual(self.server.config.addon_manager.version, host["version"])
                self.assertEqual(bool(self.server.component_operation_status.get("warning")), offline)
                self.assertTrue(any(json.loads(item).get("package") == host for item in client.messages))

    async def test_standalone_nvidia_model_requires_confirmation_and_does_not_activate_profile(self):
        client = self.FakeWebSocket()
        self.server.client_authority[client] = "dashboard"
        releases = self.server.release_manager = Mock()
        self.server.automation = Mock()
        provider = "dlssnr-community-runtime"
        request = {"provider": provider, "operationId": "model-only"}
        for action in ("STAGE_GRAPHICS_RELEASE", "INSTALL_LATEST_GRAPHICS_ADDON"):
            await self.server.process_message(client, json.dumps({**request, "type": action}))
            self.assertIn("Confirm the unsigned", client.messages[-1])
        releases.stage_release.assert_not_called()
        releases.check.return_value = [{"version": "310.9.16", "assets": [{"name": "model.zip"}]}]
        releases.stage_release.return_value = {"provider": provider, "version": "310.9.16"}
        await self.server.process_message(client, json.dumps({
            **request, "type": "INSTALL_LATEST_GRAPHICS_ADDON", "acceptCommunityRuntime": True}))
        releases.stage_release.assert_called_once()
        self.server.automation.activate_profile.assert_not_called()

    async def test_retired_neural_bundle_install_cannot_download_or_activate(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.release_manager = Mock()
        self.server.automation = Mock()

        await self.server.process_message(websocket, json.dumps({
            "type": "INSTALL_LATEST_GRAPHICS_ADDON",
            "provider": "lsp-neural-render",
            "acceptCommunityRuntime": True,
            "operationId": "operation123",
        }))

        self.assertIn("cannot be installed automatically", websocket.messages[-1])
        self.server.release_manager.check.assert_not_called()
        self.server.release_manager.stage_release.assert_not_called()
        self.server.automation.activate_profile.assert_not_called()

    async def test_retired_proxy_and_display_commander_installs_are_rejected(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        self.server.release_manager = Mock()

        for provider in ("lossless-proxy", "display-commander"):
            with self.subTest(provider=provider):
                await self.server.process_message(websocket, json.dumps({
                    "type": "INSTALL_LATEST_GRAPHICS_ADDON",
                    "provider": provider,
                    "operationId": "operation123",
                }))
                self.assertIn("cannot be installed automatically", websocket.messages[-1])
        self.server.release_manager.check.assert_not_called()

    def test_addon_version_equality_preserves_families_and_normalizes_numeric_versions(self):
        for current, latest, expected in (
            ("6.8", "v6.8.0", True), ("SK_26_6_13_7", "26.6.13.7", True),
            ("6.8.0-beta", "6.8.0", False), ("build-7-lsc.4", "7.4", False),
            ("build-7-lsc.3", "build-7-lsc.4", False), ("", "", False),
        ):
            with self.subTest(current=current, latest=latest):
                self.assertEqual(self.server._same_addon_version(current, latest), expected)

    async def test_daily_update_status_compares_installed_and_detected_versions(self):
        self.server.release_manager = Mock()
        versions = {
            "ls-addon-manager": "v2.0.0",
            "lsp-neural-render": "v1.0.0",
            "reshade": "6.8.0",
            "special-k": "SK_26_6_13_7",
            "sm86-sr": "0.4.1",
            "amd-neural-render-runtime": "1.3.2",
        }
        self.server.release_manager.check.side_effect = lambda provider, **_: [
            {"version": versions[provider], "html_url": f"https://example.test/{provider}/{versions[provider]}"}
        ]
        self.server.asset_store = Mock()
        self.server.asset_store.list_packages.return_value = [
            {"provider": "ls-addon-manager", "version": "v1.0.0"},
            {"provider": "lsp-neural-render", "version": "v1.0.0"},
        ]
        sources = {
            "reshade": {"detected": True, "version": "6.7.0"},
            "special-k": {"detected": True, "version": "26.6.13.7"},
        }
        with patch(
            "companion.services.server.GraphicsSourceDetector.status",
            return_value=sources,
        ):
            status = await self.server._refresh_addon_updates(force=False)

        self.assertEqual(
            [item["provider"] for item in status["updates"]],
            ["ls-addon-manager", "reshade"],
        )
        for provider in ("sm86-sr", "amd-neural-render-runtime"):
            self.assertEqual(status["latestVersions"][provider], versions[provider])
        self.assertNotIn("display-commander", status["latestVersions"])
        self.assertEqual(status["releaseUrls"]["ls-addon-manager"], "https://example.test/ls-addon-manager/v2.0.0")

    async def test_readonly_local_client_cannot_mutate_profiles(self):
        websocket = self.FakeWebSocket()
        initial_count = len(self.manager.config.profiles)

        await self.server.process_message(
            websocket,
            '{"type":"DELETE_PROFILE","profileId":"default-browser"}',
        )

        self.assertEqual(len(self.manager.config.profiles), initial_count)
        self.assertIn("Dashboard capability token required", websocket.messages[-1])

    async def test_rtss_profile_delete_requires_confirmation(self):
        fake_rtss = FakeRtssManager()
        self.server.rtss_manager = fake_rtss
        profile = self.manager.get_profile_by_id("default-browser")
        profile.rtss = RtssLimiterConfig(enabled=True, framerate_limit=70)
        self.manager.save_config()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        await self.server.process_message(
            websocket,
            json.dumps({"type": "DELETE_PROFILE", "profileId": profile.id}),
        )
        self.assertIsNotNone(self.manager.get_profile_by_id(profile.id))
        self.assertIn("Confirm deletion", websocket.messages[-1])

        await self.server.process_message(
            websocket,
            json.dumps({
                "type": "DELETE_PROFILE",
                "profileId": profile.id,
                "confirmRtssRemoval": True,
            }),
        )
        self.assertIsNone(self.manager.get_profile_by_id(profile.id))
        self.assertEqual(fake_rtss.removed, [profile.id])

    async def test_default_profile_cannot_be_deleted(self):
        native = self.manager.ensure_lossless_default_profile({"Title": "Default", "Path": ""})
        self.assertTrue(native.is_default)
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        await self.server.process_message(
            websocket,
            json.dumps({"type": "DELETE_PROFILE", "profileId": native.id}),
        )
        self.assertIsNotNone(self.manager.get_profile_by_id(native.id))
        self.assertIn("default profile cannot be deleted", websocket.messages[-1].casefold())

    async def test_delete_unknown_profile_is_rejected(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"

        await self.server.process_message(
            websocket,
            json.dumps({"type": "DELETE_PROFILE", "profileId": "does-not-exist"}),
        )
        self.assertIn("unknown profile", websocket.messages[-1].casefold())

    async def test_global_rtss_switch_suspends_and_reapplies_profile_settings(self):
        fake_rtss = FakeRtssManager()
        self.server.rtss_manager = fake_rtss
        self.server.startup_manager = FakeStartupManager()
        profile = self.manager.get_profile_by_id("default-browser")
        profile.rtss = RtssLimiterConfig(
            enabled=True,
            framerate_limit=70,
            limit_method="front_edge_sync",
            managed_target_process=profile.target_process,
            managed_install_path="C:/RTSS",
        )
        self.manager.config.rtss_frame_limiting_enabled = True
        self.manager.config.rtss_install_path = "C:/RTSS"
        self.manager.save_config()
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        base = {
            "type": "SAVE_GENERAL_SETTINGS",
            "runAtStartup": False,
            "smartAutoScaleEnabled": True,
            "rtssInstallPath": "C:/RTSS",
            "defaultProfileAutoScale": False,
        }

        await self.server.process_message(
            websocket,
            json.dumps({
                **base,
                "rtssFrameLimitingEnabled": False,
                "confirmRtssGlobalChange": True,
            }),
        )
        stored = self.manager.get_profile_by_id(profile.id)
        self.assertFalse(self.manager.config.rtss_frame_limiting_enabled)
        self.assertTrue(self.manager.config.default_profile_auto_scale)
        self.assertTrue(stored.rtss.enabled)
        self.assertEqual(stored.rtss.framerate_limit, 70)
        self.assertEqual(stored.rtss.limit_method, "front_edge_sync")
        self.assertEqual(fake_rtss.removed, [profile.id])

        await self.server.process_message(
            websocket,
            json.dumps({**base, "rtssFrameLimitingEnabled": True}),
        )
        self.assertTrue(self.manager.config.rtss_frame_limiting_enabled)
        self.assertTrue(self.manager.get_profile_by_id(profile.id).rtss.enabled)
        self.assertEqual(fake_rtss.applied, [profile.id])

    async def test_revert_all_requires_confirmation_and_clears_managed_integrations(self):
        websocket = self.FakeWebSocket()
        self.server.client_authority[websocket] = "dashboard"
        cleanup_automation = Mock()
        cleanup_automation.revert_managed_addons.return_value = {"files": []}
        self.server.automation = cleanup_automation
        watcher = Mock()
        watcher.check_is_lossless_scaling_running.return_value = True
        watcher.stop_lossless_scaling.return_value = True
        watcher.launch_lossless_scaling.return_value = True
        self.server.process_watcher = watcher
        fake_rtss = FakeRtssManager()
        self.server.rtss_manager = fake_rtss
        self.server.startup_manager = FakeStartupManager()

        settings_path = Path(self.temp_dir.name) / "Settings.xml"
        settings_path.write_text(
            "<Settings><Hotkey>S</Hotkey><GameProfiles /></Settings>",
            encoding="utf-8",
        )
        settings = LosslessSettingsXml(str(settings_path))
        original = settings_path.read_bytes()
        settings.ensure_initial_backup()
        settings_path.write_text("<Settings><Hotkey>F12</Hotkey></Settings>", encoding="utf-8")
        self.server.ls_settings = settings

        profile = self.manager.get_profile_by_id("default-browser")
        profile.graphics.reshade.enabled = True
        profile.rtss = RtssLimiterConfig(
            enabled=True,
            managed_profile_created=True,
            managed_target_process="chrome.exe",
            managed_install_path="C:/RTSS",
        )
        self.manager.config.lossless_control_configured = True
        self.manager.config.rtss_frame_limiting_enabled = True
        self.manager.config.active_profile_id = profile.id
        self.manager.save_config()

        await self.server.process_message(websocket, '{"type":"REVERT_ALL_CHANGES"}')
        self.assertIn("Confirm revert", websocket.messages[-1])
        cleanup_automation.revert_managed_addons.assert_not_called()

        await self.server.process_message(
            websocket,
            json.dumps({"type": "REVERT_ALL_CHANGES", "confirmRevertAll": True}),
        )

        response = json.loads(websocket.messages[-1])
        self.assertEqual(response["type"], "ALL_CHANGES_REVERTED")
        self.assertTrue(response["ok"])
        self.assertTrue(response["settingsRestored"])
        self.assertEqual(settings_path.read_bytes(), original)
        self.assertEqual(fake_rtss.removed, [profile.id])
        self.assertFalse(profile.rtss.enabled)
        self.assertFalse(profile.graphics.reshade.enabled)
        self.assertFalse(self.manager.config.lossless_control_configured)
        self.assertFalse(self.manager.config.rtss_frame_limiting_enabled)
        self.assertFalse(self.manager.config.run_at_startup)
        self.assertTrue(response["startupTaskRemoved"])
        self.assertIsNone(self.manager.config.active_profile_id)
        watcher.stop_lossless_scaling.assert_called_once()
        watcher.launch_lossless_scaling.assert_called_once_with(force=True)

    @patch("companion.services.automation.InputSimulator.trigger_hotkey", return_value=True)
    async def test_fullscreen_enter_and_exit_are_idempotent(self, trigger_hotkey):
        self.manager.config.global_hotkey.activation_delay_ms = 0
        watcher = Mock()
        watcher.get_foreground_window_info.return_value = ProcessInfo(
            123,
            "chrome.exe",
            r"C:\Program Files\Chrome\chrome.exe",
            "YouTube",
            456,
        )
        watcher.focus_window_identity.return_value = True
        self.server.process_watcher = watcher
        self.automation.process_watcher = watcher
        event = {
            "event": "FULLSCREEN_ENTER",
            "domain": "www.youtube.com",
            "processName": "chrome.exe",
        }
        await self.server.handle_fullscreen_event(event)
        await self.server.handle_fullscreen_event(event)
        self.assertTrue(self.state.is_scaling_active)
        self.assertEqual(trigger_hotkey.call_count, 1)

        event["event"] = "FULLSCREEN_EXIT"
        await self.server.handle_fullscreen_event(event)
        await self.server.handle_fullscreen_event(event)
        self.assertFalse(self.state.is_scaling_active)
        self.assertEqual(trigger_hotkey.call_count, 2)

    @patch("companion.services.automation.InputSimulator.trigger_hotkey", return_value=True)
    async def test_fullscreen_enter_after_app_switch_leaves_new_window_in_foreground(self, trigger_hotkey):
        self.manager.config.global_hotkey.activation_delay_ms = 0
        watcher = Mock()
        watcher.get_foreground_window_info.return_value = ProcessInfo(123, "chrome.exe", "chrome.exe", "Video", 456)
        watcher.target_is_foreground.return_value = False
        self.server.process_watcher = self.automation.process_watcher = watcher
        await self.server.handle_fullscreen_event({
            "event": "FULLSCREEN_ENTER", "domain": "youtube.com", "processName": "chrome.exe",
        })
        watcher.target_is_foreground.assert_called_once_with(123, 456)
        watcher.focus_window_identity.assert_not_called()
        trigger_hotkey.assert_not_called()

    @patch("companion.services.automation.InputSimulator.trigger_hotkey", return_value=True)
    async def test_quick_fullscreen_exit_cancels_pending_activation(self, trigger_hotkey):
        self.manager.config.global_hotkey.activation_delay_ms = 200
        event = {
            "event": "FULLSCREEN_ENTER",
            "domain": "youtube.com",
            "processName": "chrome.exe",
        }
        self.server.schedule_fullscreen_event(event)
        await asyncio.sleep(0.02)
        self.server.schedule_fullscreen_event({**event, "event": "FULLSCREEN_EXIT"})
        await asyncio.sleep(0.2)
        self.assertFalse(self.state.is_scaling_active)
        trigger_hotkey.assert_not_called()


if __name__ == "__main__":
    unittest.main()
