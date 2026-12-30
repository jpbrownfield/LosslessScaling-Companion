"""Compare stock and hosted LS using external PresentMon measurements."""
from __future__ import annotations

import statistics

from .addon_host import runtime_status


def verify_host(automation, instance, enabled):
    executable = automation.profile_manager.config.lossless_scaling_exe_path
    manifest = automation.deployment_manager._read_manifest(executable)
    files = manifest.get("files", [])
    if not enabled:
        if files or runtime_status(executable).get("available"):
            raise RuntimeError("The stock LS trial still has managed add-ons")
        return "stock"
    status = runtime_status(executable)
    if (not any(item.get("role") == "addon_manager_host" for item in files)
            or not status.get("available") or status.get("pid") != instance[0]
            or status.get("startupError")):
        raise RuntimeError("The running Companion Addon Host could not be verified")
    effects = [item["id"] for item in status["addons"]
               if item.get("loaded") and item["id"] != "LSC-AdapterReport"]
    if not any(item.get("loaded") and item["id"] == "LSC-AdapterReport" for item in status["addons"]):
        raise RuntimeError("The Companion GPU reporting DLL was not loaded")
    if effects:
        raise RuntimeError("Optional add-ons loaded during the host trial: " + ", ".join(effects))
    return status["hostVersion"]


def _metrics(report, pid):
    streams = [item["metrics"]["frame_time_ms"] for item in report["presentmon_captures"]
               if item["process_id"] == pid]
    timing = max(streams, key=lambda item: item["count"], default=None)
    if (not timing or timing["count"] < 100 or not timing["p99"] or not timing["mean"]
            or timing["count"] * timing["mean"] < 800 * (report["duration_seconds"] - report["warmup_seconds"])):
        raise ValueError("Insufficient PresentMon frames after warmup")
    return {"fps": 1000 / timing["mean"], "low": 1000 / timing["p99"],
            "variance_ms2": timing["variance_ms2"]}


def run_host_comparison(trial, progress=None):
    # Each condition occupies the same average position in the run.
    result = {"status": "inconclusive", "trials": []}
    route = None
    for index, enabled in enumerate((False, True, True, False), 1):
        label = "host" if enabled else "stock"
        if progress:
            progress({"type": "HOST_COMPARISON_PROGRESS", "case": label, "index": index})
        report = trial(enabled, f"{index}-{label}")
        if report.get("exit_code") or not report.get("settings_restored"):
            result["reason"] = (report.get("settings_restore_error") or report.get("error")
                                or report.get("reason") or "Trial or cleanup failed. See the trial report.")
            break
        observed = (report["workload_adapter"]["adapterLuid"], report["output_display"]["actual"],
                    report["scaling_gpu_id"])
        if route is not None and observed != route:
            result["reason"] = "Workload adapter, selected GPU or display changed between trials"
            break
        route = observed
        try:
            result["trials"].append({"mode": label, "version": report["verified_host"],
                                     "source": _metrics(report, report["benchmark_pid"]),
                                     "scaled": _metrics(report, report["lossless_scaling_pid"])})
        except ValueError as error:
            result["reason"] = str(error)
            break
    else:
        result["status"] = "complete"
        result["route"] = route
        for mode in ("stock", "host"):
            rows = [row for row in result["trials"] if row["mode"] == mode]
            result[mode] = {stream: {key: statistics.fmean(row[stream][key] for row in rows)
                                    for key in ("fps", "low", "variance_ms2")}
                            for stream in ("source", "scaled")}
    return result
