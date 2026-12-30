"""Per-profile Companion Addon Host configuration snapshots."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from ..core.models import Profile
from ..core.profile_manager import ProfileManager
from .addon_schema import ADDONS, DEFAULT_ADDON_IDS, MANAGED_DEFAULTS
from . import sm86_sr, amd_nr
from .overlay_shortcuts import reshade_key_data


class AddonConfigService:
    """Capture the host's live config and materialize one config.json per profile."""

    def __init__(self, profile_manager: ProfileManager):
        self.profile_manager = profile_manager
        self.root = Path(profile_manager.config_dir) / "addon-configs"
        self._pending_profiles: set[str] = set()
        self._native_reloads: set[str] = set()
        self._last_capture = None
        self.available_addon_ids = set(DEFAULT_ADDON_IDS)

    @staticmethod
    def merge_editor_changes(saved, baseline, submitted):
        """Apply only the editor's changed keys over newer native overlay values."""
        if not isinstance(baseline, dict) or not isinstance(submitted, dict):
            return submitted
        merged = copy.deepcopy(saved) if isinstance(saved, dict) else {}
        for key in baseline.keys() - submitted.keys():
            merged.pop(key, None)
        for key, value in submitted.items():
            if key in baseline and baseline[key] == value:
                continue
            if isinstance(value, dict) and isinstance(baseline.get(key, {}), dict):
                value = AddonConfigService.merge_editor_changes(
                    merged.get(key), baseline.get(key, {}), value)
            merged[key] = value
        return merged

    def catalog(self, packages=()) -> list[Dict]:
        """Read names from installed manifests; never execute an add-on to edit it."""
        self.available_addon_ids = set(DEFAULT_ADDON_IDS)
        entries = {item["id"]: dict(item, installed=item["id"] in {"WindowedMode", "ReShadePassthrough"}) for item in ADDONS}
        packages = list(packages)
        amd_installed = amd_nr.installed(packages) is not None
        manifests = []
        for package in packages:
            if package.get("provider") != "ls-addon-manager":
                continue
            root = Path(package["payload_path"]).resolve()
            for item in package.get("files", []):
                manifests.append((root / item["relative_path"], root))
        live = self.live_path(getattr(self.profile_manager.config, "lossless_scaling_exe_path", None))
        if live and live.parent.is_dir():
            manifests.extend((path, live.parent.resolve()) for path in live.parent.glob("*/addon.json"))
        for path, root in manifests:
            try:
                path = path.resolve()
                if root not in path.parents or path.name.casefold() != "addon.json" or path.stat().st_size > 1024 * 1024:
                    continue
                metadata = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    continue
                addon_id = path.parent.name
                if addon_id.casefold() == "lsc-amdnr" and not amd_installed:
                    continue
                self.available_addon_ids.add(addon_id)
                if addon_id not in entries:
                    continue  # Internal routing evidence, not an optional image processor.
                # Curated descriptions explain the profile controls. Runtime
                # manifests also contain internals and retired integrations.
                entries[addon_id]["installed"] = True
            except (OSError, ValueError, TypeError):
                continue
        if "LSC-AMDNR" in self.available_addon_ids:
            # The unchanged upstream manifest describes its NVIDIA renderer.
            # Companion's logical NR card controls both routed backends.
            schema = next(item for item in ADDONS if item["id"] == "DLSSNR02")
            entries["DLSSNR02"].update(name=schema["name"], description=schema["description"])
        return list(entries.values())

    def mark_edited(self, profile: Profile) -> None:
        self._pending_profiles.add(profile.id)

    def mark_native_reload(self, profile: Profile) -> None:
        # A pending reload of overlay edits must still accept later slider changes.
        self._native_reloads.add(profile.id)

    def mark_applied(self, profile: Profile) -> None:
        self._native_reloads.discard(profile.id)
        self._pending_profiles.discard(profile.id)
        self._last_capture = None

    def has_pending(self, profile: Profile) -> bool:
        return profile.id in self._pending_profiles or profile.id in self._native_reloads

    @staticmethod
    def _clean(value: object) -> Dict[str, Any]:
        if not isinstance(value, dict):
            return {"global": {}, "addons": {}}
        data = copy.deepcopy(value)
        if not isinstance(data.get("global"), dict):
            data["global"] = {}
        if not isinstance(data.get("addons"), dict):
            data["addons"] = {}
        return data

    def _snapshot_path(self, profile: Optional[Profile]) -> Path:
        name = profile.id if profile and not profile.is_default else "default"
        return self.root / name / "config.json"

    @staticmethod
    def live_path(lossless_scaling_exe: Optional[str]) -> Optional[Path]:
        if not lossless_scaling_exe:
            return None
        executable = Path(lossless_scaling_exe).resolve()
        if executable.name.casefold() != "losslessscaling.exe":
            return None
        return executable.parent / "addons" / "config.json"

    def _write(self, path: Path, data: Dict[str, Any]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return path

    def capture(self, profile: Optional[Profile], lossless_scaling_exe: Optional[str]) -> bool:
        """Capture an atomic host write into the active profile/default snapshot."""
        live = self.live_path(lossless_scaling_exe)
        if profile is None or profile.id in self._pending_profiles or live is None or not live.is_file():
            return False
        try:
            if live.resolve() != live:
                return False
            stat = live.stat()
            stamp = (live, profile.id, stat.st_mtime_ns, stat.st_size, stat.st_ino)
            if stamp == self._last_capture or not 0 < stat.st_size <= 4 * 1024 * 1024:
                return False
            data = json.loads(live.read_text(encoding="utf-8-sig"))
            after = live.stat()
            if (after.st_mtime_ns, after.st_size, after.st_ino) != stamp[2:]:
                return False
            if (not isinstance(data, dict) or not isinstance(data.get("addons"), dict)
                    or not isinstance(data.get("global", {}), dict)
                    or not all(isinstance(section, dict) for section in data["addons"].values())):
                return False
            data = self._clean(data)
        except (OSError, ValueError):
            return False
        # Work on a copy until the live file has been validated. Native
        # selections need the same scaling and NR aliases as dashboard edits.
        updated = profile.model_copy(deep=True)
        self._sync_scaling_alias(updated, data)
        self._set_neural_alias(updated, data)
        config = self.profile_manager.config
        if (profile.addon_config == data and profile.graphics == updated.graphics
                and profile.native_scaling_settings == updated.native_scaling_settings
                and (not profile.is_default or config.default_addon_config == data)):
            self._last_capture = stamp
            return False
        self._write(self._snapshot_path(profile), data)
        if profile.is_default:
            config.default_addon_config = copy.deepcopy(data)
        profile.addon_config = data
        profile.native_scaling_settings = updated.native_scaling_settings
        profile.graphics.neural_render = updated.graphics.neural_render
        self.profile_manager.save_config()
        self._last_capture = stamp
        return True

    @staticmethod
    def _set_neural_alias(profile: Profile, data: Dict[str, Any]) -> None:
        enabled = data["addons"].get("DLSSNR02", {}).get("_enabled") is True
        profile.graphics.neural_render.implementation = "lsp_neural_render" if enabled else "disabled"
        profile.graphics.neural_render.package.enabled = enabled

    @staticmethod
    def _sync_scaling_alias(profile: Profile, data: Dict[str, Any]) -> None:
        """Panel selections use the same native NIS path as the scaling picker."""
        selected = None
        for addon_id in ("DLSS4DLAA", "FSR3UPSC", "XESSUPSC"):
            section = data["addons"].get(addon_id)
            if not isinstance(section, dict) or section.get("_enabled") is not True:
                continue
            if selected is None:
                selected = addon_id
                if profile.addon_manager_enabled:
                    profile.native_scaling_settings["ScalingType"] = "NIS"
            else:
                section["_enabled"] = False

    def effective(self, profile: Profile, *, reshade_enabled: bool, hotkey_vk: int = 35,
                  hotkey: Optional[str] = None) -> Dict[str, Any]:
        """Return Host-owned profile state plus Companion's host invariants.

        ``addon_config`` is authoritative.  The NeuralRender model remains in
        the profile schema only to read older Companion profiles and select a
        user-supplied runtime; it must not overwrite settings subsequently
        edited in the host or in the complete profile editor.
        """
        configured = profile.addon_config or self.profile_manager.config.default_addon_config
        data = self._clean(configured)
        if not profile.addon_config and not profile.is_default:
            for section in data["addons"].values():
                if isinstance(section, dict):
                    section["_enabled"] = False
        global_settings = data["global"]
        ui = global_settings.setdefault("ui", {})
        companion = global_settings.setdefault("companion", {})
        if not isinstance(ui, dict):
            ui = global_settings["ui"] = {}
        if not isinstance(companion, dict):
            companion = global_settings["companion"] = {}
        ui["open_on_start"] = False
        companion["managed"] = True
        companion["headless"] = False
        companion["cursor_cache_recovery"] = getattr(self.profile_manager.config, "restore_game_cursor_on_focus", True)
        ui.setdefault("hotkey_enabled", False)
        global_settings["auto_load"] = True

        # The host may load an add-on when its entry/flag is absent. Opt in only
        # through an explicit boolean, including for legacy NeuralRender profiles.
        for addon_id in self.available_addon_ids | set(data["addons"]):
            section = data["addons"].get(addon_id)
            if not isinstance(section, dict):
                section = data["addons"][addon_id] = {}
            if "_enabled" not in section:
                section["_enabled"] = False
            else:
                section["_enabled"] = section["_enabled"] is True

        # Hidden safety/housekeeping controls must also replace stale imported
        # values; hiding an editor alone would leave their old behavior active.
        for addon_id, defaults in MANAGED_DEFAULTS.items():
            data["addons"].setdefault(addon_id, {}).update(defaults)

        data["addons"]["ReShadePassthrough"]["_enabled"] = bool(reshade_enabled)
        data["addons"]["ReShadePassthrough"]["companion_control"] = "1"
        if reshade_enabled:
            passthrough = data["addons"].setdefault("ReShadePassthrough", {})
            if not isinstance(passthrough, dict):
                passthrough = data["addons"]["ReShadePassthrough"] = {}
            passthrough["_enabled"] = True
            vk, ctrl, shift, alt = reshade_key_data(hotkey) if hotkey is not None else (hotkey_vk, 0, 0, 0)
            passthrough["hotkey_vk"] = str(vk)
            passthrough["hotkey_ctrl"] = str(ctrl)
            passthrough["hotkey_alt"] = str(alt)
            passthrough["hotkey_shift"] = str(shift)
            passthrough.setdefault("auto_click_repress", "1")
        if "LSC-AdapterReport" in self.available_addon_ids:
            data["addons"].setdefault("LSC-AdapterReport", {})["_enabled"] = True
        if "LSC-AMDNR" in self.available_addon_ids:
            data["addons"]["LSC-AMDNR"] = {
                "_enabled": amd_nr.enabled(data),
                "dataPath": str(amd_nr.cache_path(self.profile_manager.config_dir)),
            }
        else:
            data["addons"].pop("LSC-AMDNR", None)
        # The host saves its resolved default beside the running LS executable.
        # Managed clones change after updates: retain the default's meaning,
        # rather than pinning a profile to a retired clone's absolute filename.
        neural = data["addons"]["DLSSNR02"]
        managed_root = (Path(self.profile_manager.config_dir) / "runtime/lossless-scaling").resolve()
        live = self.live_path(getattr(self.profile_manager.config, "lossless_scaling_exe_path", None))
        for key in ("modelPath", "amdModelPath"):
            value = neural.get(key)
            if not isinstance(value, str):
                continue
            candidate = Path(value.strip()).resolve()
            if (not value.strip() or (candidate.name.casefold() == "nvngx_dlssnr.dll"
                    and (candidate.is_relative_to(managed_root)
                         or (live is not None and candidate.parent == live.parent.parent)))):
                neural.pop(key, None)
        mode = sm86_sr.selection(data)
        if mode != "Off":
            # The proxy pins this too. Keep the visible/upstream setting aligned,
            # and let Companion profiles own the choice rather than stale native
            # per-game settings.
            data["addons"]["DLSS4DLAA"].update(dlaaPreset=sm86_sr.MODES[mode], scalerPerGame="0")
        return data

    def materialize(self, profile: Profile, *, reshade_enabled: bool, hotkey_vk: int = 35,
                    hotkey: Optional[str] = None) -> Path:
        data = self.effective(profile, reshade_enabled=reshade_enabled, hotkey_vk=hotkey_vk, hotkey=hotkey)
        self._sync_scaling_alias(profile, data)
        profile.addon_config = copy.deepcopy(data)
        self._set_neural_alias(profile, data)
        if profile.is_default:
            self.profile_manager.config.default_addon_config = copy.deepcopy(data)
        return self._write(self._snapshot_path(profile), data)
