import os
import tempfile
import unittest
import ctypes
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.models import Profile, RtssLimiterConfig
from companion.services.rtss_manager import RtssProfileManager


class RtssProfileManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "RivaTuner Statistics Server"
        self.root.mkdir()
        (self.root / "RTSS.exe").write_bytes(b"")
        (self.root / "RTSSHooks64.dll").write_bytes(b"")
        (self.root / "Profiles").mkdir()
        self.manager = RtssProfileManager(str(self.root))

    def tearDown(self):
        self.temp_dir.cleanup()

    def profile(self, **values):
        rtss = RtssLimiterConfig(enabled=True, framerate_limit=70, limit_method="nvidia_reflex")
        return Profile(id="game-profile", name="Game", target_process="Game.exe", rtss=rtss, **values)

    def test_detects_configured_install_and_creates_owned_profile(self):
        profile = self.profile()
        path = self.manager.apply_profile(profile)
        text = path.read_text(encoding="utf-8")
        self.assertIn("Managed by Lossless Scaling Helper profile=game-profile", text)
        self.assertIn("Limit=70", text)
        self.assertIn("LimitDenominator=1", text)
        self.assertIn("SyncLimiter=3", text)
        self.assertEqual(self.manager.read_limiter(profile), (70, 3))
        self.assertTrue(profile.rtss.managed_profile_created)
        self.assertEqual(profile.rtss.managed_target_process, "Game.exe")
        self.assertEqual(Path(profile.rtss.managed_install_path), self.root.resolve())

    @unittest.skipUnless(os.name == "nt", "Windows RTSS API")
    def test_new_profile_uses_rtss_defaults_and_refreshes_matching_window(self):
        profile = self.profile()
        profile.target_process = "megabonk.exe"
        api = Mock()
        user32 = Mock()
        user32.FindWindowW.return_value = 0x100000001

        def identify(hwnd, pid):
            pid._obj.value = 77

        user32.GetWindowThreadProcessId.side_effect = identify
        path = self.root / "Profiles" / "megabonk.exe.cfg"
        api.SaveProfile.side_effect = lambda name: path.write_text("[OSD]\nShowOSD=1\n[Framerate]\nLimit=30\n")
        with patch("ctypes.CDLL", return_value=api), patch("ctypes.WinDLL", return_value=user32), \
                patch("psutil.Process") as process, patch.object(self.manager, "detect_install", return_value=self.root):
            process.return_value.exe.return_value = str(self.root / "RTSS.exe")
            self.manager.apply_profile(profile)
            api.LoadProfile.assert_called_once_with(b"")
            api.SaveProfile.assert_called_once_with(b"megabonk.exe")
            api.UpdateProfiles.assert_called_once()
            user32.PostMessageW.assert_called_once_with(0x100000001, 0x8000 + 100, 0, 0)
            self.assertIn("ShowOSD=1", path.read_text())
            self.assertEqual(self.manager.read_limiter(profile), (70, 3))
            self.manager.apply_profile(profile, profile, framerate_limit=68)
            api.SaveProfile.assert_called_once()
            self.manager.remove_profile(profile)
            self.assertFalse(path.exists())

    def test_process_lists_are_valid_rtss_targets(self):
        profile = self.profile()
        profile.target_process = None
        profile.target_processes = ["megabonk.exe"]
        self.assertEqual(self.manager._target_process(profile), "megabonk.exe")

    def test_game_reflex_round_trips_and_preserves_rollback_values(self):
        config = RtssLimiterConfig.model_validate({
            "enabled": True, "limit_method": "nvidia_reflex",
            "original_values": {"SyncLimiter": 3},
        })
        self.assertEqual(RtssLimiterConfig().limit_method, "async")
        self.assertEqual(config.original_values["SyncLimiter"], 3)
        self.assertEqual(RtssLimiterConfig.model_validate(config.model_dump()).limit_method, "nvidia_reflex")

    def test_owned_profile_is_deleted(self):
        profile = self.profile()
        path = self.manager.apply_profile(profile)
        self.assertTrue(self.manager.remove_profile(profile))
        self.assertFalse(path.exists())

    def test_preexisting_profile_is_restored_without_losing_other_settings(self):
        path = self.root / "Profiles" / "Game.exe.cfg"
        path.write_text(
            "[Framerate]\nLimit=45\nSyncLimiter=1\n[OSD]\nShowOSD=1\n",
            encoding="utf-8",
        )
        profile = self.profile()
        self.manager.apply_profile(profile)
        self.manager.remove_profile(profile)
        text = path.read_text(encoding="utf-8")
        self.assertIn("Limit=45", text)
        self.assertIn("SyncLimiter=1", text)
        self.assertNotIn("LimitDenominator=", text)
        self.assertIn("ShowOSD=1", text)

    def test_rejects_a_path_as_process_name(self):
        profile = self.profile()
        profile.target_process = r"C:\Games\Game.exe"
        with self.assertRaisesRegex(ValueError, "executable filename"):
            self.manager.apply_profile(profile)

    def test_replaced_owned_profile_is_left_unchanged(self):
        profile = self.profile()
        path = self.manager.apply_profile(profile)
        replacement = "[Framerate]\nLimit=99\n"
        path.write_text(replacement, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "replaced externally"):
            self.manager.remove_profile(profile)
        self.assertEqual(path.read_text(encoding="utf-8"), replacement)

    def test_benchmark_detection_is_high_and_only_changes_the_named_profile(self):
        profile = self.profile()
        path = self.root / 'Profiles' / 'Game.exe.cfg'
        global_path = self.root / 'Profiles' / 'Global'
        original = b'[Hooking]\r\nEnableHooking=0\r\n; original bytes\r\n'
        path.write_bytes(original)
        global_path.write_bytes(original)
        api = Mock()
        value = [0]

        def set_property(name, pointer, size):
            self.assertEqual(name, b'AppDetectionLevel')
            self.assertEqual(size, 4)
            value[0] = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32)).contents.value
            return True

        def get_property(name, pointer, size):
            self.assertEqual(name, b'AppDetectionLevel')
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32)).contents.value = value[0]
            return True

        def save(name):
            self.assertEqual(name, b'Game.exe')
            path.write_text('; fixture saved detection profile\n')

        api.SetProfileProperty.side_effect = set_property
        api.GetProfileProperty.side_effect = get_property
        api.SaveProfile.side_effect = save
        with patch('companion.services.rtss_manager.ctypes.CDLL', return_value=api), \
                patch.object(self.manager, '_notify_rtss'):
            with self.manager.temporary_detection_level(profile) as evidence:
                self.assertEqual(evidence, {'process': 'Game.exe', 'level': 3})
                self.assertEqual(value[0], 3)
                self.assertNotEqual(path.read_bytes(), original)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(global_path.read_bytes(), original)
            self.assertEqual([call.args for call in api.LoadProfile.call_args_list],
                             [(b'Game.exe',), (b'Game.exe',)])

    def test_temporary_detection_restores_existing_or_missing_profile_on_failure(self):
        path = self.root / 'Profiles' / 'Game.exe.cfg'
        for original in (None, b'[Framerate]\r\nLimit=72\r\n'):
            for stage in ('setup', 'benchmark'):
                with self.subTest(original=original, stage=stage):
                    path.unlink(missing_ok=True)
                    if original is not None:
                        path.write_bytes(original)

                    def set_detection(*_):
                        path.write_text('; fixture detection override\n')
                        if stage == 'setup':
                            raise RuntimeError('setup failed')

                    with patch.object(self.manager, '_set_detection_level', side_effect=set_detection), \
                            patch.object(self.manager, '_notify_rtss'):
                        with self.assertRaises(RuntimeError):
                            with self.manager.temporary_detection_level(self.profile()):
                                raise RuntimeError('benchmark failed')
                    self.assertEqual(path.read_bytes() if path.exists() else None, original)

    def test_detection_readback_must_verify(self):
        api = Mock()
        # A successful API call that still reads None/0 must fail verification.
        with patch('companion.services.rtss_manager.ctypes.CDLL', return_value=api):
            with self.assertRaisesRegex(RuntimeError, 'did not verify'):
                self.manager._set_detection_level(self.root, 'Game.exe', 3)


if __name__ == "__main__":
    unittest.main()
