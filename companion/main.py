"""
Main entry point for LS Companion.
Runs the WebSocket server, process monitor, and system tray simultaneously.
"""

import asyncio
import os
import sys
import threading
import time
import logging
from pathlib import Path
from typing import Optional

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (%(name)s) %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("LSCompanion")

from .core.profile_manager import ProfileManager
from .services.runtime_logging import configure_runtime_logging, runtime_log_buffer, maintain_runtime_logs
from .core.state import AppState
from .services.server import CompanionWebSocketServer
from .services.process_watcher import ProcessWatcher
from .services.ls_inspector import LosslessScalingInspector
from .services.automation import AutomationController
from .services.overlay_indicator import production_indicator
from .services.ls_settings import LosslessSettingsXml
from .services.asset_store import AssetStore
from .services.release_providers import ReleaseManager
from .services.process_lasso_monitor import ProcessLassoScalingMonitor
from .services.rtss_manager import RtssProfileManager
from .services.dynamic_limiter import DynamicLimiterController
from .services.hotkey_listener import GlobalHotkeyListener
from .services.single_instance import SingleInstanceGuard
from .services.lossless_locator import find_lossless_scaling_executable
from .services.managed_runtime import ManagedRuntime
from .services.proxy_menu import AddonManagerMenuController
from .ui.tray import CompanionTrayIcon
from .services.simulation_adapters import (
    SimulationNvidiaProfileManager,
    SimulationHotkeyTrigger,
    SimulationRtssProfileManager,
    SimulationStartupTaskManager,
)


def simulation_mode_enabled() -> bool:
    """Allow simulation only from source; production executables must stay live."""
    return (
        not bool(getattr(sys, "frozen", False))
        and os.environ.get("LOSSLESS_COMPANION_SIMULATION") == "1"
    )


class CompanionApplication:
    SHUTDOWN_TIMEOUT_SECONDS = 10.0

    def __init__(self, config_dir: Optional[Path] = None):
        runtime_log_buffer()
        self.simulation_mode = simulation_mode_enabled()
        self.config_dir = config_dir
        self._instance_guard: Optional[SingleInstanceGuard] = None

    def _initialize(self):
        self.profile_manager = ProfileManager(self.config_dir)
        try:
            log_path = configure_runtime_logging(self.profile_manager.config_dir)
            logger.info("Companion session starting (simulation=%s); persistent log: %s", self.simulation_mode, log_path)
        except OSError:
            logger.exception("Could not open the persistent Companion log; live Log remains available")
        self.asset_store = AssetStore(self.profile_manager.config.asset_store_path)
        if not self.simulation_mode:
            detected_lossless = find_lossless_scaling_executable(
                self.profile_manager.config.lossless_source_exe_path
                or self.profile_manager.config.lossless_scaling_exe_path
            )
            if not detected_lossless:
                raise RuntimeError("Install Lossless Scaling before starting Companion's managed runtime")
            runtime = ManagedRuntime(self.profile_manager.config_dir)
            executable = runtime.prepare(
                detected_lossless, self.asset_store,
                preferred_executable=self.profile_manager.config.lossless_scaling_exe_path,
                seed_settings=(Path(self.profile_manager.config.lossless_settings_xml_path)
                               if self.profile_manager.config.lossless_settings_xml_path else None),
            )
            self.profile_manager.config.lossless_source_exe_path = str(detected_lossless)
            runtime.bind(self.profile_manager, executable, self.asset_store)
            self.profile_manager.save_config()
            logger.info("Managed LS ready: source=%s; clone=%s; private settings=%s", detected_lossless, executable, runtime.settings)
        self.state = AppState()
        self.state.simulation_mode = self.simulation_mode
        self.state.auto_scale_enabled = (
            self.profile_manager.config.disable_native_auto_scale
            and not self.profile_manager.repair_session
        )
        self.ls_settings = LosslessSettingsXml(self.profile_manager.config.lossless_settings_xml_path)
        self._settings_backup_ready = bool(self.ls_settings.ensure_initial_backup())
        if not self.profile_manager.repair_session:
            self.profile_manager.ensure_lossless_default_profile(self.ls_settings.get_profile())
            if not self.simulation_mode and self.profile_manager.config.native_profile_import_pending:
                snapshot = self.ls_settings.read()
                if snapshot.get("exists") and not snapshot.get("error"):
                    count = self.profile_manager.import_native_games(snapshot["profiles"], first_launch=True)
                    logger.info("Imported %d Lossless Scaling game profiles on first launch", count)
        self._next_settings_backup_check = 0.0
        self.ls_inspector = LosslessScalingInspector(
            settings_xml_path=self.profile_manager.config.lossless_settings_xml_path,
            lossless_exe_path=self.profile_manager.config.lossless_scaling_exe_path,
        )
        self.proxy_menu = AddonManagerMenuController(self.state)
        self.process_watcher = ProcessWatcher(
            self.profile_manager,
            self.state,
            lossless_settings=self.ls_settings,
            proxy_menu=self.proxy_menu,
            on_lossless_scaling_started=self.ls_inspector.reset_runtime_state,
        )
        self.release_manager = ReleaseManager(
            self.asset_store,
            check_interval_hours=self.profile_manager.config.update_check_interval_hours,
        )
        self.automation = AutomationController(
            self.profile_manager,
            self.state,
            self.process_watcher,
            asset_store=self.asset_store,
            lossless_settings=self.ls_settings,
            overlay_indicator=production_indicator(self.profile_manager),
            nvidia_profile_manager=(
                SimulationNvidiaProfileManager() if self.simulation_mode else None
            ),
            hotkey_trigger=(
                SimulationHotkeyTrigger(
                    Path(self.profile_manager.config.lossless_scaling_exe_path).parent
                    / "simulation.command"
                )
                if self.simulation_mode
                and self.profile_manager.config.lossless_scaling_exe_path
                else None
            ),
        )
        if not self.simulation_mode:
            self.automation.scaling_state_probe = (
                self.ls_inspector.probe_scaling_observation
            )
            self.automation.scaling_confirmation_begin = (
                self.ls_inspector.begin_scaling_confirmation
            )
            self.automation.scaling_confirmation_end = (
                self.ls_inspector.end_scaling_confirmation
            )
            self.automation.scaling_confirmation_diagnostics = (
                self.ls_inspector.confirmation_debug_snapshot
            )
        self.process_watcher.on_profile_changed = (
            lambda profile, exe_path=None, **kwargs:
            self.automation.activate_profile(
                profile, exe_path, source="process match", **kwargs)
        )
        self.process_watcher.on_scaling_target_closed = (
            lambda: self.automation.handle_scaling_target_closed()
        )
        self.process_lasso_monitor = ProcessLassoScalingMonitor(
            self.profile_manager, self.state, self.process_watcher, self.automation
        )
        self.rtss_manager = (
            SimulationRtssProfileManager()
            if self.simulation_mode
            else RtssProfileManager(self.profile_manager.config.rtss_install_path)
        )
        self.dynamic_limiter = DynamicLimiterController(
            self.profile_manager, self.state, self.rtss_manager
        )
        self.hotkey_listener = GlobalHotkeyListener(
            self.profile_manager, self.state, self.automation.handle_override_hotkey,
            native_stop_callback=self.automation.observe_native_scaling_hotkey,
        )
        self.server = CompanionWebSocketServer(
            self.profile_manager,
            self.state,
            self.process_watcher,
            self.automation,
            self.ls_settings,
            self.asset_store,
            self.release_manager,
            rtss_manager=self.rtss_manager,
            dynamic_limiter=self.dynamic_limiter,
            hotkey_listener=self.hotkey_listener,
            startup_manager=(
                SimulationStartupTaskManager() if self.simulation_mode else None
            ),
            on_installer_launched=self.request_update_shutdown,
            proxy_menu=self.proxy_menu,
        )
        self.automation.presentmon_provider = self.server._presentmon_executable
        
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.server_thread: Optional[threading.Thread] = None
        self.monitor_thread: Optional[threading.Thread] = None
        self.running = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_complete = threading.Event()
        self._shutdown_watchdog_started = False
        self._native_auto_scale_enforced = False
        self._next_native_auto_scale_check = 0.0
        self._ls_startup_recheck_at = None
        self.tray = CompanionTrayIcon(
            self.profile_manager,
            self.state,
            self.process_watcher,
            self.ls_inspector,
            self.automation,
            on_exit_callback=self.request_stop,
            startup_manager=self.server.startup_manager,
            on_check_updates_callback=self.check_for_updates,
            on_install_update_callback=self.install_update,
            proxy_menu=self.proxy_menu,
        )
        self.server.on_runtime_changed = self.tray.refresh_state
        self.automation.runtime_reset_callback = self._clean_install_runtime_changed

    def _clean_install_runtime_changed(self) -> None:
        config = self.profile_manager.config
        self.ls_inspector.rebind_runtime(config.lossless_scaling_exe_path, config.lossless_settings_xml_path)
        self._settings_backup_ready = self.ls_settings.initial_backup_path.is_file()
        self._native_auto_scale_enforced = False
        self._next_native_auto_scale_check = 0.0
        self._next_settings_backup_check = 0.0

    def _start_shutdown_watchdog(self) -> None:
        if self._shutdown_watchdog_started:
            return
        self._shutdown_watchdog_started = True

        def enforce_exit() -> None:
            if self._shutdown_complete.wait(self.SHUTDOWN_TIMEOUT_SECONDS):
                return
            logger.critical(
                "Graceful shutdown exceeded %.1f seconds; forcing process exit",
                self.SHUTDOWN_TIMEOUT_SECONDS,
            )
            os._exit(0)

        threading.Thread(
            target=enforce_exit,
            daemon=True,
            name="ShutdownWatchdog",
        ).start()

    def request_stop(self) -> None:
        """Signal shutdown without blocking the Windows tray message loop."""
        if self._shutdown_complete.is_set():
            return
        logger.info("Tray requested LS Companion shutdown.")
        self.running = False
        preparation = getattr(getattr(self, "automation", None), "profile_preparation", None)
        if preparation is not None:
            preparation.stop()
        self._start_shutdown_watchdog()
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(lambda: None)

    def check_for_updates(self):
        """Run a forced companion update check on the server event loop."""
        if not self.loop or not self.loop.is_running():
            raise RuntimeError("The companion update service is not running yet")
        return asyncio.run_coroutine_threadsafe(
            self.server._refresh_companion_update(force=True), self.loop
        )

    def install_update(self, version: str):
        """Download, verify, and silently apply the selected release from the tray."""
        if not self.loop or not self.loop.is_running():
            raise RuntimeError("The companion update service is not running yet")
        return asyncio.run_coroutine_threadsafe(
            self.server.apply_companion_update(version), self.loop
        )

    def request_update_shutdown(self) -> None:
        """Release the installed payload after handing control to its installer."""
        logger.info("Installer launched; releasing LS Companion files for replacement.")
        self.request_stop()
        try:
            from .ui.dashboard_window import close_dashboard_window

            # The helper uses this same packaged executable. Release it before
            # stopping the tray lets the parent exit and setup replace the files.
            close_dashboard_window(wait=True)
        except Exception:
            logger.exception("Could not close the dashboard for the companion update")
        try:
            if self.tray.icon:
                self.tray.icon.stop()
        except Exception:
            logger.exception("Could not stop the tray after launching the installer")

    def _run_async_server(self):
        """Runs the asyncio WebSocket server in a dedicated thread."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        def report_async_failure(loop, context):
            error = context.get("exception")
            logger.error("Background async task failed: %s", context.get("message", "unknown failure"),
                         exc_info=(type(error), error, error.__traceback__) if error else None)
        self.loop.set_exception_handler(report_async_failure)

        async def _main_loop():
            await self.server.start()
            try:
                # The installer passes this flag only for the update relaunch.
                # Wait for the dashboard HTTP endpoint to be listening first.
                if self.running and "--reopen-dashboard" in sys.argv:
                    self.tray._open_dashboard(None, None)
                while self.running:
                    await asyncio.sleep(1)
            finally:
                await self.server.stop()

        try:
            self.loop.run_until_complete(_main_loop())
        except Exception as e:
            logger.error(f"Async server loop error: {e}")
        finally:
            if not self.loop.is_closed():
                self.loop.close()
            if self.running:
                logger.error("Companion server stopped unexpectedly; closing the app")
                self.request_stop()
                from .ui.dashboard_window import close_dashboard_window
                close_dashboard_window()
                if self.tray.icon:
                    self.tray.icon.stop()

    def _run_process_monitor(self):
        """Background thread to poll foreground windows, inspect Lossless Scaling logs and overlay."""
        logger.info("Starting background process and window monitor...")
        while self.running:
            try:
                maintain_runtime_logs()
                if self._instance_guard and self._instance_guard.consume_dashboard_request():
                    self.tray._open_dashboard(None, None)
                if (self.profile_manager.repair_session or self.state.update_in_progress
                        or self.state.gpu_mapping_in_progress):
                    time.sleep(0.5)
                    continue
                if (self._ls_startup_recheck_at is not None
                        and time.monotonic() >= self._ls_startup_recheck_at):
                    due = self._ls_startup_recheck_at
                    self._ls_startup_recheck_at = None
                    # A profile switch can change the managed path. Re-read it
                    # under the automation lock, and never catch up long after login.
                    with self.automation._lock:
                        if (self.running and time.monotonic() - due < 10
                                and not self.state.benchmark_mode_active
                                and not self.state.gpu_mapping_in_progress
                                and not self.state.update_in_progress):
                            self.process_watcher.start_lossless_runtime(recheck=True)
                elif self._ls_startup_recheck_at is None and self.process_watcher.close_manual_lossless_instances():
                    self.tray._notify(
                        "Running Lossless Scaling manually will conflict with LS Companion. "
                        "Please close LS companion if you want to use Lossless Scaling manually."
                    )
                if (
                    not self._settings_backup_ready
                    and time.monotonic() >= self._next_settings_backup_check
                ):
                    self._settings_backup_ready = bool(
                        self.ls_settings.ensure_initial_backup()
                    )
                    if self._settings_backup_ready:
                        self.profile_manager.ensure_lossless_default_profile(
                            self.ls_settings.get_profile()
                        )
                    self._next_settings_backup_check = time.monotonic() + 5.0
                if (
                    self.profile_manager.config.lossless_control_configured
                    and not self._native_auto_scale_enforced
                    and time.monotonic() >= self._next_native_auto_scale_check
                ):
                    self._native_auto_scale_enforced = (
                        self.process_watcher.enforce_helper_scaling_control()
                    )
                    self._next_native_auto_scale_check = time.monotonic() + 5.0
                if not self.state.benchmark_mode_active:
                    self.process_watcher.check_foreground_and_update()
                    self.process_lasso_monitor.poll()
                lossless_running = self.process_watcher.check_is_lossless_scaling_running()
                
                # Check live scaling target via log / overlay
                if not self.state.benchmark_mode_active:
                    settings_title = (
                        self.state.current_active_profile.lossless_profile_title
                        if self.state.current_active_profile else None
                    )
                    if not lossless_running and not self.simulation_mode:
                        self.ls_inspector.reset_runtime_state()
                        target_info = self.ls_inspector.inspect_current_scaling_target(
                            fallback_foreground=False,
                            settings_profile_title=settings_title,
                        )
                        target_info.is_active = False
                        target_info.source = "process_state"
                    else:
                        target_info = self.ls_inspector.inspect_current_scaling_target(
                            settings_profile_title=settings_title
                        )
                    self._observe_scaling_target(target_info)
                    self.automation.reconcile_pending_addon_settings()
                    self.automation.reconcile_gpu_route()
                    self.dynamic_limiter.poll()
                    self.automation.profile_preparation.poll()
                self.automation.gloam_integration.poll()
                self.automation.maintain_storage()
            except Exception as e:
                logger.exception("Process monitor tick failed")
            time.sleep(1.0)

    def _observe_scaling_target(self, target_info) -> None:
        self.state.current_scaled_target = target_info.to_dict()
        needs_minimize_target = (
            target_info.is_active
            and self.profile_manager.config.minimize_other_windows_on_scale
            and (
                not self.state.scaling_target_verified_for_minimization
                or (target_info.source == "log_file" and target_info.pid
                    and target_info.pid != self.state.scaling_target_pid)
            )
        )
        # Capture can become active before its source is identified. Reconcile
        # that late identity too, without re-enumerating windows on steady ticks.
        if target_info.source != "unknown" and (
            target_info.is_active != self.state.is_scaling_active or needs_minimize_target
        ):
            self.automation.reconcile_observed_scaling_state(
                target_info.is_active, self.state.current_scaled_target)

    def start(self):
        from .services.maintenance import wait_for_trim_restart
        retry_trim = wait_for_trim_restart()
        self._instance_guard = SingleInstanceGuard("simulation" if self.simulation_mode else "companion")
        if not self._instance_guard.acquire():
            if self._instance_guard.request_dashboard():
                logger.info("Requested dashboard activation in the running Companion")
                return
            holder = self._instance_guard.holder_pid
            detail = f" (PID {holder})" if holder else ""
            logger.error(
                "Another LS Companion instance is already running%s; exiting",
                detail,
            )
            print(
                f"Another LS Companion instance is already running{detail}; exiting.",
                flush=True,
            )
            return
        try:
            self._initialize()
        except BaseException:
            self._instance_guard.release()
            self._instance_guard = None
            raise
        try:
            if retry_trim:
                # Run once before LS and the monitor can acquire any files again.
                try:
                    result = self.automation.trim_profile_backups()
                    logger.info("Cleanup after restart: %s", result)
                    self.server.last_trim_result = result
                except Exception as error:
                    logger.exception("Cleanup after restart failed")
                    self.server.last_trim_result = {"error": str(error)}
            self._run()
        finally:
            self.stop()

    def _run(self):
        self.running = True

        try:
            self.automation.refresh_gpu_selections()
        except (OSError, ValueError, RuntimeError):
            logger.exception("Could not refresh persisted GPU selections at startup")

        if not self.profile_manager.repair_session:
            self._native_auto_scale_enforced = self.process_watcher.start_lossless_runtime()
            if not self.simulation_mode and self.profile_manager.config.auto_launch_lossless_scaling:
                self._ls_startup_recheck_at = time.monotonic() + 10.0
            self.hotkey_listener.start()
            self.process_watcher.start_cursor_recovery()

        # Start Server Thread
        self.server_thread = threading.Thread(target=self._run_async_server, daemon=True, name="WSServerThread")
        self.server_thread.start()

        # Start Process Monitor Thread
        self.monitor_thread = threading.Thread(target=self._run_process_monitor, daemon=True, name="MonitorThread")
        self.monitor_thread.start()

        logger.info("LS Companion is running. Check your Windows System Tray.")

        # Run Tray in Main Thread (Required for Windows Win32 message loop)
        try:
            self.tray.run()
        except KeyboardInterrupt:
            self.request_stop()

    def stop(self):
        if self._shutdown_complete.is_set():
            return
        with self._shutdown_lock:
            if self._shutdown_complete.is_set():
                return
            self._start_shutdown_watchdog()
            logger.info("Shutting down LS Companion...")
            self.running = False
            self.automation.gloam_integration.close()
            try:
                from .ui.dashboard_window import close_dashboard_window

                close_dashboard_window()
            except Exception:
                logger.exception("Could not close the dashboard during shutdown")
            try:
                self.hotkey_listener.stop()
            except Exception:
                logger.exception("Could not stop the global hotkey listener")
            if self.monitor_thread and self.monitor_thread is not threading.current_thread():
                self.monitor_thread.join(timeout=2)
            try:
                self.process_watcher.stop_cursor_recovery()
            except Exception:
                logger.exception("Could not stop cursor recovery observer")
            try:
                self.automation.shutdown()
            except Exception:
                logger.exception("Could not finish automation shutdown")
            try:
                self.dynamic_limiter.close()
            except Exception:
                logger.exception("Could not close the dynamic limiter")

            if self.loop and self.loop.is_running():
                self.loop.call_soon_threadsafe(lambda: None)
            if self.server_thread and self.server_thread is not threading.current_thread():
                self.server_thread.join(timeout=3)
            if any(thread and thread.is_alive() for thread in (self.server_thread, self.monitor_thread)):
                logger.error("Companion workers are still stopping; holding the instance guard until exit")
                return
            guard = getattr(self, "_instance_guard", None)
            if guard is not None:
                guard.release()
                self._instance_guard = None
            self._shutdown_complete.set()



def main():
    runtime_log_buffer()
    def report_thread_failure(args):
        logger.error("Background thread %s failed", args.thread.name if args.thread else "unknown",
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = report_thread_failure
    try:
        app = CompanionApplication()
        app.start()
    except Exception:
        logger.exception("Companion failed to start or stopped unexpectedly")
        raise


if __name__ == "__main__":
    main()
