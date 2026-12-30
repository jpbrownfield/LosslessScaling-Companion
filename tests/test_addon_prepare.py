from pathlib import Path
import tempfile
import unittest

from native.addon_manager.prepare import patch_managed_startup, patch_scaling_status
from companion.services.ls_inspector import LosslessScalingInspector


class ManagedStartupPatchTests(unittest.TestCase):
    def test_build_11_restores_the_status_format_used_for_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "main.cpp"
            main.write_text("    RealFrameHook::Gate().ObserveStatus(state);\n    forward();", encoding="utf-8")
            patch_scaling_status(main)
            actual = main.read_text(encoding="utf-8")
        self.assertIn("eam::Logger::Instance().Flush();", actual)
        template = actual.split('LOG_INFO("Core", "')[1].split('"')[0].replace("%p", "%016X")
        line = template % (2, 0x211812, 1280, 720, 3840, 2160, 0, 3.0, 0)
        self.assertRegex("[12:34:56.789] [INFO] [Core] " + line, LosslessScalingInspector._ECHO_STATUS_RE)
        self.assertLess(actual.index("ObserveStatus"), actual.index("forward();"))

    def test_retains_upstream_feature_setup_in_managed_and_stock_paths(self):
        startup = ('eam::GuiManager::StartGuiThread(addons.get(), [lossless] {\n'
                   '        D3D11Hook::InstallDispatchHooks();\n'
                   '        eam::features::scaling::InstallHooks(lossless);\n'
                   '    });')
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "main.cpp"
            main.write_text(startup, encoding="utf-8")
            patch_managed_startup(main)
            actual = main.read_text(encoding="utf-8")
        self.assertIn('}, [lossless] { eam::features::scaling::InstallHooks(lossless); }))', actual)
        self.assertTrue(actual.endswith(startup))

    def test_legacy_startup_and_unknown_drift(self):
        legacy = 'eam::GuiManager::StartGuiThread(addons.get(), [] { D3D11Hook::InstallDispatchHooks(); });'
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "main.cpp"
            main.write_text(legacy, encoding="utf-8")
            patch_managed_startup(main)
            self.assertTrue(main.read_text(encoding="utf-8").endswith(legacy))
            for text in ("new unreviewed startup", legacy + legacy):
                main.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "Upstream drift"):
                    patch_managed_startup(main)
                self.assertEqual(main.read_text(encoding="utf-8"), text)
