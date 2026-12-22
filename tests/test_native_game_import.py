import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock

from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.server import CompanionWebSocketServer


class NativeGameImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.manager = ProfileManager(self.root)
        self.games = [
            {"Title": "Default", "Path": None, "FrameGeneration": "Off"},
            {"Title": "One", "Path": r"C:\One\Game.exe", "LSFG3Multiplier": "3"},
            {"Title": "Two", "Path": r"D:\Two\Game.exe", "LSFG3Multiplier": "4"},
        ]

    def test_first_launch_import_once_preserves_targets_and_deletions(self):
        manager = self.manager
        manager.ensure_lossless_default_profile(self.games[0])
        games = self.games + [dict(self.games[1], Path=r"c:\one\GAME.exe"), {"Title": ""}]
        self.assertEqual(manager.import_native_games(games, first_launch=True), 2)
        reloaded = ProfileManager(self.root)
        one = reloaded.match_target_profile(executable_path=self.games[1]["Path"])
        two = reloaded.match_target_profile(executable_path=self.games[2]["Path"])
        self.assertNotEqual(one.id, two.id)
        self.assertEqual(one.target_process, "Game.exe")
        self.assertFalse(one.auto_scale)
        self.assertEqual(two.native_scaling_settings["LSFG3Multiplier"], "4")
        self.assertEqual(len([p for p in reloaded.config.profiles if p.is_default]), 1)
        reloaded.delete_profile(one.id)
        self.assertEqual(ProfileManager(self.root).import_native_games(games, first_launch=True), 0)
        self.assertEqual(reloaded.missing_native_profiles(self.games), [self.games[1]])

    def test_multiple_ls_targets_round_trip_as_literals(self):
        from companion.services.automation import AutomationController
        path = r'C:\One\Game.exe; D:\Two\Game.exe; Launcher.exe'
        games = [self.games[0], dict(self.games[1], Path=path)]
        self.manager.import_native_games(games, first_launch=True)
        imported = self.manager.match_target_profile("Launcher.exe")
        self.assertEqual(imported.target_executable_paths, [r"D:\Two\Game.exe"])
        self.assertEqual(self.manager.missing_native_profiles(games), [])
        self.assertIn("Launcher.exe", AutomationController._native_target_pattern(imported))

    def test_old_config_requires_opt_in_and_keeps_edits(self):
        path = self.manager.config_file
        data = json.loads(path.read_text(encoding="utf8"))
        data.pop("native_profile_import_pending")
        path.write_text(json.dumps(data), encoding="utf8")
        existing = ProfileManager(self.root)
        self.assertEqual(existing.import_native_games(self.games, first_launch=True), 0)
        digest = existing.native_profile_hash(self.games[1])
        self.assertEqual(existing.import_native_games(self.games, selected=[digest]), 1)
        with self.assertRaises(ValueError):
            existing.import_native_games(self.games, selected=[digest])
        with self.assertRaises(ValueError):
            existing.import_native_games(self.games, selected=[existing.native_profile_hash(self.games[0])])
        self.assertEqual(existing.missing_native_profiles(self.games), [self.games[2]])

    async def test_dashboard_import_reads_original_and_rechecks_selection(self):
        source = self.root / "original.xml"
        original = ("<Settings><GameProfiles><Profile><Title>Default</Title></Profile>"
                    "<Profile><Title>Example</Title><Path>Example.exe</Path><Mode>3</Mode></Profile>"
                    "</GameProfiles></Settings>")
        source.write_text(original, encoding="utf8")
        server = CompanionWebSocketServer(self.manager, AppState())
        self.addCleanup(server.automation.profile_preparation.stop)
        server.broadcast_full_data_update = AsyncMock()
        socket = AsyncMock()
        server.client_authority[socket] = "dashboard"
        with patch("companion.services.managed_runtime.native_settings_path", return_value=source):
            await server._process_message(socket, json.dumps({"type": "PREVIEW_NATIVE_GAMES"}))
            preview = json.loads(socket.send.call_args.args[0])
            self.assertEqual([p["title"] for p in preview["profiles"]], ["Example"])
            request = json.dumps({"type": "IMPORT_NATIVE_GAMES", "hashes": [preview["profiles"][0]["hash"]]})
            source.write_text(original.replace(">3<", ">4<"), encoding="utf8")
            await server._process_message(socket, request)
            self.assertEqual(json.loads(socket.send.call_args.args[0])["type"], "ERROR")
            self.assertIsNone(self.manager.match_target_profile("Example.exe"))
            source.write_text(original, encoding="utf8")
            await server._process_message(socket, request)
            self.assertEqual(json.loads(socket.send.call_args.args[0])["count"], 1)
            self.assertEqual(source.read_text(encoding="utf8"), original)
            server.broadcast_full_data_update.assert_awaited_once()
