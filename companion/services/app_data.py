"""One-time relocation of Companion's per-user data, including path-keyed deployments."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .clean_install import _check_path

DATA_NAME = "LSCompanion"
LEGACY_NAME = "LosslessScalingHelper"
MIGRATION = ".migrating-from-helper"


def _deployment_keys(old, new):
    """A rebuilt clone's deployment still uses the original app path plus generation."""
    installs = Path("runtime/lossless-scaling/installations")
    keys = {}
    for marker in (new / installs).glob("*/app/.companion-runtime.json"):
        config = marker.with_name("LosslessScaling.runtimeconfig.json")
        if not config.is_file():
            continue
        record = json.loads(marker.read_text(encoding="utf-8"))
        options = json.loads(config.read_text(encoding="utf-8-sig")).get("runtimeOptions", {})
        hook = options.get("configProperties", {}).get("STARTUP_HOOKS", "")
        folder = Path(hook).parent.parent.parent.parent.name
        if not re.fullmatch("[a-f0-9]{24}", folder):
            continue
        generation = record.get("deploymentGeneration")

        def key(root):
            identity = os.path.normcase(str(root / installs / folder / "app"))
            if generation:
                identity += "\0" + generation
            return hashlib.sha256(identity.encode("utf-8")).hexdigest()

        keys[key(old)] = key(new)
    return keys


def _rewrite(path, old, new, keys):
    # Preserve original encoding, formatting and unrelated user text. Only
    # paths rooted at the old directory and deployment scope names change.
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    for src, dst in ((json.dumps(str(old))[1:-1], json.dumps(str(new))[1:-1]),
                     (json.dumps(str(old), ensure_ascii=False)[1:-1], json.dumps(str(new), ensure_ascii=False)[1:-1]),
                     (old.as_posix(), new.as_posix())):
        text = re.sub(re.escape(src) + r'(?=[/\\"]|$)', lambda _: dst, text, flags=re.I)
    if keys and "installations" in text:
        for before, after in keys.items():
            text = text.replace(before, after)
    if text.encode("utf-8") == raw:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(text.encode("utf-8"))
    try:
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def migrate_app_data(local: Path) -> Path:
    """Rename in place. The marker makes path rewrites resumable after interruption."""
    local = local.resolve()
    old, new = local / LEGACY_NAME, local / DATA_NAME
    if old.is_dir() and new.is_dir() and not any(new.iterdir()):
        _check_path(new, local)
        new.rmdir()
    if not new.exists() and old.is_dir():
        _check_path(old, local)
        (old / MIGRATION).touch()
        old.rename(new)
    if not (new / MIGRATION).is_file():
        return new
    _check_path(new, local)
    keys = _deployment_keys(old, new)
    for prefix in ("backups", "deployments"):
        scopes = new / prefix / "lossless-scaling/installations"
        for before, after in keys.items():
            if (scopes / before).is_dir():
                (scopes / before).rename(scopes / after)
    # Do not edit immutable payloads, generated files, originals or snapshots
    # of deployed binaries. Their digests must continue to match their receipts.
    for pattern in (
        "*.json", "profile-settings/*.json", "profiles/*/manifest.json",
        "addon-configs/*/config.json", "reshade-profiles/*/profile.json",
        "assets/packages/*/*/*/package.json", "assets/imports/*/asset.json",
        "deployments/**/active-manifest.json", "backups/**/pending-recovery.json",
        "staging/deployment-rollback-*/recovery.json", "updates/*/update.json",
        "runtime/lossless-scaling/installations/*/app/.companion-runtime.json",
        "runtime/lossless-scaling/installations/*/app/LosslessScaling.runtimeconfig.json",
    ):
        for path in new.glob(pattern):
            if path.is_file():
                _rewrite(path, old, new, keys)
    (new / MIGRATION).unlink()
    return new
