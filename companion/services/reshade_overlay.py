"""Global Companion overlay controls and optional ReShade input passthrough."""
from __future__ import annotations

import ctypes
import threading
import logging
import time
from functools import partial
from ctypes import wintypes
from pathlib import Path
import psutil
from ..core.keyboard_keys import PUNCTUATION_KEYS, KEY_LABELS
from .input_simulator import InputSimulator
from .addon_host import set_passthrough
from .overlay_shortcuts import (DEFAULT_OVERLAY_HOTKEYS, ACTION_LABELS, parse_shortcut,
                                special_k_menu_hotkey, SPECIAL_K_PANEL_VISIBLE)
logger = logging.getLogger("LSCompanion.Overlay")


def menu_hotkey_label(status: dict, fallback: str) -> str:
    vk = status.get("hotkeyVk")
    if type(vk) is not int or not 1 <= vk <= 255:
        return str(fallback).upper()
    names = {8: "Backspace", 9: "Tab", 13: "Enter", 19: "Pause", 20: "Caps Lock",
             27: "Esc", 32: "Space", 33: "Page Up", 34: "Page Down", 35: "End",
             36: "Home", 37: "Left", 38: "Up", 39: "Right", 40: "Down",
             45: "Insert", 46: "Delete", **{vk: KEY_LABELS[key] for key, (_, vk) in PUNCTUATION_KEYS.items()}}
    key = (chr(vk) if 48 <= vk <= 57 or 65 <= vk <= 90 else f"F{vk - 111}" if 112 <= vk <= 135
           else names.get(vk, f"VK {vk}"))
    return "+".join([label for flag, label in (("ctrl", "Ctrl"), ("alt", "Alt"), ("shift", "Shift"))
                     if status.get(flag) is True] + [key])


class ReShadeOverlayController:
    def __init__(self, manager, state, indicator, listener=None, open_profile=None, foreground_check=None,
                 performance_graph=None, open_addon_panel=None, passthrough_control=None, control_submit=None):
        self.manager, self.state, self.indicator = manager, state, indicator
        self.listener, self.open_profile = listener, open_profile
        self.performance_graph = performance_graph
        self.open_addon_panel = open_addon_panel
        self.passthrough_control = passthrough_control or self._set_passthrough
        self.foreground_check = foreground_check or self._foreground_allowed
        self.active = False
        self.profile_id = None
        self.host_pid = None
        self._session = None
        self._manual_active = None
        self._native_active = False
        self._native_requested = False
        self._last_status = {}
        self._last_binding_scope = None
        self._last_overlay_state = None
        self._lock = threading.RLock()
        self._control_submit = control_submit
        self._control_queue = []
        self._control_running = False
        self._control_serial = 0
        self._input_pending = False
        self._control_idle = threading.Event()
        self._control_idle.set()
        self._special_k_loaded = False
        self._special_k_binding = "ctrl+shift+backspace"
        self._special_k_custom = False
        self._callbacks = {name: (lambda name=name: self.dispatch_action(name)) for name in DEFAULT_OVERLAY_HOTKEYS}
        self.indicator.set_visibility_check(
            lambda: not self.state.is_scaling_active or self.foreground_check())

    def _current_profile(self):
        return self.state.current_active_profile or next(
            (profile for profile in self.manager.config.profiles if profile.is_default), None)

    def eligible(self) -> bool:
        profile, config = self._current_profile(), self.manager.config
        return bool(profile and self.state.is_scaling_active
                    and config.overlay_indicator_enabled and not self.state.benchmark_mode_active
                    and not self.state.update_in_progress and not self.manager.repair_session)

    def update(self, status: dict) -> None:
        with self._lock:
            self._update(status)

    def _update(self, status: dict) -> None:
        self._last_status = status
        eligible = self.eligible()
        was_open = self.active or self._native_requested
        if not eligible and (self._native_active or self._native_requested or self._input_pending):
            self._release_passthrough()
        profile = self._current_profile()
        session = ((profile.id, self.state.scaling_target_pid, self.state.scaling_target_hwnd,
                    self.state.last_scale_toggle_time) if eligible else None)
        if session != self._session:
            if eligible and self._session is not None and (self._native_requested or self._input_pending):
                self._release_passthrough()
                status = {**status, "reshade": {**(status.get("reshade") or {}),
                          "interactive": False, "controlRequested": False}}
                self._last_status = status
            self._session = session
            self._manual_active = None
            self._native_active = False
            self._native_requested = False
            self._input_pending = False
        reshade = status.get("reshade") or {}
        if not isinstance(reshade, dict):
            reshade = {}
        uses_reshade = bool(profile and profile.addon_manager_enabled and (profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled)))
        live_reshade = bool(uses_reshade and status.get("available") is True)
        native_active = bool(eligible and live_reshade
                             and reshade.get("interactive") is True)
        self._native_active = native_active
        self._native_requested = bool(eligible and live_reshade
                                      and reshade.get("controlRequested", native_active) is True)
        # A user-requested Companion menu must not depend on a profile's
        # ReShade handshake. Native input availability is tracked separately.
        active = bool(eligible and (self._manual_active if self._manual_active is not None else native_active))
        target = self.state.current_scaled_target or {}
        anchor = (reshade.get("presentationHwnd") or self.state.scaling_target_hwnd or target.get("hwnd"))
        if type(anchor) is not int or anchor <= 0:
            active = False
        self.active = active
        self.profile_id = profile.id if eligible else None
        self.host_pid = status.get("pid") if eligible else None
        overlay_state = (eligible, self.active, self.profile_id, anchor,
                         uses_reshade, self._native_active, self._native_requested)
        if overlay_state != self._last_overlay_state:
            logger.info("Overlay state: eligible=%s; menu requested=%s; profile=%s; anchor HWND=%s; "
                        "ReShade selected=%s; input active=%s; input requested=%s", *overlay_state)
            self._last_overlay_state = overlay_state
        self._special_k_loaded = bool(SPECIAL_K_PANEL_VISIBLE and active and profile.addon_manager_enabled and profile.graphics.special_k.enabled
                                      and any(item.get("id") == "special-k" and item.get("loaded") is True
                                              for item in status.get("components", []) if isinstance(item, dict)))
        if self._special_k_loaded:
            self._special_k_binding, self._special_k_custom = special_k_menu_hotkey(self.manager.config.lossless_scaling_exe_path)
        bindings = {**DEFAULT_OVERLAY_HOTKEYS, **self.manager.config.overlay_hotkeys}
        actions = {}
        hints = []
        if active and uses_reshade:
            hints.append({"key": menu_hotkey_label(reshade, self.manager.config.reshade_overlay_hotkey),
                          "label": ("Toggle ReShade menu" if native_active else
                                    "Preparing ReShade input…" if self._input_pending else "ReShade input unavailable")})
        for name in DEFAULT_OVERLAY_HOTKEYS:
            if (name == "overlay_toggle" and eligible) or (name != "overlay_toggle" and active):
                binding = bindings[name]
                if (name == "special_k_panel" and (not self._special_k_loaded or self._special_k_custom)
                        or name == "addon_manager" and (self.open_addon_panel is None or not profile.addon_manager_enabled or not self.manager.config.addon_manager_enabled)
                        or name == "performance_graph" and self.performance_graph is None):
                    continue
                try:
                    parsed = parse_shortcut(binding)
                except ValueError:
                    continue
                native_mask = sum(mask for key, mask in (("ctrl", 2), ("alt", 1), ("shift", 4)) if reshade.get(key) is True)
                # The host reports a default End binding even with ReShade
                # disabled. Only a live ReShade session can reserve its key.
                # The configured Companion toggle must stay usable if a stale
                # host still reports the old ReShade menu binding. Other action
                # keys continue to leave the live menu shortcut to ReShade.
                if parsed and (name == "overlay_toggle" or not live_reshade
                               or parsed[:2] != (native_mask, reshade.get("hotkeyVk"))):
                    actions[name] = {"binding": binding, "callback": self._callbacks[name]}
        if self.listener is not None:
            focused = self.foreground_check()
            if not focused:
                actions = {}
            scope = (eligible, focused, tuple((name, item["binding"]) for name, item in sorted(actions.items())))
            if scope != self._last_binding_scope:
                logger.info("Overlay shortcut scope: eligible=%s; game/LS focused=%s; host PID=%s; target PID=%s; bindings=%s",
                            eligible, focused, self.host_pid, self.state.scaling_target_pid,
                            {name: item["binding"] for name, item in actions.items()})
                self._last_binding_scope = scope
            self.listener.set_overlay_actions(actions)
            for name, item in actions.items():
                if active and self.listener.overlay_registered.get(name) == item["binding"]:
                    hints.append({"key": parse_shortcut(item["binding"])[2], "label": ACTION_LABELS[name]})
        if active and self._special_k_loaded and self._special_k_custom:
            hints.append({"key": parse_shortcut(self._special_k_binding)[2], "label": "Special K panel"})
        self.indicator.set_reshade_context(active, anchor_hwnd=anchor if active else None, hints=hints)
        if was_open and not active and not self._native_requested:
            if self.performance_graph is not None:
                self.performance_graph(False)
            if eligible:
                self.indicator.log("Overlay closed", kind="info")

    def _foreground_allowed(self) -> bool:
        user32 = ctypes.windll.user32
        # HWND is pointer-sized. ctypes otherwise assumes a signed 32-bit int.
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
            return False
        target = self.state.current_scaled_target or {}
        # Native scaling detection can supply the target before automation has
        # copied its identity into scaling_target_pid.
        target_pid = self.state.scaling_target_pid or target.get("pid")
        if pid.value in (self.host_pid, target_pid):
            return True
        configured = self.manager.config.lossless_scaling_exe_path
        if self.host_pid is None and configured:
            # A transient telemetry outage must not unregister the toggle while
            # the verified LS presentation has focus. Check its executable,
            # rather than trusting a same-name process or a retained stale PID.
            try:
                return Path(psutil.Process(pid.value).exe()).resolve() == Path(configured).resolve()
            except (psutil.Error, OSError, ValueError):
                return False
        return False

    def dispatch_action(self, action: str) -> bool:
        with self._lock:
            return self._dispatch_action(action)

    def _set_passthrough(self, enabled: bool) -> dict:
        target = self.state.current_scaled_target or {}
        return set_passthrough(self.manager.config.lossless_scaling_exe_path, enabled,
                               expected_pid=self.host_pid,
                               target_pid=(self.state.scaling_target_pid or target.get("pid")) if enabled else None,
                               target_hwnd=(self.state.scaling_target_hwnd or target.get("hwnd")) if enabled else None)

    def _release_passthrough(self) -> None:
        self._queue_passthrough(False, report=False)
        self._input_pending = False

    def _queue_passthrough(self, enabled: bool, *, report: bool = True) -> None:
        """Serialize native I/O without holding up menu painting or shortcuts."""
        target = self.state.current_scaled_target or {}
        executable = self.manager.config.lossless_scaling_exe_path
        control = self.passthrough_control
        if control == self._set_passthrough:
            # Freeze the host and target now. Reading mutable state in the
            # worker could enable input on a different game after a handoff.
            control = partial(set_passthrough, executable, expected_pid=self.host_pid,
                              target_pid=(self.state.scaling_target_pid or target.get("pid")) if enabled else None,
                              target_hwnd=(self.state.scaling_target_hwnd or target.get("hwnd")) if enabled else None)
        self._control_serial += 1
        key = (executable, self.host_pid, self._session)
        request = (self._control_serial, key, enabled, partial(control, enabled), report)
        # Rapid open/close/open changes need only the latest queued preference
        # for that session. Keep old-session disables ahead of the new session.
        self._control_queue = [item for item in self._control_queue if item[1] != key]
        self._control_queue.append(request)
        self._control_idle.clear()
        self._input_pending = report
        if not self._control_running:
            self._control_running = True
            if self._control_submit is not None:
                self._control_submit(self._drain_control_requests)
            else:
                threading.Thread(target=self._drain_control_requests, daemon=True,
                                 name="OverlayInputControl").start()

    def _drain_control_requests(self) -> None:
        while True:
            with self._lock:
                if not self._control_queue:
                    self._control_running = False
                    self._control_idle.set()
                    return
                serial, key, enabled, control, report = self._control_queue.pop(0)
                if enabled and not self._control_request_current(serial, key):
                    if serial == self._control_serial:
                        self._input_pending = False
                    continue
            started = time.monotonic()
            error, status = None, None
            try:
                status = control()
                if not isinstance(status, dict):
                    raise ValueError("The add-on host returned an invalid overlay input status")
            except Exception as failure:
                error = failure
            with self._lock:
                # A late receipt must never reopen a closed menu or replace
                # the telemetry of another host/game session.
                if not report or not self._control_request_current(serial, key):
                    continue
                self._input_pending = False
                if error is not None:
                    logger.error("Overlay input toggle failed: desired=%s; host PID=%s; session=%s",
                                 enabled, key[1], key[2], exc_info=(type(error), error, error.__traceback__))
                self.update(status if error is None else self._last_status)
                if error is not None:
                    self.indicator.log(f"Overlay input unavailable: {error}", kind="error")
                logger.info("Overlay input background request finished in %.1f ms: enabled=%s; confirmed=%s",
                            (time.monotonic() - started) * 1000, enabled, error is None)

    def _control_request_current(self, serial, key) -> bool:
        profile = self._current_profile()
        current = ((profile.id, self.state.scaling_target_pid, self.state.scaling_target_hwnd,
                    self.state.last_scale_toggle_time) if profile else None)
        return bool(serial == self._control_serial and key[2] == self._session == current
                    and key[0] == self.manager.config.lossless_scaling_exe_path
                    and (key[1] is None or self.host_pid is None or key[1] == self.host_pid)
                    and self.eligible())

    def wait_for_input(self, timeout: float = 3.0) -> bool:
        """Drain the final disable on application shutdown, never on menu close."""
        return self._control_idle.wait(timeout)

    def _dispatch_action(self, action: str) -> bool:
        profile = self._current_profile()
        if (not self.eligible() or not profile or profile.id != self.profile_id
                or self._session != (profile.id, self.state.scaling_target_pid,
                                     self.state.scaling_target_hwnd, self.state.last_scale_toggle_time)
                or not self.foreground_check()):
            return False
        if action == "overlay_toggle":
            started = time.monotonic()
            uses_reshade = bool(profile.addon_manager_enabled and (profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled)))
            desired = not (self._manual_active if self._manual_active is not None
                           else self._native_requested or self.active)
            self._manual_active = desired
            self._input_pending = uses_reshade
            # Submit a visible frame before even starting the input worker.
            self.update(self._last_status)
            if uses_reshade:
                self._queue_passthrough(desired)
            logger.info("Overlay menu %s queued in %.1f ms; input confirmation runs separately",
                        "open" if desired else "close", (time.monotonic() - started) * 1000)
            return True
        if not self.active:
            return False
        if action == "profile_editor" and self.open_profile is not None:
            return bool(self.open_profile(profile.id, None))
        if action == "addon_manager" and self.open_addon_panel is not None and profile.addon_manager_enabled and self.manager.config.addon_manager_enabled:
            return bool(self.open_addon_panel())
        if action == "performance_graph" and self.performance_graph is not None:
            return bool(self.performance_graph())
        if action == "special_k_panel" and self._special_k_loaded:
            parts = self._special_k_binding.split("+")
            return InputSimulator.trigger_hotkey(parts[:-1], parts[-1])
        return False

    def clear(self) -> None:
        with self._lock:
            suspended = self._native_requested and not self.active
            if self._native_active or self._native_requested or self._input_pending:
                self._release_passthrough()
                self._native_active = False
                self._native_requested = False
            if suspended and self.performance_graph is not None:
                self.performance_graph(False)
            self._manual_active = None
            self._update({"available": False})
            self._session = None
            self.profile_id = None
            if self.listener is not None:
                self.listener.set_overlay_actions({})
