"""Process, PresentMon, and GPU telemetry primitives for LS benchmarks."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import psutil

from .gpu_telemetry import WindowsGpuTelemetry


CREATE_NO_WINDOW = 0x08000000
logger = logging.getLogger("LSCompanion.Benchmark")
SW_RESTORE = 9
_EnumWindowProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if os.name == "nt" else None
user32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True) if os.name == "nt" else None
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
if user32 is not None:
    for name, args, result in (
        ("EnumWindows", [_EnumWindowProc, wintypes.LPARAM], wintypes.BOOL),
        ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("GetForegroundWindow", [], wintypes.HWND),
        ("IsIconic", [wintypes.HWND], wintypes.BOOL),
        ("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        ("BringWindowToTop", [wintypes.HWND], wintypes.BOOL),
        ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
        ("PostMessageW", [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
        ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
    ):
        function = getattr(user32, name)
        function.argtypes, function.restype = args, result
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.IsWindow.argtypes = (wintypes.HWND,)
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetDC.argtypes = (wintypes.HWND,)
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.GetPixel.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
    gdi32.GetPixel.restype = wintypes.DWORD


def request_workload_close(process_id: int, hwnd: int) -> bool:
    """Ask only the owned workload window to exit, without activating it."""
    if user32 is None or not hwnd or not process_id:
        return False
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == process_id and bool(user32.PostMessageW(hwnd, 0x0010, 0, 0))


def workload_presentation_evidence(path: Path, process_id: int) -> dict:
    snapshots = []
    error = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError as failure:
        text, error = "", str(failure)
    if text:
        for line in text.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if (isinstance(value, dict) and value.get("kind") == "workload_presentation"
                    and value.get("version") == 1 and value.get("pid") == process_id):
                snapshots.append(value)
    return {"available": bool(snapshots), "snapshots": snapshots,
            "readError": error,
            "scope": "Workload Present() return values; not delivered FPS or independent ETW cap verification"}


def find_largest_window(process_id: int, timeout: float = 15.0, *, process=None) -> int:
    """Wait for and return a process's largest visible top-level window."""
    if user32 is None:
        raise RuntimeError("Window discovery requires Windows")
    deadline = time.monotonic() + timeout
    hidden_windows = 0
    while time.monotonic() < deadline:
        if process is not None:
            code = process.poll()
            if code is not None:
                raise RuntimeError(f"Benchmark application exited before its window was ready "
                                   f"(exit code {code}, 0x{code & 0xFFFFFFFF:08X}); see workload startup report and logs")
        matches: List[tuple[int, int]] = []
        callback_errors = []
        hidden_windows = 0

        def callback(raw_hwnd: int, _extra: int) -> bool:
            nonlocal hidden_windows
            try:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(raw_hwnd, ctypes.byref(pid))
                if pid.value != process_id:
                    return True
                if not user32.IsWindowVisible(raw_hwnd):
                    hidden_windows += 1
                    return True
                rect = wintypes.RECT()
                if user32.GetWindowRect(raw_hwnd, ctypes.byref(rect)):
                    area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
                    if area:
                        matches.append((area, int(raw_hwnd)))
                return True
            except Exception as error:
                callback_errors.append(error)
                return False

        callback_ref = _EnumWindowProc(callback)
        ctypes.set_last_error(0)
        enumerated = user32.EnumWindows(callback_ref, 0)
        if callback_errors:
            raise RuntimeError(f"Benchmark window discovery failed: {callback_errors[0]}") from callback_errors[0]
        if not enumerated:
            raise ctypes.WinError(ctypes.get_last_error())
        if matches:
            return max(matches)[1]
        time.sleep(0.1)
    raise RuntimeError(f"Benchmark application did not create a visible window within {timeout:g}s "
                       f"(PID {process_id}, hidden windows: {hidden_windows}); see workload startup report and logs")


def focus_window(hwnd: int, timeout: float = 2.0) -> bool:
    if user32 is None or not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)

    def focused() -> bool:
        return int(user32.GetForegroundWindow() or 0) == int(hwnd)

    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if not focused():
        # Windows restricts foreground activation. An elevated companion is
        # especially likely to be denied even when the request originated in
        # the dashboard. Temporarily join the relevant UI input queues and
        # retry without injecting a synthetic keystroke into the workload.
        current_thread = int(kernel32.GetCurrentThreadId())
        foreground = int(user32.GetForegroundWindow() or 0)
        foreground_thread = (
            int(user32.GetWindowThreadProcessId(foreground, None))
            if foreground else 0
        )
        target_thread = int(user32.GetWindowThreadProcessId(hwnd, None))
        attached = []
        try:
            for thread_id in (foreground_thread, target_thread):
                if (
                    thread_id
                    and thread_id != current_thread
                    and thread_id not in attached
                    and user32.AttachThreadInput(current_thread, thread_id, True)
                ):
                    attached.append(thread_id)
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            for thread_id in reversed(attached):
                user32.AttachThreadInput(current_thread, thread_id, False)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if focused():
            return True
        time.sleep(0.025)
    return False


def window_center(hwnd: int) -> tuple[int, int]:
    if user32 is None or not user32.IsWindow(hwnd):
        raise RuntimeError("Latency output window is unavailable")
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError()
    return ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)


def measure_visible_marker(
    hwnd: int, trigger, *, timeout: float = 0.75
) -> Dict:
    """Time input injection to a cyan/magenta marker in composed screen output.

    GetPixel observes the Windows-composed desktop, not physical panel emission.
    The bundled workload deliberately fills its frame with a marker for 120 ms.
    """
    if user32 is None:
        raise RuntimeError("Visible-output probing requires Windows")
    x, y = window_center(hwnd)
    desktop_dc = user32.GetDC(0)
    if not desktop_dc:
        raise ctypes.WinError()
    started = time.perf_counter()
    try:
        sent = bool(trigger())
        if not sent:
            return {"sent": False, "latency_ms": None, "color": None}
        deadline = started + max(0.05, timeout)
        while time.perf_counter() < deadline:
            color_ref = int(gdi32.GetPixel(desktop_dc, x, y))
            if color_ref not in (-1, 0xFFFFFFFF):
                red = color_ref & 0xFF
                green = (color_ref >> 8) & 0xFF
                blue = (color_ref >> 16) & 0xFF
                is_magenta = red >= 200 and green <= 80 and blue >= 200
                is_cyan = red <= 80 and green >= 200 and blue >= 200
                if is_magenta or is_cyan:
                    return {
                        "sent": True,
                        "latency_ms": (time.perf_counter() - started) * 1000.0,
                        "color": [red, green, blue],
                    }
            time.sleep(0.001)
        return {"sent": True, "latency_ms": None, "color": None}
    finally:
        user32.ReleaseDC(0, desktop_dc)


class PresentMonCapture:
    def __init__(self, executable: Path, output_dir: Path, *, qpc_time_ms: bool = False,
                 process_id: Optional[int] = None):
        if process_id is not None and (type(process_id) is not int or process_id <= 0):
            raise ValueError("PresentMon process ID must be a positive integer")
        self.process_id = process_id
        self.qpc_time_ms = qpc_time_ms
        self.executable = executable.resolve(strict=True)
        self.output_dir = output_dir.resolve()
        self.process: Optional[subprocess.Popen] = None
        self.session_name = f"LSHelperBenchmark-{uuid.uuid4().hex}"
        self._stderr_stream = None
        self._stdout_stream = None
        self._manifest = None

    def command(self, process_names: Sequence[str], seconds: float) -> List[str]:
        if not process_names and self.process_id is None:
            raise ValueError("PresentMon capture requires at least one process name")
        output = self.output_dir / "presentmon.csv"
        command = [
            str(self.executable),
            "--no_console_stats",
            "--multi_csv",
            "--output_file",
            str(output),
            "--session_name",
            self.session_name,
            "--timed",
            str(max(1.0, seconds)),
            "--terminate_after_timed",
        ]
        if self.qpc_time_ms:
            command.append("--qpc_time_ms")
        for name in dict.fromkeys(process_names):
            if not name or name != Path(name).name:
                raise ValueError(f"Unsafe PresentMon process name: {name!r}")
            if self.process_id is None:
                command.extend(("--process_name", name))
        if self.process_id is not None:
            command.extend(("--process_id", str(self.process_id)))
        return command

    def start(self, process_names: Sequence[str], seconds: float) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        command = self.command(process_names, seconds)
        self._manifest = {"command": command, "sessionName": self.session_name,
                          "targetPid": self.process_id, "processNames": list(process_names),
                          "startedQpcMs": time.perf_counter()*1000,
                          "seconds": seconds, "returnCode": None}
        self._write_manifest()
        self._stderr_stream = (self.output_dir / "presentmon.stderr.log").open(
            "wb"
        )
        self._stdout_stream = (self.output_dir / "presentmon.stdout.log").open("wb")
        try:
            self.process = subprocess.Popen(
                command, cwd=self.output_dir,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                stdout=self._stdout_stream, stderr=self._stderr_stream,
            )
            self._manifest["recorderPid"] = self.process.pid
        except Exception:
            self._close_stderr()
            raise
        time.sleep(0.5)
        if self.process.poll() is not None:
            self._close_stderr()
            error = self._read_stderr()
            raise RuntimeError(f"PresentMon exited before capture began: {error}")

    def wait(self, timeout: float) -> None:
        if self.process is None:
            return
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("PresentMon capture did not finish on time") from error
        self._close_stderr()
        if code != 0:
            error = self._read_stderr()
            raise RuntimeError(f"PresentMon exited with code {code}: {error}")

    def stop(self) -> None:
        if self.process is None:
            self._close_stderr()
            return
        if self.process.poll() is not None:
            self._close_stderr()
            return
        subprocess.run(
            [
                str(self.executable),
                "--session_name",
                self.session_name,
                "--terminate_existing_session",
            ],
            cwd=self.output_dir,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
        finally:
            self._close_stderr()

    def _close_stderr(self) -> None:
        if self._stderr_stream is not None:
            self._stderr_stream.close()
            self._stderr_stream = None
        if self._stdout_stream is not None:
            self._stdout_stream.close()
            self._stdout_stream = None
        self._write_manifest()

    def _read_stderr(self) -> str:
        raw = (self.output_dir / "presentmon.stderr.log").read_bytes()
        return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff"))
                          else "utf-8-sig", errors="replace").strip()

    def _write_manifest(self) -> None:
        if self._manifest is not None:
            self._manifest["returnCode"] = self.process.poll() if self.process is not None else None
            if self._manifest["returnCode"] is not None:
                self._manifest.setdefault("finishedQpcMs", time.perf_counter()*1000)
            try:
                (self.output_dir / "presentmon-capture.json").write_text(
                    json.dumps(self._manifest, indent=2), encoding="utf-8")
            except OSError:
                logger.warning("Could not save PresentMon capture metadata", exc_info=True)

    def csv_files(self) -> List[Path]:
        return list(self.output_dir.glob("presentmon*.csv"))


class GpuSampleRecorder:
    """Record Task-Manager-style busiest-engine utilization once per second."""

    def __init__(self, process_ids: Iterable[int], interval: float = 1.0):
        self.process_ids = {int(pid) for pid in process_ids if int(pid) > 0}
        self.interval = max(0.1, interval)
        self.telemetry = WindowsGpuTelemetry()
        self.samples: List[Dict] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = 0.0

    def start(self) -> None:
        if not self.telemetry.available:
            return
        self._started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            values = self.telemetry.sample_by_pid()
            self.samples.append(
                {
                    "elapsed_seconds": time.monotonic() - self._started_at,
                    "utilization": {
                        str(pid): values.get(pid) for pid in sorted(self.process_ids)
                    },
                }
            )

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 1)
        self.telemetry.close()


def find_process_id(name: str) -> Optional[int]:
    matches = []
    for process in psutil.process_iter(["name", "create_time"]):
        try:
            if (process.info.get("name") or "").casefold() == name.casefold():
                matches.append((float(process.info.get("create_time") or 0), process.pid))
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return max(matches)[1] if matches else None


__all__ = [
    "GpuSampleRecorder",
    "PresentMonCapture",
    "find_largest_window",
    "find_process_id",
    "focus_window",
    "measure_visible_marker",
    "window_center",
]
