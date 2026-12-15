"""Check native startup failures and WARP readiness on an isolated desktop.

This validates startup, not hardware routing or RTSS performance. It never
switches the input desktop or sends input to any existing application.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from companion.services.external_process import external_dll_search
from scripts.benchmark_lossless_scaling import set_benchmark_shader_load


def check(benchmark: Path, fixture: Path) -> None:
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateDesktopW.argtypes = [w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p,
                                   w.DWORD, w.DWORD, ctypes.c_void_p]
    user.CreateDesktopW.restype = w.HANDLE
    user.CloseDesktop.argtypes = [w.HANDLE]
    user.CloseDesktop.restype = w.BOOL
    desktop_name = "LSCBenchmarkStartup-" + uuid.uuid4().hex
    desktop = user.CreateDesktopW(desktop_name, None, None, 0, 0x01FF, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        with tempfile.TemporaryDirectory(prefix="lsc-benchmark-startup-") as directory:
            root = Path(directory)
            for label, executable, extra, expected in (
                ("missing-adapter", benchmark, ["--adapter-name", "LSC missing adapter " + uuid.uuid4().hex], 11),
                ("missing-display", benchmark, ["--adapter-name", "LSC missing adapter",
                                                "--adapter-display", r"\\.\DISPLAY-LSC-MISSING"], 15),
                ("warp-ready", fixture, [], 0),
                ("present-failure", fixture, ["--fail-present-for-test"], 17),
            ):
                receipt, adapter = root / (label + ".json"), root / (label + "-adapter.json")
                command = [str(executable.resolve()), "--width", "320", "--height", "240",
                           "--shader-load", "16", "--duration", "4" if label == "warp-ready" else "1", "--startup-report", str(receipt),
                           "--adapter-report", str(adapter), *extra]
                startup = subprocess.STARTUPINFO()
                startup.lpDesktop = desktop_name
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = 0  # Reproduce a hidden parent's startup request.
                output = root / (label + ".log")
                with output.open("wb") as log:
                    with external_dll_search():
                        process = subprocess.Popen(command, cwd=executable.resolve().parent,
                                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                                   startupinfo=startup)
                    try:
                        if label == "warp-ready":
                            deadline = time.monotonic() + 15
                            while process.poll() is None and time.monotonic() < deadline:
                                try:
                                    ready = json.loads(receipt.read_text())
                                except (OSError, ValueError):
                                    ready = {}
                                if ready.get("status") == "ready":
                                    assert set_benchmark_shader_load(ready["hwnd"], 32), ready
                                    break
                                time.sleep(.05)
                            else:
                                raise AssertionError("Timed out waiting to change the WARP workload's shader load")
                        code = process.wait(timeout=30)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)
                data = json.loads(receipt.read_text()) if receipt.is_file() else {}
                assert code == expected, (label, code, data, (root / (label + ".log")).read_text(errors="replace"))
                assert data.get("exitCode") == expected, (label, data)
                if expected:
                    stage = "present" if expected == 17 else "resolve_adapter_display" if expected == 15 else "select_adapter"
                    assert data.get("status") == "failed" and data.get("stage") == stage, data
                    if expected == 11:
                        assert data.get("hresult") == "0x887A0002", data
                        assert isinstance(data.get("adapterCandidates"), list), data
                    elif expected == 15:
                        assert data.get("requestedDisplay") == r"\\.\DISPLAY-LSC-MISSING", data
                    if expected != 17:
                        assert not adapter.exists(), "Explicit adapter failure silently fell back"
                    else:
                        assert data.get("hresult") == "0x80004005", data
                        assert '"failed":1' in output.read_text(), output.read_text()
                else:
                    assert data.get("status") == "ready" and data.get("visible") is True, data
                    assert data.get("hwnd") and json.loads(adapter.read_text()).get("adapterLuid"), data
                    snapshots = []
                    for line in output.read_text(errors="replace").splitlines():
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("kind") == "workload_presentation":
                            snapshots.append(row)
                    assert snapshots[0]["stage"] == "first_present", snapshots
                    assert snapshots[-1]["stage"] == "finished", snapshots
                    assert snapshots[0]["calls"] == 1 and snapshots[-1]["calls"] >= 1, snapshots
                    for row in snapshots:
                        assert row["pid"] == process.pid and row["version"] == 1, row
                        assert row["calls"] == sum(row[key] for key in ("submitted", "occluded", "failed", "other")), row
                print(f"{label}: native exit {code}, stage={data['stage']}, visible={data['visible']}")
    finally:
        user.CloseDesktop(desktop)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, required=True)
    parser.add_argument("--warp-fixture", type=Path, required=True)
    args = parser.parse_args()
    check(args.benchmark, args.warp_fixture)
