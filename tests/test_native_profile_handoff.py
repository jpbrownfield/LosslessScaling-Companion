import shutil
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.automation import AutomationController
from companion.services.gpu_router import GpuRouter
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
        self.default = self.manager.ensure_lossless_default_profile(self.settings.get_profile())
        self.default_values = dict(self.default.native_scaling_settings)
        self.manager.config.profiles = [self.default, self.dynamic, self.fixed]
        self.manager.save_config()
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

    def assert_fallback_matches(self, profile):
        fallback = self.settings.get_profile()
        native = self.settings.get_profile(profile.lossless_profile_title)
        self.assertFalse(fallback.get('Path'))
        for key, value in native.items():
            if key not in {'Title', 'Path'}:
                self.assertEqual(fallback.get(key), value, key)
        self.assertEqual(self.default.native_scaling_settings, self.default_values)

    def test_dynamic_then_fixed_then_dynamic_preserve_independent_native_entries(self):
        for profile, mode in ((self.dynamic, 'ADAPTIVE'), (self.fixed, 'FIXED'), (self.dynamic, 'ADAPTIVE')):
            self.events.clear()
            self.activate(profile)
            native = self.settings.get_profile(profile.name)
            self.assertEqual(native['LSFG3Mode1'], mode)
            self.assertEqual(native['Path'], profile.target_process)
            self.assertEqual(native['AutoScale'], 'false')
            self.assertEqual(self.events, ['stop', 'write', 'launch'])
            self.assertFalse(self.owner._native_profile_change_required(profile))
            self.assert_fallback_matches(profile)
        self.assertEqual(self.settings.get_profile(self.fixed.name)['LSFG3Multiplier'], '2')
        self.assertEqual(self.settings.get_profile(self.fixed.name)['LSFG3Mode1'], 'FIXED')
        self.assertEqual(self.settings.get_profile(self.dynamic.name)['LSFG3Target'], '170')

    def test_lsfg4_uses_shared_fields_across_mode_and_version_changes(self):
        for profile in (self.dynamic, self.fixed):
            profile.native_scaling_settings['FrameGeneration'] = 'LSFG4'
            self.activate(profile)
            native = self.settings.get_profile(profile.name)
            for key, value in profile.native_scaling_settings.items():
                self.assertEqual(native[key], value, key)
            self.assertFalse(any(key.startswith('LSFG4') for key in native))
            self.assert_fallback_matches(profile)
        self.fixed.native_scaling_settings['FrameGeneration'] = 'LSFG3'
        self.activate(self.fixed)
        self.assertEqual(self.settings.get_profile()['FrameGeneration'], 'LSFG3')
        self.assertEqual(self.settings.get_profile(self.dynamic.name)['FrameGeneration'], 'LSFG4')

    def test_lsfg4_without_mode_does_not_inherit_adaptive(self):
        self.running = False
        self.settings.upsert_profile('Game', {'LSFG3Mode1': 'ADAPTIVE'})
        self.settings.upsert_profile('Game', {'FrameGeneration': 'LSFG4'})
        self.assertEqual(self.settings.get_profile('Game')['LSFG3Mode1'], 'FIXED')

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

    def launch_with_native_sort(self, **kwargs):
        result = self.launch(**kwargs)
        # LS startup keeps the fallback first, sorts the remaining profiles by
        # Title, then saves Settings.xml before accepting a scaling request.
        tree = ET.parse(self.settings_path)
        node = tree.getroot().find('GameProfiles')
        profiles = list(node)
        node[:] = profiles[:1] + sorted(profiles[1:], key=lambda p: p.findtext('Title').casefold())
        tree.write(self.settings_path, encoding='utf-8', xml_declaration=True)
        return result

    def test_native_startup_sort_does_not_make_a_successful_refresh_stale(self):
        self.activate(self.dynamic)
        self.watcher.launch_lossless_scaling.side_effect = self.launch_with_native_sort
        self.assertTrue(self.owner.activate_profile(self.fixed, force=True, for_scaling=True,
                                                   suppress_auto_scale=True))
        profiles = self.settings.read()['profiles']
        self.assertGreater(next(i for i, p in enumerate(profiles) if p['Title'] == self.fixed.name), 1)
        self.assertFalse(self.owner._live_deployment_stale(self.fixed))
        self.events.clear()
        self.activate(self.fixed)
        self.assertEqual(self.events, [])
        self.owner._wait_for_ls_ready = Mock(return_value=True)
        self.owner._confirm_scaling_state = Mock(return_value=True)
        self.owner._verify_gpu_after_scaling = Mock(return_value='confirmed')
        self.assertTrue(self.owner.set_scaling(True, self.fixed, reason='override_hotkey',
                                              target_pid=42, target_hwnd=82))
        self.owner.hotkey_trigger.assert_called_once()
        self.assertEqual(self.state.scaling_control_status['state'], 'confirmed')
        self.assertEqual(self.events, [])

    def test_overlapping_game_rules_keep_current_choice_after_native_startup_sort(self):
        self.fixed.target_process = self.dynamic.target_process
        self.watcher.launch_lossless_scaling.side_effect = self.launch_with_native_sort
        for profile in (self.dynamic, self.fixed, self.dynamic):
            self.activate(profile)
            matches = [p for p in self.settings.read()['profiles'] if p.get('Path') == 'a.exe']
            self.assertEqual([p['Title'] for p in matches], [profile.lossless_profile_title])
            self.assertFalse(self.owner._live_deployment_stale(profile))
            self.assert_fallback_matches(profile)

    def test_prioritizing_a_native_rule_preserves_unrelated_paths_and_settings(self):
        self.running = False
        self.settings.upsert_profile('Earlier', {'Path': r'C:\Games\a.exe;other.exe', 'DrawFps': True})
        self.settings.upsert_profile('Selected', {'Path': 'a.exe'}, prioritize=True)
        earlier = self.settings.get_profile('Earlier')
        self.assertEqual(earlier['Path'], 'other.exe')
        self.assertEqual(earlier['DrawFps'], 'true')

    def test_distinct_full_paths_do_not_compete_but_wildcard_native_rules_do(self):
        self.running = False
        self.settings.upsert_profile('Other installation', {'Path': r'D:\Other\a.exe'})
        self.settings.upsert_profile('Wildcard', {'Path': '*.exe;unrelated.dll'})
        values = {'Path': r'C:\Games\a.exe'}
        self.settings.upsert_profile('Selected', values, prioritize=True)
        self.assertEqual(self.settings.get_profile('Other installation')['Path'], r'D:\Other\a.exe')
        self.assertEqual(self.settings.get_profile('Wildcard')['Path'], 'unrelated.dll')
        self.assertFalse(self.settings.profile_values_change_required('Selected', values, prioritize=True))

    def test_native_wildcards_can_match_directory_text_without_matching_filename(self):
        self.running = False
        self.settings.upsert_profile('Wildcard', {'Path': '*games*.exe;unrelated.dll'})
        self.settings.upsert_profile('Selected', {'Path': r'C:\Games\a.exe'}, prioritize=True)
        self.assertEqual(self.settings.get_profile('Wildcard')['Path'], 'unrelated.dll')

    def test_cod_settings_work_when_native_executable_lookup_falls_back(self):
        self.fixed.target_process = 'COD.EXE'
        self.fixed.native_scaling_settings.update({'DrawFps': 'true', 'CaptureApi': 'DXGI'})
        self.dynamic.native_scaling_settings.update({'DrawFps': 'false', 'CaptureApi': 'WGC'})
        self.owner._desired_gpu_route.return_value = {'lsGpuId': 6, 'lsDisplayId': 2}
        for profile, mode, fps, capture in (
                (self.dynamic, 'ADAPTIVE', 'false', 'WGC'),
                (self.fixed, 'FIXED', 'true', 'DXGI'),
                (self.dynamic, 'ADAPTIVE', 'false', 'WGC'),
                (self.fixed, 'FIXED', 'true', 'DXGI')):
            self.activate(profile)
            # LS uses the selected first profile when Process.MainModule fails.
            fallback = self.settings.read()['profiles'][0]
            self.assertEqual(fallback['LSFG3Mode1'], mode)
            self.assertEqual(fallback['DrawFps'], fps)
            self.assertEqual(fallback['CaptureApi'], capture)
            self.assertEqual((fallback['PreferredGpuId'], fallback['OutputDisplayId']), ('6', '2'))
        self.assertEqual(fallback['LSFG3Multiplier'], '2')
        self.assertEqual(self.settings.get_profile(self.fixed.name)['Path'], 'COD.EXE')

    def test_stale_fallback_for_warm_profile_is_repaired(self):
        self.activate(self.fixed)
        self.running = False
        self.settings.update_profile(self.default.lossless_profile_title, {'LSFG3Mode1': 'ADAPTIVE'})
        self.running = True
        self.events.clear()
        self.assertTrue(self.owner._live_deployment_stale(self.fixed))
        self.activate(self.fixed)
        self.assertEqual(self.settings.get_profile()['LSFG3Mode1'], 'FIXED')
        self.assertEqual(self.events, ['stop', 'write', 'launch'])

    def test_runtime_fallback_cannot_overwrite_saved_game_default_after_restart(self):
        original = self.settings_path.read_bytes()
        self.fixed.native_scaling_settings.update({'DrawFps': 'true', 'CaptureApi': 'DXGI'})
        self.activate(self.fixed)
        reloaded = ProfileManager(self.manager.config_dir)
        default = reloaded.ensure_lossless_default_profile(self.settings.get_profile())
        self.assertEqual(default.native_scaling_settings, self.default_values)
        self.activate(self.default)
        for key, value in self.default_values.items():
            if key not in {'PreferredGpuId', 'OutputDisplayId'}:
                self.assertEqual(self.settings.get_profile()[key], value, key)
        self.assertEqual(self.settings_path.with_suffix('.xml.bak').read_bytes(), original)

    def test_new_native_profile_gets_destination_route_during_restart_cooldown(self):
        self.owner._last_gpu_route_relaunch_at = time.monotonic()
        self.owner._desired_gpu_route.return_value = {'lsGpuId': 6, 'lsDisplayId': 2}

        self.activate(self.fixed)

        native = self.settings.get_profile(self.fixed.lossless_profile_title)
        self.assertEqual((native['PreferredGpuId'], native['OutputDisplayId']), ('6', '2'))
        self.assert_fallback_matches(self.fixed)
        self.assertEqual(self.events, ['stop', 'write', 'write', 'launch'])
        self.assertEqual(self.state.current_gpu_route_key, '6:2:')

    def test_existing_native_settings_restart_also_applies_destination_route(self):
        self.activate(self.fixed)
        self.fixed.native_scaling_settings['LSFG3Multiplier'] = '3'
        self.owner._desired_gpu_route.return_value = {'lsGpuId': 6, 'lsDisplayId': 2}
        self.events.clear()

        self.activate(self.fixed)

        native = self.settings.get_profile(self.fixed.lossless_profile_title)
        self.assertEqual(native['LSFG3Multiplier'], '3')
        self.assertEqual((native['PreferredGpuId'], native['OutputDisplayId']), ('6', '2'))
        self.assertEqual(self.events, ['stop', 'write', 'write', 'launch'])

    def test_calibrated_route_survives_native_handoff_between_two_gpu_monitors(self):
        gpu_3090, gpu_5050 = r'PCI\VEN_10DE&DEV_2203', r'PCI\VEN_10DE&DEV_2D83'
        display_3090, display_5050 = r'\\.\DISPLAY1', r'\\.\DISPLAY2'
        destination = [display_3090]
        self.owner.gpu_router = GpuRouter(
            lambda: [
                {'deviceName': display_3090, 'name': 'RTX 3090 Ti', 'deviceId': gpu_3090, 'primary': True},
                {'deviceName': display_5050, 'name': 'RTX 5050', 'deviceId': gpu_5050, 'primary': False},
            ], lambda hwnd: destination[0],
            ls_gpu_id_map={gpu_3090: 1, gpu_5050: 6},
            ls_display_id_map={display_3090: 3, display_5050: 2},
        )
        self.manager.config.auto_route_gpu_to_display = True
        self.owner._streaming_gpu_route = Mock(return_value=None)
        self.owner._desired_gpu_route = AutomationController._desired_gpu_route.__get__(self.owner)

        self.activate(self.dynamic, target_hwnd=84)
        destination[0] = display_5050
        self.activate(self.fixed, target_hwnd=85)
        destination[0] = display_3090
        self.activate(self.dynamic, target_hwnd=84, for_scaling=True)

        for profile, expected in ((self.dynamic, ('1', '3')), (self.fixed, ('6', '2'))):
            native = self.settings.get_profile(profile.lossless_profile_title)
            self.assertEqual((native['PreferredGpuId'], native['OutputDisplayId']), expected)

    def test_explicit_scaling_applies_route_even_when_native_settings_already_match(self):
        self.activate(self.fixed)
        self.owner._desired_gpu_route.return_value = {'lsGpuId': 6, 'lsDisplayId': 2}
        self.events.clear()

        # A warmed profile can reach either activation branch, depending on
        # whether the preparation receipt is still current.
        self.activate(self.fixed, for_scaling=True)
        native = self.settings.get_profile(self.fixed.lossless_profile_title)
        self.assertEqual((native['PreferredGpuId'], native['OutputDisplayId']), ('6', '2'))
        self.assertEqual(self.events, ['stop', 'write', 'launch'])
        self.owner._desired_gpu_route.return_value = {'lsGpuId': 1, 'lsDisplayId': 0}
        self.events.clear()
        self.activate(self.fixed, force=True, for_scaling=True)
        native = self.settings.get_profile(self.fixed.lossless_profile_title)
        self.assertEqual((native['PreferredGpuId'], native['OutputDisplayId']), ('1', '0'))
        self.assertEqual(self.events, ['stop', 'write', 'launch'])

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

    def test_scaling_preparation_reports_the_underlying_plan_error(self):
        self.owner.resolve_deployment_files.side_effect = RuntimeError("Selected shader is missing")
        self.assertFalse(self.owner.activate_profile(self.fixed, force=True, for_scaling=True))
        self.assertEqual(self.state.scaling_control_status["state"], "error")
        self.assertIn("Selected shader is missing", self.state.scaling_control_status["message"])
        self.watcher.stop_lossless_scaling.assert_not_called()

    def test_scaling_deployment_failure_reports_the_locked_file(self):
        self.owner.deployment_manager.apply.side_effect = PermissionError("addons/config.json is locked")
        self.assertFalse(self.owner.activate_profile(self.fixed, force=True, for_scaling=True))
        self.assertEqual(self.state.scaling_control_status["state"], "error")
        self.assertIn("addons/config.json is locked", self.state.scaling_control_status["message"])
        self.owner.hotkey_trigger.assert_not_called()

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
        self.assertEqual(self.settings.get_profile()['Title'], original['Title'])
        self.assert_fallback_matches(self.dynamic)
        self.assertEqual(self.settings.get_profile(self.dynamic.lossless_profile_title)['Path'], 'a.exe')
        self.fixed.target_process = 'a.exe'
        self.activate(self.fixed)
        self.assertEqual(self.settings.get_profile()['Title'], original['Title'])
        self.assert_fallback_matches(self.fixed)
        self.assertEqual(self.settings.read()['profiles'][1]['LSFG3Mode1'], 'FIXED')

    def test_old_schema_does_not_receive_unsupported_current_fields(self):
        old = ET.fromstring('<Settings><GameProfiles><Profile><Title>Old</Title>'
                            '<LSFG3Mode>X4</LSFG3Mode></Profile></GameProfiles></Settings>')
        self.assertEqual(self.settings._frame_generation_values(old, {'LSFG3Mode': 'X2'}), {'LSFG3Mode': 'X2'})


if __name__ == '__main__':
    unittest.main()
