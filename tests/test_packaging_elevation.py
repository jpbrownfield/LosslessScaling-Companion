import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PackagingElevationTests(unittest.TestCase):
    def test_executable_manifest_requires_administrator(self):
        manifest = (ROOT / "installer" / "LosslessCompanion.exe.manifest").read_text(
            encoding="utf-8"
        )
        spec = (ROOT / "LosslessCompanion.spec").read_text(encoding="utf-8")

        self.assertIn('requestedExecutionLevel level="requireAdministrator"', manifest)
        self.assertIn('manifest="installer/LosslessCompanion.exe.manifest"', spec)
        self.assertIn("uac_admin=True", spec)
        self.assertIn("icon=str(app_icon)", spec)

    def test_executable_manifest_uses_per_monitor_dpi_coordinates(self):
        manifest = (ROOT / "installer" / "LosslessCompanion.exe.manifest").read_text(
            encoding="utf-8"
        )

        self.assertIn(">PerMonitorV2,PerMonitor</dpiAwareness>", manifest)

    @unittest.skipUnless(os.name == "nt", "Inno uninstall registration")
    def test_uninstall_only_launches_the_registered_sibling_after_confirmation(self):
        from companion.services.maintenance import registered_uninstaller, start_uninstall
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "LSCompanion"
            data.mkdir()
            (data / "settings.json").write_text("{}")
            program = root / "program"
            program.mkdir()
            uninstaller = program / "unins000.exe"
            uninstaller.touch()
            uninstaller.with_suffix(".dat").touch()
            with patch.dict(os.environ, LOCALAPPDATA=str(root)), patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(program / "LosslessCompanion.exe")), \
                    patch("winreg.OpenKey"), patch("winreg.QueryValueEx") as query, \
                    patch("companion.services.maintenance.subprocess.Popen") as launch:
                query.return_value = (str(root / "other.exe"), 1)
                with self.assertRaises(RuntimeError):
                    registered_uninstaller(data)
                query.return_value = (f'"{uninstaller}"', 1)
                with self.assertRaises(RuntimeError):
                    registered_uninstaller(program)
                launch.assert_not_called()
                start_uninstall(registered_uninstaller(data), data)
                args = launch.call_args.args[0]
                self.assertEqual(args[0], str(uninstaller))
                self.assertIn("/PURGECOMPANION=1", args)
                self.assertIn(f"/WAITPID={os.getpid()}", args)
                self.assertEqual((data / ".uninstall-request").read_text(), str(os.getpid()))
                self.assertTrue((data / "settings.json").is_file())

    def test_start_menu_shortcut_defaults_and_release_check(self):
        script = (ROOT / "installer/LosslessCompanion.iss").read_text(encoding="utf-8")
        tasks = script.split("[Tasks]")[1].split("[Icons]")[0].splitlines()
        start = next(line for line in tasks if line.startswith('Name: "startmenuicon"'))
        self.assertNotIn("checkedonce", start)
        self.assertNotIn("unchecked", start)
        self.assertIn("unchecked", next(line for line in tasks if line.startswith('Name: "desktopicon"')))
        self.assertIn(r'Name: "{autoprograms}\LS Companion"; Filename: "{app}\LosslessCompanion.exe"', script)
        self.assertIn("if not WizardIsTaskSelected('startmenuicon') then exit", script)
        smoke = (ROOT / "scripts/test_signed_installer.ps1").read_text(encoding="utf-8")
        self.assertIn('MERGETASKS="startmenuicon,!desktopicon"', smoke)
        self.assertIn("$shortcut.TargetPath -ne $application", smoke)
        self.assertEqual(smoke.splitlines().count("    Assert-StartMenuShortcut"), 2)

    def test_installer_and_postinstall_launch_are_elevated(self):
        script = (ROOT / "installer" / "LosslessCompanion.iss").read_text(encoding="utf-8")

        self.assertIn("PrivilegesRequired=admin", script)
        self.assertIn("postinstall skipifsilent runascurrentuser", script)
        self.assertIn('Parameters: "{code:UpdateLaunchParameters}"', script)
        self.assertIn("{param:REOPENDASHBOARD|0}", script)
        self.assertIn("Result := '--reopen-dashboard'", script)


if __name__ == "__main__":
    unittest.main()
