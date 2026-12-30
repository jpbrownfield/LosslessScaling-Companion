"""
Lossless Scaling Inspector & Log Parser.
Monitors Lossless Scaling's log files and Win32 DirectX overlay to determine:
1. Whether Lossless Scaling is actively scaling right now.
2. The exact executable, PID, window title, and resolution being scaled.
3. Live scaling metrics (LSFG frame generation, capture mode, errors).
"""

import os
import re
import glob
import logging
import ctypes
import threading
import time
from datetime import datetime, timedelta
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Dict, List, Tuple
import psutil
from .ls_settings import LosslessSettingsXml
from .process_identity import target_image

logger = logging.getLogger("LSCompanion.LSInspector")

user32 = ctypes.windll.user32


class ScaledTargetInfo:
    def __init__(
        self,
        is_active: bool = False,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        window_title: Optional[str] = None,
        exe_path: Optional[str] = None,
        capture_mode: Optional[str] = None,
        scale_factor: Optional[str] = None,
        source: str = "unknown",
        hwnd: Optional[int] = None,
    ):
        self.is_active = is_active
        self.process_name = process_name
        self.pid = pid
        self.window_title = window_title
        self.exe_path = exe_path
        self.capture_mode = capture_mode
        self.scale_factor = scale_factor
        self.source = source
        self.hwnd = hwnd

    def to_dict(self) -> Dict:
        return {
            "isActive": self.is_active,
            "processName": self.process_name,
            "pid": self.pid,
            "hwnd": self.hwnd,
            "windowTitle": self.window_title,
            "exePath": self.exe_path,
            "captureMode": self.capture_mode,
            "scaleFactor": self.scale_factor,
            "detectionSource": self.source
        }


class LosslessScalingInspector:
    # Echo 1.0.6/API 1.4: 0 disabled, 1 temporarily disabled, 2 enabled,
    # 3 countdown. Only the exact Core event is evidence, not addon chatter.
    _ECHO_STATUS_RE = re.compile(
        r"^\[(\d{2}:\d{2}:\d{2}\.\d{3})\] \[INFO\] \[Core\] Scaling status ([0-3]) "
        r"\(window ((?:0x)?[0-9a-fA-F]+), (\d+)x(\d+) -> (\d+)x(\d+), "
        r"resized [01], scale ([0-9]+(?:\.[0-9]+)?), error (-?\d+)\)$"
    )
    _ECHO_BLOCKED_RE = re.compile(
        r"^\[(\d{2}:\d{2}:\d{2}\.\d{3})\] \[ERROR\] \[Core\] Scaling blocked\. (.+)$"
    )
    # Window titles/classes that are part of LS itself or OS helpers and must
    # never count as the scaling presentation overlay. A bare WS_POPUP /
    # WS_EX_TOPMOST check matches tooltips, IME windows and 1x1 GDI+
    # helpers, which caused single-frame "detected" flicker.
    _OVERLAY_EXCLUDED_TITLE_SUBSTRINGS = (
        "lossless scaling",
        "gdi+ window",
        "cicero",
        "msctfime",
        "default ime",
        "mediacontext",
        "systemresourcenotify",
        "wpfui_th_",
    )
    # Minimum size for a real fullscreen presentation overlay. Anything
    # smaller is a tooltip, menu, or helper window.
    _OVERLAY_MIN_WIDTH = 800
    _OVERLAY_MIN_HEIGHT = 600
    # Log basenames that are never LS scaling-event logs (Special K DXGI /
    # module dumps, ReShade logs, hook/proxy diagnostics). Picking one of
    # these as "the LS log" poisons parse state, so they are skipped during
    # discovery.
    _LOG_EXCLUDED_NAME_SUBSTRINGS = (
        "crash",
        "dxgi",
        "game_output",
        "steam_api",
        "modules",
        "reshade",
        "specialk",
        "special k",
        "hook",
        "proxy",
        "lsp",
        "neural",
        "nvngx",
        "presentmon",
        "rtss",
        "lsaddonmanager",
        "addonmanager",
    )
    _SCALING_STARTED_RE = re.compile(
        r"(?:\bscaling(?:\s+session)?\s*[:=_-]?\s*"
        r"(?:started|starting|active|initialized|initialised|enabled)\b|"
        r"\b(?:start|started|starting|initialize|initialized|initialise|initialised|enable|enabled)"
        r"\s+(?:lossless\s+)?scaling\b)",
        re.IGNORECASE,
    )
    _SCALING_STOPPED_RE = re.compile(
        r"(?:\bscaling(?:\s+session)?\s*[:=_-]?\s*"
        r"(?:stopped|stopping|terminated|closed|ended|disabled)\b|"
        r"\b(?:stop|stopped|stopping|terminate|terminated|end|ended|disable|disabled)"
        r"\s+(?:lossless\s+)?scaling\b)",
        re.IGNORECASE,
    )

    def __init__(
        self,
        custom_log_path: Optional[str] = None,
        settings_xml_path: Optional[str] = None,
        lossless_exe_path: Optional[str] = None,
    ):
        self.custom_log_path = custom_log_path
        self.lossless_exe_path = lossless_exe_path
        self.active_log_file: Optional[Path] = None
        self._log_positions: Dict[Path, int] = {}
        self._log_state: Optional[bool] = None
        self._log_event_sequence = 0
        self._confirmation_baseline: Optional[int] = None
        self._confirmation_requires_log = False
        self._confirmation_expected: Optional[bool] = None
        self._confirmation_issue: Optional[str] = None
        self._confirmation_overlay_hwnd: Optional[int] = None
        self._confirmation_overlay_samples = 0
        self._inspection_lock = threading.RLock()
        self._echo_positions = {}
        self._echo_started_at = time.time()
        self._echo_confirmation_started_at = None
        self._echo_event_seen = False
        self.last_known_target = ScaledTargetInfo()
        self.settings_xml = LosslessSettingsXml(settings_xml_path)
        self._overlay_true_streak = 0
        self._overlay_false_streak = 0
        self._overlay_stable_present = False
        # Existing logs are historical evidence, not current state. Start at
        # EOF so an old unmatched "scaling started" line cannot make a new
        # Companion process report a false active session.
        self._refresh_log_files(initialize_at_end=True)
        self._parse_echo_updates(initialize_at_end=True)

    def _echo_log_files(self):
        if self.custom_log_path:
            path = Path(self.custom_log_path)
            return [path] if path.name.casefold() == "lsaddonmanager.log" and path.is_file() else []
        if not self.lossless_exe_path:
            return []
        root = Path(self.lossless_exe_path).parent
        return [path for path in (root / "logs/LSAddonManager.log", root / "LSAddonManager.log") if path.is_file()]

    @staticmethod
    def _echo_target_identity(hwnd):
        if not hwnd or not user32.IsWindow(hwnd):
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        image = target_image(pid.value)
        if not image or image[0].casefold() == "losslessscaling.exe":
            return None
        name, executable = image
        return dict(pid=pid.value, process_name=name, exe_path=executable,
                    window_title=LosslessScalingInspector._window_title(hwnd))

    def _parse_echo_updates(self, *, initialize_at_end=False):
        observed = False
        for path in self._echo_log_files():
            try:
                with path.open("rb") as stream:
                    size = path.stat().st_size
                    if initialize_at_end:
                        head = stream.read(64)
                        stream.seek(max(0, size - 64))
                        self._echo_positions[path] = (size, stream.read(64), head)
                        continue
                    position, anchor, head = self._echo_positions.get(path, (0, b"", b""))
                    prefix_changed = stream.read(len(head)) != head
                    stream.seek(max(0, position - len(anchor)))
                    if size < position or prefix_changed or stream.read(len(anchor)) != anchor:
                        position = 0  # Truncation, replacement or same-size rewrite.
                    stream.seek(position)
                    content = stream.read(2 * 1024 * 1024)
                    end = content.rfind(b"\n") + 1
                    if not end:
                        continue  # Do not consume a partially written event.
                    position += end
                    stream.seek(0)
                    head = stream.read(64)
                    stream.seek(max(0, position - 64))
                    self._echo_positions[path] = (position, stream.read(min(position, 64)), head)
                for line in content[:end].decode("utf-8", errors="replace").splitlines():
                    match = self._ECHO_STATUS_RE.fullmatch(line.strip())
                    blocked = self._ECHO_BLOCKED_RE.fullmatch(line.strip()) if self._confirmation_expected else None
                    if not match and not blocked:
                        continue
                    now = datetime.now()
                    stamp = datetime.combine(now.date(), datetime.strptime((match or blocked)[1], "%H:%M:%S.%f").time())
                    stamp = min((stamp + timedelta(days=day) for day in (-1, 0, 1)), key=lambda value: abs((now - value).total_seconds()))
                    minimum = self._echo_confirmation_started_at or self._echo_started_at
                    if not minimum - 0.002 <= stamp.timestamp() <= now.timestamp() + 1:
                        continue  # A copied/rotated historical log is not a current event.
                    if blocked:
                        # This explains a rejected start but cannot confirm a toggle.
                        self._confirmation_issue = "Addon Host blocked scaling. " + blocked[2][:180]
                        continue
                    status, hwnd, error = int(match[2]), int(match[3], 16), int(match[9])
                    if self._confirmation_expected and error:
                        self._confirmation_issue = f"Lossless Scaling reported error {error}."
                    if status in (1, 3):
                        if status == 1 and self._log_state:
                            logger.info("LS temporarily paused capture for HWND %s (error %s)", hwnd, error)
                        continue  # Countdown/pause does not confirm a toggle or release ownership.
                    active = status == 2 and error == 0
                    identity = self._echo_target_identity(hwnd) if active else None
                    if active and (not identity or any(int(match[i]) <= 0 for i in (4, 5, 6, 7))):
                        if self._confirmation_expected:
                            self._confirmation_issue = ("Companion could not verify the game window reported by LS."
                                                        if not identity else "LS reported an invalid frame size.")
                        continue
                    if active:
                        self._confirmation_issue = None
                    self.last_known_target = ScaledTargetInfo(
                        is_active=active, source="log_file", scale_factor=match[8],
                        hwnd=hwnd if active else None, **(identity or {})
                    )
                    self._log_state = active
                    self._log_event_sequence += 1
                    self._echo_event_seen = True
                    self.active_log_file = path
                    observed = True
                    logger.info("Observed Lossless Scaling state=%s from Echo Core event in %s", "active" if active else "idle", path)
            except (OSError, ValueError) as error:
                logger.debug("Could not read Echo scaling events from %s: %s", path, error)
        return observed

    @staticmethod
    def _lossless_exe_directories(configured_exe: Optional[str] = None) -> List[Path]:
        """Use the configured installation, or discover one when unconfigured."""
        directories: List[Path] = []
        if configured_exe:
            try:
                parent = Path(os.path.expandvars(configured_exe)).parent
                if parent and str(parent) not in {str(p) for p in directories}:
                    directories.append(parent)
            except Exception:
                pass
            # A Steam/source copy can run beside the private managed instance.
            # Its logs cannot confirm a command sent to the configured copy.
            return directories
        try:
            for process in psutil.process_iter(["name", "exe"]):
                try:
                    if (process.info.get("name") or "").casefold() == "losslessscaling.exe":
                        exe = process.info.get("exe")
                        if not exe:
                            try:
                                exe = process.exe()
                            except Exception:
                                exe = None
                        if exe:
                            parent = Path(exe).parent
                            if str(parent) not in {str(p) for p in directories}:
                                directories.append(parent)
                            break
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception:
            pass
        return directories

    def _candidate_log_files(self) -> List[Path]:
        """Return possible LS event logs, excluding known add-on/debug logs."""
        if self.custom_log_path:
            custom = Path(self.custom_log_path)
            if custom.name.casefold() == "lsaddonmanager.log":
                return []
            return [custom] if custom.is_file() else []
        candidate_patterns = [
            os.path.expandvars(r"%LOCALAPPDATA%\LosslessScaling\*.log"),
            os.path.expandvars(r"%LOCALAPPDATA%\LosslessScaling\logs\*.log"),
            os.path.expandvars(r"%LOCALAPPDATA%\LosslessScaling\log.txt"),
            os.path.expandvars(r"%LOCALAPPDATA%\Lossless Scaling\*.log"),
            os.path.expandvars(r"%LOCALAPPDATA%\Lossless Scaling\logs\*.log"),
            os.path.expandvars(r"%LOCALAPPDATA%\Lossless Scaling\log.txt"),
            os.path.expandvars(r"%APPDATA%\LosslessScaling\*.log"),
            os.path.expandvars(r"%APPDATA%\Lossless Scaling\*.log"),
            os.path.expandvars(r"%APPDATA%\Lossless Scaling\logs\*.log"),
        ]
        if self.lossless_exe_path:
            candidate_patterns = []
        # Resolve the real install dir instead of a hardcoded C:\ Steam path
        # (the user's install may live on another drive, e.g. J:\Steam).
        for directory in self._lossless_exe_directories(self.lossless_exe_path):
            candidate_patterns.append(str(directory / "*.log"))
            candidate_patterns.append(str(directory / "log.txt"))
            candidate_patterns.append(str(directory / "logs" / "*.log"))

        found_files: Dict[Path, float] = {}
        for pattern in candidate_patterns:
            for f in glob.glob(pattern):
                p = Path(f)
                name_lower = p.name.casefold()
                if any(key in name_lower for key in self._LOG_EXCLUDED_NAME_SUBSTRINGS):
                    continue
                if p.is_file():
                    try:
                        found_files[p] = p.stat().st_mtime
                    except OSError:
                        continue
        return [item[0] for item in sorted(found_files.items(), key=lambda item: item[1], reverse=True)]

    def _refresh_log_files(self, *, initialize_at_end: bool = False) -> List[Path]:
        candidates = self._candidate_log_files()
        for path in candidates:
            if path not in self._log_positions:
                try:
                    # A log discovered after startup may have been created for
                    # the current session, so consume it from the beginning.
                    self._log_positions[path] = path.stat().st_size if initialize_at_end else 0
                except OSError:
                    continue
        self.active_log_file = candidates[0] if candidates else None
        return candidates

    def _find_log_file(self) -> Optional[Path]:
        """Locate the newest eligible log (diagnostic compatibility helper)."""
        with self._inspection_lock:
            self._refresh_log_files()
            return self.active_log_file or next(iter(self._echo_log_files()), None)

    def parse_log_updates(self) -> Optional[ScaledTargetInfo]:
        """Tail all eligible logs and return only newly observed state events."""
        with self._inspection_lock:
            candidates = self._refresh_log_files()
            # Parse lines for target window, process, and scaling state
            saw_state_transition = False
            transition_file: Optional[Path] = None
            new_lines: List[str] = []
            for path in candidates:
                try:
                    current_size = path.stat().st_size
                    position = self._log_positions.get(path, current_size)
                    if current_size < position:
                        position = 0
                    if current_size == position:
                        continue
                    with open(path, "r", encoding="utf-8", errors="ignore") as stream:
                        stream.seek(position)
                        lines = stream.readlines()
                        self._log_positions[path] = stream.tell()
                    for line in lines:
                        if self._SCALING_STARTED_RE.search(line) or self._SCALING_STOPPED_RE.search(line):
                            transition_file = path
                        new_lines.append(line)
                except (OSError, UnicodeError) as error:
                    logger.debug("Error reading Lossless Scaling log %s: %s", path, error)

            for line in new_lines:
                line_str = line.strip()
                # Pattern examples:
                # "Scaling started for window: [Title] (PID: 1234, Proc: chrome.exe)"
                # "Target HWND: 0x00010203 - Window: YouTube - Google Chrome"
                # "Capture method: WGC, Scaling mode: LS1"
                # "Scaling stopped"
                if self._SCALING_STARTED_RE.search(line_str):
                    # Target identity belongs to this new scaling session.
                    # Never carry a previous session's PID into confirmation
                    # when the new start line omits its target details.
                    self.last_known_target.process_name = None
                    self.last_known_target.pid = None
                    self.last_known_target.hwnd = None
                    self.last_known_target.window_title = None
                    self.last_known_target.exe_path = None
                    self.last_known_target.is_active = True
                    self.last_known_target.source = "log_file"
                    self._log_state = True
                    self._log_event_sequence += 1
                    saw_state_transition = True

                    # Check for window title
                    win_match = re.search(r"(?:window|title)[:=]\s*['\"]?([^'\"\n\r]+)['\"]?", line_str, re.IGNORECASE)
                    if win_match:
                        self.last_known_target.window_title = win_match.group(1).strip()

                    # Check for process
                    proc_match = re.search(r"(?:proc|process|exe)[:=]\s*['\"]?([a-zA-Z0-9_\-\.]+\.exe)['\"]?", line_str, re.IGNORECASE)
                    if proc_match:
                        self.last_known_target.process_name = proc_match.group(1).strip()

                    # Check for PID
                    pid_match = re.search(r"PID[:=]\s*(\d+)", line_str, re.IGNORECASE)
                    if pid_match:
                        self.last_known_target.pid = int(pid_match.group(1))

                elif self._SCALING_STOPPED_RE.search(line_str):
                    self.last_known_target.is_active = False
                    self.last_known_target.hwnd = None
                    self.last_known_target.source = "log_file"
                    self._log_state = False
                    self._log_event_sequence += 1
                    saw_state_transition = True

                capture_match = re.search(r"capture(?:\s+(?:method|api))?[:=]\s*([A-Za-z0-9_-]+)", line_str, re.IGNORECASE)
                if capture_match:
                    self.last_known_target.capture_mode = capture_match.group(1)
                scale_match = re.search(r"scal(?:ing|e)(?:\s+(?:mode|factor))?[:=]\s*([A-Za-z0-9_.-]+)", line_str, re.IGNORECASE)
                if scale_match:
                    self.last_known_target.scale_factor = scale_match.group(1)

            # Only report a log observation when new scaling state actually
            # appeared. Reporting latched state on every no-op poll is what
            # kept "unknown" sources from ever clearing.
            echo_transition = self._parse_echo_updates()
            if saw_state_transition or echo_transition:
                if echo_transition:
                    return self.last_known_target
                if transition_file is not None:
                    self.active_log_file = transition_file
                    logger.info(
                        "Observed Lossless Scaling state=%s in %s",
                        "active" if self._log_state else "idle",
                        transition_file,
                    )
                return self.last_known_target
            return None

    def rebind_runtime(self, executable: str, settings_path: str) -> None:
        """Forget old clone/log identities after replacing the private runtime."""
        with self._inspection_lock:
            self.lossless_exe_path = executable
            self.settings_xml.path = Path(settings_path)
            self.active_log_file = None
            self._log_positions.clear()
            self._echo_positions.clear()
            self._log_event_sequence = 0
            self.reset_runtime_state()
            self._refresh_log_files(initialize_at_end=True)

    def reset_runtime_state(self) -> None:
        """Clear latched evidence after the real LS process has exited."""
        with self._inspection_lock:
            self._log_state = None
            self._confirmation_baseline = None
            self._confirmation_requires_log = False
            self._confirmation_expected = None
            self._confirmation_issue = None
            self._confirmation_overlay_hwnd = None
            self._confirmation_overlay_samples = 0
            self.last_known_target = ScaledTargetInfo()
            self._overlay_true_streak = 0
            self._overlay_false_streak = 0
            self._overlay_stable_present = False
            self._echo_event_seen = False
            self._echo_started_at = time.time()
            self._echo_confirmation_started_at = None
            self._parse_echo_updates(initialize_at_end=True)

    def begin_scaling_confirmation(self, expected: bool) -> None:
        """Snapshot log offsets before the hotkey so only a new event can confirm it."""
        with self._inspection_lock:
            self.parse_log_updates()
            self._confirmation_baseline = self._log_event_sequence
            present, hwnd = self.detect_lossless_scaling_overlay_window(self.lossless_exe_path)
            self._confirmation_expected = expected
            self._confirmation_issue = None
            self._confirmation_overlay_hwnd = hwnd if present else None
            self._confirmation_overlay_samples = 0
            self._echo_confirmation_started_at = time.time()
            self._confirmation_requires_log = bool(self._candidate_log_files()) or (self._echo_event_seen and bool(self._echo_log_files()))

    def end_scaling_confirmation(self) -> None:
        with self._inspection_lock:
            self._confirmation_baseline = None
            self._confirmation_requires_log = False
            self._confirmation_expected = None
            self._confirmation_issue = None
            self._confirmation_overlay_hwnd = None
            self._confirmation_overlay_samples = 0
            self._echo_confirmation_started_at = None

    def confirmation_debug_snapshot(self) -> Dict:
        """Explain unavailable or stale evidence without dumping entire log files."""
        with self._inspection_lock:
            return {
                "clone": self.lossless_exe_path,
                "logs": [str(path) for path in self._candidate_log_files()],
                "addonLogs": [str(path) for path in self._echo_log_files()],
                "requiresFreshLog": self._confirmation_requires_log,
                "confirmationIssue": self._confirmation_issue,
                "baselineSequence": self._confirmation_baseline,
                "currentSequence": self._log_event_sequence,
                "logState": self._log_state,
                "addonEventSeen": self._echo_event_seen,
                "stableOverlay": self._overlay_stable_present,
                "baselineOverlayHwnd": self._confirmation_overlay_hwnd,
                "transitionSamples": self._confirmation_overlay_samples,
                "lastTarget": self.last_known_target.to_dict(),
            }

    @classmethod
    def _window_title(cls, hwnd) -> str:
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            return buff.value or ""
        except Exception:
            return ""

    @classmethod
    def detect_lossless_scaling_overlay_window(cls, executable: Optional[str] = None) -> Tuple[bool, Optional[int]]:
        """
        Detects whether Lossless Scaling has instantiated its DirectX top-most
        presentation overlay window. Returns (is_overlay_active, overlay_hwnd).

        The overlay must be a large borderless/topmost window owned by
        LosslessScaling.exe. Small helper windows (tooltips, IME, 1x1 GDI+),
        the "Lossless Scaling" config GUI, and invisible non-presentation
        windows are excluded so a transient popup can't flash a
        single-frame "detected".
        """
        overlay_found = False
        overlay_hwnd = None
        wanted = str(Path(os.path.expandvars(executable)).resolve()).casefold() if executable else None

        # Enum all top-level windows looking for LosslessScaling.exe's render overlay
        def enum_cb(hwnd, extra):
            nonlocal overlay_found, overlay_hwnd
            # The HWND must be a live window that is actually visible right
            # now. Zombie handles from a torn-down overlay (GetWindowRect /
            # style reads returning zeros) previously matched on rect + style
            # alone and flipped detection for a single poll.
            if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return True

            try:
                proc = psutil.Process(pid.value)
                if (proc.name() or "").casefold() != "losslessscaling.exe":
                    return True
                if wanted and str(Path(proc.exe()).resolve()).casefold() != wanted:
                    return True
            except Exception:
                return True

            try:
                style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
                ex_style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
                if not style and not ex_style:
                    # Stale/torn-down handle: real windows always report style bits.
                    return True
                # The advanced panel and WPF settings window are control
                # surfaces, even if embedded, maximized, or made topmost.
                class_name = ctypes.create_unicode_buffer(256)
                if not user32.GetClassNameW(wintypes.HWND(hwnd), class_name, len(class_name)):
                    return True
                if class_name.value == "LSAddonManagerClass" or class_name.value.startswith("HwndWrapper["):
                    return True
                if style & (0x40000000 | 0x00C00000):  # WS_CHILD / WS_CAPTION
                    return True
                title = cls._window_title(hwnd)
                title_lower = title.casefold()
                if any(key in title_lower for key in cls._OVERLAY_EXCLUDED_TITLE_SUBSTRINGS):
                    return True

                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                width = rect.right - rect.left
                height = rect.bottom - rect.top
                if width < cls._OVERLAY_MIN_WIDTH or height < cls._OVERLAY_MIN_HEIGHT:
                    return True

                # Check window style: overlay windows typically have WS_POPUP (0x80000000) or WS_EX_TOPMOST (0x00000008)
                style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
                ex_style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE

                # The render overlay is borderless and covers monitor bounds
                if (ex_style & 0x00000008) or (style & 0x80000000) or "Overlay" in title:
                    overlay_found = True
                    overlay_hwnd = hwnd
                    return False
            except Exception:
                pass
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        # Keep a live reference to the thunk for the duration of the
        # enumeration; passing a temporary lets GC free it mid-callback
        # and AV the interpreter (0xc0000005 in python312.dll).
        overlay_enum_ref = WNDENUMPROC(enum_cb)
        user32.EnumWindows(overlay_enum_ref, 0)

        return overlay_found, overlay_hwnd

    # Consecutive agreeing polls required before a raw observation flips
    # the reported state. One stray HWND match no longer flashes "active"
    # for a single monitor tick.
    _OVERLAY_ACTIVATE_STREAK = 2
    _OVERLAY_DEACTIVATE_STREAK = 3

    def _stable_overlay_present(self, raw_present: bool) -> bool:
        if raw_present:
            self._overlay_true_streak += 1
            self._overlay_false_streak = 0
        else:
            self._overlay_false_streak += 1
            self._overlay_true_streak = 0
        if self._overlay_stable_present:
            if self._overlay_false_streak >= self._OVERLAY_DEACTIVATE_STREAK:
                self._overlay_stable_present = False
        elif self._overlay_true_streak >= self._OVERLAY_ACTIVATE_STREAK:
            self._overlay_stable_present = True
        return self._overlay_stable_present

    def inspect_current_scaling_target(
        self,
        fallback_foreground: bool = True,
        settings_profile_title: Optional[str] = None,
    ) -> ScaledTargetInfo:
        with self._inspection_lock:
            return self._inspect_current_scaling_target(
                fallback_foreground=fallback_foreground,
                settings_profile_title=settings_profile_title,
            )

    def probe_scaling_state(self) -> Optional[bool]:
        """Return observed LS state for command confirmation, never command intent."""
        observation = self.probe_scaling_observation()
        return None if observation is None else bool(observation["isActive"])

    def probe_scaling_observation(self) -> Optional[Dict]:
        """Return observed state and target identity for command confirmation."""
        target = self.inspect_current_scaling_target(fallback_foreground=True)
        with self._inspection_lock:
            if (
                self._confirmation_baseline is not None
                and self._confirmation_requires_log
                and self._log_event_sequence == self._confirmation_baseline
            ):
                return None
        return None if target.source == "unknown" else target.to_dict()

    def _inspect_current_scaling_target(
        self,
        fallback_foreground: bool = True,
        settings_profile_title: Optional[str] = None,
    ) -> ScaledTargetInfo:
        """
        Combines log parsing + Win32 overlay checks + foreground tracking
        to accurately report what application is being scaled.
        """
        # 1. Check Win32 DirectX overlay (debounced: a single-frame match
        # must not flip the reported state)
        raw_overlay_present, overlay_hwnd = self.detect_lossless_scaling_overlay_window(self.lossless_exe_path)
        is_overlay_present = self._stable_overlay_present(raw_overlay_present)

        # 2. Check logs for new events
        self.parse_log_updates()

        if self._confirmation_baseline is not None and self._log_event_sequence == self._confirmation_baseline:
            changed = (
                bool(raw_overlay_present and overlay_hwnd and overlay_hwnd != self._confirmation_overlay_hwnd)
                if self._confirmation_expected else
                bool(self._confirmation_overlay_hwnd and not raw_overlay_present)
            )
            self._confirmation_overlay_samples = self._confirmation_overlay_samples + 1 if changed else 0
            required = self._OVERLAY_ACTIVATE_STREAK if self._confirmation_expected else self._OVERLAY_DEACTIVATE_STREAK
            if self._confirmation_overlay_samples >= required:
                self._log_state = None
                self.last_known_target = ScaledTargetInfo()
                self._confirmation_requires_log = False

        # 3. Explicit log transitions are authoritative for this LS process.
        # The overlay is only a fallback if no eligible log has produced a
        # state event. In particular, a false-positive HWND cannot turn a
        # logged "stopped" state back into "active".
        target = ScaledTargetInfo()
        target.is_active = self._log_state if self._log_state is not None else is_overlay_present
        target.capture_mode = self.last_known_target.capture_mode
        target.scale_factor = self.last_known_target.scale_factor
        if self._log_state is not None:
            target.source = "log_file"
        elif is_overlay_present:
            target.source = "overlay_window"
        elif self._overlay_false_streak >= self._OVERLAY_DEACTIVATE_STREAK:
            target.source = "overlay_absent"
        else:
            target.source = "unknown"

        settings_profile = self.settings_xml.get_profile(settings_profile_title)
        if settings_profile:
            target.capture_mode = target.capture_mode or settings_profile.get("CaptureApi")
            target.scale_factor = target.scale_factor or settings_profile.get("ScaleFactor") or settings_profile.get("ScalingType")

        if self.last_known_target.process_name:
            target.process_name = self.last_known_target.process_name
            target.window_title = self.last_known_target.window_title
            target.pid = self.last_known_target.pid
            target.exe_path = self.last_known_target.exe_path
            target.hwnd = self.last_known_target.hwnd if target.is_active else None

        # If log didn't specify the PID/process, resolve from current/tracked foreground window
        # Only for authoritative sources (overlay / fresh log event). Falling
        # back to "whatever is focused" on an unknown/idle poll is what
        # stamped VS Code (or any foreground app) as the scaling target and
        # flipped the UI to detected for a frame.
        if (
            target.is_active
            and target.source in ("overlay_window", "log_file")
            and (not target.process_name or not target.pid or not target.hwnd)
            and fallback_foreground
        ):
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    try:
                        if target.pid and pid.value != target.pid:
                            return target
                        image = target_image(pid.value)
                        if not image:
                            return target
                        name, executable = image
                        if target.process_name and name.casefold() != target.process_name.casefold():
                            return target
                        target.pid = pid.value
                        target.hwnd = int(hwnd)
                        target.process_name = target.process_name or name
                        target.exe_path = executable
                        length = user32.GetWindowTextLengthW(hwnd)
                        buff = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(hwnd, buff, length + 1)
                        target.window_title = buff.value
                        target.source = "win32_window_hook"
                    except Exception:
                        pass

        return target
