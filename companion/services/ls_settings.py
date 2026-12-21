"""Tolerant reader/writer for Lossless Scaling's Settings.xml."""

from __future__ import annotations

import os
import copy
import logging
import ntpath
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..core.models import HotkeyConfig
from ..core.keyboard_keys import NATIVE_KEY_NAMES, normalize_key_name


logger = logging.getLogger("LSCompanion.LosslessSettings")


class LosslessSettingsXml:
    """Reads known fields while preserving unknown XML elements on writes."""

    def __init__(self, path: Optional[str] = None):
        configured = os.path.expandvars(
            path or r"%LOCALAPPDATA%\Lossless Scaling\Settings.xml"
        )
        self.path = Path(configured)

    @staticmethod
    def _text(element: ET.Element, name: str) -> Optional[str]:
        child = element.find(name)
        return child.text if child is not None else None

    @staticmethod
    def resolve_live_title(profiles: object, want: Optional[str]) -> Optional[str]:
        """Find the live LS title for a companion-known profile title.

        LS normalizes titles on save (e.g. "New Game" becomes "Default"),
        so strict matching breaks after LS rewrites the file. Prefer an
        exact then case-insensitive match; fall back to a lone profile
        rather than failing when only one candidate exists. Accepts a
        read() snapshot, a list of snapshot dicts, or a list of Elements.
        """
        if isinstance(profiles, dict):
            profiles = profiles.get("profiles", [])
        titles: List[str] = []
        if isinstance(profiles, list):
            for item in profiles:
                title = None
                if isinstance(item, dict):
                    title = item.get("Title")
                elif hasattr(item, "find"):
                    try:
                        node = item.find("Title")
                        title = node.text if node is not None else None
                    except Exception:
                        title = None
                if isinstance(title, str) and title:
                    titles.append(title)
        if want:
            for title in titles:
                if title == want:
                    return title
            lowered = str(want).casefold()
            for title in titles:
                if title.casefold() == lowered:
                    return title
        if len(titles) == 1:
            return titles[0]
        return None

    def read(self) -> Dict:
        if not self.path.is_file():
            return {"path": str(self.path), "exists": False, "profiles": []}

        try:
            root = ET.parse(self.path).getroot()
        except (ET.ParseError, OSError) as error:
            return {
                "path": str(self.path),
                "exists": True,
                "profiles": [],
                "error": str(error),
            }
        profiles: List[Dict[str, Optional[str]]] = []
        for profile in root.findall("./GameProfiles/Profile"):
            profiles.append({child.tag: child.text for child in profile})

        return {
            "path": str(self.path),
            "exists": True,
            "hotkey": self._text(root, "Hotkey"),
            "hotkeyModifierKeys": self._text(root, "HotkeyModifierKeys"),
            "profiles": profiles,
        }

    @property
    def initial_backup_path(self) -> Path:
        return self.path.with_suffix(".xml.bak")

    def ensure_initial_backup(self) -> Optional[Path]:
        """Preserve the first untouched Settings.xml before any helper writes."""
        from .managed_runtime import assert_private_settings
        assert_private_settings(self.path)
        if not self.path.is_file():
            return None
        backup_path = self.initial_backup_path
        if backup_path.is_file():
            return backup_path
        try:
            # Validate the source before declaring it the recoverable original.
            ET.parse(self.path)
            shutil.copy2(self.path, backup_path)
            logger.info("Created initial Lossless Scaling settings backup: %s", backup_path)
            return backup_path
        except (ET.ParseError, OSError) as error:
            logger.error("Could not create initial Lossless Scaling settings backup: %s", error)
            return None

    def restore_initial_backup(self) -> bool:
        """Atomically restore the untouched Settings.xml while retaining the backup."""
        from .managed_runtime import assert_private_settings
        assert_private_settings(self.path)
        backup_path = self.initial_backup_path
        if not backup_path.is_file():
            return False
        try:
            # Never replace a usable settings file with a corrupt backup.
            ET.parse(backup_path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".restore.tmp", dir=self.path.parent
            )
            os.close(fd)
            try:
                shutil.copy2(backup_path, temp_name)
                os.replace(temp_name, self.path)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            logger.info("Restored initial Lossless Scaling settings backup: %s", backup_path)
            return True
        except (ET.ParseError, OSError) as error:
            raise OSError(
                f"Could not restore initial Lossless Scaling settings backup: {error}"
            ) from error

    def get_profile(self, title: Optional[str] = None) -> Optional[Dict[str, Optional[str]]]:
        profiles = self.read()["profiles"]
        if title:
            for profile in profiles:
                if (profile.get("Title") or "").casefold() == title.casefold():
                    return profile
        return profiles[0] if profiles else None

    @staticmethod
    def _parse_modifiers(value: Optional[str]) -> List[str]:
        aliases = {
            "control": "ctrl",
            "ctrl": "ctrl",
            "alt": "alt",
            "shift": "shift",
            "windows": "win",
            "win": "win",
        }
        found = []
        for token in (value or "").replace("+", " ").replace(",", " ").split():
            normalized = aliases.get(token.casefold())
            if normalized and normalized not in found:
                found.append(normalized)
        order = ("ctrl", "alt", "shift", "win")
        return [item for item in order if item in found]

    @staticmethod
    def _serialize_modifiers(values: List[str]) -> str:
        native = {"ctrl": "Control", "alt": "Alt", "shift": "Shift", "win": "Windows"}
        return " ".join(native[value] for value in ("ctrl", "alt", "shift", "win") if value in values)

    def read_hotkey(self) -> Optional[HotkeyConfig]:
        """Read and canonicalize Lossless Scaling's global activation hotkey."""
        data = self.read()
        key = data.get("hotkey")
        if not data.get("exists") or not key:
            return None
        try:
            return HotkeyConfig(
                key=str(key),
                modifiers=self._parse_modifiers(data.get("hotkeyModifierKeys")),
            )
        except ValueError as error:
            logger.warning("Unsupported native Lossless Scaling hotkey: %s", error)
            return None

    def control_changes_required(
        self,
        *,
        hotkey: Optional[HotkeyConfig] = None,
        disable_auto_scale: bool = False,
    ) -> Optional[Dict[str, bool]]:
        """Inspect global helper-owned settings without changing Settings.xml."""
        if not self.path.is_file():
            return None
        try:
            root = ET.parse(self.path).getroot()
        except (ET.ParseError, OSError) as error:
            logger.error("Could not inspect helper-owned Lossless Scaling settings: %s", error)
            return None

        hotkey_changed = False
        if hotkey is not None:
            native_key = (self._text(root, "Hotkey") or "").strip().casefold()
            native_key = normalize_key_name(native_key)
            native_modifiers = self._parse_modifiers(self._text(root, "HotkeyModifierKeys"))
            hotkey_changed = native_key != hotkey.key.casefold() or native_modifiers != hotkey.modifiers
        auto_scale_changed = disable_auto_scale and any(
            (self._text(profile, "AutoScale") or "").strip().casefold() != "false"
            for profile in root.findall("./GameProfiles/Profile")
        )
        return {"hotkey": hotkey_changed, "auto_scale": auto_scale_changed}

    def update_control_settings(
        self,
        *,
        hotkey: Optional[HotkeyConfig] = None,
        disable_auto_scale: bool = False,
        backup: bool = True,
    ) -> Optional[Dict[str, bool]]:
        """Atomically update the helper-owned global settings in one XML write."""
        if not self.path.is_file():
            return None
        try:
            tree = ET.parse(self.path)
        except (ET.ParseError, OSError) as error:
            logger.error("Could not update helper-owned Lossless Scaling settings: %s", error)
            return None
        root = tree.getroot()
        changed = {"hotkey": False, "auto_scale": False}

        if hotkey is not None:
            key_node = root.find("Hotkey")
            if key_node is None:
                key_node = ET.SubElement(root, "Hotkey")
            modifier_node = root.find("HotkeyModifierKeys")
            if modifier_node is None:
                modifier_node = ET.SubElement(root, "HotkeyModifierKeys")
            serialized_key = NATIVE_KEY_NAMES.get(hotkey.key, hotkey.key.upper())
            serialized_modifiers = self._serialize_modifiers(hotkey.modifiers)
            if (key_node.text or "") != serialized_key or (modifier_node.text or "") != serialized_modifiers:
                key_node.text = serialized_key
                modifier_node.text = serialized_modifiers
                changed["hotkey"] = True

        if disable_auto_scale:
            for profile in root.findall("./GameProfiles/Profile"):
                node = profile.find("AutoScale")
                if node is None:
                    node = ET.SubElement(profile, "AutoScale")
                if (node.text or "").strip().casefold() != "false":
                    node.text = "false"
                    changed["auto_scale"] = True

        if any(changed.values()):
            self._write_tree(tree, backup=backup)
        return changed

    def native_auto_scale_enabled(self) -> Optional[bool]:
        """Return whether any Lossless Scaling profile has native Auto Scale enabled."""
        if not self.path.is_file():
            return None
        try:
            root = ET.parse(self.path).getroot()
        except (ET.ParseError, OSError) as error:
            logger.error("Could not inspect native Auto Scale settings: %s", error)
            return None
        return any(
            (self._text(profile, "AutoScale") or "").strip().casefold() == "true"
            for profile in root.findall("./GameProfiles/Profile")
        )

    def disable_native_auto_scale(self, *, backup: bool = True) -> bool:
        """Atomically disable native Auto Scale for every Lossless Scaling profile."""
        result = self.update_control_settings(disable_auto_scale=True, backup=backup)
        if result is None:
            logger.warning("Lossless Scaling settings not found: %s", self.path)
            return False
        if result["auto_scale"]:
            logger.info("Disabled native Auto Scale in all Lossless Scaling profiles")
        return True

    def _write_tree(self, tree: ET.ElementTree, *, backup: bool) -> None:
        """Write Settings.xml atomically, preserving the first original backup."""
        from .managed_runtime import assert_private_settings
        assert_private_settings(self.path)
        if backup:
            if self.ensure_initial_backup() is None:
                raise OSError("Cannot write Lossless Scaling settings without an initial backup")

        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        os.close(fd)
        try:
            tree.write(temp_name, encoding="utf-8", xml_declaration=True)
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def update_gpu_indexes(self, indexes: Dict[str, int]) -> None:
        """Change explicit GPU slots in one atomic write; preserve all other XML."""
        if not indexes:
            return
        tree = ET.parse(self.path)
        profiles = tree.getroot().findall("./GameProfiles/Profile")
        for title, slot in indexes.items():
            if not title or isinstance(slot, bool) or not isinstance(slot, int) or slot < 1:
                raise ValueError("GPU remapping requires an explicit positive slot and title")
            matches = [p for p in profiles if (self._text(p, "Title") or "").casefold() == title.casefold()]
            if not matches:
                live = self.resolve_live_title(profiles, title)
                if live is not None:
                    matches = [p for p in profiles if (self._text(p, "Title") or "") == live]
            if len(matches) != 1:
                raise ValueError(f"LS profile title is missing or ambiguous: {title}")
            node = matches[0].find("PreferredGpuId")
            if node is None or not node.text or not node.text.isdecimal() or int(node.text) == 0:
                raise ValueError(f"Cannot remap Auto or unknown GPU selection: {title}")
            node.text = str(slot)
        self._write_tree(tree, backup=True)

    def update_profile(
        self,
        title: str,
        values: Dict[str, object],
        *,
        backup: bool = True,
    ) -> bool:
        """Atomically update an existing profile without discarding unknown fields."""
        if not self.path.is_file():
            return False

        tree = ET.parse(self.path)
        root = tree.getroot()
        target = None
        for profile in root.findall("./GameProfiles/Profile"):
            if (self._text(profile, "Title") or "").casefold() == title.casefold():
                target = profile
                break
        if target is None:
            return False

        for key, value in self._frame_generation_values(root, values).items():
            if not key or not key.replace("_", "").isalnum():
                raise ValueError(f"Invalid XML setting name: {key!r}")
            node = target.find(key)
            if node is None:
                node = ET.SubElement(target, key)
            if isinstance(value, bool):
                node.text = str(value).lower()
            elif value is None:
                node.text = ""
            elif not isinstance(value, (str, int, float)):
                raise ValueError(f"XML setting {key!r} must be a scalar value")
            else:
                node.text = str(value)

        self._write_tree(tree, backup=backup)
        return True

    @staticmethod
    def _native_paths_overlap(rule: str, target: str) -> bool:
        rule = rule.strip().replace('/', '\\').casefold()
        target = target.strip().replace('/', '\\').casefold()
        if not rule or not target:
            return False
        # A bare target may run from any directory. Compare the rule's filename
        # in that case; otherwise follow LS and test both the full target and
        # its filename. A wildcard can match directory text as well as a name.
        if not ntpath.dirname(target):
            rule = ntpath.basename(rule)
        expression = re.escape(rule).replace(r'\*', '.*').replace(r'\?', '.')
        return any(re.fullmatch(expression, candidate) is not None
                   for candidate in (target, ntpath.basename(target)))

    @classmethod
    def _competing_profile_paths(cls, profiles, target, pattern: str):
        """Return competing live rules; saved Companion mappings stay intact."""
        targets = [item for item in pattern.split(';') if item.strip()]
        conflicts = []
        for other in profiles:
            if other is target:
                continue
            node = other.find('Path')
            if node is None or not node.text:
                continue
            rules = node.text.split(';')
            remaining = [rule for rule in rules
                         if not any(cls._native_paths_overlap(rule, item) for item in targets)]
            if len(remaining) != len(rules):
                conflicts.append((node, ';'.join(remaining)))
        return conflicts

    def profile_values_change_required(
        self, title: Optional[str], values: Dict[str, object], *, strict_title: bool = False,
        prioritize: bool = False, sync_fallback: bool = False,
    ) -> Optional[bool]:
        """Return whether scalar values differ without modifying Settings.xml."""
        if not self.path.is_file():
            return None
        try:
            root = ET.parse(self.path).getroot()
        except (ET.ParseError, OSError) as error:
            logger.error("Could not inspect Lossless Scaling profile settings: %s", error)
            return None
        profile = self._find_profile(root, title, fallback=not strict_title)
        if profile is None:
            if strict_title:
                logger.info("Native profile refresh required: title %r is missing", title)
            return True if strict_title else None
        profiles = root.findall("./GameProfiles/Profile")
        effective = self._frame_generation_values(root, values)
        if prioritize and self._competing_profile_paths(profiles, profile, str(effective.get('Path') or '')):
            logger.info("Native profile %r has competing executable mappings", title)
            return True
        for key, value in effective.items():
            expected = str(value).lower() if isinstance(value, bool) else str(value)
            if (self._text(profile, key) or "").strip().casefold() != expected.casefold():
                logger.info("Native profile %r differs: %s requested=%r, saved=%r",
                            title, key, expected, self._text(profile, key))
                return True
        if sync_fallback:
            fallback = profiles[0]
            if (self._text(fallback, "Path") or "").strip():
                logger.info("Native fallback refresh required: executable mapping is not empty")
                return True
            for key, value in effective.items():
                if key in {"Title", "Path", "PreferredGpuId", "OutputDisplayId"}:
                    continue
                expected = str(value).lower() if isinstance(value, bool) else str(value)
                if (self._text(fallback, key) or "").strip().casefold() != expected.casefold():
                    logger.info("Native fallback for %r differs: %s requested=%r, saved=%r",
                                title, key, expected, self._text(fallback, key))
                    return True
        return False

    def upsert_profile(
        self,
        title: str,
        values: Dict[str, object],
        *,
        template_title: Optional[str] = None,
        backup: bool = True,
        prioritize: bool = False,
        sync_fallback: bool = False,
    ) -> bool:
        """Update a named profile or create it from a native profile template."""
        if not self.path.is_file():
            return False
        normalized_title = title.strip()
        if not normalized_title:
            raise ValueError("Lossless Scaling profile title is required")

        tree = ET.parse(self.path)
        root = tree.getroot()
        profiles_node = root.find("GameProfiles")
        if profiles_node is None:
            profiles_node = ET.SubElement(root, "GameProfiles")
        target = self._find_profile(root, normalized_title, fallback=False)
        if target is None:
            template = self._find_profile(root, template_title, fallback=False) if template_title else None
            if template is None:
                template = self._find_profile(root, None)
            target = copy.deepcopy(template) if template is not None else ET.Element("Profile")
            profiles_node.append(target)

        title_node = target.find("Title")
        if title_node is None:
            title_node = ET.SubElement(target, "Title")
        title_node.text = normalized_title
        effective = self._frame_generation_values(root, values)
        for key, value in effective.items():
            if key == "Title":
                continue
            if not key or not key.replace("_", "").isalnum():
                raise ValueError(f"Invalid XML setting name: {key!r}")
            node = target.find(key)
            if node is None:
                node = ET.SubElement(target, key)
            if isinstance(value, bool):
                node.text = str(value).lower()
            elif value is None:
                node.text = ""
            elif not isinstance(value, (str, int, float)):
                raise ValueError(f"XML setting {key!r} must be a scalar value")
            else:
                node.text = str(value)

        if sync_fallback:
            # LS falls back to its selected first entry when it cannot read a
            # protected process's MainModule. Keep that runtime entry in sync
            # without changing its identity or the saved Companion default.
            fallback = profiles_node.find("Profile")
            if fallback is not target:
                for key in effective:
                    if key in {"Title", "Path", "PreferredGpuId", "OutputDisplayId"}:
                        continue
                    node = fallback.find(key)
                    if node is None:
                        node = ET.SubElement(fallback, key)
                    node.text = target.findtext(key)
            path_node = fallback.find("Path")
            if path_node is not None:
                path_node.text = ""

        # LS alphabetizes every game entry on startup, so moving the requested
        # rule to slot 1 cannot give it runtime precedence. Temporarily remove
        # competing mappings in this private runtime instead. Each Companion
        # profile retains its full saved mapping and restores it on activation.
        if prioritize:
            for node, remaining in self._competing_profile_paths(
                    profiles_node.findall('Profile'), target, str(effective.get('Path') or '')):
                node.text = remaining
        # Keep the current profile near the fallback for the immediate handoff;
        # the stale check deliberately accepts LS's subsequent alphabetical order.
        if prioritize and list(profiles_node).index(target) > 1:
            profiles_node.remove(target)
            profiles_node.insert(1, target)
        self._write_tree(tree, backup=backup)
        return True

    @staticmethod
    def _frame_generation_values(root: ET.Element, values: Dict[str, object]) -> Dict[str, object]:
        """Complete older LSFG snapshots without inheriting the previous mode.

        Only synthesize current fields when the installed XML or the saved
        profile already supports them. An explicit current mode takes priority.
        """
        result = dict(values)
        current_schema = "LSFG3Mode1" in result or root.find("./GameProfiles/Profile/LSFG3Mode1") is not None
        if not current_schema:
            return result
        legacy = str(result.get("LSFG3Mode") or "").strip().upper()
        legacy_multiplier = legacy[1:] if legacy.startswith("X") and legacy[1:].isdigit() else None
        if (str(result.get("FrameGeneration") or "").upper() in {"LSFG3", "LSFG4"}
                or "LSFG3Multiplier" in result or legacy_multiplier
                or legacy in {"ADAPTIVE", "DYNAMIC", "FIXED"}):
            result.setdefault("LSFG3Mode1", "ADAPTIVE" if legacy in {"ADAPTIVE", "DYNAMIC"} else "FIXED")
            if legacy_multiplier:
                result.setdefault("LSFG3Multiplier", legacy_multiplier)
        return result

    @staticmethod
    def _find_profile(root: ET.Element, title: Optional[str], *, fallback: bool = True) -> Optional[ET.Element]:
        profiles = root.findall("./GameProfiles/Profile")
        if title:
            for profile in profiles:
                if (LosslessSettingsXml._text(profile, "Title") or "").casefold() == title.casefold():
                    return profile
            if not fallback:
                return None
        return profiles[0] if profiles else None

    def gpu_route_changes_required(
        self, title: Optional[str], preferred_gpu_id: int, output_display_id: int,
        *, include_fallback: bool = False,
    ) -> Optional[bool]:
        """Return whether a profile's inferred LS GPU/display route differs."""
        if preferred_gpu_id < 0 or output_display_id < 0:
            raise ValueError("Lossless Scaling GPU and display IDs must be non-negative")
        if not self.path.is_file():
            return None
        try:
            root = ET.parse(self.path).getroot()
        except (ET.ParseError, OSError) as error:
            logger.error("Could not inspect Lossless Scaling GPU routing: %s", error)
            return None
        profile = self._find_profile(root, title)
        if profile is None:
            return None
        profiles = [profile]
        fallback = self._find_profile(root, None)
        if include_fallback and fallback is not None and fallback is not profile:
            profiles.append(fallback)
        return any(
            (self._text(item, "PreferredGpuId") or "0").strip() != str(preferred_gpu_id)
            or (self._text(item, "OutputDisplayId") or "0").strip() != str(output_display_id)
            for item in profiles)

    def update_gpu_route(
        self,
        title: Optional[str],
        preferred_gpu_id: int,
        output_display_id: int,
        *,
        backup: bool = True,
        include_fallback: bool = False,
    ) -> bool:
        """Atomically route a native profile and, optionally, its runtime fallback."""
        if preferred_gpu_id < 0 or output_display_id < 0:
            raise ValueError("Lossless Scaling GPU and display IDs must be non-negative")
        if not self.path.is_file():
            return False
        tree = ET.parse(self.path)
        root = tree.getroot()
        profile = self._find_profile(root, title)
        if profile is None:
            return False
        profiles = [profile]
        fallback = self._find_profile(root, None)
        if include_fallback and fallback is not None and fallback is not profile:
            profiles.append(fallback)
        changed = False
        for item in profiles:
            for name, value in (
                ("PreferredGpuId", preferred_gpu_id),
                ("OutputDisplayId", output_display_id),
            ):
                node = item.find(name)
                if node is None:
                    node = ET.SubElement(item, name)
                if (node.text or "").strip() != str(value):
                    node.text = str(value)
                    changed = True
        if not changed:
            return False
        count = root.find("GpuPreferenceChangeCount")
        if count is None:
            count = ET.SubElement(root, "GpuPreferenceChangeCount")
        try:
            previous_count = int((count.text or "0").strip())
        except ValueError:
            previous_count = 0
        count.text = str(previous_count + 1)
        self._write_tree(tree, backup=backup)
        return True
