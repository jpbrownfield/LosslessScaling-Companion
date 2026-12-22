"""Exercise real stopped-host handoffs without launching an LS process."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.asset_store import AssetStore
from companion.services.automation import AutomationController
from companion.services.deployment_manager import DeploymentManager
from companion.services.ls_settings import LosslessSettingsXml
from companion.services.managed_runtime import BOOTSTRAP_FILES, ManagedRuntime
from companion.services.storage_cleanup import StorageCleanup


class RuntimeVariantTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        for name in ("LosslessScaling.exe", "Lossless.dll", "LosslessScaling.dll"):
            (self.source / name).write_bytes(name.encode())
        (self.source / "LosslessScaling.runtimeconfig.json").write_text('{"runtimeOptions": {}}')
        self.bootstrap = self.root / "bootstrap"
        self.bootstrap.mkdir()
        for name in BOOTSTRAP_FILES:
            (self.bootstrap / name).write_bytes(name.encode())
        self.manager = ProfileManager(self.root / "config")
        self.store = AssetStore(self.root / "assets")
        self.runtime = ManagedRuntime(self.manager.config_dir)
        self.cfg = self.manager.config
        self.cfg.lossless_source_exe_path = str(self.source / "LosslessScaling.exe")
        self.initial = self.runtime.prepare(Path(self.cfg.lossless_source_exe_path), self.store,
                                            fresh_settings=True, bootstrap=self.bootstrap)
        self.runtime.bind(self.manager, self.initial, self.store)
        self.runtime.settings.write_text("<Settings><GameProfiles><Profile><Title>Default</Title>"
                                         "</Profile></GameProfiles></Settings>")
        self.cfg.profiles = [Profile(id=name, name=name, target_process=name + ".exe",
                                     native_scaling_settings={"LSFG3Multiplier": str(n + 2)})
                             for n, name in enumerate(["first", "second", "third", "fourth"])]
        self.owner = AutomationController(self.manager, AppState(), asset_store=self.store,
                                         lossless_settings=LosslessSettingsXml(str(self.runtime.settings)))
        self.addCleanup(self.owner.profile_preparation.stop)
        self.owner.capture_overlay_settings = Mock(return_value=False)
        self.owner.runtime_reset_callback = Mock()
        self.binary = self.root / "shared.dll"
        self.binary.write_bytes(b"shared")
        self.addon = dict(relative_path="addons/shared.dll", source_path=str(self.binary), role="support_file")
        self.extra = dict(relative_path="addons/extra.dll", source_path=str(self.binary), role="custom_dll")
        check = patch("companion.services.adapter_report.configured_process", return_value=None)
        check.start()
        self.addCleanup(check.stop)

    def activate(self, index, files):
        profile = self.cfg.profiles[index]
        config = self.root / (profile.id + ".json")
        config.write_text(json.dumps({"selected": profile.id}))
        files = [*files, dict(relative_path="addons/config.json", source_path=str(config),
                              role="addon_manager_config", source_package="generated/" + profile.id)]
        self.owner._apply_profile_transition(self.owner.state.current_active_profile, profile, False, files,
                                             park_runtime=False, trigger_runtime_actions=False,
                                             target_pid=None, target_hwnd=None, suppress_auto_scale=True)
        exe = Path(self.cfg.lossless_scaling_exe_path)
        self.assertEqual((exe.parent / "addons/config.json").read_bytes(), config.read_bytes())
        self.assertEqual(self.owner.lossless_settings.get_profile()["LSFG3Multiplier"], str(index + 2))
        return exe

    def test_overlay_edits_follow_deployed_profile_through_idle_focus_and_shutdown(self):
        self.cfg.addon_manager_enabled = True
        first, second = self.cfg.profiles[:2]
        host = self.activate(0, [self.addon])
        del self.owner.capture_overlay_settings
        self.owner.state.current_active_profile = second
        live = host.parent / "addons/config.json"

        def change(value):
            live.write_text(json.dumps({"global": {}, "addons": {"FutureAddon": {"gain": value}}}))

        change(12)
        self.assertTrue(self.owner.capture_overlay_settings())
        self.assertFalse(self.owner.capture_overlay_settings())
        self.assertEqual(first.addon_config["addons"]["FutureAddon"]["gain"], 12)
        self.assertFalse(second.addon_config)
        self.assertIs(self.owner.state.current_active_profile, second)
        for partial in ('{"addons":', '{"global":{}}', '{"addons":{"FutureAddon":123}}'):
            live.write_text(partial)
            self.assertFalse(self.owner.capture_overlay_settings())
            self.assertEqual(first.addon_config["addons"]["FutureAddon"]["gain"], 12)

        change(345)
        self.owner.shutdown()
        restored = ProfileManager(self.manager.config_dir)
        self.assertEqual(restored.get_profile_by_id(first.id).addon_config["addons"]["FutureAddon"]["gain"], 345)
        self.assertFalse(restored.get_profile_by_id(second.id).addon_config)

    def test_overlay_keeps_saving_while_native_reload_pending_but_protects_dashboard_edits(self):
        self.cfg.addon_manager_enabled = True
        first = self.cfg.profiles[0]
        host = self.activate(0, [self.addon])
        del self.owner.capture_overlay_settings
        self.owner.state.current_active_profile = first
        self.owner.state.is_scaling_active = True
        live = host.parent / "addons/config.json"
        live.write_text('{"addons":{"FutureAddon":{"gain":1}}}')
        with patch.object(self.owner, "_queue_profile_restart") as restart:
            self.assertTrue(self.owner.capture_active_addon_config())
            restart.assert_called_once()
            live.write_text('{"addons":{"FutureAddon":{"gain":22}}}')
            self.assertTrue(self.owner.capture_overlay_settings())
            restart.assert_called_once()
        self.owner.addon_configs.mark_edited(first)
        live.write_text('{"addons":{"FutureAddon":{"gain":333}}}')
        self.assertFalse(self.owner.capture_overlay_settings())
        self.assertEqual(first.addon_config["addons"]["FutureAddon"]["gain"], 22)

    def test_settings_reuse_dll_and_switch_back_keeps_warm_installations_until_unreferenced(self):
        first = self.activate(0, [self.addon])
        self.assertEqual(first, self.initial)
        with patch.object(DeploymentManager, "_atomic_copy", wraps=DeploymentManager._atomic_copy) as copy:
            self.assertEqual(self.activate(1, [self.addon]), first)
            self.assertEqual([call.args[1].name for call in copy.call_args_list], ["config.json"])
        second = self.activate(2, [self.addon, self.extra])
        third = self.activate(3, [self.extra])
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(self.activate(0, [self.addon]), first)
        self.assertEqual(self.owner.runtime_reset_callback.call_count, 3)
        self.assertTrue((second.parent / "addons/extra.dll").exists())
        self.assertFalse((first.parent / "addons/extra.dll").exists())
        self.assertFalse((self.source / "addons").exists())
        with patch.object(StorageCleanup, "_running_runtimes", return_value=set()):
            StorageCleanup(self.manager, self.store).trim_profile_backups()
            self.assertTrue(all(path.exists() for path in [first, second, third]))
            self.cfg.profiles.pop(2)
            StorageCleanup(self.manager, self.store).trim_profile_backups()
            self.assertFalse(second.exists())
            self.assertTrue(third.exists())
        self.assertEqual(ProfileManager(self.manager.config_dir).config.lossless_scaling_exe_path, str(first))

    def test_reverted_folder_still_requires_a_handoff_to_vanilla(self):
        first = self.activate(0, [self.addon])
        deployment = self.owner.deployment_manager
        deployment.apply(profile_id=None, lossless_scaling_exe=str(first), files=[])
        self.assertTrue(deployment.needs_change(None, [], lossless_scaling_exe=str(first)))
        self.assertNotEqual(first, self.activate(1, []))

    def test_failure_does_not_publish_incomplete_installation(self):
        first = self.activate(0, [self.addon])
        original_xml = self.runtime.settings.read_bytes()
        with patch.object(DeploymentManager, "_atomic_copy", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                self.activate(1, [self.extra])
        self.assertEqual(self.cfg.lossless_scaling_exe_path, str(first))
        self.assertEqual(self.runtime.settings.read_bytes(), original_xml)
        self.owner.runtime_reset_callback.assert_not_called()
        self.assertTrue((first.parent / "addons/shared.dll").exists())

    def test_shared_upgrades_and_different_preset_names_do_not_multiply_clones(self):
        def plan(version, name):
            return [
                dict(self.addon, source_package="ls-addon-manager/" + version),
                dict(self.extra, source_package="reshade/" + version),
                dict(self.extra, role="reshade_preset", relative_path=name + ".ini"),
                dict(self.extra, role="shader_bundle", relative_path=name + "/packages/shader.fx"),
            ]
        first = self.activate(0, plan("1", "old"))
        self.assertEqual(self.activate(1, plan("2", "new")), first)
        self.assertTrue((first.parent / "new.ini").exists())
        self.assertFalse((first.parent / "old.ini").exists())
