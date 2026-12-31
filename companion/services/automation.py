"""Coordinates scaling and per-profile side effects."""

from __future__ import annotations

import logging
import math
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, TYPE_CHECKING

import psutil

from ..core.models import Profile
from ..core.profile_manager import DEFAULT_BROWSER_EXECUTABLES, ProfileManager
from ..core.state import AppState
from .asset_store import AssetStore
from .addon_config import AddonConfigService
from .deployment_manager import DeploymentManager
from .graphics_resolver import GraphicsResolutionError, GraphicsResolver
from .gpu_router import GpuRouter
from .gpu_selections import GpuSelectionService
from .input_simulator import InputSimulator
from .ls_settings import LosslessSettingsXml
from .nvidia_profile import NvidiaProfileManager
from .reshade_manager import ReshadeManager
from .reshade_profiles import ReshadeProfileService
from .window_manager import MonitorWindowManager
from .overlay_indicator import OverlayIndicator
from .sunshine_session import SunshineSessionMonitor
from .gloam_integration import GloamIntegration

if TYPE_CHECKING:
    from .process_watcher import ProcessWatcher

logger = logging.getLogger("LSCompanion.Automation")


class AutomationController:
    AUTO_SCALE_MAX_ATTEMPTS = 6
    AUTO_SCALE_CONFIRMATION_SECONDS = 5.0
    FOCUS_GRACE_SECONDS = 2.0
    OUTPUT_GRACE_SECONDS = 2.0
    ROUTE_HEALTHY_FPS = 10.0
    ROUTE_REPAIR_BUDGET = 6
    # Minimum gap between Lossless Scaling relaunches that are caused only by
    # a GPU-route change. LS reads its GPU route at startup, so every route
    # change costs a full stop/relaunch; without a cooldown, foreground
    # flicker between windows on different displays restarts LS in a loop.
    GPU_ROUTE_RELAUNCH_COOLDOWN_SECONDS = 60.0

    def __init__(
        self,
        profile_manager: ProfileManager,
        state: AppState,
        process_watcher: Optional["ProcessWatcher"] = None,
        asset_store: Optional[AssetStore] = None,
        deployment_manager: Optional[DeploymentManager] = None,
        graphics_resolver: Optional[GraphicsResolver] = None,
        window_manager: Optional[MonitorWindowManager] = None,
        scaling_state_probe: Optional[Callable[[], Optional[object]]] = None,
        nvidia_profile_manager: Optional[NvidiaProfileManager] = None,
        gpu_router: Optional[GpuRouter] = None,
        lossless_settings: Optional[LosslessSettingsXml] = None,
        hotkey_trigger: Optional[Callable[..., bool]] = None,
        presentmon_provider: Optional[Callable[[], Optional[object]]] = None,
        route_verify_seconds: float = 5.0,
        overlay_indicator: Optional[OverlayIndicator] = None,
    ):
        self.profile_manager = profile_manager
        self.state = state
        self._lock = threading.RLock()
        self._reshade_inis: Dict[str, str] = {}
        self.process_watcher = process_watcher
        fallback_store = Path(profile_manager.config_dir) / "managed-assets"
        self.asset_store = asset_store or AssetStore(
            profile_manager.config.asset_store_path or str(fallback_store)
        )
        self.deployment_manager = deployment_manager or DeploymentManager(self.asset_store)
        self.graphics_resolver = graphics_resolver or GraphicsResolver(self.asset_store)
        self.window_manager = window_manager or MonitorWindowManager()
        self._minimize_setting_enabled = bool(profile_manager.config.minimize_other_windows_on_scale)
        self.scaling_state_probe = scaling_state_probe
        self._last_confirmation_wrong_target_pid: Optional[int] = None
        self._confirmation_issue: Optional[str] = None
        self._confirmation_lost_focus = False
        self._confirmed_target_hwnd: Optional[int] = None
        self._output_missing_since: Optional[float] = None
        self._scaling_confirmation_failed = False
        self._output_route_error: Optional[str] = None
        self.display_calibration_error_at: Optional[float] = None
        self._display_calibration_target = None
        self._failed_scaling_expected_active: Optional[bool] = None
        self._pending_scaling_target: Optional[tuple[int, int]] = None
        self._consecutive_failed_starts = 0
        self._clone_rebuild_attempted = False
        self._clone_rebuild_pending = False
        self.runtime_reset_callback: Optional[Callable[[], None]] = None
        self._ready_launch_generation = 0
        self.scaling_confirmation_begin: Optional[Callable[[bool], None]] = None
        self.scaling_confirmation_end: Optional[Callable[[], None]] = None
        self.scaling_confirmation_diagnostics: Optional[Callable[[], dict]] = None
        self.nvidia_profile_manager = nvidia_profile_manager or NvidiaProfileManager(
            receipt_path=Path(profile_manager.config_dir) / "nvidia-profile-rollback.json"
        )
        self.gpu_router = gpu_router or GpuRouter(
            ls_gpu_id_map=lambda: dict(
                getattr(profile_manager.config, "ls_gpu_id_map", None) or {}
            ),
            ls_display_id_map=lambda: dict(
                getattr(profile_manager.config, "ls_display_id_map", None) or {}
            ),
            adapter_report_dir=self._adapter_report_dir(profile_manager),
            adapter_report_process=self._adapter_report_process,
        )
        self.gpu_selections = GpuSelectionService(profile_manager)
        self.lossless_settings = lossless_settings or LosslessSettingsXml(
            profile_manager.config.lossless_settings_xml_path
        )
        # Keep the production default resolved at call time so tests and host
        # integrations can patch the Win32 sender after construction.
        self.hotkey_trigger = hotkey_trigger
        self.presentmon_provider = presentmon_provider
        self.route_verify_seconds = route_verify_seconds
        self.overlay_indicator = overlay_indicator or OverlayIndicator(
            enabled=lambda: bool(
                self.profile_manager.config.overlay_indicator_enabled),
        )
        self._verifying_route = False
        self._calibration_hwnd: Optional[int] = None
        self._targeted_gpu_test_active = False
        self._gpu_index_test_retry_after: Dict[tuple, float] = {}
        self._last_verified_route_key: Optional[str] = None
        self._last_verified_ghost_signature = ""
        self.gpu_index_refresh_requested: Optional[Callable[[], None]] = None
        self.reshade_profiles = ReshadeProfileService(profile_manager)
        self.addon_configs = AddonConfigService(profile_manager)
        self._last_gpu_route_relaunch_at: float = 0.0
        self.profile_changes_blocked: Callable[[], bool] = lambda: False
        self._pending_profile_restart: Optional[Dict] = None
        self._pending_native_profiles: Dict[str, tuple] = {}
        self._pending_native_failed = False
        # Runtime intent belongs to a process instance, never to a profile or
        # executable. Creation time protects a new game from recycled PIDs.
        self._manually_stopped_processes: Dict[int, float] = {}
        self._scaling_display_device: Optional[str] = None
        self._pending_display_handoff: Optional[tuple[str, float]] = None
        self._pending_native_stop: Optional[tuple[float, int, Optional[int]]] = None
        self._next_storage_cleanup = 0.0
        self.sunshine_sessions = SunshineSessionMonitor()
        self.gloam_integration = GloamIntegration(profile_manager, state)
        from .profile_preparation import ProfilePreparation
        self.profile_preparation = ProfilePreparation(self)
        self._last_streaming_gpu_device_id: Optional[str] = None

    def observe_native_scaling_hotkey(self, pid: int, hwnd: Optional[int]) -> None:
        """Record physical stop intent without blocking the keyboard hook."""
        if pid:
            self._pending_native_stop = (time.monotonic(), pid, hwnd)

    def _storage_busy(self) -> bool:
        return self.state.is_scaling_active or self._maintenance_busy()

    def _maintenance_busy(self) -> bool:
        return (self.state.update_in_progress
                or self.state.benchmark_mode_active or self.state.gpu_mapping_in_progress
                or self.profile_manager.repair_session
                or self.state.scaling_control_status.get("state") == "pending"
                or self._scaling_confirmation_failed or self._pending_profile_restart
                or self._clone_rebuild_pending or self._verifying_route or self._targeted_gpu_test_active)

    def trim_profile_backups(self) -> dict:
        from .storage_cleanup import StorageCleanup
        with self._lock, self.profile_manager._lock, self.reshade_profiles._capture_lock:
            if (self.state.update_in_progress or self.state.benchmark_mode_active
                    or self.state.gpu_mapping_in_progress or self._verifying_route or self._targeted_gpu_test_active):
                raise RuntimeError("Finish updates, calibration and benchmarks before trimming.")
            cleanup = StorageCleanup(self.profile_manager, self.asset_store)
            result = cleanup.trim_profile_backups()
            if not cleanup.locked or not getattr(self.profile_manager, "managed_runtime", None):
                return result
            # Only the private LS process may be stopped. Retry in place before
            # asking the server to release Companion's own handles by restarting.
            watcher = self.process_watcher
            if not watcher or not watcher.check_is_lossless_scaling_running():
                return result
            if not watcher.stop_lossless_scaling():
                return result
            self._reset_scaling_to_idle()
            try:
                retry = StorageCleanup(self.profile_manager, self.asset_store).trim_profile_backups()
                retry["removed"] += result["removed"]
                return retry
            finally:
                if not watcher.launch_lossless_scaling(force=True):
                    logger.warning("Could not restart private Lossless Scaling after trimming")

    def request_storage_cleanup(self) -> None:
        """Retire superseded packages at the next idle opportunity."""
        self._next_storage_cleanup = 0.0

    def maintain_storage(self) -> None:
        """Trim owned history once per day, only between runtime operations."""
        now = time.monotonic()
        if now < self._next_storage_cleanup:
            return
        with self._lock, self.profile_manager._lock, self.reshade_profiles._capture_lock:
            if self._storage_busy() or self.profile_changes_blocked():
                return
            from .storage_cleanup import StorageCleanup
            try:
                StorageCleanup(self.profile_manager, self.asset_store).run()
            except Exception:
                logger.warning("Could not trim storage history; saved files were preserved where possible", exc_info=True)
                self._next_storage_cleanup = now + 3600
            else:
                self._next_storage_cleanup = now + 24 * 3600

    @staticmethod
    def _process_birth_time(pid: int) -> float:
        return psutil.Process(pid).create_time()

    def _remember_manual_stop(self, pid: Optional[int]) -> None:
        if not pid:
            return
        try:
            self._manually_stopped_processes[pid] = self._process_birth_time(pid)
            logger.info("Automatic scaling disabled until PID %s exits (manual stop)", pid)
        except psutil.Error:
            logger.debug("Stopped target PID %s is no longer available", pid)

    def _auto_scaling_suppressed(self, pid: Optional[int]) -> bool:
        # After an ambiguous toggle, another automatic start could stop a
        # session which actually started. Wait for an explicit recovery action.
        if self._scaling_confirmation_failed:
            return True
        # Prune exited processes even when the next trigger targets another app.
        for stopped_pid, birth in list(self._manually_stopped_processes.items()):
            try:
                if self._process_birth_time(stopped_pid) != birth:
                    self._manually_stopped_processes.pop(stopped_pid, None)
            except psutil.NoSuchProcess:
                self._manually_stopped_processes.pop(stopped_pid, None)
            except psutil.AccessDenied:
                pass  # Preserve the user's stop while identity is unavailable.
        return pid in self._manually_stopped_processes

    @staticmethod
    def _is_automatic_start(reason: str) -> bool:
        return (reason in {"focus", "browser_video"}
                or reason.startswith("process_lasso_performance_mode:"))

    def _remember_scaling_display(self, target_hwnd: Optional[int]) -> None:
        self._pending_display_handoff = None
        try:
            route = self.gpu_router.route_for_window(target_hwnd) if target_hwnd else None
            self._scaling_display_device = str((route or {}).get("deviceName") or "") or None
        except Exception:
            self._scaling_display_device = None

    def addon_host_available(self, packages=None) -> bool:
        """Use the same enabled host package for calibration and deployment."""
        if not self.profile_manager.config.addon_manager_enabled:
            return False
        if packages is None:
            packages = self.asset_store.list_packages()
        return any(
            item.get("provider") == "ls-addon-manager"
            and any(
                Path(str(file.get("relative_path") or "")).name
                == "lossless-scaling-deployment.json"
                for file in item.get("files", [])
            )
            for item in packages
        )

    def resolve_deployment_files(self, profile: Optional[Profile], *, target_hwnd: Optional[int] = None,
                                 resolve_output_monitor: bool = True, provision_assets: bool = True) -> List[Dict]:
        """Resolve runtime binaries plus any selected managed ReShade assets."""
        self.capture_overlay_settings()
        # Keep saved add-on selections intact, but deploy a clean binary set.
        if profile and (not profile.addon_manager_enabled or not self.profile_manager.config.addon_manager_enabled):
            return []
        packages = self.asset_store.list_packages()
        use_addon_manager = self.addon_host_available(packages)
        config_path = None
        if use_addon_manager and profile:
            self.addon_configs.catalog(packages)
            config_path = self.addon_configs.materialize(
                profile,
                reshade_enabled=bool(profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled)),
                hotkey=self.profile_manager.config.reshade_overlay_hotkey,
            )
            from . import amd_nr
            if amd_nr.enabled(profile.addon_config):
                amd_nr.prepare_cache(self.asset_store, self.profile_manager.config_dir, packages=packages)
        files = self.graphics_resolver.resolve(
            profile,
            lossless_scaling_exe=self.profile_manager.config.lossless_scaling_exe_path,
            reshade_overlay_hotkey=self.profile_manager.config.reshade_overlay_hotkey,
            # Automation never deploys the retired host. Before Echo has been
            # installed this is an ordinary host-disabled plan; direct resolver
            # callers may still use ``None`` solely for legacy receipt tests.
            addon_manager_enabled=True if use_addon_manager else False,
            addon_manager_config=self.profile_manager.config.addon_manager,
            packages=packages,
        )
        if profile and config_path:
            files.append({
                "relative_path": "addons/config.json",
                "source_path": str(config_path),
                "role": "addon_manager_config",
                "source_package": f"generated/echo-addon-config/{profile.id}",
            })
        if (
            profile
            and profile.reshade
            and profile.reshade.enabled
            and profile.reshade.managed_profile_id
        ):
            monitor_id = None
            if resolve_output_monitor and self.profile_manager.config.reshade_sdr_white.monitors:
                hwnd = target_hwnd or self.state.scaling_target_hwnd or self.state.current_foreground_hwnd
                try:
                    route = self._desired_gpu_route(profile, hwnd, refresh_selections=False)
                    inventory = self.gpu_router.detect()
                    matches = [item for item in inventory.get("displays", [])
                               if str(item.get("deviceName") or "").casefold()
                               == str(route.get("deviceName") or "").casefold()]
                    if len(matches) == 1:
                        monitor_id = matches[0].get("deviceId")
                except (OSError, ValueError, RuntimeError):
                    logger.warning("Could not identify the ReShade output monitor; using general SDR white", exc_info=True)
            files.extend(self.reshade_profiles.deployment_files(
                profile.reshade.managed_profile_id, monitor_id=monitor_id, owner=profile,
                **({} if provision_assets else {"provision": False})))
        return files

    @staticmethod
    def _echo_hotkey_vk(value: str) -> int:
        try:
            return InputSimulator.vk_from_string(str(value or "end").strip())
        except ValueError:
            return 35

    def _lossless_scaling_dir(self) -> Optional[str]:
        """Return the sole directory in which managed graphics files may be deployed."""
        configured = self.profile_manager.config.lossless_scaling_exe_path
        if not configured:
            return None
        return str(Path(configured).parent)

    def _minimize_other_windows(
        self,
        target_hwnd: Optional[int] = None,
        target_pid: Optional[int] = None,
    ) -> None:
        if not self.state.scaling_target_verified_for_minimization:
            logger.warning("Skipping peer minimization because the scaling target identity is unverified")
            return
        self._minimize_setting_enabled = bool(self.profile_manager.config.minimize_other_windows_on_scale)
        verified_hwnd = target_hwnd or self.state.scaling_target_hwnd
        verified_pid = target_pid or self.state.scaling_target_pid
        if not verified_hwnd and not verified_pid:
            logger.warning(
                "Skipping peer minimization because no verified scaling target is available"
            )
            return
        try:
            self.window_manager.minimize_others_on_target_monitor(
                verified_hwnd,
                target_pid=verified_pid,
            )
        except Exception:
            logger.exception("Scaling continued, but peer windows could not be minimized")

    @staticmethod
    def _profile_allows_monitor_edge_snap(profile: Optional[Profile]) -> bool:
        """Snap only frame-generation/no-spatial-scale fullscreen profiles."""
        if not profile:
            return False
        settings = profile.native_scaling_settings
        scaling_type = str(settings.get("ScalingType") or "").strip().casefold()
        windowed = str(settings.get("WindowedMode") or "false").strip().casefold()
        return scaling_type == "off" and windowed not in {"1", "true", "yes", "on"}

    #: User-toggled stops skip the deactivation hotkey + confirmation wait and
    #: kill Lossless Scaling for an instant unscale. Automatic stops keep the
    #: graceful hotkey path so background transitions never close LS.
    INSTANT_STOP_REASONS = frozenset({"override_hotkey", "manual"})

    def begin_update(self) -> bool:
        """Quiesce automation after in-flight profile/scaling work finishes."""
        with self._lock:
            if (self.state.is_scaling_active or self.state.benchmark_mode_active
                    or self.profile_manager.repair_session
                    or self.state.scaling_control_status.get("state") == "pending"):
                return False
            self._cancel_delayed_scale()
            self.state.update_in_progress = True
            return True

    def end_update(self) -> None:
        with self._lock:
            self.state.update_in_progress = False

    def set_scaling(
        self,
        active: bool,
        profile: Optional[Profile] = None,
        *,
        reason: str,
        force: bool = False,
        target_pid: Optional[int] = None,
        target_hwnd: Optional[int] = None,
        park_runtime_on_stop: bool = True,
        _confirmation_retry: bool = False,
    ) -> bool:
        """Set scaling idempotently; return whether a hotkey was emitted."""
        self.profile_preparation.cancel()
        if self.profile_manager.repair_session:
            self._set_control_status("error", "Repair saved settings and restart Companion before scaling")
            return False
        with self._lock:
            if self.state.update_in_progress:
                logger.info("Scaling %s request deferred during an update (%s)", "start" if active else "stop", reason)
                return False
            diagnostic_target = self.state.diagnostic_scaling_target
            diagnostic_start = bool(
                diagnostic_target
                and (target_pid, target_hwnd, getattr(profile or self.state.current_active_profile, "id", None))
                == diagnostic_target
                and (reason in {"focus", "override_hotkey"}
                     or reason.startswith("experimental_addon_test:"))
            )
            if (active and self.state.benchmark_mode_active
                    and not diagnostic_start
                    and reason != "performance_benchmark"
                    and not reason.startswith("gpu_calibration")):
                # Benchmark and GPU-calibration runs own Lossless Scaling
                # exclusively: automatic (focus/hotkey/lasso) starts stay out
                # until the run releases the flag. Stops always stay allowed.
                logger.info(
                    "Scaling start refused while benchmarking/calibrating (%s)",
                    reason,
                )
                self._set_control_status(
                    "idle", "Scaling paused while benchmarking or GPU calibration runs"
                )
                return False
            if not active:
                self._pending_profile_restart = None
                self._pending_scaling_target = None
            else:
                self._clear_missing_scaling_session()
            selected = profile or self.state.current_active_profile
            if active and self._is_automatic_start(reason) and self._auto_scaling_suppressed(target_pid):
                logger.info("Skipped %s auto-scale for PID %s after a manual stop or unconfirmed scaling request", reason, target_pid)
                return False
            if (self._scaling_confirmation_failed
                    or (active and reason in self.INSTANT_STOP_REASONS
                        and self._consecutive_failed_starts >= 3 and not self._clone_rebuild_attempted)):
                controlled_test = (self.state.benchmark_mode_active or self._verifying_route
                                   or self._targeted_gpu_test_active)
                if reason not in self.INSTANT_STOP_REASONS and not controlled_test:
                    logger.info("Skipped %s after an unconfirmed toggle; waiting for explicit recovery", reason)
                    return False
                if not self._recover_unconfirmed_scaling(
                        allow_rebuild=active and reason in self.INSTANT_STOP_REASONS):
                    return False
                if not active:
                    self._set_control_status("confirmed", "Scaling stopped after an unconfirmed request")
                    return True
            if not force and self.state.is_scaling_active == active:
                logger.info("Scaling already %s; ignored %s request", "active" if active else "idle", reason)
                return False
            stopped_pid = self.state.scaling_target_pid if not active else None
            logger.info("Scaling %s requested: reason=%s, profile=%s, PID=%s, HWND=%s, force=%s",
                        "start" if active else "stop", reason,
                        selected.name if selected else "Default", target_pid, target_hwnd, force)
            # A direct scale/stop supersedes any pending Scale Now timer.
            self._cancel_delayed_scale()
            if active and not self._targeted_gpu_test_active:
                self._announce_scaling_start(selected, target_hwnd)
            if active and self._clone_rebuild_pending:
                # A clean clone has a new deployment generation. Apply the
                # selected profile before launching. The foreground hotkey
                # path may have already applied it immediately after recovery.
                try:
                    pending = self.deployment_manager.needs_change(
                        selected.id if selected else None,
                        self.resolve_deployment_files(selected, target_hwnd=target_hwnd),
                        lossless_scaling_exe=self.profile_manager.config.lossless_scaling_exe_path)
                    if pending:
                        self.activate_profile(selected, force=True, suppress_auto_scale=True,
                                              target_pid=target_pid, target_hwnd=target_hwnd, for_scaling=True)
                        pending = self.deployment_manager.needs_change(
                            selected.id if selected else None,
                            self.resolve_deployment_files(selected, target_hwnd=target_hwnd),
                            lossless_scaling_exe=self.profile_manager.config.lossless_scaling_exe_path)
                except Exception:
                    logger.exception("Could not verify the rebuilt LS deployment")
                    pending = True
                if pending:
                    self._set_control_status("error", "Could not apply the selected profile to rebuilt Lossless Scaling")
                    return False
                self._clone_rebuild_pending = False
            if active and not self.state.is_scaling_active and self._pending_native_profiles:
                try:
                    self._flush_pending_native_profiles()
                    self._pending_native_failed = False
                except Exception as error:
                    self._pending_native_failed = True
                    self._set_control_status("error", str(error))
                    return False
            if active and selected and self.addon_configs.has_pending(selected):
                refreshed = self.activate_profile(
                    selected, force=True, suppress_auto_scale=True,
                    target_pid=target_pid, target_hwnd=target_hwnd,
                    for_scaling=True,
                )
                if refreshed is False:
                    return False
                if self.addon_configs.has_pending(selected):
                    self._set_control_status("error", "Could not apply saved add-on settings before scaling")
                    return False
            if active and selected and self._live_deployment_stale(selected, target_hwnd=target_hwnd):
                # An idle foreground switch deferred the DLL swap; refresh
                # Lossless Scaling now that scaling is actually starting.
                refreshed = self.activate_profile(
                    selected, force=True, suppress_auto_scale=True,
                    target_pid=target_pid, target_hwnd=target_hwnd,
                    for_scaling=True,
                )
                if refreshed is False:
                    return False
                if self._live_deployment_stale(selected, target_hwnd=target_hwnd):
                    self._set_control_status("error", "Could not refresh Lossless Scaling deployment before scaling")
                    return False
            runtime_providers = self._runtime_providers(selected)
            launched_for_start = False
            configured_exe = self.profile_manager.config.lossless_scaling_exe_path
            if (
                active
                and runtime_providers
                and configured_exe
                and self.deployment_manager.runtime_packages_need_state(
                    runtime_providers, active=True, lossless_scaling_exe=configured_exe
                )
            ):
                was_running = bool(
                    self.process_watcher
                    and self.process_watcher.check_is_lossless_scaling_running()
                )
                if was_running and not self.process_watcher.stop_lossless_scaling():
                    self._set_control_status("error", "Could not stop Lossless Scaling to activate graphics add-ons")
                    return False
                try:
                    changed = self.deployment_manager.set_runtime_packages_active(
                        configured_exe, runtime_providers, active=True
                    )
                except Exception as error:
                    logger.error("Could not activate runtime graphics add-ons: %s", error)
                    if was_running:
                        self.process_watcher.launch_lossless_scaling(force=True)
                    self._set_control_status("error", str(error))
                    return False
                if self.process_watcher and changed:
                    if not self.process_watcher.launch_lossless_scaling(force=True):
                        self._record_scaling_failure(True)
                        self._set_control_status("error", "Could not restart Lossless Scaling with graphics add-ons")
                        return False
                    launched_for_start = True
            if active and self.process_watcher:
                # An already prepared profile can skip every deployment/restart
                # branch. Explicit scaling must still work when LS was closed.
                if not self.process_watcher.check_is_lossless_scaling_running():
                    self._set_control_status("pending", "Starting Lossless Scaling")
                    if not self.process_watcher.launch_lossless_scaling(force=True):
                        self._record_scaling_failure(True)
                        self._set_control_status("error", "Could not start Lossless Scaling")
                        return False
                    launched_for_start = True
                generation = getattr(self.process_watcher, "lossless_launch_generation", 0)
                # Profile activation, XML edits and instant-stop relaunches can
                # all start LS before this method is entered.
                if type(generation) is int and generation > self._ready_launch_generation:
                    launched_for_start = True
                if launched_for_start:
                    self._set_control_status("pending", "Waiting for Lossless Scaling startup")
                    if not self._wait_for_ls_ready():
                        self._record_scaling_failure(True)
                        self._set_control_status("error", "Lossless Scaling did not become ready after launch")
                        return False
                    if type(generation) is int:
                        self._ready_launch_generation = generation
            if not active and self.state.is_scaling_active and reason in self.INSTANT_STOP_REASONS:
                # User-toggled stop with confirmed scaling: kill LS now instead
                # of sending the toggle hotkey and waiting up to 8s for the
                # deactivation confirmation. Falls through to the graceful
                # path when scaling never confirmed or the kill fails.
                instant = self._instant_stop_scaling(selected, reason)
                if instant is not None:
                    if instant:
                        self._remember_manual_stop(stopped_pid)
                    return instant
            if (
                active
                and target_hwnd
                and target_hwnd != self._calibration_hwnd
                and not self._targeted_gpu_test_active
            ):
                # A cold launch can outlast the browser's fullscreen delay. Moving a
                # maximized window can activate it, so check before touching it.
                if (reason == "browser_video" and target_pid and self.process_watcher
                        and not self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd)):
                    self._set_control_status("idle", "Cancelled browser scaling after the target lost focus")
                    self.overlay_indicator.set_border(None)
                    return False
                profile_gpu_id, profile_display_id = self._profile_gpu_route_ids(selected)
                if profile_display_id:
                    explicit_route = self.gpu_router.route_for_ls_ids(
                        profile_gpu_id, profile_display_id
                    )
                    device_name = str(explicit_route.get("deviceName") or "")
                    if device_name:
                        try:
                            if not self.window_manager.move_window_to_display(
                                target_hwnd, device_name
                            ):
                                logger.warning(
                                    "Could not move HWND %s to explicit profile display %s before scaling",
                                    target_hwnd, device_name,
                                )
                            else:
                                self.overlay_indicator.log(
                                    "Moved game window to configured monitor",
                                    anchor_hwnd=target_hwnd)
                                self.overlay_indicator.set_border(
                                    "pending", anchor_hwnd=target_hwnd)
                        except Exception:
                            logger.exception(
                                "Scaling continued without moving HWND %s to explicit profile display %s",
                                target_hwnd, device_name,
                            )
            if (
                active
                and target_hwnd
                and target_hwnd != self._calibration_hwnd
                and not self._targeted_gpu_test_active
                and self.profile_manager.config.snap_near_fullscreen_windows_to_monitor
                and self._profile_allows_monitor_edge_snap(selected)
            ):
                try:
                    self.window_manager.snap_borderless_window_to_monitor(
                        target_hwnd, tolerance_px=8
                    )
                except Exception:
                    logger.exception(
                        "Scaling continued without near-monitor boundary correction for HWND %s",
                        target_hwnd,
                    )
            if active and (target_pid is not None or target_hwnd is not None):
                if (
                    reason in {"focus", "profile_edit"}
                    and target_pid is not None
                    and target_hwnd is not None
                    and self.process_watcher is not None
                    and not self.process_watcher.maintain_scaling_target_foreground(
                        target_pid, target_hwnd
                    )
                ):
                    self._set_control_status(
                        "idle", "Cancelled stale automatic scaling target"
                    )
                    self.process_watcher.invalidate_foreground_cache()
                    return False
                if (
                    target_pid is None
                    or target_hwnd is None
                    or self.process_watcher is None
                ):
                    self._set_control_status(
                        "error",
                        f"Target PID {target_pid} / HWND {target_hwnd} could not be verified",
                    )
                    logger.error(
                        "Scaling activation refused because target PID %s / HWND %s could not be verified",
                        target_pid,
                        target_hwnd,
                    )
                    return False
                verified = False
                for _ in range(3):
                    try:
                        # Deferred requests may restore focus from LS itself, but must
                        # respect a user switch to another application.
                        if (_confirmation_retry or reason in {"browser_video", "profile_edit"}
                                or self._targeted_gpu_test_active):
                            verified = self.process_watcher.maintain_scaling_target_foreground(
                                target_pid, target_hwnd
                            )
                            break
                        if self.process_watcher.focus_window_identity(target_pid, target_hwnd):
                            verified = True
                            break
                    except Exception:
                        logger.exception("PID/HWND verification attempt failed")
                    try:
                        self.process_watcher.invalidate_foreground_cache()
                    except Exception:
                        pass
                    time.sleep(0.5)
                if not verified:
                    if _confirmation_retry:
                        return self._cancel_unfocused_retry(reason, target_hwnd)
                    self._set_control_status(
                        "error",
                        f"Target PID {target_pid} / HWND {target_hwnd} could not be verified",
                    )
                    logger.error(
                        "Scaling activation refused because target PID %s / HWND %s could not be verified",
                        target_pid,
                        target_hwnd,
                    )
                    return False
            # Lossless Scaling exposes one global activation hotkey. Profile hotkeys
            # are retained only for migration/delay compatibility.
            hotkey = self.profile_manager.config.global_hotkey
            trigger_hotkey = self.hotkey_trigger or InputSimulator.trigger_hotkey
            automatic_activation = active and self._is_automatic_start(reason)
            can_restart = bool(
                active and not _confirmation_retry and self.process_watcher
                and not (diagnostic_start or self.state.benchmark_mode_active
                         or self._verifying_route or self._targeted_gpu_test_active)
            )
            retry_pid, retry_hwnd = target_pid, target_hwnd
            if can_restart and retry_pid is None and retry_hwnd is None:
                foreground = self.process_watcher.get_foreground_window_info()
                if foreground is not None:
                    retry_pid, retry_hwnd = foreground.pid, foreground.hwnd
            max_attempts = (
                self.AUTO_SCALE_MAX_ATTEMPTS if automatic_activation and not _confirmation_retry else 1
            )
            if active and (automatic_activation or launched_for_start):
                # Cold LS starts need longer to confirm the first toggle.
                confirmation_timeout = 15.0
            else:
                confirmation_timeout = (
                    self.AUTO_SCALE_CONFIRMATION_SECONDS if active else 8.0
                )
            confirmed = False
            for attempt in range(1, max_attempts + 1):
                if attempt > 1 and target_pid and target_hwnd and self.process_watcher:
                    if not self.process_watcher.target_is_foreground(
                        target_pid, target_hwnd
                    ):
                        self._set_control_status(
                            "idle", "Cancelled automatic scaling retries after the target lost focus"
                        )
                        self.process_watcher.invalidate_foreground_cache()
                        logger.info(
                            "Cancelled %s retry %d/%d after PID %s / HWND %s lost focus",
                            reason,
                            attempt,
                            max_attempts,
                            target_pid,
                            target_hwnd,
                        )
                        return False
                attempt_suffix = (
                    f" (attempt {attempt}/{max_attempts})" if max_attempts > 1 else ""
                )
                if self.hotkey_trigger is None:
                    if not InputSimulator.wait_for_hotkey_release(hotkey.key):
                        self._set_control_status(
                            "error", "Release Ctrl, Alt, Shift and Windows keys, then retry scaling")
                        return False
                    if active and target_pid and target_hwnd and self.process_watcher:
                        if not self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd):
                            self._set_control_status("idle", "Cancelled scaling after the target lost focus")
                            self.overlay_indicator.set_border(None)
                            return False
                self._set_control_status(
                    "pending",
                    f"Waiting for Lossless Scaling to confirm "
                    f"{'activation' if active else 'deactivation'}{attempt_suffix}",
                )
                if self.scaling_confirmation_begin is not None:
                    try:
                        self.scaling_confirmation_begin(active)
                    except Exception:
                        logger.exception("Could not initialize Lossless Scaling confirmation")
                        self._set_control_status("error", "Could not initialize Lossless Scaling confirmation")
                        return False
                if active and (reason == "profile_edit" or self._targeted_gpu_test_active) and (
                    self.profile_changes_blocked()
                    or not self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd)
                ):
                    if self.scaling_confirmation_end is not None:
                        self.scaling_confirmation_end()
                    self._set_control_status("idle", "GPU testing stopped after focus changed" if self._targeted_gpu_test_active
                                             else "Profile applied; scaling waits for a manual restart after focus changed")
                    return False
                logger.info("Sending Lossless Scaling hotkey %s (hold %sms), attempt %s/%s; confirmation timeout %.1fs",
                            "+".join([*hotkey.modifiers, hotkey.key]), hotkey.hold_delay_ms,
                            attempt, max_attempts, confirmation_timeout)
                if active and not self._targeted_gpu_test_active:
                    self.overlay_indicator.set_border(
                        "pending", anchor_hwnd=target_hwnd,
                        immediate=not automatic_activation)
                if _confirmation_retry and not self.process_watcher.target_is_foreground(target_pid, target_hwnd):
                    if self.scaling_confirmation_end is not None:
                        self.scaling_confirmation_end()
                    return self._cancel_unfocused_retry(reason, target_hwnd)
                self._pending_scaling_target = (
                    (target_pid, target_hwnd) if active and target_pid and target_hwnd else None
                )
                emitted = trigger_hotkey(
                    modifiers=hotkey.modifiers,
                    key=hotkey.key,
                    hold_ms=hotkey.hold_delay_ms,
                )
                if not emitted:
                    self._pending_scaling_target = None
                    if self.scaling_confirmation_end is not None:
                        self.scaling_confirmation_end()
                    self._set_control_status("error", "Companion could not send the Lossless Scaling hotkey.")
                    logger.error("Hotkey injection failed for %s", reason)
                    try:
                        if not _confirmation_retry:
                            self._show_scaling_failure(reason, target_hwnd)
                        self.overlay_indicator.set_border(None)
                    except Exception:
                        pass
                    return False
                try:
                    confirmed = self._confirm_scaling_state(
                        active,
                        timeout=confirmation_timeout,
                        target_pid=target_pid if active else None,
                        target_hwnd=target_hwnd if active else None,
                    )
                finally:
                    if self.scaling_confirmation_end is not None:
                        self.scaling_confirmation_end()
                if confirmed:
                    if active and self._confirmed_target_hwnd:
                        target_hwnd = self._confirmed_target_hwnd
                    break
                if self._confirmation_lost_focus:
                    # A successful toggle may still be settling behind an overlay.
                    # Never stop LS or resend the key into a different window.
                    break
                wrong_target_pid = self._last_confirmation_wrong_target_pid
                if wrong_target_pid is None:
                    if can_restart:
                        return self._retry_unconfirmed_activation(selected, reason, retry_pid, retry_hwnd)
                    logger.warning(
                        "Lossless Scaling state remained ambiguous after %s; "
                        "the toggle will not be resent",
                        reason,
                    )
                    break
                if wrong_target_pid is not None:
                    logger.warning(
                        "Lossless Scaling activated PID %s instead of requested PID %s; "
                        "stopping the incorrect session before retrying",
                        wrong_target_pid,
                        target_pid,
                    )
                    recovered = self.set_scaling(
                        False,
                        selected,
                        reason=f"{reason}_wrong_target_recovery",
                        force=True,
                        park_runtime_on_stop=False,
                    )
                    if not recovered:
                        self._record_scaling_failure(active)
                        self._set_control_status(
                            "error",
                            "Wrong scaling target was detected but could not be stopped safely",
                        )
                        return False
                if attempt < max_attempts:
                    if target_pid and target_hwnd and self.process_watcher:
                        if not self.process_watcher.target_is_foreground(
                            target_pid, target_hwnd
                        ):
                            self._set_control_status(
                                "idle",
                                "Cancelled automatic scaling retries after the target lost focus",
                            )
                            self.process_watcher.invalidate_foreground_cache()
                            return False
                    logger.warning(
                        "Retrying %s only because PID %s was positively identified "
                        "and stopped",
                        reason,
                        wrong_target_pid,
                    )
            if not confirmed:
                self._record_scaling_failure(active)
                detail = self._confirmation_issue or (
                    "Companion could not confirm that scaling started." if active
                    else "Companion could not confirm that scaling stopped.")
                self._set_control_status("error", detail + " Auto-scaling paused. Use the scaling hotkey or Scale Now to retry.")
                logger.error("Lossless Scaling did not confirm the requested %s state after the %s hotkey",
                             "active" if active else "idle", reason)
                if not _confirmation_retry:
                    self._show_scaling_failure(reason, target_hwnd)
                return False
            self.state.mark_scaling_toggled(active)
            self._output_missing_since = None
            self._pending_scaling_target = None
            self._output_route_error = None
            self._scaling_confirmation_failed = False
            self._failed_scaling_expected_active = None
            if active:
                self._reset_scaling_failure_streak()
            if not active:
                self.overlay_indicator.end_scaling()
            self._set_control_status(
                "confirmed",
                f"Lossless Scaling confirmed {'active' if active else 'idle'}",
            )
            self.state.scaling_owner_profile_id = selected.id if active and selected else None
            self.state.scaling_trigger = reason if active else None
            if active:
                self.state.scaling_target_pid = target_pid
                self.state.scaling_target_hwnd = target_hwnd
                self.state.scaling_target_verified_for_minimization = bool(target_pid and target_hwnd)
                self._remember_scaling_display(target_hwnd)
            else:
                if reason in self.INSTANT_STOP_REASONS:
                    self._remember_manual_stop(stopped_pid)
                self.capture_overlay_settings()
                self.state.scaling_target_pid = None
                self.state.scaling_target_hwnd = None
                self.state.scaling_target_verified_for_minimization = False
            if active and self.profile_manager.config.minimize_other_windows_on_scale:
                self._minimize_other_windows(target_hwnd, target_pid)
            elif not active:                # The latest profile stays hotloaded on stop: no undeploy, no
                # park, no restart. A later scale with the same profile needs
                # no file changes; a different profile redeploys (and restarts
                # only if the deployment actually changed) via activate_profile.
                if self.process_watcher:
                    self.process_watcher.invalidate_foreground_cache()
            if active and not self._verifying_route:
                # A fresh activation supersedes any mismatch from a prior one.
                self.display_calibration_error_at = None
                try:
                    gpu_verification = self._verify_gpu_after_scaling(selected, target_hwnd)
                    if gpu_verification == "failed":
                        self._note_display_error()
                    if gpu_verification in {"failed", "cancelled"}:
                        return False
                except Exception:
                    logger.warning("Scaling confirmed but post-scale GPU verification is unavailable", exc_info=True)
            if self._targeted_gpu_test_active:
                self.overlay_indicator.set_border("pending", anchor_hwnd=target_hwnd, immediate=True)
            elif active:
                actual_display = self._scaling_output_display() if not self._verifying_route else None
                if actual_display and target_hwnd:
                    try:
                        requested = self._desired_gpu_route(selected, target_hwnd)
                        expected_display = str(requested.get("deviceName") or "")
                        logger.info("Scaling output monitor: requested=%s, observed=%s, native profile=%s, route=%s",
                                    expected_display, actual_display,
                                    selected.lossless_profile_title if selected else None,
                                    self._gpu_route_key(requested))
                        if expected_display and actual_display.casefold() != expected_display.casefold():
                            message = "Lossless Scaling is presenting on the wrong monitor; recalibrate GPU/display routing"
                            self._output_route_error = message
                            self._note_display_error()
                            if self.profile_manager.config.ls_display_calibration_fingerprint:
                                self.profile_manager.config.ls_display_calibration_fingerprint = None
                                self.profile_manager.save_config()
                            self._set_control_status("error", message)
                            if not _confirmation_retry:
                                self.overlay_indicator.log(message, kind="error", anchor_hwnd=target_hwnd)
                            self.overlay_indicator.set_border(None)
                            return False
                    except (OSError, ValueError, RuntimeError):
                        logger.warning("Could not verify the scaling output monitor", exc_info=True)
                label = (selected.name if selected
                         else f"PID {target_pid}" if target_pid else "game")
                try:
                    self.overlay_indicator.log(
                        f"Scaling started: {label}", kind="ok",
                        anchor_hwnd=target_hwnd)
                    self.overlay_indicator.set_border(
                        "active", anchor_hwnd=target_hwnd)
                except Exception:
                    pass
            return True

    def _runtime_providers(self, profile: Optional[Profile]) -> set[str]:
        if not profile or not profile.addon_manager_enabled or not self.profile_manager.config.addon_manager_enabled:
            return set()
        providers = set()
        if profile.graphics.reshade.enabled or (
            profile.reshade and profile.reshade.enabled
        ):
            providers.add("reshade")
        if profile.graphics.special_k.enabled:
            providers.add("special-k")
        return providers

    def _valid_replacement_window(self, pid: int, previous: Optional[int], hwnd: int) -> bool:
        if not (self.process_watcher and self.process_watcher.window_identity_valid(pid, hwnd)):
            return False
        logger.info("LS reported a replacement game window for PID %s: HWND %s -> %s", pid, previous, hwnd)
        return True

    def _confirm_scaling_state(
        self,
        expected: bool,
        timeout: float = 3.0,
        *,
        target_pid: Optional[int] = None,
        target_hwnd: Optional[int] = None,
    ) -> bool:
        """Wait for an authoritative LS overlay/log observation when available."""
        self._last_confirmation_wrong_target_pid = None
        self._confirmation_issue = None
        self._confirmation_lost_focus = False
        self._confirmed_target_hwnd = None
        away_since = None
        if self.scaling_state_probe is None:
            logger.warning("Scaling confirmation is unavailable: no LS observation probe is configured")
            return True
        started = time.monotonic()
        deadline = started + timeout
        samples = 0
        last_observation = None
        logger.info("Scaling confirmation started: expected=%s, PID=%s, HWND=%s, timeout=%.1fs",
                    "active" if expected else "idle", target_pid, target_hwnd, timeout)
        while time.monotonic() < deadline:
            focused = True
            if expected and target_pid and target_hwnd and self.process_watcher:
                focused = self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd)
            try:
                observation = self.scaling_state_probe()
                samples += 1
                last_observation = observation
            except Exception:
                self._confirmation_lost_focus = not focused
                self._confirmation_issue = "Companion could not check scaling status. See Debug > Log."
                logger.exception("Lossless Scaling confirmation probe failed")
                return False
            observed_pid = None
            if isinstance(observation, dict):
                observed = observation.get("isActive", observation.get("is_active"))
                try:
                    observed_pid = int(observation.get("pid")) if observation.get("pid") else None
                except (TypeError, ValueError):
                    observed_pid = None
            else:
                observed = observation
            # A fresh LS event can identify the game while an overlay owns
            # focus. A foreground guess is never proof of a different target.
            reported_hwnd = None
            if expected and observed is True and target_pid and target_hwnd and isinstance(observation, dict):
                source = observation.get("detectionSource")
                hwnd = observation.get("hwnd")
                if source == "log_file" and observed_pid == target_pid and hwnd:
                    if hwnd == target_hwnd or self._valid_replacement_window(target_pid, target_hwnd, hwnd):
                        reported_hwnd = hwnd
                        self._confirmed_target_hwnd = hwnd
                    else:
                        observed = None
                elif source == "win32_window_hook" and (observed_pid, hwnd) != (target_pid, target_hwnd):
                    focused = False  # Focus moved between the foreground check and the probe.
            if not focused:
                if away_since is None:
                    away_since = time.monotonic()
                    foreground = self.process_watcher.get_foreground_window_info() if self.process_watcher else None
                    logger.info("Focus left scaling target PID %s / HWND %s after the hotkey; "
                                "foreground=%s PID=%s HWND=%s", target_pid, target_hwnd,
                                getattr(foreground, "name", None), getattr(foreground, "pid", None),
                                getattr(foreground, "hwnd", None))
                if not reported_hwnd:
                    if time.monotonic() - away_since >= self.FOCUS_GRACE_SECONDS:
                        break
                    time.sleep(0.075)
                    continue
            elif away_since is not None:
                logger.info("Focus returned to scaling target PID %s / HWND %s after %.2fs",
                            target_pid, target_hwnd, time.monotonic() - away_since)
                away_since = None
            if observed is expected:
                if (
                    expected
                    and target_pid is not None
                    and observed_pid is not None
                    and observed_pid != target_pid
                ):
                    self._last_confirmation_wrong_target_pid = observed_pid
                    self._confirmation_issue = f"LS scaled a different process (PID {observed_pid})."
                    logger.error("Scaling confirmation found the wrong target: expected PID=%s; observed=%s",
                                 target_pid, observation)
                    return False
                logger.info("Scaling confirmed after %.2fs (%s checks): %s", time.monotonic() - started, samples, observation)
                return True
            time.sleep(0.075)
        logger.error("Scaling not confirmed after %.2fs (%s checks): expected=%s, PID=%s, HWND=%s; last observation=%s",
                     time.monotonic() - started, samples, expected, target_pid, target_hwnd, last_observation)
        evidence = {}
        if self.scaling_confirmation_diagnostics is not None:
            try:
                evidence = self.scaling_confirmation_diagnostics() or {}
                logger.error("LS confirmation evidence: %s", evidence)
            except Exception:
                logger.exception("Could not collect LS confirmation evidence")
        self._confirmation_lost_focus = away_since is not None
        if not expected:
            self._confirmation_issue = f"LS did not confirm stopping within {timeout:g} seconds."
        elif evidence.get("confirmationIssue"):
            self._confirmation_issue = evidence["confirmationIssue"]
        elif self._confirmation_lost_focus:
            self._confirmation_issue = "The target window changed or lost focus before LS confirmed scaling."
        elif evidence.get("logState") is False and evidence.get("currentSequence") != evidence.get("baselineSequence"):
            self._confirmation_issue = "LS reported that scaling stopped during startup."
        elif evidence.get("baselineOverlayHwnd") and evidence.get("stableOverlay") and evidence.get("requiresFreshLog"):
            self._confirmation_issue = "The LS window was already open and no new start event arrived."
        else:
            self._confirmation_issue = f"No LS start event or new output window detected within {timeout:g} seconds."
        return False

    def _set_control_status(self, state: str, message: str) -> None:
        if self.state.scaling_control_status != {"state": state, "message": message}:
            logger.log(logging.ERROR if state == "error" else logging.INFO,
                       "Scaling control [%s]: %s", state, message)
        self.state.scaling_control_status = {"state": state, "message": message}
        if state == "error":
            self.overlay_indicator.set_border(None)

    def _record_scaling_failure(self, active: bool) -> None:
        self._scaling_confirmation_failed = True
        self._failed_scaling_expected_active = active
        if active and not (self.state.benchmark_mode_active or self._verifying_route
                           or self._targeted_gpu_test_active):
            self._consecutive_failed_starts += 1
            logger.warning("Consecutive failed scaling starts: %s", self._consecutive_failed_starts)

    def _reset_scaling_failure_streak(self) -> None:
        self._consecutive_failed_starts = 0
        self._clone_rebuild_attempted = False

    def _rebuild_clone_files(self) -> None:
        runtime = getattr(self.profile_manager, "managed_runtime", None)
        if runtime is None:
            raise RuntimeError("No managed Lossless Scaling runtime is available")
        cfg = self.profile_manager.config
        if not cfg.lossless_scaling_exe_path or not cfg.lossless_source_exe_path:
            raise RuntimeError("The source installation and cloned executable must be configured before rebuilding")
        started = time.monotonic()
        logger.warning("Clone rebuild started: source=%s; clone=%s; private settings=%s (preserved)",
                       cfg.lossless_source_exe_path, cfg.lossless_scaling_exe_path,
                       cfg.lossless_settings_xml_path)
        runtime.rebuild(Path(cfg.lossless_scaling_exe_path), Path(cfg.lossless_source_exe_path), self.asset_store)
        self._clone_rebuild_pending = True
        self._reshade_inis.clear()
        self._last_verified_route_key = None
        logger.warning("Clone rebuild completed in %.2fs; settings, profiles and old clone were preserved",
                       time.monotonic() - started)

    def rebuild_cloned_installation(self) -> dict:
        """Debug action: stop LS and rebuild files without launching or scaling."""
        with self._lock:
            if (self.profile_manager.repair_session or self.state.update_in_progress
                    or self.state.benchmark_mode_active or self.state.gpu_mapping_in_progress):
                raise RuntimeError("Finish settings repair, updates, GPU checks or live tests before rebuilding")
            if self.process_watcher is None:
                raise RuntimeError("No Lossless Scaling process controller is available")
            self._cancel_delayed_scale()
            self._set_control_status("pending", "Stopping Lossless Scaling to rebuild the cloned installation")
            try:
                if (self.process_watcher.check_is_lossless_scaling_running()
                        and not self.process_watcher.stop_lossless_scaling()):
                    raise RuntimeError("Could not stop Lossless Scaling; the clone was left unchanged")
                self._clone_rebuild_attempted = True
                self._set_control_status("pending", "Rebuilding cloned Lossless Scaling program files")
                self._rebuild_clone_files()
            except Exception as error:
                self._scaling_confirmation_failed = True
                self._failed_scaling_expected_active = None
                self._set_control_status("error", f"Clone rebuild failed: {error}")
                logger.exception("Debug clone rebuild failed")
                raise
            self._reset_scaling_to_idle()
            message = "Cloned installation rebuilt. Settings preserved. Start scaling when ready."
            self._set_control_status("confirmed", message)
            return {"path": self.profile_manager.config.lossless_scaling_exe_path,
                    "settingsPreserved": True, "message": message}

    def _reset_scaling_to_idle(self) -> None:
        self._pending_scaling_target = None
        self._pending_profile_restart = None
        self.state.mark_scaling_toggled(False)
        self.state.scaling_owner_profile_id = None
        self.state.scaling_trigger = None
        self.state.scaling_target_pid = None
        self.state.scaling_target_hwnd = None
        self.state.scaling_target_verified_for_minimization = False
        self.overlay_indicator.end_scaling()
        self._scaling_confirmation_failed = False
        self._failed_scaling_expected_active = None

    def _show_scaling_failure(self, reason: str, target_hwnd: Optional[int]) -> None:
        # Recovery closes the old overlay. Reopen it for a single final error,
        # including failures before the retry reached the hotkey.
        self.overlay_indicator.begin_scaling()
        heading = "Auto-scaling failed." if self._is_automatic_start(reason) else "Scaling failed."
        message = self.state.scaling_control_status["message"]
        self.overlay_indicator.log(f"{heading} {message}", kind="error",
                                   anchor_hwnd=target_hwnd, hold_seconds=10.0)

    def _cancel_unfocused_retry(self, reason: str, target_hwnd: Optional[int]) -> bool:
        self._set_control_status("idle", "The target window changed or lost focus. Refocus it and retry scaling.")
        self.overlay_indicator.set_border(None)
        self._show_scaling_failure(reason, target_hwnd)
        self.process_watcher.invalidate_foreground_cache()
        return False

    def _retry_unconfirmed_activation(
        self, selected: Optional[Profile], reason: str,
        target_pid: Optional[int], target_hwnd: Optional[int],
    ) -> bool:
        self._scaling_confirmation_failed = True
        self._failed_scaling_expected_active = None
        logger.warning("Restarting Lossless Scaling after unconfirmed %s activation", reason)
        if not self._recover_unconfirmed_scaling(allow_rebuild=False):
            self._record_scaling_failure(True)
            self._show_scaling_failure(reason, target_hwnd)
            return False
        if not (target_pid and target_hwnd and self.process_watcher.target_is_foreground(target_pid, target_hwnd)):
            return self._cancel_unfocused_retry(reason, target_hwnd)
        refreshed = self.activate_profile(
            selected, force=True, suppress_auto_scale=True, for_scaling=True,
            target_pid=target_pid, target_hwnd=target_hwnd,
        )
        if refreshed is not True:
            self._record_scaling_failure(True)
            self._set_control_status("error", "Could not refresh the profile before retrying scaling")
            self._show_scaling_failure(reason, target_hwnd)
            return False
        retried = self.set_scaling(
            True, selected, reason=reason, force=True, target_pid=target_pid,
            target_hwnd=target_hwnd, _confirmation_retry=True,
        )
        if not retried and self.state.scaling_control_status.get("state") == "error":
            self._show_scaling_failure(reason, target_hwnd)
        return retried

    def _recover_unconfirmed_scaling(self, *, allow_rebuild: bool = True) -> bool:
        """Establish a known idle state before another scaling toggle."""
        with self._lock:
            rebuild_due = (allow_rebuild and self._consecutive_failed_starts >= 3
                           and not self._clone_rebuild_attempted
                           and not (self.state.benchmark_mode_active or self._verifying_route
                                    or self._targeted_gpu_test_active))
            if not self._scaling_confirmation_failed and not rebuild_due:
                return True
            if self.process_watcher is None:
                self._set_control_status("error", "Restart Lossless Scaling before retrying the unconfirmed scaling request")
                return False
            self._set_control_status("pending", "Resetting Lossless Scaling after an unconfirmed request")
            try:
                stopped = (not self.process_watcher.check_is_lossless_scaling_running()
                           or self.process_watcher.stop_lossless_scaling())
            except Exception:
                logger.exception("Could not reset the unconfirmed scaling process")
                stopped = False
            if not stopped:
                self._set_control_status("error", "Could not stop Lossless Scaling for recovery; automatic scaling remains paused")
                return False
            if rebuild_due:
                # One rebuild per failure streak, including a failed rebuild.
                # Never rebuild recursively or in response to automatic events.
                self._clone_rebuild_attempted = True
                self._set_control_status("pending", "Rebuilding Lossless Scaling program files after three failed starts")
                try:
                    self._rebuild_clone_files()
                except Exception as error:
                    logger.exception("Could not rebuild the managed LS program files")
                    self._set_control_status("error", f"Could not rebuild Lossless Scaling program files: {error}")
                    return False
            self._reset_scaling_to_idle()
            logger.info("Unconfirmed scaling reset to idle; the next attempt can launch a fresh LS process")
            return True

    def _instant_stop_scaling(
        self,
        selected: Optional[Profile],
        reason: str,
    ) -> Optional[bool]:
        """Stop confirmed scaling by killing LS. None = use the graceful path."""
        if self.process_watcher is None:
            return None
        try:
            stopped = self.process_watcher.stop_lossless_scaling()
            still_running = self.process_watcher.check_is_lossless_scaling_running()
        except Exception:
            logger.exception("Instant stop kill failed; falling back to hotkey toggle")
            return None
        if not stopped and still_running:
            logger.warning("Instant stop could not close LS; falling back to hotkey toggle")
            return None
        self.overlay_indicator.end_scaling()
        configured_exe = self.profile_manager.config.lossless_scaling_exe_path
        try:
            self.capture_overlay_settings()
        except Exception:
            logger.exception("Instant stop continued without capturing live add-on settings")
        self.state.mark_scaling_toggled(False)
        self._set_control_status("confirmed", "Scaling stopped instantly (Lossless Scaling closed)")
        self.state.scaling_owner_profile_id = None
        self.state.scaling_trigger = None
        self.state.scaling_target_pid = None
        self.state.scaling_target_hwnd = None
        self.state.scaling_target_verified_for_minimization = False
        self.process_watcher.invalidate_foreground_cache()
        # Keep the deployment hotloaded: no parking, no undeploy. A later
        # scale with the same profile needs no restart; a different profile
        # redeploys via activate_profile.
        # Relaunch hidden so the next scale does not pay a cold start.
        def relaunch() -> None:
            try:
                # Deployment, recovery and scaling all hold this lock. Do not
                # launch an old profile halfway through the next operation.
                with self._lock:
                    if (self.state.is_scaling_active or self._scaling_confirmation_failed
                            or self.state.update_in_progress or self.state.benchmark_mode_active
                            or self.profile_manager.repair_session):
                        return
                    self.process_watcher.launch_lossless_scaling(force=True)
            except Exception:
                logger.exception("Instant-stop relaunch of Lossless Scaling failed")

        threading.Thread(target=relaunch, daemon=True, name="LSInstantStopRelaunch").start()
        logger.info("Scaling stopped instantly for %s (Lossless Scaling closed)", reason)
        return True

    def _stop_ls_for_route_change(self, profile: Optional[Profile], reason: str) -> bool:
        """A route change requires process exit, regardless of hotkey readiness."""
        if self._scaling_confirmation_failed or self.process_watcher is None:
            return False
        self._set_control_status("pending", "Stopping Lossless Scaling to change its GPU/display route")
        try:
            stopped = self.process_watcher.stop_lossless_scaling()
        except Exception:
            logger.exception("Could not close Lossless Scaling for %s", reason)
            stopped = False
        if not stopped:
            self._record_scaling_failure(False)
            self._set_control_status("error", "Could not close Lossless Scaling for the GPU/display change; settings were preserved")
            return False
        self._reset_scaling_to_idle()
        self.process_watcher.invalidate_foreground_cache()
        try:
            self.capture_overlay_settings()
        except Exception:
            logger.exception("Route change continued without capturing live add-on settings")
        logger.info("Lossless Scaling closed for %s; route changes can now be applied", reason)
        return True

    def scale_focused_after_delay(self, delay_seconds: float = 5.0) -> float:
        """Scale whatever window is focused when the delay elapses. Restarts."""
        if self.state.update_in_progress:
            raise RuntimeError("Companion is installing updates")
        try:
            delay = float(delay_seconds)
        except (TypeError, ValueError):
            delay = 5.0
        delay = min(max(delay, 1.0), 30.0)
        previous = getattr(self, "_delayed_scale_timer", None)
        if previous is not None:
            try:
                previous.cancel()
            except Exception:
                pass
        self._set_control_status(
            "pending",
            f"Scale Now: focus the target window — scaling in {delay:.0f}s",
        )
        logger.info("Scale Now scheduled in %.0fs", delay)

        def fire() -> None:
            self._delayed_scale_timer = None
            logger.info("Scale Now timer elapsed; activating the foreground target")
            self._clear_missing_scaling_session()
            if self.state.is_scaling_active:
                logger.info("Scale Now skipped; scaling is already active")
                self._set_control_status("confirmed", "Scale Now skipped; scaling is already active")
                return
            self._scale_foreground()

        timer = threading.Timer(delay, fire)
        timer.daemon = True
        timer.name = "LSScaleNow"
        self._delayed_scale_timer = timer
        timer.start()
        return delay

    def _cancel_delayed_scale(self) -> None:
        timer = getattr(self, "_delayed_scale_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            self._delayed_scale_timer = None
            logger.info("Cancelled pending Scale Now timer")

    def toggle_scaling(self, profile: Optional[Profile] = None, *, reason: str) -> bool:
        return self.set_scaling(
            not self.state.is_scaling_active, profile, reason=reason, force=True
        )

    def handle_override_hotkey(self) -> bool:
        """Route the user's proxy hotkey through the profile for the foreground window."""
        if not self.profile_manager.config.override_lossless_hotkey:
            return False
        return self._scale_foreground()

    def _clear_missing_scaling_session(self) -> None:
        if (self.state.is_scaling_active and self.process_watcher
                and not self.process_watcher.check_is_lossless_scaling_running()):
            self.reconcile_observed_scaling_state(False)

    def _scale_foreground(self) -> bool:
        """Shared explicit scale action for the shortcut and delayed Scale Now."""
        completed = False
        try:
            completed = self._scale_foreground_request()
            return completed
        finally:
            # Rejections and exceptions can happen before set_scaling owns
            # the request. Never leave the hotkey's pending border behind.
            if not completed:
                self.overlay_indicator.set_border(None)

    def _scale_foreground_request(self) -> bool:
        if self.state.update_in_progress:
            return False
        self._clear_missing_scaling_session()
        target = self.process_watcher.get_foreground_window_info() if self.process_watcher else None
        was_active = self.state.is_scaling_active
        action = ("stopping scaling"
                  if was_active else "starting scaling")
        try:
            self.overlay_indicator.log(f"Hotkey received: {action}",
                                       kind="hotkey")
            self.overlay_indicator.set_border("pending")
        except Exception:
            pass
        if not self.process_watcher:
            return False
        diagnostic_target = self.state.diagnostic_scaling_target
        if diagnostic_target and (
            target is None or (target.pid, target.hwnd) != diagnostic_target[:2]
        ):
            # Do not restart/apply an unrelated foreground profile before the
            # scoped start guard gets a chance to reject its scaling request.
            return False
        if was_active:
            session_pid = int(self.state.scaling_target_pid or 0)
            session_hwnd = int(self.state.scaling_target_hwnd or 0)
            if (target is not None and session_pid and session_hwnd
                    and (int(target.pid), int(target.hwnd)) != (session_pid, session_hwnd)):
                # Hotkey on a different window: switch sessions instead of
                # merely toggling the current one off.
                logger.info(
                    "Hotkey switching scaling from PID %s to foreground PID %s",
                    session_pid, target.pid,
                )
                if not self.set_scaling(
                    False,
                    self.state.current_active_profile,
                    reason="override_hotkey_switch",
                    force=True,
                ):
                    return False
            else:
                return self.set_scaling(
                    False,
                    self.state.current_active_profile,
                    reason="override_hotkey",
                    force=True,
                )
        if not target:
            self._set_control_status("error", "No foreground window was available for scaling")
            return False
        recovering = self._scaling_confirmation_failed
        if not self._recover_unconfirmed_scaling():
            return False
        try:
            self.overlay_indicator.set_border(
                "pending", anchor_hwnd=target.hwnd, immediate=True)
        except Exception:
            pass
        profile = self.profile_manager.match_target_profile(
            process_name=target.name,
            executable_path=target.exe_path,
        )
        if profile is None:
            profile = next(
                (item for item in self.profile_manager.config.profiles if item.is_default),
                None,
            )
        if profile is None:
            self._set_control_status("error", "No default Lossless Scaling profile is available")
            return False
        if diagnostic_target and profile.id != diagnostic_target[2]:
            return False
        refreshed = self.activate_profile(
            profile,
            target.exe_path,
            force=recovering or not self.profile_preparation.is_prepared(profile, target.pid, target.hwnd),
            target_pid=target.pid,
            target_hwnd=target.hwnd,
            suppress_auto_scale=True,
            for_scaling=True,
        )
        if refreshed is False:
            if recovering:
                self._record_scaling_failure(True)
                self._set_control_status("error", "Could not reload the profile for manual recovery")
            elif self.state.scaling_control_status.get("state") != "error":
                self._set_control_status("error", "Could not apply the selected profile before scaling")
            return False
        with self._lock:
            # Automatic activation may finish while profile preparation waits
            # for this lock. This request already chose START above; sending a
            # second native toggle would turn that successful session off.
            if (self.state.is_scaling_active
                    and self.state.scaling_target_pid == target.pid
                    and self.state.scaling_target_hwnd == target.hwnd):
                logger.info("Foreground start already completed for PID %s / HWND %s; no second toggle",
                            target.pid, target.hwnd)
                self.overlay_indicator.set_border("active", anchor_hwnd=target.hwnd)
                return True
            return self.set_scaling(
                True,
                profile,
                reason="override_hotkey",
                force=True,
                target_pid=target.pid,
                target_hwnd=target.hwnd,
            )

    def handle_scaling_target_closed(self) -> None:
        """Close the old host without toggling on the newly focused window."""
        with self._lock:
            if not self.state.is_scaling_active:
                return
            try:
                owner = self.state.current_active_profile
                label = owner.name if owner else "game"
            except Exception:
                label = "game"
            logger.info("Scaling target closed; ending scaling session for '%s'", label)
            stopped = False
            if self.process_watcher:
                try:
                    stopped = self.process_watcher.stop_lossless_scaling()
                except Exception:
                    logger.exception("Could not stop Lossless Scaling after its target closed")
            self._pending_profile_restart = None
            self.state.mark_scaling_toggled(False)
            self.overlay_indicator.end_scaling()
            if stopped:
                self._set_control_status("confirmed", "Scaling target closed")
            else:
                self._record_scaling_failure(False)
                self._set_control_status("error", "Could not stop Lossless Scaling after its target closed")
            self.state.scaling_owner_profile_id = None
            self.state.scaling_trigger = None
            self.state.scaling_target_pid = None
            self.state.scaling_target_hwnd = None
            self.state.scaling_target_verified_for_minimization = False
            if self.process_watcher:
                try:
                    self.process_watcher.invalidate_foreground_cache()
                except Exception:
                    pass

    def observe_scaling_target(self, target: Dict) -> None:
        """Apply a monitor sample without letting foreground guesses replace the game."""
        # A sample taken during a hotkey or profile transition can already be
        # obsolete when that operation finishes. The next poll reads LS again.
        if not self._lock.acquire(blocking=False):
            return
        try:
            active = target["isActive"]
            source = target["detectionSource"]
            pid, hwnd = self.state.scaling_target_pid, self.state.scaling_target_hwnd
            running = self.state.is_scaling_active
            if running and (not active or self._output_missing_since is not None) and self._output_interrupted(target):
                return
            if not running:
                self._output_missing_since = None
            if running and active and pid and self.state.scaling_target_verified_for_minimization:
                if source == "log_file" and target.get("pid") == pid and target.get("hwnd") and target["hwnd"] != hwnd:
                    replacement = target["hwnd"]
                    if not self._valid_replacement_window(pid, hwnd, replacement):
                        return
                    self.state.scaling_target_hwnd = replacement
                    self._pending_display_handoff = None
                elif source != "log_file" and (target.get("pid"), target.get("hwnd")) != (pid, hwnd):
                    # The LS output is alive, but a foreground helper or overlay
                    # supplies no evidence that the scaled source changed.
                    previous = self.state.current_scaled_target
                    if (previous.get("pid"), previous.get("hwnd")) == (pid, hwnd):
                        return
                    target = dict(target, pid=pid, hwnd=hwnd, processName=None, windowTitle=None,
                                  exePath=None, detectionSource="session")
            self.state.current_scaled_target = target
            new_source = (active and source == "log_file" and target.get("pid") and target["pid"] != pid)
            needs_identity = (active and self.profile_manager.config.minimize_other_windows_on_scale
                              and not self.state.scaling_target_verified_for_minimization)
            if source != "unknown" and (active != running or new_source or needs_identity):
                if running and not active:
                    logger.info("Scaling ended for PID %s / HWND %s (evidence: %s)", pid, hwnd, source)
                self.reconcile_observed_scaling_state(active, target)
        finally:
            self._lock.release()

    def _output_interrupted(self, target: Dict) -> bool:
        """Debounce a missing output window only. Logged stops and exits are final."""
        now = time.monotonic()
        pid, hwnd = self.state.scaling_target_pid, self.state.scaling_target_hwnd
        stop = self._pending_native_stop
        requested = stop and stop[1:] == (pid, hwnd) and now - stop[0] <= 5.0
        if target["detectionSource"] == "overlay_absent" and not requested:
            if self._output_missing_since is None:
                self._output_missing_since = now
                logger.info("LS output window disappeared for PID %s / HWND %s; waiting %.1fs for recovery",
                            pid, hwnd, self.OUTPUT_GRACE_SECONDS)
            if now - self._output_missing_since < self.OUTPUT_GRACE_SECONDS:
                return True
        if self._output_missing_since is not None:
            if target["isActive"]:
                logger.info("LS output returned for PID %s / HWND %s after %.2fs",
                            pid, hwnd, now - self._output_missing_since)
            self._output_missing_since = None
        return False

    def reconcile_observed_scaling_state(self, active: bool, target: Optional[Dict] = None) -> None:
        """Apply window side effects when LS changes state outside our hotkey path."""
        with self._lock:
            previous = self.state.is_scaling_active
            previously_verified = previous and self.state.scaling_target_verified_for_minimization
            previous_target_pid = self.state.scaling_target_pid
            candidate = self._pending_native_stop
            if not active and previous and candidate:
                self._pending_native_stop = None
                pressed_at, pid, hwnd = candidate
                if (time.monotonic() - pressed_at <= 5.0
                        and pid == self.state.scaling_target_pid
                        and hwnd == self.state.scaling_target_hwnd):
                    self._remember_manual_stop(pid)
            if active and not previous:
                # A native start also supersedes the previous session's mismatch.
                self.display_calibration_error_at = None
            self.state.is_scaling_active = active
            if active is self._failed_scaling_expected_active:
                self._scaling_confirmation_failed = False
                self._failed_scaling_expected_active = None
            if active:
                self._reset_scaling_failure_streak()
            if active and target:
                try:
                    observed_pid = int(target.get("pid") or 0) or None
                except (TypeError, ValueError):
                    observed_pid = None
                try:
                    observed_hwnd = int(target.get("hwnd") or 0) or None
                except (TypeError, ValueError):
                    observed_hwnd = None
                verified_target = bool(
                    observed_pid and target.get("detectionSource") == "log_file"
                )
                pending_target = self._pending_scaling_target
                if pending_target and not verified_target:
                    # A late overlay can appear after focus has moved to
                    # Explorer. Intent alone does not prove its capture source,
                    # and the new foreground must never become the game.
                    verified_target = bool(
                        (observed_pid, observed_hwnd) == pending_target
                        and self.process_watcher
                        and self.process_watcher.window_identity_valid(*pending_target)
                    )
                    if not verified_target:
                        observed_pid = observed_hwnd = None
                        target = {**target, "pid": None, "hwnd": None,
                                  "processName": None, "exePath": None, "windowTitle": None,
                                  "detectionSource": "overlay_window"}
                        self.state.current_scaled_target = dict(target)
                if not verified_target and not pending_target and self.process_watcher:
                    expected_name = target.get("processName")
                    if str(expected_name or "").casefold() == "losslessscaling.exe":
                        expected_name = None
                    recent = self.process_watcher.recent_unscaled_foreground_target(
                        expected_name
                    )
                    if recent:
                        observed_pid = recent.pid
                        observed_hwnd = recent.hwnd
                        verified_target = True
                        logger.info(
                            "Using recent pre-scaling foreground HWND %s / PID %s for peer minimization",
                            observed_hwnd,
                            observed_pid,
                        )
                if verified_target:
                    self._pending_scaling_target = None
                # A later foreground/overlay guess must not replace a source
                # already verified for this active scaling session.
                if verified_target or not previously_verified:
                    self.state.scaling_target_pid = observed_pid
                    self.state.scaling_target_hwnd = observed_hwnd
                    self.state.scaling_target_verified_for_minimization = verified_target
                if not previous:
                    self._remember_scaling_display(observed_hwnd)
                matched = self.profile_manager.match_target_profile(
                    process_name=target.get("processName"),
                    executable_path=target.get("exePath"),
                )
                if matched is not None and (
                    self.state.current_active_profile is None
                    or self.state.current_active_profile.id != matched.id
                ):
                    logger.info(
                        "Detected scaled window '%s'; matched profile '%s'",
                        target.get("processName"),
                        matched.name,
                    )
                    self.state.current_active_profile = matched
            elif not active:
                if previous:
                    self._pending_scaling_target = None
                self.state.scaling_target_pid = None
                self.state.scaling_target_hwnd = None
                self.state.scaling_target_verified_for_minimization = False
            if not active:
                self._output_route_error = None
            # A source/overlay liveness observation does not prove placement.
            if not (active and self._output_route_error):
                self._set_control_status(
                    "confirmed",
                    f"Observed Lossless Scaling {'active' if active else 'idle'}",
                )
            if previous == active:
                if (active and self.profile_manager.config.minimize_other_windows_on_scale
                        and self.state.scaling_target_verified_for_minimization
                        and (not previously_verified or previous_target_pid != self.state.scaling_target_pid)):
                    self._minimize_other_windows()
                return
            if active and self.profile_manager.config.minimize_other_windows_on_scale:
                self._minimize_other_windows()
            if active:
                label = str((target or {}).get("processName") or "game")
                try:
                    anchor = int((target or {}).get("hwnd") or 0) or None
                except (TypeError, ValueError):
                    anchor = None
                try:
                    self.overlay_indicator.begin_scaling()
                    self.overlay_indicator.log(
                        f"Scaling started (native hotkey): {label}",
                        kind="ok", anchor_hwnd=anchor)
                    self.overlay_indicator.set_border("active" if anchor else None,
                                                      anchor_hwnd=anchor)
                except Exception:
                    pass
            else:
                try:
                    self.overlay_indicator.end_scaling()
                except Exception:
                    pass

    def reconcile_window_management_setting(self) -> None:
        """Apply a changed minimize setting immediately to the current scaling state."""
        with self._lock:
            enabled = bool(self.profile_manager.config.minimize_other_windows_on_scale)
            newly_enabled = enabled and not self._minimize_setting_enabled
            self._minimize_setting_enabled = enabled
            if (
                self.state.is_scaling_active
                and newly_enabled
            ):
                self._minimize_other_windows()

    def apply_general_gpu_settings(self) -> None:
        """Apply a deliberate default-GPU edit to profiles that inherit it."""
        with self._lock:
            self.refresh_gpu_selections()
            active = self.state.current_active_profile
            if not active:
                return
            profile = self.profile_manager.get_profile_by_id(active.id) or active
            if self._profile_gpu_route_ids(profile)[0]:
                # An explicit profile GPU remains authoritative. A fixed
                # output display alone does not override the general GPU.
                return
            if self.state.is_scaling_active:
                self._queue_profile_restart(profile)
                self._set_control_status("pending", "GPU settings saved; return to the scaled application to apply them")
                return
            # This is an explicit settings change, so a calibration restart
            # moments ago must not prevent applying the new route.
            self._last_gpu_route_relaunch_at = 0.0
            self.activate_profile(
                profile, force=True, suppress_auto_scale=True,
                target_hwnd=self.state.current_foreground_hwnd,
            )
            if self.process_watcher:
                self.process_watcher.invalidate_foreground_cache()

    @staticmethod
    def _profile_gpu_route_ids(profile: Optional[Profile]) -> tuple[int, int]:
        values = profile.native_scaling_settings if profile else {}
        try:
            gpu_id = int(values.get("PreferredGpuId") or 0)
        except (TypeError, ValueError):
            gpu_id = 0
        try:
            display_id = int(values.get("OutputDisplayId") or 0)
        except (TypeError, ValueError):
            display_id = 0
        return max(0, gpu_id), max(0, display_id)

    def _queue_profile_restart(self, profile: Profile) -> None:
        self._pending_profile_restart = {
            "profile_id": profile.id,
            "pid": self.state.scaling_target_pid,
            "hwnd": self.state.scaling_target_hwnd,
            "session": self.state.last_scale_toggle_time,
            "ready_at": time.monotonic() + 0.75,
        }
        self._set_control_status(
            "pending", "Profile saved; close the editor and return to the scaled application to reload scaling"
        )

    def profile_reload_pending(self, profile_id: str) -> bool:
        pending = self._pending_profile_restart
        return bool(pending and pending["profile_id"] == profile_id)

    def capture_active_addon_config(self) -> bool:
        """Refresh editor state and preserve the existing explicit reload workflow."""
        return self.capture_overlay_settings(queue_reload=True)

    def refresh_profile_editor_state(self) -> bool:
        """Refresh native edits when idle; dashboard reads never wait on a start."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self.refresh_gpu_selections()
            if self.profile_manager.config.addon_manager_enabled:
                self.capture_active_addon_config()
            return True
        finally:
            self._lock.release()

    def capture_overlay_settings(self, *, queue_reload: bool = False) -> bool:
        """Save the deployed owner's edits even when idle focus has moved elsewhere."""
        with self._lock:
            config = self.profile_manager.config
            executable = config.lossless_scaling_exe_path
            if not executable or self.profile_manager.repair_session:
                return False
            try:
                manifest = self.deployment_manager._read_manifest(executable)
                owner_id = manifest.get("profile_id")
                if not isinstance(owner_id, str) or not owner_id:
                    return False
                profile = self.profile_manager.get_profile_by_id(owner_id)
                if not profile:
                    return False
            except (OSError, ValueError, RuntimeError):
                logger.warning("Could not identify the deployed profile for overlay edits", exc_info=True)
                return False

            changed = False
            if config.addon_manager_enabled and any(
                isinstance(entry, dict) and entry.get("role") == "addon_manager_config"
                and entry.get("relative_path") == "addons/config.json"
                for entry in manifest.get("files", [])
            ):
                try:
                    changed = self.addon_configs.capture(profile, executable)
                    active = self.state.current_active_profile
                    if changed and active and active.id == profile.id:
                        self.state.current_active_profile = profile
                        if queue_reload and self.state.is_scaling_active:
                            self.addon_configs.mark_native_reload(profile)
                            self._queue_profile_restart(profile)
                except (OSError, ValueError, RuntimeError):
                    logger.warning("Could not save add-on settings for %s", profile.name, exc_info=True)
            try:
                return self.reshade_profiles.capture_deployed(executable, manifest, owner=profile) or changed
            except (OSError, ValueError, RuntimeError):
                logger.warning("Could not save ReShade settings for %s", profile.name, exc_info=True)
                return changed

    def apply_saved_profile(
        self, profile: Profile, *,
        native_settings: Optional[LosslessSettingsXml] = None,
        template_title: Optional[str] = None,
    ) -> None:
        """Apply an idle edit, or queue one reload of the existing scaling target."""
        with self._lock:
            self._pending_native_failed = False
            if native_settings is not None and native_settings.path.is_file():
                # Keep the original template across successive renames/edits.
                self._pending_native_profiles.setdefault(
                    profile.id, (native_settings, template_title)
                )
            active = self.state.current_active_profile
            if self.state.is_scaling_active:
                if active and active.id == profile.id:
                    self._queue_profile_restart(profile)
                return
            self._flush_pending_native_profiles()
            if active and active.id == profile.id:
                self.activate_profile(profile, force=True, suppress_auto_scale=True)

    def _write_pending_native_profiles(self) -> None:
        """Write saved XML values only while their host is stopped."""
        for profile_id, (settings, template_title) in list(self._pending_native_profiles.items()):
            profile = self.profile_manager.get_profile_by_id(profile_id)
            if profile and settings.path.is_file():
                native_title = self._native_profile_title(profile, settings)
                values = dict(profile.native_scaling_settings)
                pattern = self._native_target_pattern(profile)
                if pattern:
                    values["Path"] = pattern
                config = self.profile_manager.config
                if config.lossless_control_configured and config.disable_native_auto_scale:
                    values["AutoScale"] = False
                if profile.is_default:
                    if not settings.update_profile(native_title, values):
                        raise RuntimeError("The native Lossless Scaling default profile could not be found")
                else:
                    settings.upsert_profile(
                        native_title, values, template_title=template_title
                    )
                if profile.lossless_profile_title != native_title:
                    profile.lossless_profile_title = native_title
                    self.profile_manager.save_config()
            self._pending_native_profiles.pop(profile_id, None)

    def _flush_pending_native_profiles(self) -> None:
        if not self._pending_native_profiles:
            return
        was_running = bool(
            self.process_watcher and self.process_watcher.check_is_lossless_scaling_running()
        )
        if was_running and not self.process_watcher.stop_lossless_scaling():
            raise RuntimeError("Lossless Scaling could not be stopped for the profile settings update")
        try:
            self._write_pending_native_profiles()
        finally:
            if was_running and not self.process_watcher.launch_lossless_scaling(force=True):
                raise RuntimeError("Lossless Scaling could not be restarted after updating profile settings")

    def reconcile_pending_addon_settings(self) -> None:
        """Reload saved edits after editing ends and the original game regains focus."""
        with self._lock:
            if (self.profile_changes_blocked() or self.profile_manager.repair_session
                    or self.state.update_in_progress or self.state.benchmark_mode_active):
                return
            pending = self._pending_profile_restart
            active = self.state.current_active_profile
            if pending and (
                not self.state.is_scaling_active or not active
                or active.id != pending["profile_id"]
                or self.state.scaling_target_pid != pending["pid"]
                or self.state.scaling_target_hwnd != pending["hwnd"]
                or self.state.last_scale_toggle_time != pending["session"]
            ):
                self._pending_profile_restart = pending = None
            if pending:
                pid, hwnd = pending["pid"], pending["hwnd"]
                if not pid or not hwnd or not self.process_watcher:
                    self._set_control_status("pending", "Profile saved; stop and restart scaling to apply it (target unavailable)")
                    return
                if (time.monotonic() < pending["ready_at"]
                        or not self.process_watcher.maintain_scaling_target_foreground(pid, hwnd)):
                    return
                profile = self.profile_manager.get_profile_by_id(pending["profile_id"])
                if profile is None:
                    self._pending_profile_restart = None
                    return
                # Consume before executing: failures never create a restart loop.
                self._pending_profile_restart = None
                try:
                    self.resolve_deployment_files(profile)
                    self.overlay_indicator.log(
                        f"Profile updated; restarting scaling: {profile.name}", anchor_hwnd=hwnd
                    )
                    self.overlay_indicator.set_border("pending", anchor_hwnd=hwnd)
                    if not self.process_watcher.stop_lossless_scaling():
                        raise RuntimeError("Could not stop Lossless Scaling to apply profile changes")
                    self.state.mark_scaling_toggled(False)
                    self.state.scaling_owner_profile_id = None
                    self.state.scaling_trigger = None
                    self.state.scaling_target_pid = None
                    self.state.scaling_target_hwnd = None
                    self.state.scaling_target_verified_for_minimization = False
                    self._write_pending_native_profiles()
                    self.activate_profile(
                        profile, force=True, suppress_auto_scale=True,
                        target_pid=pid, target_hwnd=hwnd, for_scaling=True,
                    )
                    if not self.process_watcher.launch_lossless_scaling(force=True):
                        raise RuntimeError("Could not restart Lossless Scaling after profile changes")
                    if self.profile_changes_blocked() or not self.process_watcher.maintain_scaling_target_foreground(pid, hwnd):
                        raise RuntimeError("Profile applied; return to the application and start scaling again")
                    if not self.set_scaling(
                        True, profile, reason="profile_edit", target_pid=pid, target_hwnd=hwnd
                    ):
                        raise RuntimeError("Profile applied, but scaling could not be resumed")
                except Exception as error:
                    logger.exception("Could not reload the edited scaling profile")
                    self._pending_native_failed = bool(self._pending_native_profiles)
                    if not self.state.is_scaling_active:
                        # Leave the host available for a deliberate retry even
                        # when applying XML/deployment changes failed.
                        try:
                            if not self.process_watcher.check_is_lossless_scaling_running():
                                self.process_watcher.launch_lossless_scaling(force=True)
                        except Exception:
                            logger.exception("Could not restore the idle Lossless Scaling host")
                    self._set_control_status("error", str(error))
                    self.overlay_indicator.log(str(error), kind="error", anchor_hwnd=hwnd)
                    self.overlay_indicator.set_border(None)
                return
            if not self.state.is_scaling_active:
                if self._pending_native_failed:
                    return
                try:
                    self._flush_pending_native_profiles()
                except Exception as error:
                    self._pending_native_failed = True
                    self._set_control_status("error", str(error))
                    logger.exception("Could not apply saved native profile settings")
                    return
                if active:
                    profile = self.profile_manager.get_profile_by_id(active.id) or active
                    if self.addon_configs.has_pending(profile):
                        self.activate_profile(profile, force=True, suppress_auto_scale=True)

    def queue_reshade_hotkey_reload(self) -> None:
        """ReShade and the host read menu bindings at startup; use the normal safe reload."""
        with self._lock:
            profile = self.state.current_active_profile
            if not profile or not profile.addon_manager_enabled or not (profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled)):
                return
            self.addon_configs.mark_edited(profile)
            if self.state.is_scaling_active:
                self._queue_profile_restart(profile)

    def save_addon_config(self, profile_id: str, data: Dict) -> Profile:
        """Serialize profile edits with deployment and scaling transitions."""
        with self._lock:
            existing = self.profile_manager.get_profile_by_id(profile_id)
            if existing is None:
                raise ValueError("Save the profile before editing its add-ons")
            profile = existing.model_copy(deep=True)
            profile.addon_config = data
            self.graphics_resolver.select_neural_runtime(profile)
            self.addon_configs.catalog(self.asset_store.list_packages())
            self.addon_configs.materialize(
                profile,
                reshade_enabled=bool(profile.graphics.reshade.enabled or (profile.reshade and profile.reshade.enabled)),
                hotkey=self.profile_manager.config.reshade_overlay_hotkey,
            )
            if profile == existing:
                return existing
            self.addon_configs.mark_edited(profile)
            self.profile_manager.add_or_update_profile(profile)
            active = self.state.current_active_profile
            if active and active.id == profile.id:
                if self.state.is_scaling_active:
                    self.state.current_active_profile = profile
                    self._queue_profile_restart(profile)
                else:
                    self.activate_profile(profile, force=True, suppress_auto_scale=True)
            return profile

    def _streaming_gpu_route(self) -> Optional[Dict]:
        """A session override uses physical identity and the calibrated LS index."""
        if (not self.profile_manager.config.sunshine_match_encoder_gpu
                or self.state.benchmark_mode_active or self.state.gpu_mapping_in_progress
                or self._targeted_gpu_test_active):
            return None
        name = self.sunshine_sessions.gpu_name()
        if not name:
            return None
        from .gpu_selections import match_device
        selected = match_device(self.gpu_router.detect().get("gpus", []), None, name, gpu=True)
        if selected is None:
            return None
        return self.gpu_router.route_for_gpu(selected["deviceId"], selected["name"])

    def _desired_gpu_route(
        self, profile: Optional[Profile], target_hwnd: Optional[int], *,
        refresh_selections: bool = True,
    ) -> Dict:
        if refresh_selections:
            self.refresh_gpu_selections()
        profile_gpu_id, profile_display_id = self._profile_gpu_route_ids(profile)
        config = self.profile_manager.config
        streaming_route = self._streaming_gpu_route()
        if streaming_route:
            # Only the rendering GPU is overridden. Keep the profile's output
            # monitor or follow its target window, including virtual displays.
            output = (self.gpu_router.route_for_ls_ids(0, profile_display_id)
                      if profile_display_id else
                      self.gpu_router.route_for_window(target_hwnd) if target_hwnd else None)
            if output:
                for key in ("lsDisplayId", "deviceName"):
                    streaming_route[key] = output.get(key, streaming_route.get(key))
            return streaming_route
        # An explicit preferred-GPU pin is user intent: honor it instead of
        # chasing the foreground window across displays. Previously the pin
        # was silently discarded whenever auto-routing was on, so Browser and
        # Game profiles flapped between GPUs on every foreground switch.
        pinned = bool(
            config.preferred_scaling_gpu_device_id
            or config.preferred_scaling_gpu_name
        )
        follow_window = bool(config.auto_route_gpu_to_display and not pinned)
        route = self.gpu_router.route_for_gpu(
            None if profile_gpu_id or follow_window else config.preferred_scaling_gpu_device_id,
            None if profile_gpu_id or follow_window else config.preferred_scaling_gpu_name,
        )
        if not follow_window and not profile_gpu_id and route.get("gpuDeviceId"):
            # A pinned GPU without a window context still needs a concrete
            # output: resolve the pin GPU's own (primary-first) display so the
            # Settings rewrite carries a validated LS display ID, never 0.
            try:
                inventory = self.gpu_router.detect()
                connected = [
                    item for item in inventory["displays"]
                    if str(item.get("gpuDeviceId") or "").casefold()
                    == str(route.get("gpuDeviceId") or "").casefold()
                ]
                if connected:
                    connected.sort(key=lambda item: (
                        not bool(item.get("primary")),
                        int(item.get("lsDisplayId") or 0),
                    ))
                    route["lsDisplayId"] = int(
                        connected[0].get("lsDisplayId") or 0)
            except Exception:
                logger.debug("Pinned GPU display resolution failed",
                             exc_info=True)
        if target_hwnd and (follow_window or not profile_display_id):
            detected = self.gpu_router.route_for_window(target_hwnd)
            if detected:
                if follow_window:
                    route = detected
                else:
                    # GPU selection and output selection are independent.
                    # A rendering-GPU pin must still follow the app's monitor.
                    route["lsDisplayId"] = detected.get("lsDisplayId", 0)
                    route["deviceName"] = detected.get("deviceName", "")
        if profile_gpu_id or profile_display_id:
            selected = self.gpu_router.route_for_ls_ids(
                profile_gpu_id, profile_display_id
            )
            if profile_gpu_id or (follow_window and profile_display_id):
                # The profile can move the app to a different monitor. Match
                # that monitor's GPU, rather than its pre-move window location.
                route["lsGpuId"] = selected["lsGpuId"]
                route["gpuDeviceId"] = selected["gpuDeviceId"]
                route["gpuName"] = selected.get("gpuName")
            if profile_display_id:
                route["lsDisplayId"] = selected["lsDisplayId"]
                route["deviceName"] = selected["deviceName"]
        return route

    def refresh_gpu_selections(self, inventory=None, *, wait=True):
        if self._targeted_gpu_test_active:
            # Dashboard snapshots may read progress while the test owns the
            # controller lock. Do not remap profiles or block those snapshots.
            return inventory if inventory is not None else self.gpu_router.detect()
        if not self._lock.acquire(blocking=wait):
            return inventory if inventory is not None else self.profile_manager.config.gpu_inventory_snapshot
        try:
            if inventory is None:
                inventory = self.gpu_router.detect()
            self.gpu_selections.refresh(inventory)
            return inventory
        finally:
            self._lock.release()

    @staticmethod
    def _adapter_report_dir(profile_manager) -> Optional[str]:
        try:
            from .adapter_report import report_directory

            return str(report_directory(Path(profile_manager.config_dir)))
        except Exception:
            return None

    @staticmethod
    def _gpu_route_key(route: Dict) -> str:
        return f"{int(route.get('lsGpuId', 0))}:{int(route.get('lsDisplayId', 0))}:{route.get('deviceName', '')}"

    def _note_route_verified(self, route_key: Optional[str],
                             ghost_signature: str = "") -> None:
        """Record a proven route plus the ghost population it was proven under."""
        if route_key is not None:
            self._last_verified_route_key = route_key
        self._last_verified_ghost_signature = ghost_signature or ""

    def _ghost_signature_now(self) -> str:
        """Current DXGI ghost population; "" when unknown or ghost-free."""
        try:
            from .gpu_router import ghost_signature

            return ghost_signature(
                self.gpu_router.detect().get("dxgiAdapterCounts"))
        except Exception:
            return ""

    def _gpu_route_relaunch_due(self) -> bool:
        return (
            time.monotonic() - self._last_gpu_route_relaunch_at
        ) >= self.GPU_ROUTE_RELAUNCH_COOLDOWN_SECONDS

    def gpu_map_status(self) -> Dict:
        """Report whether the calibrated LS GPU map matches this machine.

        Returns one of ok (map present and fingerprint matches), stale
        (topology changed since calibration), missing (GPU/display routes are
        incomplete), or unnecessary (at most one GPU and one display).
        Callers should fail loudly on stale and warn on missing.
        """
        from .gpu_router import inventory_fingerprint, _ls_id_for_device, _normalize_gpu_map

        inventory = self.gpu_router.detect()
        live = inventory_fingerprint(inventory)
        gpu_count = len(inventory.get("gpus", []))
        displays = inventory.get("displays", [])
        config = self.profile_manager.config
        display_map = _normalize_gpu_map(getattr(config, "ls_display_id_map", None))
        mapped_displays = sum(str(item.get("deviceName") or "").casefold() in display_map
                              for item in displays)
        stored = dict(getattr(config, "ls_gpu_id_map", None) or {})
        recorded = getattr(config, "ls_gpu_map_fingerprint", None)
        normalized = _normalize_gpu_map(stored)
        slots = [_ls_id_for_device(gpu.get("deviceId", ""), normalized)
                 for gpu in inventory.get("gpus", [])]
        mapped_count = sum(slot is not None for slot in slots)
        if gpu_count < 2 and len(displays) < 2:
            state = "unnecessary"
        elif not stored:
            state = "missing"
        elif not recorded or recorded != live:
            state = "stale"
        elif mapped_count != gpu_count:
            state = "missing"
        elif len(set(slots)) != gpu_count:
            state = "stale"
        elif len(displays) > 1 and mapped_displays != len(displays):
            state = "missing"
        else:
            state = "ok"
        from .gpu_router import ghost_signature, GpuRouter

        counts = inventory.get("dxgiAdapterCounts") or {}
        ghosts = GpuRouter._dxgi_ghosts(inventory.get("gpus", []), counts)
        return {
            "state": state,
            "gpuCount": gpu_count,
            "liveFingerprint": live,
            "recordedFingerprint": recorded,
            "mappedGpus": mapped_count,
            "displayCount": len(displays),
            "mappedDisplays": mapped_displays,
            "ghostSignature": ghost_signature(counts),
            "ghosts": ghosts,
        }

    def rollback_gpu_map(self) -> bool:
        """Restore the pre-calibration maps; returns False when none exists."""
        config = self.profile_manager.config
        previous_gpu = dict(getattr(config, "ls_gpu_id_map_previous", None) or {})
        if not previous_gpu:
            return False
        config.ls_gpu_id_map_previous = dict(config.ls_gpu_id_map or {})
        config.ls_gpu_id_map = previous_gpu
        previous_display = dict(
            getattr(config, "ls_display_id_map_previous", None) or {})
        config.ls_display_id_map_previous = dict(
            getattr(config, "ls_display_id_map", None) or {})
        config.ls_display_id_map = previous_display
        self.profile_manager.save_config(config)
        return True

    def _route_verification_due(self) -> bool:
        """Whether a fresh PresentMon proof of the active route is warranted."""
        if self._verifying_route or self.presentmon_provider is None:
            return False
        try:
            executable = self.presentmon_provider()
        except Exception:
            return False
        if not executable:
            return False
        try:
            status = self.gpu_map_status()
        except Exception:
            return False
        if status["state"] in ("stale", "missing"):
            return True
        # Ghost adapters reshuffle LS's own GPU numbering while the physical
        # topology (and its fingerprint) is unchanged, so a previously proven
        # LS id can silently point at a different card. Re-prove once per
        # ghost population instead of invalidating the calibration.
        if str(status.get("ghostSignature") or "") != self._last_verified_ghost_signature:
            return True
        key = self.state.current_gpu_route_key
        return bool(key) and key != self._last_verified_route_key

    def _verify_active_route(self, *, quick=False) -> Optional[bool]:
        """Capture a few seconds of LS output; True=flowing, False=starved."""
        if self.presentmon_provider is None:
            return None
        try:
            executable = self.presentmon_provider()
            instance = self._adapter_report_process()
        except Exception:
            return None
        if not executable or not instance:
            return None
        try:
            from .benchmark_metrics import summarize_presentmon_files
            from .performance_benchmark import PresentMonCapture
        except Exception as error:
            logger.debug("Route verification unavailable (%s)", error)
            return None
        import tempfile

        try:
            with tempfile.TemporaryDirectory(prefix="ls-route-verify-") as tmp:
                run_dir = Path(tmp)
                capture = PresentMonCapture(Path(str(executable)), run_dir)
                try:
                    seconds = max(1.0, float(self.route_verify_seconds))
                    if quick:
                        seconds = min(seconds, 1.5)
                    capture.start(["LosslessScaling.exe"], seconds)
                    capture.wait(timeout=seconds + 30)
                finally:
                    try:
                        capture.stop()
                    except Exception:
                        pass
                summaries = summarize_presentmon_files(
                    sorted(run_dir.glob("presentmon*.csv")), warmup_seconds=0.25 if quick else 1.0,
                    process_id=instance[0])
                if self._adapter_report_process() != instance:
                    return None
        except Exception as error:
            logger.debug("Route verification capture failed (%s)", error)
            return None
        target = next(
            (item for item in summaries
             if str(item.get("application") or "").casefold()
             == "losslessscaling.exe" and item.get("process_id") == instance[0]),
            None,
        )
        if target is None:
            return False
        fps = (target.get("metrics") or {}).get("displayed_fps") or {}
        median = fps.get("median")
        if not isinstance(median, (int, float)):
            return False
        return bool(median >= self.ROUTE_HEALTHY_FPS)

    def _verify_and_repair_route(self, profile: Optional[Profile],
                                 reason: str, target_pid: Optional[int],
                                 target_hwnd: Optional[int]) -> bool:
        """Prove the active route flows; auto-repair a starved one in production."""
        try:
            from . import adapter_report as adapter_report_module

            instance = self._adapter_report_process()
            layers = (adapter_report_module.detect_reshaping_layers(pid=instance[0])
                      if instance else [])
        except Exception:
            layers = []
        if layers:
            logger.info(
                "Graphics-shaping layers present in LS (%s); host-side GPU "
                "order cannot be trusted, verification decides.",
                ", ".join(layers),
            )
        health = self._verify_active_route()
        if health is True:
            # A healthy stream can still be rendered by the wrong card. Keep
            # the saved hardware choice authoritative when a device is known.
            actual_gpu = self._rendering_gpu()
            window_route = self.gpu_router.route_for_window(target_hwnd) if target_hwnd else None
            expected_gpu = self._intended_rendering_gpu(profile, (window_route or {}).get("gpuDeviceId"))
            if actual_gpu and expected_gpu:
                from .adapter_report import same_device
                if not same_device(actual_gpu, expected_gpu):
                    logger.error("Scaling produces frames on %s instead of requested %s",
                                 actual_gpu, expected_gpu)
                    health = False
        if health is True:
            self._note_route_verified(self.state.current_gpu_route_key,
                                      self._ghost_signature_now())
            return True
        if health is None:
            return True
        logger.error("Lossless Scaling is starved or renders on the wrong GPU; attempting route repair")
        if self.state.benchmark_mode_active:
            return False
        self._verifying_route = True
        try:
            return self._repair_route(profile, reason, target_pid, target_hwnd)
        finally:
            self._verifying_route = False

    def _wait_for_ls_ready(self, min_uptime_seconds: float = 4.0,
                           timeout: float = 30.0) -> bool:
        """Wait for a stable LS instance with a responsive WPF message loop.

        Cold starts with the ReShade hook plus ~100 addon DLLs outlast the
        stock 1s launch pause; a hotkey sent before LS registers it is lost
        and the confirmation times out ambiguously. Returns False on timeout.
        """
        if self.process_watcher is None:
            return False
        started = time.monotonic()
        deadline = started + max(1.0, timeout)
        logger.info("LS startup readiness: waiting for responsive UI and %.1fs of continuous process uptime (timeout %.1fs)",
                    min_uptime_seconds, timeout)
        first_seen = None
        identity = None
        interruptions = 0
        ui_ready = False
        while time.monotonic() < deadline:
            try:
                instance = self.process_watcher.lossless_scaling_instance()
                exact = (isinstance(instance, tuple) and len(instance) == 2
                         and type(instance[0]) is int and isinstance(instance[1], (int, float))
                         and math.isfinite(instance[1]))
                running = exact or (instance is not None and bool(
                    self.process_watcher.check_is_lossless_scaling_running()))
            except Exception:
                exact = False
                instance = None
                running = False
            if running:
                if first_seen is None or (exact and instance != identity):
                    if first_seen is not None:
                        interruptions += 1
                    identity = instance if exact else None
                    # Credit time spent loading the engine/guard or warming in
                    # the background. Keep subsequent elapsed time monotonic.
                    age = max(0.0, min(min_uptime_seconds, time.time()-instance[1])) if exact else 0.0
                    first_seen = time.monotonic()-age
                    logger.info("LS startup readiness: managed process detected; already running %.2fs", age)
                try:
                    ui_ready = self.process_watcher.lossless_scaling_ui_ready(instance[0]) if exact else False
                except (OSError, ValueError):
                    ui_ready = False
                if (ui_ready is True
                        and time.monotonic() - first_seen >= max(0.0, min_uptime_seconds)):
                    logger.info("LS startup readiness passed after %.2fs (%s process interruptions)",
                                time.monotonic() - started, interruptions)
                    return True
            else:
                if first_seen is not None:
                    interruptions += 1
                    logger.warning("LS exited during startup readiness; restarting the stability timer")
                first_seen = None
                identity = None
            time.sleep(0.25)
        logger.error("LS initialization timed out after %.2fs: process detected=%s; responsive UI=%s; interruptions=%s; clone=%s",
                     time.monotonic() - started, first_seen is not None, ui_ready, interruptions,
                     self.profile_manager.config.lossless_scaling_exe_path)
        return False

    def _calibration_host_frames(self, pid, hwnd) -> bool:
        from .addon_host import benchmark_frames_flowing
        from .ls_inspector import LosslessScalingInspector

        if not pid or not hwnd or not self.profile_manager.config.addon_manager_enabled:
            return False
        try:
            instance = self._adapter_report_process()
            if not instance:
                return False
            visible, output = LosslessScalingInspector.detect_lossless_scaling_overlay_window(
                self.profile_manager.config.lossless_scaling_exe_path)
            if (visible and output and benchmark_frames_flowing(
                    instance, pid, hwnd, output, self.ROUTE_HEALTHY_FPS)
                    and self._adapter_report_process() == instance):
                logger.info("Calibration verified LS frame submissions through Companion Addon Host")
                return True
        except (OSError, ValueError, TypeError, RecursionError, AttributeError) as error:
            logger.debug("Calibration host telemetry unavailable (%s)", error)
        return False

    def _scale_until_frames(self, profile: Optional[Profile], reason: str,
                            target_pid: Optional[int],
                            target_hwnd: Optional[int]) -> Optional[bool]:
        """Set scaling and prove LS emits frames, resending once if starved.

        A hotkey lost to a still-starting LS times out "ambiguously" while
        scaling stays off; resending then is safe. A hotkey that worked but
        outran the overlay probe can still produce frames; resending would
        toggle a live session off, so a flowing capture counts as success
        without a resend. Unknown frame flow never resends.
        """
        confirmed = False
        for attempt in ("initial", "retry"):
            attempt_reason = (reason if attempt == "initial"
                              else "%s_retry" % reason)
            try:
                if not confirmed:
                    confirmed = self.set_scaling(
                        True, profile, reason=attempt_reason, force=True,
                        target_pid=target_pid, target_hwnd=target_hwnd,
                        park_runtime_on_stop=False)
            except Exception:
                logger.exception("Scaling attempt failed for %s", reason)
                return False
            try:
                # Missing host evidence is inconclusive. Only PresentMon can
                # declare starvation and authorize a second hotkey attempt.
                if reason == "gpu_calibration" and self._calibration_host_frames(target_pid, target_hwnd):
                    return True
                if reason == "gpu_calibration" and attempt == "initial":
                    flowing = self._verify_active_route(quick=True)
                else:
                    flowing = self._verify_active_route()
            except Exception:
                logger.debug("Route verification check failed for %s",
                             reason, exc_info=True)
                return False
            if flowing is True:
                return True
            if flowing is False and attempt == "initial":
                # A second toggle would stop an already confirmed session.
                logger.warning("No frames for %s, %s", reason,
                               "rechecking capture" if confirmed else "resending the hotkey once")
                continue
            return flowing
        return False

    def _repair_route(self, profile: Optional[Profile], reason: str,
                      target_pid: Optional[int],
                      target_hwnd: Optional[int]) -> bool:
        """Try every (GPU, display) route until LS emits frames; persist winners."""
        if not self.process_watcher:
            return False
        try:
            inventory = self.gpu_router.detect()
        except Exception as error:
            logger.error("Route repair cannot enumerate displays (%s)", error)
            return False
        gpu_count = max(1, len(inventory.get("gpus", [])))
        gdi_order = [str(d.get("deviceName") or "")
                     for d in inventory.get("displays", [])]
        try:
            from . import adapter_report as adapter_report_module

            adapter_report = self._current_adapter_report()
        except Exception:
            adapter_report = None
        display_ids = list(range(1, len(inventory.get("displays", [])) + 2))
        window_row = None
        if target_hwnd:
            try:
                window_row = self.gpu_router.route_for_window(target_hwnd)
            except Exception:
                window_row = None
        window_device = str((window_row or {}).get("deviceName") or "")
        window_gpu = str((window_row or {}).get("gpuDeviceId") or "")
        # Static wiring first: the window's own GDI display, then the mapped
        # recipe, then the remaining IDs. Displays are physically wired and
        # GDI-enumerated, so the static candidate is tried before any probe
        # of LS's private numbering.
        ordered_displays: list[int] = []
        for candidate in ([gdi_order.index(window_device) + 1]
                          if window_device in gdi_order else []):
            ordered_displays.append(candidate)
        for candidate in ([int((window_row or {}).get("lsDisplayId") or 0)]
                          + display_ids):
            if candidate and candidate not in ordered_displays:
                ordered_displays.append(candidate)
        title = (getattr(profile, "lossless_profile_title", None)
                 or getattr(profile, "name", None) or "Default")
        try:
            snapshot = self.lossless_settings.read()
            live_title = self._resolve_live_title(
                snapshot, title)
            original: Optional[tuple[int, int]] = None
            if live_title is not None:
                for item in snapshot.get("profiles", []) or []:
                    if str(item.get("Title") or "") == live_title:
                        original = (int(item.get("PreferredGpuId") or 0),
                                    int(item.get("OutputDisplayId") or 0))
                        break
                if original is not None:
                    title = live_title
        except Exception:
            original = None
        if original is None:
            logger.error("Route repair cannot read the current LS route")
            return False
        expected_gpu = self._intended_rendering_gpu(profile, window_gpu)
        tried = 0
        for ls_display in ordered_displays:
            if tried >= self.ROUTE_REPAIR_BUDGET:
                break
            ordered_gpus = self._repair_gpu_order(
                adapter_report, gpu_count, title)
            for ls_gpu in ordered_gpus:
                if (ls_gpu, ls_display) == original:
                    continue
                if tried >= self.ROUTE_REPAIR_BUDGET:
                    break
                tried += 1
                logger.warning(
                    "Route repair trying LS GPU %s display %s (%d/%d)",
                    ls_gpu, ls_display, tried, self.ROUTE_REPAIR_BUDGET)
                try:
                    if self.process_watcher.check_is_lossless_scaling_running():
                        if not self.process_watcher.stop_lossless_scaling():
                            continue
                        self._last_gpu_route_relaunch_at = time.monotonic()
                    if not self.lossless_settings.update_gpu_route(
                            title, ls_gpu, ls_display, include_fallback=True):
                        continue
                    if not self.process_watcher.launch_lossless_scaling(force=True):
                        continue
                    self._wait_for_ls_ready()
                    if not self._scale_until_frames(
                            profile, "%s_route_repair" % reason,
                            target_pid, target_hwnd):
                        continue
                except Exception:
                    logger.exception("Route repair attempt failed")
                    continue
                # Every candidate restarts LS. Only the new process's device
                # report can identify the GPU that produced these frames.
                device_pci = self._rendering_gpu()
                if not device_pci:
                    logger.warning("Route produced frames but its rendering GPU is unverified; not saving it")
                    continue
                if expected_gpu and not adapter_report_module.same_device(device_pci, expected_gpu):
                    logger.warning("Route renders on %s instead of requested %s; not saving it",
                                   device_pci, expected_gpu)
                    continue
                self._persist_verified_route(
                    device_pci, window_device,
                    ls_gpu, ls_display)
                return True
        logger.error("Route repair exhausted %d candidates without LS output",
                     tried)
        try:
            if self.process_watcher.check_is_lossless_scaling_running():
                self.process_watcher.stop_lossless_scaling()
            self.lossless_settings.update_gpu_route(title, *original, include_fallback=True)
            if self.process_watcher.launch_lossless_scaling(force=True):
                self.set_scaling(
                    True, profile, reason=f"{reason}_route_restore",
                    force=True, target_pid=target_pid, target_hwnd=target_hwnd,
                    park_runtime_on_stop=False)
        except Exception:
            logger.exception("Route repair restoration failed")
        return False

    def _persist_verified_route(self, window_gpu: str, window_device: str,
                                ls_gpu: int, ls_display: int) -> None:
        from .gpu_router import inventory_fingerprint

        config = self.profile_manager.config
        if window_gpu:
            from .adapter_report import same_device

            config.ls_gpu_id_map_previous = dict(config.ls_gpu_id_map or {})
            config.ls_gpu_id_map = {
                key: ls_gpu if same_device(key, window_gpu) else slot
                for key, slot in (config.ls_gpu_id_map or {}).items()
            }
            config.ls_gpu_id_map[window_gpu] = ls_gpu
        if window_device:
            config.ls_display_id_map_previous = dict(
                config.ls_display_id_map or {})
            config.ls_display_id_map = dict(config.ls_display_id_map or {})
            config.ls_display_id_map[window_device] = ls_display
        try:
            config.ls_gpu_map_fingerprint = inventory_fingerprint(
                self.gpu_router.detect())
        except Exception:
            pass
        self.profile_manager.save_config(config)
        self.state.current_gpu_route_key = self._gpu_route_key(
            {"lsGpuId": ls_gpu, "lsDisplayId": ls_display,
             "deviceName": window_device})
        self._note_route_verified(self.state.current_gpu_route_key,
                                  self._ghost_signature_now())
        logger.info("Route repair verified LS GPU %s display %s for %s",
                    ls_gpu, ls_display, window_device or "the target")

    def _note_display_error(self):
        # Only a live route mismatch may request the interactive benchmark.
        if (self.profile_manager.config.automatic_display_calibration
                and not self.state.benchmark_mode_active and not self._verifying_route):
            self._display_calibration_target = self._scaling_session()
            self.display_calibration_error_at = time.monotonic()

    def _scaling_session(self):
        if not self.state.is_scaling_active:
            return None
        return (self.state.last_scale_toggle_time, self.state.scaling_target_pid,
                self.state.scaling_target_hwnd, self.state.scaling_owner_profile_id)

    def calibration_target_changed(self) -> bool:
        # A stopped session can still be calibrated. Never interrupt its replacement.
        return self.state.is_scaling_active and self._scaling_session() != self._display_calibration_target

    def _calibration_report(self):
        """Ask the active device first, since LS can replace its startup device."""
        from . import adapter_report

        try:
            instance = self._adapter_report_process()
            if instance:
                fresh = adapter_report.request_runtime_report(
                    adapter_report.report_directory(self.profile_manager.config_dir),
                    instance, process_check=self._adapter_report_process)
                if self._adapter_report_process() != instance:
                    return None
                if adapter_report.device_pci(fresh):
                    return fresh
        except Exception:
            logger.debug("Live calibration report unavailable", exc_info=True)
        # Older reporters write a process-specific file without a refresh event.
        return self._current_adapter_report()

    @staticmethod
    def _calibration_slots(gpu, report, ordered_ids):
        # The saved slot and LS dropdown labels are hints only. Even a unique
        # label must pass the frame, PCI and output checks before it is saved.
        names = (report or {}).get("lsAdapterNames")
        name = str(gpu.get("name") or "").strip().casefold()
        matches = []
        if name and isinstance(names, list) and len(names) <= 256:
            matches = [i for i, label in enumerate(names, 1)
                       if str(label).strip().casefold() == name]
        hint = gpu.get("lsGpuId")
        known = [hint] if type(hint) is int and 1 <= hint <= 256 else []
        return list(dict.fromkeys([*known, *matches, *ordered_ids] if hint in matches
                                  else [*matches, *known, *ordered_ids]))

    def calibrate_gpu_map(self, workload_exe, *, progress=None,
                          window_timeout: float = 15.0) -> Dict:
        """Identify the correct LS GPU/display indices via the benchmark workload.

        Launches the benchmark workload as a scaling target, places it on each
        connected display in turn, and sweeps LS GPU/output ids until the host or
        PresentMon verifies frame flow and the current device report
        identifies the requested physical GPU. Winners persist through
        _persist_verified_route, so later scaling resolves stable PCI
        identities instead of today's volatile numbers. The Default profile's
        original route is always restored and Lossless Scaling is left as
        found. Returns a summary dict with state ok/partial/failed.
        """
        def notify(stage: str, detail: str = "") -> None:
            try:
                logger.info("GPU calibration [%s] %s", stage, detail)
                if progress is not None:
                    progress(stage, detail)
            except Exception:
                logger.debug("GPU calibration progress callback failed",
                             exc_info=True)

        from .performance_benchmark import (
            find_largest_window,
            focus_window,
        )

        if self.process_watcher is None or self.lossless_settings is None:
            raise RuntimeError("GPU calibration requires the desktop process watcher")
        if self.state.is_scaling_active:
            raise RuntimeError("Stop the current scaling session before calibrating GPUs")
        self._gpu_index_test_retry_after.clear()
        try:
            inventory = self.gpu_router.detect()
        except Exception as error:
            raise RuntimeError(f"GPU calibration cannot enumerate displays ({error})")
        gpus = list(inventory.get("gpus", []) or [])
        displays = list(inventory.get("displays", []) or [])
        if len(gpus) < 2 and len(displays) < 2:
            return {"state": "unnecessary", "gpuCount": len(gpus),
                    "displayCount": len(displays), "mappedDisplays": {},
                    "mapped": {}, "tried": 0,
                    "detail": "Only one GPU and display route is available"}
        default_profile = next(
            (item for item in self.profile_manager.config.profiles
             if item.is_default),
            None,
        )
        if default_profile is None:
            raise RuntimeError("The Lossless Scaling default profile is unavailable")
        restore_default = None
        if not default_profile.addon_manager_enabled and self.addon_host_available():
            # Calibration needs the adapter report even for a stock default.
            # Use a separate, effects-free profile and never persist the override.
            restore_default = default_profile
            default_profile = Profile(id="calibration-" + uuid.uuid4().hex, name="Display calibration",
                                      lossless_profile_title=restore_default.lossless_profile_title or restore_default.name)
        if not self.addon_host_available():
            try:
                presentmon = self.presentmon_provider() if self.presentmon_provider else None
            except Exception:
                presentmon = None
            if not presentmon:
                raise RuntimeError("Enable Companion Addon Host or install PresentMon before calibrating")
        workload_path = Path(str(workload_exe or ""))
        if not workload_path.is_file():
            raise RuntimeError("The benchmark workload executable is unavailable")
        title = (getattr(default_profile, "lossless_profile_title", None)
                 or getattr(default_profile, "name", None) or "Default")
        try:
            snapshot = self.lossless_settings.read()
            live_title = self._resolve_live_title(
                snapshot, title)
            original: Optional[tuple[int, int]] = None
            if live_title is not None:
                for item in snapshot.get("profiles", []) or []:
                    if str(item.get("Title") or "") == live_title:
                        original = (int(item.get("PreferredGpuId") or 0),
                                    int(item.get("OutputDisplayId") or 0))
                        break
                if original is not None:
                    title = live_title
        except Exception:
            original = None
        if original is None:
            raise RuntimeError("GPU calibration cannot read the current LS route")
        try:
            from . import adapter_report as adapter_report_module

            adapter_report = self._current_adapter_report()
        except Exception:
            adapter_report = None

        was_running = bool(
            self.process_watcher.check_is_lossless_scaling_running())
        workload = None
        mapped: Dict[str, int] = {}
        mapped_displays: Dict[str, int] = {}
        observed_outputs = {}
        observed_gpus = {}
        missing_outputs = 0
        missing_device_report = False
        missing_output_report = False
        missing_reports = 0
        capture_unavailable = 0
        saw_frames = False
        tried = 0
        targets = []
        for gpu in gpus:
            connected = [item for item in displays
                         if str(item.get("gpuDeviceId") or "").casefold()
                         == str(gpu.get("deviceId") or "").casefold()]
            connected.sort(key=lambda item: (not bool(item.get("primary")),
                                              int(item.get("lsDisplayId") or 0)))
            targets.extend((gpu, item) for item in connected)
        ordered_ids = self._repair_gpu_order(adapter_report, len(gpus), title)
        for gpu in gpus:
            slot = gpu.get("lsGpuId")
            if type(slot) is int and 1 <= slot <= 256 and slot not in ordered_ids:
                ordered_ids.append(slot)
        # A ghost-heavy GPU list and reordered outputs can require finding
        # the adapter first, then continuing through the output candidates.
        # Give each display its own bounded allowance.
        attempt_budget = max(self.ROUTE_REPAIR_BUDGET, len(ordered_ids) + len(displays))
        budget = attempt_budget * max(1, len(targets))
        self._verifying_route = True
        try:
            notify("starting",
                   f"Probing {len(gpus)} GPUs and {len(displays)} displays with {workload_path.name}")
            # Keep a single light, paced target for the entire sweep. We
            # need stable frame delivery here, not a GPU stress test.
            workload = subprocess.Popen(
                [str(workload_path), "--width", "640", "--height", "360",
                 "--shader-load", "16", "--vsync"], cwd=str(workload_path.parent))
            hwnd = find_largest_window(workload.pid, timeout=window_timeout)
            if not hwnd or not focus_window(hwnd):
                raise RuntimeError("The benchmark window could not take foreground")
            self._calibration_hwnd = hwnd
            if self.activate_profile(
                default_profile, str(workload_path), force=True,
                target_pid=workload.pid, target_hwnd=hwnd,
                suppress_auto_scale=True, for_scaling=True,
            ) is False:
                raise RuntimeError("Could not prepare the default profile for display calibration")
            for gpu, target_display in targets:
                pci = str(gpu.get("deviceId") or "")
                display_device = str(target_display.get("deviceName") or "")
                gpu_name = f"{gpu.get('name') or 'GPU'} / {target_display.get('name') or display_device}"
                if display_device:
                    try:
                        if not self.window_manager.move_window_to_display(
                                hwnd, display_device):
                            logger.warning(
                                "Calibration could not move the workload to %s",
                                display_device)
                    except Exception:
                        logger.exception(
                            "Calibration continued without moving to %s",
                            display_device)
                    try:
                        focus_window(hwnd)
                    except Exception:
                        pass
                try:
                    window_row = self.gpu_router.route_for_window(hwnd)
                except Exception:
                    window_row = None
                window_device = str(
                    (window_row or {}).get("deviceName") or display_device)
                if display_device and window_device.casefold() != display_device.casefold():
                    notify("unverified", f"{gpu_name}: workload is on {window_device} instead of {display_device}; calibration skipped")
                    continue
                try:
                    ls_display = int((window_row or {}).get("lsDisplayId") or 0)
                except (TypeError, ValueError):
                    ls_display = 0
                if not ls_display:
                    ls_display = int(target_display.get("lsDisplayId") or 1)
                notify("probing", f"{gpu_name}: sweeping LS GPU ids")
                # GPU identity alone cannot prove output placement. A stale
                # display map can render on the 5050 while presenting on the
                # 3090 monitor. Try the current recipe first, then other outputs.
                display_ids = list(dict.fromkeys([ls_display, *range(1, len(displays) + 2)]))
                # Prefer slots seen on this output during earlier probes. Keep
                # fallback candidates because a driver can change the routing.
                display_ids.sort(key=lambda i: (observed_outputs.get(i) != window_device.casefold(),
                                                i in observed_outputs))
                # One GPU map is shared by its displays. Preserve a GPU slot
                # already proven on an earlier output while finding each
                # display's own output slot.
                proven_gpu = mapped.get(pci)
                target_budget = min(budget, tried + attempt_budget)
                slots = self._calibration_slots(gpu, adapter_report, ordered_ids)
                slots.sort(key=lambda i: (not adapter_report_module.same_device(pci, observed_gpus.get(i)),
                                          i in observed_gpus))
                wrong_slots = set()
                for ls_gpu, ls_display in ((slot, output) for output in display_ids for slot in slots):
                    if ls_gpu in wrong_slots or (proven_gpu is not None and ls_gpu != proven_gpu):
                        continue
                    if tried >= target_budget:
                        break
                    tried += 1
                    notify("attempt",
                           f"{gpu_name}: trying LS GPU {ls_gpu} display "
                           f"{ls_display} ({tried}/{budget})")
                    try:
                        running = self.process_watcher.check_is_lossless_scaling_running()
                        # The prepared default profile may already have the
                        # right route. Still verify the live device and output.
                        reuse = (tried == 1 and running and
                                 self._settings_route(title, include_auto=True) == (ls_gpu, ls_display))
                        if not reuse:
                            if running:
                                if not self.process_watcher.stop_lossless_scaling():
                                    continue
                                self._last_gpu_route_relaunch_at = time.monotonic()
                            if (not self.lossless_settings.update_gpu_route(title, ls_gpu, ls_display)
                                    and self._settings_route(title, include_auto=True) != (ls_gpu, ls_display)):
                                continue
                            if not self.process_watcher.launch_lossless_scaling(force=True):
                                continue
                        if not self._wait_for_ls_ready(min_uptime_seconds=1.5):
                            notify("unverified", f"{gpu_name}: Lossless Scaling startup timed out")
                            continue
                        generation = getattr(self.process_watcher, "lossless_launch_generation", None)
                        if type(generation) is int:
                            self._ready_launch_generation = generation
                        # LS may reset an unsupported dropdown index while
                        # loading its UI. Never save that index as a proven map.
                        if self._settings_route(title, include_auto=True) != (ls_gpu, ls_display):
                            notify("unverified", f"{gpu_name}: LS did not retain GPU {ls_gpu} display {ls_display}; selection not saved")
                            continue
                        healthy = self._scale_until_frames(
                            default_profile, "gpu_calibration",
                            workload.pid, hwnd)
                    except Exception:
                        logger.exception("GPU calibration attempt failed")
                        continue
                    # A window on the 5050's monitor can still be scaled by the
                    # 3090. Frame output proves health, never hardware identity.
                    # Read before stopping scaling, while the device is alive.
                    report = None
                    if healthy:
                        saw_frames = True
                        try:
                            report = self._calibration_report()
                        except Exception:
                            logger.warning("Could not read the calibration device", exc_info=True)
                    else:
                        notify("unverified", f"{gpu_name}: no verified LS frames on GPU {ls_gpu} display {ls_display}")
                    rendered_gpu = adapter_report_module.device_pci(report) if report else None
                    output_device = self._scaling_output_display() if healthy else None
                    if report and not (adapter_report or {}).get("lsAdapterNames"):
                        # Cold starts have no report until the first probe. Extend
                        # this sweep in place so high slots remain reachable.
                        adapter_report = report
                        for slot in self._repair_gpu_order(report, len(gpus), title):
                            if slot not in ordered_ids:
                                ordered_ids.append(slot)
                                slots.append(slot)
                        expanded = max(attempt_budget, len(ordered_ids) + len(displays))
                        target_budget += expanded - attempt_budget
                        budget = expanded * max(1, len(targets))
                        attempt_budget = expanded
                    if healthy and not rendered_gpu:
                        missing_device_report = True
                    if healthy and not output_device:
                        missing_output_report = True
                    if output_device:
                        observed_outputs[ls_display] = output_device.casefold()
                    if rendered_gpu:
                        observed_gpus[ls_gpu] = rendered_gpu
                    try:
                        if self.state.is_scaling_active:
                            self.set_scaling(
                                False, default_profile,
                                reason="gpu_calibration_probe",
                                force=True, park_runtime_on_stop=False)
                    except Exception:
                        logger.debug("Calibration probe stop failed",
                                     exc_info=True)
                    capture_unavailable = capture_unavailable + 1 if healthy is None else 0
                    if capture_unavailable >= 2:
                        notify("unverified", "Neither Companion Addon Host nor PresentMon could verify frame output twice.")
                        break
                    if healthy:
                        missing_outputs = 0 if output_device else missing_outputs + 1
                        if missing_outputs >= 2:
                            notify("unverified", "Two running probes returned no output monitor.")
                            break
                        missing_reports = 0 if rendered_gpu else missing_reports + 1
                        if missing_reports >= 2:
                            notify("unverified", "Two running probes returned no GPU identity. Check the Adapter Report add-on.")
                            break
                        if not rendered_gpu or not adapter_report_module.same_device(pci, rendered_gpu):
                            # A different output can force an adapter fallback.
                            # Exclude the slot only on the requested monitor.
                            if rendered_gpu and output_device and output_device.casefold() == window_device.casefold():
                                wrong_slots.add(ls_gpu)
                            notify("unverified", f"{gpu_name}: LS GPU {ls_gpu} produced frames "
                                   f"but rendered on {rendered_gpu or 'an unknown GPU'}; selection not saved")
                            continue
                        proven_gpu = ls_gpu
                        if not output_device or output_device.casefold() != window_device.casefold():
                            notify("unverified", f"{gpu_name}: LS GPU {ls_gpu} display {ls_display} "
                                   f"presented on {output_device or 'an unobserved monitor'} instead of {window_device}; selection not saved")
                            continue
                        self._persist_verified_route(
                            pci, window_device, ls_gpu, ls_display)
                        mapped[pci] = ls_gpu
                        mapped_displays[window_device] = ls_display
                        notify("verified",
                               f"{gpu_name} uses LS GPU {ls_gpu}, output {ls_display}")
                        break
                if tried >= budget or missing_reports >= 2 or missing_outputs >= 2 or capture_unavailable >= 2:
                    break
            if mapped:
                self.refresh_gpu_selections()
            complete = len(mapped) == len(gpus) and len(mapped_displays) == len(displays)
            state = "ok" if complete else "partial" if mapped else "failed"
            from .gpu_router import inventory_fingerprint
            # Idle GPU-index discovery also updates ls_gpu_map_fingerprint,
            # but only this workload verifies the output on every monitor.
            self.profile_manager.config.ls_display_calibration_fingerprint = (
                inventory_fingerprint(inventory) if complete else None)
            if state != "ok":
                self.profile_manager.config.ls_gpu_map_fingerprint = None
            self.profile_manager.save_config()
            notify("done",
                   f"{len(mapped)}/{len(gpus)} GPUs and {len(mapped_displays)}/{len(displays)} displays identified after "
                   f"{tried} attempt(s)")
            return {"state": state, "gpuCount": len(gpus), "mapped": mapped,
                    "displayCount": len(displays), "mappedDisplays": mapped_displays,
                    "tried": tried,
                    "detail": ("LS rendering GPU report is unavailable; enable the Adapter Report add-on and retry."
                                if missing_device_report and state != "ok" else
                                "LS output monitor could not be observed; display calibration was not saved."
                                if missing_output_report and state != "ok" else
                                "Could not verify LS frames. Check Companion Addon Host or install PresentMon in Benchmark."
                                if capture_unavailable >= 2 else
                                "No Lossless Scaling frames were verified. Check that scaling starts on the benchmark window."
                                if tried and not saw_frames else
                                "No working GPU/output route was verified for every monitor."
                                if state != "ok" else ""),
                    "fingerprint": getattr(
                        self.profile_manager.config,
                        "ls_gpu_map_fingerprint", None)}
        finally:
            self._calibration_hwnd = None
            self._verifying_route = False
            try:
                if self.state.is_scaling_active:
                    self.set_scaling(False, default_profile,
                                     reason="gpu_calibration_done",
                                     force=True, park_runtime_on_stop=False)
            except Exception:
                logger.debug("Calibration final stop failed", exc_info=True)
            try:
                # LS saves its in-memory settings on exit. Close it before
                # restoring XML, otherwise it can overwrite the restored route.
                if self.process_watcher.check_is_lossless_scaling_running():
                    if not self.process_watcher.stop_lossless_scaling():
                        raise RuntimeError("LS must stop before restoring its GPU route")
                if original is not None:
                    try:
                        restore_title = self._resolve_live_title(
                            self.lossless_settings.read(), title)
                    except Exception:
                        restore_title = title
                    self.lossless_settings.update_gpu_route(
                        restore_title or title, *original)
            except Exception:
                logger.exception("Calibration could not restore the LS route")
            try:
                if restore_default is not None:
                    if self.activate_profile(restore_default, force=True, suppress_auto_scale=True,
                                             for_scaling=True) is False:
                        raise RuntimeError("Could not restore the default profile after calibration")
                if was_running:
                    self.process_watcher.launch_lossless_scaling(force=True)
            except Exception:
                logger.exception("Calibration LS state restore failed")
            if workload is not None:
                try:
                    workload.terminate()
                    try:
                        workload.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        workload.kill()
                except Exception:
                    logger.debug("Calibration workload cleanup failed",
                                 exc_info=True)

    def _invert_map(self, mapping: Dict[str, int],
                    slot: int) -> Optional[str]:
        """Find the single PCI key claiming a numeric ID, else None."""
        if not isinstance(slot, int) or slot < 1:
            return None
        keys = [key for key, value in (mapping or {}).items()
                if value == slot]
        return keys[0] if len(keys) == 1 else None

    def _migrate_stored_routes(self) -> Dict[str, list]:
        """Translate explicit companion per-profile GPU numbers across a remap.

        Settings.json is ours, so this runs live at any time. Only entries
        that unambiguously match the previous map are rewritten; anything
        else (hand edits, unknown provenance) is reported untouched.
        """
        config = self.profile_manager.config
        old_gpu = dict(getattr(config, "ls_gpu_id_map_previous", None) or {})
        old_disp = dict(getattr(config, "ls_display_id_map_previous", None) or {})
        if not old_gpu and not old_disp:
            return {"migrated": [], "skipped": []}
        summary: Dict[str, list] = {"migrated": [], "skipped": []}
        try:
            inventory = self.gpu_router.detect()
        except Exception:
            return summary
        gpus = inventory.get("gpus", [])
        displays = inventory.get("displays", [])

        def new_gpu_id(pci: str) -> Optional[int]:
            for gpu in gpus:
                if str(gpu.get("deviceId") or "").casefold() == pci.casefold():
                    return int(gpu.get("lsGpuId") or 0) or None
            return None

        def new_disp_id(device: str) -> Optional[int]:
            for item in displays:
                if str(item.get("deviceName") or "").casefold() == device.casefold():
                    return int(item.get("lsDisplayId") or 0) or None
            return None

        def old_display_device(disp: int) -> Optional[str]:
            match = self._invert_map(old_disp, disp)
            return match

        changed = False
        for profile in config.profiles:
            values = profile.native_scaling_settings or {}
            try:
                gpu = int(values.get("PreferredGpuId") or 0)
                disp = int(values.get("OutputDisplayId") or 0)
            except (TypeError, ValueError):
                continue
            if gpu < 1 and disp < 1:
                continue
            pci = self._invert_map(old_gpu, gpu) if gpu >= 1 else None
            device = old_display_device(disp) if disp >= 1 else None
            if gpu >= 1 and pci is None:
                summary["skipped"].append(f"{profile.id}:gpu")
                continue
            if disp >= 1 and device is None:
                summary["skipped"].append(f"{profile.id}:display")
                continue
            target_gpu = new_gpu_id(pci) if pci else gpu
            target_disp = new_disp_id(device) if device else disp
            if target_gpu is None or target_disp is None:
                summary["skipped"].append(profile.id)
                continue
            if target_gpu != gpu or target_disp != disp:
                updated = dict(values)
                updated["PreferredGpuId"] = str(target_gpu)
                updated["OutputDisplayId"] = str(target_disp)
                profile.native_scaling_settings = updated
                summary["migrated"].append(profile.id)
                changed = True
        if changed:
            try:
                self.profile_manager.save_config(config)
            except Exception:
                logger.debug("Migrated profile routes could not be saved",
                             exc_info=True)
        return summary

    def _migrate_ls_profile_routes(self,
                                   skip_titles: Iterable[str] = ()) -> Dict[str, list]:
        """Translate stored LS Settings.xml routes across a remap.

        Only call while Lossless Scaling is stopped: Settings.xml is its live
        state file. Skips titles whose numbers don't unambiguously match the
        previous map (hand edits keep working untouched).
        """
        summary: Dict[str, list] = {"migrated": [], "skipped": []}
        config = self.profile_manager.config
        old_gpu = dict(getattr(config, "ls_gpu_id_map_previous", None) or {})
        old_disp = dict(getattr(config, "ls_display_id_map_previous", None) or {})
        if not old_gpu and not old_disp:
            return summary
        skip = {str(item).casefold() for item in (skip_titles or ())}
        try:
            inventory = self.gpu_router.detect()
        except Exception:
            return summary
        by_pci = {str(gpu.get("deviceId") or "").casefold(): gpu
                  for gpu in inventory.get("gpus", [])}
        by_device = {str(item.get("deviceName") or "").casefold(): item
                     for item in inventory.get("displays", [])}
        try:
            snapshot = self.lossless_settings.read()
        except Exception:
            return summary
        for item in snapshot.get("profiles", []):
            title = str(item.get("Title") or "")
            if not title or title.casefold() in skip:
                continue
            try:
                gpu = int(item.get("PreferredGpuId") or 0)
                disp = int(item.get("OutputDisplayId") or 0)
            except (TypeError, ValueError):
                continue
            if gpu < 1 and disp < 1:
                continue
            pci = self._invert_map(old_gpu, gpu) if gpu >= 1 else None
            device = self._invert_map(old_disp, disp) if disp >= 1 else None
            if gpu >= 1 and pci is None:
                summary["skipped"].append(f"{title}:gpu")
                continue
            if disp >= 1 and device is None:
                summary["skipped"].append(f"{title}:display")
                continue
            target_gpu = None
            target_disp = None
            if pci is not None:
                match = by_pci.get(pci.casefold())
                target_gpu = int(match.get("lsGpuId") or 0) if match else None
            else:
                target_gpu = gpu
            if device is not None:
                match = by_device.get(device.casefold())
                target_disp = int(match.get("lsDisplayId") or 0) if match else None
            else:
                target_disp = disp
            if not target_gpu or not target_disp:
                summary["skipped"].append(title)
                continue
            if (target_gpu, target_disp) == (gpu, disp):
                continue
            try:
                changed = self.lossless_settings.gpu_route_changes_required(
                    title, target_gpu, target_disp)
            except (OSError, ValueError):
                summary["skipped"].append(title)
                continue
            if changed:
                try:
                    if self.lossless_settings.update_gpu_route(
                            title, target_gpu, target_disp):
                        summary["migrated"].append(title)
                    else:
                        summary["skipped"].append(title)
                except (OSError, ValueError):
                    summary["skipped"].append(title)
        return summary

    def _repair_gpu_order(self, report: Optional[Dict], gpu_count: int,
                          title: Optional[str] = None) -> List[int]:
        """GPU IDs to try, report-derived candidates first.

        The in-LS report names the device adapter LS renders with plus its
        index in each enumeration LS could number from, so those IDs are
        tried before the blind 1..N sweep. The title-matched Settings route
        comes first when the report carries per-title numbers.
        """
        ordered: List[int] = []
        if report:
            try:
                from . import adapter_report as adapter_report_module

                ordered.extend(
                    adapter_report_module.candidate_gpu_ids(report, title))
            except Exception:
                pass
        # Physical GPU count is not LS's dropdown length: virtual/duplicate
        # adapters can put a second card at slot 6 (or higher). Raw arrays are
        # only a search bound, never evidence that a particular slot is a GPU.
        slot_count = max(1, gpu_count)
        if isinstance(report, dict):
            for key in ("lsAdapterNames", "enumAdapters", "enumAdapters1"):
                rows = report.get(key)
                if isinstance(rows, list) and len(rows) <= 256:
                    slot_count = max(slot_count, len(rows))
        for slot in range(1, slot_count + 1):
            if slot not in ordered:
                ordered.append(slot)
        return ordered

    def _resolve_live_title(self, snapshot: object, title: str) -> Optional[str]:
        """Resolve a companion profile title to the live LS title.

        Falls back to legacy strict matching when the settings backend
        does not offer title resolution, so duck-typed fakes keep working.
        """
        try:
            resolver = getattr(self.lossless_settings, "resolve_live_title", None)
            if callable(resolver):
                live = resolver(snapshot, title)
                if isinstance(live, str) and live:
                    return live
                if live is None:
                    return None
        except Exception:
            pass
        profiles = snapshot.get("profiles", []) if isinstance(snapshot, dict) else []
        for item in profiles or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("Title") or "").casefold() == str(title).casefold():
                return str(item.get("Title"))
        return None

    def _settings_route(self, title: str, *, include_auto: bool = False) -> Optional[tuple[int, int]]:
        """Read the active (GPU, display) numbers of a Settings.xml profile."""
        try:
            snapshot = self.lossless_settings.read()
        except Exception:
            return None
        live_title = self._resolve_live_title(snapshot, title)
        if live_title is None:
            return None
        for item in snapshot.get("profiles", []) or []:
            if str(item.get("Title") or "") != live_title:
                continue
            try:
                gpu = int(item.get("PreferredGpuId") or 0)
                disp = int(item.get("OutputDisplayId") or 0)
            except (TypeError, ValueError):
                return None
            return (gpu, disp) if gpu > 0 or (include_auto and gpu == 0) else None
        return None

    def _adapter_report_process(self):
        from .adapter_report import configured_process
        return configured_process(self.profile_manager.config.lossless_scaling_exe_path)

    def _current_adapter_report(self):
        from .adapter_report import load_latest, report_directory
        instance = self._adapter_report_process()
        if instance is None:
            return None
        return load_latest(report_directory(self.profile_manager.config_dir),
                           pid=instance[0], created_after=instance[1])

    def _scaling_output_display(self) -> Optional[str]:
        """Read output placement only during activation/calibration, never per frame."""
        try:
            observed = self.process_watcher.scaling_output_display() if self.process_watcher else None
            return observed if isinstance(observed, str) and observed else None
        except Exception:
            logger.debug("Scaling output monitor observation unavailable", exc_info=True)
            return None

    def _rendering_gpu(self) -> Optional[str]:
        """Physical GPU from the configured LS process, never its target monitor."""
        from .adapter_report import device_pci

        try:
            report = self._current_adapter_report()
            return device_pci(report) if report else None
        except Exception:
            logger.debug("Rendering GPU report unavailable", exc_info=True)
            return None

    def _intended_rendering_gpu(self, profile, window_gpu=None) -> Optional[str]:
        """Resolve the streaming override, profile, global pin, then monitor GPU."""
        streaming_route = self._streaming_gpu_route()
        if streaming_route:
            return streaming_route.get("gpuDeviceId")
        values = getattr(profile, "native_scaling_settings", {}) or {}
        try:
            slot = max(0, int(values.get("PreferredGpuId") or 0))
        except (TypeError, ValueError):
            slot = 0
        if slot:
            device_id = getattr(profile, "preferred_gpu_device_id", None)
            name = getattr(profile, "preferred_gpu_name", None)
            if device_id or name:
                return self.gpu_router.route_for_gpu(device_id, name).get("gpuDeviceId")
            return self.gpu_router.route_for_ls_ids(slot, 0).get("gpuDeviceId")
        config = self.profile_manager.config
        if config.preferred_scaling_gpu_device_id or config.preferred_scaling_gpu_name:
            return self.gpu_router.route_for_gpu(
                config.preferred_scaling_gpu_device_id,
                config.preferred_scaling_gpu_name).get("gpuDeviceId")
        if config.auto_route_gpu_to_display:
            try:
                display_slot = max(0, int(values.get("OutputDisplayId") or 0))
            except (TypeError, ValueError):
                display_slot = 0
            if display_slot:
                return self.gpu_router.route_for_ls_ids(0, display_slot).get("gpuDeviceId")
        return window_gpu

    def _verify_gpu_after_scaling(self, profile: Optional[Profile], target_hwnd: Optional[int]) -> str:
        """Read the loaded DLL once per activation; only mismatches request remapping."""
        from .adapter_report import device_pci, request_runtime_report, same_device, report_directory

        self.state.gpu_mapping_status = {
            "state": "runtime_unverified", "message": "Last scaling event: no fresh DLL GPU proof; automatic calibration was not run"}
        if profile and not profile.addon_manager_enabled:
            self.state.gpu_mapping_status["message"] = "GPU verification skipped because Addon Manager is off for this profile"
            return "unverified"
        instance = self._adapter_report_process()
        window = self.gpu_router.route_for_window(target_hwnd) if target_hwnd else None
        expected = self._intended_rendering_gpu(profile, (window or {}).get("gpuDeviceId"))
        report = (request_runtime_report(report_directory(self.profile_manager.config_dir), instance,
                                        process_check=self._adapter_report_process) if instance else None)
        actual = device_pci(report) if instance and report and report.get("pid") == instance[0] else None
        window_after = self.gpu_router.route_for_window(target_hwnd) if target_hwnd else None
        if (not actual or not expected or self._adapter_report_process() != instance
                or (window or {}).get("deviceName") != (window_after or {}).get("deviceName")):
            return "unverified"
        if not same_device(actual, expected):
            logger.error("Post-scale DLL check: requested %s, LS renders on %s; testing the current target's GPU indexes", expected, actual)
            return self._correct_current_gpu_index(profile, target_hwnd, expected, report)
        self._adopt_adapter_report(profile, report=report)
        self.state.gpu_mapping_status = {
            "state": "runtime_verified", "message": "Last scaling event: the DLL confirmed the requested rendering GPU",
            "requestedGpu": expected, "actualGpu": actual, "pid": instance[0]}
        return "verified"

    def _record_gpu_index_observation(self, index: int, report: Dict, expected: str,
                                      run_id: str, source: str) -> None:
        """Persist evidence without asserting anything about untested indexes."""
        from .adapter_report import device_pci, same_device

        actual = device_pci(report)
        if not actual:
            return
        config = self.profile_manager.config
        config.ls_gpu_index_observations[str(index)] = {
            "gpuDeviceId": actual, "gpuName": (report.get("device") or {}).get("description"),
            "requestedGpuDeviceId": expected, "source": source, "runId": run_id,
            "pid": report.get("pid"), "requestId": report.get("requestId"), "observedAt": time.time(),
        }
        if index > 0:
            # Remove claims directly contradicted by this observation. Keep a
            # previously proven alias for the same GPU as its preferred slot.
            mapping = {key: slot for key, slot in config.ls_gpu_id_map.items()
                       if slot != index or same_device(key, actual)}
            aliases = {key: slot for key, slot in mapping.items() if same_device(key, actual)}
            preferred = next((slot for slot in aliases.values()
                              if config.ls_gpu_index_observations.get(str(slot), {}).get("runId") == run_id
                              and same_device(config.ls_gpu_index_observations[str(slot)].get("gpuDeviceId"), actual)), index)
            for key in aliases:
                mapping[key] = preferred
            # Prefer the full Windows identity when it unambiguously matches.
            matches = [gpu for gpu in self.gpu_router.detect().get("gpus", [])
                       if same_device(gpu.get("deviceId"), actual)]
            mapping[matches[0]["deviceId"] if len(matches) == 1 else actual] = preferred
            config.ls_gpu_id_map = mapping
        self.profile_manager.save_config()
        logger.info("GPU index observation (%s): LS GPU %s -> %s; requested %s; run %s",
                    source, index, actual, expected, run_id)

    def _correct_current_gpu_index(self, profile: Optional[Profile], target_hwnd: Optional[int],
                                   expected: str, initial_report: Dict) -> str:
        """Restart only this scaling target, stopping at the first proven GPU match."""
        from .adapter_report import device_pci, request_runtime_report, report_directory, same_device

        with self._lock:
            watcher = self.process_watcher
            target_pid = self.state.scaling_target_pid
            retry_key = (target_pid, target_hwnd, expected)
            if (not watcher or not target_pid or not target_hwnd or self.state.benchmark_mode_active
                    or time.monotonic() < self._gpu_index_test_retry_after.get(retry_key, 0)):
                self.state.gpu_mapping_status = {"state": "error", "message": "GPU testing could not safely start; retry after stopping other tests or recalibrate manually"}
                self.overlay_indicator.log("GPU testing unavailable; recalibrate manually", kind="error", anchor_hwnd=target_hwnd)
                if watcher and target_pid and target_hwnd and not self.state.benchmark_mode_active:
                    self.set_scaling(False, profile, reason="gpu_calibration_targeted_backoff", force=True,
                                     target_pid=target_pid, target_hwnd=target_hwnd, park_runtime_on_stop=False)
                return "failed"
            title = (getattr(profile, "lossless_profile_title", None)
                     or getattr(profile, "name", None) or "Default")
            original = self._settings_route(title, include_auto=True)
            if original is None:
                self.state.gpu_mapping_status = {"state": "error", "message": "Cannot read the active LS profile indexes; GPU testing was not started"}
                self.overlay_indicator.log("Cannot read LS GPU indexes", kind="error", anchor_hwnd=target_hwnd)
                return "failed"
            old_verifying, old_mapping = self._verifying_route, self.state.gpu_mapping_in_progress
            old_benchmark = self.state.benchmark_mode_active
            run_id = uuid.uuid4().hex
            config = self.profile_manager.config
            config.ls_gpu_id_map_previous = dict(config.ls_gpu_id_map)
            found = False
            cancelled = False
            error_message = "No tested index selected the requested GPU"
            streaming_override = bool(self._streaming_gpu_route())
            initial_display = (self.gpu_router.route_for_window(target_hwnd) or {}).get("deviceName")
            attempted = []

            def stop_host():
                if self.state.is_scaling_active:
                    self.set_scaling(False, profile, reason="gpu_calibration_targeted_stop", force=True,
                                     target_pid=target_pid, target_hwnd=target_hwnd, park_runtime_on_stop=False)
                if watcher.check_is_lossless_scaling_running() and not watcher.stop_lossless_scaling():
                    raise RuntimeError("LS could not stop; its settings were preserved")
                if watcher.check_is_lossless_scaling_running():
                    raise RuntimeError("LS is still running; its settings were preserved")
                self.state.mark_scaling_toggled(False)
                self.state.scaling_target_pid = self.state.scaling_target_hwnd = None
                self.state.scaling_owner_profile_id = None
                self.state.scaling_trigger = None
                self.state.scaling_target_verified_for_minimization = False

            def target_ready():
                return (watcher.maintain_scaling_target_foreground(target_pid, target_hwnd)
                        and (self.gpu_router.route_for_window(target_hwnd) or {}).get("deviceName") == initial_display)

            self._verifying_route = self._targeted_gpu_test_active = True
            self.state.benchmark_mode_active = self.state.gpu_mapping_in_progress = True
            try:
                self.overlay_indicator.log("GPU recalibration underway", kind="armed", anchor_hwnd=target_hwnd)
                self.overlay_indicator.set_border("pending", anchor_hwnd=target_hwnd, immediate=True)
                self._record_gpu_index_observation(original[0], initial_report, expected, run_id, "initial_mismatch")
                candidates = self._repair_gpu_order(initial_report, len(self.gpu_router.detect().get("gpus", [])), title)
                for index in candidates:
                    if index == original[0]:
                        continue
                    stop_host()
                    if not target_ready():
                        cancelled = True
                        raise RuntimeError("GPU testing stopped because the application closed or focus changed")
                    self.state.gpu_mapping_status = {"state": "testing", "message": f"GPU recalibration underway: trying LS index {index}",
                                                     "requestedGpu": expected, "initialGpuId": original[0], "testingGpuId": index}
                    self.overlay_indicator.log(f"GPU recalibration underway: index {index}", kind="armed", anchor_hwnd=target_hwnd)
                    attempted.append(index)
                    logger.info("Targeted GPU test %s: trying index %s on PID %s / HWND %s", run_id, index, target_pid, target_hwnd)
                    if not self.lossless_settings.update_gpu_route(title, index, original[1], include_fallback=True):
                        raise RuntimeError("The LS GPU index could not be written")
                    if not watcher.launch_lossless_scaling(force=True):
                        continue
                    self._last_gpu_route_relaunch_at = time.monotonic()
                    if not self._wait_for_ls_ready():
                        continue
                    if not target_ready():
                        cancelled = True
                        raise RuntimeError("GPU testing stopped because focus changed")
                    if not self.set_scaling(True, profile, reason="gpu_calibration_targeted", force=True,
                                            target_pid=target_pid, target_hwnd=target_hwnd, park_runtime_on_stop=False):
                        logger.warning("Targeted GPU test %s: index %s did not confirm scaling", run_id, index)
                        continue
                    instance = self._adapter_report_process()
                    report = request_runtime_report(report_directory(self.profile_manager.config_dir), instance,
                        process_check=self._adapter_report_process) if instance else None
                    actual = device_pci(report) if report and report.get("pid") == instance[0] else None
                    if not actual or self._adapter_report_process() != instance:
                        logger.warning("Targeted GPU test %s: no fresh DLL GPU proof for index %s", run_id, index)
                        continue
                    if not target_ready() or not self.state.is_scaling_active:
                        cancelled = True
                        raise RuntimeError("GPU testing stopped because the scaling target changed")
                    correct = same_device(actual, expected)
                    self._record_gpu_index_observation(index, report, expected, run_id, "correct" if correct else "trial_mismatch")
                    if not correct:
                        continue
                    if not streaming_override and profile and int(profile.native_scaling_settings.get("PreferredGpuId") or 0) > 0:
                        profile.native_scaling_settings["PreferredGpuId"] = str(index)
                        self.profile_manager.save_config()
                    window = self.gpu_router.route_for_window(target_hwnd) or {}
                    self.state.current_gpu_route_key = self._gpu_route_key({
                        "lsGpuId": index, "lsDisplayId": original[1], "deviceName": window.get("deviceName", "")})
                    self.state.gpu_mapping_status = {"state": "runtime_corrected", "message": f"GPU testing complete: LS index {original[0]} was incorrect; index {index} selects the requested GPU. Other GPUs were not actively calibrated.",
                        "initialGpuId": original[0], "correctedGpuId": index, "requestedGpu": expected,
                        "initialActualGpu": device_pci(initial_report), "testedGpuIds": attempted, "runId": run_id}
                    self.overlay_indicator.log(f"GPU corrected: index {original[0]} to {index}", kind="ok", anchor_hwnd=target_hwnd)
                    found = True
                    return "corrected"
            except Exception as error:
                error_message = str(error)
                logger.exception("Targeted GPU index testing stopped")
            finally:
                if not found:
                    try:
                        stop_host()
                        self.lossless_settings.update_gpu_route(title, *original, include_fallback=True)
                        watcher.launch_lossless_scaling(force=True)
                    except Exception as error:
                        error_message += f"; cleanup: {error}"
                        logger.exception("Targeted GPU testing cleanup failed")
                    self._gpu_index_test_retry_after[retry_key] = time.monotonic() + 60
                    self.state.gpu_mapping_status = {"state": "cancelled" if cancelled else "error", "message": error_message,
                        "initialGpuId": original[0], "requestedGpu": expected, "testedGpuIds": attempted, "runId": run_id}
                    self._set_control_status("idle" if cancelled else "error", error_message)
                    self.overlay_indicator.log("GPU testing cancelled" if cancelled else "GPU testing failed; recalibrate manually",
                                               kind="error", anchor_hwnd=target_hwnd)
                    self.overlay_indicator.set_border(None)
                self._targeted_gpu_test_active = False
                self._verifying_route = old_verifying
                self.state.benchmark_mode_active = old_benchmark
                self.state.gpu_mapping_in_progress = old_mapping
            return "cancelled" if cancelled else "failed"

    def _adopt_adapter_report(self, profile: Optional[Profile], *, report: Optional[Dict] = None) -> Optional[str]:
        """Silent per-scale check: adopt the in-LS adapter report.

        The report names the physical GPU LS actually renders with, so the
        active Settings numbers anchor to a PCI identity with zero probing.
        Only the mapping is corrected; the numbers stay untouched, so no
        restart is ever needed here. Returns "corrected", "confirmed", or
        None when no fresh report applied.
        """
        try:
            from . import adapter_report as adapter_report_module
        except Exception:
            return None
        try:
            if report is None:
                report = self._current_adapter_report()
        except Exception:
            return None
        if not report:
            return None
        try:
            instance = self._adapter_report_process()
            ls_pid = instance[0] if instance else None
        except Exception:
            ls_pid = None
        try:
            report_pid = int(report.get("pid") or 0)
        except (TypeError, ValueError):
            report_pid = 0
        if not ls_pid or not report_pid or int(ls_pid) != report_pid:
            return None
        device_pci = adapter_report_module.device_pci(report)
        if not device_pci:
            return None
        title = (getattr(profile, "lossless_profile_title", None)
                 or getattr(profile, "name", None) or "Default")
        active = self._settings_route(title)
        if active is None:
            return None
        settings_gpu, _ = active
        config = self.profile_manager.config
        mapping = dict(getattr(config, "ls_gpu_id_map", None) or {})
        result = "confirmed"
        changed = False
        known = {key: slot for key, slot in mapping.items()
                 if adapter_report_module.same_device(key, device_pci)}
        if not known or any(slot != settings_gpu for slot in known.values()):
            logger.info("Adapter report remaps LS GPU %s to %s",
                        settings_gpu, device_pci)
            config.ls_gpu_id_map_previous = dict(mapping)
            # Exact full PCI keys take precedence over VEN/DEV aliases in the
            # router. Update those aliases too, or this correction has no effect.
            mapping = {key: settings_gpu if adapter_report_module.same_device(key, device_pci) else slot
                       for key, slot in mapping.items()}
            mapping[device_pci] = settings_gpu
            config.ls_gpu_id_map = mapping
            changed = True
            result = "corrected"
        try:
            from .gpu_router import inventory_fingerprint

            live = inventory_fingerprint(self.gpu_router.detect())
            if getattr(config, "ls_gpu_map_fingerprint", None) != live:
                config.ls_gpu_map_fingerprint = live
                changed = True
        except Exception:
            pass
        if changed:
            try:
                self.profile_manager.save_config(config)
            except Exception:
                logger.debug("Adapter report map could not be saved",
                             exc_info=True)
            try:
                migrated = self._migrate_stored_routes()
                if migrated["migrated"] or migrated["skipped"]:
                    logger.info("Migrated stored profile routes: %s", migrated)
            except Exception:
                logger.debug("Stored profile route migration skipped",
                             exc_info=True)
        return result

    def _enforce_intended_route(self, profile: Optional[Profile],
                                reason: str, target_pid: Optional[int],
                                target_hwnd: Optional[int]) -> bool:
        """One clean unscale/rewrite/rescale when the map correction changed intent.

        A corrected map can re-resolve the pin or explicit profile numbers to
        different LS numbers than the live session uses (e.g. GPUs 1 and 2
        turn out reversed). Scaling would otherwise continue on the wrong
        card indefinitely. This performs a single handoff; the updated route
        key plus the relaunch cooldown prevent any loop.
        """
        if (self.state.benchmark_mode_active or self.process_watcher is None
                or not self._gpu_route_relaunch_due()):
            return True
        title = (getattr(profile, "lossless_profile_title", None)
                 or getattr(profile, "name", None) or "Default")
        active = self._settings_route(title)
        if active is None:
            return False
        try:
            desired = self._desired_gpu_route(profile, target_hwnd)
            wanted = (int(desired.get("lsGpuId") or 0),
                      int(desired.get("lsDisplayId") or 0))
        except Exception as error:
            logger.error("Route correction target is unavailable (%s)", error)
            return False
        if wanted == active or wanted[0] < 1:
            return True
        logger.warning(
            "Correcting live route %s to %s for '%s' after the GPU map changed",
            active, wanted, getattr(profile, "name", None) or "Default")
        if not self._stop_ls_for_route_change(profile, f"{reason}_route_correction"):
            logger.error("Could not stop Lossless Scaling for the route correction")
            return False
        self._last_gpu_route_relaunch_at = time.monotonic()
        try:
            migrated = self._migrate_ls_profile_routes()
            if migrated["migrated"] or migrated["skipped"]:
                logger.info("Migrated stored LS profile routes: %s", migrated)
        except Exception:
            logger.debug("Stored LS profile route migration skipped", exc_info=True)
        try:
            updated = self.lossless_settings.update_gpu_route(title, *wanted, include_fallback=True)
        except (OSError, ValueError) as error:
            logger.error("Route correction write failed (%s)", error)
            updated = False
        if not updated:
            if self.process_watcher:
                self.process_watcher.launch_lossless_scaling(force=True)
            return False
        if not self.process_watcher.launch_lossless_scaling(force=True):
            logger.error("Could not restart Lossless Scaling after route correction")
            return False
        return bool(self.set_scaling(
            True, profile, reason=f"{reason}_route_corrected",
            force=True, target_pid=target_pid, target_hwnd=target_hwnd,
            park_runtime_on_stop=False))

    @staticmethod
    def _native_target_pattern(profile: Profile) -> Optional[str]:
        if profile.is_default:
            return None
        targets = [profile.target_executable_path, *profile.target_executable_paths,
                   profile.target_process, *profile.target_processes]
        unique = {}
        for value in targets:
            if value and str(value).strip():
                value = str(value).strip()
                if ";" in value or "*" in value or "?" in value:
                    raise ValueError("Native LS profile targets must be literal executable paths or names")
                unique.setdefault(value.casefold(), value)
        return ";".join(unique.values()) or None

    def _native_profile_title(self, profile: Profile, settings=None) -> Optional[str]:
        native = (settings or self.lossless_settings).get_profile()
        first_title = native.get("Title") if isinstance(native, dict) else None
        if profile.is_default:
            return first_title or profile.lossless_profile_title
        title = profile.lossless_profile_title or profile.name
        # Older upserts could rename the first/default slot to a game. Give
        # that game a separate entry rather than making the fallback match it.
        if first_title and title.casefold() == first_title.casefold():
            return f"LS Companion - {profile.id}"
        return title

    def _native_profile_plan(self, profile: Optional[Profile]):
        if not profile or not profile.native_scaling_settings or not self.lossless_settings.path.is_file():
            return None
        values = {k: v for k, v in profile.native_scaling_settings.items()
                  if k not in {"Title", "Path", "PreferredGpuId", "OutputDisplayId"}}
        if not values:
            return None
        title = self._native_profile_title(profile)
        if not title:
            return None
        pattern = self._native_target_pattern(profile)
        if pattern:
            values["Path"] = pattern
        if self.profile_manager.config.lossless_control_configured and self.profile_manager.config.disable_native_auto_scale:
            values["AutoScale"] = False
        return title, values, bool(pattern)

    def _native_profile_change_required(self, profile: Optional[Profile]) -> bool:
        plan = self._native_profile_plan(profile)
        return bool(plan and self.lossless_settings.profile_values_change_required(
            plan[0], plan[1], strict_title=True, prioritize=plan[2], sync_fallback=True) is True)

    def _apply_native_profile(self, profile: Optional[Profile]) -> None:
        plan = self._native_profile_plan(profile)
        if not plan or not self._native_profile_change_required(profile):
            return
        title, values, prioritize = plan
        # The host has already stopped. LS reads these profiles on startup and
        # chooses the first executable match when its scaling hotkey is pressed.
        if not self.lossless_settings.upsert_profile(title, values, prioritize=prioritize, sync_fallback=True):
            raise RuntimeError("Could not apply native Lossless Scaling profile settings")
        if self._native_profile_change_required(profile):
            raise RuntimeError("Native Lossless Scaling profile settings did not verify")
        if profile.lossless_profile_title != title:
            profile.lossless_profile_title = title
            self.profile_manager.save_config()
        logger.info("Applied saved native settings, executable mapping and runtime fallback for '%s'", profile.name)

    def _live_deployment_stale(self, profile: Optional[Profile], *, target_hwnd: Optional[int] = None) -> bool:
        """Whether the Lossless Scaling host needs saved settings or DLLs applied.

        Idle foreground switches defer deployment swaps (see
        activate_profile); this reports when the live host is behind the
        desired deployment so scaling can refresh it first.
        """
        try:
            if profile is None or self.process_watcher is None:
                return False
            if self._native_profile_change_required(profile):
                return True
            if not self.process_watcher.check_is_lossless_scaling_running():
                return False
            configured_exe = self.profile_manager.config.lossless_scaling_exe_path
            if not configured_exe:
                return False
            return bool(self.deployment_manager.needs_change(
                profile.id,
                self.resolve_deployment_files(profile, target_hwnd=target_hwnd),
                lossless_scaling_exe=configured_exe,
            ))
        except Exception:
            return False

    def _defer_gpu_route_relaunch(
        self, profile: Optional[Profile], gpu_route: Optional[Dict]
    ) -> Optional[Dict]:
        """Return gpu_route, or None when a route-only relaunch must wait.

        Lossless Scaling reads its GPU route only at startup, so applying a
        route costs a full stop/relaunch that drops scaling and forces WGC
        re-capture. While scaling is active, or when LS was relaunched moments
        ago (foreground flicker between displays), keep the current route
        instead of restarting in a loop; the pending route applies on the next
        natural launch. Returns None when the caller must skip both the
        Settings.xml rewrite and the relaunch.
        """
        if gpu_route is None:
            return None
        if not (
            self.process_watcher
            and self.process_watcher.check_is_lossless_scaling_running()
        ):
            return gpu_route
        if self.state.is_scaling_active or not self._gpu_route_relaunch_due():
            logger.info(
                "Keeping Lossless Scaling on its current GPU route while %s; "
                "route %s for '%s' will apply on the next launch",
                "scaling is active"
                if self.state.is_scaling_active
                else "a recent relaunch is still settling",
                self._gpu_route_key(gpu_route),
                profile.name if profile else "Default",
            )
            return None
        return gpu_route

    def reconcile_gpu_route(self) -> bool:
        """Handoff active scaling after an output move or streaming GPU change."""
        with self._lock:
            profile = self.state.current_active_profile
            target_hwnd = self.state.scaling_target_hwnd
            target_pid = self.state.scaling_target_pid
            if (self.profile_changes_blocked() or self._pending_profile_restart
                    or self.state.benchmark_mode_active or self.state.gpu_mapping_in_progress
                    or self.state.update_in_progress or self.profile_manager.repair_session):
                return False
            if not (
                self.state.is_scaling_active
                and profile
                and target_hwnd
            ):
                return False
            route = self._desired_gpu_route(profile, target_hwnd)
            streaming_route = self._streaming_gpu_route()
            streaming_gpu = (streaming_route or {}).get("gpuDeviceId")
            if streaming_gpu != self._last_streaming_gpu_device_id:
                # A connect/disconnect is deliberate routing intent, so it
                # need not wait for the foreground-flicker cooldown.
                self._last_gpu_route_relaunch_at = 0.0
                self._last_streaming_gpu_device_id = streaming_gpu
            route_key = self._gpu_route_key(route)
            display = str(route.get("deviceName") or "")
            follows_display = not self._profile_gpu_route_ids(profile)[1]
            display_moved = bool(follows_display and display and self._scaling_display_device
                                 and display.casefold() != self._scaling_display_device.casefold())
            if display_moved:
                # Wait for a stable destination and never steal focus during
                # alt-tab. Physical moves need not wait the route-only 60s guard.
                if self.process_watcher and not self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd):
                    self._pending_display_handoff = None
                    return False
                now = time.monotonic()
                if not self._pending_display_handoff or self._pending_display_handoff[0] != display:
                    self._pending_display_handoff = (display, now)
                    return False
                if now - self._pending_display_handoff[1] < 0.5:
                    return False
            else:
                self._pending_display_handoff = None
            # Calibration can restore the native XML after caching a trial
            # route. The cache alone cannot prove that LS loaded this route.
            route_change = self.lossless_settings.gpu_route_changes_required(
                profile.lossless_profile_title,
                int(route.get("lsGpuId", 0)),
                int(route.get("lsDisplayId", 0)),
                include_fallback=True,
            )
            if route_change is None:
                self._set_control_status("error", "Lossless Scaling GPU routing settings are unavailable")
                return False
            if not route_change and not display_moved:
                self.state.current_gpu_route_key = route_key
                return False
            if (route_change and self.process_watcher
                    and not self.process_watcher.maintain_scaling_target_foreground(target_pid, target_hwnd)):
                return False
            if not display_moved and not self._gpu_route_relaunch_due():
                logger.info(
                    "Skipping display GPU handoff to route %s; a recent relaunch is still settling",
                    route_key,
                )
                return False
            was_running = bool(
                self.process_watcher
                and self.process_watcher.check_is_lossless_scaling_running()
            )
            if not self._stop_ls_for_route_change(profile, "display_gpu_handoff"):
                return False
            try:
                changed = not route_change or self.lossless_settings.update_gpu_route(
                    profile.lossless_profile_title,
                    int(route.get("lsGpuId", 0)),
                    int(route.get("lsDisplayId", 0)),
                    include_fallback=True,
                )
            except (OSError, ValueError) as error:
                logger.error("GPU handoff settings update failed: %s", error)
                if was_running:
                    self.process_watcher.launch_lossless_scaling(force=True)
                self.set_scaling(
                    True, profile, reason="display_gpu_handoff_recovery", force=True,
                    target_pid=target_pid, target_hwnd=target_hwnd,
                )
                self._set_control_status("error", f"GPU handoff failed: {error}")
                return False
            if not changed:
                if was_running:
                    self.process_watcher.launch_lossless_scaling(force=True)
                self.set_scaling(
                    True, profile, reason="display_gpu_handoff_recovery", force=True,
                    target_pid=target_pid, target_hwnd=target_hwnd,
                )
                self._set_control_status("error", "Lossless Scaling rejected the GPU route update")
                return False
            if was_running and not self.process_watcher.launch_lossless_scaling(force=True):
                self._set_control_status("error", "Could not restart Lossless Scaling after GPU handoff")
                return False
            self._last_gpu_route_relaunch_at = time.monotonic()
            self.state.current_gpu_route_key = route_key
            self.asset_store.audit(
                "gpu_route_handoff",
                profile_id=profile.id,
                gpu_id=int(route.get("lsGpuId", 0)),
                display_id=int(route.get("lsDisplayId", 0)),
            )
            restarted = self.set_scaling(
                True,
                profile,
                reason="display_gpu_handoff",
                force=True,
                target_pid=target_pid,
                target_hwnd=target_hwnd,
            )
            if restarted:
                self._scaling_display_device = display or None
                self._pending_display_handoff = None
            return restarted

    def _announce_scaling_start(
        self, profile: Optional[Profile], target_hwnd: Optional[int],
    ) -> None:
        """Show intent only once an accepted scaling request begins."""
        try:
            self.overlay_indicator.begin_scaling()
            hwnd = target_hwnd or self.state.current_foreground_hwnd
            title = self.overlay_indicator.window_title(hwnd)
            if not title and hwnd and hwnd == self.state.current_foreground_hwnd:
                title = self.state.current_foreground_window_title
            label = title or (profile.name if profile else "focused window")
            self.overlay_indicator.log(
                f"Scaling requested: {label}",
                kind="armed", anchor_hwnd=target_hwnd)
            if profile:
                self.overlay_indicator.log(
                    f"Using profile: {profile.name}",
                    kind="armed", anchor_hwnd=target_hwnd)
        except Exception:
            pass

    def activate_profile(
        self,
        profile: Optional[Profile],
        exe_path: Optional[str] = None,
        *,
        force: bool = False,
        target_pid: Optional[int] = None,
        target_hwnd: Optional[int] = None,
        suppress_auto_scale: bool = False,
        source: Optional[str] = None,
        for_scaling: bool = False,
        preparation_valid: Optional[Callable[[], bool]] = None,
    ) -> Optional[bool]:
        preparing = preparation_valid is not None
        if not preparing and source != "process match":
            self.profile_preparation.cancel()
        if self.profile_manager.repair_session:
            return
        with self._lock:
            if preparing and not preparation_valid():
                return
            if self.state.update_in_progress and not suppress_auto_scale:
                return
            if source == "process match" and profile is not None:
                # A foreground callback can wait behind a clean install or
                # profile deletion. Resolve it again after acquiring the lock
                # so it cannot reactivate a removed profile's settings.
                profile = self.profile_manager.get_profile_by_id(profile.id)
                if profile is None:
                    return
            suppress_auto_scale = suppress_auto_scale or self._auto_scaling_suppressed(target_pid)
            previous = self.state.current_active_profile
            if not force and profile is None and previous is None:
                # Unmatched foreground windows share the same idle state;
                # there is no profile or deployment transition to announce.
                return
            same_profile = bool(previous and profile and previous.id == profile.id)
            if force or not same_profile:
                logger.info("Activating profile %s (previous=%s, source=%s, PID=%s, HWND=%s, for_scaling=%s)",
                            profile.name if profile else "Default", previous.name if previous else "none",
                            source or "request", target_pid, target_hwnd, for_scaling)
            if previous and (force or not same_profile):
                self.capture_overlay_settings()
            native_settings_change = self._native_profile_change_required(profile)
            if native_settings_change and same_profile and self.state.is_scaling_active and not force:
                # A focus poll must not restart an owned session. Explicit
                # scaling/profile edits will apply saved settings at the safe handoff.
                return
            if not force and same_profile and not native_settings_change:
                # A different window can match the profile that is already
                # active. Re-check its runtime monitor route without
                # redeploying DLLs/manifests or re-running profile actions.
                prepared_focus = (source == "process match" and
                                  self.profile_preparation.is_prepared(profile, target_pid, None))
                try:
                    gpu_route = self._desired_gpu_route(profile, target_hwnd)
                    route_change = self.lossless_settings.gpu_route_changes_required(
                        profile.lossless_profile_title,
                        int(gpu_route.get("lsGpuId", 0)),
                        int(gpu_route.get("lsDisplayId", 0)),
                        include_fallback=True,
                    )
                except (OSError, ValueError, RuntimeError) as error:
                    logger.error("Could not refresh profile '%s' GPU route: %s", profile.name, error)
                    return
                if not route_change:
                    if route_change is False:
                        self.state.current_gpu_route_key = self._gpu_route_key(gpu_route)
                        if prepared_focus:
                            self._trigger_profile_runtime_actions(profile, reshade_swapped=False,
                                target_pid=target_pid, target_hwnd=target_hwnd, suppress_auto_scale=suppress_auto_scale)
                    return
                # A new scaling request must load its requested output even
                # when background preparation restarted LS moments ago.
                if not (for_scaling and not self.state.is_scaling_active):
                    gpu_route = self._defer_gpu_route_relaunch(profile, gpu_route)
                if gpu_route is None:
                    return
                restart_lossless_scaling = bool(
                    self.process_watcher
                    and self.process_watcher.check_is_lossless_scaling_running()
                )
                if restart_lossless_scaling and not self.process_watcher.stop_lossless_scaling():
                    logger.error(
                        "Profile '%s' GPU route was not updated because Lossless Scaling could not be stopped",
                        profile.name,
                    )
                    return
                try:
                    route_updated = self.lossless_settings.update_gpu_route(
                        profile.lossless_profile_title,
                        int(gpu_route.get("lsGpuId", 0)),
                        int(gpu_route.get("lsDisplayId", 0)),
                        include_fallback=True,
                    )
                    if route_updated:
                        self.state.current_gpu_route_key = self._gpu_route_key(gpu_route)
                except (OSError, ValueError) as error:
                    logger.error("Could not update profile '%s' GPU route: %s", profile.name, error)
                finally:
                    if restart_lossless_scaling:
                        self._last_gpu_route_relaunch_at = time.monotonic()
                        self.process_watcher.launch_lossless_scaling(force=True)
                if prepared_focus:
                    self._trigger_profile_runtime_actions(profile, reshade_swapped=False,
                        target_pid=target_pid, target_hwnd=target_hwnd, suppress_auto_scale=suppress_auto_scale)
                return

            if not force and self.state.is_scaling_active and previous and not same_profile:
                # A live scaling session owns Lossless Scaling until its
                # target closes or the user scales something else explicitly.
                # Foreground changes never steal or disturb it.
                logger.info(
                    "Keeping scaled profile '%s' active while foreground changed to '%s'",
                    previous.name,
                    profile.name if profile else "an unprofiled application",
                )
                return

            try:
                configured_exe = self.profile_manager.config.lossless_scaling_exe_path
                deployment_files = self.resolve_deployment_files(profile, target_hwnd=target_hwnd,
                    **({"provision_assets": False} if preparing else {}))
                deployment_change = bool(
                    configured_exe
                    and self.deployment_manager.needs_change(
                        profile.id if profile else None,
                        deployment_files,
                        lossless_scaling_exe=configured_exe,
                    )
                )
                runtime_providers = self._runtime_providers(profile)
                will_auto_scale = bool(
                    profile
                    and not profile.is_default
                    and profile.auto_scale
                    and self.profile_manager.config.disable_native_auto_scale
                    and self.state.auto_scale_enabled
                    and not suppress_auto_scale
                )
                park_runtime = bool(
                    profile and runtime_providers and not self.state.is_scaling_active
                    and not will_auto_scale and not for_scaling
                    and not preparing
                    and not self.profile_preparation.is_prepared(profile, target_pid, target_hwnd)
                )
                runtime_state_change = bool(
                    park_runtime
                    and self.deployment_manager.runtime_packages_need_state(
                        runtime_providers, active=False,
                        lossless_scaling_exe=self.profile_manager.config.lossless_scaling_exe_path,
                    )
                )
                deployment_change = deployment_change or runtime_state_change
                # DLL/addon/runtime file state (but not the GPU route, which
                # still needs a live restart to take effect).
                dll_deployment_change = deployment_change
                # A deployment refresh must preserve the candidate written by calibration.
                probing = target_hwnd and target_hwnd == self._calibration_hwnd
                gpu_route = self._desired_gpu_route(profile, target_hwnd) if profile and not probing else None
                gpu_route_change = self.lossless_settings.gpu_route_changes_required(
                    profile.lossless_profile_title,
                    int(gpu_route.get("lsGpuId", 0)),
                    int(gpu_route.get("lsDisplayId", 0)),
                    include_fallback=True,
                ) if profile and gpu_route else False
                if bool(gpu_route_change) and not (
                    deployment_change or native_settings_change
                    or (for_scaling and not self.state.is_scaling_active)
                ):
                    # Only passive route-only changes can wait. A native
                    # settings restart must carry the destination route, and
                    # an explicit scale start must not use a stale output.
                    gpu_route = self._defer_gpu_route_relaunch(profile, gpu_route)
                    gpu_route_change = gpu_route is not None
                deployment_change = deployment_change or bool(gpu_route_change) or native_settings_change
            except (GraphicsResolutionError, OSError, ValueError, RuntimeError) as error:
                logger.error("Profile '%s' graphics plan is invalid: %s", profile.name if profile else "none", error)
                if for_scaling:
                    self._set_control_status("error", f"Could not prepare Lossless Scaling deployment: {error}")
                return False
            # Focus may prepare a profile without ever scaling it (notably
            # browsers). Only a real scaling operation earns setup toasts.
            notify_overlay = for_scaling or self.state.is_scaling_active
            restart_lossless_scaling = False
            restart_succeeded = True
            reshade_swapped = False
            transition_succeeded = False
            restart_lossless_scaling = False
            defer_live_files = False
            if deployment_change and self.process_watcher:
                ls_running = self.process_watcher.check_is_lossless_scaling_running()
                live_needed = bool(
                    force or for_scaling
                    or self.state.is_scaling_active or will_auto_scale or preparing
                )
                if (ls_running and not live_needed
                        and dll_deployment_change and not native_settings_change):
                    # Idle handoff (e.g. alt-tab to a browser): Lossless
                    # Scaling is running but capturing nothing, so tearing it
                    # down and relaunching buys nothing. Update bookkeeping
                    # and the GPU route now; the DLL set is applied lazily
                    # when scaling actually starts (see set_scaling).
                    # Route-only changes are NOT deferred: the route is read
                    # at startup, so a live restart is the only way to apply
                    # it.
                    logger.info(
                        "Deferring DLL profile restart for '%s' until scaling starts (Lossless Scaling is idle)",
                        profile.name if profile else "none",
                    )
                    defer_live_files = True
                else:
                    restart_lossless_scaling = ls_running
                    if restart_lossless_scaling:
                        self._last_gpu_route_relaunch_at = time.monotonic()
                if restart_lossless_scaling and not self.process_watcher.stop_lossless_scaling():
                    logger.error(
                        "Profile '%s' was not activated because Lossless Scaling could not be stopped",
                        profile.name if profile else "none",
                    )
                    if for_scaling:
                        self._set_control_status("error", "Could not stop Lossless Scaling to refresh its deployment")
                    self.overlay_indicator.set_border(None)
                    return False

            if preparing and not preparation_valid():
                return
            try:
                reshade_swapped = self._apply_profile_transition(
                    previous,
                    profile,
                    same_profile,
                    deployment_files,
                    park_runtime=park_runtime,
                    trigger_runtime_actions=(
                        not restart_lossless_scaling and not defer_live_files and not preparing),
                    target_pid=target_pid,
                    target_hwnd=target_hwnd,
                    suppress_auto_scale=suppress_auto_scale,
                    gpu_route=gpu_route,
                    defer_live_files=defer_live_files,
                    notify_overlay=notify_overlay,
                    **({"provision_assets": False} if preparing else {}),
                )
                transition_succeeded = True
            except Exception as error:
                logger.error("Profile '%s' activation failed: %s", profile.name if profile else "none", error)
                if for_scaling:
                    self._set_control_status("error", f"Could not refresh Lossless Scaling deployment: {error}")
                self.overlay_indicator.set_border(None)
            finally:
                if (restart_lossless_scaling and self.process_watcher
                        and (not preparing or preparation_valid())):
                    restart_succeeded = self.process_watcher.launch_lossless_scaling(force=True)
                    if not restart_succeeded:
                        logger.error("DLL profile was applied, but Lossless Scaling could not be restarted")
                        if for_scaling:
                            self._set_control_status("error", "Lossless Scaling deployment was refreshed, but it could not be restarted")
                        self.overlay_indicator.set_border(None)

            if preparing:
                if (transition_succeeded and preparation_valid() and self.process_watcher
                        and not self.process_watcher.check_is_lossless_scaling_running()):
                    self.process_watcher.launch_lossless_scaling(force=True)
                return bool(transition_succeeded and preparation_valid() and self.process_watcher
                            and self.process_watcher.check_is_lossless_scaling_running())
            if transition_succeeded and restart_lossless_scaling and restart_succeeded:
                self._trigger_profile_runtime_actions(
                    profile,
                    reshade_swapped=reshade_swapped,
                    target_pid=target_pid,
                    target_hwnd=target_hwnd,
                    suppress_auto_scale=suppress_auto_scale,
                )
            if for_scaling:
                return transition_succeeded and restart_succeeded

    def _apply_profile_transition(
        self,
        previous: Optional[Profile],
        profile: Optional[Profile],
        same_profile: bool,
        deployment_files: List[Dict],
        *,
        park_runtime: bool,
        trigger_runtime_actions: bool,
        target_pid: Optional[int],
        target_hwnd: Optional[int],
        suppress_auto_scale: bool,
        gpu_route: Optional[Dict] = None,
        defer_live_files: bool = False,
        notify_overlay: bool = False,
        provision_assets: bool = True,
    ) -> bool:
        """Clean the old profile and apply the new one while its DLL host is stopped.

        With ``defer_live_files`` only bookkeeping, the GPU route, and log
        lines are updated; DLL/addon/ReShade files are left untouched because
        the host is idle, and applied lazily when scaling starts.
        """
        reshade_swapped = False
        if not defer_live_files and self.capture_overlay_settings():
            # Stopping LS can flush a final overlay write after the
            # original plan was built. Rebuild before copying that plan.
            deployment_files = self.resolve_deployment_files(profile, target_hwnd=target_hwnd,
                **({} if provision_assets else {"provision_assets": False}))
        if previous and not defer_live_files:
            self._cleanup_profile(previous)

        configured_exe = self.profile_manager.config.lossless_scaling_exe_path
        if configured_exe and not defer_live_files:
            from .managed_runtime import ManagedRuntime
            runtime = getattr(self.profile_manager, "managed_runtime", None)
            original_exe = configured_exe
            if isinstance(runtime, ManagedRuntime):
                configured_exe = str(runtime.for_deployment(
                    Path(original_exe), self.asset_store, deployment_files,
                    self.profile_manager.config.lossless_source_exe_path))
            # A locked DLL must leave the previous profile's shared XML intact.
            manifest = self.deployment_manager.apply(
                profile_id=profile.id if profile else None,
                lossless_scaling_exe=configured_exe,
                files=deployment_files,
            )
            self._apply_native_profile(profile)
            if gpu_route is not None:
                route_change = self.lossless_settings.gpu_route_changes_required(
                    profile.lossless_profile_title if profile else None,
                    int(gpu_route.get("lsGpuId", 0)),
                    int(gpu_route.get("lsDisplayId", 0)),
                    include_fallback=True,
                )
                route_updated = self.lossless_settings.update_gpu_route(
                    profile.lossless_profile_title if profile else None,
                    int(gpu_route.get("lsGpuId", 0)),
                    int(gpu_route.get("lsDisplayId", 0)),
                    include_fallback=True,
                ) if route_change else False
                if route_change is False or route_updated:
                    self.state.current_gpu_route_key = self._gpu_route_key(gpu_route)
                if route_updated:
                    logger.info("Applied GPU route for '%s': GPU %s (%s), display %s", profile.name if profile else "Default", gpu_route.get("lsGpuId"), gpu_route.get("gpuName") or gpu_route.get("gpuDeviceId") or "Auto", gpu_route.get("lsDisplayId"))
                    if notify_overlay:
                        self.overlay_indicator.log(
                            f"Routing GPU {gpu_route.get('lsGpuId')} / "
                            f"display {gpu_route.get('lsDisplayId')} for "
                            f"'{profile.name if profile else 'Default'}'",
                            kind="info", anchor_hwnd=target_hwnd)
            if profile:
                self.addon_configs.mark_applied(profile)
                if (notify_overlay and self.profile_manager.config.addon_manager_enabled
                        and profile.addon_manager_enabled and getattr(profile, "addon_config", None)):
                    self.overlay_indicator.log(
                        "Applying addon configuration",
                        anchor_hwnd=target_hwnd)
                self.asset_store.write_profile_manifest(profile.id, manifest)
                if park_runtime:
                    self.deployment_manager.set_runtime_packages_active(
                        configured_exe,
                        self._runtime_providers(profile),
                        active=False,
                    )

            if configured_exe != original_exe:
                # Publish the new path only once its files and rollback receipt are complete.
                runtime.bind(self.profile_manager, Path(configured_exe), self.asset_store)
                try:
                    self.profile_manager.save_config()
                except Exception:
                    runtime.bind(self.profile_manager, Path(original_exe), self.asset_store)
                    raise
                if self.runtime_reset_callback:
                    self.runtime_reset_callback()
                logger.info("Selected cached LS installation: %s", configured_exe)

        self.state.current_active_profile = profile
        if not profile:
            return False

        if (not defer_live_files and self.profile_manager.config.addon_manager_enabled
                and profile.addon_manager_enabled and profile.reshade and profile.reshade.enabled):
            reshade = profile.reshade
            lossless_dir = self._lossless_scaling_dir()
            reshade_ini_path = str(Path(lossless_dir) / "ReShade.ini") if lossless_dir else None
            managed_config = (
                self.reshade_profiles.config_path(
                    reshade.managed_profile_id,
                    interactive=True,
                    **({} if provision_assets else {"provision": False}),
                )
                if reshade.managed_profile_id
                else None
            )
            if reshade_ini_path and managed_config:
                backup_path = Path(reshade_ini_path).with_suffix(".ini.bak")
                owned_backup = not backup_path.exists()
                if ReshadeManager.apply_managed_config(reshade_ini_path, str(managed_config)):
                    reshade_swapped = True
                    if notify_overlay:
                        self.overlay_indicator.log(
                            f"Copying ReShade preset: {reshade.managed_profile_id}",
                            anchor_hwnd=target_hwnd)
                    if owned_backup:
                        self._reshade_inis[profile.id] = reshade_ini_path
            elif reshade_ini_path and reshade.preset_path:
                backup_path = Path(reshade_ini_path).with_suffix(".ini.bak")
                owned_backup = not backup_path.exists()
                if ReshadeManager.swap_preset(
                    reshade_ini_path, reshade.preset_path, profile_id=profile.id,
                    config_dir=self.profile_manager.config_dir,
                    overlay_hotkey=self.profile_manager.config.reshade_overlay_hotkey,
                ):
                    reshade_swapped = True
                    if notify_overlay:
                        self.overlay_indicator.log(
                            "Copying ReShade preset: "
                            f"{Path(reshade.preset_path).name}",
                            anchor_hwnd=target_hwnd)
                    if owned_backup:
                        self._reshade_inis[profile.id] = reshade_ini_path

        if trigger_runtime_actions:
            self._trigger_profile_runtime_actions(
                profile,
                reshade_swapped=reshade_swapped,
                target_pid=target_pid,
                target_hwnd=target_hwnd,
                suppress_auto_scale=suppress_auto_scale,
            )
        return reshade_swapped

    def _trigger_profile_runtime_actions(
        self,
        profile: Optional[Profile],
        *,
        reshade_swapped: bool,
        target_pid: Optional[int] = None,
        target_hwnd: Optional[int] = None,
        suppress_auto_scale: bool = False,
    ) -> None:
        if not profile:
            logger.info("Automatic scaling skipped: no matching profile")
            return
        if reshade_swapped and profile.reshade and profile.reshade.reload_hotkey:
            ReshadeManager.trigger_reshade_reload(profile.reshade.reload_hotkey)
        if not suppress_auto_scale and self._auto_scaling_suppressed(target_pid):
            logger.info("Automatic scaling skipped for PID %s after a manual stop or unconfirmed request", target_pid)
            return
        if (
            not profile.is_default
            and profile.auto_scale
            and self.profile_manager.config.disable_native_auto_scale
            and self.state.auto_scale_enabled
            and not suppress_auto_scale
        ):
            # Browser profiles scale only on an explicit extension event
            # (reason="browser_video"). Focusing chrome.exe — including our
            # own dashboard --app window — must never auto-scale it, or the
            # Chrome profile latches on with nothing actually scaling.
            if self._is_browser_profile(profile):
                logger.info(
                    "Skipped focus auto-scale for browser profile '%s'; waiting for extension event",
                    profile.name,
                )
                return
            delay_ms = self.profile_manager.config.global_hotkey.activation_delay_ms
            logger.info("Automatic scaling scheduled for '%s' in %sms (PID=%s, HWND=%s)",
                        profile.name, delay_ms, target_pid, target_hwnd)
            if target_pid is not None and target_hwnd is not None and self.process_watcher:
                deadline = time.monotonic() + (delay_ms / 1000.0)
                while True:
                    if not self.process_watcher.target_is_foreground(
                        target_pid, target_hwnd
                    ):
                        logger.info(
                            "Cancelled stale auto-scale for '%s' because foreground moved away",
                            profile.name,
                        )
                        self.process_watcher.invalidate_foreground_cache()
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))
            self.set_scaling(
                True,
                profile,
                reason="focus",
                target_pid=target_pid,
                target_hwnd=target_hwnd,
            )
        else:
            reasons = []
            if profile.is_default:
                reasons.append("Default profile requires manual activation")
            if not profile.auto_scale:
                reasons.append("profile auto-scale is disabled")
            if not self.profile_manager.config.disable_native_auto_scale:
                reasons.append("helper does not own automatic scaling")
            if not self.state.auto_scale_enabled:
                reasons.append("global auto-scale is disabled")
            if suppress_auto_scale:
                reasons.append("automatic activation suppressed for this operation")
            logger.info("Automatic scaling skipped for '%s': %s", profile.name, "; ".join(reasons))

    @staticmethod
    def _is_browser_profile(profile: Profile) -> bool:
        if profile.target_domain:
            return True
        browser_processes = {value.casefold() for value in DEFAULT_BROWSER_EXECUTABLES}
        configured = {value.casefold() for value in profile.target_processes}
        if profile.target_process:
            configured.add(profile.target_process.casefold())
        return bool(configured & browser_processes)

    def _cleanup_profile(self, profile: Profile) -> None:
        reshade_ini = self._reshade_inis.pop(profile.id, None)
        if reshade_ini:
            if not ReshadeManager.restore_backup(reshade_ini):
                ini_path = Path(reshade_ini)
                if ReshadeManager._is_lossless_scaling_ini(ini_path):
                    ini_path.unlink(missing_ok=True)

    def revert_managed_addons(self) -> Dict:
        """Restore/remove only add-on files recorded as owned by the helper."""
        with self._lock:
            nvidia_reverted = self.nvidia_profile_manager.restore_managed_changes()
            for profile_id, reshade_ini in list(self._reshade_inis.items()):
                if not ReshadeManager.restore_backup(reshade_ini):
                    raise RuntimeError(
                        f"Could not restore the managed ReShade configuration for {profile_id}"
                    )
                self._reshade_inis.pop(profile_id, None)

            configured_exe = self.profile_manager.config.lossless_scaling_exe_path or ""
            manifest = self.deployment_manager.apply(
                profile_id=None,
                lossless_scaling_exe=configured_exe,
                files=[],
            )
            self.state.current_active_profile = None
            self.state.scaling_owner_profile_id = None
            self.state.scaling_trigger = None
            manifest["nvidiaProfileReverted"] = nvidia_reverted
            return manifest

    def retry_deployment_recovery(self) -> None:
        with self._lock:
            if self.state.is_scaling_active:
                raise ValueError("Stop scaling before retrying deployment recovery")
            was_running = bool(self.process_watcher and self.process_watcher.check_is_lossless_scaling_running())
            if was_running and not self.process_watcher.stop_lossless_scaling():
                raise RuntimeError("Lossless Scaling could not be stopped for recovery")
            self.deployment_manager.retry_recovery(self.profile_manager.config.lossless_scaling_exe_path)
            if was_running and not self.process_watcher.launch_lossless_scaling(force=True):
                raise RuntimeError("Recovery succeeded, but Lossless Scaling could not be restarted")

    def shutdown(self) -> None:
        self.profile_preparation.stop()
        with self._lock:
            self.capture_overlay_settings()
            try:
                self.overlay_indicator.stop()
            except Exception:
                pass
            for reshade_ini in list(self._reshade_inis.values()):
                ReshadeManager.restore_backup(reshade_ini)
            self._reshade_inis.clear()
