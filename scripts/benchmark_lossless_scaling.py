"""Benchmark Lossless Scaling with PresentMon and an external 3D workload.

This is intentionally separate from evaluate_graphics_stack.py. It measures the
currently deployed LS configuration and can optionally exercise the production
dynamic-limiter controller through a temporary, reversible RTSS profile.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from contextlib import ExitStack
import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from companion.core.models import Profile, RtssLimiterConfig
from companion.core.profile_manager import ProfileManager
from companion.core.state import AppState
from companion.services.asset_store import AssetStore
from companion.services.automation import AutomationController
from companion.services.external_process import external_dll_search
from companion.services.benchmark_metrics import (
    summarize_presentmon_files,
    summarize_dynamic_limiter,
    summarize_values,
)
from companion.services.dynamic_limiter import DynamicLimiterController
from companion.services.limiter_checks import check_load_cycle, simulate_limiter_restart
from companion.services.ls_inspector import LosslessScalingInspector
from companion.services.input_simulator import InputSimulator
from companion.services.performance_benchmark import (
    GpuSampleRecorder,
    PresentMonCapture,
    find_largest_window,
    find_process_id,
    focus_window,
    measure_visible_marker,
)
from companion.services.process_watcher import ProcessWatcher
from companion.services.release_providers import ReleaseManager
from companion.services.rtss_manager import LIMIT_METHOD_VALUES, RtssProfileManager
from companion.services.rtss_comparison import observe_route, run_comparison
from companion.services.single_gpu_benchmark import SingleGpuSetup
from companion.services.adaptive_benchmark import (
    capture_metrics, headroom_recovery, measure_source_cap, source_cap_check,
)


class PreflightInconclusive(Exception):
    pass


def set_benchmark_shader_load(hwnd, load):
    user32 = ctypes.windll.user32
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    message = user32.RegisterWindowMessageW("LSCompanion.Benchmark.SetShaderLoad.v1")
    send = user32.SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = ctypes.c_ssize_t
    reply = ctypes.c_size_t()
    return bool(message and send(hwnd, message, load, 0, 2, 2000, ctypes.byref(reply))
                and reply.value == load)


def select_shader_load(starting_load, target, set_load, sample_gpu):
    """Find pressure just below the requested reserve and hold the selected load."""
    load = max(16, min(4096, starting_load))
    lower, upper = 16, 4096
    trials = []
    desired = max(0., target - 5.)
    for _ in range(9):
        if not set_load(load):
            return {"status": "unavailable", "reason": "Workload did not acknowledge shader load", "trials": trials}
        # Discard the first counter interval, which overlaps the load change.
        sample_gpu()
        values, game_busy = [], []
        for _ in range(3):
            time.sleep(1)
            sample = sample_gpu()
            headroom = sample.get("gpu_headroom_percent")
            if headroom is not None:
                values.append(headroom)
            if sample.get("game_gpu_percent") is not None:
                game_busy.append(sample["game_gpu_percent"])
        if len(values) < 2:
            return {"status": "unavailable", "reason": "Insufficient GPU telemetry", "trials": trials}
        reserve = statistics.median(values)
        trials.append({"shader_load": load, "headroom_percent": reserve})
        if reserve < target and abs(reserve - desired) <= 2:
            break
        if reserve >= target and game_busy and statistics.median(game_busy) >= 95:
            # On split GPUs more work on a saturated source adapter cannot
            # reliably generate pressure on the adapter used by LS.
            break
        if reserve >= target or reserve > desired + 2:
            lower = load + 1
            next_load = min(load * 2, (lower + upper) // 2)
        else:
            upper = load - 1
            next_load = max(load // 2, (lower + upper) // 2)
        if lower > upper:
            break
        load = next_load
    best = min(trials, key=lambda trial: (trial["headroom_percent"] >= target,
                                           abs(trial["headroom_percent"] - desired)))
    if best != trials[-1] and not set_load(best["shader_load"]):
        return {"status": "unavailable", "reason": "Could not restore selected shader load", "trials": trials}
    return {"status": "pressure_observed" if best["headroom_percent"] < target else "unexercised",
            **best, "trials": trials}


def diagnostic_load_cycle(selected):
    """Exercise the controller before the independent fixed-load acceptance phase."""
    light = max(16, int(selected * .8))
    heavy = max(selected, light + 4)
    spike = min(4096, heavy * 2)
    return [
        (0, "light", light), (15, "pressure", heavy), (55, "release", light),
        (125, "spike", spike), (127, "light", light),
        (135, "spike", spike), (137, "light", light),
        (145, "spike", spike), (147, "light", light),
        (155, "fixed", selected),
    ]


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--benchmark-exe",
        help="Windowed 3D workload executable; defaults to bundled LSBenchmark.exe",
    )
    parser.add_argument(
        "--benchmark-arg", action="append", default=[],
        help="One argument passed to the workload; repeat for multiple arguments",
    )
    parser.add_argument("--presentmon-exe", help="Existing PresentMon x64 console executable")
    parser.add_argument(
        "--download-presentmon", action="store_true",
        help="Download and stage the latest official PresentMon x64 console release",
    )
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--warmup", type=float, default=5.0)
    parser.add_argument("--window-timeout", type=float, default=20.0)
    parser.add_argument("--report-dir", help="Default: diagnostics/performance-benchmark")
    parser.add_argument("--no-scale", action="store_true", help="Capture an unscaled baseline")
    parser.add_argument(
        "--use-default-profile", action="store_true",
        help="Use the helper default profile and its existing RTSS settings without calibration",
    )
    parser.add_argument(
        "--dynamic-limiter", action="store_true",
        help="Exercise the real DynamicLimiterController using a temporary RTSS profile",
    )
    parser.add_argument("--rtss-path")
    parser.add_argument("--host-comparison", action="store_true",
                        help="Compare stock LS and Addon Manager with all optional effects off")
    parser.add_argument("--rtss-matrix", action="store_true",
                        help="Compare Async and Reflex at --maximum-fps across GPU and capture paths")
    parser.add_argument("--rtss-method", choices=LIMIT_METHOD_VALUES, default="async",
                        help="Requested RTSS method for the temporary dynamic benchmark profile")
    parser.add_argument("--rtss-load-cycle", action="store_true",
                        help="Exercise pressure, release and short spikes before fixed-load measurement")
    parser.add_argument("--rtss-high-detection", action="store_true",
                        help="Temporarily use High application detection for the benchmark executable")
    parser.add_argument("--minimum-fps", type=int, default=30)
    parser.add_argument("--maximum-fps", type=int, default=120)
    parser.add_argument("--rtss-cap-sweep", action="store_true",
                        help="Measure 10 FPS steps between the dynamic benchmark's maximum and minimum caps")
    parser.add_argument("--gpu-headroom", "--ls-gpu-target", dest="ls_gpu_target", type=float, default=15.0,
                        help="Minimum spare GPU capacity reserved on LS adapters (percent); old option name remains an alias")
    parser.add_argument("--saturation-threshold", type=float, default=90.0)
    parser.add_argument("--width", type=int, default=1280, help="Bundled workload width")
    parser.add_argument("--height", type=int, default=720, help="Bundled workload height")
    parser.add_argument("--shader-load", type=int, default=64, help="Bundled workload GPU pressure")
    parser.add_argument("--monitor-resolution", action="store_true", help="Use the foreground monitor's full pixel resolution for the bundled workload")
    parser.add_argument("--settling-seconds", type=float, default=30.0)
    parser.add_argument("--target-tolerance", type=float, default=2.0, help="GPU target tolerance in percentage points")
    parser.add_argument(
        "--input-probes", type=int, default=10,
        help="Synthetic F15 input samples emitted after warm-up for PresentMon input latency",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="Acknowledge process launch, scaling hotkey, and temporary RTSS changes",
    )
    return parser.parse_args(argv)


def monitor_workload_bounds() -> Dict:
    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD), ("device", wintypes.WCHAR * 32)]

    # Keep the MONITORINFOEX signature local to this probe. The tray uses
    # a different structure with the same Win32 entry point.
    native = ctypes.WinDLL("user32", use_last_error=True)
    native.GetForegroundWindow.argtypes = []
    native.GetForegroundWindow.restype = wintypes.HWND
    native.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    native.MonitorFromWindow.restype = wintypes.HANDLE
    native.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    native.GetMonitorInfoW.restype = wintypes.BOOL
    dpi_context = native.SetThreadDpiAwarenessContext
    dpi_context.argtypes = [ctypes.c_void_p]
    dpi_context.restype = ctypes.c_void_p
    previous = dpi_context(ctypes.c_void_p(-4))
    try:
        handle = native.MonitorFromWindow(native.GetForegroundWindow(), 2)
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if not handle or not native.GetMonitorInfoW(handle, ctypes.byref(info)):
            raise RuntimeError("Could not determine the active monitor resolution")
        rect = info.monitor
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if not 320 <= width <= 7680 or not 240 <= height <= 4320:
            raise ValueError("Monitor resolution is outside the bundled workload's supported range")
        bounds = {"left": rect.left, "top": rect.top, "width": width, "height": height}
        if info.device:
            bounds["device"] = info.device
        return bounds
    finally:
        if previous:
            dpi_context(previous)


def limiter_profile_readback(rtss: RtssProfileManager, profile: Profile) -> Optional[int]:
    if not profile.rtss.managed_install_path or not profile.rtss.managed_target_process:
        return None
    path = rtss._profiles_dir(Path(profile.rtss.managed_install_path)) / f"{profile.rtss.managed_target_process}.cfg"
    try:
        value = rtss._get_value(rtss._read_text(path), "Framerate", "Limit")
        return int(value) if value is not None else None
    except (OSError, ValueError):
        return None


def _presentmon_from_package(package: Dict) -> Optional[Path]:
    payload = Path(str(package.get("payload_path") or ""))
    for item in package.get("files", []):
        relative = str(item.get("relative_path") or "")
        candidate = payload / relative
        if (
            candidate.name.casefold().startswith("presentmon-")
            and candidate.suffix.casefold() == ".exe"
            and item.get("architecture") == "x64"
            and candidate.is_file()
        ):
            return candidate.resolve()
    return None


def benchmark_store(manager: ProfileManager) -> AssetStore:
    """Use the dashboard's package root, deployment receipts and clone generation."""
    store = AssetStore(manager.config.asset_store_path)
    runtime = getattr(manager, "managed_runtime", None)
    if runtime is not None:
        store.managed_runtime = runtime
    return store


def resolve_presentmon(args: argparse.Namespace, manager: ProfileManager) -> Path:
    if args.presentmon_exe:
        path = Path(args.presentmon_exe).resolve(strict=True)
        if AssetStore.pe_architecture(path) != "x64":
            raise RuntimeError("PresentMon must be an x64 Windows executable")
        return path

    store = benchmark_store(manager)
    packages = [
        package for package in store.list_packages()
        if package.get("provider") == "presentmon"
    ]
    for package in reversed(packages):
        verification = (package.get("source") or {}).get("verification") or {}
        if not verification.get("publisher_digest_verified"):
            continue
        path = _presentmon_from_package(package)
        if path:
            return path
    if not args.download_presentmon:
        print(
            "PresentMon is required and is not staged. The benchmark runner can download the official "
            "x64 console release from GameTechDev/PresentMon and verify its publisher SHA-256."
        )
        if input("Type DOWNLOAD to continue: ").strip() != "DOWNLOAD":
            raise RuntimeError(
                "PresentMon download declined; provide --presentmon-exe to use a local binary"
            )
        args.download_presentmon = True

    release_manager = ReleaseManager(store)
    releases = release_manager.check("presentmon", force=True)
    release = next((item for item in releases if item.get("assets")), None)
    if release is None:
        raise RuntimeError("The official PresentMon release has no matching x64 console asset")
    asset = release["assets"][0]
    if not str(asset.get("digest") or "").startswith("sha256:"):
        raise RuntimeError(
            "The official release does not publish a SHA-256 digest; provide a separately "
            "verified binary with --presentmon-exe instead"
        )
    package = release_manager.stage_release(
        "presentmon",
        str(release["version"]),
        str(asset["name"]),
        f"presentmon-{uuid.uuid4().hex}",
        max_bytes=128 * 1024 * 1024,
    )
    path = _presentmon_from_package(package)
    if path is None:
        raise RuntimeError("The staged PresentMon package did not contain an x64 console executable")
    return path


def _gpu_summary(samples: list[Dict], benchmark_pid: int, lossless_pid: Optional[int]) -> Dict:
    result = {}
    for label, pid in (("benchmark", benchmark_pid), ("lossless_scaling", lossless_pid)):
        if not pid:
            result[label] = summarize_values([])
            continue
        values = [
            sample["utilization"].get(str(pid))
            for sample in samples
            if sample["utilization"].get(str(pid)) is not None
        ]
        result[label] = summarize_values(values)
    return result


def _write_json(path: Path, payload: Dict) -> None:
    AssetStore._atomic_json(path, payload)


def resolve_benchmark_executable(requested: Optional[str]) -> tuple[Path, bool]:
    if requested:
        path = Path(requested).resolve(strict=True)
        return path, path.name.casefold() in {"lsbenchmark.exe", "lsbenchmark-x64.exe"}
    candidates = []
    if getattr(sys, "frozen", False):
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        candidates.append(bundle_root / "tools" / "LSBenchmark.exe")
        candidates.append(Path(sys.executable).resolve().parent / "tools" / "LSBenchmark.exe")
    candidates.extend(
        (
            PROJECT_ROOT / "build" / "native" / "LSBenchmark.exe",
            PROJECT_ROOT / "tools" / "LSBenchmark.exe",
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve(), True
    raise RuntimeError(
        "Bundled LSBenchmark.exe was not found. Build benchmark_app/ls_benchmark.cpp "
        "or supply --benchmark-exe."
    )


def default_profile_limiter_settings(
    profile: Profile, *, globally_enabled: bool, global_mode: str
) -> Optional[Dict]:
    """Resolve the saved limiter state without learning or mutating the profile."""
    if not globally_enabled or not profile.rtss.enabled:
        return None
    effective_mode = global_mode if profile.rtss.limit_mode == "inherit" else profile.rtss.limit_mode
    configured_limit = (
        profile.rtss.framerate_limit
        if effective_mode == "static"
        else profile.rtss.learned_framerate_limit or profile.rtss.maximum_framerate_limit
    )
    return {
        "effective_mode": effective_mode,
        "configured_limit": configured_limit,
        "limit_method": profile.rtss.limit_method,
    }


def main(argv: Optional[Sequence[str]] = None, *, progress_callback: Optional[Callable[[Dict], None]] = None) -> int:
    def preflight_error(message: str) -> int:
        print(message, file=sys.stderr)
        if progress_callback:
            progress_callback({"type": "BENCHMARK_ERROR", "message": message})
        return 2

    args = parse_args(argv)
    if args.host_comparison:
        if args.rtss_matrix or args.dynamic_limiter or args.no_scale or args.use_default_profile or args.benchmark_arg:
            return preflight_error("Host comparison requires the bundled scaled workload with fixed settings.")
        args.monitor_resolution = True
        args.input_probes = 0
    if args.rtss_matrix:
        if args.dynamic_limiter or args.no_scale or args.use_default_profile or args.benchmark_arg:
            return preflight_error("RTSS comparisons require the bundled scaled workload with fixed settings.")
        args.monitor_resolution = args.rtss_high_detection = True
    if os.name != "nt":
        return preflight_error("This benchmark requires Windows.")
    if args.duration <= args.warmup or args.warmup < 0:
        return preflight_error("--duration must be greater than --warmup, and warmup cannot be negative.")
    if not 1 <= args.minimum_fps <= args.maximum_fps <= 1000:
        return preflight_error("The limiter range must satisfy 1 <= minimum <= maximum <= 1000.")
    if not 1 <= args.ls_gpu_target <= 100:
        return preflight_error("--gpu-headroom must be between 1 and 100.")
    if not 0 <= args.saturation_threshold <= 100:
        return preflight_error("--saturation-threshold must be between 0 and 100.")
    if args.input_probes < 0:
        return preflight_error("--input-probes cannot be negative.")
    if not 0 <= args.target_tolerance <= 10 or args.settling_seconds < 10:
        return preflight_error("Target tolerance must be 0-10 percentage points and settling time at least 10 seconds.")
    if args.dynamic_limiter and args.duration - args.warmup < args.settling_seconds:
        return preflight_error("Dynamic limiter capture must include the full settling window after warmup.")
    if args.use_default_profile and args.dynamic_limiter:
        return preflight_error(
            "--use-default-profile cannot be combined with --dynamic-limiter because "
            "the default-profile test must not recalibrate or adjust limiter settings."
        )

    try:
        benchmark_exe, bundled_workload = resolve_benchmark_executable(args.benchmark_exe)
        monitor_bounds = monitor_workload_bounds() if args.monitor_resolution else None
        if monitor_bounds:
            if not bundled_workload:
                raise ValueError("--monitor-resolution requires the bundled workload")
            args.width, args.height = monitor_bounds["width"], monitor_bounds["height"]
    except Exception as error:
        return preflight_error(f"Benchmark workload preflight failed: {error}")
    if benchmark_exe.suffix.casefold() != ".exe":
        return preflight_error("--benchmark-exe must name a Windows executable.")
    manager = ProfileManager()
    if args.host_comparison and not manager.config.addon_manager_enabled:
        return preflight_error("Enable Companion Addon Host before comparing installations.")
    if args.rtss_matrix and not manager.config.addon_manager_enabled:
        return preflight_error("The RTSS comparison requires Companion's add-on host for route verification.")
    if args.dynamic_limiter or args.rtss_matrix:
        status = RtssProfileManager().status(args.rtss_path or manager.config.rtss_install_path)
        if not status.get("installed") or not status.get("running"):
            return preflight_error("Dynamic limiter benchmarking requires RTSS installed and running.")
    if not args.no_scale:
        from companion.services.managed_runtime import ManagedRuntime
        try:
            runtime = ManagedRuntime(manager.config_dir)
            runtime.validate(Path(manager.config.lossless_scaling_exe_path or ""))
            if Path(manager.config.lossless_settings_xml_path or "").resolve() != runtime.settings.resolve():
                raise RuntimeError("Benchmark requires the managed runtime's private Settings.xml")
            manager.managed_runtime = runtime
        except (OSError, ValueError, RuntimeError) as error:
            return preflight_error(f"Start Companion once to prepare its managed LS copy before benchmarking: {error}")
    default_profile = next(
        (profile for profile in manager.config.profiles if profile.is_default),
        None,
    ) if args.use_default_profile else None
    if args.use_default_profile and default_profile is None:
        return preflight_error("The helper default profile is unavailable.")
    try:
        presentmon_exe = resolve_presentmon(args, manager)
    except Exception as error:
        return preflight_error(f"PresentMon preflight failed: {error}")
    if args.dynamic_limiter and args.no_scale:
        return preflight_error("--dynamic-limiter cannot be combined with --no-scale.")
    if not args.yes:
        print("This launches the benchmark and PresentMon and may toggle Lossless Scaling.")
        if args.dynamic_limiter or args.rtss_matrix:
            print("It also creates a temporary RTSS profile and restores/removes it afterward.")
        if args.rtss_matrix or args.host_comparison:
            print("The comparison restarts Lossless Scaling and temporarily changes its GPU and capture settings.")
        if input("Type BENCHMARK to continue: ").strip() != "BENCHMARK":
            print("Cancelled.")
            return 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if args.report_dir:
        parent = Path(args.report_dir)
    elif getattr(sys, "frozen", False):
        local_root = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        parent = local_root / "LSCompanion" / "benchmarks"
    else:
        parent = PROJECT_ROOT / "diagnostics" / "performance-benchmark"
    run_dir = parent.resolve() / stamp
    run_dir.mkdir(parents=True, exist_ok=False)

    def capture_case(directory, case=None):
        options = args
        if case and case["route"] == "fallback":
            options = argparse.Namespace(**vars(args))
            options.no_scale = True
            options.input_probes = 0
        return _capture(options, manager, benchmark_exe, bundled_workload, monitor_bounds, presentmon_exe,
                        default_profile, directory, progress_callback, case)

    if args.host_comparison:
        from companion.services.host_comparison import run_host_comparison

        def host_trial(enabled, name):
            directory = run_dir / name
            directory.mkdir()
            return _capture(args, manager, benchmark_exe, bundled_workload, monitor_bounds,
                            presentmon_exe, None, directory, progress_callback, None, host_enabled=enabled)

        result = run_host_comparison(host_trial, progress_callback)
        code = 0 if result["status"] == "complete" else 4
        _write_json(run_dir / "result.json", {"host_comparison": result, "exit_code": code})
        print(json.dumps(result, indent=2))
        return code

    if not args.rtss_matrix:
        return capture_case(run_dir)["exit_code"]

    from companion.services.gpu_router import GpuRouter
    inventory = GpuRouter(ls_gpu_id_map=manager.config.ls_gpu_id_map).detect()

    def trial(case, name):
        directory = run_dir / name
        directory.mkdir()
        return capture_case(directory, case)

    matrix = run_comparison(inventory, monitor_bounds.get("device"), trial, progress_callback)
    code = {"pass": 0, "inconclusive": 4, "fail": 2}[matrix["status"]]
    _write_json(run_dir / "result.json", {"rtss_comparison": matrix, "exit_code": code,
                                         "workload_resolution": monitor_bounds})
    print(f"Comparison: {run_dir / 'result.json'}")
    return code


def _capture(args, manager, benchmark_exe, bundled_workload, monitor_bounds, presentmon_exe,
             default_profile, run_dir, progress_callback, case, *, host_enabled=None):
    state = AppState()
    watcher = ProcessWatcher(manager, state)
    inspector = LosslessScalingInspector(
        settings_xml_path=manager.config.lossless_settings_xml_path,
        lossless_exe_path=manager.config.lossless_scaling_exe_path,
    )
    automation = AutomationController(
        manager,
        state,
        process_watcher=watcher,
        asset_store=benchmark_store(manager),
        scaling_state_probe=lambda: inspector.detect_lossless_scaling_overlay_window()[0],
    )
    workload: Optional[subprocess.Popen] = None
    capture: Optional[PresentMonCapture] = None
    recorder: Optional[GpuSampleRecorder] = None
    limiter: Optional[DynamicLimiterController] = None
    limiter_profile: Optional[Profile] = None
    rtss: Optional[RtssProfileManager] = None
    rtss_overrides = ExitStack()
    setup = None
    fallback_control = case and case["route"] == "fallback"
    scaling_may_have_started = False
    report = {
        "schema_version": 1,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "benchmark": str(benchmark_exe),
        "benchmark_arguments": list(args.benchmark_arg),
        "bundled_workload": bundled_workload,
        "workload_resolution": {"width": args.width, "height": args.height},
        "monitor_bounds": monitor_bounds,
        "presentmon": str(presentmon_exe),
        "duration_seconds": args.duration,
        "warmup_seconds": args.warmup,
        "scaled": not args.no_scale,
        "dynamic_limiter_enabled": args.dynamic_limiter,
        "uses_default_profile": args.use_default_profile,
        "default_profile": default_profile.model_dump() if default_profile else None,
        "limiter_status_samples": [],
        "input_probe_key": "F15",
        "input_probe_samples_requested": args.input_probes,
        "input_probe_events": [],
        "software_visible_latency_scope": (
            "Input injection to detection of the bundled marker in Windows-composed screen "
            "output; this excludes physical display scanout and pixel response"
        ),
        "measurement_note": (
            "PresentMon input latency is a software input-to-displayed-frame metric. "
            "It is not a physical panel click-to-photon measurement, and cross-process "
            "source-input to Lossless Scaling output correlation is not assumed."
        ),
    }
    exit_code = 0
    try:
        if host_enabled is not None and not automation.addon_host_available():
            raise RuntimeError("Install and enable Companion Addon Host before running the comparison")
        if host_enabled is not None or (case and not fallback_control):
            if inspector.detect_lossless_scaling_overlay_window()[0]:
                raise RuntimeError("Stop active scaling before starting the comparison")
            # The comparison owns placement and verifies the actual adapter.
            # Keep automatic GPU remapping out of a temporary route trial.
            automation._verifying_route = True
            setup = SingleGpuSetup(manager, automation, watcher, None, run_dir,
                                   display_device=case["display"] if case else monitor_bounds.get("device"),
                                   capture_api=case["api"] if case else "WGC",
                                   scaling_gpu=case["scaling"] if case else None)
            if host_enabled is not None:
                setup.profile.addon_manager_enabled = host_enabled
                setup.profile.target_executable_path = str(benchmark_exe)
                report["scaling_gpu_id"] = setup.gpu["deviceId"]
        if case:
            report["requested_route"] = case
        if args.dynamic_limiter or case:
            rtss = RtssProfileManager(args.rtss_path or manager.config.rtss_install_path)
            rtss_status = rtss.status(args.rtss_path or manager.config.rtss_install_path)
            if not rtss_status.get("installed") or not rtss_status.get("running"):
                raise RuntimeError("Dynamic limiter benchmarking requires RTSS installed and running")
            limiter_manager = ProfileManager(run_dir / "limiter-state")
            limiter_profile = Profile(
                id=f"benchmark-{uuid.uuid4().hex}",
                name="Temporary LS performance benchmark",
                target_process=benchmark_exe.name,
                target_executable_path=str(benchmark_exe),
                rtss=RtssLimiterConfig(
                    enabled=True,
                    limit_mode="static" if case else "dynamic",
                    limit_method=case["method"] if case else args.rtss_method,
                    framerate_limit=args.maximum_fps,
                    gpu_target_percent=args.ls_gpu_target,
                    minimum_framerate_limit=args.minimum_fps,
                    maximum_framerate_limit=args.maximum_fps,
                ),
            )
            limiter_manager.config.profiles = [limiter_profile]
            limiter_manager.config.active_profile_id = limiter_profile.id
            limiter_manager.config.rtss_frame_limiting_enabled = True
            limiter_manager.config.rtss_install_path = args.rtss_path or manager.config.rtss_install_path
            limiter_manager.save_config()
            if args.rtss_high_detection:
                report["rtss_detection"] = rtss_overrides.enter_context(
                    rtss.temporary_detection_level(limiter_profile, level=3))
            rtss.apply_profile(limiter_profile, framerate_limit=args.maximum_fps)
            stored_cap = rtss.read_limit(limiter_profile)
            report["rtss_prelaunch"] = {"requested_cap": args.maximum_fps, "stored_cap": stored_cap,
                                        "detection": "high" if args.rtss_high_detection else "configured",
                                        "update_profiles_called": rtss.last_update_notified is True}
            if stored_cap != args.maximum_fps:
                raise RuntimeError("RTSS did not confirm the requested cap before workload launch")
            if case and rtss.read_limiter(limiter_profile)[1] != LIMIT_METHOD_VALUES[case["method"]]:
                raise RuntimeError("RTSS did not confirm the selected limiter method")

        default_limiter = default_profile_limiter_settings(
            default_profile,
            globally_enabled=manager.config.rtss_frame_limiting_enabled,
            global_mode=manager.config.rtss_default_limit_mode,
        ) if args.use_default_profile and default_profile else None
        if default_limiter and default_profile:
            limiter_profile = default_profile.model_copy(deep=True)
            limiter_profile.id = f"benchmark-{uuid.uuid4().hex}"
            limiter_profile.target_process = benchmark_exe.name
            limiter_profile.target_executable_path = str(benchmark_exe)
            rtss = RtssProfileManager(args.rtss_path or manager.config.rtss_install_path)
            if args.rtss_high_detection:
                report["rtss_detection"] = rtss_overrides.enter_context(
                    rtss.temporary_detection_level(limiter_profile, level=3))
            rtss.apply_profile(
                limiter_profile,
                configured_path=args.rtss_path or manager.config.rtss_install_path,
                framerate_limit=default_limiter["configured_limit"],
            )
            report["default_profile_rtss"] = {
                "enabled": True,
                **default_limiter,
                "settings_adjusted": False,
            }

        workload_command = [str(benchmark_exe)]
        if bundled_workload:
            preflight_budget = 330 if args.dynamic_limiter or case else 30
            if args.dynamic_limiter and args.rtss_cap_sweep:
                sweep_steps = (args.maximum_fps - args.minimum_fps + 9) // 10 + 2
                preflight_budget += sweep_steps * 25
            workload_command.extend(
                (
                    "--width", str(args.width),
                    "--height", str(args.height),
                    "--shader-load", str(args.shader_load),
                    "--duration", str(int(args.duration + preflight_budget)),
                    "--event-log", str(run_dir / "source-input-events.csv"),
                )
            )
        if case or setup:
            source_gpu = case["source"] if case else setup.gpu
            display = case["display"] if case else setup.adapter_display
            adapter_report = run_dir / "workload-adapter.json"
            workload_command.extend(["--adapter-name", source_gpu["name"], "--adapter-report", str(adapter_report)])
            if display:
                workload_command.extend(["--adapter-display", display])
        workload_command.extend(args.benchmark_arg)
        report["workload_command"] = workload_command
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1  # The benchmark workload must be visible.
        with external_dll_search():
            workload = subprocess.Popen(workload_command, cwd=benchmark_exe.parent,
                                        startupinfo=startup)
        hwnd = find_largest_window(workload.pid, timeout=args.window_timeout)
        if monitor_bounds:
            ctypes.windll.user32.SetWindowPos(hwnd, 0, monitor_bounds["left"], monitor_bounds["top"], 0, 0, 0x0005)
        if not focus_window(hwnd):
            raise RuntimeError("Windows did not grant the benchmark foreground ownership")
        report.update({"benchmark_pid": workload.pid, "benchmark_hwnd": hwnd})

        def run_preflight(phase, sweep=False):
            from companion.services.adaptive_benchmark import cap_enforcement_preflight
            result = cap_enforcement_preflight(
                rtss=rtss, profile=limiter_profile, presentmon=presentmon_exe,
                directory=run_dir / phase, process_names=[benchmark_exe.name], source_pid=workload.pid,
                fixed_cap=args.maximum_fps, minimum=args.minimum_fps, step_fps=10 if sweep else None)
            report[phase] = report["cap_response"] = result
            if result["status"] != "pass":
                reason = f"RTSS {phase} before the long test: {result.get('reason') or result['status']}"
                report["dynamic_limiter_benchmark"] = {
                    "policy_version": 1, "stage": phase, "status": result["status"],
                    "target_percent": args.ls_gpu_target, "failure_reason": reason}
                if result["status"] == "inconclusive":
                    raise PreflightInconclusive(reason)
                raise RuntimeError(reason)

        if setup:
            setup.apply(hwnd, workload.pid, benchmark_exe)
            if not focus_window(hwnd):
                raise RuntimeError("Could not refocus the benchmark after setting up the route")
        if default_profile:
            applied = automation.activate_profile(
                default_profile,
                str(benchmark_exe),
                force=True,
                target_pid=workload.pid,
                target_hwnd=hwnd,
                suppress_auto_scale=True,
                for_scaling=True,
            )
            if applied is False or state.current_active_profile is not default_profile:
                status = state.scaling_control_status
                raise RuntimeError(status["message"] if status.get("state") == "error"
                                   else "The default profile could not be activated for the workload")

        if not args.no_scale:
            if inspector.detect_lossless_scaling_overlay_window()[0]:
                raise RuntimeError(
                    "Lossless Scaling is already active; stop scaling before starting a benchmark"
                )
            if args.dynamic_limiter:
                run_preflight("unscaled_cap_response", args.rtss_cap_sweep)
            if not watcher.check_is_lossless_scaling_running() and not watcher.launch_lossless_scaling(force=True):
                raise RuntimeError("Lossless Scaling could not be launched")
            scaling_may_have_started = True
            if not automation.set_scaling(
                True,
                profile=setup.profile if setup else default_profile,
                reason="performance_benchmark",
                force=True,
                target_pid=workload.pid,
                target_hwnd=hwnd,
                park_runtime_on_stop=False,
            ):
                raise RuntimeError("Lossless Scaling did not confirm activation")
        lossless_pid = find_process_id("LosslessScaling.exe")
        if args.dynamic_limiter or setup:
            from companion.services.adapter_report import configured_process
            instance = configured_process(manager.config.lossless_scaling_exe_path)
            if not instance:
                raise RuntimeError("The configured LS instance is unavailable for limiter telemetry")
            lossless_pid = instance[0]
        report["lossless_scaling_pid"] = lossless_pid
        output_hwnd = hwnd
        if not args.no_scale:
            _active, overlay_hwnd = inspector.detect_lossless_scaling_overlay_window()
            if overlay_hwnd:
                output_hwnd = int(overlay_hwnd)
        report["latency_output_hwnd"] = output_hwnd
        process_ids = [workload.pid, *([lossless_pid] if lossless_pid else [])]

        if not default_limiter and args.dynamic_limiter:
            limiter_state = AppState()
            limiter_state.is_scaling_active = True
            limiter_state.current_active_profile = limiter_profile
            limiter_state.current_scaled_target = {
                "pid": workload.pid,
                "processName": benchmark_exe.name,
            }
            limiter = DynamicLimiterController(limiter_manager, limiter_state, rtss)
            limiter._lossless_pid = lossless_pid
        elif not default_limiter and not case:
            report["default_profile_rtss"] = {
                "enabled": False,
                "settings_adjusted": False,
            }

        if case or setup:
            source = json.loads(adapter_report.read_text(encoding="utf-8-sig"))
            report["workload_adapter"] = source
            if source.get("adapter", "").casefold() != source_gpu["name"].casefold() or not source.get("adapterLuid"):
                raise RuntimeError("The workload started on an unexpected GPU")
        if fallback_control:
            run_preflight("unscaled_cap_response")
        if setup:
            report["output_display"] = setup.verify_output_display()
        if host_enabled is not None:
            from companion.services.host_comparison import verify_host
            report["verified_host"] = verify_host(automation, instance, host_enabled)
        elif setup:
            route_args = (case, source, manager.config.lossless_scaling_exe_path,
                          instance, workload.pid, hwnd, output_hwnd)
            run_preflight("scaled_cap_response")
            initial_route = observe_route(*route_args)
            report["initial_route"] = initial_route
            renew_at = time.monotonic() + 2
        if args.dynamic_limiter:
            run_preflight("scaled_cap_response")
            if bundled_workload:
                report["render_pressure"] = select_shader_load(
                    args.shader_load, args.ls_gpu_target, lambda load: set_benchmark_shader_load(hwnd, load),
                    lambda: limiter.telemetry.sample_for_scaling(workload.pid, lossless_pid))

            def measure_under_load(label, cap):
                return measure_source_cap(rtss=rtss, profile=limiter_profile, presentmon=presentmon_exe,
                                          directory=run_dir / label, process_names=[benchmark_exe.name],
                                          source_pid=workload.pid, cap=cap)

            report["loaded_baseline"] = measure_under_load("loaded-baseline", args.maximum_fps)

        cycle = []
        phase = None
        selected = report.get("render_pressure", {}).get("shader_load")
        if args.rtss_load_cycle and selected and args.duration >= 155 + args.settling_seconds + 30:
            cycle = diagnostic_load_cycle(selected)
            report["load_cycle"] = []
        capture = PresentMonCapture(presentmon_exe, run_dir)
        process_names = [benchmark_exe.name]
        if lossless_pid:
            process_names.append("LosslessScaling.exe")
        capture.start(process_names, args.duration)
        recorder = GpuSampleRecorder(process_ids)
        recorder.start()
        deadline = time.monotonic() + args.duration
        capture_started = time.monotonic()
        probe_interval = (
            max(0.25, (args.duration - args.warmup) / args.input_probes)
            if args.input_probes
            else 0.0
        )
        next_probe = capture_started + args.warmup + probe_interval / 2
        while time.monotonic() < deadline:
            if workload.poll() is not None:
                raise RuntimeError("Benchmark workload exited during capture")
            if case and setup and time.monotonic() >= renew_at:
                from companion.services.addon_host import bind_benchmark_output
                bind_benchmark_output(instance, workload.pid, hwnd, output_hwnd,
                                      context=initial_route["presentation"]["context"])
                renew_at = time.monotonic() + 2
            if limiter:
                elapsed = time.monotonic() - capture_started
                if cycle and elapsed >= cycle[0][0]:
                    _, phase, load = cycle.pop(0)
                    if not set_benchmark_shader_load(hwnd, load):
                        raise RuntimeError(f"Workload did not acknowledge the {phase} shader load")
                    report["load_cycle"].append({
                        "phase": phase, "elapsed_seconds": elapsed, "shader_load": load,
                        "learned_limit_before": limiter_profile.rtss.learned_framerate_limit,
                    })
                    if phase == "fixed":
                        limiter.reset(limiter_profile.id)
                status = limiter.poll()
                readback = rtss.read_limit(limiter_profile)
                report["limiter_status_samples"].append(
                    {"elapsed_seconds": args.duration - max(0.0, deadline - time.monotonic()), **status,
                     "load_phase": phase, "rtss_readback_limit": readback,
                     "learned_limit": limiter_profile.rtss.learned_framerate_limit,
                     "rtss_profile_verified": readback is not None and readback == status.get("current_limit")}
                )
                if progress_callback:
                    progress_callback({"type": "DYNAMIC_LIMITER_PROGRESS", "sample": report["limiter_status_samples"][-1],
                                       "targetPercent": args.ls_gpu_target, "workloadResolution": report["workload_resolution"]})
            now = time.monotonic()
            if (
                not bundled_workload
                and args.input_probes
                and len(report["input_probe_events"]) < args.input_probes
                and now >= next_probe
            ):
                focused = focus_window(hwnd, timeout=0.5)
                sent = focused and InputSimulator.trigger_hotkey([], "f15", hold_ms=30)
                marker = {"sent": sent, "latency_ms": None, "color": None}
                report["input_probe_events"].append(
                    {
                        "elapsed_seconds": time.monotonic() - capture_started,
                        "foreground_verified": focused,
                        **marker,
                    }
                )
                next_probe += probe_interval
            time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
        capture.wait(timeout=15)
        recorder.stop()
        if host_enabled is not None:
            setup.verify_output_display()
            if configured_process(manager.config.lossless_scaling_exe_path) != instance or (
                    verify_host(automation, instance, host_enabled) != report["verified_host"]):
                raise RuntimeError("LS changed during the host comparison")
        elif setup:
            verified = observe_route(*route_args, previous=initial_route)
            report["verified_route"] = verified
            report["bound_output"] = capture_metrics(
                capture.csv_files(), lossless_pid, verified["presentation"]["swapchain"], args.warmup)
        if case:
            report["method_verified"] = rtss.read_limiter(limiter_profile) == (
                args.maximum_fps, LIMIT_METHOD_VALUES[case["method"]])
            timing = capture_metrics(capture.csv_files(), workload.pid, warmup=args.warmup)
            report["source_cap_check"] = source_cap_check(timing, args.maximum_fps, args.duration, args.warmup)
        if bundled_workload and args.input_probes:
            f15 = InputSimulator.vk_from_string("f15")
            for _index in range(args.input_probes):
                focused = focus_window(hwnd, timeout=0.5)

                def trigger_marker() -> bool:
                    try:
                        InputSimulator.send_scancode_event(f15, keyup=False)
                        InputSimulator.send_scancode_event(f15, keyup=True)
                        return True
                    except Exception:
                        return False

                marker = (
                    measure_visible_marker(output_hwnd, trigger_marker)
                    if focused
                    else {"sent": False, "latency_ms": None, "color": None}
                )
                report["input_probe_events"].append(
                    {
                        "elapsed_seconds": time.monotonic() - capture_started,
                        "foreground_verified": focused,
                        **marker,
                    }
                )
                time.sleep(0.15)
        report["gpu_samples"] = recorder.samples
        report["gpu_utilization"] = _gpu_summary(recorder.samples, workload.pid, lossless_pid)
        report["presentmon_captures"] = [
            stream for pid in (process_ids if host_enabled is not None else [None])
            for stream in summarize_presentmon_files(capture.csv_files(), warmup_seconds=args.warmup, process_id=pid)
        ]
        if default_limiter:
            timing = capture_metrics(capture.csv_files(), workload.pid, warmup=args.warmup)
            report["source_cap_check"] = source_cap_check(
                timing, default_limiter["configured_limit"], args.duration, args.warmup,
            )
        source_capture = next(
            (
                item for item in report["presentmon_captures"]
                if item.get("process_id") == workload.pid
            ),
            None,
        )
        input_count = (
            source_capture["metrics"]["all_input_to_visible_ms"]["count"]
            if source_capture
            else 0
        )
        sent_probes = sum(
            1 for event in report["input_probe_events"] if event.get("sent")
        )
        visible_values = [
            event["latency_ms"] for event in report["input_probe_events"]
            if event.get("latency_ms") is not None
        ]
        report["software_visible_latency_ms"] = summarize_values(visible_values)
        report["input_probe_qualification"] = {
            "requested": args.input_probes,
            "sent": sent_probes,
            "presentmon_source_samples": input_count,
            "software_visible_samples": len(visible_values),
            "available": bool(input_count or visible_values),
            "note": (
                "A false result means neither PresentMon nor the composed-output marker "
                "produced a valid latency sample; no latency value should be inferred."
            ),
        }
        game_median = report["gpu_utilization"]["benchmark"]["median"]
        report["workload_qualification"] = {
            "threshold_percent": args.saturation_threshold,
            "qualified": bool(game_median is not None and game_median >= args.saturation_threshold),
            "observed_median_percent": game_median,
        }
        if limiter and limiter_profile:
            report["dynamic_limiter_result"] = limiter_profile.rtss.model_dump()
            readbacks = report["limiter_status_samples"]
            fixed = [row for row in readbacks if row["load_phase"] in (None, "fixed")]
            convergence = summarize_dynamic_limiter(
                fixed, target_percent=args.ls_gpu_target,
                duration_seconds=args.duration, warmup_seconds=args.warmup,
                settling_seconds=args.settling_seconds, tolerance_percent=args.target_tolerance,
            )
            if report.get("load_cycle"):
                release = [row for row in readbacks if row["load_phase"] == "release"]
                convergence["load_cycle"] = {
                    "phases": report["load_cycle"],
                    "checks": check_load_cycle(readbacks, args.ls_gpu_target, args.maximum_fps, args.minimum_fps),
                    "recovery_steps": sum(row["state"] == "recovering" for row in release),
                    "release_samples": len(release),
                }
            convergence["headroom_status"] = convergence["status"]
            final_cap = convergence["final_limit"]
            if final_cap is not None:
                final = measure_under_load("loaded-final", int(final_cap))
                report["source_cap_check"] = final
                recovery = headroom_recovery(fixed, convergence, report["loaded_baseline"], final, args.ls_gpu_target)
            else:
                recovery = {"status": "inconclusive", "reason": "No controller cap was recorded"}
            convergence["adaptive_recovery"] = recovery
            if recovery["status"] == "fail" or (convergence["status"] == "pass" and recovery["status"] != "pass"):
                convergence.update(status="fail" if recovery["status"] == "fail" else "inconclusive",
                                   failure_reason=recovery["reason"])
            convergence["rtss_profile_verified"] = bool(readbacks and all(row["rtss_profile_verified"] for row in readbacks))
            if not convergence["rtss_profile_verified"]:
                convergence.update(status="fail", failure_reason="RTSS profile readback did not match the requested limits")
            convergence["simulation"] = simulate_limiter_restart(run_dir / "restart-check")
            for section in ("simulation", "load_cycle"):
                checks = convergence.get(section, {}).get("checks", {})
                failed = [key for key, value in checks.items() if value == "fail"]
                if failed:
                    convergence.update(status="fail", failure_reason=f"{section} failed: {', '.join(failed)}")
            if args.rtss_load_cycle and convergence["status"] == "pass":
                live = convergence.get("load_cycle", {}).get("checks", {})
                if not live or "inconclusive" in live.values():
                    convergence.update(status="inconclusive", failure_reason="The workload did not exercise all controller checks")
            report["dynamic_limiter_benchmark"] = convergence
            if convergence["status"] != "pass":
                exit_code = 4
    except PreflightInconclusive as error:
        report["reason"] = str(error)
        exit_code = 4
    except KeyboardInterrupt:
        report["interrupted"] = True
        exit_code = 1
    except Exception as error:
        report["error"] = str(error)
        print(f"Benchmark failed: {error}", file=sys.stderr)
        exit_code = 2
    finally:
        if recorder:
            recorder.stop()
        if limiter:
            limiter.close()
        if rtss and limiter_profile and limiter_profile.rtss.managed_target_process:
            try:
                report["rtss_profile_restored"] = rtss.remove_profile(limiter_profile)
            except Exception as error:
                report["rtss_restore_error"] = str(error)
                exit_code = 3
        if capture:
            try:
                capture.stop()
            except Exception as error:
                report["capture_cleanup_error"] = str(error)
                exit_code = 3
        if scaling_may_have_started:
            try:
                overlay_active = inspector.detect_lossless_scaling_overlay_window()[0]
                if overlay_active and focus_window(report["benchmark_hwnd"]):
                    stopped = automation.set_scaling(
                        False,
                        reason="performance_benchmark_cleanup",
                        force=True,
                        park_runtime_on_stop=False,
                    )
                    if not stopped or inspector.detect_lossless_scaling_overlay_window()[0]:
                        raise RuntimeError("Lossless Scaling did not confirm benchmark cleanup")
            except Exception as error:
                report["scaling_cleanup_error"] = str(error)
                exit_code = 3
        try:
            if workload and workload.poll() is None:
                workload.terminate()
                try:
                    workload.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    workload.kill()
                    workload.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired) as error:
            report["workload_cleanup_error"] = str(error)
            exit_code = 3
        if setup:
            try:
                setup.restore()
                report["settings_restored"] = True
            except Exception as error:
                report["settings_restore_error"] = str(error)
                report["settings_restored"] = False
                exit_code = 3
        try:
            rtss_overrides.close()
            if "rtss_detection" in report:
                report["rtss_detection_restored"] = True
        except Exception as error:
            report["rtss_detection_restored"] = False
            report["rtss_detection_restore_error"] = str(error)
            exit_code = 3
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["exit_code"] = exit_code
        _write_json(run_dir / "result.json", report)

    print(f"Report: {run_dir / 'result.json'}")
    qualification = report.get("workload_qualification")
    if not case and qualification and not qualification["qualified"]:
        print(
            "WARNING: workload did not meet the configured GPU saturation threshold; "
            "do not use this run to judge limiter convergence."
        )
    return report


if __name__ == "__main__":
    raise SystemExit(main())
