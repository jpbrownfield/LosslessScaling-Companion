"""Idle-only process discovery and one cancellable profile preparation worker."""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import logging
import threading
import time

import psutil

logger = logging.getLogger("LSCompanion.ProfilePreparation")


@dataclass(frozen=True)
class PreparationTarget:
    profile_id: str
    pid: int
    created: float
    executable: str
    hwnd: int
    signature: str


class ProfilePreparation:
    def __init__(self, automation):
        self.owner = automation
        self._gate = threading.Lock()
        self._wake = threading.Event()
        self._worker = None
        self._stopped = False
        self._target = None
        self._pending = None
        self._running_job = None
        self._generation = 0
        self._finished = {}
        self._warm = None

    def signature(self, profile):
        cfg = self.owner.profile_manager.config
        data = {"profile": profile.model_dump(mode="json"),
                "host": cfg.addon_manager.model_dump(mode="json"), "hostEnabled": cfg.addon_manager_enabled,
                "runtime": cfg.lossless_scaling_exe_path, "settings": cfg.lossless_settings_xml_path,
                "hotkey": cfg.reshade_overlay_hotkey,
                "white": cfg.reshade_sdr_white.model_dump(mode="json"),
                "gpu": [cfg.preferred_scaling_gpu_device_id, cfg.preferred_scaling_gpu_name,
                        cfg.auto_route_gpu_to_display, cfg.ls_gpu_id_map, cfg.ls_display_id_map]}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def idle(self):
        owner, state = self.owner, self.owner.state
        return not (self._stopped or state.is_scaling_active or state.update_in_progress
                    or state.benchmark_mode_active or state.gpu_mapping_in_progress
                    or owner.profile_manager.repair_session or owner.profile_changes_blocked()
                    or owner._scaling_confirmation_failed or owner._pending_profile_restart
                    or owner._verifying_route or owner._targeted_gpu_test_active
                    or not owner.profile_manager.config.lossless_scaling_exe_path
                    or not owner.profile_manager.config.lossless_control_configured
                    or not owner.profile_manager.config.disable_native_auto_scale)

    def cancel(self):
        with self._gate:
            self._generation += 1
            self._target = self._pending = None

    def stop(self):
        self._stopped = True
        self.cancel()
        self._wake.set()

    def discover(self):
        """Only explicit executable matches; no default guess for background PIDs."""
        owner = self.owner
        profiles = [p for p in owner.profile_manager.config.profiles if not p.is_default]
        names = set().union(*(owner.profile_manager._profile_process_names(p) for p in profiles))
        if not names:
            return None
        foreground_pid, foreground_hwnd = owner.process_watcher.foreground_window_identity()
        candidates = []
        for process in psutil.process_iter():
            try:
                if process.name().casefold() not in names:
                    continue
                info = process.as_dict(attrs=["pid", "name", "exe", "create_time"])
                profile = owner.profile_manager.match_target_profile(
                    process_name=info["name"], executable_path=info["exe"])
                if (profile is None or profile.is_default or not info["exe"]
                        or not isinstance(info["create_time"], (int, float))
                        or owner._auto_scaling_suppressed(info["pid"])):
                    continue
                # Browser child processes share the executable. Prepare their
                # profile only for the actual foreground window's owner.
                if owner._is_browser_profile(profile) and info["pid"] != foreground_pid:
                    continue
                candidates.append((info["pid"] == foreground_pid, info["create_time"], info, profile))
            except (psutil.Error, OSError):
                continue
        if not candidates:
            return None
        games = [row for row in candidates if not owner._is_browser_profile(row[3])]
        if games:
            candidates = games
        _, created, info, profile = max(candidates, key=lambda row: (row[0], row[1], row[2]["pid"]))
        hwnd = (foreground_hwnd if info["pid"] == foreground_pid else
                owner.process_watcher._visible_hwnd_for_pid(info["pid"])) or 0
        return PreparationTarget(profile.id, info["pid"], created, info["exe"], int(hwnd), self.signature(profile))

    def poll(self):
        if not self.idle() or self.owner.process_watcher is None:
            self.cancel()
            return
        target = self.discover()
        with self._gate:
            if target != self._target:
                self._generation += 1
                self._target = target
                self._pending = None
            if target is None or self._pending is not None:
                return
            if self._running_job == (target, self._generation):
                return
            # Successes are revisited only after an identity/settings change;
            # unavailable assets get a bounded retry, never a per-tick loop.
            finished = self._finished.get(target)
            if finished is not None and (finished == float("inf") or time.monotonic() < finished):
                if not target.hwnd or self.is_warm_target(target):
                    return
                if finished != float("inf"):
                    return
            self._pending = (target, self._generation)
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, daemon=True, name="LSProfilePreparation")
                self._worker.start()
            self._wake.set()

    def is_warm_target(self, target):
        # Caller already holds _gate, or uses a snapshot of immutable tuples.
        return self._warm == (target, self.owner.process_watcher.lossless_launch_generation)

    def is_prepared(self, profile, pid, hwnd):
        if profile is None:
            return False
        with self._gate:
            warm = self._warm
        return bool(warm and warm[0].profile_id == profile.id and warm[0].pid == pid
                    and (hwnd is None or warm[0].hwnd == hwnd) and warm[0].signature == self.signature(profile)
                    and warm[1] == self.owner.process_watcher.lossless_launch_generation)

    def valid(self, target, generation, *, check_signature=True):
        with self._gate:
            current = self._target == target and self._generation == generation
        if not current or not self.idle():
            return False
        # The regular observer is debounced. Never replace an actual capture
        # that started externally before the next monitor tick reconciles it.
        if self.owner.process_watcher.scaling_output_present():
            return False
        profile = self.owner.profile_manager.get_profile_by_id(target.profile_id)
        if profile is None or (check_signature and self.signature(profile) != target.signature):
            return False
        try:
            process = psutil.Process(target.pid)
            return (process.is_running() and process.create_time() == target.created
                    and (not target.hwnd or self.owner.process_watcher.window_identity_valid(target.pid, target.hwnd)))
        except psutil.Error:
            return False

    def _run(self):
        while not self._stopped:
            self._wake.wait()
            self._wake.clear()
            with self._gate:
                job, self._pending = self._pending, None
                self._running_job = job
            if job is not None:
                try:
                    self._prepare(*job)
                finally:
                    with self._gate:
                        self._running_job = None

    def _prepare(self, target, generation):
        owner = self.owner
        # The locked activation can itself bind an imported NR model or refresh
        # derived GPU IDs. Request generation still cancels external operations.
        valid = lambda: self.valid(target, generation, check_signature=False)
        try:
            with owner._lock:
                if not self.valid(target, generation):
                    return
                profile = owner.profile_manager.get_profile_by_id(target.profile_id)
                started = time.monotonic()
                logger.info("Preparing '%s' for PID %s (%s)", profile.name, target.pid,
                            "window ready" if target.hwnd else "waiting for first window")
                if not target.hwnd:
                    owner.resolve_deployment_files(profile.model_copy(deep=True), resolve_output_monitor=False,
                                                   provision_assets=False)
                else:
                    if not owner.activate_profile(profile, target.executable, force=True, suppress_auto_scale=True,
                                                  target_pid=target.pid, target_hwnd=target.hwnd,
                                                  source="process preparation", preparation_valid=valid):
                        if valid():
                            self._retry_later(target)
                        return
                    if not valid():
                        return
                with self._gate:
                    if self._target != target or self._generation != generation:
                        return
                    prepared = replace(target, signature=self.signature(profile))
                    if target.hwnd:
                        self._warm = (prepared, owner.process_watcher.lossless_launch_generation)
                    self._finished[prepared] = float("inf")
                    while len(self._finished) > 16:
                        self._finished.pop(next(iter(self._finished)))
                logger.info("Profile '%s' %s in %.2fs (PID=%s, HWND=%s)", profile.name,
                            "warmed" if target.hwnd else "assets prepared", time.monotonic()-started,
                            target.pid, target.hwnd)
        except Exception:
            logger.exception("Profile preparation failed for PID %s; normal scaling can retry", target.pid)
            self._retry_later(target)

    def _retry_later(self, target):
        with self._gate:
            self._finished[target] = time.monotonic()+30
            while len(self._finished) > 16:
                self._finished.pop(next(iter(self._finished)))
