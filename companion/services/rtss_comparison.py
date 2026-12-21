"""Matched fixed-cap RTSS trials on verified Lossless Scaling output paths."""

from __future__ import annotations

import time

from .addon_host import bind_benchmark_output, runtime_status
from .single_gpu_benchmark import select_gpu, verify_gpu_context


def comparison_cases(inventory, display):
    source = select_gpu(inventory, display_device=display)
    alternatives = [gpu for gpu in inventory["gpus"]
                    if gpu.get("deviceId") and gpu["deviceId"] != source["deviceId"]
                    and gpu.get("lsGpuId") and gpu["lsGpuId"] != source["lsGpuId"]]
    secondary = next(iter(alternatives), None)
    for route, gpu in (("single", source), ("dual", secondary)):
        for api in ("WGC", "DXGI"):
            for method in ("async", "nvidia_reflex"):
                yield {"route": route, "api": api, "method": method, "display": display,
                       "source": source, "scaling": gpu}


def observe_route(case, source, executable, instance, pid, hwnd, output, previous=None):
    """Tie device evidence to this workload, LS instance and output window."""
    deadline = time.monotonic() + 6
    context = previous["presentation"]["context"] if previous else None
    reason = "Waiting for fresh, focused LS output"
    while time.monotonic() < deadline:
        if context is None:
            try:
                context = bind_benchmark_output(instance, pid, hwnd, output)
            except OSError as error:
                reason = str(error)
                time.sleep(.2)
                continue
        host = runtime_status(executable)
        pacing = host.get("presentationPacing") or {}
        capture = host.get("capture") or {}
        if (host.get("pid") == instance[0] and pacing.get("identityVerified")
                and pacing.get("context") == context and pacing.get("sourcePid") == pid
                and pacing.get("sourceWindow") == hwnd and pacing.get("outputWindow") == output
                and pacing.get("swapchain") and pacing.get("ageMs", 9999) < 1000
                and capture.get("configured")):
            try:
                verified = verify_gpu_context(
                    source, host, case["source"]["name"], api=case["api"], frame_generation="LSFG3",
                    scaling_name=case["scaling"]["name"] if case["route"] == "dual" else None,
                )
            except RuntimeError as error:
                reason = str(error)
            else:
                if previous:
                    for key in ("generation", "swapchain", "presentationLuid", "refreshHz"):
                        if previous["presentation"].get(key) != pacing.get(key):
                            raise RuntimeError(f"LS {key} changed during measurement")
                    if capture["captures"] <= previous["capture"]["captures"]:
                        raise RuntimeError("LS capture stopped during measurement")
                return verified
        time.sleep(.2)
    raise RuntimeError(reason)


def comparison_row(case, report):
    cap = report.get("source_cap_check") or {}
    output = report.get("bound_output") or {}
    metrics = output.get("metrics", {})
    timing = metrics.get("displayed_time_ms", {})
    latency = report.get("software_visible_latency_ms", {})
    verified = report.get("verified_route") or {}
    row = {key: case[key] for key in ("route", "api", "method")}
    row.update(
        status="inconclusive", reason=report.get("error") or report.get("reason") or report.get("settings_restore_error"),
        source_gpu=case["source"]["name"], scaling_gpu=(case["scaling"] or {}).get("name"),
        source_luid=verified.get("adapterLuid"),
        output_luid=verified.get("presentation", {}).get("presentationLuid"),
        refresh_hz=verified.get("presentation", {}).get("refreshHz"),
        source_fps=cap.get("measured_fps"), cap=cap.get("requested_cap"),
        output_fps=metrics.get("displayed_fps", {}).get("average") if timing.get("count") else None,
        p95_ms=timing.get("p95"), p99_ms=timing.get("p99"), drops=output.get("dropped_frames"),
        frames=output.get("rows"), latency_ms=latency.get("median"), latency_samples=latency.get("count", 0),
        fallback="n/a",
    )
    if not case["scaling"]:
        row.update(status="skipped", reason="No distinct mapped scaling GPU")
        return row
    if report.get("exit_code") in (1, 2, 3) or cap.get("status") == "above cap":
        row.update(status="fail", reason=row["reason"] or "Capture, cap or restoration failed")
    elif not (verified.get("verified") and report.get("method_verified")
              and report.get("rtss_detection_restored") and report.get("settings_restored")
              and report.get("scaled_cap_response", {}).get("runtime_enforcement_verified")
              and cap.get("runtime_enforced") and output.get("swapchain_verified")
              and output.get("span_seconds", 0) >= report["duration_seconds"] - 1):
        row["reason"] = row["reason"] or "Insufficient route, timing or cap evidence"
    elif (any(row[key] is None for key in ("source_fps", "output_fps", "p95_ms", "p99_ms", "drops", "latency_ms"))
          or row["latency_samples"] < 3):
        row["reason"] = "Incomplete display timing or latency measurements"
    else:
        row.update(status="pass", reason=None)
    if case["method"] == "nvidia_reflex":
        # The RTSS profile gives the requested method only. On a non-NVIDIA
        # source we can test fallback behavior, but cannot identify the backend.
        vendor = case["source"].get("vendor")
        if vendor in ("AMD", "Intel"):
            enforced = (verified.get("verified") and report.get("method_verified") and cap.get("runtime_enforced")
                        and report.get("scaled_cap_response", {}).get("runtime_enforcement_verified"))
            row["fallback"] = "cap verified" if enforced else "inconclusive"
        else:
            row["fallback"] = "unobserved"
    return row


def fallback_check(inventory, run_trial, progress):
    gpu = next((gpu for gpu in inventory["gpus"] if gpu.get("vendor") in ("AMD", "Intel")), None)
    if not gpu:
        return {"status": "skipped", "reason": "Requires a non-NVIDIA rendering GPU"}
    display = next((item["deviceName"] for item in inventory["displays"]
                    if item.get("gpuDeviceId") == gpu["deviceId"] and item.get("deviceName")), None)
    case = {"source": gpu, "display": display, "route": "fallback", "method": "nvidia_reflex"}
    if progress:
        progress({"type": "RTSS_COMPARISON_PROGRESS", "case": "Checking fallback on " + gpu["name"]})
    report = run_trial(case, "fallback-control")
    cap = report.get("source_cap_check") or {}
    response = report.get("unscaled_cap_response") or {}
    verified = (report.get("workload_adapter", {}).get("adapter") == gpu["name"]
                and report.get("method_verified") and report.get("rtss_detection_restored")
                and response.get("runtime_enforcement_verified") and cap.get("runtime_enforced"))
    status = "pass" if verified else "inconclusive"
    if report.get("exit_code") in (1, 2, 3) or cap.get("status") == "above cap":
        status = "fail"
    return {"status": status, "gpu": gpu["name"], "requested": "nvidia_reflex",
            "reason": report.get("error") or report.get("reason"), "source_cap": cap,
            "trial_cap": response.get("trial_cap"), "trial_fps": response.get("after_fps")}


def run_comparison(inventory, display, run_trial, progress=None):
    rows = []
    fallback = {"status": "skipped", "reason": "Suite interrupted"}
    for case in comparison_cases(inventory, display):
        name = f"{case['route']}-{case['api']}-{case['method']}"
        if progress:
            progress({"type": "RTSS_COMPARISON_PROGRESS", "case": name, "index": len(rows) + 1})
        report = run_trial(case, name) if case["scaling"] else {}
        row = comparison_row(case, report)
        rows.append(row)
        if len(rows) % 2 == 0:
            baseline = rows[-2]
            if baseline["status"] == row["status"] == "pass":
                if any(baseline[key] != row[key] for key in ("source_luid", "output_luid", "refresh_hz", "cap")):
                    row.update(status="inconclusive", reason="GPU, refresh rate or cap changed between trials")
                else:
                    row["delta_vs_async"] = {key: row[key] - baseline[key] for key in (
                        "source_fps", "output_fps", "p95_ms", "p99_ms", "drops", "latency_ms",
                    )}
        if report.get("exit_code") in (1, 3):
            break
    else:
        fallback = fallback_check(inventory, run_trial, progress)
    status = "pass"
    if fallback["status"] == "fail" or any(row["status"] == "fail" for row in rows):
        status = "fail"
    elif fallback["status"] == "inconclusive" or any(row["status"] == "inconclusive" for row in rows):
        status = "inconclusive"
    return {"status": status, "rows": rows, "fallback_control": fallback}
