import hashlib
import json
import os
import stat
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from companion.core.models import Profile
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.asset_store import AssetStore
from companion.services.automation import AutomationController
from companion.services.deployment_manager import DeploymentManager
from companion.services.managed_runtime import BOOTSTRAP_FILES, ManagedRuntime
from companion.services.storage_cleanup import StorageCleanup


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Windows may supply TEMP as an 8.3 alias. Match the canonical paths
        # returned by ManagedRuntime and migrate_app_data before relative_to().
        self.root = Path(self.temp.name).resolve()
        self.manager = ProfileManager(self.root / "config")
        self.profile = Profile(id="game", name="Game")
        self.manager.config.profiles = [self.profile]
        self.manager.save_config()
        self.store = AssetStore(str(self.root / "store"))

    def cleanup(self, running=()):
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=set(running)):
            return service.run()

    def generated(self, profile_id, filename, count):
        files = []
        for index in range(count):
            path = self.store.write_generated_text(profile_id, filename, f"{filename}: revision {index}")
            os.utime(path.parent, (100 + index, 100 + index))
            files.append(path)
        return files

    def manifest(self, digest, profile_id="game", scope="1" * 64):
        path = self.store.deployments / "lossless-scaling/installations" / scope / "active-manifest.json"
        data = {"schema_version": 1, "target": "lossless-scaling", "profile_id": profile_id,
                "installation_root": str(self.root / "outside-source"),
                "files": [{"deployed_sha256": digest, "relative_path": "config.json"}]}
        AssetStore._atomic_json(path, data)
        return path

    def test_keeps_two_revisions_per_filename_and_deployed_baseline(self):
        configs = self.generated("game", "config.json", 30)
        shaders = self.generated("game", "settings.ini", 8)
        self.manifest(configs[0].parent.name)
        self.cleanup()
        self.assertEqual([p for p in configs if p.exists()], [configs[0], *configs[-2:]])
        self.assertEqual([p for p in shaders if p.exists()], shaders[-2:])
        self.assertEqual(self.cleanup(), [])

    def test_manual_trim_only_removes_excess_profile_history(self):
        revisions = self.generated("game", "config.json", 6)
        manifest = self.manifest(revisions[0].parent.name)
        rollback = self.store.backups / "lossless-scaling" / ("a" * 32) / "prechange"
        rollback.mkdir(parents=True)
        snapshot = self.manager.profile_settings.path(self.profile)
        previous = snapshot.read_bytes()
        backups = []
        for i in range(4):
            folder = self.manager.config_dir / "reshade-profiles/game/default-refresh-backups" / f"{i:032x}"
            AssetStore._atomic_json(folder / "profile.json", {"id": "game"})
            os.utime(folder, (100 + i, 100 + i))
            backups.append(folder)
        owner = AutomationController(self.manager, AppState(), asset_store=self.store)
        self.assertEqual(owner.trim_profile_backups(), {"removed": 6, "skipped": 0})
        self.assertEqual([p for p in revisions if p.exists()], [revisions[0], *revisions[-2:]])
        self.assertEqual([p for p in backups if p.exists()], backups[-1:])
        self.assertTrue(rollback.is_dir())
        self.assertTrue(manifest.is_file())
        self.assertEqual(snapshot.read_bytes(), previous)
        self.assertEqual(owner.trim_profile_backups(), {"removed": 0, "skipped": 0})

    def test_deleted_profile_artifacts_are_removed_but_unknown_files_survive(self):
        obsolete = Profile(id="deleted", name="Deleted")
        files = self.generated(obsolete.id, "config.json", 5)
        self.manager.profile_settings.sync([obsolete])
        snapshot = self.manager.profile_settings.path(obsolete)
        addon = self.manager.config_dir / "addon-configs/deleted/config.json"
        AssetStore._atomic_json(addon, {"global": {}, "addons": {}})
        self.store.write_profile_manifest("deleted", {"profile_id": "deleted", "files": []})
        note = self.store.profiles / "deleted/my-notes.txt"
        note.write_text("keep my notes")
        self.cleanup()
        self.assertTrue(note.is_file())
        self.assertFalse(any(p.exists() for p in files))
        self.assertFalse(snapshot.exists())
        self.assertFalse(addon.exists())
        self.assertFalse((note.parent / "manifest.json").exists())

    def test_manual_trim_prunes_plugin_versions_but_preserves_pins_and_deployments(self):
        paths = {}
        for number in range(1, 9):
            source = self.root / "plugin.dll"
            source.write_bytes(f"payload {number}".encode())
            pkg = self.store.import_release_file(str(source), provider="special-k",
                                                 version=f"1.{number}", source_metadata={})
            paths[number] = Path(pkg["payload_path"])
        self.manager.config.profiles[0].graphics.special_k.version = "1.1"
        self.manager.config.default_addon_config = {"addons": {"custom": {"modelPath": str(paths[4] / "plugin.dll")}}}
        self.store.write_profile_manifest("game", {"profile_id": "game", "files": [{
            "source_package": "special-k/1.2/" + paths[2].parent.name,
            "sha256": self.store.sha256(paths[2] / "plugin.dll")}]})
        (paths[3] / "my-file").write_text("preserve")
        result = StorageCleanup(self.manager, self.store).trim_profile_backups()
        self.assertEqual((result["removed"], result["skipped"]), (2, 1))
        self.assertEqual(result["retentionReasons"]["Package files differ from their receipt"], 1)
        self.assertEqual([i for i, p in paths.items() if p.exists()], [1, 2, 3, 4, 7, 8])

    def test_trim_retires_extra_hashes_within_kept_plugin_versions(self):
        paths = {}
        for version in ("1.0", "2.0"):
            paths[version] = []
            for i in range(4):
                plugin = self.root / "plugin.dll"
                plugin.write_text(version + str(i))
                package = self.store.import_release_file(str(plugin), provider="special-k",
                                                         version=version, source_metadata={})
                directory = Path(package["payload_path"]).parent
                os.utime(directory / "package.json", (100 + i, 100 + i))
                paths[version].append(directory)
        self.manager.config.default_addon_config = {"modelPath": str(paths["1.0"][0] / "payload/plugin.dll")}
        result = StorageCleanup(self.manager, self.store).trim_profile_backups()
        self.assertEqual(result["removed"], 5)
        self.assertEqual([p for p in paths["1.0"] if p.exists()], [paths["1.0"][0], paths["1.0"][-1]])
        self.assertEqual([p for p in paths["2.0"] if p.exists()], [paths["2.0"][-1]])

    def test_known_source_of_shared_file_only_protects_its_package(self):
        source = self.root / "common.ini"
        source.write_text("shared across releases")
        files = []
        for version in ("1", "2", "3", "4", "5"):
            record = self.store.import_release_file(str(source), provider="special-k",
                                                    version=version, source_metadata={})
            files.append(Path(record["payload_path"]) / source.name)
        self.store.write_profile_manifest("game", {"files": [{
            "source_path": str(files[1]), "sha256": self.store.sha256(files[1])}]})
        self.cleanup()
        self.assertEqual([p for p in files if p.exists()], [files[1], *files[-2:]])

    def test_missing_ownership_only_allows_removal_of_empty_hash_directories(self):
        runtime, copies, records = self.runtimes(4)
        (copies[0].parent / ".companion-runtime.json").unlink()
        installs = runtime.root / "installations"
        empty = installs / ("1" * 24)
        empty.mkdir()
        unknown = installs / ("2" * 24)
        unknown.write_text("user file")
        populated = installs / ("3" * 24)
        populated.mkdir()
        (populated / "keep").touch()
        self.cleanup()
        self.assertFalse(empty.exists())
        self.assertTrue(unknown.is_file())
        self.assertTrue((populated / "keep").is_file())
        self.assertTrue(copies[0].exists())
        self.assertTrue(records[0][1].exists())
        self.assertFalse(copies[1].exists())

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_retired_clone_with_readonly_files_can_be_trimmed(self):
        _, copies, _ = self.runtimes(3)
        for relative in ("copied.dll", "nested/copied.dll"):
            path = copies[0].parent / relative
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"owned readonly clone contents")
            path.chmod(stat.S_IREAD)
        self.cleanup()
        self.assertEqual([p for p in copies if p.exists()], copies[-2:])

    @unittest.skipUnless(os.name == "nt", "Windows process snapshot")
    def test_inaccessible_ls_process_still_blocks_runtime_retirement(self):
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_windows_ls_pids", return_value=[123]), \
                patch("companion.services.storage_cleanup.psutil.Process", side_effect=PermissionError):
            self.assertIsNone(service._running_runtimes())

    def test_manual_trim_retires_old_clones_and_companion_installers(self):
        from companion.services.self_update import INSTALLER_NAME
        _, copies, receipts = self.runtimes(4)
        updates = self.manager.config_dir / "updates"
        for version in ("1.0.0", "2.0.0", "3.0.0", "4.0.0", "5.0.0"):
            directory = updates / version
            directory.mkdir(parents=True)
            installer = directory / INSTALLER_NAME
            installer.write_bytes(version.encode())
            AssetStore._atomic_json(directory / "update.json", {
                "filename": INSTALLER_NAME, "version": version, "sha256": self.store.sha256(installer),
                "releaseChannel": "full", "path": str(installer)})
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=set()), \
                patch("companion.version.current_version", return_value="3.0.0"):
            service.trim_profile_backups()
        self.assertEqual([p for p in copies if p.exists()], copies[-2:])
        self.assertEqual([r for r in receipts if r[1].exists()], receipts[-2:])
        self.assertEqual(sorted(p.name for p in updates.iterdir()), ["2.0.0", "3.0.0", "5.0.0"])

    def test_locked_retired_package_is_hidden_and_retried(self):
        for version in ("1.0", "2.0", "3.0"):
            source = self.root / "plugin.dll"
            source.write_text(version)
            self.store.import_release_file(str(source), provider="special-k", version=version, source_metadata={})
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_remove", return_value=False):
            service.trim_profile_backups()
        self.assertEqual(sorted(p["version"] for p in self.store.list_packages()), ["2.0", "3.0"])
        pending, = self.store.staging.glob("trim-pending-*")
        self.assertTrue((pending / "payload/package.json").exists())
        self.cleanup()
        self.assertFalse(pending.exists())

    def test_deleted_profile_still_referenced_by_a_deployment_is_retained(self):
        files = self.generated("deleted", "config.json", 6)
        self.manifest(files[0].parent.name, profile_id="deleted")
        self.cleanup()
        self.assertTrue(files[0].is_file())
        self.assertTrue(all(p.is_file() for p in files[-2:]))

    def test_unrecognized_generated_content_is_not_deleted(self):
        folder = self.store.profiles / "deleted/generated" / ("f" * 64)
        folder.mkdir(parents=True)
        note = folder / "important.ini"
        note.write_text("not a generated content hash")
        self.cleanup()
        self.assertTrue(note.is_file())

    def test_reshade_backups_and_baselines_are_bounded_without_deleting_presets(self):
        folder = self.manager.config_dir / "reshade-profiles/custom"
        backups, baselines = [], []
        for index in range(10):
            backup = folder / "default-refresh-backups" / f"{index:032x}"
            AssetStore._atomic_json(backup / "profile.json", {"id": "custom", "name": "Custom"})
            (backup / "Custom.ini").write_text(f"old preset {index}")
            os.utime(backup, (100 + index, 100 + index))
            backups.append(backup)
            text = f"preset baseline {index}"
            digest = hashlib.sha256(text.encode()).hexdigest()
            baseline = folder / ".resolved" / (digest + ".ini")
            baseline.parent.mkdir(exist_ok=True)
            baseline.write_text(text)
            os.utime(baseline, (100 + index, 100 + index))
            baselines.append(baseline)
        preset = folder / "Custom.ini"
        preset.write_text("current user preset")
        self.manifest(baselines[0].stem)
        self.cleanup()
        self.assertEqual([p for p in backups if p.exists()], backups[-1:])
        self.assertEqual([p for p in baselines if p.exists()], [baselines[0], *baselines[-2:]])
        self.assertEqual(preset.read_text(), "current user preset")

    def runtimes(self, count):
        source, bootstrap = self.root / "source", self.root / "bootstrap"
        source.mkdir()
        bootstrap.mkdir()
        for name in ("LosslessScaling.exe", "LosslessScaling.dll", "Lossless.dll"):
            (source / name).write_bytes(name.encode())
        (source / "LosslessScaling.runtimeconfig.json").write_text('{"runtimeOptions":{}}')
        for name in BOOTSTRAP_FILES:
            (bootstrap / name).write_bytes(name.encode())
        runtime = ManagedRuntime(self.manager.config_dir)
        payload = self.root / "payload.dll"
        payload.write_bytes(b"managed engine")
        plan = [dict(relative_path="Lossless.dll", source_path=str(payload))]
        copies, records = [], []
        for index in range(count):
            (source / "LosslessScaling.dll").write_text(f"source version {index}")
            exe = runtime.prepare(source / "LosslessScaling.exe", self.store,
                                  seed_settings=self.root / "absent-settings.xml", bootstrap=bootstrap)
            runtime.bind(self.manager, exe, self.store)
            deployment = DeploymentManager(self.store)
            deployment.apply(profile_id="game", lossless_scaling_exe=str(exe), files=plan)
            records.append((deployment.manifest_path, deployment.backup_root))
            os.utime(exe.parent.parent, (100 + index, 100 + index))
            copies.append(exe)
        return runtime, copies, records

    def test_old_runtimes_and_their_ownership_backups_are_pruned_together(self):
        runtime, copies, records = self.runtimes(5)
        settings = runtime.settings.read_bytes()
        self.cleanup()
        self.assertEqual([p for p in copies if p.exists()], copies[-2:])
        for index, (manifest, backup) in enumerate(records):
            self.assertEqual(manifest.exists(), index >= 3)
            self.assertEqual(backup.exists(), index >= 3)
        self.assertEqual(runtime.settings.read_bytes(), settings)
        self.assertTrue((self.root / "source/Lossless.dll").is_file())
        runtime.validate(copies[-1])

    def test_running_older_copy_and_its_backups_are_retained(self):
        _, copies, records = self.runtimes(5)
        self.cleanup(running=[copies[0].parent.parent])
        self.assertTrue(copies[0].is_file())
        self.assertTrue(records[0][0].is_file())
        self.assertTrue(records[0][1].is_dir())
        self.assertFalse(copies[1].exists())
        self.assertTrue(all(p.is_file() for p in copies[-2:]))

    def test_unknown_running_processes_disable_runtime_deletion(self):
        _, copies, _ = self.runtimes(4)
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=None):
            service.run()
        self.assertTrue(all(p.is_file() for p in copies))

    def test_unrelated_source_process_does_not_retain_retired_clone_backups(self):
        _, copies, records = self.runtimes(4)
        self.cleanup(running=[self.root / "source"])
        self.assertFalse(copies[0].exists())
        self.assertFalse(records[0][0].exists())
        self.assertFalse(records[0][1].exists())

    def test_shared_providers_keep_one_version_even_with_legacy_profile_pins(self):
        from companion.services.graphics_resolver import GraphicsResolver
        dll = self.root / "test.dll"
        self.profile.graphics.reshade.enabled = True
        self.profile.graphics.reshade.version = "6.7.0"
        for provider in ("reshade", "ls-addon-manager"):
            for version in ("6.7.0", "6.10.0"):
                dll.write_text(version)
                self.store.import_release_file(str(dll), provider=provider, version=version, source_metadata={})
        selected = GraphicsResolver(self.store)._package("reshade", self.profile.graphics.reshade)
        self.assertEqual(selected["version"], "6.10.0")
        self.cleanup()
        self.assertEqual(sorted((p["provider"], p["version"]) for p in self.store.list_packages()),
                         [("ls-addon-manager", "6.10.0"), ("reshade", "6.10.0")])

    def test_manual_trim_scopes_pending_recovery_to_its_own_installation(self):
        runtime, copies, records = self.runtimes(5)
        pending = records[-1][1] / "pending-recovery.json"
        AssetStore._atomic_json(pending, {"installation_root": str(copies[-1].parent),
                                        "previous_manifest": {"files": []}})
        original = pending.read_bytes()
        incomplete = runtime.root / "installations" / (".preparing-" + "3" * 32)
        incomplete.mkdir()
        (incomplete / "app").mkdir()
        for version in ("1", "2", "9", "10"):
            dll = self.root / "tool.dll"
            dll.write_text(version)
            self.store.import_release_file(str(dll), provider="test", version=version, source_metadata={})
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=set()):
            service.trim_profile_backups()
        self.assertEqual(pending.read_bytes(), original)
        self.assertEqual([p for p in copies if p.exists()], copies[-2:])
        self.assertFalse(incomplete.exists())
        self.assertEqual({p["version"] for p in self.store.list_packages()}, {"9", "10"})

    def test_manual_trim_retires_obsolete_clone_with_abandoned_recovery(self):
        _, copies, records = self.runtimes(4)
        transaction = "a" * 32
        journal = self.store.staging / ("deployment-rollback-" + transaction) / "recovery.json"
        data = {"transaction_id": transaction, "installation_root": str(copies[0].parent),
                "previous_manifest": {"files": []}}
        AssetStore._atomic_json(journal, data)
        AssetStore._atomic_json(records[0][1] / "pending-recovery.json", data)
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=set()):
            service.trim_profile_backups()
        self.assertFalse(journal.exists())
        self.assertEqual([p for p in copies if p.exists()], copies[-2:])
        self.assertEqual([r for r in records if r[1].exists()], records[-2:])

    def test_manual_trim_recognizes_superseded_journal_after_audit_rotation(self):
        _, copies, records = self.runtimes(2)
        journal = self.store.staging / ("deployment-rollback-" + "f" * 32) / "recovery.json"
        AssetStore._atomic_json(journal, {"installation_root": str(copies[-1].parent),
                                        "transaction_id": "f" * 32, "previous_manifest": {"files": []}})
        os.utime(journal, (10, 10))
        service = StorageCleanup(self.manager, self.store)
        with patch.object(service, "_running_runtimes", return_value=set()):
            service.trim_profile_backups()
        self.assertFalse(journal.parent.exists())
        self.assertTrue(records[-1][0].exists())

    def test_locked_manual_trim_retries_after_stopping_private_ls(self):
        self.runtimes(1)
        watcher = Mock()
        owner = AutomationController(self.manager, AppState(), process_watcher=watcher, asset_store=self.store)
        self.addCleanup(owner.profile_preparation.stop)
        owner._scaling_confirmation_failed = True
        with patch("companion.services.storage_cleanup.StorageCleanup") as factory:
            factory.return_value.locked = True
            factory.return_value.trim_profile_backups.side_effect = [
                {"removed": 1, "skipped": 1, "retryLocked": True}, {"removed": 2, "skipped": 0}]
            self.assertEqual(owner.trim_profile_backups(), {"removed": 3, "skipped": 0})
        watcher.stop_lossless_scaling.assert_called_once()
        watcher.launch_lossless_scaling.assert_called_once_with(force=True)

    def test_migration_rebases_private_runtime_and_ownership(self):
        from companion.services.app_data import migrate_app_data
        old = self.root / "LosslessScalingHelper"
        self.manager = ProfileManager(old)
        self.store = AssetStore(str(old))
        runtime, copies, records = self.runtimes(2)
        self.manager.save_config()
        pkg = self.store.import_release_file(str(self.root / "payload.dll"), provider="test",
                                             version="1", source_metadata={})
        new = migrate_app_data(self.root)
        self.assertEqual(new.name, "LSCompanion")
        self.assertFalse(old.exists())
        self.assertEqual(migrate_app_data(self.root), new)
        manager, store = ProfileManager(new), AssetStore(str(new))
        exe = Path(manager.config.lossless_scaling_exe_path)
        self.assertEqual(exe, new / copies[-1].relative_to(old))
        ManagedRuntime(new).bind(manager, exe, store)
        deploy = DeploymentManager(store)
        deploy._select_installation(exe.parent)
        self.assertTrue(deploy.manifest_path.is_file())
        self.assertTrue(deploy.backup_root.is_dir())
        self.assertEqual(Path(store.list_packages()[0]["payload_path"]), new / Path(pkg["payload_path"]).relative_to(old))
        manifest = json.loads(deploy.manifest_path.read_text())
        self.assertTrue(Path(manifest["files"][0]["original_backup"]).is_file())
        self.assertEqual(Path(manifest["installation_root"]), exe.parent)

    def test_pending_recovery_preserves_runtimes_backups_and_baseline(self):
        _, copies, records = self.runtimes(4)
        files = self.generated("game", "config.json", 8)
        pending = records[0][1] / "pending-recovery.json"
        AssetStore._atomic_json(pending, {"previous_manifest": {"files": [
            {"deployed_sha256": files[0].parent.name}]}})
        original = pending.read_bytes()
        self.cleanup()
        self.assertTrue(all(p.is_file() for p in copies))
        self.assertTrue(all(m.is_file() and b.is_dir() for m, b in records))
        self.assertEqual(pending.read_bytes(), original)
        self.assertTrue(files[0].is_file())

    def test_rebuild_generations_keep_only_current_and_previous_backups(self):
        runtime, copies, records = self.runtimes(1)
        exe = copies[0]
        deployment = DeploymentManager(self.store)
        payload = self.root / "payload.dll"
        for index in range(4):
            with patch("companion.services.managed_runtime.bootstrap_directory", return_value=self.root / "bootstrap"):
                runtime.rebuild(exe, self.root / "source/LosslessScaling.exe", self.store)
            deployment.apply(profile_id="game", lossless_scaling_exe=str(exe),
                             files=[dict(relative_path="Lossless.dll", source_path=str(payload))])
            records.append((deployment.manifest_path, deployment.backup_root))
        self.cleanup()
        replaced = list((runtime.root / "installations").glob(".replaced-*"))
        self.assertEqual(len(replaced), 1)
        self.assertTrue(exe.is_file())
        self.assertEqual(sum(manifest.is_file() for manifest, _ in records), 2)
        self.assertTrue(all(manifest.is_file() and backup.is_dir() for manifest, backup in records[-2:]))

    def test_interrupted_transaction_keeps_recovery_baseline_and_old_clones(self):
        _, copies, records = self.runtimes(4)
        files = self.generated("game", "config.json", 8)
        transaction = "1" * 32
        target = str(copies[0].parent)
        journal = self.store.staging / ("deployment-rollback-" + transaction) / "recovery.json"
        AssetStore._atomic_json(journal, {"transaction_id": transaction, "installation_root": target,
                                          "previous_manifest": {"files": [
                                              {"deployed_sha256": files[0].parent.name}]}})
        self.store.audit("deployment_applied", transaction_id=transaction, target=str(copies[-1].parent))
        self.store.audit("deployment_rolled_back", outcome="failed", transaction_id=transaction,
                         target=target, rollback_failures=[{"error": "locked"}])
        self.cleanup()
        self.assertTrue(all(p.is_file() for p in copies))
        self.assertTrue(all(m.is_file() and b.is_dir() for m, b in records))
        self.assertTrue(files[0].is_file())
        self.assertTrue(journal.is_file())

    def test_trim_after_profile_switches_reclaims_completed_rollback_directories(self):
        exe = self.root / "LosslessScaling.exe"
        exe.touch()
        destination = self.root / "addon.ini"
        destination.write_text("original")
        source = self.root / "profile.ini"
        deployment = DeploymentManager(self.store)
        files = [dict(relative_path=destination.name, source_path=str(source))]
        # Simulate journals left by an older release. Only the latest
        # transaction still has an active manifest after switching profiles.
        with patch.object(deployment, "_discard_finished_rollback"):
            for name in ("first", "second"):
                source.write_text(name)
                deployment.apply(profile_id=name, lossless_scaling_exe=str(exe), files=files)
        self.assertEqual(len(list(self.store.staging.glob("deployment-rollback-*"))), 2)

        result = StorageCleanup(self.manager, self.store).trim_profile_backups()
        self.assertEqual(result, {"removed": 2, "skipped": 0})
        self.assertEqual(list(self.store.staging.iterdir()), [])
        self.assertEqual(destination.read_text(), "second")
        self.assertEqual((deployment.originals / destination.name).read_text(), "original")

        source.write_text("third")
        with patch("companion.services.deployment_manager.shutil.rmtree", side_effect=PermissionError):
            deployment.apply(profile_id="third", lossless_scaling_exe=str(exe), files=files)
        finished, = self.store.staging.iterdir()
        self.assertTrue(finished.name.startswith("deployment-finished-"))
        self.assertEqual(StorageCleanup(self.manager, self.store).trim_profile_backups(),
                         {"removed": 1, "skipped": 0})
        self.assertFalse(finished.exists())

    def test_locked_retired_copy_keeps_its_deployment_backups(self):
        _, copies, records = self.runtimes(4)
        service = StorageCleanup(self.manager, self.store)
        original = service._remove

        def remove(path):
            return False if path == copies[0].parent.parent else original(path)

        with patch.object(service, "_running_runtimes", return_value=set()), \
                patch.object(service, "_remove", side_effect=remove):
            service.run()
        self.assertTrue(copies[0].is_file())
        self.assertTrue(records[0][0].is_file())
        self.assertTrue(records[0][1].is_dir())

    def test_partial_runtime_deletion_preserves_identity_and_retries_later(self):
        _, copies, records = self.runtimes(4)
        locked = copies[0].parent / "LosslessScaling.dll"
        original_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == locked:
                raise PermissionError("DLL is locked")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            self.cleanup()
        self.assertTrue((copies[0].parent / ".companion-runtime.json").is_file())
        self.assertTrue(records[0][0].is_file())
        self.assertTrue(records[0][1].is_dir())
        self.cleanup()
        self.assertFalse(copies[0].parent.parent.exists())
        self.assertFalse(records[0][0].exists())
        self.assertFalse(records[0][1].exists())

    def test_invalid_receipt_stops_cleanup_before_any_deletion(self):
        files = self.generated("game", "config.json", 8)
        manifest = self.manifest(files[0].parent.name)
        manifest.write_text("broken JSON")
        with self.assertRaises(ValueError):
            self.cleanup()
        self.assertTrue(all(p.is_file() for p in files))

    def test_original_source_backups_and_unknown_backup_folders_are_preserved(self):
        self.runtimes(4)
        manifest = self.manifest("a" * 64, scope="2" * 64)
        original = self.store.backups / "lossless-scaling/installations" / manifest.parent.name / "originals/Lossless.dll"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"original source engine")
        unknown = self.store.backups / "unknown/user-settings.ini"
        unknown.parent.mkdir()
        unknown.write_text("user settings")
        self.cleanup()
        self.assertTrue(manifest.is_file())
        self.assertEqual(original.read_bytes(), b"original source engine")
        self.assertEqual(unknown.read_text(), "user settings")

    def test_legacy_transaction_backups_are_consolidated_without_removing_originals(self):
        path = self.manifest("a" * 64)
        backup = self.store.backups / "lossless-scaling/installations" / path.parent.name
        original = backup / "originals/Lossless.dll"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"stock engine")
        transaction = backup / ("a" * 32)
        legacy = transaction / "prechange/legacy-addons/old-addon.dll"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"old add-on")
        self.cleanup()
        self.assertFalse(transaction.exists())
        self.assertEqual((backup / "preinsert/legacy-addons/old-addon.dll").read_bytes(), b"old add-on")
        self.assertEqual(original.read_bytes(), b"stock engine")

    def test_legacy_root_history_is_trimmed_but_referenced_original_is_kept(self):
        manifest = self.manifest("a" * 64)
        root = self.store.backups / "lossless-scaling"
        kept = root / ("b" * 32) / "prechange/Lossless.dll"
        unused = root / ("c" * 32) / "prechange/old.dll"
        for path in (kept, unused):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"original DLL")
        data = json.loads(manifest.read_text())
        data["files"][0]["original_backup"] = str(kept)
        AssetStore._atomic_json(manifest, data)
        unknown = root / ("d" * 32) / "my-notes.txt"
        unknown.parent.mkdir()
        unknown.write_text("keep unknown data")
        self.cleanup()
        self.assertEqual(kept.read_bytes(), b"original DLL")
        self.assertFalse(unused.parent.parent.exists())
        self.assertTrue(unknown.is_file())

    @unittest.skipUnless(os.name == "nt", "Windows junction safety")
    def test_windows_junction_is_rejected_before_any_files_are_trimmed(self):
        files = self.generated("game", "config.json", 8)
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "keep.ini"
        sentinel.write_text("user file")
        link = self.store.profiles / "linked"
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
        if result.returncode:
            self.skipTest("This environment cannot create junctions")
        try:
            with self.assertRaises(RuntimeError):
                self.cleanup()
            self.assertTrue(all(p.is_file() for p in files))
            self.assertEqual(sentinel.read_text(), "user file")
        finally:
            link.rmdir()  # Remove the junction itself, never its target.

    def test_linked_directory_cannot_delete_data_outside_storage(self):
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "keep.ini"
        sentinel.write_text("user file")
        link = self.store.profiles / "linked"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Creating symlinks requires developer mode or elevated privileges")
        with self.assertRaises(RuntimeError):
            self.cleanup()
        self.assertEqual(sentinel.read_text(), "user file")

    def test_scheduling_defers_busy_sessions_and_runs_once_per_day(self):
        state = AppState()
        owner = AutomationController(self.manager, state, asset_store=self.store)
        with patch("companion.services.storage_cleanup.StorageCleanup") as factory, \
                patch("companion.services.automation.time.monotonic", return_value=100) as clock:
            for flag in ("is_scaling_active", "update_in_progress", "benchmark_mode_active", "gpu_mapping_in_progress"):
                setattr(state, flag, True)
                owner.maintain_storage()
                setattr(state, flag, False)
            factory.assert_not_called()
            owner.maintain_storage()
            owner.maintain_storage()
            factory.return_value.run.assert_called_once()
            clock.return_value += 86400
            owner.maintain_storage()
            self.assertEqual(factory.return_value.run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
