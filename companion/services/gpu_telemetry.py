"""Low-frequency Windows GPU Engine telemetry using one persistent PDH query."""

from __future__ import annotations

import ctypes
import math
import os
import re
import threading
from typing import Dict


PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
ERROR_SUCCESS = 0


class _PdhValueUnion(ctypes.Union):
    _fields_ = [
        ("longValue", ctypes.c_long),
        ("doubleValue", ctypes.c_double),
        ("largeValue", ctypes.c_longlong),
        ("AnsiStringValue", ctypes.c_char_p),
        ("WideStringValue", ctypes.c_wchar_p),
    ]


class _PdhFormattedValue(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("CStatus", ctypes.c_ulong), ("value", _PdhValueUnion)]


class _PdhValueItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhFormattedValue)]


class WindowsGpuTelemetry:
    """Return Task-Manager-style busiest-engine utilization grouped by PID."""

    COUNTER_PATH = r"\GPU Engine(*)\Utilization Percentage"
    _PID_PATTERN = re.compile(r"(?:^|_)pid_(\d+)(?:_|$)", re.IGNORECASE)
    _ENGINE_PATTERN = re.compile(r"luid_(0x[0-9a-f]+)_(0x[0-9a-f]+)_phys_(\d+)_eng_(\d+)(?:_|$)", re.IGNORECASE)

    def __init__(self):
        self._lock = threading.RLock()
        self._pdh = None
        self._query = ctypes.c_void_p()
        self._counter = ctypes.c_void_p()
        self._ready = False
        self._primed = False
        self._adapter_utilization = {}
        self._process_adapters = {}
        if os.name == "nt":
            self._open()

    @property
    def available(self) -> bool:
        return self._ready

    def _open(self) -> None:
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhOpenQueryW.restype = ctypes.c_long
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = ctypes.c_long
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_ulong),
                ctypes.c_void_p,
            ]
            pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_long
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = ctypes.c_long
            if self._status(pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query))) != ERROR_SUCCESS:
                return
            if self._status(
                pdh.PdhAddEnglishCounterW(
                    self._query, self.COUNTER_PATH, 0, ctypes.byref(self._counter)
                )
            ) != ERROR_SUCCESS:
                pdh.PdhCloseQuery(self._query)
                self._query = ctypes.c_void_p()
                return
            self._pdh = pdh
            self._ready = True
        except (AttributeError, OSError):
            self._ready = False

    def sample_by_pid(self) -> Dict[int, float]:
        with self._lock:
            self._adapter_utilization = {}
            self._process_adapters = {}
            if not self._ready or self._pdh is None:
                return {}
            if self._status(self._pdh.PdhCollectQueryData(self._query)) != ERROR_SUCCESS:
                return {}
            if not self._primed:
                self._primed = True
                return {}
            size = ctypes.c_ulong(0)
            count = ctypes.c_ulong(0)
            status = self._status(
                self._pdh.PdhGetFormattedCounterArrayW(
                    self._counter,
                    PDH_FMT_DOUBLE,
                    ctypes.byref(size),
                    ctypes.byref(count),
                    None,
                )
            )
            if status not in (PDH_MORE_DATA, ERROR_SUCCESS) or not size.value:
                return {}
            buffer = ctypes.create_string_buffer(size.value)
            status = self._status(
                self._pdh.PdhGetFormattedCounterArrayW(
                    self._counter,
                    PDH_FMT_DOUBLE,
                    ctypes.byref(size),
                    ctypes.byref(count),
                    buffer,
                )
            )
            if status != ERROR_SUCCESS:
                return {}
            items = ctypes.cast(buffer, ctypes.POINTER(_PdhValueItem))
            entries = []
            for index in range(count.value):
                item = items[index]
                if item.FmtValue.CStatus not in (ERROR_SUCCESS, 1):
                    continue
                entries.append((item.szName or "", float(item.FmtValue.doubleValue)))
            snapshot = self.aggregate_engines(entries)
            self._adapter_utilization = snapshot["adapters"]
            self._process_adapters = snapshot["process_adapters"]
            return snapshot["processes"]

    @classmethod
    def aggregate_engines(cls, entries) -> dict:
        processes = {}
        process_adapters = {}
        engines = {}
        for name, value in entries:
            match = cls._PID_PATTERN.search(name)
            if not match or not math.isfinite(value):
                continue
            pid = int(match.group(1))
            value = max(0.0, min(100.0, value))
            processes[pid] = max(processes.get(pid, 0.0), value)
            engine = cls._ENGINE_PATTERN.search(name)
            if not engine:
                continue
            adapter = "_".join(engine.groups()[:3]).casefold()
            key = (adapter, engine.group(4))
            engines[key] = engines.get(key, 0.0) + value
            if value > 0:
                per_gpu = process_adapters.setdefault(pid, {})
                per_gpu[adapter] = max(per_gpu.get(adapter, 0.0), value)
        adapters = {}
        for (adapter, _engine), value in engines.items():
            adapters[adapter] = max(adapters.get(adapter, 0.0), min(100.0, value))
        return {"processes": processes, "adapters": adapters, "process_adapters": process_adapters}

    def sample_adapters(self, *pids: int) -> dict:
        """Busiest engine per requested process on each observed adapter."""
        with self._lock:
            self.sample_by_pid()
            return {key: {pid: self._process_adapters.get(pid, {}).get(key, 0.0)
                          for pid in pids if pid}
                    for key in self._adapter_utilization}

    def sample_for_scaling(self, target_pid: int, lossless_pid: int) -> dict:
        with self._lock:
            processes = self.sample_by_pid()
            adapters = list(self._process_adapters.get(lossless_pid, {}))
            if target_pid not in processes or lossless_pid not in processes or not adapters:
                return {}
            busy = max(self._adapter_utilization[adapter] for adapter in adapters)
            return {"game_gpu_percent": processes[target_pid], "lossless_gpu_percent": processes[lossless_pid],
                    "gpu_busy_percent": busy, "gpu_headroom_percent": 100.0 - busy,
                    "gpu_adapters": adapters}

    def close(self) -> None:
        with self._lock:
            if self._pdh is not None and self._query:
                self._pdh.PdhCloseQuery(self._query)
            self._pdh = None
            self._query = ctypes.c_void_p()
            self._counter = ctypes.c_void_p()
            self._ready = False

    @staticmethod
    def _status(value: int) -> int:
        return int(value) & 0xFFFFFFFF


__all__ = ["WindowsGpuTelemetry"]
