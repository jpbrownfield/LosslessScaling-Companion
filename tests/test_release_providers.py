import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

from companion.services.asset_store import AssetStore, UnsafeAssetError
from companion.services.release_providers import (
    BundledArchiveReleaseProvider,
    ProviderRegistry,
    RhiDlssNrReleaseProvider,
    ReShadeReleaseProvider,
    ReleaseInfo,
    ReleaseManager,
    ReleaseProvider,
    _request_json,
    github_request_headers,
)


class CountingProvider(ReleaseProvider):
    provider_id = "counting"
    allowed_hosts = frozenset({"example.invalid"})

    def __init__(self):
        self.calls = 0

    def list_releases(self, *, channel="stable"):
        self.calls += 1
        return [
            ReleaseInfo(
                provider=self.provider_id,
                version="v1",
                name="Version 1",
                published_at=None,
                prerelease=False,
                html_url="https://example.invalid/releases/v1",
            )
        ]


class ReleaseManagerTests(unittest.TestCase):
    def test_bundled_release_is_staged_without_a_network_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "LSP-NeuralRender.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(
                    "LSP-NeuralRender/addon.json",
                    '{"name":"Neural Render (DLSS 5)","version":"0.3.0-lsc-hdr"}',
                )
                bundle.writestr("LSP-NeuralRender/LSP_NeuralRender.dll", b"native")

            provider = BundledArchiveReleaseProvider(
                "lsp-neural-render", "LSP-NeuralRender.zip"
            )
            registry = ProviderRegistry()
            registry.providers = {"lsp-neural-render": provider}
            store = AssetStore(str(root / "store"))
            manager = ReleaseManager(store, registry)

            with patch.object(provider, "archive_path", return_value=archive):
                release = manager.check("lsp-neural-render", force=True)[0]
                package = manager.stage_release(
                    "lsp-neural-render",
                    release["version"],
                    release["assets"][0]["name"],
                    "bundled-test",
                )

            self.assertEqual(package["version"], "0.3.0-lsc-hdr")
            self.assertEqual(package["source"]["kind"], "bundled-native-component")
            self.assertTrue(
                (Path(package["payload_path"]) / "LSP-NeuralRender" / "addon.json").is_file()
            )

    def test_private_github_token_is_added_only_when_configured(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertNotIn("Authorization", github_request_headers())
        with patch.dict(
            "os.environ", {"LOSSLESS_COMPANION_GITHUB_TOKEN": "private-test-token"}, clear=True
        ):
            headers = github_request_headers()
        self.assertEqual(headers["Authorization"], "Bearer private-test-token")

    def test_private_repository_404_has_actionable_message(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/example/private/releases",
            404,
            "Not Found",
            {},
            None,
        )
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "private test builds require"):
                _request_json("https://api.github.com/repos/example/private/releases")

    def test_companion_provider_accepts_only_installer_and_checksum(self):
        provider = ProviderRegistry().get("companion")
        self.assertIsNotNone(provider.asset_pattern.search("LosslessCompanion-Setup-x64.exe"))
        self.assertIsNotNone(provider.asset_pattern.search("LosslessCompanion-Setup-x64.exe.sha256"))
        self.assertIsNone(provider.asset_pattern.search("LosslessCompanion-portable.zip"))

    def test_companion_stable_discovery_uses_latest_so_beta_count_cannot_hide_it(self):
        provider = ProviderRegistry().get("companion")
        with patch("companion.services.release_providers._request_json", return_value={
                "tag_name": "v0.10.0", "prerelease": False, "assets": []}) as request:
            self.assertEqual(provider.list_releases()[0].version, "v0.10.0")
        self.assertTrue(request.call_args.args[0].endswith("/releases/latest"))

    def test_presentmon_provider_accepts_only_x64_console_binary(self):
        provider = ProviderRegistry().get("presentmon")
        self.assertIsNotNone(provider.asset_pattern.search("PresentMon-2.4.1-x64.exe"))
        self.assertIsNone(provider.asset_pattern.search("PresentMon-2.4.1-x86.exe"))
        self.assertIsNone(provider.asset_pattern.search("PresentMon-v2.4.1.msi"))

    def test_manager_provider_installs_only_the_bundled_reviewed_host(self):
        from companion.services.release_providers import BundledAddonManagerReleaseProvider
        provider = ProviderRegistry().get("ls-addon-manager")
        self.assertIsInstance(provider, BundledAddonManagerReleaseProvider)
        self.assertEqual(provider.archive_name, "LSAddonManager-Companion.zip")
        self.assertFalse(provider.allowed_hosts)

    def test_release_checks_use_persistent_interval_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AssetStore(str(Path(directory) / "store"))
            provider = CountingProvider()
            registry = ProviderRegistry()
            registry.providers = {"counting": provider}
            manager = ReleaseManager(store, registry, check_interval_hours=24)

            self.assertEqual(manager.check("counting")[0]["version"], "v1")
            self.assertEqual(manager.check("counting")[0]["version"], "v1")
            self.assertEqual(provider.calls, 1)

            second_manager = ReleaseManager(store, registry, check_interval_hours=24)
            self.assertEqual(second_manager.check("counting")[0]["version"], "v1")
            self.assertEqual(provider.calls, 1)


class RhiDlssNrReleaseProviderTests(unittest.TestCase):
    def test_pins_rhi_multi_generation_compatibility_build(self):
        release = RhiDlssNrReleaseProvider().list_releases()[0]
        self.assertEqual(release.version, "310.9.16")
        self.assertEqual(release.assets[0].url, "https://github.com/RankFTW/rhi-repo/releases/download/"
                         "dlssnr-310.9.16/nvngx_dlssnr_310.9.16.zip")
        self.assertEqual(release.assets[0].digest,
                         "sha256:dbeb1f2790b5c621887db99b1a56ac8bd5cb35207e8c074cbb806710f7460cab")
        self.assertIn("unsigned", release.notes.lower())

    def test_only_verified_x64_model_is_imported(self):
        from tests.test_proxy_integrations import x64_pe

        for failure in ("archive", "model", "architecture", "extra", None):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                store = AssetStore(Path(directory))
                manager = ReleaseManager(store)
                provider = manager.registry.get("dlssnr-community-runtime")
                body = io.BytesIO()
                dll = b"invalid" if failure == "architecture" else x64_pe()
                with zipfile.ZipFile(body, "w") as bundle:
                    bundle.writestr("nvngx_dlssnr.dll", dll)
                    if failure == "extra":
                        bundle.writestr("../extra.dll", dll)
                payload = body.getvalue()
                provider.archive_sha256 = hashlib.sha256(payload).hexdigest() if failure != "archive" else "a" * 64
                provider.model_sha256 = hashlib.sha256(dll).hexdigest() if failure != "model" else "b" * 64
                release = provider.list_releases()[0]
                release.assets[0].size = len(payload)
                body.seek(0)
                body.geturl = lambda: provider.url
                with patch.object(provider, "list_releases", return_value=[release]), \
                        patch("urllib.request.urlopen", return_value=body):
                    args = (provider.provider_id, provider.version, provider.archive, "rhi-test")
                    if failure:
                        with self.assertRaises(UnsafeAssetError):
                            manager.stage_release(*args)
                        self.assertEqual(store.list_imports(), [])
                    else:
                        result = manager.stage_release(*args)
                        self.assertEqual(result["asset"]["sha256"], provider.model_sha256)
                        self.assertEqual(store.list_imports()[0]["architecture"], "x64")
                        self.assertEqual(store.list_packages(), [])
                self.assertFalse(list(store.staging.iterdir()))


class ReShadeReleaseProviderTests(unittest.TestCase):
    def _run_with_body(self, body: str):
        import urllib.request

        provider = ReShadeReleaseProvider()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return body.encode("utf-8")

        original = urllib.request.urlopen
        urllib.request.urlopen = lambda request, timeout=20: FakeResponse()
        try:
            return provider.list_releases()
        finally:
            urllib.request.urlopen = original

    def test_parses_homepage_with_markup_between_words(self):
        # Live markup (Sep 2026): "<strong>Version 6.8.0</strong> was
        # <a ...>released</a> on ...". The old pattern expected the literal
        # text "Version X was" and failed.
        body = (
            '<h1>Download</h1><p><strong>Version 6.8.0</strong> was '
            '<a href="/releases">released</a> on August 2nd 2026.</p>'
        )
        releases = self._run_with_body(body)
        self.assertEqual(releases[0].version, "6.8.0")

    def test_falls_back_to_download_link(self):
        body = '<p><a href="/downloads/x">Download ReShade 6.7.3</a></p>'
        releases = self._run_with_body(body)
        self.assertEqual(releases[0].version, "6.7.3")

    def test_raises_when_no_version_found(self):
        with self.assertRaises(RuntimeError):
            self._run_with_body("<html><body>No version here</body></html>")


if __name__ == "__main__":
    unittest.main()
