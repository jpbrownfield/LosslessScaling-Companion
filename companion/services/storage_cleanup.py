"""Bounded retention for Companion-owned history, with deployment roots retained."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import uuid
from collections import Counter

import psutil

from .asset_store import AssetStore, retry_readonly_unlink
from .clean_install import JOURNAL, _check_path
from .managed_runtime import MARKER

logger = logging.getLogger("LSCompanion.StorageCleanup")
PREVIOUS_RUNTIME_LIMIT = 1
CURRENT_AND_PREVIOUS = 2
HEX24 = re.compile(r"[0-9a-f]{24}")
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")


class StorageCleanup:
    """Run under the automation lock while edits, scaling and updates are idle."""

    def __init__(self, profile_manager, store):
        self.manager = profile_manager
        self.store = store
        self.config_root = Path(profile_manager.config_dir).resolve()
        self.roots = (self.config_root, store.root.resolve())
        self.profile_ids = {profile.id for profile in profile_manager.config.profiles}
        self.removed = []
        self.skipped = 0
        self.reasons = Counter()
        self.locked = False

    def _locked(self, path):
        self.locked = True
        self._kept(path, "Locked or inaccessible files")

    def _kept(self, path, reason, *, skipped=True):
        self.skipped += int(skipped)
        self.reasons[reason] += 1
        logger.info("Trim kept %s (%s)", path, reason)

    def _unlink(self, path):
        try:
            path.unlink(missing_ok=True)
        except PermissionError as error:
            retry_readonly_unlink(os.unlink, path, error)

    def _check(self, path):
        path = Path(path).absolute()
        root = next((root for root in self.roots if path != root and path.is_relative_to(root)), None)
        if root is None:
            raise RuntimeError(f"Storage cleanup target is outside Companion storage: {path}")
        _check_path(path, root)
        return path

    def _json(self, path):
        self._check(path)
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"Invalid storage record: {path}")
        return value

    def _children(self, path):
        self._check(path)
        return list(path.iterdir()) if path.is_dir() else []

    def _remove_if_empty(self, directory):
        self._check(directory)
        try:
            directory.rmdir()
        except OSError:
            return False
        self.removed.append(str(directory))
        return True

    def _remove(self, path):
        try:
            self._check(path)
            if path.is_dir():
                app = path / "app"
                marker = app / MARKER
                if marker.is_file() and (HEX24.fullmatch(path.name)
                                        or path.name.startswith(".replaced-")):
                    # Keep ownership proof until the payload is gone. A locked
                    # DLL must not turn a partial deletion into unknown history
                    # that subsequent cleanup passes can no longer recognize.
                    config = app / "LosslessScaling.runtimeconfig.json"
                    payload = [child for child in path.iterdir() if child != app]
                    payload.extend(child for child in app.iterdir() if child not in {marker, config})
                    for child in payload:
                        if child.is_dir():
                            shutil.rmtree(child, onerror=retry_readonly_unlink)
                        else:
                            self._unlink(child)
                    self._unlink(config)
                    self._unlink(marker)
                    app.rmdir()
                    path.rmdir()
                else:
                    shutil.rmtree(path, onerror=retry_readonly_unlink)
            else:
                self._unlink(path)
            self.removed.append(str(path))
            return True
        except OSError:
            self._locked(path)
            return False

    @staticmethod
    def _newest(paths):
        return sorted(paths, key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)

    def _manifests(self):
        base = self.store.deployments / "lossless-scaling"
        paths = []
        legacy = base / "active-manifest.json"
        self._check(legacy)
        if legacy.is_file():
            paths.append(legacy)
        for directory in self._children(base / "installations"):
            if HEX64.fullmatch(directory.name) and directory.is_dir():
                path = directory / "active-manifest.json"
                if path.is_file():
                    paths.append(path)
        records = []
        for path in paths:
            data = self._json(path)
            if (data.get("schema_version") != 1 or data.get("target") != "lossless-scaling"
                    or not isinstance(data.get("files"), list)):
                raise ValueError(f"Unrecognized deployment manifest: {path}")
            records.append((path, data))
        return records

    def _references(self, records, recoveries):
        hashes, profiles = set(), set()
        self._backup_references = set()
        self._package_sources = set()
        self._package_paths = set()
        self._legacy_hashes = set()
        documents = [data for _, data in records]
        for profile_id in self.profile_ids:
            path = self.store.profiles / profile_id / "manifest.json"
            self._check(path)
            if path.is_file():
                documents.append(self._json(path))
        # Recovery must retain its baseline as well as its original DLLs.
        for path in recoveries:
            previous = self._json(path).get("previous_manifest")
            if not isinstance(previous, dict):
                raise ValueError("Unrecognized recovery references; storage was preserved")
            documents.append(previous)
        for document in documents:
            if not isinstance(document, dict) or not isinstance(document.get("files", []), list):
                raise ValueError("Invalid deployment references; storage was preserved")
            if document.get("profile_id"):
                profiles.add(document["profile_id"])
            if document.get("legacy_addon_backup"):
                self._backup_references.add(Path(document["legacy_addon_backup"]).resolve())
            for entry in document.get("files", []):
                if not isinstance(entry, dict):
                    raise ValueError("Invalid deployment entry; storage was preserved")
                if entry.get("original_backup"):
                    self._backup_references.add(Path(entry["original_backup"]).resolve())
                digest = entry.get("deployed_sha256") or entry.get("sha256")
                if not isinstance(digest, str) or not HEX64.fullmatch(digest):
                    raise ValueError("Unrecognized deployment fingerprint; storage was preserved")
                hashes.add(digest)
                source_path = Path(entry["source_path"]) if entry.get("source_path") else None
                if entry.get("source_package"):
                    self._package_sources.add(str(entry["source_package"]))
                elif not (source_path and source_path.is_absolute() and source_path.is_file()):
                    # Only fall back to matching content across versions when
                    # the deployment does not identify an available source.
                    self._legacy_hashes.add(digest)
                if source_path:
                    self._package_paths.add(source_path)
        return hashes, profiles

    def _finished_deployment_receipts(self):
        audit = self._check(self.store.logs / "security-audit.jsonl")
        try:
            with audit.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        receipt = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(receipt, dict):
                        continue
                    event = receipt.get("event")
                    applied = event in ("deployment_applied", "deployment_recovered") and receipt.get("outcome") == "success"
                    rolled_back = (event == "deployment_rolled_back" and receipt.get("rollback_failures") == []
                                   and receipt.get("recovery_directory") is None)
                    transaction, root = receipt.get("transaction_id"), receipt.get("target")
                    if (applied or rolled_back) and isinstance(transaction, str) and isinstance(root, str):
                        yield transaction, root
        except (OSError, UnicodeError):
            return  # Without a receipt, an unmatched journal still protects its snapshots.

    def _recoveries(self, records, *, manual=False):
        pending = list(self.store.backups.rglob("pending-recovery.json"))
        journals = list(self.store.staging.glob("deployment-rollback-*/recovery.json"))
        if not journals:
            return pending + journals, []

        # Older releases could leave a journal after the manifest was committed.
        # A later profile activation replaces the manifest, so also check the
        # durable receipts for the exact transaction and installation.
        outstanding = {self._json(path).get("transaction_id") for path in pending}
        staged = {}
        for path in journals:
            data = self._json(path)
            transaction = path.parent.name.removeprefix("deployment-rollback-")
            root = data.get("installation_root")
            if transaction in outstanding:
                pending.append(path)
            elif (HEX32.fullmatch(transaction) and data.get("transaction_id") == transaction
                    and isinstance(root, str) and root):
                staged[(transaction, root)] = path
            else:
                pending.append(path)
        finished = []
        for _, manifest in records:
            key = (manifest.get("transaction_id"), manifest.get("installation_root"))
            if key in staged:
                finished.append(staged.pop(key).parent)

        if manual and staged:
            # Logs rotate. A later completed deployment to the same private
            # installation supersedes an orphan rollback even without its log.
            # Explicit pending-recovery records were excluded from staged above.
            installs = self.config_root / "runtime/lossless-scaling/installations"
            for manifest_path, manifest in records:
                app = Path(manifest.get("installation_root") or "")
                if (app.name != "app" or app.parent.parent != installs or not HEX24.fullmatch(app.parent.name)
                        or not HEX32.fullmatch(str(manifest.get("transaction_id")))):
                    continue
                for key, journal in list(staged.items()):
                    if Path(key[1]) == app and manifest_path.stat().st_mtime_ns > journal.stat().st_mtime_ns:
                        finished.append(staged.pop(key).parent)

        if staged:
            for key in self._finished_deployment_receipts():
                if key in staged:
                    finished.append(staged.pop(key).parent)
                    if not staged:
                        break
        return pending + list(staged.values()), finished

    @staticmethod
    def _windows_ls_pids():
        """Enumerate executable names without opening unrelated protected processes."""
        import ctypes
        from ctypes import wintypes as w

        class ProcessEntry(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                        ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                        ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                        ("name", w.WCHAR * 260)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        snapshot = kernel.CreateToolhelp32Snapshot
        snapshot.argtypes, snapshot.restype = [w.DWORD, w.DWORD], w.HANDLE
        first, advance = kernel.Process32FirstW, kernel.Process32NextW
        for method in (first, advance):
            method.argtypes, method.restype = [w.HANDLE, ctypes.POINTER(ProcessEntry)], w.BOOL
        kernel.CloseHandle.argtypes = [w.HANDLE]
        handle = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = []
            entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
            more = first(handle, ctypes.byref(entry))
            while more:
                if entry.name.casefold() == "losslessscaling.exe":
                    result.append(entry.pid)
                more = advance(handle, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ctypes.WinError(ctypes.get_last_error())
            return result
        finally:
            kernel.CloseHandle(handle)

    def _running_runtimes(self):
        running = set()
        try:
            if os.name == "nt":
                pids = self._windows_ls_pids()
            else:
                pids = [p.pid for p in psutil.process_iter() if p.name().casefold() == "losslessscaling.exe"]
            for pid in pids:
                try:
                    executable = Path(psutil.Process(pid).exe()).resolve()
                    if executable.name.casefold() != "losslessscaling.exe":
                        return None
                    running.add(executable.parent.parent)
                except psutil.NoSuchProcess:
                    continue
                except (psutil.AccessDenied, OSError):
                    return None  # An uninspectable process might own an older copy.
        except (psutil.Error, OSError):
            return None
        return running

    def _runtime_record(self, directory, runtime):
        record = self._json(directory / "app" / MARKER)
        if (record.get("schema") != 1 or Path(record.get("root", "")).resolve() != runtime.root
                or Path(record.get("settings", "")).resolve() != runtime.settings
                or not HEX24.fullmatch(str(record.get("fingerprint", "")))):
            raise ValueError("Unrecognized runtime history")
        generation = record.get("deploymentGeneration")
        if generation is not None and not HEX32.fullmatch(str(generation)):
            raise ValueError("Unrecognized runtime generation")
        return record

    def _retire_runtimes(self, records, *, manual=False):
        runtime = getattr(self.manager, "managed_runtime", None)
        if runtime is None or runtime.root != self.config_root / "runtime/lossless-scaling":
            installs = self.config_root / "runtime/lossless-scaling/installations"
            if installs.is_dir() and any(installs.iterdir()):
                self._kept(installs, "Current private installation could not be identified")
            return records
        running = self._running_runtimes()
        if running is None:
            self._kept(runtime.root, "Could not identify all running Lossless Scaling copies")
            return records
        running = {directory for directory in running if directory.parent == runtime.root / "installations"}
        current = Path(self.manager.config.lossless_scaling_exe_path).resolve()
        runtime.validate(current)
        current_directory = current.parent.parent
        candidates, metadata = [], {}
        unidentified = set()
        for directory in self._children(runtime.root / "installations"):
            if not directory.is_dir():
                continue
            # Under the automation lock no prepare operation can be in progress.
            if manual and re.fullmatch(r"\.preparing-[a-f0-9]{32}", directory.name):
                self._remove(directory)
                continue
            if not (HEX24.fullmatch(directory.name)
                    or (directory.name.startswith(".replaced-") and HEX32.fullmatch(directory.name[10:]))):
                self._kept(directory, "Unrecognized or incomplete installation")
                continue
            try:
                self._check(directory)
                metadata[directory] = self._runtime_record(directory, runtime)
                if directory != current_directory and directory not in running:
                    candidates.append(directory)
            except (OSError, ValueError):
                if directory in running or directory == current_directory or not self._remove_if_empty(directory):
                    self._kept(directory, "Installation ownership could not be verified")
                    unidentified.add(directory)
                continue
        # The most recent successful deployment for each saved profile is a
        # reference to a warm installation. Profiles may share one directory.
        retained = {current_directory, *running}
        current_build = metadata.get(current_directory, {}).get("fingerprint")
        for profile_id in self.profile_ids:
            path = self.store.profiles / profile_id / "manifest.json"
            if not path.is_file():
                continue
            manifest = self._json(path)
            app = Path(manifest.get("installation_root") or "")
            info = metadata.get(app.parent, {})
            if (app.name == "app" and info.get("binarySet") and info.get("fingerprint") == current_build
                    and not app.parent.name.startswith(".replaced-")):
                retained.add(app.parent)
        history = [path for path in candidates if path.name.startswith(".replaced-")
                   or metadata[path]["fingerprint"] != current_build or not metadata[path].get("binarySet")]
        retained.update(self._newest(history)[:PREVIOUS_RUNTIME_LIMIT])
        if any(directory not in metadata for directory in retained):
            return records
        for directory in running - {current_directory}:
            self._kept(directory, "Older installation still running", skipped=False)
        for directory in candidates:
            if directory not in retained and not self._remove(directory):
                retained.add(directory)
        if any(directory.name.startswith(".replaced-") for directory in unidentified):
            return records  # The original deployment path of a renamed copy is unknown.
        # A rebuild keeps the same executable path but changes deployment
        # generation. Retain backups for each surviving copy's generation.
        keys = set()
        for directory in retained:
            if directory not in metadata:
                return records  # Incomplete identity: keep all ownership records.
            original_app = directory / "app"
            if directory.name.startswith(".replaced-"):
                try:
                    settings = self._json(original_app / "LosslessScaling.runtimeconfig.json")
                except OSError:
                    return records  # A partially removed, locked copy still owns its backups.
                hook = settings.get("runtimeOptions", {}).get("configProperties", {}).get("STARTUP_HOOKS", "")
                original_app = Path(hook).parent.parent.parent
                if (original_app.name != "app" or original_app.parent.parent != runtime.root / "installations"
                        or not HEX24.fullmatch(original_app.parent.name)):
                    return records
            identity = os.path.normcase(str(original_app))
            generation = metadata[directory].get("deploymentGeneration")
            if generation:
                identity += "\0" + generation
            keys.add(hashlib.sha256(identity.encode("utf-8")).hexdigest())
        remaining = []
        for path, manifest in records:
            app = Path(manifest.get("installation_root") or "").absolute()
            owned = (app.name == "app" and app.parent.parent == runtime.root / "installations"
                     and HEX24.fullmatch(app.parent.name) and HEX64.fullmatch(path.parent.name))
            if not owned or app.parent in unidentified or path.parent.name in keys:
                remaining.append((path, manifest))
                continue
            backup = self.store.backups / "lossless-scaling/installations" / path.parent.name
            if backup.exists() and not self._remove(backup):
                remaining.append((path, manifest))
            elif not self._remove(path.parent):
                remaining.append((path, manifest))
        return remaining

    def _generated(self, protected, deployed_profiles, *, history_only=False):
        for folder in self._children(self.store.profiles):
            if not folder.is_dir():
                continue
            self._check(folder)
            active = folder.name in self.profile_ids or folder.name in deployed_profiles
            revisions, by_filename = [], {}
            for revision in self._children(folder / "generated"):
                if not HEX64.fullmatch(revision.name) or not revision.is_dir():
                    continue
                files = self._children(revision)
                if not files or any(not path.is_file() or AssetStore.sha256(path) != revision.name for path in files):
                    continue
                revisions.append(revision)
                for path in files:
                    by_filename.setdefault(path.name, []).append(revision)
            retained = {path for path in revisions if path.name in protected}
            if active or history_only:
                for paths in by_filename.values():
                    retained.update(self._newest(paths)[:CURRENT_AND_PREVIOUS])
            for revision in revisions:
                if revision not in retained:
                    self._remove(revision)
            if not active and not history_only:
                manifest = folder / "manifest.json"
                if manifest.is_file() and self._json(manifest).get("profile_id") == folder.name:
                    self._remove(manifest)
                for path in (folder / "generated", folder):
                    if path.is_dir() and not any(path.iterdir()):
                        path.rmdir()

    def _profile_snapshots(self, deployed_profiles):
        live = self.profile_ids | deployed_profiles
        for path in self._children(self.config_root / "profile-settings"):
            if path.suffix == ".json" and path.stem not in live and path.is_file():
                data = self._json(path)
                if data.get("owner") == "LSCompanion.ProfileSettings" and data.get("profileId") == path.stem:
                    self._remove(path)
        for folder in self._children(self.config_root / "addon-configs"):
            if folder.name in live or folder.name == "default" or not folder.is_dir():
                continue
            path = folder / "config.json"
            if path.is_file():
                data = self._json(path)
                if isinstance(data.get("global"), dict) and isinstance(data.get("addons"), dict):
                    self._remove(path)
            if not any(folder.iterdir()):
                folder.rmdir()

    def _reshade_history(self, protected):
        # Presets, user imports, selected shader packages and the library itself
        # are never cleanup targets. Only recognized generated history is.
        for folder in self._children(self.config_root / "reshade-profiles"):
            if not folder.is_dir():
                continue
            backups = []
            for path in self._children(folder / "default-refresh-backups"):
                if HEX32.fullmatch(path.name) and path.is_dir():
                    record = path / "profile.json"
                    if record.is_file() and self._json(record).get("id") == folder.name:
                        backups.append(path)
            # The current preset lives outside this backup directory.
            for path in self._newest(backups)[1:]:
                self._remove(path)
            snapshots = [path for path in self._children(folder / ".resolved")
                         if path.suffix == ".ini" and HEX64.fullmatch(path.stem) and path.is_file()
                         and AssetStore.sha256(path) == path.stem]
            for path in self._newest(snapshots)[CURRENT_AND_PREVIOUS:]:
                if path.stem not in protected:
                    self._remove(path)

    def _packages(self):
        from .addon_host import addon_version_key
        from . import amd_nr, sm86_sr

        config = self.manager.config
        pins = {("ls-addon-manager", config.addon_manager.version),
                (amd_nr.PROVIDER, amd_nr.VERSION), (sm86_sr.PROVIDER, sm86_sr.VERSION)}
        bundled = {(p.PROVIDER, p.VERSION, p.ARCHIVE_SHA256) for p in (amd_nr, sm86_sr)}
        # Manual DLLs, presets and add-on model paths may point into any version.
        source_paths = self._package_paths | self._backup_references
        values = [config.model_dump(mode="json")]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str):
                path = Path(os.path.normpath(value))
                if path.is_relative_to(self.store.packages):
                    source_paths.add(path)
        for profile in config.profiles:
            graphics = profile.graphics
            pins.update({("special-k", graphics.special_k.version),
                         ("lossless-proxy", graphics.lossless_proxy.version),
                         ("dlss5-feeder", graphics.neural_render.package.version)})

        for provider in self._children(self.store.packages):
            if not provider.is_dir():
                continue
            versions = {}
            for directory in list(provider.glob("*/*")):
                if not directory.is_dir() or not HEX64.fullmatch(directory.name):
                    continue
                receipt = directory / "package.json"
                version = directory.parent.name
                try:
                    record = self._json(receipt)
                except (ValueError, OSError):
                    if self._remove_if_empty(directory):
                        self._remove_if_empty(directory.parent)
                    else:
                        self._kept(directory, "Missing or unreadable package receipt")
                    continue
                if (record.get("schema_version") != 1 or record.get("provider") != provider.name
                        or record.get("version") != version or not HEX64.fullmatch(directory.name)
                        or record.get("archive_sha256") != directory.name
                        or Path(record.get("payload_path") or "").resolve() != directory / "payload"
                        or not isinstance(record.get("files"), list) or not record["files"]
                        or not (directory / "payload").is_dir()):
                    self._kept(directory, "Package receipt does not match its folder")
                    continue
                entries = record["files"]
                if any(not isinstance(f, dict) or not isinstance(f.get("relative_path"), str)
                       or (f.get("architecture") is not None and not isinstance(f["architecture"], str))
                       or not HEX64.fullmatch(str(f.get("sha256"))) for f in entries):
                    self._kept(directory, "Unrecognized package inventory")
                    continue
                payload = directory / "payload"
                inventory = {p.relative_to(payload).as_posix(): p.stat().st_size
                             for p in payload.rglob("*") if p.is_file()}
                if ({p.name for p in directory.iterdir()} != {"package.json", "payload"}
                        or inventory != {f["relative_path"]: f.get("size") for f in entries}):
                    self._kept(directory, "Package files differ from their receipt")
                    continue
                source = record.get("source")
                verification = source.get("verification") if isinstance(source, dict) else None
                trusted = isinstance(verification, dict) and verification.get("publisher_digest_verified") is True
                versions.setdefault(version, []).append((directory, entries, trusted))
            shared = provider.name in {"reshade", "ls-addon-manager"}
            limit = 1 if shared else CURRENT_AND_PREVIOUS
            if sum(map(len, versions.values())) <= limit:
                continue
            intact = {}
            for version, builds in versions.items():
                for directory, entries, trusted in builds:
                    if all(AssetStore.sha256(directory / "payload" / f["relative_path"]) == f["sha256"]
                           for f in entries):
                        intact.setdefault(version, []).append((directory, entries, trusted))
                    else:
                        self._kept(directory, "Package content hash changed")
            def version_key(version):
                key = addon_version_key(version)
                if key[0]:
                    return key, version
                # Some providers use integer build numbers or dated releases.
                return (0, tuple((1, int(part)) if part.isdigit() else (0, part.casefold())
                                 for part in re.split(r"(\d+)", version))), version

            newest = sorted(intact, key=version_key, reverse=True)[:limit]
            if provider.name == "ls-addon-manager" and config.addon_manager.version in intact:
                newest = [config.addon_manager.version]
            for version, builds in intact.items():
                pinned = (provider.name, version) in pins
                keep_builds = limit if len(intact) == 1 else 1
                if version not in newest and not pinned:
                    keep_builds = 0
                # A release may contain distinct tool architectures or deployment recipes.
                # Rank builds within the same payload layout, preferring verified publishers.
                by_layout = Counter()
                for directory, entries, trusted in sorted(builds, key=lambda b: (
                        b[2], (b[0] / "package.json").stat().st_mtime_ns, b[0].name), reverse=True):
                    layout = frozenset((f["relative_path"], f.get("architecture")) for f in entries)
                    by_layout[layout] += 1
                    if by_layout[layout] <= keep_builds:
                        if pinned and version not in newest:
                            self._kept(directory, "Older version selected by configuration", skipped=False)
                        continue
                    if ((provider.name, version, directory.name) in bundled
                            or (not shared and directory.relative_to(self.store.packages).as_posix() in self._package_sources)
                            or any(p.is_relative_to(directory) for p in source_paths)
                            or (not shared and any(f["sha256"] in self._legacy_hashes for f in entries))):
                        self._kept(directory, "Package required by a profile, deployment or bundled component", skipped=False)
                        continue
                    self._retire_cache(directory, self.store.staging)
                version_dir = provider / version
                if not any(version_dir.iterdir()):
                    version_dir.rmdir()

    def _installers(self):
        from ..version import companion_release_allowed, companion_release_key, current_version
        from .self_update import INSTALLER_NAME

        current = companion_release_key(current_version())
        if current is None:
            return
        candidates = {}
        for directory in self._children(self.config_root / "updates"):
            key = companion_release_key(directory.name)
            receipt = directory / "update.json"
            if key is None or not receipt.is_file():
                continue
            try:
                data = self._json(receipt)
            except (ValueError, OSError):
                self._kept(directory, "Missing or unreadable installer receipt")
                continue
            installer = directory / INSTALLER_NAME
            if (data.get("version") == directory.name and data.get("filename") == INSTALLER_NAME
                    and data.get("releaseChannel") in {"full", "beta"}
                    and HEX64.fullmatch(str(data.get("sha256"))) and installer.is_file()
                    and {p.name for p in directory.iterdir()} <= {INSTALLER_NAME, "update.json", "install.log"}):
                candidates[directory] = (key, data["sha256"])
        retained_rollback = retained_update = False
        for directory in sorted(candidates, key=lambda p: candidates[p][0], reverse=True):
            key, digest = candidates[directory]
            if key == current:
                continue
            if AssetStore.sha256(directory / INSTALLER_NAME) != digest:
                self._kept(directory, "Installer content hash changed")
                continue
            if key < current and not retained_rollback:
                retained_rollback = True
                continue
            if (key > current and not retained_update and companion_release_allowed(
                    directory.name, include_beta=self.manager.config.include_beta_versions)):
                retained_update = True
                continue
            self._retire_cache(directory, self.config_root / "updates")

    def _retire_cache(self, directory, staging):
        # First take the complete version out of the resolver's search path.
        # A locked DLL can then be retried without exposing a partial package.
        pending = staging / ("trim-pending-" + uuid.uuid4().hex)
        self._check(pending)
        pending.mkdir()
        marker = pending / ".companion-trim"
        marker.write_text(pending.name, encoding="ascii")
        try:
            self._check(directory)
            directory.rename(pending / "payload")
        except OSError:
            self._locked(directory)
        self._finish_cache_removal(pending)

    def _finish_cache_removal(self, pending):
        marker = pending / ".companion-trim"
        payload = pending / "payload"
        if (not marker.is_file() or marker.read_bytes() != pending.name.encode("ascii")
                or any(p not in (marker, payload) for p in self._children(pending))):
            return
        if not payload.exists() or self._remove(payload):
            marker.unlink()
            pending.rmdir()

    def trim_profile_backups(self):
        if self.manager.repair_session or (self.config_root / JOURNAL).exists():
            raise RuntimeError("Finish the settings reset or repair before trimming.")
        self.run(manual=True)
        result = {"removed": len(self.removed), "skipped": self.skipped}
        if self.locked:
            result["retryLocked"] = True
        if self.reasons:
            result["retentionReasons"] = dict(self.reasons)
        return result

    def run(self, *, manual=False):
        if self.manager.repair_session or (self.config_root / JOURNAL).exists():
            return []
        # Validate all roots before walking them; never follow a junction while
        # reading references or removing a supposedly owned subtree.
        for path in (self.store.backups, self.store.deployments, self.store.profiles, self.store.staging,
                     self.store.packages, self.config_root / "updates",
                     self.config_root / "profile-settings", self.config_root / "addon-configs",
                     self.config_root / "reshade-profiles", self.config_root / "runtime/lossless-scaling/installations"):
            self._check(path)
        records = self._manifests()
        recoveries, finished = self._recoveries(records, manual=manual)
        protected, deployed_profiles = self._references(records, recoveries)
        if recoveries and not manual:
            for journal in recoveries:
                self._kept(journal, "Deployment recovery pending")
        if manual or not recoveries:
            for directory in finished:
                self._retire_cache(directory, self.store.staging)
            for directory in self.store.staging.glob("deployment-finished-*"):
                if HEX32.fullmatch(directory.name.removeprefix("deployment-finished-")) and directory.is_dir():
                    self._remove(directory)
            records = self._retire_runtimes(records, manual=manual)
            if manual:
                # A recovery protects its own snapshots. Once its entire private
                # clone is retired there is no destination left to restore.
                installs = self.config_root / "runtime/lossless-scaling/installations"
                remaining = []
                for journal in recoveries:
                    if not journal.exists():
                        continue  # Its generation's backup was retired above.
                    data = self._json(journal)
                    app = Path(data.get("installation_root") or "")
                    transaction = data.get("transaction_id")
                    if (app.name == "app" and app.parent.parent == installs
                            and HEX24.fullmatch(app.parent.name) and not app.parent.exists()
                            and isinstance(transaction, str) and HEX32.fullmatch(transaction)
                            and journal.parent == self.store.staging / ("deployment-rollback-" + transaction)):
                        self._retire_cache(journal.parent, self.store.staging)
                    else:
                        remaining.append(journal)
                recoveries = remaining
            protected, deployed_profiles = self._references(records, recoveries)
            for staging in (self.store.staging, self.config_root / "updates"):
                for pending in staging.glob("trim-pending-*"):
                    if pending.is_dir() and HEX32.fullmatch(pending.name.removeprefix("trim-pending-")):
                        self._finish_cache_removal(pending)
            self._packages()
            self._installers()
        if not manual and not recoveries:
            from .deployment_manager import DeploymentManager
            scopes = {self.store.backups / "lossless-scaling"} if records else set()
            for path, _ in records:
                directory = self.store.backups / "lossless-scaling"
                if HEX64.fullmatch(path.parent.name):
                    directory = directory / "installations" / path.parent.name
                scopes.add(directory)
            for directory in scopes:
                self._check(directory)
                manager = DeploymentManager(self.store)
                manager.backup_root = directory
                manager.originals, manager.preinsert = directory / "originals", directory / "preinsert"
                manager._consolidate_transaction_backups(self._backup_references)
        self._generated(protected, deployed_profiles, history_only=manual)
        if not manual:
            self._profile_snapshots(deployed_profiles)
        self._reshade_history(protected)
        if self.removed:
            self.store.audit("storage_history_trimmed", removed_count=len(self.removed))
        return list(self.removed)
