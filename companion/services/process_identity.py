"""Identify game windows even when Windows withholds the executable path."""
from __future__ import annotations

import psutil


def windows_process_names() -> dict[int, str]:
    """Read PID and filename pairs without opening individual processes."""
    import ctypes
    from ctypes import wintypes as w

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
                    ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                    ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
                    ("name", w.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes, snapshot.restype = [w.DWORD, w.DWORD], w.HANDLE
    first, advance = kernel.Process32FirstW, kernel.Process32NextW
    for method in (first, advance):
        method.argtypes, method.restype = [w.HANDLE, ctypes.POINTER(ProcessEntry)], w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = {}
        entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
        more = first(handle, ctypes.byref(entry))
        while more:
            result[entry.pid] = entry.name
            more = advance(handle, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
        return result
    finally:
        kernel.CloseHandle(handle)


def target_image(pid: int, *, include_path: bool = True) -> tuple[str, str | None] | None:
    """Keep the process name usable for matching when the path is unavailable."""
    try:
        try:
            process = psutil.Process(pid)
            name = process.name()
        except (psutil.AccessDenied, PermissionError):
            # On Windows psutil can implement name() by calling exe().
            name = windows_process_names().get(pid)
            return (name, None) if name else None
        if not name:
            return None
        if not include_path:
            return name, None
        try:
            path = process.exe()
        except (psutil.AccessDenied, PermissionError):
            path = None
        return name, path
    except (psutil.Error, OSError):
        return None
