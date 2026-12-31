"""Temporary LS settings and verified GPU routing for RTSS benchmarks."""
from __future__ import annotations

import uuid
from pathlib import Path

from companion.core.models import Profile
from .managed_runtime import assert_private_settings


def select_gpu(inventory, requested=None, *, display_device=None):
    if requested is None:
        displays = list(inventory.get("displays", []))
        if display_device:
            displays = [item for item in displays if str(item.get("deviceName") or "").casefold()
                        == display_device.casefold()]
        else:
            displays.sort(key=lambda item: not item.get("primary", False))
        if not displays:
            raise RuntimeError("The initial benchmark display is unavailable; cannot select its GPU")
        owner = str(displays[0].get("gpuDeviceId") or "").casefold()
        matches = [gpu for gpu in inventory.get("gpus", [])
                   if owner and str(gpu.get("deviceId") or "").casefold() == owner]
        if len(matches) != 1 or not matches[0].get("lsGpuId"):
            raise RuntimeError("The initial benchmark display needs one mapped GPU; run GPU/display calibration if needed")
        return matches[0]
    matches = [gpu for gpu in inventory.get("gpus", [])
               if requested.casefold() in str(gpu.get("name") or "").casefold()]
    exact = [gpu for gpu in matches if str(gpu["name"]).casefold() == requested.casefold()]
    matches = exact or matches
    if len(matches) != 1 or not matches[0].get("deviceId") or not matches[0].get("lsGpuId"):
        raise RuntimeError(f"The single-GPU test needs one uniquely mapped {requested} adapter; found {len(matches)}. Run GPU calibration if needed.")
    return matches[0]


def _adapter_luid(value):
    try:
        parts = value.lower().replace("0x", "").replace("luid_", "").replace(":", "_").split("_")
        return int(parts[0], 16), int(parts[1], 16)
    except (AttributeError, IndexError, ValueError):
        return None


def verify_gpu_context(source, host, expected_name, *, scaling_name=None, api=None, frame_generation=None):
    """Use device LUIDs, never GPU enumeration order, to certify the route."""
    luid = _adapter_luid
    capture, pacing = host.get("capture") or {}, host.get("presentationPacing") or {}
    expected = luid(source.get("adapterLuid"))
    observed = luid(capture.get("adapterLuid"))
    if (not expected or not observed or str(source.get("adapter") or "").casefold() != expected_name.casefold()
            or capture.get("adapterSource") != "capture_frame"
            or capture.get("observationVersion", 0) < 2 or capture.get("captures", 0) <= 0
            or luid(pacing.get("presentationLuid")) != observed):
        raise RuntimeError("Workload and LS capture/presentation GPU identities could not be verified")
    if scaling_name:
        if observed == expected or str(capture.get("adapter") or "").casefold() != scaling_name.casefold():
            raise RuntimeError("The requested second scaling GPU was not observed")
    elif observed != expected:
        raise RuntimeError("Single-GPU routing was not verified")
    # The bridge exposes raw LS enum values. LS 3.3 reversed the APIs and inserted LSFG 4.
    ls330 = capture.get("runtimeVersion") == "3.3.0.0"
    apis = {"WGC": 0, "DXGI": 1} if ls330 else {"DXGI": 0, "WGC": 1}
    modes = {"LSFG4": 1, "LSFG3": 2} if ls330 else {"LSFG3": 1}
    if api and capture.get("captureApi") not in (api, apis[api]):
        raise RuntimeError(f"LS did not report {api} capture")
    if frame_generation and (frame_generation not in modes or
                             capture.get("frameGeneration") not in (frame_generation, modes[frame_generation])):
        raise RuntimeError(f"LS did not report {frame_generation} frame generation")
    enabled_nr = [item.get("id") for item in host.get("addons", [])
                  if item.get("id") in {"DLSSNR02", "LSC-AMDNR"} and item.get("enabled")]
    if enabled_nr:
        raise RuntimeError("The independent-capture acceptance test requires NR disabled")
    return {"verified": True, "adapter": source["adapter"], "adapterLuid": source["adapterLuid"],
            "nr_disabled": True, "capture": capture, "presentation": pacing}


class SingleGpuSetup:
    def __init__(self, manager, automation, watcher, requested, directory, *, display_device=None,
                 capture_api="WGC", scaling_gpu=None):
        self.manager, self.automation, self.watcher = manager, automation, watcher
        self.directory = Path(directory)
        inventory = automation.gpu_router.detect()
        self.gpu = select_gpu(inventory, requested, display_device=display_device)
        # GDI identifies the physical card's active displays even when DXGI
        # exposes several same-name ghost adapters with different LUIDs.
        displays = [item for item in inventory.get("displays", [])
                    if str(item.get("gpuDeviceId") or "").casefold() == self.gpu["deviceId"].casefold()
                    and item.get("deviceName")]
        displays.sort(key=lambda item: not item.get("primary", False))
        if display_device:
            displays = [item for item in displays if item["deviceName"].casefold() == display_device.casefold()]
            if not displays:
                raise RuntimeError("The initial benchmark display is not connected to the selected GPU")
        self.display = displays[0] if displays else None
        self.adapter_display = displays[0]["deviceName"] if displays else None
        default = next((p for p in manager.config.profiles if p.is_default), None)
        self.original_executable = manager.config.lossless_scaling_exe_path
        # The most recent foreground profile can differ from the one whose
        # files are still deployed in an idle installation.
        receipt = automation.deployment_manager._read_manifest(self.original_executable)
        owner = receipt.get("profile_id") if isinstance(receipt, dict) else None
        self.previous = manager.get_profile_by_id(owner or manager.config.active_profile_id) or default
        scaling = scaling_gpu or self.gpu
        self.profile = Profile(id=f"rtss-acceptance-{uuid.uuid4().hex}", name="Temporary RTSS benchmark",
                               lossless_profile_title=default.lossless_profile_title if default else None,
                               preferred_gpu_device_id=scaling["deviceId"], preferred_gpu_name=scaling["name"],
                               addon_config={"addons": {"DLSSNR02": {"_enabled": False}, "LSC-AMDNR": {"_enabled": False}}},
                               native_scaling_settings={"CaptureApi": capture_api, "FrameGeneration": "LSFG3",
                                                        "LSFG3Mode1": "FIXED", "LSFG3Multiplier": "2",
                                                        "ScalingType": "Off", "HdrSupport": "false",
                                                        "PreferredGpuId": str(scaling["lsGpuId"])})
        if self.display and self.display.get("lsDisplayId"):
            self.profile.native_scaling_settings["OutputDisplayId"] = str(self.display["lsDisplayId"])
            self.profile.output_display_device_id = self.display.get("deviceId")
            self.profile.output_display_name = self.display.get("name")
        self.settings_path = automation.lossless_settings.path
        assert_private_settings(self.settings_path)
        self.settings = self.settings_path.read_bytes()
        self.restore_plan = automation.resolve_deployment_files(self.previous)
        self.was_running = watcher.check_is_lossless_scaling_running()
        self.changed = False

    def verify_output_display(self):
        actual = self.automation._scaling_output_display()
        if not self.adapter_display or not actual or actual.casefold() != self.adapter_display.casefold():
            raise RuntimeError(f"Benchmark output monitor mismatch. Expected {self.adapter_display}, observed {actual}")
        return {"expected": self.adapter_display, "actual": actual, "verified": True}

    def apply(self, hwnd, pid, executable):
        # Save recovery data before stopping a previously running host.
        (self.directory / "original-private-settings.xml").write_bytes(self.settings)
        if self.watcher.check_is_lossless_scaling_running():
            self.watcher.stop_lossless_scaling()
        if self.watcher.check_is_lossless_scaling_running():
            raise RuntimeError("Could not stop LS before temporary benchmark setup")
        self.changed = True
        native = self.automation.lossless_settings.get_profile(self.profile.lossless_profile_title)
        if not native or not self.automation.lossless_settings.update_profile(
                native["Title"], self.profile.native_scaling_settings, backup=False):
            raise RuntimeError("Could not apply the temporary capture and frame generation settings")
        applied = self.automation.activate_profile(
            self.profile, str(executable), force=True, target_pid=pid, target_hwnd=hwnd,
            suppress_auto_scale=True, for_scaling=True)
        if applied is False or self.automation.state.current_active_profile is not self.profile:
            status = self.automation.state.scaling_control_status
            raise RuntimeError(status["message"] if status.get("state") == "error"
                               else "The temporary benchmark profile could not be activated")

    def restore(self):
        if not self.changed:
            return
        if self.watcher.check_is_lossless_scaling_running():
            self.watcher.stop_lossless_scaling()
        if self.watcher.check_is_lossless_scaling_running():
            raise RuntimeError("LS is still running; temporary settings/deployment restoration could not proceed")
        errors = []
        try:
            if self.manager.config.lossless_scaling_exe_path != self.original_executable:
                # Temporary profiles can select a different cached binary set.
                # Never deploy the previous profile into that installation.
                self.manager.managed_runtime.bind(self.manager, Path(self.original_executable),
                                                  self.automation.asset_store)
                self.manager.save_config()
            else:
                self.automation.deployment_manager.apply(
                    profile_id=self.previous.id if self.previous else None,
                    lossless_scaling_exe=self.original_executable, files=self.restore_plan)
        except (OSError, ValueError, RuntimeError) as error:
            errors.append(f"deployment: {error}")
        temporary = self.settings_path.with_name(f".{self.settings_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_bytes(self.settings)
            temporary.replace(self.settings_path)
        except OSError as error:
            errors.append(f"private settings: {error}")
        finally:
            temporary.unlink(missing_ok=True)
        if errors:
            raise RuntimeError("Benchmark restoration failed: "+"; ".join(errors))
        self.automation.state.current_active_profile = self.previous
        if self.was_running and not self.watcher.launch_lossless_scaling(force=True):
            raise RuntimeError("Settings restored, but the prior idle LS instance could not be restarted")
        self.changed = False
