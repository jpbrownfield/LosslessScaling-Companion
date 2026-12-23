"""Read-only, dashboard-scoped frame and per-adapter samples."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import psutil

from . import adapter_report, gpu_index_refresh
from .gpu_telemetry import WindowsGpuTelemetry
from .live_performance import stop_stream, stream_frames
from .rtss_manager import LIMIT_METHOD_VALUES, RtssProfileManager

logger = logging.getLogger("LSCompanion.DebugProfiler")


class FrameRates:
    """Keep recent intervals per swap chain. Never add a helper window's FPS to the game."""
    def __init__(self, source_pid, ls_pid):
        self.source_pid = source_pid
        self.ls_pid = ls_pid
        self.chains = {}

    def add(self, row, now):
        try:
            pid = int(row.get("ProcessID", 0))
            if not pid or pid not in (self.source_pid, self.ls_pid):
                return
            if pid == self.ls_pid:
                # Dropped or undisplayed LS frames do not count as scaled output.
                if str(row.get("Dropped", "")).casefold() in ("1", "true"):
                    return
                value = row.get("DisplayedTime", row.get("MsBetweenDisplayChange"))
            else:
                value = row.get("FrameTime", row.get("MsBetweenPresents"))
            ms = float(value)
        except (TypeError, ValueError):
            return
        if not math.isfinite(ms) or not 0 < ms <= 10000:
            return
        key = pid, row.get("SwapChainAddress")
        if key not in self.chains:
            if len(self.chains) >= 32:
                del self.chains[min(self.chains, key=lambda k: self.chains[k][-1][0] if self.chains[k] else 0)]
            self.chains[key] = deque(maxlen=2048)
        self.chains[key].append((now, ms))

    def fps(self, pid, now):
        best = ()
        for (owner, _), frames in self.chains.items():
            if owner != pid:
                continue
            while frames and now - frames[0][0] > 1.5:
                frames.popleft()
            if len(frames) > len(best):
                best = frames
        return round(1000 * len(best) / sum(ms for _, ms in best), 1) if best else None


def _luid(device):
    try:
        return (int(device["luidHigh"]) & 0xffffffff, int(device["luidLow"]) & 0xffffffff)
    except (KeyError, TypeError, ValueError):
        return None


def gpu_rows(inventory, samples, source_pid, ls_pid, device):
    # DXGI and PDH refer to the same adapter by LUID. Display order, model
    # names and LS dropdown slots can all differ, especially on hybrid systems.
    names = {}
    software = set()
    for row in (inventory.get("enumAdapters1") or inventory.get("enumAdapters") or []):
        key = _luid(row)
        if key is not None:
            if row.get("isSoftware"):
                software.add(key)
            else:
                names[key] = row.get("description") or "GPU"
    rendering = _luid(device)
    if rendering is not None:
        names.setdefault(rendering, device.get("description") or "GPU")
    rows = {(hi, lo, 0): {} for hi, lo in names}
    for adapter, usage in samples.items():
        high, low, physical = adapter.split("_")
        key = int(high, 16), int(low, 16)
        if key not in software:
            rows[(*key, int(physical))] = usage
    result = []
    for index, ((hi, lo, physical), usage) in enumerate(rows.items()):
        game = round(usage[source_pid], 1) if source_pid in usage else None
        ls = round(usage[ls_pid], 1) if ls_pid in usage else None
        if not game and not ls:
            continue
        name = names.get((hi, lo), "GPU")
        result.append({
            "id": f"{hi:08x}:{lo:08x}:{physical}", "name": name, "index": index,
            "rendering": (hi, lo) == rendering and physical == 0,
            "game": game, "ls": ls,
        })
    return result


class DebugSampler:
    def __init__(self, server):
        self.server = server
        self.telemetry = WindowsGpuTelemetry()
        self.inventory = None
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.stream = self.worker = self.target = None
        self.retry_after = 0

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            if self.stream:
                stop_stream(self.stream)

    def _end_capture(self):
        if self.worker:
            with self.lock:
                stop_stream(self.stream)
            self.worker.join(timeout=5)
        self.stream = self.worker = self.target = None

    def close(self):
        self._end_capture()
        self.telemetry.close()

    def _frames(self, pid, name, ls_pid):
        target = pid, name, ls_pid
        now = time.monotonic()
        if self.target != target:
            self._end_capture()
            self.target = target
            self.retry_after = 0
        if self.cancelled.is_set():
            return None, None, "Profiling paused"
        if not (pid and name) and not ls_pid:
            return None, None, "Waiting for a game"
        if not self.worker or not self.worker.is_alive():
            if self.stream and self.stream.get("error"):
                return None, None, self.stream["error"]
            if now >= self.retry_after:
                self.retry_after = now + 10
                self._start_capture(pid, name, ls_pid)
            if not self.stream:
                return None, None, "Install PresentMon in Performance & Benchmark to see FPS"
            if not self.worker.is_alive():
                return None, None, "PresentMon stopped. Retrying..."
        with self.lock:
            source, scaled = self.rates.fps(pid, now), self.rates.fps(ls_pid, now)
        return source, scaled, "Live" if source or scaled else "Waiting for PresentMon frames"

    def _start_capture(self, pid, name, ls_pid):
        executable = self.server._presentmon_executable()
        if not executable:
            self.stream = None
            self.worker = None
            return
        # PresentMon accepts a single PID or multiple executable names.
        # In the latter case FrameRates also checks both process IDs.
        if pid and name and ls_pid:
            filters = ["--process_name", name, "--process_name", "LosslessScaling.exe"]
        else:
            filters = ["--process_id", str(pid or ls_pid)]
        with self.lock:
            if self.cancelled.is_set():
                return
            self.stream = {"exe": str(executable), "name": "LSCompanionDebug-" + uuid.uuid4().hex,
                           "stop": threading.Event()}
            self.rates = FrameRates(pid, ls_pid)
            self.worker = threading.Thread(target=self._read, args=(self.stream, filters, self.rates),
                                           daemon=True, name="DebugPresentMon")
            self.worker.start()

    def _read(self, session, filters, rates):
        try:
            stream_frames(session, filters, self.lock, rates.add)
        except (OSError, ValueError):
            if not session["stop"].is_set():
                logger.warning("Debug frame capture failed", exc_info=True)

    def _target(self, profile):
        state = self.server.state
        if state.is_scaling_active:
            pid = state.scaling_target_pid or (state.current_scaled_target or {}).get("pid")
            if pid:
                try:
                    return pid, psutil.Process(pid).name()
                except psutil.Error:
                    pass
        elif profile:
            # The dashboard itself can be foreground. Only follow an unambiguous
            # running executable from the current profile when LS is idle.
            name = RtssProfileManager.target_name(profile)
            if name:
                matches = []
                for process in psutil.process_iter():
                    try:
                        if process.name().casefold() == name.casefold():
                            matches.append(process.pid)
                    except psutil.Error:
                        continue
                if len(matches) == 1:
                    return matches[0], name
        return None, None

    def _limiter(self, profile, name):
        cfg = self.server.config
        if not (name and profile and cfg.rtss_frame_limiting_enabled and profile.rtss.enabled
                and (profile.rtss.managed_target_process or "").casefold() == name.casefold()):
            return None
        root = self.server.rtss_manager._running_root()
        if not root or not profile.rtss.managed_install_path or root != Path(profile.rtss.managed_install_path):
            return None
        cap, method = self.server.rtss_manager.read_limiter(profile)
        mode = profile.rtss.limit_mode
        if mode == "inherit":
            mode = cfg.rtss_default_limit_mode
        status = self.server.state.dynamic_limiter_status or {}
        message = ""
        if mode == "dynamic" and status.get("profileId") == profile.id:
            message = status.get("message") or ""
        return {"limit": cap, "mode": mode, "message": message,
                "method": next((k for k, v in LIMIT_METHOD_VALUES.items() if v == method), None)}

    def sample(self):
        server, state = self.server, self.server.state
        profile = state.current_active_profile
        owner = state.scaling_owner_profile_id if state.is_scaling_active else None
        if owner or profile:
            profile = server.profile_manager.get_profile_by_id(owner or profile.id) or profile
        pid, name = self._target(profile)
        instance = server.automation._adapter_report_process() if state.is_scaling_active else None
        ls_pid = instance[0] if instance else None
        report = {}
        display = None
        if instance:
            report = adapter_report.load_latest(adapter_report.report_directory(server.profile_manager.config_dir),
                                                pid=ls_pid, created_after=instance[1]) or {}
        if state.is_scaling_active:
            display = server.automation._scaling_output_display()
            if display:
                for monitor in server.config.gpu_inventory_snapshot.get("displays", []):
                    if monitor.get("deviceName") == display and monitor.get("name"):
                        number = display.rsplit("\\", 1)[-1]
                        display = f"{monitor['name']} ({number})"
                        break
        if report.get("enumAdapters1") or report.get("enumAdapters"):
            self.inventory = report
        if self.inventory is None:
            try:
                self.inventory = gpu_index_refresh.fast_snapshot()
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                self.inventory = {}
        device = report.get("device") or {}
        samples = self.telemetry.sample_adapters(pid, ls_pid)
        source, scaled, status = self._frames(pid, name, ls_pid)
        return {"sourcePid": pid, "sourceName": name, "lsPid": ls_pid,
                "sourceFps": source, "scaledFps": scaled, "status": status,
                "renderingGpu": device.get("description"), "outputDisplay": display,
                "rtss": self._limiter(profile, name), "gpuCountersAvailable": bool(samples),
                "gpus": gpu_rows(self.inventory, samples, pid, ls_pid, device)}


class DebugProfiler:
    """One sampler shared by visible Debug tabs. Heartbeats expire abandoned views."""
    def __init__(self, server):
        self.server = server
        self.viewers = {}
        self.task = None
        self.sampler = None
        self.closed = False
        self.wake = asyncio.Event()

    def watch(self, client, enabled):
        if self.closed:
            return
        if enabled:
            self.viewers[client] = time.monotonic() + 6
            if self.task is None:
                self.task = asyncio.create_task(self._run())
        elif self.viewers.pop(client, None) and not self.viewers:
            self._pause()

    def _pause(self):
        if self.sampler:
            self.sampler.cancel()
        self.wake.set()

    async def stop(self):
        self.closed = True
        self.viewers.clear()
        self._pause()
        if self.task:
            await asyncio.shield(self.task)

    async def _run(self):
        try:
            while self.viewers:
                self.wake.clear()
                start = time.monotonic()
                for client, expiry in list(self.viewers.items()):
                    if expiry <= start:
                        self.watch(client, False)
                if not self.viewers:
                    break
                try:
                    if self.sampler is None:
                        self.sampler = await asyncio.to_thread(DebugSampler, self.server)
                    if not self.viewers or self.sampler.cancelled.is_set():
                        break
                    data = await asyncio.to_thread(self.sampler.sample)
                except Exception:
                    logger.warning("Debug profiler could not collect a sample", exc_info=True)
                    data = {"status": "Profiling unavailable", "gpus": []}
                if self.sampler and self.sampler.cancelled.is_set():
                    break
                payload = json.dumps({"type": "DEBUG_PROFILE", **data})
                for client in list(self.viewers):
                    try:
                        await asyncio.wait_for(client.send(payload), timeout=1)
                    except Exception:
                        self.watch(client, False)
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=max(0, start + 1 - time.monotonic()))
                except asyncio.TimeoutError:
                    pass
        finally:
            sampler, self.sampler = self.sampler, None
            if sampler:
                await asyncio.to_thread(sampler.close)
            self.task = None
            if self.viewers:
                self.task = asyncio.create_task(self._run())
