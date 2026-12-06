import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from companion.core.models import HotkeyConfig
from companion.services.ls_settings import LosslessSettingsXml


FIXTURE = Path(__file__).parent / "fixtures" / "lossless_scaling" / "Settings.xml"


class LosslessSettingsXmlTests(unittest.TestCase):
    def test_runtime_route_updates_named_and_fallback_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'Settings.xml'
            shutil.copy2(FIXTURE, target)
            settings = LosslessSettingsXml(str(target))
            original = target.read_bytes()
            settings.upsert_profile('COD', {'Path': 'cod.exe', 'CaptureApi': 'DXGI', 'DrawFps': True}, sync_fallback=True)
            before = ET.parse(target).getroot().findtext('GpuPreferenceChangeCount') or '0'
            self.assertTrue(settings.gpu_route_changes_required('COD', 6, 2, include_fallback=True))
            self.assertTrue(settings.update_gpu_route('COD', 6, 2, include_fallback=True))
            self.assertFalse(settings.gpu_route_changes_required('COD', 6, 2, include_fallback=True))
            self.assertFalse(settings.update_gpu_route('COD', 6, 2, include_fallback=True))
            self.assertEqual(ET.parse(target).getroot().findtext('GpuPreferenceChangeCount'), str(int(before) + 1))
            for profile in (settings.get_profile(), settings.get_profile('COD')):
                self.assertEqual((profile['PreferredGpuId'], profile['OutputDisplayId']), ('6', '2'))
                self.assertEqual((profile['CaptureApi'], profile['DrawFps']), ('DXGI', 'true'))
            self.assertEqual(target.with_suffix('.xml.bak').read_bytes(), original)

    def test_runtime_fallback_keeps_identity_and_unrelated_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'Settings.xml'
            shutil.copy2(FIXTURE, target)
            settings = LosslessSettingsXml(str(target))
            settings.update_profile('Fixture Default', {'Path': 'old.exe', 'FutureField': 7})
            values = {'Path': 'cod.exe', 'CaptureApi': 'DXGI', 'HdrSupport': False}
            settings.upsert_profile('COD', values)
            self.assertTrue(settings.profile_values_change_required('COD', values, sync_fallback=True))
            settings.upsert_profile('COD', values, sync_fallback=True)
            self.assertFalse(settings.profile_values_change_required('COD', values, sync_fallback=True))
            fallback = settings.get_profile()
            self.assertEqual((fallback['Title'], fallback['Path'], fallback['FutureField']), ('Fixture Default', None, '7'))
            self.assertEqual((fallback['CaptureApi'], fallback['HdrSupport']), ('DXGI', 'false'))

    def test_punctuation_scaling_shortcuts_round_trip_through_native_key_names(self):
        for key, native_key in (("=", "OemPlus"), ("-", "OemMinus"), (",", "OemComma")):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "Settings.xml"
                shutil.copy2(FIXTURE, target)
                settings = LosslessSettingsXml(str(target))
                desired = HotkeyConfig(modifiers=["ctrl", "shift"], key=key)
                self.assertTrue(settings.update_control_settings(hotkey=desired)["hotkey"])
                self.assertEqual(ET.parse(target).getroot().findtext("Hotkey"), native_key)
                self.assertEqual(settings.read_hotkey(), desired)
                self.assertFalse(settings.control_changes_required(hotkey=desired)["hotkey"])

    def test_updates_gpu_route_for_only_the_named_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "Settings.xml"
            settings_path.write_text(
                "<Settings><GpuPreferenceChangeCount>2</GpuPreferenceChangeCount>"
                "<GameProfiles>"
                "<Profile><Title>First</Title><PreferredGpuId>0</PreferredGpuId><OutputDisplayId>0</OutputDisplayId></Profile>"
                "<Profile><Title>Second</Title><PreferredGpuId>0</PreferredGpuId><OutputDisplayId>0</OutputDisplayId></Profile>"
                "</GameProfiles></Settings>",
                encoding="utf-8",
            )
            settings = LosslessSettingsXml(str(settings_path))

            self.assertTrue(settings.gpu_route_changes_required("Second", 2, 3))
            self.assertTrue(settings.update_gpu_route("Second", 2, 3))
            self.assertFalse(settings.gpu_route_changes_required("Second", 2, 3))
            root = ET.parse(settings_path).getroot()
            profiles = root.findall("./GameProfiles/Profile")
            self.assertEqual(profiles[0].findtext("PreferredGpuId"), "0")
            self.assertEqual(profiles[1].findtext("PreferredGpuId"), "2")
            self.assertEqual(profiles[1].findtext("OutputDisplayId"), "3")
            self.assertEqual(root.findtext("GpuPreferenceChangeCount"), "3")
    def test_initialization_backup_is_an_untouched_byte_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            original = target.read_bytes()
            manager = LosslessSettingsXml(str(target))

            backup = manager.ensure_initial_backup()

            self.assertEqual(backup, target.with_suffix(".xml.bak"))
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(target.read_bytes(), original)

    def test_invalid_settings_are_not_accepted_as_initial_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            target.write_text("<invalid", encoding="utf-8")
            manager = LosslessSettingsXml(str(target))

            self.assertIsNone(manager.ensure_initial_backup())
            self.assertFalse(target.with_suffix(".xml.bak").exists())

    def test_restore_initial_backup_is_atomic_and_retains_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))
            original = target.read_bytes()
            backup = manager.ensure_initial_backup()
            target.write_text("<Settings><Hotkey>F12</Hotkey></Settings>", encoding="utf-8")

            self.assertTrue(manager.restore_initial_backup())

            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(backup.read_bytes(), original)

    def test_reads_public_fixture(self):
        settings = LosslessSettingsXml(str(FIXTURE)).read()
        self.assertTrue(settings["exists"])
        self.assertEqual(settings["hotkey"], "S")
        self.assertEqual(settings["profiles"][0]["CaptureApi"], "WGC")
        self.assertEqual(settings["profiles"][0]["LSFG3Multiplier"], "2")

    def test_atomic_update_preserves_unknown_fields_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))
            self.assertTrue(manager.update_profile("Fixture Default", {"CaptureApi": "DXGI", "FutureField": 7}))
            profile = manager.get_profile("Fixture Default")
            self.assertEqual(profile["CaptureApi"], "DXGI")
            self.assertEqual(profile["FutureField"], "7")
            self.assertEqual(profile["LSFG3Multiplier"], "2")
            self.assertTrue(target.with_suffix(".xml.bak").exists())

    def test_detects_profile_value_changes_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))
            original = target.read_bytes()

            self.assertTrue(manager.profile_values_change_required(
                "Fixture Default", {"HdrSupport": False}
            ))
            self.assertFalse(manager.profile_values_change_required(
                "Fixture Default", {"HdrSupport": True}
            ))
            self.assertEqual(target.read_bytes(), original)

    def test_upsert_profile_clones_template_under_profile_name(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))

            self.assertTrue(manager.upsert_profile(
                "My Game",
                {"CaptureApi": "DXGI", "MaxFrameLatency": 1},
                template_title="Fixture Default",
            ))

            created = manager.get_profile("My Game")
            self.assertEqual(created["Title"], "My Game")
            self.assertEqual(created["CaptureApi"], "DXGI")
            self.assertEqual(created["MaxFrameLatency"], "1")
            self.assertEqual(created["LSFG3Multiplier"], "2")
            self.assertIsNotNone(manager.get_profile("Fixture Default"))

    def test_disables_native_auto_scale_for_every_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))
            self.assertTrue(manager.update_profile("Fixture Default", {"AutoScale": True}))
            self.assertTrue(manager.native_auto_scale_enabled())

            self.assertTrue(manager.disable_native_auto_scale())

            self.assertFalse(manager.native_auto_scale_enabled())
            self.assertEqual(manager.get_profile("Fixture Default")["AutoScale"], "false")

    def test_hotkey_sync_is_canonical_and_coalesced_with_auto_scale(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "Settings.xml"
            shutil.copy2(FIXTURE, target)
            manager = LosslessSettingsXml(str(target))
            desired = HotkeyConfig(modifiers=["shift", "control"], key="f10")

            changes = manager.update_control_settings(
                hotkey=desired,
                disable_auto_scale=True,
            )

            self.assertEqual(changes, {"hotkey": True, "auto_scale": False})
            self.assertEqual(manager.read_hotkey().key, "f10")
            self.assertEqual(manager.read_hotkey().modifiers, ["ctrl", "shift"])


class ResolveLiveTitleTests(unittest.TestCase):
    def test_exact_and_casefold_matches_win(self):
        snapshot = {"profiles": [
            {"Title": "New Game"}, {"Title": "Other"}]}
        self.assertEqual(
            LosslessSettingsXml.resolve_live_title(snapshot, "New Game"),
            "New Game")
        self.assertEqual(
            LosslessSettingsXml.resolve_live_title(snapshot, "new game"),
            "New Game")
        self.assertIsNone(
            LosslessSettingsXml.resolve_live_title(snapshot, "Missing"))

    def test_lone_profile_survives_ls_rename(self):
        # LS rewrites "New Game" as "Default" on save; the companion's
        # saved title must still resolve instead of erroring.
        snapshot = {"profiles": [{"Title": "Default"}]}
        self.assertEqual(
            LosslessSettingsXml.resolve_live_title(snapshot, "New Game"),
            "Default")

    def test_update_gpu_indexes_uses_live_title(self):
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "Settings.xml"
            settings_path.write_text(
                "<Settings><GameProfiles>"
                "<Profile><Title>Default</Title><PreferredGpuId>2</PreferredGpuId>"
                "<OutputDisplayId>2</OutputDisplayId></Profile>"
                "</GameProfiles></Settings>",
                encoding="utf-8",
            )
            settings = LosslessSettingsXml(str(settings_path))
            settings.update_gpu_indexes({"New Game": 1})
            root = ET.parse(settings_path).getroot()
            self.assertEqual(
                root.find("./GameProfiles/Profile/PreferredGpuId").text, "1")


if __name__ == "__main__":
    unittest.main()
