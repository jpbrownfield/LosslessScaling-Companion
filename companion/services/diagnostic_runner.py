"""Experimental live-system tests with repository-friendly per-capability logs."""

from __future__ import annotations

import configparser
import hashlib
import json
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import psutil

from ..core.models import HotkeyConfig, Profile, ReshadeConfig
from ..core.profile_manager import ProfileManager
from ..core.state import AppState
from .asset_store import AssetStore
from .automation import AutomationController
from .deployment_manager import DeploymentManager
from .input_simulator import InputSimulator
from .graphics_source_importer import GraphicsSourceImporter
from .reshade_manager import ReshadeManager
from .addon_host import addon_version_key, capture_trace_report, runtime_status

logger = logging.getLogger("LSCompanion.Diagnostics")


class DiagnosticRunner:
    """Exercise fundamental paths against the installed application and LS host."""

    DEPENDENCIES = {
        "gpu_route_validation": ("configuration",),
        "profile_integrity": ("configuration",),
        "profile_matching": ("profile_integrity",),
        "profile_persistence_behavior": ("configuration",),
        "lossless_installation": ("configuration",),
        "lossless_settings": ("lossless_installation",),
        "autoscale": ("profile_integrity", "lossless_settings", "hotkeys"),
        "autoscale_behavior": (
            "autoscale", "profile_persistence_behavior", "process_windows", "assets", "benchmark",
        ),
        "hotkey_override_behavior": ("autoscale_behavior", "hotkeys"),
        "lossless_scaling_log": ("autoscale_behavior",),
        "reshade": ("assets", "lossless_installation"),
        "reshade_runtime": ("reshade", "deployment_behavior"),
        "proxy_reshade": ("reshade", "deployment_behavior"),
        "proxy_neural_render": ("deployment_behavior",),
        "deployment": ("assets", "lossless_installation"),
        "deployment_behavior": ("deployment", "benchmark", "process_windows"),
        "benchmark": ("assets", "lossless_installation"),
        "gpu_routing": ("configuration",),
        "gloam_hdr": ("configuration",),
        "rtss": ("process_windows",),
        "startup": ("configuration",),
        "runtime": ("configuration",),
        "rtss_adaptive_benchmark": ("benchmark", "rtss"),
    }
    LS_MUTATING_TESTS = {"autoscale_behavior", "deployment_behavior", "nr_capture_trace", "rtss_adaptive_benchmark"}
    READ_ONLY_TESTS = {"reshade_lilium", "gpu_route_validation", "gloam_hdr", "nr_capture_current"}
    ALWAYS_RUN_AFTER_DEPENDENCIES = {
        "reshade_runtime", "proxy_reshade", "proxy_neural_render", "gpu_route_validation",
    }

    def __init__(self, server):
        self.server = server
        self.root = server.profile_manager.config_dir / "diagnostics" / "application-tests"
        self._live_scaling_results: Optional[Dict[str, Dict]] = None
        self._live_addon_result: Optional[Dict] = None

    @staticmethod
    def _result(status: str, summary: str, **details) -> Dict:
        return {"status": status, "summary": summary, "details": details}

    def _path(self, value) -> str:
        if not value:
            return ""
        text = str(value)
        replacements = {
            str(Path.home()): "<USER_HOME>",
            os.environ.get("LOCALAPPDATA", ""): "<LOCALAPPDATA>",
            os.environ.get("APPDATA", ""): "<APPDATA>",
        }
        for source, replacement in replacements.items():
            if source:
                for prefix in {source, source.replace("\\", "/"), json.dumps(source)[1:-1],
                               source.replace("\\", "\\\\")}:
                    text = re.sub(re.escape(prefix), lambda _: replacement, text, flags=re.IGNORECASE)
        return text

    def _archive_file(self, bundle, path, name):
        if not path.is_file() or path.suffix.lower() not in {".json", ".log", ".csv", ".txt", ".md"}:
            bundle.write(path, arcname=name)
            return
        # Sanitize the exported copies, including paths embedded in JSON strings.
        # Whole lines keep paths intact across chunks of a long PresentMon capture.
        with path.open("rb") as raw:
            bom = raw.read(2)
        encoding = "utf-16" if bom in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
        with path.open(encoding=encoding, errors="surrogateescape", newline="") as source, bundle.open(name, "w") as target:
            for lines in iter(lambda: source.readlines(1024 * 1024), []):
                target.write(self._path("".join(lines)).encode("utf-8", errors="surrogateescape"))

    def _tests(self) -> Iterable[tuple[str, str, Callable[[], Dict]]]:
        return (
            ("configuration", "Configuration schema and persistence", self._configuration),
            ("gpu_route_validation", "Live GPU routing: requested vs. actual GPU", self._gpu_route_validation),
            ("nr_capture_current", "DLSS5 NR: inspect current application without restarting", self._nr_capture_current),
            ("nr_capture_trace", "DLSS5 NR benchmark reproduction (LSFG 3 + HDR + ReShade)", self._nr_capture_trace),
            ("profile_integrity", "Profile IDs, defaults, and targets", self._profile_integrity),
            ("profile_matching", "Application and browser profile matching", self._profile_matching),
            ("profile_persistence_behavior", "Profile create, save, reload, and match behavior", self._profile_persistence_behavior),
            ("lossless_installation", "Lossless Scaling executable", self._lossless_installation),
            ("lossless_settings", "Lossless Scaling Settings.xml", self._lossless_settings),
            ("autoscale", "Automatic profile scaling readiness", self._autoscale),
            ("autoscale_behavior", "Live automatic scaling behavior", self._autoscale_behavior),
            ("hotkey_override_behavior", "Live override-hotkey behavior", self._hotkey_override_behavior),
            ("lossless_scaling_log", "Live Lossless Scaling log confirmation", self._lossless_scaling_log_behavior),
            ("process_windows", "Process and foreground-window discovery", self._process_windows),
            ("hotkeys", "Hotkey configuration and listener", self._hotkeys),
            ("assets", "Managed asset store and package manifests", self._assets),
            ("reshade", "ReShade selection and injection plan", self._reshade),
            ("reshade_lilium", "Lilium ReShade compilation evidence", self._reshade_lilium),
            ("reshade_runtime", "Live ReShade deployment and load confirmation", self._reshade_runtime_behavior),
            ("proxy_reshade", "Echo Add-on Manager + ReShade runtime", self._proxy_reshade_behavior),
            ("proxy_neural_render", "Echo Add-on Manager + Neural Rendering runtime", self._proxy_neural_render_behavior),
            ("deployment", "Active add-on deployment integrity", self._deployment),
            ("deployment_behavior", "Live add-on and proxy deployment behavior", self._live_addon_deployment_behavior),
            ("benchmark", "Benchmark workload and PresentMon command", self._benchmark),
            ("gpu_routing", "Lossless Scaling GPU identity mapping", self._gpu_routing),
            ("gloam_hdr", "Gloam HDR profiles, session helper, and live HDR observer", self._gloam_hdr),
            ("rtss", "RTSS integration readiness", self._rtss),
            ("startup", "Windows startup integration", self._startup),
            ("runtime", "Companion runtime and WebSocket state", self._runtime),
            ("rtss_adaptive_benchmark", "Adaptive RTSS cap enforcement and GPU headroom recovery", self._rtss_adaptive_benchmark),
        )

    def _nr_capture_trace(self) -> Dict:
        try:
            profile = self._nr_reproduction_profile()
        except ValueError as error:
            return self._result("warn", str(error))
        result = self._run_live_addon_deployment_behavior(profiles=[profile], capture_neural_trace=True)
        result["summary"] = (
            "DLSS5 NR processed benchmark frames with ReShade, LSFG 3, HDR and Scaling Off; capture trace saved."
            if result["status"] == "pass" else
            "DLSS5 NR + ReShade benchmark reproduction failed; inspect the saved capture trace, runtime checks and logs."
        )
        result["details"]["requestedNativeSettings"] = dict(profile.native_scaling_settings)
        result["details"]["requestedReShadeVersion"] = profile.graphics.reshade.version
        return result

    def _nr_capture_current(self) -> Dict:
        """Inspect the user's failing session, preserving its preset and process."""
        result = self._collect_nr_capture_trace()
        profile = self.server.state.current_active_profile
        result["details"]["activeProfile"] = ({
            "id": profile.id, "name": profile.name,
            "nativeSettings": dict(profile.native_scaling_settings),
            "preferredGpuDeviceId": profile.preferred_gpu_device_id,
            "preferredGpuName": profile.preferred_gpu_name,
            "addonConfig": profile.addon_config,
        } if profile else None)
        result["details"]["generalScalingGpuDeviceId"] = self.server.config.preferred_scaling_gpu_device_id
        if result["status"] != "pass":
            return result
        samples = result["details"]["trace"]["samples"]
        first, last = samples[0], samples[-1]
        capture = last.get("capture", {})
        addon = next((item for item in last.get("addons", []) if item.get("id") == "DLSSNR02"), {})
        metrics = last.get("metrics", {}).get("DLSSNR02", {})
        accepted_before = first.get("metrics", {}).get("DLSSNR02", {}).get("accepted", 0)
        progress = capture.get("progress", {})
        advancing = (metrics.get("accepted", 0) > accepted_before
                     and capture.get("captures", 0) > first.get("capture", {}).get("captures", 0)
                     and metrics.get("model_ms", 0) > 0)
        details = result["details"]
        details.pop("limitation", None)
        capture_verified = capture.get("adapterSource") == "capture_frame"
        details["captureAdapterVerified"] = capture_verified
        details["captureAdapter"] = capture.get("adapter") if capture_verified else None
        details["captureAdapterLuid"] = capture.get("adapterLuid") if capture_verified else None
        details["observedDevice"] = {"adapter": capture.get("adapter"), "adapterLuid": capture.get("adapterLuid"),
                                     "source": capture.get("adapterSource")}
        details["observedSettings"] = {key: capture.get(key) for key in ("configured", "captureApi", "frameGeneration", "scaler", "hdr")}
        details["addonStatus"] = addon.get("status", "")
        if not addon.get("enabled") or not addon.get("loaded"):
            return self._result("warn", "NR is not enabled and loaded in the current LS process.", **details)
        if advancing and not addon.get("faulted") and not addon.get("error"):
            wanted_gpu = (profile.preferred_gpu_name if profile else None) or self.server.config.preferred_scaling_gpu_name
            if wanted_gpu and str(capture.get("adapter") or "").casefold() != wanted_gpu.casefold():
                return self._result("warn", f"NR is processing frames on {capture.get('adapter') or 'an unidentified GPU'}, but {wanted_gpu} was requested. Inspect the live GPU routing diagnostic.", **details)
            return self._result("pass", "NR is processing new frames in the current application; its preset and scaling session were preserved.", **details)
        support = capture.get("support", "")
        if capture.get("hookError") or capture.get("error") or addon.get("faulted") or addon.get("error"):
            reason = capture.get("hookError") or capture.get("error") or addon.get("error") or addon.get("status")
        elif support not in ("", "Ready", "Waiting for a real capture; start scaling a game"):
            reason = support
        elif not capture.get("dispatches", 0):
            reason = "No LS compute dispatches reached the capture hook. Loading the addon has not established a frame source."
        elif progress.get("dispatchesWithoutCallback", 0) and not progress.get("dispatchesWithCallback", 0):
            reason = "LS dispatches were seen, but no real-frame callback was registered."
        elif not progress.get("captureShaderMatches", 0) and not progress.get("scalerShaderMatches", 0):
            reason = "Dispatches were seen, but none matched a supported capture/scaler shader. Compare WGC/FG/scaler settings and shader identities with the benchmark."
        elif not metrics.get("accepted", 0):
            reason = "The capture path was reached, but NR has not processed its first frame. Inspect handoff counts and the addon status."
        else:
            reason = "No new NR frames were processed during the sample window; the source may be paused or scaling may have stopped."
        return self._result("warn", reason + " Current application and preset were left running.", **details)

    def _collect_nr_capture_trace(self) -> Dict:
        from .adapter_report import configured_process

        instance = configured_process(self.server.config.lossless_scaling_exe_path)
        if not instance:
            return self._result("warn", "Start the configured Lossless Scaling session before collecting an NR capture trace.")
        try:
            report = capture_trace_report(instance[0], expected_created_at=instance[1])
        except (OSError, ValueError) as error:
            return self._result("fail", f"Could not collect the NR capture trace: {error}")
        available = sum(sample.get("available") is True for sample in report["samples"])
        if not available:
            return self._result("fail", "The running LS host did not return valid capture telemetry.", trace=report)
        if not report["traceSupported"]:
            return self._result("warn", "Trace collected, but the running host lacks capture progress diagnostics; update the host and restart LS.", trace=report)
        if available < len(report["samples"]):
            return self._result("warn", "NR capture trace collected with some telemetry read errors; scaling was left running.", trace=report)
        return self._result("pass", "Collected three live NR capture snapshots; scaling was left running.", trace=report,
                            limitation="Successful collection does not prove NR inference; inspect capture progress, addon status and NR metrics.")

    def _gloam_hdr(self) -> Dict:
        """Inspect actual provisioned files/process and fresh in-LS statistics.

        A disabled feature never enables a sampler or launches a marker as a test.
        This check does not change Gloam's active policy or restart either app.
        """
        integration = self.server.automation.gloam_integration
        integration.poll()
        status = integration.snapshot()
        if not self.server.config.gloam_hdr_enabled:
            clean = not status["helperRunning"] and integration.control.mapping is None
            return self._result("pass" if clean else "fail",
                                "Disabled: HDR control released and no session helper is running." if clean
                                else "Disabled integration still owns a sampler or helper.", integration=status)
        from .gloam_integration import helper_source
        helper = helper_source()
        fixture = helper.with_name("LSC_HDRProbeTest.exe") if helper else None
        if not fixture or not fixture.is_file():
            return self._result("warn", "Build the HDR GPU fixture to test SDR-white handling, highlight detection, disabled scanning, and lease expiry.", integration=status)
        fixture_run = subprocess.run([str(fixture)], capture_output=True, text=True, timeout=45,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if fixture_run.returncode:
            return self._result("fail", "HDR GPU fixture failed.", returnCode=fixture_run.returncode,
                                output=fixture_run.stdout[-2000:], error=fixture_run.stderr[-2000:])
        # The unprofiled base executable verifies the actual heartbeat/EOF path
        # without requesting a color-policy change on any user's monitor.
        marker = subprocess.Popen([str(helper), str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(marker.stdout.read(1)), daemon=True).start()
            if ready.get(timeout=30) != b"1":
                return self._result("fail", "The HDR session helper did not initialize.")
            marker.stdin.write(b"1")
            marker.stdin.flush()
            time.sleep(.2)
            if marker.poll() is not None:
                return self._result("fail", "The HDR session helper exited before its heartbeat ended.")
        except queue.Empty:
            return self._result("fail", "The HDR session helper did not initialize within 30 seconds.")
        finally:
            marker.stdin.close()
            try:
                marker.wait(timeout=2)
            except subprocess.TimeoutExpired:
                marker.terminate()
                marker.wait(timeout=2)
            marker.stdout.close()
        if marker.returncode:
            return self._result("fail", "The HDR session helper did not shut down cleanly.", returnCode=marker.returncode)
        if status["state"] not in {"ready", "idle", "watching", "active"}:
            return self._result("warn", status["message"], integration=status, gpuFixturePassed=True, helperLifetimePassed=True)
        profiles = integration.profiles
        if not profiles or any(not Path(p["ExecutablePath"]).is_file() for p in profiles):
            return self._result("fail", "A per-monitor HDR executable or Gloam profile is missing.", integration=status)
        if len({p["AppName"] for p in profiles}) != len(profiles):
            return self._result("fail", "Multiple monitors share an HDR session executable.")
        host = runtime_status(self.server.config.lossless_scaling_exe_path)
        probe = host.get("hdrProbe") if host.get("available") else None
        if not self.server.state.is_scaling_active:
            return self._result("warn", "Profiles and executables are ready; start scaling to test the live HDR observer.",
                                integration=status, monitors=len(profiles))
        if not isinstance(probe, dict):
            return self._result("warn", "The running host has no HDR observer; update the bundled host and restart LS.", integration=status)
        if probe.get("error"):
            return self._result("fail", probe["error"], integration=status, probe=probe)
        from .gloam_integration import tick_ms
        fresh = 0 <= tick_ms() - int(probe.get("presentTick", 0)) < 3000
        if not fresh:
            return self._result("warn", "No fresh LS presentation was observed.", integration=status, probe=probe)
        if status["state"] == "active" and not status["helperRunning"]:
            return self._result("fail", "HDR was confirmed but its monitor helper is not running.", integration=status, probe=probe)
        if probe.get("colorSpace") == 1 and not status["confirmed"] and not probe.get("scans"):
            return self._result("warn", "scRGB presentation found; waiting for asynchronous HDR samples.", integration=status, probe=probe)
        return self._result("pass", "Live LS presentation telemetry and per-monitor Gloam provisioning are available.",
                            integration=status, probe=probe, monitors=len(profiles),
                            limitation="Gloam has no external acknowledgement API; a running marker proves the request, not its effective color policy.")

    def catalog(self) -> list[Dict]:
        return [
            {
                "id": test_id,
                "name": name,
                "dependencies": list(self.DEPENDENCIES.get(test_id, ())),
                "readOnly": test_id in self.READ_ONLY_TESTS,
            }
            for test_id, name, _function in self._tests()
        ]

    def _execution_plan(self, selected_test: Optional[str]) -> list[tuple[str, str, Callable[[], Dict]]]:
        tests = list(self._tests())
        by_id = {item[0]: item for item in tests}
        if selected_test is not None and selected_test not in by_id:
            raise ValueError(f"Unknown application test: {selected_test}")
        roots = [selected_test] if selected_test else [item[0] for item in tests]
        ordered: list[tuple[str, str, Callable[[], Dict]]] = []
        visited: set[str] = set()
        visiting: set[str] = set()

        def add(test_id: str) -> None:
            if test_id in visited:
                return
            if test_id in visiting:
                raise RuntimeError(f"Circular application-test dependency at {test_id}")
            if test_id not in by_id:
                raise RuntimeError(f"Application test dependency does not exist: {test_id}")
            visiting.add(test_id)
            for dependency in self.DEPENDENCIES.get(test_id, ()):
                add(dependency)
            visiting.remove(test_id)
            visited.add(test_id)
            ordered.append(by_id[test_id])

        for root in roots:
            add(root)
        return ordered

    @contextmanager
    def _sandbox(self, name: str):
        path = self._behavior_root / name
        path.mkdir(parents=True)
        yield str(path)

    def run(self, selected_test: Optional[str] = None) -> Dict:
        runtime = getattr(self.server.profile_manager, "managed_runtime", None)
        if runtime is not None:
            runtime.validate(Path(self.server.config.lossless_scaling_exe_path))
            if Path(self.server.ls_settings.path).resolve() != runtime.settings.resolve():
                raise RuntimeError("Diagnostics require the managed runtime's private Settings.xml")
        # Each button press must execute a fresh live workflow and collect new log deltas.
        self._live_scaling_results = None
        self._live_addon_result = None
        started = datetime.now(timezone.utc)
        stamp = started.strftime("%Y%m%dT%H%M%SZ")
        session = self.root / stamp
        suffix = 1
        while session.exists():
            session = self.root / f"{stamp}-{suffix}"
            suffix += 1
        session.mkdir(parents=True)
        self._behavior_root = session / ".behavior-sandbox"
        self._behavior_root.mkdir()
        results = []
        result_by_id: Dict[str, Dict] = {}
        initial_ls_running = bool(
            self.server.process_watcher
            and self.server.process_watcher.check_is_lossless_scaling_running()
        )
        for test_id, name, function in self._execution_plan(selected_test):
            logger.info("Diagnostic starting: %s (%s)", name, test_id)
            failed_dependencies = [
                dependency for dependency in self.DEPENDENCIES.get(test_id, ())
                if result_by_id.get(dependency, {}).get("status") == "fail"
            ]
            if failed_dependencies and test_id not in self.ALWAYS_RUN_AFTER_DEPENDENCIES:
                result = self._result(
                    "fail",
                    "Not run because required setup tests failed: " + ", ".join(failed_dependencies),
                    skipped=True,
                    failedDependencies=failed_dependencies,
                )
            else:
                try:
                    result = function()
                except Exception as error:  # A broken diagnostic must remain visible.
                    result = self._result(
                        "fail", f"Diagnostic raised {type(error).__name__}: {error}",
                        traceback=traceback.format_exc(),
                    )
            if test_id in self.LS_MUTATING_TESTS and not result.get("details", {}).get("skipped"):
                isolation_reset = self._reset_lossless_folder(initial_ls_running)
                result.setdefault("details", {})["postTestFolderReset"] = isolation_reset
                if isolation_reset["status"] == "fail":
                    result["status"] = "fail"
                    result["summary"] += " The post-test Lossless Scaling folder reset failed."
            result.update({"id": test_id, "name": name})
            logger.log(logging.ERROR if result["status"] == "fail" else logging.WARNING if result["status"] == "warn" else logging.INFO,
                       "Diagnostic %s [%s]: %s", test_id, result["status"], result.get("summary", ""))
            results.append(result)
            result_by_id[test_id] = result
            (session / f"{test_id}.log").write_text(
                json.dumps(result, indent=2, default=str), encoding="utf-8"
            )

        reset_result = (
            self._result("pass", "Read-only diagnostic; Lossless Scaling was not reset.")
            if selected_test in self.READ_ONLY_TESTS
            else self._reset_lossless_folder(initial_ls_running)
        )
        reset_result.update({"id": "environment_reset", "name": "Lossless Scaling folder reset"})
        results.append(reset_result)
        (session / "environment_reset.log").write_text(
            json.dumps(reset_result, indent=2, default=str), encoding="utf-8"
        )

        shutil.rmtree(self._behavior_root, ignore_errors=True)

        counts = {key: sum(item["status"] == key for item in results) for key in ("pass", "warn", "fail")}
        manifest = {
            "schemaVersion": 1,
            "generatedAt": started.isoformat(),
            "application": "Lossless Scaling Companion",
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "frozenBuild": bool(getattr(sys, "frozen", False)),
                "simulationMode": bool(self.server.state.simulation_mode),
                "managedRuntime": ({
                    "sourceExecutable": self._path(self.server.config.lossless_source_exe_path),
                    "managedExecutable": self._path(self.server.config.lossless_scaling_exe_path),
                    "privateSettings": self._path(runtime.settings),
                    "launchIsolationRequired": True,
                } if runtime is not None else None),
            },
            "counts": counts,
            "selectedTest": selected_test,
            "executedTests": [item["id"] for item in results],
            "results": results,
        }
        (session / "summary.json").write_text(
            json.dumps(manifest, indent=2, default=str), encoding="utf-8"
        )
        summary_lines = [
            "# LS Companion application diagnostics",
            "",
            f"Generated: {manifest['generatedAt']}",
            f"Result: {counts['pass']} passed, {counts['warn']} warnings, {counts['fail']} failed",
            "",
        ]
        summary_lines.extend(
            f"- [{item['status'].upper()}] {item['name']}: {item['summary']}"
            for item in results
        )
        (session / "README.md").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
        runtime_log = self.server.profile_manager.config_dir / "logs" / "companion.log"
        if runtime_log.is_file():
            try:
                with runtime_log.open("rb") as stream:
                    stream.seek(0, os.SEEK_END)
                    stream.seek(max(0, stream.tell() - 256 * 1024))
                    tail = self._path(stream.read().decode("utf-8", errors="replace"))
                (session / "companion-runtime.log").write_text(tail, encoding="utf-8")
            except OSError as error:
                (session / "runtime-log-unavailable.txt").write_text(type(error).__name__, encoding="utf-8")
        archive = self.root / f"ls-companion-diagnostics-{session.name}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(session.iterdir()):
                self._archive_file(bundle, path, f"ls-companion-diagnostics/{path.name}")
        return {
            "type": "DIAGNOSTICS_RESULT",
            "running": False,
            "generatedAt": manifest["generatedAt"],
            "counts": counts,
            "results": results,
            "selectedTest": selected_test,
            "availableTests": self.catalog(),
            "directory": self._path(session),
            "archiveName": archive.name,
            "archivePath": str(archive.resolve()),
        }

    def _reset_lossless_folder(self, should_be_running: bool) -> Dict:
        """Restore all companion-owned deployment destinations to their originals."""
        exe_value = self.server.config.lossless_scaling_exe_path
        executable = Path(exe_value) if exe_value else None
        if not executable or not executable.is_file():
            return self._result(
                "warn", "LosslessScaling.exe is unavailable; no managed folder reset was possible."
            )
        stopped = True
        restarted = not should_be_running
        manifest = None
        try:
            if self.server.state.is_scaling_active:
                self.server.automation.set_scaling(
                    False, reason="experimental_environment_reset", force=True,
                    park_runtime_on_stop=False,
                )
            self._ensure_lossless_stopped(purpose="folder reset")
            stopped = not self.server.process_watcher.check_is_lossless_scaling_running()
            if not stopped:
                raise RuntimeError("Lossless Scaling could not be stopped for folder reset")
            for attempt in range(3):
                try:
                    manifest = self.server.automation.deployment_manager.apply(
                        profile_id=None,
                        lossless_scaling_exe=str(executable),
                        files=[],
                    )
                    break
                except OSError as error:
                    if getattr(error, "winerror", None) not in {5, 32, 33} or attempt == 2:
                        raise
                    logger.warning(
                        "Folder reset hit a locked file; re-stopping LS and retrying (%d/3)",
                        attempt + 1,
                    )
                    time.sleep(2.0)
                    self._ensure_lossless_stopped(purpose="folder reset")
            self.server.state.current_active_profile = None
            self.server.process_watcher.invalidate_foreground_cache()
            if should_be_running:
                restarted = self.server.process_watcher.launch_lossless_scaling(force=True)
            remaining = (manifest or {}).get("files", [])
            passed = stopped and restarted and not remaining
            return self._result(
                "pass" if passed else "fail",
                "Managed add-on files were removed, original files restored, and the prior LS running state restored."
                if passed else "The Lossless Scaling folder reset did not fully complete.",
                directory=self._path(executable.parent),
                managedFilesRemaining=len(remaining),
                priorRunningState=should_be_running,
                stopped=stopped,
                restarted=restarted,
            )
        except Exception as error:
            return self._result(
                "fail", f"Lossless Scaling folder reset failed: {error}",
                directory=self._path(executable.parent),
                priorRunningState=should_be_running,
                traceback=traceback.format_exc(),
            )

    def _configuration(self) -> Dict:
        config = self.server.config
        round_trip = type(config).model_validate(config.model_dump())
        writable = os.access(self.server.profile_manager.config_dir, os.W_OK)
        status = "pass" if writable and round_trip == config else "fail"
        return self._result(status, "Settings validate and the configuration directory is writable." if status == "pass" else "Settings validation or configuration write access failed.", configFile=self._path(self.server.profile_manager.config_file), writable=writable)

    def _profile_integrity(self) -> Dict:
        profiles = self.server.config.profiles
        ids = [item.id.casefold() for item in profiles]
        defaults = [item for item in profiles if item.is_default]
        duplicate_ids = sorted({item for item in ids if ids.count(item) > 1})
        duplicate_names = sorted({item.name for item in profiles if sum(other.name.casefold() == item.name.casefold() for other in profiles) > 1})
        untargeted = [item.id for item in profiles if not item.is_default and not (item.target_domain or item.target_process or item.target_processes or item.target_executable_path or item.target_executable_paths)]
        failures = []
        if len(defaults) != 1:
            failures.append(f"expected exactly one default profile, found {len(defaults)}")
        if duplicate_ids:
            failures.append("duplicate profile IDs")
        if self.server.config.active_profile_id and not self.server.profile_manager.get_profile_by_id(self.server.config.active_profile_id):
            failures.append("active profile ID does not exist")
        status = "fail" if failures else "warn" if duplicate_names or untargeted else "pass"
        summary = "; ".join(failures) if failures else ("Profile data has warnings." if status == "warn" else "Exactly one default profile and all profile identities are valid.")
        return self._result(status, summary, profileCount=len(profiles), defaultProfiles=[{"id": p.id, "name": p.name} for p in defaults], duplicateIds=duplicate_ids, duplicateNames=duplicate_names, profilesWithoutTargets=untargeted, activeProfileId=self.server.config.active_profile_id)

    def _profile_matching(self) -> Dict:
        failures = []
        checked = []
        for profile in self.server.config.profiles:
            if profile.is_default:
                continue
            process = profile.target_process or next(iter(profile.target_processes), None)
            executable = profile.target_executable_path or next(iter(profile.target_executable_paths), None)
            matched = self.server.profile_manager.match_target_profile(process_name=process, domain=profile.target_domain, executable_path=executable)
            checked.append({"profile": profile.id, "matched": matched.id if matched else None})
            if (process or executable or profile.target_domain) and (not matched or matched.id != profile.id):
                failures.append(profile.id)
        return self._result("fail" if failures else "pass", "Every configured target resolves to its intended profile." if not failures else "One or more profile targets resolve incorrectly.", checked=checked, failures=failures)

    def _profile_persistence_behavior(self) -> Dict:
        manager = self.server.profile_manager
        profile_id = f"experimental-profile-test-{uuid.uuid4().hex}"
        original_active_id = manager.config.active_profile_id
        created = edited = deleted = False
        try:
            profile = Profile(
                id=profile_id,
                name="Experimental Profile Save Test",
                target_process="LSBenchmark.exe",
                auto_scale=True,
                custom_notes="create-pass",
            )
            manager.add_or_update_profile(profile)
            reloaded = ProfileManager(manager.config_dir)
            stored = reloaded.get_profile_by_id(profile_id)
            created = bool(stored and stored.custom_notes == "create-pass" and stored.auto_scale)

            profile.name = "Experimental Profile Edit Test"
            profile.custom_notes = "edit-pass"
            manager.add_or_update_profile(profile)
            reloaded = ProfileManager(manager.config_dir)
            stored = reloaded.get_profile_by_id(profile_id)
            matched = reloaded.match_target_profile(process_name="lsbenchmark.exe")
            edited = bool(
                stored
                and stored.name == "Experimental Profile Edit Test"
                and stored.custom_notes == "edit-pass"
                and matched
                and matched.id == profile_id
            )
        finally:
            deleted = manager.delete_profile(profile_id) or manager.get_profile_by_id(profile_id) is None
            manager.config.active_profile_id = original_active_id
            manager.save_config()
        absent_after_reload = ProfileManager(manager.config_dir).get_profile_by_id(profile_id) is None
        passed = created and edited and deleted and absent_after_reload
        return self._result(
            "pass" if passed else "fail",
            "A profile was created, edited, matched, deleted, and verified through real settings reloads."
            if passed else "The real profile create/edit/delete persistence cycle failed.",
            createdAndReloaded=created,
            editedAndReloaded=edited,
            caseInsensitiveMatch=edited,
            deletedAndReloaded=deleted and absent_after_reload,
            configFile=self._path(manager.config_file),
        )

    def _lossless_installation(self) -> Dict:
        value = self.server.config.lossless_scaling_exe_path
        path = Path(value) if value else None
        valid = bool(path and path.is_file() and path.name.casefold() == "losslessscaling.exe")
        running = bool(self.server.state.lossless_scaling_running)
        return self._result("pass" if valid else "fail", "LosslessScaling.exe is configured and present." if valid else "The configured LosslessScaling.exe is missing or invalid.", path=self._path(value), exists=bool(path and path.exists()), running=running)

    def _lossless_settings(self) -> Dict:
        path = self.server.ls_settings.path
        data = self.server.ls_settings.read()
        profiles = data.get("profiles", []) if isinstance(data, dict) else []
        default = next((item for item in profiles if str(item.get("Title", "")).casefold() == "default"), None)
        status = "pass" if path.is_file() and profiles else "fail"
        sanitized_profiles = [
            {
                "index": index,
                "settings": {
                    key: self._path(value)
                    for key, value in profile.items()
                    if key not in {"Title", "Path"}
                },
            }
            for index, profile in enumerate(profiles)
        ]
        return self._result(
            status,
            "Settings.xml parses and contains native profiles."
            if status == "pass"
            else "Settings.xml is missing, unreadable, or contains no profiles.",
            path=self._path(path),
            nativeProfileCount=len(profiles),
            defaultProfileFound=bool(default),
            backupFound=self.server.ls_settings.initial_backup_path.is_file(),
            nativeAutoScaleEnabled=self.server.ls_settings.native_auto_scale_enabled(),
            nativeProfileSchemas=sanitized_profiles,
        )

    def _autoscale(self) -> Dict:
        config = self.server.config
        enabled_profiles = [p.id for p in config.profiles if p.auto_scale]
        problems = []
        if not config.disable_native_auto_scale:
            problems.append("automatic profile scaling is disabled globally")
        if config.lossless_control_configured and self.server.ls_settings.native_auto_scale_enabled() is True:
            problems.append("Lossless Scaling native Auto Scale is still enabled")
        if not enabled_profiles:
            problems.append("no profile has automatic scaling enabled")
        native_hotkey = self.server.ls_settings.read_hotkey()
        hotkey = native_hotkey.model_dump() if native_hotkey else None
        if not hotkey:
            problems.append("Lossless Scaling activation hotkey was not detected")
        status = "pass" if not problems else "fail"
        return self._result(status, "Autoscale prerequisites are configured." if not problems else "; ".join(problems), globallyEnabled=config.disable_native_auto_scale, controlConfigured=config.lossless_control_configured, enabledProfiles=enabled_profiles, losslessHotkey=hotkey, watcherAvailable=self.server.process_watcher is not None)

    def _autoscale_behavior(self) -> Dict:
        return self._live_scaling_result("autoscale")

    def _hotkey_override_behavior(self) -> Dict:
        return self._live_scaling_result("hotkey_override")

    def _lossless_scaling_log_behavior(self) -> Dict:
        return self._live_scaling_result("lossless_log")

    def _reshade_runtime_behavior(self) -> Dict:
        deployment = self._live_addon_deployment_behavior()
        attempts = [
            item for item in deployment.get("details", {}).get("testedProfiles", [])
            if "reshade" in str(item.get("profile") or "").casefold()
        ]
        if not attempts:
            return self._result(
                "warn", "No installed ReShade package was available for the live run.",
                selected=False, attempts=[],
            )
        passed = all(item.get("status") == "pass" for item in attempts)
        return self._result(
            "pass" if passed else "fail",
            "ReShade was deployed and produced fresh runtime evidence while scaling the benchmark."
            if passed else "ReShade was deployed, but its live scaling or runtime confirmation failed.",
            selected=True,
            attempts=attempts,
        )

    def _proxy_runtime_behavior(self, profile_fragment: str, label: str) -> Dict:
        deployment = self._live_addon_deployment_behavior()
        attempts = [
            item for item in deployment.get("details", {}).get("testedProfiles", [])
            if profile_fragment in str(item.get("profile") or "").casefold()
        ]
        if not attempts:
            return self._result(
                "warn", f"No complete installed {label} stack was available for the live run.",
                selected=False, attempts=[],
            )
        passed = all(item.get("status") == "pass" for item in attempts)
        return self._result(
            "pass" if passed else "fail",
            f"{label} deployed, loaded its expected modules, and produced fresh runtime evidence."
            if passed else f"{label} failed deployment, module-load, scaling, or runtime evidence checks.",
            selected=True, attempts=attempts,
        )

    def _proxy_reshade_behavior(self) -> Dict:
        return self._proxy_runtime_behavior("echo-reshade", "Echo Add-on Manager + ReShade")

    def _proxy_neural_render_behavior(self) -> Dict:
        return self._proxy_runtime_behavior("echo-neural", "Echo Add-on Manager + Neural Rendering")

    @staticmethod
    def _wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.2) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False

    def _installed_addon_profiles(self) -> list[Profile]:
        """Build executable profiles for every installed production add-on recipe."""
        packages: Dict[str, Dict] = {}
        for package in self.server.asset_store.list_packages():
            provider = str(package.get("provider") or "")
            current = packages.get(provider)
            if current is None or addon_version_key(package.get("version")) > addon_version_key(current.get("version")):
                packages[provider] = package

        def base(label: str) -> Profile:
            return self._live_test_profile(label)

        profiles: list[Profile] = []
        manager = packages.get("ls-addon-manager")
        reshade = packages.get("reshade")
        special_k = packages.get("special-k")

        if manager:
            profile = base("echo-manager")
            profiles.append(profile)
        if manager and reshade:
            profile = base("echo-reshade")
            profile.graphics.reshade.enabled = True
            profile.graphics.reshade.version = str(reshade.get("version") or "") or None
            profile.reshade = ReshadeConfig(enabled=True, menu_proxy_enabled=True)
            profiles.append(profile)
        if special_k:
            profile = base("special-k")
            profile.graphics.special_k.enabled = True
            profile.graphics.special_k.version = str(special_k.get("version") or "") or None
            profiles.append(profile)
        if manager:
            runtime = next(
                (
                    item for item in self.server.asset_store.list_imports()
                    if str(item.get("filename") or "").casefold() == "nvngx_dlssnr.dll"
                    and item.get("architecture") == "x64"
                ),
                None,
            )
            if runtime:
                profile = base("echo-neural")
                profile.graphics.neural_render.implementation = "lsp_neural_render"
                profile.graphics.neural_render.runtime_asset_sha256 = str(runtime["sha256"])
                profile.addon_config["addons"]["DLSSNR02"] = {"_enabled": True, "scalePercent": "50"}
                profiles.append(profile)
        return profiles

    def _nr_reproduction_profile(self) -> Profile:
        profiles = self._installed_addon_profiles()
        profile = next((profile for profile in profiles
                        if profile.graphics.neural_render.implementation == "lsp_neural_render"), None)
        if profile is None:
            raise ValueError("Install the Companion add-on manager and download NVIDIA Neural Rendering in Add-ons or import the x64 nvngx_dlssnr.dll runtime before running the NR benchmark reproduction.")
        reshade = next((item for item in profiles if item.graphics.reshade.enabled), None)
        if reshade is None:
            raise ValueError("Install ReShade before running the HDR DLSS5 NR + ReShade benchmark reproduction.")
        profile.graphics.reshade.enabled = True
        profile.graphics.reshade.version = reshade.graphics.reshade.version
        profile.reshade = ReshadeConfig(enabled=True, menu_proxy_enabled=True)
        profile.name = "Experimental Live DLSS5 NR + ReShade capture reproduction"
        profile.native_scaling_settings.update({
            "FrameGeneration": "LSFG3", "CaptureApi": "WGC",
            "HdrSupport": "true", "ScalingType": "Off",
        })
        profile.addon_config["addons"]["DLSSNR02"]["_enabled"] = True
        return profile

    def _apply_nr_reproduction_settings(self, profile: Profile) -> None:
        native = self.server.ls_settings.get_profile(profile.lossless_profile_title)
        title = native.get("Title") if native else None
        if not title or not self.server.ls_settings.update_profile(title, profile.native_scaling_settings, backup=False):
            raise RuntimeError("The NR reproduction's native LSFG 3/HDR/Scaling Off settings could not be applied")

    def _live_test_profile(self, label):
        """Inherit routing intent, never the default profile's expensive addons."""
        default = next((item for item in self.server.config.profiles if item.is_default), None)
        profile = Profile(id=f"experimental-live-{label}-{uuid.uuid4().hex}",
                          name=f"Experimental Live {label}",
                          lossless_profile_title=default.lossless_profile_title if default else None,
                          addon_config={"global": {}, "addons": {}})
        if default:
            for field in ("preferred_gpu_device_id", "preferred_gpu_name", "output_display_device_id", "output_display_name"):
                setattr(profile, field, getattr(default, field))
            profile.native_scaling_settings = {key: value for key, value in default.native_scaling_settings.items()
                                               if key in {"PreferredGpuId", "OutputDisplayId"}}
        return profile

    def _require_stopped_for_deployment(self):
        """Never restore DLLs or Settings.xml while LS still holds them open."""
        watcher = self.server.process_watcher
        if watcher.check_is_lossless_scaling_running() and not watcher.stop_lossless_scaling():
            raise RuntimeError("Lossless Scaling could not be stopped; DLL/settings restoration was not attempted")
        if watcher.check_is_lossless_scaling_running():
            raise RuntimeError("Lossless Scaling restarted during cleanup; DLL/settings restoration was not attempted")

    def _ensure_lossless_stopped(self, *, purpose: str, timeout: float = 20.0) -> None:
        """Stop LS and poll until no process remains; force-kill stragglers.

        stop_lossless_scaling() already terminates then kills (we run
        elevated), but teardown/AV can lag behind its return. Poll until the
        exe path is truly gone so locked-DLL replaces do not WinError 5.
        """
        watcher = self.server.process_watcher
        deadline = time.monotonic() + timeout
        while True:
            if not watcher.check_is_lossless_scaling_running():
                return
            watcher.stop_lossless_scaling()
            if not watcher.check_is_lossless_scaling_running():
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Lossless Scaling could not be stopped for {purpose}"
                )
            logger.warning(
                "Lossless Scaling still present; re-killing before %s", purpose
            )
            time.sleep(0.5)

    def _live_addon_deployment_behavior(self) -> Dict:
        if self._live_addon_result is None:
            self._live_addon_result = self._run_live_addon_deployment_behavior()
        return self._live_addon_result

    def _run_live_addon_deployment_behavior(self, profiles: Optional[list[Profile]] = None,
                                          *, capture_neural_trace: bool = False) -> Dict:
        exe_value = self.server.config.lossless_scaling_exe_path
        executable = Path(exe_value) if exe_value else None
        if not executable or not executable.is_file():
            return self._result("fail", "LosslessScaling.exe is required for live add-on deployment.")
        profiles = self._installed_addon_profiles() if profiles is None else profiles
        if not profiles:
            return self._result("warn", "No installed add-on packages were available for live deployment.")

        manager = self.server.automation.deployment_manager
        previous = self.server.state.current_active_profile
        auto_scale_was_enabled = self.server.state.auto_scale_enabled
        benchmark_was_active = self.server.state.benchmark_mode_active
        addon_manager_was_enabled = self.server.config.addon_manager_enabled
        addon_manager_config_was_enabled = bool(getattr(getattr(self.server.config, "addon_manager", None), "enabled", True))
        was_running = self.server.process_watcher.check_is_lossless_scaling_running()
        settings_path = self.server.ls_settings.path
        from .managed_runtime import assert_private_settings
        assert_private_settings(settings_path)
        settings_bytes = settings_path.read_bytes() if settings_path.is_file() else None
        checks = []
        failures = []
        workload_process: Optional[subprocess.Popen] = None
        try:
            from scripts.benchmark_lossless_scaling import find_largest_window, focus_window
            from .ls_inspector import LosslessScalingInspector

            workload = self.server._embedded_benchmark_executable()
            if not workload or not Path(workload).is_file():
                raise RuntimeError("the bundled LSBenchmark.exe is unavailable")
            # Live Echo recipes require the manager regardless of the saved
            # user setting. Force it in memory for the run; restored below.
            self.server.config.addon_manager_enabled = True
            try:
                self.server.config.addon_manager.enabled = True
            except Exception:
                pass
            # Keep the foreground watcher from racing this explicitly controlled
            # start/stop cycle and immediately reactivating scaling after stop.
            self.server.state.auto_scale_enabled = False
            self._claim_benchmark()
            if self.server.state.is_scaling_active:
                self.server.automation.set_scaling(
                    False, reason="experimental_addon_test_setup", force=True,
                    park_runtime_on_stop=False,
                )
            workload_process = subprocess.Popen(
                [str(workload), "--duration", "300"], cwd=str(Path(workload).parent)
            )
            hwnd = find_largest_window(workload_process.pid, timeout=12.0)
            if not focus_window(hwnd):
                raise RuntimeError("Windows did not grant the benchmark foreground ownership")
            if was_running:
                try:
                    self._ensure_lossless_stopped(purpose="live deployment")
                except RuntimeError as error:
                    raise RuntimeError(f"Lossless Scaling could not be stopped for live deployment: {error}")
            for profile in profiles:
                attempt = {"profile": profile.name, "status": "fail", "files": []}
                lossless_delta: Dict[str, str] = {}
                runtime_delta: Dict[str, str] = {}
                runtime_errors: List[str] = []
                runtime_evidence = {
                    "proxyStarted": False,
                    "addonManagerStarted": False,
                    "reshadeBridgeInitialized": False,
                    "neuralEngineReady": False,
                    "neuralModelPrepared": False,
                    "neuralTapObserved": False,
                }
                loaded_modules: List[str] = []
                module_inspection_error: Optional[str] = None
                runtime_checks: Dict = {}
                host_telemetry: Dict = {}
                try:
                    if self.server.process_watcher.check_is_lossless_scaling_running():
                        try:
                            self._ensure_lossless_stopped(purpose="add-on test rotation")
                        except RuntimeError as error:
                            raise RuntimeError(f"Lossless Scaling could not be stopped between add-on tests: {error}")
                    if capture_neural_trace:
                        attempt["requestedNativeSettings"] = dict(profile.native_scaling_settings)
                        self._apply_nr_reproduction_settings(profile)
                    route = self.server.automation._desired_gpu_route(profile, hwnd)
                    attempt["requestedGpuRoute"] = route
                    route_args = (profile.lossless_profile_title, int(route.get("lsGpuId", 0)), int(route.get("lsDisplayId", 0)))
                    if self.server.ls_settings.gpu_route_changes_required(*route_args) and not self.server.ls_settings.update_gpu_route(*route_args):
                        raise RuntimeError("Diagnostic GPU route could not be applied")
                    plan = self.server.automation.resolve_deployment_files(profile)
                    manifest = manager.apply(
                        profile_id=profile.id,
                        lossless_scaling_exe=str(executable),
                        files=plan,
                    )
                    file_checks = []
                    for item in manifest.get("files", []):
                        destination = executable.parent / item["relative_path"]
                        actual = AssetStore.sha256(destination) if destination.is_file() else None
                        good = actual == item.get("deployed_sha256")
                        file_checks.append({
                            "path": self._path(destination),
                            "role": item.get("role"),
                            "sourcePackage": item.get("source_package"),
                            "expectedSha256": item.get("deployed_sha256"),
                            "actualSha256": actual,
                            "verified": good,
                        })
                    attempt["files"] = file_checks
                    if not plan:
                        raise RuntimeError(
                            "deployment plan resolved 0 files; the Echo Add-on Manager package "
                            "or its lossless-scaling-deployment.json is missing, so this Echo "
                            "recipe has nothing to deploy"
                        )
                    if not all(item["verified"] for item in file_checks):
                        raise RuntimeError("one or more deployed files failed destination verification")

                    log_inspector = LosslessScalingInspector(
                        settings_xml_path=self.server.config.lossless_settings_xml_path,
                        lossless_exe_path=str(executable),
                    )
                    active_log = log_inspector._find_log_file()
                    log_paths = [active_log] if active_log else []
                    log_snapshot = self._log_snapshot(log_paths)
                    runtime_paths = self._runtime_log_paths(executable.parent)
                    runtime_snapshot = self._log_snapshot(runtime_paths)
                    if not self.server.process_watcher.launch_lossless_scaling(force=True):
                        raise RuntimeError("Lossless Scaling could not launch with the deployed recipe")
                    # Process creation precedes global-hotkey and injected
                    # add-on initialization on slower installations.
                    time.sleep(1.5)
                    focus_window(hwnd)
                    self.server.state.current_active_profile = profile
                    self.server.state.diagnostic_scaling_target = (workload_process.pid, hwnd, profile.id)
                    activation_attempts = 1
                    scaled = self.server.automation.set_scaling(
                        True,
                        profile,
                        reason=f"experimental_addon_test:{profile.id}",
                        force=True,
                        target_pid=workload_process.pid,
                        target_hwnd=hwnd,
                        park_runtime_on_stop=False,
                    )
                    active_observed = scaled and self._wait_until(
                        lambda: bool(log_inspector.inspect_current_scaling_target().is_active), 5.0
                    )

                    # Add-ons can initialize several seconds after LS reports
                    # scaling. Sample both the process module table and fresh
                    # logs while the presentation is still alive.
                    neural_render_selected = (
                        profile.graphics.neural_render.implementation == "lsp_neural_render"
                    )
                    reshade_selected = bool(
                        profile.graphics.reshade.enabled
                        or (profile.reshade and profile.reshade.enabled)
                    )
                    def addon_runtime_ready() -> bool:
                        nonlocal loaded_modules, module_inspection_error, runtime_evidence, runtime_checks, host_telemetry
                        loaded_modules, module_inspection_error = self._lossless_loaded_modules(executable)
                        current_paths = self._runtime_log_paths(executable.parent)
                        current_delta = self._log_delta(runtime_snapshot, current_paths)
                        runtime_evidence = self._runtime_log_evidence(current_delta)
                        if neural_render_selected:
                            host_telemetry = runtime_status(str(executable))
                        runtime_checks = self._addon_runtime_checks(
                            profile, executable.parent, manifest.get("files", []), loaded_modules,
                            current_delta, host_telemetry,
                        )
                        return all(runtime_checks.values())

                    addon_ready = self._wait_until(
                        addon_runtime_ready,
                        (30.0 if scaled else 5.0) if capture_neural_trace else (12.0 if active_observed else 2.0),
                        interval=0.4,
                    )
                    if capture_neural_trace:
                        attempt["captureTrace"] = self._collect_nr_capture_trace()
                        addon_ready = addon_runtime_ready()
                        active_observed = scaled and bool(log_inspector.inspect_current_scaling_target().is_active)
                    activation_control = dict(self.server.state.scaling_control_status)
                    activation_observation = log_inspector.inspect_current_scaling_target().to_dict()
                    stopped = self.server.automation.set_scaling(
                        False,
                        profile,
                        reason=f"experimental_addon_test_complete:{profile.id}",
                        force=True,
                        park_runtime_on_stop=False,
                    ) if scaled else False
                    time.sleep(0.3)
                    if active_log is None:
                        active_log = log_inspector._find_log_file()
                        if active_log:
                            log_paths = [active_log]
                    lossless_delta = self._log_delta(log_snapshot, log_paths)
                    current_runtime_paths = self._runtime_log_paths(executable.parent)
                    runtime_delta = self._log_delta(runtime_snapshot, current_runtime_paths)
                    runtime_errors = self._runtime_log_errors(runtime_delta)
                    runtime_evidence = self._runtime_log_evidence(runtime_delta)
                    actual_gpus = self._runtime_gpu_names(runtime_delta)
                    capture_gpu = host_telemetry.get("capture", {}) if capture_neural_trace else {}
                    if capture_gpu.get("captures", 0) > 0 and capture_gpu.get("adapter"):
                        # Device-creation log lines can describe a different GPU.
                        # Real capture telemetry identifies the frame source device.
                        actual_gpus = [str(capture_gpu["adapter"])]
                    requested_gpu = str(route.get("gpuName") or "")
                    gpu_matches = (requested_gpu.casefold() in {name.casefold() for name in actual_gpus}) if requested_gpu and actual_gpus else None
                    if capture_neural_trace and requested_gpu and not actual_gpus:
                        gpu_matches = False  # A requested GPU needs positive evidence.
                    gpu_mismatch_excused = bool(
                        not capture_neural_trace and gpu_matches is False and actual_gpus
                        and addon_ready and scaled and active_observed and stopped
                    )
                    gpu_route_note = (
                        "Requested GPU did not match the dispatch device, but scaling, taps, and stop all confirmed; "
                        "recorded as a routing warning, not a deployment failure."
                        if gpu_mismatch_excused else None
                    )
                    expected_proxy_version = None
                    reported_proxy_version = self._reported_lossless_proxy_version(runtime_delta)
                    proxy_version_matches = (
                        None
                        if not expected_proxy_version or not reported_proxy_version
                        else expected_proxy_version.casefold() == reported_proxy_version.casefold()
                    )
                    attempt.update({
                        "scalingConfirmed": scaled and active_observed,
                        "scalingControl": activation_control,
                        "scalingObservation": activation_observation,
                        "moduleInspectionPerformed": True,
                        "deactivationConfirmed": stopped,
                        "losslessLogFiles": [self._path(item) for item in lossless_delta],
                        "losslessLogTail": self._path("\n".join(lossless_delta.values())[-8000:]),
                        "runtimeLogFiles": [self._path(item) for item in runtime_delta],
                        "runtimeLogTail": self._path("\n".join(runtime_delta.values())[-8000:]),
                        "runtimeErrors": runtime_errors,
                        "runtimeEvidence": runtime_evidence,
                        "actualRuntimeGpuNames": actual_gpus,
                        "gpuRouteMatches": gpu_matches,
                        "loadedModules": [self._path(item) for item in loaded_modules],
                        "moduleInspectionError": module_inspection_error,
                        "addonRuntimeReady": addon_ready,
                        "runtimeChecks": runtime_checks,
                        "hostTelemetry": host_telemetry,
                        "activationAttempts": activation_attempts,
                        "expectedLosslessProxyVersion": expected_proxy_version,
                        "reportedLosslessProxyVersion": reported_proxy_version,
                        "losslessProxyVersionMatches": proxy_version_matches,
                        "losslessProxyVersionNote": (
                            "The runtime self-reported a different version. This can be a stale "
                            "embedded label and is recorded as evidence, not treated as a failure."
                            if proxy_version_matches is False else None
                        ),
                    })
                    runtime_confirmed = (
                        scaled and active_observed and stopped
                        and bool(runtime_delta) and not runtime_errors
                        and addon_ready and not module_inspection_error
                        and (gpu_matches is not False or gpu_mismatch_excused)
                        and (not capture_neural_trace or attempt["captureTrace"]["status"] == "pass")
                    )
                    if not runtime_confirmed:
                        hint = ""
                        if runtime_evidence.get("runtimeCrashed") and reshade_selected:
                            hint = (" Isolate with a ReShade-only recipe first (Echo disabled) and verify "
                                    "dxgi.dll/ReShade Bridge versions; d3d11 0xC0000005 indicates an "
                                    "incompatible ReShade + add-on load order, not a file-deploy fault.")
                        raise RuntimeError(
                            "deployment verified, but the scaling cycle or add-on runtime health check failed; "
                            f"scaled={scaled}, activeObserved={active_observed}, stopped={stopped}, "
                            f"runtimeLog={bool(runtime_delta)}, runtimeErrors={runtime_errors}, "
                            f"runtimeEvidence={runtime_evidence}, addonReady={addon_ready}, "
                            f"moduleInspectionError={module_inspection_error}"
                            f", requestedGpu={requested_gpu}, actualRuntimeGpus={actual_gpus}."
                            + hint
                        )
                    attempt["gpuRouteNote"] = gpu_route_note
                    attempt["status"] = "pass"
                except Exception as error:
                    attempt["error"] = str(error)
                    failures.append({"profile": profile.name, "error": str(error)})
                finally:
                    checks.append(attempt)
        except Exception as error:
            failures.append({"profile": "test setup", "error": str(error)})
        finally:
            self.server.state.diagnostic_scaling_target = None
            if workload_process and workload_process.poll() is None:
                workload_process.terminate()
                try:
                    workload_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    workload_process.kill()
            try:
                if self.server.state.is_scaling_active:
                    self.server.automation.set_scaling(
                        False, reason="experimental_addon_cleanup", force=True,
                        park_runtime_on_stop=False,
                    )
                self.server.process_watcher.stop_lossless_scaling()
            except Exception:
                pass
            try:
                self._require_stopped_for_deployment()
                if settings_bytes is not None:
                    settings_path.write_bytes(settings_bytes)
                restore_plan = (
                    self.server.automation.resolve_deployment_files(previous)
                    if previous else []
                )
                manager.apply(
                    profile_id=previous.id if previous else None,
                    lossless_scaling_exe=str(executable),
                    files=restore_plan,
                )
                self.server.state.current_active_profile = previous
            except Exception as error:
                failures.append({"profile": "restore", "error": str(error)})
            if was_running:
                self.server.process_watcher.launch_lossless_scaling(force=True)
            self.server.state.auto_scale_enabled = auto_scale_was_enabled
            self.server.state.benchmark_mode_active = benchmark_was_active
            self.server.config.addon_manager_enabled = addon_manager_was_enabled
            try:
                self.server.config.addon_manager.enabled = addon_manager_config_was_enabled
            except Exception:
                pass

        passed = bool(checks) and not failures
        return self._result(
            "pass" if passed else "fail",
            "Every installed add-on recipe was deployed, hash-verified, used for a logged benchmark scaling cycle, and the prior deployment was restored."
            if passed else "One or more live add-on deployments or the restoration failed.",
            losslessDirectory=self._path(executable.parent),
            testedProfiles=checks,
            failures=failures,
        )

    def _live_scaling_result(self, key: str) -> Dict:
        if self._live_scaling_results is None:
            self._live_scaling_results = self._run_live_scaling_workflow()
        return self._live_scaling_results[key]

    @staticmethod
    def _log_snapshot(paths: Iterable[Path]) -> Dict[Path, Dict[str, object]]:
        snapshot: Dict[Path, Dict[str, object]] = {}
        for path in paths:
            if not path.is_file():
                continue
            size = path.stat().st_size
            with path.open("rb") as stream:
                stream.seek(max(0, size - 256))
                tail = stream.read()
            snapshot[path] = {"size": size, "tail": tail}
        return snapshot

    @staticmethod
    def _log_delta(snapshot: Dict[Path, object], paths: Iterable[Path]) -> Dict[str, str]:
        output: Dict[str, str] = {}
        for path in paths:
            if not path.is_file():
                continue
            saved = snapshot.get(path, {"size": 0, "tail": b""})
            if isinstance(saved, dict):
                offset = int(saved.get("size") or 0)
                tail = bytes(saved.get("tail") or b"")
            else:  # Compatibility with older callers and archived tests.
                offset = int(saved or 0)
                tail = b""
            try:
                current_size = path.stat().st_size
                # Add-on loggers commonly truncate a log when LS restarts. Seeking
                # to the old (larger) offset would incorrectly report no output.
                if current_size < offset:
                    offset = 0
                elif offset and tail:
                    with path.open("rb") as binary:
                        binary.seek(max(0, offset - len(tail)))
                        if binary.read(len(tail)) != tail:
                            offset = 0
                with path.open("r", encoding="utf-8", errors="ignore") as stream:
                    stream.seek(offset)
                    text = stream.read()
                if text:
                    output[str(path)] = text[-12000:]
            except OSError:
                continue
        return output

    @staticmethod
    def _runtime_log_errors(logs: Dict[str, str]) -> List[str]:
        """Return explicit fatal add-on states, not NGX's fallback-path warnings."""
        patterns = (
            r"NrEngine FAILED:",
            r"\bDISABLED:",
            r"\[(?:FATAL|PANIC)\]",
            r"\[ERROR\]\s*\[Crash\]\s*(?:unhandled exception|code\s+0x[0-9a-f]+)",
        )
        findings: List[str] = []
        for path, content in logs.items():
            for line in content.splitlines():
                if any(re.search(pattern, line, re.IGNORECASE) for pattern in patterns):
                    findings.append(f"{Path(path).name}: {line.strip()}")
        return findings[-20:]

    @staticmethod
    def _runtime_gpu_names(logs: Dict[str, str]) -> List[str]:
        # A preflight/UI device is NOT proof of the GPU doing LSFG/model work.
        names = re.findall(r"dispatching device\s+\S+\s+on\s+(.+?)\s+\(LUID\s+[^)]+\)\s*->\s*TAPPED\b",
                           "\n".join(logs.values()), re.IGNORECASE)
        return sorted(set(name.strip() for name in names))

    @staticmethod
    def _addon_runtime_checks(profile, directory, files, loaded_modules, logs, telemetry=None) -> Dict[str, bool]:
        """Validate selected components against deployed paths, never system DLL names."""
        evidence = DiagnosticRunner._runtime_log_evidence(logs)
        checks = {"addonManagerStarted": evidence["addonManagerStarted"]}
        loaded = {str(Path(path).resolve()).casefold() for path in loaded_modules}
        reshade = bool(profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled))
        special_k = profile.graphics.special_k.enabled
        neural = profile.graphics.neural_render.implementation == "lsp_neural_render"
        for component, selected in (("reshade", reshade), ("special-k", special_k), ("neural", neural)):
            if not selected:
                continue
            paths = []
            for item in files:
                path = directory / item["relative_path"]
                source = str(item.get("source_package") or "")
                relative = path.relative_to(directory).as_posix().casefold()
                if path.suffix.casefold() == ".dll" and (
                    (component != "neural" and source.startswith(component + "/"))
                    or (component == "neural" and (
                        item.get("role") == "neural_runtime" or relative.startswith("addons/dlssnr02/")
                    ))
                ):
                    paths.append(path)
            checks[component + "ModulesLoaded"] = bool(paths) and all(
                str(path.resolve()).casefold() in loaded for path in paths
            )
        if reshade:
            checks["reshadeRuntimeInitialized"] = bool(re.search(
                r"(?:Successfully initialized|Initialized|Created|Recreated)\s+[^\r\n]*runtime\b|Successfully compiled\b",
                "\n".join(value for name, value in logs.items() if Path(name).name.casefold() == "reshade.log"),
                re.IGNORECASE,
            ))
        if special_k:
            checks["specialKRuntimeInitialized"] = any(
                re.search(r"\bSpecial\s*K\b", value, re.IGNORECASE)
                for name, value in logs.items() if Path(name).name.casefold() != "lsaddonmanager.log"
            )
        if neural:
            status = telemetry or {}
            addon = next((item for item in status.get("addons", []) if item.get("id") == "DLSSNR02"), {})
            metrics = status.get("metrics", {}).get("DLSSNR02", {})
            checks["neuralAddonHealthy"] = bool(
                status.get("available") and not status.get("startupError")
                and addon.get("loaded") and addon.get("enabled")
                and not addon.get("faulted") and not addon.get("error")
                and addon.get("level", 0) < 2
            )
            checks["neuralFramesProcessed"] = bool(
                metrics.get("accepted", 0) > 0 and metrics.get("model_ms", 0) > 0
                and status.get("capture", {}).get("captures", 0) > 0
            )
        return checks

    @staticmethod
    def _runtime_log_evidence(logs: Dict[str, str]) -> Dict[str, bool]:
        content = "\n".join(logs.values())
        proxy_match = bool(re.search(r"\bLosslessProxy\s+v?[^\s]+\s+starting", content, re.IGNORECASE))
        addon_started = bool(re.search(
            r"\bAddon Manager for Lossless Scaling\s+[^\s]+.*\sstarting",
            content,
            re.IGNORECASE,
        ))
        bridge = "LS Companion ReShade Bridge initialized" in content
        neural_ready = "NrEngine ready" in content
        neural_prepared = "Prepare:" in content
        taps = bool(re.search(
            r"(?:\btaps\s+[1-9]\d*\b|\btap\s+#[1-9]\d*\b)", content
        ))
        # The proxy is now hosted inside the add-on manager; a standalone
        # LosslessProxy banner is no longer emitted on every recipe.
        proxy_started = proxy_match or (addon_started and (bridge or neural_ready or taps))
        return {
            "proxyStarted": proxy_started,
            "addonManagerStarted": addon_started,
            "reshadeBridgeInitialized": bridge,
            "neuralEngineReady": neural_ready,
            "neuralModelPrepared": neural_prepared,
            "neuralTapObserved": taps,
            "runtimeCrashed": bool(re.search(r"\[ERROR\]\s*\[Crash\]", content, re.IGNORECASE)),
        }

    @staticmethod
    def _lossless_loaded_modules(executable: Path) -> tuple[List[str], Optional[str]]:
        """Inspect the real LS process while scaling, before injected DLLs unload."""
        from .adapter_report import configured_process
        try:
            instance = configured_process(executable)
            if not instance:
                return [], "Configured LosslessScaling.exe process was not found during module inspection"
            process = psutil.Process(instance[0])
            modules = sorted({str(item.path) for item in process.memory_maps(grouped=False)
                              if getattr(item, "path", None)}, key=str.casefold)
            if process.create_time() != instance[1] or configured_process(executable) != instance:
                return [], "Lossless Scaling restarted during module inspection"
            return modules, None
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError, ValueError) as error:
            return [], f"{type(error).__name__}: {error}"

    @staticmethod
    def _reported_lossless_proxy_version(logs: Dict[str, str]) -> Optional[str]:
        content = "\n".join(logs.values())
        match = re.search(r"\bLosslessProxy\s+v([^\s]+)\s+starting", content, re.IGNORECASE)
        return match.group(1).rstrip(".,;:") if match else None

    @staticmethod
    def _runtime_log_paths(lossless_directory: Path) -> List[Path]:
        """Return root and nested add-on logs without duplicating paths."""
        paths = [*lossless_directory.glob("*.log")]
        for logs_directory in (lossless_directory / "logs", lossless_directory / ".companion/components"):
            if logs_directory.is_dir():
                paths.extend(logs_directory.rglob("*.log"))
        return list(dict.fromkeys(paths))

    def _run_live_scaling_workflow(self) -> Dict[str, Dict]:
        results = {
            key: self._result("fail", "The live scaling workflow did not complete.")
            for key in ("autoscale", "hotkey_override", "lossless_log")
        }
        if self.server.state.simulation_mode:
            message = "Live tests cannot run while simulation mode is active."
            return {key: self._result("fail", message) for key in results}
        executable = Path(self.server.config.lossless_scaling_exe_path or "")
        workload = self.server._embedded_benchmark_executable()
        if not executable.is_file() or not workload or not Path(workload).is_file():
            message = "LosslessScaling.exe and the bundled LSBenchmark.exe are required."
            return {key: self._result("fail", message) for key in results}

        from scripts.benchmark_lossless_scaling import find_largest_window, focus_window

        manager = self.server.profile_manager
        config = manager.config
        original_profiles = [item.model_copy(deep=True) for item in config.profiles]
        original_fields = {
            "active_profile_id": config.active_profile_id,
            "disable_native_auto_scale": config.disable_native_auto_scale,
            "lossless_control_configured": config.lossless_control_configured,
            "override_lossless_hotkey": config.override_lossless_hotkey,
            "override_hotkey": config.override_hotkey.model_copy(deep=True),
            "global_hotkey": config.global_hotkey.model_copy(deep=True),
        }
        previous = self.server.state.current_active_profile
        auto_scale_was_enabled = self.server.state.auto_scale_enabled
        was_running = self.server.process_watcher.check_is_lossless_scaling_running()
        settings_path = self.server.ls_settings.path
        from .managed_runtime import assert_private_settings
        assert_private_settings(settings_path)
        settings_bytes = settings_path.read_bytes() if settings_path.is_file() else None
        # The server does not own the inspector directly; the production scaling probe
        # closes over it. Create the same inspector type for independent log evidence.
        from .ls_inspector import LosslessScalingInspector
        log_inspector = LosslessScalingInspector(
            settings_xml_path=config.lossless_settings_xml_path,
            lossless_exe_path=str(executable),
        )
        active_log = log_inspector._find_log_file()
        ls_paths = [active_log] if active_log else []
        ls_snapshot = self._log_snapshot(ls_paths)
        live_profile = self._live_test_profile("scale")
        live_profile.target_process = Path(workload).name
        live_profile.target_executable_path = str(Path(workload).resolve())
        live_profile.auto_scale = True
        default = next((item for item in config.profiles if item.is_default), None)
        if default and not live_profile.lossless_profile_title:
            live_profile.lossless_profile_title = default.lossless_profile_title

        process: Optional[subprocess.Popen] = None
        autoscale_ok = override_ok = active_seen = False
        hwnd = None
        benchmark_was_active = self.server.state.benchmark_mode_active
        try:
            # The workflow explicitly invokes foreground discovery below. The
            # normal monitor must not switch profiles during its setup/cleanup.
            self._claim_benchmark()
            if self.server.state.is_scaling_active:
                self.server.automation.set_scaling(False, reason="experimental_test_setup", force=True)
            config.disable_native_auto_scale = True
            self.server.state.auto_scale_enabled = True
            manager.add_or_update_profile(live_profile)
            process = subprocess.Popen(
                [str(workload), "--duration", "60"],
                cwd=str(Path(workload).parent),
            )
            hwnd = find_largest_window(process.pid, timeout=12.0)
            if not focus_window(hwnd):
                raise RuntimeError("Windows did not grant the benchmark foreground ownership")
            self.server.state.diagnostic_scaling_target = (process.pid, hwnd, live_profile.id)
            if not self.server.process_watcher.check_is_lossless_scaling_running():
                if not self.server.process_watcher.launch_lossless_scaling(force=True):
                    raise RuntimeError("Lossless Scaling could not be launched")
                focus_window(hwnd)

            self.server.process_watcher.invalidate_foreground_cache()
            self.server.process_watcher.check_foreground_and_update()
            autoscale_ok = self._wait_until(lambda: bool(self.server.state.is_scaling_active), 10.0)
            active_seen = autoscale_ok or self._wait_until(
                lambda: bool(log_inspector.inspect_current_scaling_target().is_active), 5.0
            )
            results["autoscale"] = self._result(
                "pass" if autoscale_ok else "fail",
                "Foreground detection selected the temporary profile and Lossless Scaling confirmed automatic activation."
                if autoscale_ok else "The real benchmark window did not automatically enter scaling.",
                workload=self._path(workload), pid=process.pid, hwnd=hwnd,
                activeProfileId=getattr(self.server.state.current_active_profile, "id", None),
                scalingControl=dict(self.server.state.scaling_control_status),
            )
            if autoscale_ok and self.server.state.is_scaling_active:
                health = self._route_health()
                results["autoscale"].setdefault("details", {})["routeHealth"] = health
                if health.get("checked") and not health.get("healthy"):
                    logger.error(
                        "Scaling is active but LS emits no frames (median %s fps); "
                        "the LS GPU map is likely wrong for this machine.",
                        health.get("medianFps"),
                    )

            if self.server.state.is_scaling_active:
                self.server.automation.set_scaling(
                    False, live_profile, reason="experimental_autoscale_complete", force=True,
                    park_runtime_on_stop=False,
                )
            # The autoscale portion is complete. Disable it while testing manual
            # override toggles so the watcher cannot undo the OFF transition.
            self.server.state.auto_scale_enabled = False
            config.override_lossless_hotkey = True
            config.override_hotkey = HotkeyConfig(modifiers=["ctrl", "shift"], key="f23")
            config.lossless_control_configured = True
            manager.save_config()
            controls_synced = self.server.process_watcher.enforce_helper_scaling_control()
            if self.server.hotkey_listener:
                self.server.hotkey_listener.refresh()
            registered = self._wait_until(
                lambda: bool(self.server.hotkey_listener and self.server.hotkey_listener._registered), 3.0
            )
            # Synchronizing the hidden native hotkey may restart LS. Let its
            # message loop register F24 before exercising the override.
            time.sleep(1.5)
            focus_window(hwnd)
            emitted = InputSimulator.trigger_hotkey(modifiers=["ctrl", "shift"], key="f23", hold_ms=80)
            override_on = emitted and self._wait_until(lambda: bool(self.server.state.is_scaling_active), 10.0)
            first_dispatch_complete = self._wait_until(
                lambda: not bool(
                    self.server.hotkey_listener
                    and self.server.hotkey_listener._callback_lock.locked()
                ),
                5.0,
            )
            # Give both the listener and Lossless Scaling time to release the
            # first chord before emitting the same override chord again.
            time.sleep(0.75)
            focus_window(hwnd)
            emitted_off = InputSimulator.trigger_hotkey(modifiers=["ctrl", "shift"], key="f23", hold_ms=80)
            override_off = emitted_off and self._wait_until(lambda: not self.server.state.is_scaling_active, 10.0)
            override_ok = controls_synced and registered and override_on and first_dispatch_complete and override_off
            results["hotkey_override"] = self._result(
                "pass" if override_ok else "fail",
                "The registered override hotkey activated and deactivated scaling through the real listener."
                if override_ok else "The real override-hotkey activation cycle failed.",
                nativeControlsSynchronized=controls_synced,
                listenerRegistered=registered,
                activationConfirmed=override_on,
                activationHandlerCompleted=first_dispatch_complete,
                deactivationConfirmed=override_off,
                scalingControl=dict(self.server.state.scaling_control_status),
            )

            time.sleep(0.5)
            if active_log is None:
                active_log = log_inspector._find_log_file()
                if active_log:
                    ls_paths = [active_log]
            ls_delta = self._log_delta(ls_snapshot, ls_paths)
            combined_ls = "\n".join(ls_delta.values())
            log_confirmed = active_seen and bool(combined_ls.strip())
            log_status = "pass" if log_confirmed else "warn" if active_seen else "fail"
            results["lossless_log"] = self._result(
                log_status,
                "A fresh Lossless Scaling log delta was captured after confirmed scaling."
                if log_confirmed else
                "Scaling was confirmed by the live overlay, but this Lossless Scaling build did not expose a core log file."
                if active_seen else "Scaling was not corroborated by either the live overlay or a fresh core log delta.",
                logFiles=[self._path(item) for item in ls_delta],
                activeStateObserved=active_seen,
                logTail=self._path(combined_ls[-12000:]),
            )

        except Exception as error:
            failure = f"Live scaling workflow raised {type(error).__name__}: {error}"
            for key, value in list(results.items()):
                if value["summary"] == "The live scaling workflow did not complete.":
                    results[key] = self._result("fail", failure, traceback=traceback.format_exc())
        finally:
            self.server.state.diagnostic_scaling_target = None
            try:
                if self.server.state.is_scaling_active:
                    self.server.automation.set_scaling(False, reason="experimental_test_cleanup", force=True)
            except Exception:
                pass
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            try:
                self.server.process_watcher.stop_lossless_scaling()
            except Exception:
                pass
            config.profiles = original_profiles
            for field, value in original_fields.items():
                setattr(config, field, value)
            manager.save_config()
            try:
                self._require_stopped_for_deployment()
                if settings_bytes is not None:
                    settings_path.write_bytes(settings_bytes)
                restored = next((item for item in config.profiles if previous and item.id == previous.id), None)
                plan = self.server.automation.resolve_deployment_files(restored) if restored else []
                self.server.automation.deployment_manager.apply(
                    profile_id=restored.id if restored else None,
                    lossless_scaling_exe=str(executable),
                    files=plan,
                )
                self.server.state.current_active_profile = restored
            except Exception as error:
                for value in results.values():
                    value.setdefault("details", {})["cleanupError"] = str(error)
                    value["status"] = "fail"
            if self.server.hotkey_listener:
                self.server.hotkey_listener.refresh()
            if was_running:
                self.server.process_watcher.launch_lossless_scaling(force=True)
            self.server.state.auto_scale_enabled = auto_scale_was_enabled
            self.server.state.benchmark_mode_active = benchmark_was_active
        return results

    def _process_windows(self) -> Dict:
        if not self.server.process_watcher:
            return self._result("fail", "Process watcher is unavailable.")
        processes = self.server.process_watcher.list_running_executables(visible_windows_only=True)
        foreground = self.server.process_watcher.get_foreground_window_info()
        return self._result("pass" if foreground else "warn", "Foreground-window and visible-process discovery responded." if foreground else "Visible processes were enumerated, but no foreground window was resolved.", visibleProcessCount=len(processes), foreground={"name": foreground.name, "pid": foreground.pid, "hwnd": foreground.hwnd, "path": self._path(foreground.exe_path)} if foreground else None)

    def _hotkeys(self) -> Dict:
        config = self.server.config
        listener = self.server.hotkey_listener
        running = bool(listener and getattr(listener, "_thread", None) and listener._thread.is_alive())
        overlay_required = config.overlay_indicator_enabled and any(config.overlay_hotkeys.values())
        requested = {name: item["binding"] for name, item in
                     dict(getattr(listener, "_overlay_actions", {}) or {}).items()}
        registered = dict(getattr(listener, "overlay_registered", {}) or {})
        unavailable = {name: binding for name, binding in requested.items()
                       if registered.get(name) != binding}
        if (config.override_lossless_hotkey or overlay_required) and not running:
            status, summary = "fail", "The hotkey listener required by scaling or overlay shortcuts is not running."
        elif unavailable:
            status, summary = "warn", "Some requested overlay shortcuts are not registered; registration may be pending or another application may own the keys."
        else:
            status, summary = "pass", "Hotkey listener and requested overlay registrations are ready. In-game delivery and ReShade menu interaction require a live check."
        return self._result(status, summary, overrideEnabled=config.override_lossless_hotkey,
            listenerRunning=running, globalHotkey=config.global_hotkey.model_dump(),
            overrideHotkey=config.override_hotkey.model_dump(), overlayEnabled=config.overlay_indicator_enabled,
            overlayHotkeys=dict(config.overlay_hotkeys), reshadeMenuHotkey=config.reshade_overlay_hotkey,
            overlayRequested=requested, overlayRegistered=registered, overlayUnavailable=unavailable)

    def _assets(self) -> Dict:
        packages = self.server.asset_store.list_packages()
        bad = []
        for package in packages:
            payload = Path(str(package.get("payload_path") or ""))
            if not payload.is_dir():
                bad.append(f"{package.get('provider')}/{package.get('version')}: payload missing")
                continue
            for item in package.get("files") or []:
                candidate = payload / str(item.get("relative_path") or "")
                if not candidate.is_file():
                    bad.append(f"{package.get('provider')}/{package.get('version')}: {candidate.name} missing")
        return self._result("fail" if bad else "pass", "Managed package payloads are present." if not bad else "Managed asset files are missing.", packageCount=len(packages), problems=bad)

    def _reshade(self) -> Dict:
        selected = [p for p in self.server.config.profiles if (p.graphics.reshade.enabled or (p.reshade and p.reshade.enabled))]
        checks, failures = [], []
        staged = None
        if selected and not any(
            item.get("provider") == "reshade"
            for item in self.server.asset_store.list_packages()
        ):
            try:
                staged = GraphicsSourceImporter(self.server.asset_store).stage(
                    "reshade", f"diagnostic-reshade-{uuid.uuid4().hex}"
                )
            except Exception as error:
                failures.append({
                    "profile": "setup",
                    "error": f"ReShade is selected but its detected installer could not be staged: {error}",
                })
        known = {item.id for item in self.server.config.reshade_profiles}
        exe = self.server.config.lossless_scaling_exe_path
        for profile in selected:
            try:
                plan = self.server.automation.resolve_deployment_files(profile)
                runtime_files = [item["relative_path"] for item in plan if str(item.get("source_package") or "").casefold().startswith("reshade/")]
                managed_id = profile.reshade.managed_profile_id if profile.reshade else None
                if managed_id and managed_id not in known:
                    raise RuntimeError(f"managed ReShade profile {managed_id!r} is missing")
                if not runtime_files:
                    raise RuntimeError("resolved injection plan contains no ReShade runtime")
                checks.append({"profile": profile.id, "runtimeFiles": runtime_files, "managedProfile": managed_id})
            except Exception as error:
                failures.append({"profile": profile.id, "error": str(error)})
        status = "fail" if failures else "pass" if selected else "warn"
        summary = "Every selected ReShade profile resolves to an injection plan." if status == "pass" else "ReShade is not selected by any profile." if status == "warn" else "One or more ReShade injection plans are invalid."
        return self._result(
            status, summary,
            selectedProfileCount=len(selected),
            stagedPackage=(staged or {}).get("version"),
            checks=checks,
            failures=failures,
        )

    def _reshade_lilium(self) -> Dict:
        """Collect Lilium source/deployment state and ReShade's actual compiler log."""
        exe_value = self.server.config.lossless_scaling_exe_path
        executable = Path(exe_value) if exe_value else None
        if not executable or not executable.is_file():
            return self._result("warn", "Lossless Scaling installation is unavailable.")
        root = executable.parent
        active = self.server.state.current_active_profile
        active_reshade_id = (
            active.reshade.managed_profile_id
            if active and active.reshade and active.reshade.enabled else None
        )
        managed = [
            profile for profile in self.server.config.reshade_profiles
            if profile.shaders.get("22")
        ]
        profiles = []
        missing = []
        for profile in managed:
            source_root = self.server.profile_manager.config_dir / "reshade-profiles" / profile.id / "packages" / "22"
            deployed_root = root / "reshade-shaders" / "LSCompanion" / profile.id / "packages" / "22"
            managed_files = {
                path.relative_to(source_root).as_posix(): path
                for path in source_root.rglob("*") if path.is_file()
            } if source_root.is_dir() else {}
            deployed_files = {
                path.relative_to(deployed_root).as_posix(): path
                for path in deployed_root.rglob("*") if path.is_file()
            } if deployed_root.is_dir() else {}
            missing_support = sorted(set(managed_files) - set(deployed_files)) if profile.id == active_reshade_id else []
            missing.extend(f"{profile.name}: support file {name}" for name in missing_support)
            shaders = []
            for name in profile.shaders["22"]:
                source = next(source_root.rglob(name), None) if source_root.is_dir() else None
                deployed = next(deployed_root.rglob(name), None) if deployed_root.is_dir() else None
                item = {
                    "shader": name,
                    "managedPresent": bool(source and source.is_file()),
                    "deployedPresent": bool(deployed and deployed.is_file()),
                }
                if source and source.is_file():
                    item["managedSha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
                if deployed and deployed.is_file():
                    item["deployedSha256"] = hashlib.sha256(deployed.read_bytes()).hexdigest()
                if not item["managedPresent"] or (profile.id == active_reshade_id and not item["deployedPresent"]):
                    missing.append(f"{profile.name}: {name}")
                elif profile.id == active_reshade_id and item["managedSha256"] != item["deployedSha256"]:
                    missing.append(f"{profile.name}: deployed {name} differs from managed source")
                shaders.append(item)
            profiles.append({
                "id": profile.id,
                "name": profile.name,
                "active": profile.id == active_reshade_id,
                "shaders": shaders,
                "managedPackageFiles": sorted(managed_files)[:200],
                "deployedPackageFiles": sorted(deployed_files)[:200],
                "missingSupportFiles": missing_support[:200],
            })

        logs = []
        for folder in (root, root / "logs"):
            if not folder.is_dir():
                continue
            for candidate in folder.iterdir():
                if candidate.is_file() and "reshade" in candidate.name.casefold() and candidate.suffix.casefold() == ".log":
                    logs.append(candidate)
        logs.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        log_evidence = []
        compile_errors = []
        lilium_mentions = 0
        for log in logs[:3]:
            with log.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                stream.seek(max(0, stream.tell() - 128 * 1024))
                content = stream.read().decode("utf-8", errors="replace")
            content = self._path(content)
            lines = content.splitlines()
            lilium_lines = [index for index, line in enumerate(lines) if "lilium" in line.casefold()]
            lilium_mentions += len(lilium_lines)
            for index in lilium_lines:
                context = lines[index:min(len(lines), index + 12)]
                if "successfully compiled" in lines[index].casefold():
                    continue
                if any(re.search(r"failed to compile|\berror\b|\berror [xX]\d+", line, re.IGNORECASE) for line in context[:2]):
                    shader = re.search(r"['\"]([^'\"]*lilium[^'\"]*\.fx)['\"]", lines[index], re.IGNORECASE)
                    shader_name = shader.group(1).replace("\\", "/").rsplit("/", 1)[-1].casefold() if shader else None
                    later_success = bool(shader_name and any(
                        "successfully compiled" in line.casefold() and shader_name in line.casefold()
                        for line in lines[index + 1:]
                    ))
                    owner = re.search(r"LSCompanion[/\\]([^/\\]+)[/\\]", lines[index], re.IGNORECASE)
                    compile_errors.append({"log": log.name, "shader": shader_name,
                                           "managedProfile": owner.group(1) if owner else None,
                                           "laterSuccessfulCompilation": later_success, "context": context})
            log_evidence.append({
                "file": self._path(log),
                "modifiedUtc": datetime.fromtimestamp(log.stat().st_mtime, timezone.utc).isoformat(),
                "tail": content,
            })

        ini = root / "ReShade.ini"
        ini_text = self._path(ini.read_text(encoding="utf-8", errors="replace")[:16000]) if ini.is_file() else None
        unresolved = [item for item in compile_errors if not item["laterSuccessfulCompilation"]]
        current_errors = [item for item in unresolved if item["managedProfile"] in (None, active_reshade_id)]
        status = "fail" if missing or (active_reshade_id and current_errors) else "warn" if compile_errors or not active_reshade_id or not lilium_mentions else "pass"
        summary = (
            "Lilium shader files or ReShade compilation errors were found."
            if status == "fail" else
            "Lilium appears in the ReShade runtime log with no nearby compile error."
            if status == "pass" else
            "Lilium has compiler errors on another or earlier runtime; later successful compilation was also recorded."
            if compile_errors and not unresolved else
            "Historical Lilium evidence was captured; no Lilium profile is active for a current compilation check."
            if not active_reshade_id and lilium_mentions else
            "Historical compiler errors were captured for another managed Lilium profile."
            if compile_errors and not current_errors else
            "No Lilium compilation evidence was found; activate lsc-sdr-to-hdr and reproduce scaling before rerunning this test."
        )
        return self._result(
            status, summary,
            activeManagedReshadeProfile=active_reshade_id,
            profiles=profiles,
            missingShaders=missing,
            compilationErrors=compile_errors[-20:],
            evidenceScope="active_profile" if active_reshade_id else "historical",
            reshadeIni=ini_text,
            logs=log_evidence,
        )

    def _reshade_move_behavior(self) -> Dict:
        with self._sandbox("reshade-move") as directory:
            root = Path(directory)
            (root / "LosslessScaling.exe").write_bytes(b"diagnostic")
            active = root / "ReShade.ini"
            preset = root / "DiagnosticPreset.ini"
            managed_dir = root / "managed"
            managed_dir.mkdir()
            managed = managed_dir / "ReShade.ini"
            original = "[GENERAL]\nCurrentPresetPath=old.ini\n"
            active.write_text(original, encoding="utf-8")
            preset.write_text("Techniques=Diagnostic@Diagnostic.fx\n", encoding="utf-8")
            managed.write_text("[INPUT]\nKeyOverlay=0,0,0,0\n", encoding="utf-8")
            original_preset = preset.read_bytes()
            swapped = ReshadeManager.swap_preset(str(active), str(preset))
            # ReShade edits a private copy; the source preset must stay intact.
            # Compare actual files, including Windows short/long path aliases.
            selection = configparser.ConfigParser(interpolation=None)
            preset_moved = False
            try:
                selection.read_string(active.read_text(encoding="utf-8"))
                selected = Path(selection["GENERAL"]["PresetPath"])
                preset_moved = (
                    selected.is_absolute()
                    and selected.resolve().is_relative_to((root / ".companion/reshade-presets").resolve())
                    and all(selected.samefile(selection["GENERAL"][key])
                            for key in ("CurrentPresetPath", "StartupPresetPath"))
                    and selected.read_bytes() == original_preset == preset.read_bytes()
                )
            except (configparser.Error, KeyError, OSError, ValueError):
                pass
            backup_preserved = active.with_suffix(".ini.bak").read_text(encoding="utf-8") == original
            managed_applied = ReshadeManager.apply_managed_config(str(active), str(managed))
            managed_matches = active.read_text(encoding="utf-8") == managed.read_text(encoding="utf-8")
            restored = ReshadeManager.restore_backup(str(active))
            restored_original = active.read_text(encoding="utf-8") == original
            passed = all((swapped, preset_moved, backup_preserved, managed_applied, managed_matches, restored, restored_original))
            return self._result("pass" if passed else "fail", "Production ReShade preset swap, managed-config move, backup, and restore all succeeded." if passed else "ReShade config movement or restoration failed.", presetSwapped=swapped and preset_moved, backupPreserved=backup_preserved, managedConfigApplied=managed_applied and managed_matches, originalRestored=restored and restored_original)

    def _deployment(self) -> Dict:
        manager = self.server.automation.deployment_manager
        manifest = manager._read_manifest(self.server.config.lossless_scaling_exe_path)
        files = manifest.get("files", [])
        exe = self.server.config.lossless_scaling_exe_path
        valid = True
        error = None
        if files:
            try:
                root = manager._lossless_root(exe)
                valid = manager._active_matches_disk(root, manifest)
            except Exception as exc:
                valid, error = False, str(exc)
        return self._result("pass" if valid else "fail", "Active deployment manifest matches files on disk." if valid else "Active deployment files are missing or modified.", profileId=manifest.get("profile_id"), fileCount=len(files), diskMatches=valid, error=error)

    def _deployment_behavior(self) -> Dict:
        with self._sandbox("deployment") as directory:
            root = Path(directory)
            host = root / "lossless"
            host.mkdir()
            executable = host / "LosslessScaling.exe"
            executable.write_bytes(b"diagnostic")
            destination = host / "dxgi.dll"
            destination.write_bytes(b"original")
            source = root / "managed-dxgi.dll"
            source.write_bytes(b"managed")
            manager = DeploymentManager(AssetStore(str(root / "assets")))
            manifest = manager.apply(
                profile_id="diagnostic", lossless_scaling_exe=str(executable),
                files=[{"relative_path": "dxgi.dll", "source_path": str(source), "role": "diagnostic"}],
            )
            deployed = destination.read_bytes() == b"managed" and manager._active_matches_disk(host.resolve(), manifest)
            manager.apply(profile_id=None, lossless_scaling_exe=str(executable), files=[])
            restored = destination.read_bytes() == b"original"
            passed = deployed and restored
            return self._result("pass" if passed else "fail", "Transactional deployment replaced, verified, and restored an existing DLL in an isolated Lossless Scaling fixture." if passed else "Transactional deployment behavior failed.", deployedAndVerified=deployed, originalRestored=restored)

    def _gpu_route_validation(self) -> Dict:
        """Capture a running misroute without correcting it or restarting LS."""
        from .adapter_report import device_pci, same_device, settings_route_for

        automation, state, config = self.server.automation, self.server.state, self.server.config
        profile = state.current_active_profile
        active = bool(state.is_scaling_active and not state.simulation_mode)
        hwnd = state.scaling_target_hwnd if active else None
        target_pid, toggled_at = state.scaling_target_pid, state.last_scale_toggle_time
        errors, warnings = [], []

        def collect(step, function, fallback=None):
            try:
                return function()
            except Exception as error:
                errors.append({"step": step, "error": f"{type(error).__name__}: {error}"})
                return fallback

        instance = collect("configuredProcess", automation._adapter_report_process)
        inventory = collect("inventory", automation.gpu_router.detect, {})
        window_route = collect("applicationMonitor", lambda: automation.gpu_router.route_for_window(hwnd)) if hwnd else None
        planned = collect("plannedRoute", lambda: automation._desired_gpu_route(
            profile, hwnd, refresh_selections=False), {})
        expected_gpu = collect("requestedGpu", lambda: automation._intended_rendering_gpu(
            profile, (window_route or {}).get("gpuDeviceId")))
        map_status = collect("mapStatus", automation.gpu_map_status, {})
        title = (getattr(profile, "lossless_profile_title", None)
                 or getattr(profile, "name", None) or "Default")
        native_route = collect("nativeSettingsRoute", lambda: automation._settings_route(title, include_auto=True))
        flowing = collect("frameCapture", automation._verify_active_route) if active and instance else None
        output_display = collect("outputMonitor", automation._scaling_output_display) if active and instance else None
        requested_display = str(planned.get("deviceName") or "")
        output_matches = (output_display.casefold() == requested_display.casefold()
                          if output_display and requested_display else None)
        report = collect("adapterReport", automation._current_adapter_report)
        report_matches = bool(instance and report and report.get("pid") == instance[0])
        actual_gpu = device_pci(report) if report_matches else None
        final_instance = collect("configuredProcessAfterCapture", automation._adapter_report_process)
        stable = bool(instance and instance == final_instance)
        session_stable = bool(active and state.is_scaling_active
                              and state.scaling_target_hwnd == hwnd
                              and state.scaling_target_pid == target_pid
                              and state.last_scale_toggle_time == toggled_at
                              and state.current_active_profile is profile)
        gpu_matches = same_device(expected_gpu, actual_gpu) if expected_gpu and actual_gpu else None
        planned_ids = (int(planned.get("lsGpuId") or 0), int(planned.get("lsDisplayId") or 0))
        indexes_match = tuple(native_route) == planned_ids if native_route and planned_ids[0] else None
        failures = []
        if active and stable and session_stable:
            if gpu_matches is False:
                failures.append("LS renders on a different GPU than the requested selection")
            if indexes_match is False:
                failures.append("LS Settings.xml GPU/output indexes differ from the planned route")
            if output_matches is False:
                failures.append("LS presents on a different monitor than the requested output")
            if flowing is False:
                failures.append("The configured LS process is not producing healthy frame output")
        if state.simulation_mode:
            warnings.append("Simulation mode cannot verify the live rendering GPU")
        elif not active:
            warnings.append("Start scaling the affected application, then run this individual test again")
        if not stable or (active and not session_stable):
            warnings.append("LS or its scaling target changed during collection, or the configured LS process is not running; rerun")
        if not report_matches:
            warnings.append("No fresh adapter report matched the configured LS process; rendering GPU remains unverified")
        elif not actual_gpu:
            warnings.append("The current adapter report has no rendering device; enable the Adapter Report add-on for GPU proof")
        if not expected_gpu:
            warnings.append("The requested physical GPU could not be resolved")
        if active and flowing is None:
            warnings.append("Frame output could not be verified; check PresentMon availability")
        if active and output_matches is None:
            warnings.append("The LS presentation window's output monitor could not be verified")
        if active and indexes_match is None:
            warnings.append("The native profile indexes could not be compared with the planned route")
        if map_status.get("state") in {"missing", "stale"}:
            warnings.append("The saved GPU map is missing, incomplete, stale, or conflicting")
        # Preserve duplicate adapter entries and ordering. Raw DXGI positions
        # are evidence, never accepted as proof of the LS dropdown indexes.
        report_fields = ("schema", "pid", "hasDevice", "device", "deviceOutputs",
                         "enumAdapters", "enumAdapters1", "lsAdapterNames",
                         "deviceIndexAdapters", "deviceIndexAdapters1")
        evidence = {key: report.get(key) for key in report_fields if key in report} if report else {}
        if report:
            evidence["path"] = self._path(report.get("_path", ""))
            evidence["profileSettingsIds"] = settings_route_for(report, title)
        checks = {"activeScaling": active, "sameProcessThroughoutCapture": stable,
                  "sameScalingTargetThroughoutCapture": session_stable,
                  "reportMatchesConfiguredProcess": report_matches,
                  "renderingGpuMatchesRequestedGpu": gpu_matches,
                  "outputMonitorMatchesRequestedDisplay": output_matches,
                  "nativeIndexesMatchPlannedRoute": indexes_match, "framesFlowing": flowing}
        status = "fail" if failures or errors else "warn" if warnings else "pass"
        summary = ("; ".join(failures) if failures else
                   "GPU evidence collection encountered an error; inspect the diagnostic log." if errors else
                   "GPU routing remains unverified: " + warnings[0] if warnings else
                    "The running LS process renders on the requested GPU and output monitor, with matching profile indexes and healthy frames.")
        return self._result(
            status, summary, readOnly=True, checks=checks, failures=failures, warnings=warnings, errors=errors,
            selection={"autoMatchApplicationMonitor": config.auto_route_gpu_to_display,
                       "defaultGpuDeviceId": config.preferred_scaling_gpu_device_id,
                       "defaultGpuName": config.preferred_scaling_gpu_name,
                       "profileGpuDeviceId": getattr(profile, "preferred_gpu_device_id", None),
                       "profileGpuName": getattr(profile, "preferred_gpu_name", None),
                       "profileNativeSettings": {key: (getattr(profile, "native_scaling_settings", {}) or {}).get(key)
                                                 for key in ("PreferredGpuId", "OutputDisplayId")}},
            configuredExecutable=self._path(config.lossless_scaling_exe_path),
            processBefore=instance, processAfter=final_instance, targetPid=target_pid, targetHwnd=hwnd,
            currentGpuRouteKey=state.current_gpu_route_key, scalingControl=state.scaling_control_status,
            requestedGpuDeviceId=expected_gpu, actualGpuDeviceId=actual_gpu,
            requestedOutputMonitor=requested_display, actualOutputMonitor=output_display,
            applicationMonitor=window_route, plannedRoute=planned, nativeProfileRoute=native_route,
            mapStatus=map_status, idleMappingStatus=state.gpu_mapping_status,
            savedGpuMap=dict(config.ls_gpu_id_map), previousGpuMap=dict(config.ls_gpu_id_map_previous),
            gpuIndexObservations=dict(config.ls_gpu_index_observations),
            savedDisplayMap=dict(config.ls_display_id_map), inventory=inventory, adapterReport=evidence,
        )

    def _gpu_routing(self) -> Dict:
        status = self.server.automation.gpu_map_status()
        route = self.server.automation._desired_gpu_route(None, None)
        try:
            from .adapter_report import detect_reshaping_layers, load_latest, report_directory

            config_dir = getattr(self.server.profile_manager, "config_dir", None)
            latest = load_latest(report_directory(config_dir))
            report_info = ({
                "present": True,
                "path": self._path(latest.get("_path", "")),
                "device": (latest.get("device") or {}).get("description"),
            } if latest else {"present": False})
            try:
                from .adapter_report import configured_process
            except Exception:
                configured_process = None
            ls_pid = None
            if configured_process is not None:
                try:
                    instance = configured_process(self.server.config.lossless_scaling_exe_path)
                    ls_pid = instance[0] if instance else None
                except Exception:
                    ls_pid = None
            layers = detect_reshaping_layers(pid=ls_pid) if ls_pid else []
        except Exception as error:
            report_info = {"present": False, "error": str(error)}
            layers = []
        details = {
            "mapStatus": status,
            "evidenceScope": "saved_map_consistency",
            "idleMappingStatus": dict(self.server.state.gpu_mapping_status),
            "liveRoutingVerified": False,
            "pinRoute": {k: self._path(v) if isinstance(v, str) else v
                         for k, v in route.items()},
            "adapterReport": report_info,
            "reshapingLayers": layers,
        }
        state = status["state"]
        if state == "stale":
            return self._result(
                "fail",
                "The GPU/display map is stale or contains conflicting slots; use "
                "Calibrate GPUs & Displays before trusting LS routes.",
                **details,
            )
        if state == "missing":
            return self._result(
                "warn",
                "The LS GPU/display map is missing or incomplete; unmapped routes use "
                "enumeration order until Calibrate GPUs & Displays runs.",
                **details,
            )
        if self.server.state.gpu_mapping_status.get("state") in {"error", "needs_validation"}:
            return self._result(
                "warn", "The saved GPU map is consistent, but idle index discovery failed or needs validation. "
                "Run live GPU routing while scaling to verify the actual rendering GPU.", **details,
            )
        return self._result(
            "pass",
            "The saved LS GPU map is consistent with this machine; live rendering is not verified by this test."
            if state == "ok" else
            "Only one GPU and display route is available; calibration is unnecessary.",
            **details,
        )

    def _route_health(self, seconds: float = 5.0) -> Dict:
        """Prove LS is emitting scaled frames (catches silent GPU misroutes).

        A starved route still shows the overlay while presenting ~2 fps, so
        overlay confirmation alone cannot validate the GPU map. Returns a
        checked dict or a skipped reason when PresentMon/admin is unavailable.
        """
        try:
            presentmon = self.server._presentmon_executable()
        except Exception:
            presentmon = None
        if not presentmon:
            return {"checked": False, "reason": "PresentMon unavailable"}
        try:
            from .benchmark_metrics import summarize_presentmon_files
            from .performance_benchmark import PresentMonCapture
        except Exception as error:
            return {"checked": False, "reason": f"{type(error).__name__}: {error}"}
        run_dir = self.root / ".route-health"
        capture = PresentMonCapture(Path(presentmon), run_dir)
        try:
            capture.start(["LosslessScaling.exe"], seconds)
            capture.wait(timeout=seconds + 30)
        except Exception as error:
            try:
                capture.stop()
            except Exception:
                pass
            return {"checked": False, "reason": str(error)}
        try:
            summaries = summarize_presentmon_files(
                sorted(run_dir.glob("presentmon*.csv")), warmup_seconds=1.0)
        except Exception as error:
            return {"checked": False, "reason": f"summarize failed: {error}"}
        target = next(
            (item for item in summaries
             if str(item.get("application") or "").casefold() == "losslessscaling.exe"),
            None,
        )
        if target is None:
            return {"checked": True, "healthy": False, "reason": "no LS frames captured"}
        fps = (target.get("metrics") or {}).get("displayed_fps") or {}
        median = fps.get("median")
        healthy = isinstance(median, (int, float)) and median >= 10.0
        return {"checked": True, "healthy": healthy, "medianFps": median,
                "rows": target.get("rows")}

    def _benchmark(self) -> Dict:
        status = self.server._benchmark_status_payload()
        workload = self.server._embedded_benchmark_executable()
        presentmon = self.server._presentmon_executable()
        command = self.server._benchmark_launch_command(workload, presentmon) if workload and presentmon else []
        return self._result("pass" if status["ready"] else "fail", "Benchmark workload, verified PresentMon, and launch arguments are ready." if status["ready"] else "Benchmark prerequisites are incomplete.", benchmarkStatus=status, workload=self._path(workload), presentMon=self._path(presentmon), command=[self._path(item) for item in command])

    def _claim_benchmark(self):
        claim = getattr(self.server, "_claim_benchmark", None)
        if callable(claim):
            claim()
        self.server.state.benchmark_mode_active = True

    def _rtss_adaptive_benchmark(self) -> Dict:
        from scripts.benchmark_lossless_scaling import main as run_benchmark
        from .rtss_manager import RtssProfileManager
        rtss = RtssProfileManager().status(self.server.config.rtss_install_path)
        if not rtss.get("installed") or not rtss.get("running"):
            return self._result("warn", "Install and start RTSS to run the adaptive acceptance benchmark.", skipped=True)
        workload = self.server._embedded_benchmark_executable()
        presentmon = self.server._verified_benchmark_executable("presentmon") or self.server._presentmon_executable()
        if not workload or not presentmon or not self.server.config.addon_manager_enabled:
            return self._result("warn", "The benchmark requires the bundled workload, PresentMon, and Companion add-on host.", skipped=True)
        previous_profile = self.server.state.current_active_profile
        previous_owner = self.server.state.benchmark_mode_active
        report_root = self._behavior_root.parent / "adaptive-benchmark"
        command = self.server._benchmark_launch_command(workload, presentmon, dynamic_limiter=True)
        command[command.index("--report-dir")+1] = str(report_root)
        command[command.index("--minimum-fps")+1] = "30"
        command[command.index("--maximum-fps")+1] = "120"
        command.extend(["--rtss-cap-sweep", "--rtss-high-detection"])
        try:
            self._claim_benchmark()
            if self.server.state.is_scaling_active:
                if not self.server.automation.set_scaling(False, reason="adaptive_benchmark", force=True, park_runtime_on_stop=False):
                    raise RuntimeError("Could not stop the existing scaling session")
            # Uses the existing runner, temporary RTSS ownership and its finally
            # restoration. No learned limits or original presets are modified.
            code = run_benchmark(command)
            paths = list(report_root.glob("*/result.json"))
            report = json.loads(max(paths, key=lambda p: p.stat().st_mtime_ns).read_text(encoding="utf-8")) if paths else {}
            verdict = report.get("dynamic_limiter_benchmark") or {}
            status = "pass" if code == 0 and verdict.get("status") == "pass" else "warn" if code == 4 and verdict.get("status") == "inconclusive" else "fail"
            # Copy evidence to the diagnostic session root; the zip exporter only
            # includes root files. Bundle CSVs too, before sandbox cleanup.
            if paths:
                archive = self._behavior_root.parent / "adaptive-rtss-evidence.zip"
                with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                    for path in sorted(report_root.rglob("*")):
                        if path.is_file():
                            self._archive_file(bundle, path, path.relative_to(report_root).as_posix())
            else:
                archive = None
            return self._result(status, "Adaptive RTSS acceptance: "+verdict.get("status", "failed before verdict")+
                                ". Measures source cap response and sustained reserve under fixed load.",
                                requestedMethod=(report.get("dynamic_limiter_result") or {}).get("limit_method"),
                                sourceCapCheck=report.get("source_cap_check"),
                                exitCode=code, verdict=verdict, capResponse=report.get("cap_response"),
                                unscaledCapResponse=report.get("unscaled_cap_response"),
                                scaledCapResponse=report.get("scaled_cap_response"),
                                renderPressure=report.get("render_pressure"),
                                evidenceArchive=Path(archive).name if archive else None,
                                 singleGpuIdentity=report.get("single_gpu_identity"),
                                 singleGpuRequest=report.get("single_gpu_request"),
                                 singleGpuOutput=report.get("single_gpu_output"),
                                 singleGpuSettingsRestored=report.get("single_gpu_settings_restored"),
                                 rtssRestored=report.get("rtss_profile_restored"), error=report.get("error"),
                                 rtssDetection=report.get("rtss_detection"),
                                 rtssDetectionRestored=report.get("rtss_detection_restored"),
                                 workloadStartup=report.get("workload_startup"),
                                 workloadPresentation=report.get("workload_presentation"),
                                 workloadExitCode=report.get("workload_exit_code_before_cleanup"))
        finally:
            try:
                if previous_profile is not None:
                    self.server.automation.activate_profile(previous_profile, force=True, suppress_auto_scale=True)
            finally:
                self.server.state.benchmark_mode_active = previous_owner
                if self.server.process_watcher:
                    self.server.process_watcher.invalidate_foreground_cache()

    def _benchmark_cli_behavior(self) -> Dict:
        from scripts.benchmark_lossless_scaling import parse_args

        arguments = [
            "--benchmark-exe", r"C:\Diagnostic\LSBenchmark.exe",
            "--presentmon-exe", r"C:\Diagnostic\PresentMon.exe",
            "--use-default-profile", "--yes",
        ]
        parsed = parse_args(arguments)
        passed = bool(parsed.use_default_profile and parsed.yes and parsed.benchmark_exe and parsed.presentmon_exe)
        return self._result("pass" if passed else "fail", "The exact dashboard benchmark argument contract parses successfully." if passed else "The dashboard benchmark arguments are rejected by the runner.", arguments=arguments, parsed={"benchmarkExe": parsed.benchmark_exe, "presentMonExe": parsed.presentmon_exe, "useDefaultProfile": parsed.use_default_profile, "yes": parsed.yes})

    def _rtss(self) -> Dict:
        status = self.server.rtss_manager.status(self.server.config.rtss_install_path)
        if not status.get("installed"):
            result = "fail" if self.server.config.rtss_frame_limiting_enabled else "warn"
            return self._result(
                result,
                "RTSS is not installed, so its real profile write/remove cycle could not run.",
                enabled=self.server.config.rtss_frame_limiting_enabled,
                installed=False,
            )
        profile = Profile(
            id=f"experimental-rtss-{uuid.uuid4().hex}",
            name="Experimental RTSS Test",
            target_process=f"LSCompanionDiagnostic-{uuid.uuid4().hex[:8]}.exe",
        )
        profile.rtss.enabled = True
        profile.rtss.framerate_limit = 73
        path = None
        applied = removed = False
        error = None
        try:
            path = self.server.rtss_manager.apply_profile(
                profile,
                configured_path=self.server.config.rtss_install_path,
            )
            text = path.read_text(encoding="utf-8", errors="ignore")
            applied = path.is_file() and "Limit=73" in text
            removed = self.server.rtss_manager.remove_profile(
                profile, self.server.config.rtss_install_path
            ) and not path.exists()
        except Exception as exc:
            error = str(exc)
        finally:
            if path and path.exists():
                try:
                    self.server.rtss_manager.remove_profile(
                        profile, self.server.config.rtss_install_path
                    )
                except Exception:
                    pass
        passed = applied and removed
        return self._result(
            "pass" if passed else "fail",
            "A real RTSS application profile was written, verified, removed, and its change notification sent."
            if passed else "The real RTSS profile write/remove cycle failed.",
            installed=True,
            running=status.get("running"),
            installPath=self._path(status.get("path")),
            profilePath=self._path(path),
            applied=applied,
            removed=removed,
            error=error,
        )

    def _startup(self) -> Dict:
        initial = self.server.startup_manager.is_enabled()
        launch_arguments = (
            self.server.startup_manager.launch_arguments()
            if hasattr(self.server.startup_manager, "launch_arguments")
            else []
        )
        toggled = restored = False
        error = None
        try:
            self.server.startup_manager.set_enabled(not initial)
            toggled = self.server.startup_manager.is_enabled() is (not initial)
            self.server.startup_manager.set_enabled(initial)
            restored = self.server.startup_manager.is_enabled() is initial
        except Exception as exc:
            error = str(exc)
        finally:
            if self.server.startup_manager.is_enabled() is not initial:
                try:
                    self.server.startup_manager.set_enabled(initial)
                    restored = self.server.startup_manager.is_enabled() is initial
                except Exception as exc:
                    error = f"{error or ''}; restore failed: {exc}".strip("; ")
        passed = toggled and restored
        return self._result(
            "pass" if passed else "fail",
            "The real Task Scheduler startup entry was toggled, verified, and restored."
            if passed else "The real startup-task toggle or restoration failed.",
            initialState=initial,
            toggled=toggled,
            restored=restored,
            launchArguments=[self._path(item) for item in launch_arguments],
            error=error,
        )

    def _runtime(self) -> Dict:
        return self._result("pass", "Core runtime services are instantiated and responding.", connectedClients=self.server.state.connected_clients, companionPid=os.getpid(), processExists=psutil.pid_exists(os.getpid()), automation=type(self.server.automation).__name__, processWatcher=type(self.server.process_watcher).__name__ if self.server.process_watcher else None, simulationMode=self.server.state.simulation_mode)
