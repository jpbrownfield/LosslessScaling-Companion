"""
Process and Window monitoring service.
Monitors foreground window transitions and enumerates running applications for profiling.
"""

import ctypes
from ctypes import wintypes
import logging
import os
import threading
import time
from typing import Callable, List, Dict, Optional, Tuple
import psutil
import subprocess
from pathlib import Path

from ..core.profile_manager import ProfileManager
from ..core.models import HotkeyConfig
from ..core.state import AppState
from .ls_settings import LosslessSettingsXml
from .process_identity import target_image, windows_process_names
from .proxy_menu import AddonManagerMenuController
from .startup_guard import launch_hidden
from .external_process import external_dll_search
from .cursor_recovery import CursorRecovery, CursorRecoveryEvents

logger = logging.getLogger("LSCompanion.ProcessWatcher")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.SendMessageTimeoutW.argtypes = (
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
)
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

class ProcessInfo:
    def __init__(self, pid: int, name: str, exe_path: Optional[str], title: str, hwnd: Optional[int] = None):
        self.pid = pid
        self.name = name
        self.exe_path = exe_path
        self.title = title
        self.hwnd = hwnd

    def to_dict(self) -> Dict:
        return {
            "pid": self.pid,
            "name": self.name,
            "exePath": self.exe_path,
            "title": self.title
        }


class ProcessWatcher:
    def __init__(
        self,
        profile_manager: ProfileManager,
        state: AppState,
        on_profile_changed: Optional[Callable] = None,
        lossless_settings: Optional[LosslessSettingsXml] = None,
        proxy_menu: Optional[AddonManagerMenuController] = None,
        on_scaling_target_closed: Optional[Callable] = None,
        on_lossless_scaling_started: Optional[Callable[[], None]] = None,
    ):
        self.profile_manager = profile_manager
        self.state = state
        self._last_foreground_pid: Optional[int] = None
        self._last_foreground_hwnd: Optional[int] = None
        self._recent_unscaled_foreground: Optional[Tuple[float, ProcessInfo]] = None
        self._cursor_recovery = CursorRecovery()
        self._cursor_events = CursorRecoveryEvents(
            state, lambda: bool(
                getattr(self.profile_manager.config, "restore_game_cursor_on_focus", True)
                and not getattr(self.profile_manager, "repair_session", False)
                and not getattr(self.state, "gpu_mapping_in_progress", False)))
        self.on_profile_changed = on_profile_changed
        self.on_scaling_target_closed = on_scaling_target_closed
        self.on_lossless_scaling_started = on_lossless_scaling_started
        self.lossless_launch_generation = 0
        self._startup_launch_failed = False
        self._inherited_ls_instance = None
        self._conflict_retry_after = {}
        self._lossless_lifecycle_lock = threading.RLock()
        self.lossless_settings = lossless_settings
        self.proxy_menu = proxy_menu or AddonManagerMenuController(state)

    def scaling_session_target_alive(self) -> bool:
        """Whether a live scaling session's target can still exist.

        Unknown targets (never identified) are assumed alive; ending those
        sessions is the observed-state reconciler's job.
        """
        pid = int(getattr(self.state, "scaling_target_pid", 0) or 0)
        hwnd = int(getattr(self.state, "scaling_target_hwnd", 0) or 0)
        if pid:
            try:
                return bool(psutil.Process(pid).is_running())
            except psutil.NoSuchProcess:
                return False
            except psutil.ZombieProcess:
                return False
            except psutil.AccessDenied:
                # Cannot verify an inaccessible process; assume it is alive
                # rather than killing a session that may be healthy.
                return True
            except Exception:
                return True
        if hwnd:
            try:
                return bool(user32.IsWindow(hwnd))
            except Exception:
                return True
        return True

    @staticmethod
    def get_foreground_window_info() -> Optional[ProcessInfo]:
        """Gets info for the currently focused foreground window."""
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        length = user32.GetWindowTextLengthW(hwnd)
        buff = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buff, length + 1)
        title = buff.value

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None

        image = target_image(pid.value)
        if not image:
            return None
        name, exe_path = image
        if not exe_path and ProcessWatcher.foreground_window_identity() != (pid.value, int(hwnd)):
            return None
        return ProcessInfo(pid=pid.value, name=name, exe_path=exe_path, title=title, hwnd=int(hwnd))

    @staticmethod
    def get_processes_with_visible_windows() -> Dict[int, str]:
        """
        Enumerates all top-level visible non-cloaked windows that have non-empty titles
        and standard window sizes, returning a map of PID -> Window Title.
        """
        pid_to_title: Dict[int, str] = {}

        # DWM Cloaked window attribute constant
        DWMWA_CLOAKED = 14
        dwmapi = None
        try:
            dwmapi = ctypes.windll.dwmapi
        except Exception:
            pass

        def enum_window_callback(hwnd, extra):
            # Check basic visibility
            if not user32.IsWindowVisible(hwnd):
                return True

            # Ignore tooltips, dialogs without taskbar presence or zero-sized windows
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width <= 100 or height <= 100:
                return True

            # Check DWM Cloaked state (virtual desktop / UWP suspended background apps)
            if dwmapi:
                cloaked = ctypes.c_int(0)
                res = dwmapi.DwmGetWindowAttribute(
                    hwnd,
                    ctypes.c_uint(DWMWA_CLOAKED),
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked)
                )
                if res == 0 and cloaked.value != 0:
                    return True

            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True

            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            title = buff.value.strip()

            if not title:
                return True

            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and pid.value not in pid_to_title:
                pid_to_title[pid.value] = title

            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        # Keep a live reference to the thunk for the duration of the
        # enumeration; passing a temporary lets GC free it mid-callback
        # and AV the interpreter (0xc0000005 in python312.dll).
        title_enum_ref = WNDENUMPROC(enum_window_callback)
        user32.EnumWindows(title_enum_ref, 0)
        return pid_to_title

    @classmethod
    def find_visible_window_for_process(
        cls, *, process_name: Optional[str] = None, pid: Optional[int] = None
    ) -> Optional[ProcessInfo]:
        """Find a real visible top-level window, preferring an exact Process Lasso PID."""
        return cls.find_window_for_process(process_name=process_name, pid=pid, visible_windows_only=True)

    @classmethod
    def find_window_for_process(
        cls, *, process_name: Optional[str] = None, pid: Optional[int] = None,
        visible_windows_only: bool = False,
    ) -> Optional[ProcessInfo]:
        requested_name = process_name.casefold() if process_name else None
        # The dashboard groups identical names. Window lookup must see every
        # instance, including a second instance with the requested PID.
        for item in cls.list_running_executables(visible_windows_only=visible_windows_only,
                                                 filter_system=False, unique_names=False):
            if pid is not None and item["pid"] != pid:
                continue
            if requested_name and item["name"].casefold() != requested_name:
                continue
            hwnd = cls._visible_hwnd_for_pid(item["pid"], include_hidden=not visible_windows_only)
            if hwnd:
                length = user32.GetWindowTextLengthW(hwnd)
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title, length + 1)
                return ProcessInfo(
                    item["pid"], item["name"], item["exePath"], title.value, hwnd
                )
        return None

    @staticmethod
    def _visible_hwnd_for_pid(pid: int, *, include_hidden: bool = False) -> Optional[int]:
        result = []

        def callback(hwnd, _extra):
            owner_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if owner_pid.value != pid or (not include_hidden and not user32.IsWindowVisible(hwnd)):
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if (include_hidden and user32.IsIconic(hwnd)) or (
                rect.right - rect.left > 100 and rect.bottom - rect.top > 100
            ):
                if include_hidden and not user32.IsWindowVisible(hwnd):
                    result.append(int(hwnd))
                    return True
                result.insert(0, int(hwnd))
                return False
            return True

        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        # Keep a live reference to the thunk for the duration of the
        # enumeration; passing a temporary lets GC free it mid-callback
        # and AV the interpreter (0xc0000005 in python312.dll).
        hwnd_callback_ref = callback_type(callback)
        user32.EnumWindows(hwnd_callback_ref, 0)
        return result[0] if result else None

    def focus_window(self, info: ProcessInfo, *, restore_hidden: bool = False) -> bool:
        """Focus the confirmed target so Lossless Scaling's global hotkey targets it."""
        if restore_hidden:
            if not info.hwnd or not user32.IsWindow(info.hwnd):
                return False
            owner_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(info.hwnd, ctypes.byref(owner_pid))
            if owner_pid.value != info.pid:
                return False
            if user32.IsIconic(info.hwnd) or not user32.IsWindowVisible(info.hwnd):
                user32.ShowWindow(info.hwnd, 9)
        if not self.focus_window_identity(info.pid, info.hwnd):
            return False
        self._last_foreground_pid = info.pid
        self._last_foreground_hwnd = info.hwnd
        self.state.current_foreground_process = info.name
        self.state.current_foreground_window_title = info.title
        self.state.current_foreground_exe_path = info.exe_path
        self.state.current_foreground_hwnd = info.hwnd
        return True

    def focus_window_identity(self, pid: int, hwnd: Optional[int]) -> bool:
        """Focus and verify the exact PID/HWND pair selected for auto-scaling."""
        if not pid or not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return False
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != pid:
            return False
        if int(user32.GetForegroundWindow() or 0) != int(hwnd):
            from .performance_benchmark import focus_window

            if not focus_window(int(hwnd)):
                return False
        time.sleep(0.1)
        focused_hwnd = int(user32.GetForegroundWindow() or 0)
        focused_pid = wintypes.DWORD()
        if focused_hwnd:
            user32.GetWindowThreadProcessId(focused_hwnd, ctypes.byref(focused_pid))
        return focused_hwnd == int(hwnd) and focused_pid.value == pid

    @staticmethod
    def foreground_window_identity() -> tuple[int, int]:
        hwnd = int(user32.GetForegroundWindow() or 0)
        pid = wintypes.DWORD()
        if hwnd:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value), hwnd

    def target_is_foreground(self, pid: int, hwnd: int) -> bool:
        return self.foreground_window_identity() == (int(pid), int(hwnd))

    def recent_unscaled_foreground_target(
        self, expected_process_name: Optional[str] = None
    ) -> Optional[ProcessInfo]:
        """Return a recent pre-scaling foreground window only if its identity still holds."""
        recent = self._recent_unscaled_foreground
        if not recent or time.monotonic() - recent[0] > 5.0:
            return None
        info = recent[1]
        if expected_process_name and info.name.casefold() != expected_process_name.casefold():
            return None
        if not user32.IsWindow(info.hwnd) or not user32.IsWindowVisible(info.hwnd):
            return None
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(info.hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != info.pid:
            return None
        try:
            image = target_image(info.pid, include_path=False)
            if not image or image[0].casefold() != info.name.casefold():
                return None
            foreground_pid, _foreground_hwnd = self.foreground_window_identity()
            if foreground_pid != info.pid and (
                not foreground_pid
                or psutil.Process(foreground_pid).name().casefold() != "losslessscaling.exe"
            ):
                return None
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return None
        return info

    def maintain_scaling_target_foreground(self, pid: int, hwnd: int) -> bool:
        """Refocus after LS steals focus, but never override a user app switch."""
        foreground_pid, foreground_hwnd = self.foreground_window_identity()
        if (foreground_pid, foreground_hwnd) == (int(pid), int(hwnd)):
            return True
        configured = self.profile_manager.config.lossless_scaling_exe_path
        try:
            foreground_name = psutil.Process(foreground_pid).name().casefold()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return False
        if foreground_name != "losslessscaling.exe":
            return False
        if configured:
            try:
                foreground_exe = psutil.Process(foreground_pid).exe()
                if Path(foreground_exe).resolve() != Path(configured).resolve():
                    return False
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                return False
        return self.focus_window_identity(pid, hwnd)

    def invalidate_foreground_cache(self) -> None:
        """Force the next monitor tick to reconsider the current foreground app."""
        self._last_foreground_pid = None
        self._last_foreground_hwnd = None

    @classmethod
    def list_running_executables(cls, visible_windows_only: bool = True, filter_system: bool = True,
                                 *, unique_names: bool = True) -> List[Dict]:
        """
        Lists interactive running processes for user profile selection.
        If visible_windows_only=True, only includes processes with real visible GUI windows.
        """
        results = []
        ignored_system = {
            'svchost.exe', 'system', 'registry', 'smss.exe', 'csrss.exe',
            'wininit.exe', 'services.exe', 'lsass.exe', 'winlogon.exe',
            'fontdrvhost.exe', 'dwm.exe', 'runtimebroker.exe', 'searchhost.exe',
            'taskhostw.exe', 'sihost.exe', 'ctfmon.exe', 'conhost.exe',
            'losslessscaling.exe', 'applicationframehost.exe', 'shellexperiencehost.exe'
        }

        # Step 1: Query visible top-level windows
        visible_window_map = cls.get_processes_with_visible_windows()

        seen_names = set()
        snapshot = None
        for p in psutil.process_iter(['pid', 'name', 'exe']):
            try:
                pid = p.info['pid']
                name = p.info['name']
                if not name and pid in visible_window_map:
                    if snapshot is None:
                        try:
                            snapshot = windows_process_names()
                        except OSError:
                            snapshot = {}
                    name = snapshot.get(pid)
                if not name:
                    continue
                name_lower = name.lower()

                if filter_system and name_lower in ignored_system:
                    continue

                # If filtering for active windows, require the PID to own a visible GUI window
                has_window = pid in visible_window_map
                if visible_windows_only and not has_window:
                    continue

                if unique_names and name_lower in seen_names:
                    continue

                exe = p.info.get('exe') or ""
                window_title = visible_window_map.get(pid, "")

                seen_names.add(name_lower)
                results.append({
                    "pid": pid,
                    "name": name,
                    "exePath": exe,
                    "windowTitle": window_title,
                    "hasVisibleWindow": has_window
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        results.sort(key=lambda x: (not x.get('hasVisibleWindow', False), x['name'].lower()))
        return results

    def check_is_lossless_scaling_running(self) -> bool:
        """Check whether the configured real Lossless Scaling executable is active."""
        configured = self.profile_manager.config.lossless_scaling_exe_path
        try:
            configured_path = Path(configured).resolve() if configured else None
        except OSError:
            configured_path = None
        if not configured_path or not configured_path.is_file():
            self.state.lossless_scaling_running = False
            return False
        configured_key = str(configured_path).casefold()
        for p in psutil.process_iter():
            try:
                # process_iter reuses Process objects across threads. Other
                # enumerators can replace .info with a different set of attrs.
                info = p.as_dict(attrs=['name', 'exe'])
                process_path = info.get('exe')
                if (
                    info.get('name')
                    and info['name'].casefold() == 'losslessscaling.exe'
                    and process_path
                    and str(Path(process_path).resolve()).casefold() == configured_key
                ):
                    self.state.lossless_scaling_running = True
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        self.state.lossless_scaling_running = False
        return False

    def lossless_scaling_instance(self):
        """Exact PID and birth time, including externally replaced instances."""
        from .adapter_report import configured_process
        return configured_process(self.profile_manager.config.lossless_scaling_exe_path)

    def lossless_scaling_ui_ready(self, pid: int) -> bool:
        """Probe the managed UI message loop without showing its hidden window.

        LS installs its keyboard hook before showing its main WPF window.
        Process age alone cannot establish that initialization has reached it.
        """
        responsive = False
        window_class_prefix = "WindowsForms10." if self.state.simulation_mode else "HwndWrapper["

        def inspect(hwnd, _):
            nonlocal responsive
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid:
                return True
            class_name = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_name, len(class_name))
            style = user32.GetWindowLongW(hwnd, -16)
            if (not class_name.value.startswith(window_class_prefix)
                    or style & 0x40000000 or not style & 0x00C00000):
                return True
            result = ctypes.c_size_t()
            # WM_NULL; bounded even if the UI thread is stuck in engine startup.
            responsive = bool(user32.SendMessageTimeoutW(
                hwnd, 0, 0, 0, 0x0001 | 0x0002 | 0x0020, 100,
                ctypes.byref(result)))
            return not responsive

        callback = _WNDENUMPROC(inspect)
        if not user32.EnumWindows(callback, 0) and not responsive:
            return False
        return responsive

    def scaling_output_present(self) -> bool:
        from .ls_inspector import LosslessScalingInspector
        return LosslessScalingInspector.detect_lossless_scaling_overlay_window(
            self.profile_manager.config.lossless_scaling_exe_path)[0]

    def scaling_output_display(self) -> Optional[str]:
        """Observe the presentation window, independently of the source window."""
        from .ls_inspector import LosslessScalingInspector
        from .gpu_router import GpuRouter

        present, hwnd = LosslessScalingInspector.detect_lossless_scaling_overlay_window(
            self.profile_manager.config.lossless_scaling_exe_path)
        return GpuRouter._window_display_device(hwnd) if present and hwnd else None

    @staticmethod
    def window_identity_valid(pid: int, hwnd: int) -> bool:
        owner = wintypes.DWORD()
        if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return False
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        return owner.value == pid

    @staticmethod
    def _windows_session(pid: int) -> Optional[int]:
        session = wintypes.DWORD()
        if kernel32.ProcessIdToSessionId(pid, ctypes.byref(session)):
            return session.value
        return None

    def _other_lossless_instances(self, adopt_path: Optional[Path] = None):
        """Find verified LS copies in this logon session that Companion did not launch."""
        session = self._windows_session(os.getpid())
        if session is None:
            return []
        # Use the runtime's resolved root, including non-default AppData locations.
        private_installations = self.profile_manager.managed_runtime.root / "installations"
        companion = psutil.Process()
        others = []
        now = time.monotonic()
        self._conflict_retry_after = {key: until for key, until in self._conflict_retry_after.items()
                                      if until > now}
        for process in psutil.process_iter():
            try:
                if process.name().casefold() != "losslessscaling.exe":
                    continue
                path = Path(process.exe()).resolve(strict=True)
                if path.name.casefold() != "losslessscaling.exe":
                    continue
                private = path.is_relative_to(private_installations)
                identity = (process.pid, process.create_time())
                if identity in self._conflict_retry_after:
                    continue
                if private:
                    # A user can also start the EXE in a private folder. Only
                    # trust the process we inherited or one we started ourselves.
                    if identity == self._inherited_ls_instance:
                        continue
                    if process.ppid() == os.getpid() and identity[1] >= companion.create_time():
                        continue
                if (self._windows_session(process.pid) != session
                        or process.username().casefold() != companion.username().casefold()
                        or not path.with_name("LosslessScaling.runtimeconfig.json").is_file()
                        or not path.with_name("Lossless.dll").is_file()
                        or not process.is_running()):
                    continue
                if private and path == adopt_path and self._inherited_ls_instance is None:
                    self._inherited_ls_instance = identity
                    continue
                logger.info("Closing conflicting Lossless Scaling instance: %s (PID %s)", path, process.pid)
                others.append(process)
            except psutil.NoSuchProcess:
                continue
            except (psutil.AccessDenied, OSError) as error:
                logger.debug("Cannot inspect process %s: %s", process.pid, error)
        return others

    def _close_other_instances(self, processes) -> bool:
        """Report success only for an exit following our close request or kill."""
        by_pid = {process.pid: process for process in processes}
        requested = set()

        def request_close(hwnd, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = by_pid.get(pid.value)
            if process and process.is_running():
                if user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0):  # WM_CLOSE
                    requested.add(pid.value)
            return True

        callback = _WNDENUMPROC(request_close)
        user32.EnumWindows(callback, 0)
        gone, remaining = psutil.wait_procs(processes, timeout=2.0)
        closed = any(process.pid in requested for process in gone)
        forced = []
        for process in remaining:
            try:
                if process.is_running():
                    logger.warning("Other LS instance did not exit, stopping PID %s", process.pid)
                    process.kill()
                    forced.append(process)
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                logger.error("Cannot close LS PID %s. Close it or run Companion at the same privilege level.", process.pid)
                self._conflict_retry_after[process.pid, process.create_time()] = time.monotonic() + 30
        if forced:
            gone, alive = psutil.wait_procs(forced, timeout=2.0)
            closed = closed or bool(gone)
            for process in alive:
                logger.error("Other LS instance still running after cleanup: PID %s", process.pid)
                self._conflict_retry_after[process.pid, process.create_time()] = time.monotonic() + 30
        return closed

    def close_manual_lossless_instances(self) -> bool:
        """Check for manual launches without changing managed scaling state."""
        if (self.state.simulation_mode or self.profile_manager.repair_session
                or not getattr(self.profile_manager, "managed_runtime", None)
                or self.state.update_in_progress or self.state.gpu_mapping_in_progress):
            return False
        try:
            others = self._other_lossless_instances()
            return bool(others) and self._close_other_instances(others)
        except (OSError, ValueError, RuntimeError, psutil.Error):
            logger.exception("Could not check for manual Lossless Scaling launches")
            return False

    def start_lossless_runtime(self, *, recheck: bool = False) -> bool:
        """Resolve startup conflicts silently before launching the private copy."""
        config = self.profile_manager.config
        if getattr(self.profile_manager, "repair_session", False):
            return False
        with self._lossless_lifecycle_lock:
            others = []
            runtime = getattr(self.profile_manager, "managed_runtime", None)
            if (runtime and config.auto_launch_lossless_scaling and not self.state.simulation_mode
                    and config.lossless_scaling_exe_path):
                try:
                    managed = Path(config.lossless_scaling_exe_path).resolve(strict=True)
                    runtime.validate(managed)
                    others = self._other_lossless_instances(None if recheck else managed)
                    if others:
                        self._close_other_instances(others)
                except (OSError, ValueError, RuntimeError, psutil.Error):
                    logger.exception("Could not check for conflicting LS installations at startup")
            if recheck:
                if (others or self._startup_launch_failed) and config.auto_launch_lossless_scaling:
                    self.launch_lossless_scaling_if_needed()
                return False

            enforced = bool(config.lossless_control_configured and self.enforce_helper_scaling_control())
            self._startup_launch_failed = not self.launch_lossless_scaling_if_needed()
            return enforced

    def stop_lossless_scaling(self, timeout: float = 5.0) -> bool:
        """Stop the configured Lossless Scaling process before changing its DLL set."""
        with self._lossless_lifecycle_lock:
            return self._stop_lossless_scaling(timeout)

    def _stop_lossless_scaling(self, timeout: float) -> bool:
        configured = self.profile_manager.config.lossless_scaling_exe_path
        if configured:
            from .managed_runtime import assert_managed_executable
            assert_managed_executable(Path(configured))
        try:
            configured_key = str(Path(configured).resolve()).casefold() if configured else ""
        except OSError:
            configured_key = ""
        processes = []
        for process in psutil.process_iter():
            try:
                info = process.as_dict(attrs=["name", "exe"])
                process_path = info.get("exe")
                if (
                    configured_key
                    and info.get("name")
                    and info["name"].casefold() == "losslessscaling.exe"
                    and process_path
                    and str(Path(process_path).resolve()).casefold() == configured_key
                ):
                    processes.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not processes:
            self.state.lossless_scaling_running = False
            return True

        logger.info("Stopping %d Lossless Scaling process(es) for DLL profile change", len(processes))
        stoppable = []
        access_denied = False
        for process in processes:
            try:
                process.terminate()
                stoppable.append(process)
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                access_denied = True
                logger.error(
                    "Cannot stop Lossless Scaling PID %s; run the companion at the same or higher privilege level: %s",
                    process.pid,
                    exc,
                )

        _, alive = psutil.wait_procs(stoppable, timeout=timeout)
        for process in alive:
            try:
                logger.warning("Lossless Scaling PID %s did not exit; forcing termination", process.pid)
                process.kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                access_denied = True
                logger.error("Cannot force-stop Lossless Scaling PID %s: %s", process.pid, exc)
        _, alive = psutil.wait_procs(alive, timeout=timeout) if alive else ([], [])

        still_running = self.check_is_lossless_scaling_running()
        if access_denied or alive or still_running:
            logger.error("Lossless Scaling is still running; DLL profile change was aborted")
            return False
        self.state.is_scaling_active = False
        self.state.scaling_owner_profile_id = None
        self.state.scaling_trigger = None
        return True

    def launch_lossless_scaling(self, *, force: bool = False) -> bool:
        """Launch Lossless Scaling hidden, optionally ignoring the auto-launch preference."""
        with self._lossless_lifecycle_lock:
            return self._launch_lossless_scaling(force=force)

    def _launch_lossless_scaling(self, *, force: bool) -> bool:
        if self.check_is_lossless_scaling_running():
            return True

        cfg = self.profile_manager.config
        if (not force and not cfg.auto_launch_lossless_scaling) or not cfg.lossless_scaling_exe_path:
            return False

        if (
            cfg.lossless_control_configured
            and cfg.disable_native_auto_scale
            and self.lossless_settings
        ):
            native_enabled = self.lossless_settings.native_auto_scale_enabled()
            if native_enabled and not self.lossless_settings.disable_native_auto_scale():
                logger.error("Lossless Scaling launch aborted: native Auto Scale could not be disabled")
                return False

        executable = Path(cfg.lossless_scaling_exe_path)
        runtime = getattr(self.profile_manager, "managed_runtime", None)
        started = time.monotonic()
        stage = "validate managed program files"
        logger.info("LS startup requested: clone=%s; force=%s; managed=%s", executable, force, runtime is not None)
        try:
            if runtime is not None:
                runtime.refresh_bootstrap(executable)
                runtime.validate(executable)
        except Exception:
            logger.exception("LS initialization failed at %s", stage)
            return False
        if not executable.is_file():
            logger.error("Lossless Scaling executable not found: %s", executable)
            return False

        try:
            logger.info("Launching Lossless Scaling hidden: %s", executable)
            stage = "launch guarded process and verify private settings"
            pid = launch_hidden(executable)
            if pid is None:
                logger.info("Native launch guard unavailable; using hidden process launch with isolation verification")
                startup_info = subprocess.STARTUPINFO()
                startup_info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup_info.wShowWindow = 0  # SW_HIDE
                from .managed_runtime import launch_environment, await_isolation
                environment, receipt, token = launch_environment(executable)
                special_k_root = executable.parent / ".companion-special-k"
                if (special_k_root / "Global" / "osd.ini").is_file():
                    environment["SPECIALK_PATH"] = str(special_k_root.resolve())
                with external_dll_search():
                    process = subprocess.Popen(
                        [str(executable)],
                        cwd=str(executable.parent),
                        close_fds=True,
                        startupinfo=startup_info,
                        env=environment,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                pid = process.pid
                await_isolation(pid, receipt, token)
            logger.info("LS managed child initialized: PID=%s; elapsed=%.2fs", pid, time.monotonic() - started)
            self.state.lossless_scaling_running = True
            self.lossless_launch_generation += 1
            if self.on_lossless_scaling_started is not None:
                stage = "reset scaling observation history"
                self.on_lossless_scaling_started()
            # Retain the polling safety net for security policies that allow
            # hook registration but prevent loading the DLL inside LS.
            stage = "hide startup windows"
            self._suppress_startup_window(pid)
            self.proxy_menu.suppress_startup_window(pid)
            # Allow the process to create its window and register global hotkeys before
            # profile runtime actions are sent.
            time.sleep(1.0)
            logger.info("LS launch completed in %.2fs: PID=%s; launch generation=%s; readiness is checked on scale start",
                        time.monotonic() - started, pid, self.lossless_launch_generation)
            return True
        except Exception as exc:
            logger.exception("LS initialization failed at %s after %.2fs: %s", stage, time.monotonic() - started, exc)
            self.state.lossless_scaling_running = False
            return False

    @staticmethod
    def _hide_process_windows(pid: int) -> int:
        """Hide captioned LS configuration windows, never its borderless scaling overlay."""
        hidden = 0

        def callback(hwnd, _extra):
            nonlocal hidden
            owner_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if owner_pid.value != pid or not user32.IsWindowVisible(hwnd):
                return True
            class_name = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, class_name, len(class_name))
            style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
            if (
                class_name.value != AddonManagerMenuController.WINDOW_CLASS
                and (style & 0x00C00000) == 0x00C00000  # WS_CAPTION
                and not (style & 0x40000000)  # WS_CHILD
            ):
                show_window = getattr(user32, "ShowWindowAsync", user32.ShowWindow)
                if show_window(hwnd, 0):  # SW_HIDE
                    hidden += 1
                else:
                    logger.debug("Lossless Scaling rejected the startup hide request for HWND %s", hwnd)
            return True

        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        # Keep a live reference to the thunk for the duration of the
        # enumeration; passing a temporary lets GC free it mid-callback
        # and AV the interpreter (0xc0000005 in python312.dll).
        hide_callback_ref = callback_type(callback)
        user32.EnumWindows(hide_callback_ref, 0)
        return hidden

    def _suppress_startup_window(self, pid: int, timeout: float = 6.0) -> None:
        """Keep suppressing delayed LS configuration windows during startup."""
        self._hide_process_windows(pid)

        def wait_for_window() -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not psutil.pid_exists(pid):
                    return
                self._hide_process_windows(pid)
                # Poll faster than a typical display frame during startup so
                # the fallback has the best chance of hiding a window before
                # Desktop Window Manager presents it.
                time.sleep(0.01)

        threading.Thread(
            target=wait_for_window,
            name=f"LSStartupWindowSuppressor-{pid}",
            daemon=True,
        ).start()

    def enforce_helper_scaling_control(self) -> bool:
        """Synchronize hotkey/Auto Scale with at most one Lossless Scaling restart."""
        config = self.profile_manager.config
        if not config.lossless_control_configured:
            logger.info("Native Lossless Scaling controls are unchanged until General Settings is saved")
            return False
        if not self.lossless_settings:
            logger.warning("Lossless Scaling settings ownership cannot be enforced without Settings.xml access")
            return False
        if self.lossless_settings.ensure_initial_backup() is None:
            logger.error("Native controls were not changed because the initial Settings.xml backup failed")
            return False

        supports_override = hasattr(config, "override_lossless_hotkey")
        override_enabled = bool(getattr(config, "override_lossless_hotkey", False))
        if override_enabled:
            desired_hotkey = HotkeyConfig(
                modifiers=[],
                key="f24",
                hold_delay_ms=config.global_hotkey.hold_delay_ms,
                activation_delay_ms=config.global_hotkey.activation_delay_ms,
            )
            if config.global_hotkey != desired_hotkey:
                config.global_hotkey = desired_hotkey
                self.profile_manager.save_config()
        elif supports_override and config.hotkey_sync_mode == "helper_controls_lossless":
            desired_hotkey = config.global_hotkey
        else:
            native_hotkey = self.lossless_settings.read_hotkey()
            if native_hotkey is None:
                logger.warning("Native Lossless Scaling hotkey is unavailable")
                return False
            desired_hotkey = native_hotkey.model_copy(
                update={
                    "hold_delay_ms": config.global_hotkey.hold_delay_ms,
                    "activation_delay_ms": config.global_hotkey.activation_delay_ms,
                }
            )
            if desired_hotkey != config.global_hotkey or config.hotkey_sync_mode != "follow_lossless":
                config.global_hotkey = desired_hotkey
                config.hotkey_sync_mode = "follow_lossless"
                self.profile_manager.save_config()

        control_args = {"disable_auto_scale": config.disable_native_auto_scale}
        if supports_override and (
            override_enabled or config.hotkey_sync_mode == "helper_controls_lossless"
        ):
            control_args["hotkey"] = desired_hotkey
        inspected = self.lossless_settings.control_changes_required(**control_args)
        if inspected is None:
            logger.warning("Lossless Scaling control settings are unavailable")
            return False

        needs_write = inspected["hotkey"] or inspected["auto_scale"]
        if not needs_write:
            if supports_override and not override_enabled and config.hotkey_sync_mode == "helper_controls_lossless":
                config.hotkey_sync_mode = "follow_lossless"
                self.profile_manager.save_config()
            return True

        was_running = self.check_is_lossless_scaling_running()
        if was_running and not self.stop_lossless_scaling():
            return False

        updated = self.lossless_settings.update_control_settings(**control_args)
        restarted = True
        if was_running:
            restarted = self.launch_lossless_scaling(force=True)
        succeeded = updated is not None and restarted
        if succeeded and supports_override and not override_enabled and config.hotkey_sync_mode == "helper_controls_lossless":
            config.hotkey_sync_mode = "follow_lossless"
            self.profile_manager.save_config()
        return succeeded

    def launch_lossless_scaling_if_needed(self) -> bool:
        """Launches Lossless Scaling if auto-launch is configured and it's not running."""
        return self.launch_lossless_scaling()

    def sync_cursor_recovery_setting(self) -> None:
        from .addon_host import set_cursor_recovery
        try:
            set_cursor_recovery(self.profile_manager.config.lossless_scaling_exe_path,
                                self.profile_manager.config.restore_game_cursor_on_focus)
        except (OSError, ValueError) as error:
            logger.warning("Cursor recovery preference saved; apply to the next updated LS session: %s", error)
        self._cursor_events.wake()

    def start_cursor_recovery(self) -> None:
        self._cursor_events.start()

    def stop_cursor_recovery(self) -> None:
        self._cursor_events.stop()

    def check_foreground_and_update(self) -> Optional[ProcessInfo]:
        """Polls the foreground window, updates state, and detects profile switches."""
        info = self.get_foreground_window_info()
        if self._cursor_events.active:
            # Sync settings/session changes; foreground events and retry timing
            # belong to the observer thread, not this one-second monitor.
            self._cursor_events.wake()
        else:
            self._cursor_recovery.update(self.state, info.pid if info else 0, info.hwnd if info else 0,
                                         enabled=getattr(self.profile_manager.config, "restore_game_cursor_on_focus", True))
        if not info:
            return None

        # LS's dashboard/overlay is a control surface, not a scaling target.
        # Matching it to Default can otherwise swap deployed add-ons and
        # restart LS, then swap back when the game regains focus.
        if info.name.casefold() == "losslessscaling.exe":
            return info

        if (
            not self.state.is_scaling_active
            and info.hwnd
            and info.pid != os.getpid()
            and info.name.casefold() != "losslessscaling.exe"
        ):
            self._recent_unscaled_foreground = (time.monotonic(), info)

        if info.pid != self._last_foreground_pid or info.hwnd != self._last_foreground_hwnd:
            logger.info("Foreground changed: %s (PID=%s, HWND=%s)", info.name, info.pid, info.hwnd)
            self._last_foreground_pid = info.pid
            self._last_foreground_hwnd = info.hwnd
            self.state.current_foreground_process = info.name
            self.state.current_foreground_window_title = info.title
            self.state.current_foreground_exe_path = info.exe_path
            self.state.current_foreground_hwnd = info.hwnd

            if self.state.is_scaling_active:
                if not self.scaling_session_target_alive():
                    # The scaled program closed: end the session, then handle
                    # this focus normally below.
                    callback = self.on_scaling_target_closed
                    if callback is not None:
                        try:
                            callback()
                        except Exception:
                            logger.exception(
                                "Scaling target closed handler failed")
                if self.state.is_scaling_active and self.scaling_session_target_alive():
                    logger.info("Keeping the active scaling session; foreground change will not switch its profile")
                    # A live scaling session owns Lossless Scaling until its
                    # target closes or the user scales something else
                    # explicitly. Focus changes are cosmetic only.
                    return info
            # (falls through when no session is live)

            # Match profile if process changed
            matched = self.profile_manager.match_target_profile(
                process_name=info.name, executable_path=info.exe_path
            )
            matched_id = matched.id if matched else None
            current_id = (
                self.state.current_active_profile.id
                if self.state.current_active_profile
                else None
            )
            if matched_id != current_id:
                if matched:
                    logger.info(f"Switched active profile to: '{matched.name}' for {info.name}")
                else:
                    logger.info(f"Cleared active profile for {info.name}")
            if self.on_profile_changed:
                # While scaling, the automation controller tracks the original
                # scaling target and handles monitor handoff separately. When
                # inactive, let it cheaply refresh the already-active profile's
                # GPU route for this new HWND; it will not redeploy manifests.
                if matched_id == current_id and self.state.is_scaling_active:
                    return info
                self.on_profile_changed(
                    matched,
                    info.exe_path,
                    target_pid=info.pid,
                    target_hwnd=info.hwnd,
                )
            else:
                self.state.current_active_profile = matched

        return info
