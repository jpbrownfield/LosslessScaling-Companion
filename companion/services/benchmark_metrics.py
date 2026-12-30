"""Parse and summarize PresentMon captures for LS performance comparisons."""

from __future__ import annotations

import csv
import math
import statistics
from pathlib import Path
from typing import Dict, Iterable, List, Optional


_ALIASES = {
    "frame_time_ms": ("FrameTime", "MsBetweenPresents"),
    "displayed_time_ms": ("DisplayedTime", "MsBetweenDisplayChange"),
    "display_latency_ms": ("DisplayLatency", "MsUntilDisplayed"),
    "click_to_visible_ms": ("MsClickToPhotonLatency", "ClickToPhotonLatency"),
    "all_input_to_visible_ms": (
        "MsAllInputToPhotonLatency",
        "AllInputToPhotonLatency",
    ),
    "gpu_busy_ms": ("GPUBusy", "MsGPUBusy", "msGPUActive"),
}


def _number(value: object) -> Optional[float]:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _first(row: Dict[str, str], names: Iterable[str]) -> Optional[float]:
    for name in names:
        value = _number(row.get(name))
        if value is not None:
            return value
    return None


def source_frame_interval_ms(row: Dict[str, str]) -> Optional[float]:
    return _first(row, _ALIASES["frame_time_ms"])


def _percentile(values: List[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize_values(values: Iterable[float]) -> Dict[str, Optional[float]]:
    valid = [float(value) for value in values if math.isfinite(float(value))]
    return {
        "count": len(valid),
        "mean": statistics.fmean(valid) if valid else None,
        "median": statistics.median(valid) if valid else None,
        "p95": _percentile(valid, 0.95),
        "p99": _percentile(valid, 0.99),
        "min": min(valid) if valid else None,
        "max": max(valid) if valid else None,
    }


def read_presentmon_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def summarize_dynamic_limiter(samples: Iterable[Dict], *, target_percent: float,
                              duration_seconds: float, warmup_seconds: float = 5,
                              settling_seconds: float = 30, tolerance_percent: float = 2) -> Dict:
    rows = list(samples)
    valid = []
    changes = []
    previous_limit = None
    for row in rows:
        elapsed = _number(row.get("elapsed_seconds"))
        limit = _number(row.get("current_limit"))
        if limit is not None and limit != previous_limit:
            changes.append({"elapsed_seconds": elapsed, "limit": limit})
            previous_limit = limit
        gpu = _number(row.get("gpu_headroom_percent"))
        if elapsed is not None and gpu is not None and gpu <= 100 and elapsed >= warmup_seconds:
            valid.append((elapsed, gpu, row))
    cutoff = max(warmup_seconds, duration_seconds - settling_seconds)
    tail = [item for item in valid if item[0] >= cutoff]
    expected_seconds = duration_seconds - cutoff
    complete = bool(tail and expected_seconds >= settling_seconds
                    and tail[0][0] <= cutoff + 2 and tail[-1][0] >= duration_seconds - 2
                    and len(tail) >= expected_seconds * 0.8)
    fraction = sum(gpu >= target_percent - tolerance_percent for _, gpu, _ in tail) / len(tail) if tail else 0
    in_band = sum(abs(gpu - target_percent) <= tolerance_percent for _, gpu, _ in tail) / len(tail) if tail else 0
    first_hit = next((elapsed for elapsed, gpu, _ in valid if gpu >= target_percent), None)
    final_state = rows[-1].get("state") if rows else None
    blocked = final_state in {"no_response", "minimum_reached", "telemetry_unavailable", "error"}
    sustained = complete and fraction >= 0.9 and not blocked
    return {
        "status": "pass" if sustained else "fail",
        "policy_version": 1,
        "target_scope": "Spare busiest-engine capacity on GPU adapters used by LS",
        "frame_deadlines_verified": False,
        "target_percent": target_percent,
        "tolerance_percent": tolerance_percent,
        "settling_seconds": settling_seconds,
        "complete_settling_window": complete,
        "valid_sample_count": len(valid),
        "settling_sample_count": len(tail),
        "first_target_hit_seconds": first_hit,
        "sustained_target_reached": sustained,
        "settling_target_fraction": fraction,
        "settling_within_target_band_fraction": in_band,
        "settling_headroom_percent": summarize_values(gpu for _, gpu, _ in tail),
        "maximum_headroom_shortfall_percent": max((max(0, target_percent - gpu) for _, gpu, _ in valid), default=None),
        "maximum_gpu_busy_percent": max((100.0 - gpu for _, gpu, _ in valid), default=None),
        "limit_changes": changes,
        "adjustment_count": max(0, len(changes) - 1),
        "initial_limit": changes[0]["limit"] if changes else None,
        "final_limit": previous_limit,
        "final_state": final_state,
        "failure_reason": None if sustained else (
            "No valid GPU adapter headroom telemetry" if not valid else
            "Incomplete settling window" if not complete else
            f"Limiter stopped in {final_state}" if blocked else
            "GPU headroom reserve was not sustained for 90% of the settling window"
        ),
    }


def presentmon_time_seconds(row: Dict[str, str]) -> Optional[float]:
    for name, scale in (("TimeInSeconds", 1.0), ("CPUStartTimeInSeconds", 1.0),
                        ("CPUStartTime", 0.001), ("CPUStartQPCTime", 0.001),
                        ("CPUStartQPCTimeInMs", 0.001),
                        ("CPUStartTimeInMs", 0.001), ("TimeInMs", 0.001)):
        value = _number(row.get(name))
        if value is not None:
            return value * scale
    return None


def primary_presentmon_stream(rows: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
    """Use one process and swap chain so concurrent intervals never add together."""
    streams = {}
    for row in rows:
        try:
            address = int(row.get("SwapChainAddress", ""), 16)
        except (TypeError, ValueError):
            address = None
        key = (row.get("ProcessID") or row.get("Application"), address)
        streams.setdefault(key, []).append(row)
    # An unaddressed stream can span the same wall time as the actual output.
    # Older captures may have only unaddressed rows.
    addressed = [stream for (_, address), stream in streams.items() if address]
    candidates = addressed or list(streams.values())
    if len(candidates) <= 1:
        return candidates[0] if candidates else []

    def activity(stream):
        displayed = sum((_first(row, _ALIASES["displayed_time_ms"]) or 0) > 0 for row in stream)
        return displayed, len(stream)

    return max(candidates, key=activity)


def summarize_presentmon_rows(
    rows: Iterable[Dict[str, str]], *, warmup_seconds: float = 0.0
) -> Dict:
    selected = primary_presentmon_stream(rows)
    swapchain = selected[0].get("SwapChainAddress") if selected else None
    if warmup_seconds > 0 and selected:
        times = [presentmon_time_seconds(row) for row in selected]
        available = [value for value in times if value is not None]
        if available:
            cutoff = min(available) + warmup_seconds
            selected = [
                row for row, value in zip(selected, times)
                if value is not None and value >= cutoff
            ]

    application = next(
        (row.get("Application") for row in selected if row.get("Application")), None
    )
    process_id = next(
        (int(value) for row in selected for value in [row.get("ProcessID", "")]
         if value.isdigit()),
        None,
    )
    metrics = {}
    for output_name, aliases in _ALIASES.items():
        values = [value for row in selected for value in [_first(row, aliases)] if value is not None]
        metrics[output_name] = summarize_values(values)
        if output_name == "frame_time_ms":
            metrics[output_name]["variance_ms2"] = statistics.pvariance(values) if values else None

    displayed = metrics["displayed_time_ms"]
    dropped = None
    if selected and "Dropped" in selected[0]:
        flags = [str(row.get("Dropped")).lower() for row in selected]
        if all(flag in ("0", "1", "false", "true") for flag in flags):
            dropped = sum(flag in ("1", "true") for flag in flags)
    elif displayed["count"]:
        # PresentMon 2.x marks undisplayed presents NA. Require evidence
        # that display tracking was available on this swapchain.
        dropped = sum(
            row.get("DisplayedTime") == "NA" or (
                "DisplayedTime" not in row and row.get("MsBetweenDisplayChange") == "NA"
                and row.get("MsUntilDisplayed") == "NA"
            )
            for row in selected
        )
    frame_time = displayed if displayed["count"] else metrics["frame_time_ms"]
    median_ms = frame_time["median"]
    metrics["displayed_fps"] = {
        "average": 1000.0 / frame_time["mean"] if frame_time["mean"] else None,
        "median": 1000.0 / median_ms if median_ms else None,
        "one_percent_low": (
            1000.0 / frame_time["p99"] if frame_time["p99"] else None
        ),
    }
    return {
        "application": application,
        "process_id": process_id,
        "swapchain_address": swapchain,
        "dropped_frames": dropped,
        "rows": len(selected),
        "metrics": metrics,
        "latency_scope": {
            "click_to_visible_ms": (
                "PresentMon software input-to-displayed-frame correlation for this process; "
                "it is not physical click-to-photon latency"
            ),
            "display_latency_ms": (
                "This process's frame-start/present-to-display interval; it does not by itself "
                "join source-application input to Lossless Scaling output"
            ),
        },
    }


def summarize_presentmon_files(
    paths: Iterable[Path], *, warmup_seconds: float = 0.0,
    process_id: Optional[int] = None,
) -> List[Dict]:
    summaries = []
    for path in sorted(paths, key=lambda item: item.name.casefold()):
        rows = read_presentmon_csv(path)
        if process_id is not None:
            rows = [row for row in rows if str(row.get("ProcessID", "")).strip() == str(process_id)]
            if not rows:
                continue
        summary = summarize_presentmon_rows(rows, warmup_seconds=warmup_seconds)
        summary["csv"] = str(path)
        summaries.append(summary)
    return summaries


__all__ = [
    "read_presentmon_csv",
    "summarize_presentmon_files",
    "summarize_presentmon_rows",
    "summarize_values",
]
