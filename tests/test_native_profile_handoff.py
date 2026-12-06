import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.ls_settings import LosslessSettingsXml


FIXTURE = Path(__file__).parent/'fixtures/lossless_scaling/Settings-3.2.2.xml'


class NativeProfileHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings_path = self.root/'Settings.xml'
        shutil.copy2(FIXTURE, self.settings_path)
        self.settings = LosslessSettingsXml(str(self.settings_path))
        self.manager = ProfileManager(self.root/'config')
        self.manager.config.lossless_scaling_exe_path = str(self.root/'LosslessScaling.exe')
        self.manager.config.lossless_settings_xml_path = str(self.settings_path)
        self.manager.config.lossless_control_configured = True
        self.dynamic = Profile(name='Dynamic Game', target_process='a.exe', lossless_profile_title='Dynamic Game',
            native_scaling_settings={'FrameGeneration': 'LSFG3', 'LSFG3Mode1': 'ADAPTIVE', 'LSFG3Target': '170'})
        self.fixed = Profile(name='Fixed Game', target_process='b.exe', lossless_profile_title='Fixed Game',
            native_scaling_settings={'FrameGeneration': 'LSFG3', 'LSFG3Mode1': 'FIXED', 'LSFG3Multiplier': '2'})
        self.manager.config.profiles = [self.dynamic, self.fixed]
        self.state = AppState()
        self.running = True
        self.events = []
        self.watcher = Mock(lossless_launch_generation=1)
        self.watcher.check_is_lossless_scaling_running.side_effect = lambda: self.running
        self.watcher.stop_lossless_scaling.side_effect = self.stop
        self.watcher.launch_lossless_scaling.side_effect = self.launch
        self.owner = AutomationController(self.manager, self.state, self.watcher,
            lossless_settings=self.settings, hotkey_trigger=Mock(return_value=True),
            overlay_indicator=Mock(), window_manager=Mock())
        self.addCleanup(self.owner.profile_preparation.stop)
        self.owner.resolve_deployment_files = Mock(return_value=[])
        self.owner._runtime_providers = Mock(return_value=[])
        self.owner._desired_gpu_route = Mock(return_value={'lsGpuId': 1, 'lsDisplayId': 0})
        self.owner.capture_reshade_settings = Mock(return_value=False)
        self.owner.addon_configs = Mock()
        self.owner.addon_configs.has_pending.return_value = False
        self.owner.deployment_manager = Mock()
        self.owner.deployment_manager.needs_change.return_value = False
        self.owner.deployment_manager.runtime_packages_need_state.return_value = False
        self.owner.deployment_manager.apply.return_value = {}
        self.owner.asset_store = Mock()
        self.owner._trigger_profile_runtime_actions = Mock()
        original_write = self.settings._write_tree

        def write(*args, **kwargs):
            self.assertFalse(self.running, 'XML must only change with LS stopped')
            self.events.append('write')
            return original_write(*args, **kwargs)
        self.settings._write_tree = Mock(side_effect=write)

    def stop(self):
        self.events.append('stop')
        self.running = False
        return True

    def launch(self, **_):
        self.events.append('launch')
        self.running = True
        self.watcher.lossless_launch_generation += 1
        return True

    def activate(self, profile, **kwargs):
        self.owner.activate_profile(profile, suppress_auto_scale=True, **kwargs)

    def test_dynamic_then_fixed_then_dynamic_preserve_independent_native_entries(self):
        default = self.settings.get_profile()
        for profile, mode in ((self.dynamic, 'ADAPTIVE'), (self.fixed, 'FIXED'), (self.dynamic, 'ADAPTIVE')):
            self.events.clear()
            self.activate(profile)
            native = self.settings.get_profile(profile.name)
            self.assertEqual(native['LSFG3Mode1'], mode)
            self.assertEqual(native['Path'], profile.target_process)
            self.assertEqual(native['AutoScale'], 'false')
            self.assertEqual(self.events, ['stop', 'write', 'launch'])
            self.assertFalse(self.owner._native_profile_change_required(profile))
        self.assertEqual(self.settings.get_profile(), default)
        self.assertEqual(self.settings.get_profile(self.fixed.name)['LSFG3Multiplier'], '2')
        self.assertEqual(self.settings.get_profile(self.fixed.name)['LSFG3Mode1'], 'FIXED')
        self.assertEqual(self.settings.get_profile(self.dynamic.name)['LSFG3Target'], '170')

    def test_same_profile_with_stale_mode_is_repaired_even_without_dll_or_gpu_changes(self):
        self.activate(self.fixed)
        self.running = False
        self.settings.update_profile(self.fixed.name, {'LSFG3Mode1': 'ADAPTIVE'})
        self.running = True
        self.state.current_active_profile = self.fixed
        self.events.clear()
        self.assertTrue(self.owner._live_deployment_stale(self.fixed))
        self.activate(self.fixed)
        self.assertEqual(self.settings.get_profile(self.fixed.name)['LSFG3Mode1'], 'FIXED')
        self.assertEqual(self.events, ['stop', 'write', 'launch'])

    def test_unchanged_warm_profile_does_not_restart_or_rewrite(self):
        self.activate(self.fixed)
        self.events.clear()
        self.activate(self.fixed)
        self.assertEqual(self.events, [])

    def test_active_session_is_not_changed_by_foreground_switches_or_stale_same_profile(self):
        self.state.current_active_profile = self.dynamic
        self.state.is_scaling_active = True
        before = self.settings_path.read_bytes()
        self.activate(self.fixed)
        self.activate(self.dynamic)
        self.assertEqual(self.events, [])
        self.assertEqual(self.settings_path.read_bytes(), before)
        self.assertIs(self.state.current_active_profile, self.dynamic)

    def test_failed_stop_leaves_xml_and_selected_profile_untouched(self):
        before = self.settings_path.read_bytes()
        self.watcher.stop_lossless_scaling.side_effect = lambda: False
        self.activate(self.fixed)
        self.assertEqual(self.settings_path.read_bytes(), before)
        self.watcher.launch_lossless_scaling.assert_not_called()
        self.assertIsNone(self.state.current_active_profile)

    def test_legacy_x2_and_multiplier_only_profiles_clear_adaptive_mode(self):
        for values in ({'LSFG3Mode': 'X2'}, {'FrameGeneration': 'LSFG3', 'LSFG3Multiplier': '2'}):
            self.running = False
            self.settings.upsert_profile('Old Snapshot', {'LSFG3Mode1': 'ADAPTIVE', 'LSFG3Multiplier': '4'})
            self.assertTrue(self.settings.profile_values_change_required('Old Snapshot', values))
            self.settings.update_profile('Old Snapshot', values)
            native = self.settings.get_profile('Old Snapshot')
            self.assertEqual(native['LSFG3Mode1'], 'FIXED')
            self.assertEqual(native['LSFG3Multiplier'], '2')
            self.assertFalse(self.settings.profile_values_change_required('Old Snapshot', values))

    def test_legacy_dynamic_and_explicit_current_mode_are_preserved(self):
        self.running = False
        for values, mode in (({'LSFG3Mode': 'DYNAMIC'}, 'ADAPTIVE'),
                             ({'LSFG3Mode': 'X2', 'LSFG3Mode1': 'ADAPTIVE'}, 'ADAPTIVE')):
            self.settings.upsert_profile('Legacy', values)
            self.assertEqual(self.settings.get_profile('Legacy')['LSFG3Mode1'], mode)

    def test_same_executable_profiles_prioritize_current_choice_without_replacing_default(self):
        self.fixed.target_process = self.dynamic.target_process
        self.activate(self.dynamic)
        self.activate(self.fixed)
        profiles = self.settings.read()['profiles']
        self.assertEqual(profiles[0]['Title'], 'Fixture Default 3.2.2')
        self.assertEqual(profiles[1]['Title'], self.fixed.name)
        self.assertEqual(profiles[1]['Path'], 'a.exe')
        self.assertEqual(profiles[1]['LSFG3Mode1'], 'FIXED')

    def test_all_executable_aliases_are_mapped_and_gpu_route_does_not_create_false_native_changes(self):
        self.fixed.target_executable_path = r'C:\Games\b.exe'
        self.fixed.target_processes = ['B.exe', 'b_dx12.exe']
        self.fixed.native_scaling_settings['PreferredGpuId'] = '0'
        self.fixed.native_scaling_settings['OutputDisplayId'] = '0'
        self.activate(self.fixed)
        native = self.settings.get_profile(self.fixed.name)
        self.assertEqual(native['Path'], r'C:\Games\b.exe;b.exe;b_dx12.exe')
        self.assertEqual(native['PreferredGpuId'], '1')
        self.assertFalse(self.owner._native_profile_change_required(self.fixed))

    def test_missing_title_upsert_does_not_rename_or_overwrite_the_default(self):
        before = self.settings.get_profile()
        self.running = False
        self.settings.upsert_profile('New Game', {'LSFG3Mode1': 'ADAPTIVE'})
        self.assertEqual(self.settings.get_profile(), before)
        profiles = self.settings.read()['profiles']
        self.assertEqual(len(profiles), 3)
        self.assertEqual(profiles[-1]['Title'], 'New Game')

    def test_game_with_old_renamed_default_slot_gets_a_separate_executable_entry(self):
        self.running = False
        self.settings.update_profile('Fixture Default 3.2.2', {'Title': self.dynamic.name})
        original = self.settings.get_profile()
        self.running = True
        self.activate(self.dynamic)
        self.assertNotEqual(self.dynamic.lossless_profile_title, original['Title'])
        self.assertEqual(self.settings.get_profile(), original)
        self.assertEqual(self.settings.get_profile(self.dynamic.lossless_profile_title)['Path'], 'a.exe')
        self.fixed.target_process = 'a.exe'
        self.activate(self.fixed)
        self.assertEqual(self.settings.get_profile(), original)
        self.assertEqual(self.settings.read()['profiles'][1]['LSFG3Mode1'], 'FIXED')

    def test_old_schema_does_not_receive_unsupported_current_fields(self):
        old = ET.fromstring('<Settings><GameProfiles><Profile><Title>Old</Title>'
                            '<LSFG3Mode>X4</LSFG3Mode></Profile></GameProfiles></Settings>')
        self.assertEqual(self.settings._frame_generation_values(old, {'LSFG3Mode': 'X2'}), {'LSFG3Mode': 'X2'})


if __name__ == '__main__':
    unittest.main()
