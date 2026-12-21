"""Packaged uninstall and a bounded restart for locked cache files."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import psutil

from .app_data import DATA_NAME
from .clean_install import _check_path

UNINSTALL_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{C12E54C7-4244-4C74-A277-109A802AEC12}_is1"
RETRY = "--retry-locked-trim"


def registered_uninstaller(config_dir: Path) -> Path:
    """Only allow our registered Inno install and its fixed per-user data root."""
    if not getattr(sys, "frozen", False) or os.name != "nt":
        raise RuntimeError("Full uninstall requires the installed Windows version of LS Companion.")
    import winreg
    local = Path(os.environ["LOCALAPPDATA"]).resolve()
    data = local / DATA_NAME
    if Path(config_dir).absolute() != data or not (data / "settings.json").is_file():
        raise RuntimeError("Cannot uninstall from a custom configuration directory.")
    _check_path(data, local)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY, 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        path = Path(winreg.QueryValueEx(key, "UninstallString")[0].strip('"'))
    if (not path.is_absolute() or path.resolve() != path or not path.is_file()
            or not re.fullmatch(r"unins\d{3}\.exe", path.name, re.I)
            or path.parent != Path(sys.executable).resolve().parent
            or not path.with_suffix(".dat").is_file()):
        raise RuntimeError("The registered Companion uninstaller does not match this installation.")
    return path


def start_uninstall(path: Path, config_dir: Path) -> None:
    pid = os.getpid()
    marker = config_dir / ".uninstall-request"
    # Replace a stale request without writing through an existing link.
    marker.unlink(missing_ok=True)
    with marker.open("x", encoding="ascii") as stream:
        stream.write(str(pid))
    try:
        subprocess.Popen([str(path), "/SILENT", "/NORESTART", "/PURGECOMPANION=1", f"/WAITPID={pid}"],
                         cwd=path.parent)
    except OSError:
        marker.unlink(missing_ok=True)
        raise


def restart_for_trim() -> None:
    from .startup_manager import StartupTaskManager
    subprocess.Popen([*StartupTaskManager.launch_arguments(), RETRY, str(os.getpid())],
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def wait_for_trim_restart() -> bool:
    if RETRY not in sys.argv:
        return False
    pid = int(sys.argv[sys.argv.index(RETRY) + 1])
    try:
        psutil.Process(pid).wait(timeout=60)
    except psutil.NoSuchProcess:
        pass
    return True
