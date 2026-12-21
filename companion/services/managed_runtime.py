"""Private, copy-once LS installations. The discovered installation is read-only."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

from .asset_store import AssetStore

MARKER = ".companion-runtime.json"
BOOTSTRAP_FILES = ("LSC_StartupHook.dll", "LSC_RuntimeIsolation.dll")
PROXY_NAMES = {"dxgi.dll", "d3d11.dll", "d3d12.dll", "d3d9.dll", "dinput8.dll", "version.dll", "winmm.dll", "opengl32.dll"}
logger = logging.getLogger("LSCompanion.Runtime")


def native_settings_path() -> Path:
    # This is a source to import once, never a writable target.
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "Lossless Scaling/Settings.xml"


def assert_private_settings(path: Path) -> None:
    candidate = Path(path).resolve()
    if candidate == native_settings_path().resolve() or candidate.parent == native_settings_path().resolve().parent:
        raise RuntimeError("Companion cannot write the live Lossless Scaling settings; initialize the managed runtime")


def bootstrap_directory() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "tools/runtime-isolation"
    return Path(__file__).resolve().parents[2] / "build/native/runtime-isolation"


class ManagedRuntime:
    def __init__(self, config_dir: Path):
        self.root = Path(config_dir).resolve() / "runtime/lossless-scaling"
        self.local = self.root / "data/LocalAppData"
        self.roaming = self.root / "data/RoamingAppData"
        self.settings = self.local / "Lossless Scaling/Settings.xml"

        self._pending_bootstrap = None

    def _installation(self, source_hashes, fingerprint, preferred, binary_set):
        """Reuse existing paths so installation-scoped deployment keys stay valid."""
        installs = self.root / "installations"
        key = hashlib.sha256((fingerprint + binary_set).encode()).hexdigest()[:24] if binary_set else fingerprint
        default = installs / key
        if not installs.is_dir():
            return default
        candidates = [Path(preferred).absolute().parent.parent] if preferred else []
        candidates.append(default)
        candidates.extend(sorted(installs.iterdir(), key=lambda p: p.stat().st_mtime_ns, reverse=True))
        for folder in dict.fromkeys(candidates):
            if folder.parent != installs or not re.fullmatch(r"[a-f0-9]{24}", folder.name):
                continue
            app = folder / "app"
            if app.resolve() != app or not (app / "LosslessScaling.exe").is_file():
                continue
            try:
                record = json.loads((app / MARKER).read_text(encoding="utf-8"))
                # Earlier versions included the two shipped DLLs in this hash.
                old = source_hashes + "".join(record["bootstrapHashes"][name] for name in BOOTSTRAP_FILES)
                legacy = hashlib.sha256(old.encode()).hexdigest()[:24]
                if binary_set and record.get("binarySet") != binary_set:
                    continue
                if record["fingerprint"] in (fingerprint, legacy):
                    return folder
            except (OSError, ValueError, KeyError, TypeError):
                continue
        # A manual rebuild may have reused this path for a different LS build.
        return default if not default.exists() else installs / uuid.uuid4().hex[:24]

    @staticmethod
    def _recover_bootstrap(app, record):
        """The marker commits both DLLs. Undo interrupted replacements before validation."""
        private = app / ".companion/bootstrap"
        if private.resolve() != private:
            raise RuntimeError("Linked isolation directory is not supported")
        for name in BOOTSTRAP_FILES:
            target = private / name
            backup = private / (name + ".previous")
            if not backup.exists():
                continue
            expected = record["bootstrapHashes"][name]
            if target.is_file() and AssetStore.sha256(target) == expected:
                backup.unlink()
            elif backup.resolve() == backup and AssetStore.sha256(backup) == expected:
                os.replace(backup, target)
            else:
                raise RuntimeError(f"Cannot recover isolation component {name}")

    def refresh_bootstrap(self, executable):
        if self._pending_bootstrap is None:
            return
        bootstrap, fingerprint, hashes = self._pending_bootstrap
        record = self.validate(executable)
        app = executable.parent
        private = app / ".companion/bootstrap"
        updated = {**record, "bootstrapHashes": hashes, "fingerprint": fingerprint}
        with tempfile.TemporaryDirectory(dir=private.parent) as temp:
            staging = Path(temp)
            changed = [name for name in BOOTSTRAP_FILES if hashes[name] != record["bootstrapHashes"][name]]
            for name in changed:
                shutil.copy2(bootstrap / name, staging / name)
                if AssetStore.sha256(staging / name) != hashes[name]:
                    raise RuntimeError(f"Isolation component changed during update: {name}")
            AssetStore._atomic_json(staging / MARKER, updated)
            try:
                for name in changed:
                    target = private / name
                    backup = private / (name + ".previous")
                    target.rename(backup)
                    os.replace(staging / name, target)
                os.replace(staging / MARKER, app / MARKER)
            except Exception:
                self._recover_bootstrap(app, record)
                raise
        self._recover_bootstrap(app, updated)
        self._pending_bootstrap = None
        logger.info("Updated isolation components in place: %s", app)

    def prepare(self, source_exe: Path, store: AssetStore, *, seed_settings: Path | None = None,
                bootstrap: Path | None = None, rebuild_executable: Path | None = None,
                fresh_settings: bool = False, preferred_executable: str | None = None,
                binary_set: str | None = None) -> Path:
        source_exe = Path(source_exe).resolve(strict=True)
        started = time.monotonic()
        logger.info("Managed LS initialization: source=%s; private settings=%s; rebuild=%s",
                    source_exe, self.settings, rebuild_executable is not None)
        source = source_exe.parent
        if source_exe.name.casefold() != "losslessscaling.exe" or source.is_relative_to(self.root):
            raise RuntimeError("A real source LS installation outside the managed runtime is required")
        bootstrap = bootstrap or bootstrap_directory()
        for name in BOOTSTRAP_FILES:
            if not (bootstrap / name).is_file():
                raise RuntimeError(f"Runtime isolation component {name} is missing; rebuild or reinstall Companion")
        runtime_config = source / "LosslessScaling.runtimeconfig.json"
        if not runtime_config.is_file():
            raise RuntimeError("This LS build has no supported .NET startup-hook runtime configuration")
        options = json.loads(runtime_config.read_text(encoding="utf-8-sig")).get("runtimeOptions", {})
        if options.get("configProperties", {}).get("System.StartupHookProvider.IsSupported") is False:
            raise RuntimeError("This LS build disables the startup hook needed for private settings")

        # Recover stock bytes into the clone from existing ownership records,
        # including users whose source already contains our engine wrapper.
        from .deployment_manager import DeploymentManager
        # The live store may be bound to the clone. Source ownership must be
        # read independently, without treating the source as a mutation target.
        previous = DeploymentManager(AssetStore(str(store.root)))
        manifest = previous._read_manifest(str(source_exe))
        originals = {item["relative_path"].replace("\\", "/"): item.get("original_backup")
                     for item in manifest.get("files", [])}
        recorded_engine = originals.get("Lossless.dll")
        if recorded_engine and not Path(recorded_engine).is_file():
            raise RuntimeError("The recorded original LS engine backup is missing; verify the source installation before cloning")
        engine = Path(originals.get("Lossless.dll") or source / "Lossless_original.dll")
        if not engine.is_file():
            engine = source / "Lossless.dll"
        if not engine.is_file() or not (source / "LosslessScaling.dll").is_file():
            raise RuntimeError("The source LS installation is incomplete")
        identities = [source_exe, source / "LosslessScaling.dll", engine, runtime_config]
        source_hashes = "".join(AssetStore.sha256(path) for path in identities)
        fingerprint = hashlib.sha256(source_hashes.encode()).hexdigest()[:24]
        directory = self._installation(source_hashes, fingerprint, preferred_executable, binary_set)
        self._bootstrap = bootstrap
        self._pending_bootstrap = None
        replaced = None
        generation = uuid.uuid4().hex if fresh_settings else None
        if rebuild_executable is not None:
            current = Path(rebuild_executable).absolute()
            directory = current.parent.parent
            if (current != current.resolve() or directory.parent != self.root / "installations"
                    or not re.fullmatch(r"[0-9a-f]{24}", directory.name)
                    or current.parent.name != "app" or current.name != "LosslessScaling.exe"):
                raise RuntimeError("Recovery is restricted to a managed installation directory")
            record = json.loads((current.parent / MARKER).read_text(encoding="utf-8"))
            if (Path(record.get("root", "")).resolve() != self.root
                    or Path(record.get("source", "")).resolve() != source_exe
                    or Path(record.get("settings", "")).resolve() != self.settings):
                raise RuntimeError("Managed runtime recovery identity is invalid")
            generation = uuid.uuid4().hex
            replaced = directory.with_name(".replaced-" + generation)
        app = directory / "app"
        executable = app / "LosslessScaling.exe"
        if rebuild_executable is not None or not executable.is_file():
            logger.info("Preparing clean LS program files: fingerprint=%s; destination=%s", fingerprint, app)
            staging = self.root / "installations" / (".preparing-" + uuid.uuid4().hex)
            staging.mkdir(parents=True)
            clone = staging / "app"
            clone.mkdir()
            for item in source.rglob("*"):
                relative = item.relative_to(source)
                parts = [part.casefold() for part in relative.parts]
                if item.is_symlink() or getattr(item.lstat(), "st_file_attributes", 0) & 0x400:
                    raise RuntimeError(f"LS source contains a linked path: {relative}")
                if (parts[0] in {"addons", "logs", "reshade-shaders", "companion-runtimes", ".companion-special-k", ".companion"}
                        or relative.as_posix() in originals or parts[-1] == "lossless_original.dll"
                        or (len(parts) == 1 and (parts[0] in PROXY_NAMES or item.suffix.casefold() in {".log", ".ini", ".bak"}))):
                    continue
                target = clone / relative
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                elif item.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
            shutil.copy2(engine, clone / "Lossless.dll")
            private = clone / ".companion/bootstrap"
            private.mkdir(parents=True)
            for name in BOOTSTRAP_FILES:
                shutil.copy2(bootstrap / name, private / name)
            # Force hook support only in our private copy of the runtime config.
            options.setdefault("configProperties", {})["System.StartupHookProvider.IsSupported"] = True
            options["configProperties"]["STARTUP_HOOKS"] = str(app / ".companion/bootstrap/LSC_StartupHook.dll")
            (clone / runtime_config.name).write_text(json.dumps({"runtimeOptions": options}, indent=2), encoding="utf-8")
            if rebuild_executable is not None:
                # Keep user configuration byte-for-byte. Runtime metadata and
                # add-on manifests are regenerated with the program files.
                for item in app.rglob("*"):
                    relative = item.relative_to(app)
                    if item.is_symlink() or getattr(item.lstat(), "st_file_attributes", 0) & 0x400:
                        raise RuntimeError(f"Managed LS contains a linked path: {relative}")
                    if (item.is_file() and ".companion" not in {part.casefold() for part in relative.parts}
                            and item.suffix.casefold() in {".ini", ".bak", ".cfg", ".conf", ".toml", ".yaml", ".yml", ".xml", ".json"}
                            and item.name.casefold() not in {MARKER, "addon.json"}
                            and not item.name.casefold().endswith((".runtimeconfig.json", ".deps.json"))):
                        target = clone / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, target)
            AssetStore._atomic_json(clone / MARKER, {
                "schema": 1, "root": str(self.root), "source": str(source_exe),
                "localAppData": str(self.local), "roamingAppData": str(self.roaming),
                "settings": str(self.settings), "fingerprint": fingerprint,
                **({"binarySet": binary_set} if binary_set else {}),
                "bootstrapHashes": {name: AssetStore.sha256(private / name) for name in BOOTSTRAP_FILES},
                **({"deploymentGeneration": generation} if generation else {}),
            })
            if replaced is not None:
                # Both paths were checked above and remain inside installations.
                # Retain the old files; a failed commit restores them in place.
                directory.rename(replaced)
                logger.info("Previous cloned files preserved at %s", replaced)
            # Windows scanners can briefly hold newly copied executables open.
            try:
                for attempt in range(10):
                    try:
                        staging.rename(directory)
                        break
                    except PermissionError:
                        if attempt == 9:
                            raise
                        time.sleep(0.05 * (attempt + 1))
            except Exception:
                if replaced is not None:
                    replaced.rename(directory)
                raise
        else:
            from .adapter_report import configured_process
            record = json.loads((app / MARKER).read_text(encoding="utf-8"))
            self._recover_bootstrap(app, record)
            if record["fingerprint"] != fingerprint:
                # Upgrades from hook-dependent keys must group with new sibling installations.
                self.validate(executable)
                record["fingerprint"] = fingerprint
                AssetStore._atomic_json(app / MARKER, record)
            hashes = {name: AssetStore.sha256(bootstrap / name) for name in BOOTSTRAP_FILES}
            if hashes != record["bootstrapHashes"]:
                self._pending_bootstrap = (bootstrap, fingerprint, hashes)
                if not configured_process(executable):
                    self.refresh_bootstrap(executable)
                else:
                    logger.info("Private LS is running. Updating isolation components before its next launch.")
        self.local.mkdir(parents=True, exist_ok=True)
        self.roaming.mkdir(parents=True, exist_ok=True)
        if not self.settings.exists():
            seed = None if fresh_settings else Path(seed_settings) if seed_settings else native_settings_path()
            self.settings.parent.mkdir(parents=True, exist_ok=True)
            if seed is not None and seed.is_file():
                tree = ET.parse(seed)
            else:
                tree = ET.ElementTree(ET.Element("Settings"))
            # A clone never elevates/relaunches itself outside our launch contract.
            for name, value in (("StartAsAdmin", "false"), ("AutoScale", "false")):
                for element in tree.getroot().iter(name):
                    element.text = value
            tree.write(self.settings, encoding="utf-8", xml_declaration=True)
        self.validate(executable)
        logger.info("Managed LS initialization complete in %.2fs: clone=%s; settings=%s",
                    time.monotonic() - started, executable, self.settings)
        return executable

    def for_deployment(self, current: Path, store: AssetStore, files, source=None) -> Path:
        """Called after LS stops. Adopt the initial clone, then cache by binary set."""
        from .deployment_manager import DeploymentManager
        current = Path(current).resolve()
        record = self.validate(current)
        key = DeploymentManager.binary_set(files)
        if not record.get("binarySet"):
            # Existing installations already own deployment backups. Keep their path.
            AssetStore._atomic_json(current.parent / MARKER, {**record, "binarySet": key})
            return current
        if record["binarySet"] == key:
            return current
        from .adapter_report import configured_process
        if configured_process(current):
            raise RuntimeError("Stop private Lossless Scaling before switching installations")
        target = self.prepare(Path(source or record["source"]), store, binary_set=key,
                              bootstrap=getattr(self, "_bootstrap", None))
        if configured_process(target):
            raise RuntimeError("Another private Lossless Scaling instance is using this installation")
        return target

    def rebuild(self, executable: Path, source_exe: Path, store: AssetStore) -> Path:
        """Replace a stopped clone's files, retaining settings and the old clone."""
        # A rebuild must never import, recreate or reset settings.
        if not self.settings.is_file():
            raise RuntimeError("Private settings are missing; file recovery will not recreate them")
        return self.prepare(source_exe, store, rebuild_executable=executable)

    def validate(self, executable: Path) -> dict:
        executable = Path(executable).resolve()
        if not executable.is_relative_to(self.root / "installations"):
            raise RuntimeError("LS operations are restricted to the Companion-managed clone")
        record = json.loads((executable.parent / MARKER).read_text(encoding="utf-8"))
        generation = record.get("deploymentGeneration")
        if generation is not None and (not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation)):
            raise RuntimeError("Managed runtime deployment generation is invalid")
        if (record.get("schema") != 1 or Path(record.get("root", "")).resolve() != self.root
                or Path(record.get("settings", "")).resolve() != self.settings.resolve()
                or Path(record.get("localAppData", "")).resolve() != self.local.resolve()
                or Path(record.get("roamingAppData", "")).resolve() != self.roaming.resolve()):
            raise RuntimeError("Managed LS runtime identity or private settings path is invalid")
        assert_private_settings(self.settings)
        properties = json.loads((executable.parent / "LosslessScaling.runtimeconfig.json").read_text(encoding="utf-8-sig")).get("runtimeOptions", {}).get("configProperties", {})
        hook = executable.parent / ".companion/bootstrap/LSC_StartupHook.dll"
        if properties.get("System.StartupHookProvider.IsSupported") is not True or properties.get("STARTUP_HOOKS") != str(hook):
            raise RuntimeError("The managed LS runtime configuration no longer requires private settings isolation")
        for name in BOOTSTRAP_FILES:
            path = executable.parent / ".companion/bootstrap" / name
            if not path.is_file() or AssetStore.sha256(path) != record.get("bootstrapHashes", {}).get(name):
                raise RuntimeError(f"Managed runtime isolation component was modified or is missing: {name}")
        return record

    def bind(self, profile_manager, executable: Path, store: AssetStore) -> None:
        self.validate(executable)
        profile_manager.managed_runtime = self
        profile_manager.config.lossless_scaling_exe_path = str(executable)
        profile_manager.config.lossless_settings_xml_path = str(self.settings)
        store.managed_runtime = self


def launch_environment(executable: Path) -> tuple[dict, Path | None, str | None]:
    """Child-only bootstrap. No mutation of the Companion process environment."""
    environment = os.environ.copy()
    # ReShade is loaded by full path. Resolve its relative presets/config only
    # inside this private LS installation, never an inherited game override.
    environment["RESHADE_BASE_PATH_OVERRIDE"] = str(Path(executable).resolve().parent)
    # The clone's runtimeconfig owns its mandatory hook. Do not also supply the
    # same hook through the environment (.NET invokes both registrations).
    environment.pop("DOTNET_STARTUP_HOOKS", None)
    marker = Path(executable).resolve().parent / MARKER
    if not marker.is_file():
        if (Path(executable).parent / "LosslessScaling.runtimeconfig.json").is_file():
            raise RuntimeError("Launching the source LS installation without private settings isolation is prohibited")
        return environment, None, None  # Synthetic/native fixtures have no LS settings reader.
    record = json.loads(marker.read_text())
    runtime = ManagedRuntime(Path(record["root"]).parent.parent)
    runtime.validate(executable)
    token = secrets.token_hex(32)
    receipt = runtime.root / "receipts" / (token + ".json")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    environment.update({
        "LOCALAPPDATA": str(runtime.local), "APPDATA": str(runtime.roaming),
        "LSC_PRIVATE_LOCALAPPDATA": str(runtime.local), "LSC_PRIVATE_APPDATA": str(runtime.roaming),
        "LSC_ISOLATION_RECEIPT": str(receipt), "LSC_ISOLATION_TOKEN": token,
        "LSC_ADAPTER_REPORT_DIR": str(runtime.root.parent.parent / "diagnostics"),
    })
    return environment, receipt, token


def assert_managed_executable(executable: Path) -> None:
    """Guard mutation routes that can be used outside the application bootstrap."""
    executable = Path(executable).resolve()
    marker = executable.parent / MARKER
    if marker.is_file():
        record = json.loads(marker.read_text())
        ManagedRuntime(Path(record["root"]).parent.parent).validate(executable)
    elif (executable.parent / "LosslessScaling.runtimeconfig.json").is_file():
        raise RuntimeError("LS operations require the Companion-managed clone")


def await_isolation(pid: int, receipt: Path | None, token: str | None, *, timeout=12.0) -> None:
    if receipt is None:
        return
    import psutil
    started = time.monotonic()
    logger.info("LS startup: waiting for private settings isolation, PID=%s, timeout=%.1fs", pid, timeout)
    try:
        process = psutil.Process(pid)
        process.create_time()  # Cache the launched incarnation before waiting.
    except psutil.NoSuchProcess:
        process = None
    expected_settings = receipt.parent.parent / "data/LocalAppData/Lossless Scaling/Settings.xml"
    process_receipt = Path(str(receipt) + f".{pid}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            payload = json.loads((process_receipt if process_receipt.is_file() else receipt).read_text())
            if (payload.get("pid") == pid and payload.get("token") == token and payload.get("verified") is True
                    and Path(payload.get("settings", "")).resolve() == expected_settings.resolve()):
                logger.info("LS private settings isolation verified in %.2fs: PID=%s; settings=%s",
                            time.monotonic() - started, pid, expected_settings)
                return
        except (OSError, ValueError):
            pass
        if process is None or not process.is_running():
            break
        time.sleep(0.05)
    # Kill only the child this launch created. Never fall back to the source exe.
    logger.error("LS private settings isolation failed after %.2fs: PID=%s; receipt=%s; present=%s; settings=%s",
                 time.monotonic() - started, pid, process_receipt, process_receipt.is_file() or receipt.is_file(), expected_settings)
    try:
        if process is not None and process.is_running():
            process.kill()
    except psutil.NoSuchProcess:
        pass
    raise RuntimeError("LS did not verify private settings isolation; its managed child was stopped")
