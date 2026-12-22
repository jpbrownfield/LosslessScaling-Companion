import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from companion.services.asset_store import UnsafeAssetError
from companion.services.self_update import (
    CHECKSUM_NAME,
    INSTALLER_NAME,
    CompanionUpdateService,
)
from companion.version import stable_version_tuple, companion_release_key, companion_release_allowed


class FakeResponse:
    def __init__(self, url, content):
        self.url = url
        self.stream = io.BytesIO(content)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        return self.stream.read(size)


class CompanionUpdateServiceTests(unittest.TestCase):
    def test_dashboard_exposes_manual_companion_update_check(self):
        dashboard = (
            Path(__file__).resolve().parents[1] / "companion" / "ui" / "dashboard.html"
        ).read_text(encoding="utf-8")

        self.assertIn('id="checkCompanionUpdateBtn"', dashboard)
        self.assertIn("type: 'CHECK_COMPANION_UPDATE'", dashboard)
        self.assertIn("type: 'APPLY_COMPANION_UPDATE'", dashboard)
        self.assertIn("? (status.downloaded ? 'Install and restart' : 'Download and install')", dashboard)
        self.assertIn("COMPANION_UPDATE_DOWNLOAD_PROGRESS", dashboard)
        self.assertIn('id="companionUpdateStatusText"', dashboard)

    def release(self, version="v2.0.0"):
        base = f"https://github.com/example/releases/download/{version}"
        return {
            "version": version,
            "html_url": f"https://github.com/example/releases/tag/{version}",
            "notes": "Release notes",
            "assets": [
                {"name": INSTALLER_NAME, "url": f"{base}/{INSTALLER_NAME}"},
                {"name": CHECKSUM_NAME, "url": f"{base}/{CHECKSUM_NAME}"},
            ],
        }

    def test_semantic_version_comparison_is_numeric(self):
        self.assertGreater(stable_version_tuple("1.10.0"), stable_version_tuple("1.9.9"))
        self.assertIsNone(stable_version_tuple("0.0.0-dev"))

    def test_status_requires_installer_and_checksum(self):
        manager = SimpleNamespace(check=lambda *args, **kwargs: [self.release()])
        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.current_version", return_value="1.5.0"
        ):
            status = CompanionUpdateService(manager, Path(directory), enabled=True).check()

        self.assertTrue(status["updateAvailable"])
        self.assertEqual(status["latestVersion"], "2.0.0")

    def test_beta_and_prerelease_metadata_never_trigger_app_updates(self):
        versions = [self.release("v2.0.15"), self.release("v2.1.1-beta"),
                    dict(self.release("v3.0.0"), prerelease=True), self.release("v2.0.0")]
        manager = SimpleNamespace(check=lambda *a, **k: versions)
        with tempfile.TemporaryDirectory() as directory, patch(
                "companion.services.self_update.current_version", return_value="1.9.48"):
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            self.assertEqual(service.check()["latestVersion"], "2.0.0")
            for version in ("2.0.15", "2.1.1-beta", "3.0.0"):
                with self.subTest(version=version), patch.object(service, "_download_bytes") as download:
                    with self.assertRaises(ValueError):
                        service.download(version)
                    download.assert_not_called()

    def test_beta_opt_in_uses_prerelease_feed_and_preserves_numeric_order(self):
        releases = [self.release("v2.0.9-beta"), self.release("v2.0.10-beta"),
                    self.release("v2.0.0"), dict(self.release("v3.0.0"), draft=True),
                    dict(self.release("v3.0.1-rc"), prerelease=True)]
        manager = Mock()
        manager.check.return_value = releases
        preference = {"beta": True}
        with tempfile.TemporaryDirectory() as directory, patch(
                "companion.services.self_update.current_version", return_value="2.0.8"):
            service = CompanionUpdateService(manager, Path(directory), enabled=True,
                                              include_beta=lambda: preference["beta"])
            status = service.check()
            self.assertEqual(status["latestVersion"], "2.0.10-beta")
            self.assertTrue(status["updateAvailable"])
            self.assertTrue(status["prerelease"])
            self.assertEqual(status["releaseChannel"], "beta")
            manager.check.assert_called_with("companion", channel="prerelease", force=False)
            preference["beta"] = False
            status = service.check()
            self.assertEqual(status["latestVersion"], "2.0.0")
            self.assertFalse(status["updateAvailable"], "Opting out must not downgrade an installed beta")
            manager.check.assert_called_with("companion", channel="stable", force=False)

    def test_numeric_beta_build_and_suffixed_tag_compare_as_same_version(self):
        self.assertEqual(companion_release_key("2.0.10"), companion_release_key("v2.0.10-beta"))
        for installed, latest, available in (("2.0.10", "v2.0.10-beta", False),
                                              ("2.0.10-beta", "v2.1.0", True),
                                              ("2.1.0-beta", "v2.1.0", True)):
            with self.subTest(installed=installed, latest=latest), tempfile.TemporaryDirectory() as directory, patch(
                    "companion.services.self_update.current_version", return_value=installed):
                service = CompanionUpdateService(SimpleNamespace(check=lambda *a, **k: [self.release(latest)]),
                                                  Path(directory), enabled=True, include_beta=lambda: True)
                self.assertEqual(service.check()["updateAvailable"], available)
        for version in ("2.0.1-rc", "2.0.1-beta/../bad", "../2.0.0", "2.0.0-dev"):
            self.assertFalse(companion_release_allowed(version, include_beta=True))

    def test_opted_in_beta_download_verifies_checksum_and_opt_out_blocks_cached_install(self):
        payload = b"verified beta installer"
        digest = hashlib.sha256(payload).hexdigest()
        release = dict(self.release("v2.0.1-beta"), prerelease=True)
        manager = Mock()
        manager.check.return_value = [release]
        preference = {"beta": True}

        def download(asset, **_kwargs):
            return f"{digest}  {INSTALLER_NAME}".encode() if asset["name"] == CHECKSUM_NAME else payload

        with tempfile.TemporaryDirectory() as directory:
            service = CompanionUpdateService(manager, Path(directory), enabled=True,
                                              include_beta=lambda: preference["beta"])
            with patch.object(service, "_download_bytes", side_effect=download):
                result = service.download("2.0.1-beta")
            self.assertEqual(result["sha256"], digest)
            manager.check.assert_called_once_with("companion", channel="prerelease", force=True)
            self.assertEqual(service._verified_installer("2.0.1-beta")[1]["releaseChannel"], "beta")
            with patch("companion.services.self_update.ctypes.windll.shell32.ShellExecuteW", return_value=42) as launch:
                service.launch_installer("2.0.1-beta", automatic=True)
                launch.assert_called_once()
                preference["beta"] = False
                with self.assertRaises(UnsafeAssetError):
                    service.launch_installer("2.0.1-beta", automatic=True)
                launch.assert_called_once()
            with self.assertRaises(ValueError):
                service.download("2.0.1-beta")
            self.assertIsNone(service._cached_receipt("2.0.1-beta"))

    def test_download_verifies_checksum_and_launch_rechecks_file(self):
        installer = b"verified installer payload"
        digest = hashlib.sha256(installer).hexdigest()
        release = self.release()
        manager = SimpleNamespace(check=lambda *args, **kwargs: [release])

        def open_url(request, timeout=60):
            url = request.full_url
            content = (
                f"{digest}  {INSTALLER_NAME}".encode("ascii")
                if url.endswith(".sha256") else installer
            )
            return FakeResponse(url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ):
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            downloaded = service.download("2.0.0")
            with patch(
                "companion.services.self_update.ctypes.windll.shell32.ShellExecuteW",
                return_value=42,
            ) as launch:
                launched = service.launch_installer("2.0.0")

        self.assertEqual(downloaded["sha256"], digest)
        self.assertEqual(launched["version"], "2.0.0")
        launch.assert_called_once()
        arguments = launch.call_args.args
        self.assertEqual(arguments[1], "runas")
        self.assertEqual(Path(arguments[2]).name, INSTALLER_NAME)
        self.assertIn("/CLOSEAPPLICATIONS", arguments[3])
        self.assertIn("/FORCECLOSEAPPLICATIONS", arguments[3])

    def test_old_or_beta_cached_receipts_cannot_bypass_the_full_release_filter(self):
        payload = b"cached beta fixture"
        with tempfile.TemporaryDirectory() as directory:
            service = CompanionUpdateService(Mock(), Path(directory), enabled=True)
            for version, channel in (("2.0.15", "full"), ("2.0.0", "beta"), ("2.1.0", None)):
                target = Path(directory)/"updates"/version
                target.mkdir(parents=True)
                (target/INSTALLER_NAME).write_bytes(payload)
                (target/"update.json").write_text(json.dumps({"version":version,"filename":INSTALLER_NAME,
                    "sha256":hashlib.sha256(payload).hexdigest(),"releaseChannel":channel}))
                with self.subTest(version=version), patch("companion.services.self_update.ctypes.windll.shell32.ShellExecuteW") as launch:
                    with self.assertRaises(UnsafeAssetError):
                        service.launch_installer(version, automatic=True)
                    launch.assert_not_called()

    def test_download_reports_installer_byte_progress(self):
        installer = b"verified installer payload"
        digest = hashlib.sha256(installer).hexdigest()
        release = self.release()
        release["assets"][0]["size"] = len(installer)
        manager = SimpleNamespace(check=lambda *args, **kwargs: [release])
        progress = []

        def open_url(request, timeout=60):
            content = (
                f"{digest}  {INSTALLER_NAME}".encode("ascii")
                if request.full_url.endswith(".sha256") else installer
            )
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ):
            CompanionUpdateService(manager, Path(directory), enabled=True).download(
                "2.0.0", progress_callback=lambda received, total: progress.append((received, total))
            )

        self.assertEqual(progress[0], (0, len(installer)))
        self.assertEqual(progress[-1], (len(installer), len(installer)))

    def test_verified_cached_installer_is_reused_offline_after_service_restart(self):
        installer = b"verified cached installer"
        digest = hashlib.sha256(installer).hexdigest()
        manager = Mock()
        manager.check.return_value = [self.release()]

        def open_url(request, timeout=60):
            content = f"{digest}  {INSTALLER_NAME}".encode() if request.full_url.endswith('.sha256') else installer
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ) as network:
            original = CompanionUpdateService(manager, Path(directory), enabled=True)
            downloaded = original.download("2.0.0")
            restarted = CompanionUpdateService(manager, Path(directory), enabled=True)
            self.assertTrue(restarted.check()["downloaded"])
            manager.check.reset_mock()
            manager.check.side_effect = OSError("Network unavailable")
            network.reset_mock()
            network.side_effect = OSError("Network unavailable")

            self.assertEqual(restarted.download("v2.0.0"), downloaded)
            manager.check.assert_not_called()
            network.assert_not_called()
            with patch("companion.services.self_update.ctypes.windll.shell32.ShellExecuteW", return_value=42) as launch:
                restarted.launch_installer("2.0.0", automatic=True)
            self.assertIn("/AUTOMATICUPDATE=1", launch.call_args.args[3])

    def test_tampered_cache_is_not_reported_or_reused_and_can_be_downloaded_again(self):
        installer = b"verified cached installer"
        digest = hashlib.sha256(installer).hexdigest()
        manager = Mock()
        manager.check.return_value = [self.release()]

        def open_url(request, timeout=60):
            content = f"{digest}  {INSTALLER_NAME}".encode() if request.full_url.endswith('.sha256') else installer
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ) as network:
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            service.download("2.0.0")
            cached = Path(directory) / "updates" / "2.0.0" / INSTALLER_NAME
            cached.write_bytes(b"tampered")
            self.assertFalse(service.check()["downloaded"])
            with patch("companion.services.self_update.ctypes.windll.shell32.ShellExecuteW") as launch:
                with self.assertRaisesRegex(UnsafeAssetError, "changed after verification"):
                    service.launch_installer("2.0.0")
                launch.assert_not_called()
            network.reset_mock()
            self.assertEqual(service.download("2.0.0")["sha256"], digest)
            self.assertEqual(network.call_count, 2)
            self.assertEqual(cached.read_bytes(), installer)

    def test_automatic_installer_waits_for_exit_keeps_install_directory_and_never_reboots(self):
        installer = b"verified automatic update"
        digest = hashlib.sha256(installer).hexdigest()
        manager = SimpleNamespace(check=lambda *args, **kwargs: [self.release()])

        def open_url(request, timeout=60):
            content = f"{digest}  {INSTALLER_NAME}".encode() if request.full_url.endswith('.sha256') else installer
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            'companion.services.self_update.urllib.request.urlopen', side_effect=open_url
        ), patch('companion.services.self_update.ctypes.windll.shell32.ShellExecuteW', return_value=42) as launch:
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            service.download('2.0.0')
            service.launch_installer('2.0.0', automatic=True)
            self.assertFalse(CompanionUpdateService(manager, Path(directory), enabled=True).automatic_retry_allowed('2.0.0'))
            self.assertTrue(service.automatic_retry_allowed('2.1.0'))
            parameters = launch.call_args.args[3]
            self.assertNotIn("/REOPENDASHBOARD", parameters)
            with patch('companion.services.self_update.ctypes.windll.shell32.ShellExecuteW', return_value=42) as reopen:
                service.launch_installer('2.0.0', automatic=True, reopen_dashboard=True)
                self.assertIn('/REOPENDASHBOARD=1', reopen.call_args.args[3])
            for flag in ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/AUTOMATICUPDATE=1', '/WAITPID=', '/DIR=', '/LOG=']:
                self.assertIn(flag, parameters)
            (Path(directory) / 'updates/2.0.0' / INSTALLER_NAME).write_bytes(b'tampered')
            with self.assertRaisesRegex(UnsafeAssetError, 'changed after verification'):
                service.launch_installer('2.0.0', automatic=True)
            launch.assert_called_once()

    def test_private_download_uses_configured_github_token(self):
        installer = b"verified installer payload"
        digest = hashlib.sha256(installer).hexdigest()
        release = self.release()
        manager = SimpleNamespace(check=lambda *args, **kwargs: [release])
        authorization = []

        def open_url(request, timeout=60):
            authorization.append(request.headers.get("Authorization"))
            content = (
                f"{digest}  {INSTALLER_NAME}".encode("ascii")
                if request.full_url.endswith(".sha256") else installer
            )
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"LOSSLESS_COMPANION_GITHUB_TOKEN": "private-test-token"}, clear=True
        ), patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ):
            CompanionUpdateService(manager, Path(directory), enabled=True).download("2.0.0")

        self.assertEqual(authorization, ["Bearer private-test-token"] * 2)

    def test_installer_launch_reports_a_rejected_uac_handoff(self):
        installer = b"verified installer payload"
        digest = hashlib.sha256(installer).hexdigest()
        manager = SimpleNamespace(check=lambda *args, **kwargs: [self.release()])

        def open_url(request, timeout=60):
            content = (
                f"{digest}  {INSTALLER_NAME}".encode("ascii")
                if request.full_url.endswith(".sha256") else installer
            )
            return FakeResponse(request.full_url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ):
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            service.download("2.0.0")
            with patch(
                "companion.services.self_update.ctypes.windll.shell32.ShellExecuteW",
                return_value=5,
            ):
                with self.assertRaisesRegex(OSError, "could not elevate"):
                    service.launch_installer("2.0.0")

    def test_download_rejects_checksum_mismatch(self):
        release = self.release()
        manager = SimpleNamespace(check=lambda *args, **kwargs: [release])

        def open_url(request, timeout=60):
            url = request.full_url
            content = (
                ("0" * 64 + f"  {INSTALLER_NAME}").encode("ascii")
                if url.endswith(".sha256") else b"tampered"
            )
            return FakeResponse(url, content)

        with tempfile.TemporaryDirectory() as directory, patch(
            "companion.services.self_update.urllib.request.urlopen", side_effect=open_url
        ):
            service = CompanionUpdateService(manager, Path(directory), enabled=True)
            with self.assertRaisesRegex(UnsafeAssetError, "does not match"):
                service.download("2.0.0")


if __name__ == "__main__":
    unittest.main()
