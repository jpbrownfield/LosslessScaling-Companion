"""Acceptance checks for measured RTSS decisions and isolated save/reload trials."""

from __future__ import annotations

from ..core.models import Profile, RtssLimiterConfig
from ..core.profile_manager import ProfileManager
from ..core.state import AppState
from .dynamic_limiter import DynamicLimiterController


def check_load_cycle(samples, target, maximum, minimum):
    """Grade only events actually exercised by the workload."""
    checks = {}
    previous = maximum
    release_windows = 0
    stable_windows = 0
    learned = None
    spike_starts = 0
    spike_pressure = False
    last_phase = None
    for sample in samples:
        phase = sample["load_phase"]
        if phase == "fixed":
            break
        limit = sample.get("current_limit")
        reserve = sample.get("gpu_headroom_percent")
        if limit is None or reserve is None:
            release_windows = stable_windows = 0
            continue
        if phase == "spike" and last_phase != phase:
            spike_starts += 1
        last_phase = phase
        if spike_starts and reserve < target - 2:
            spike_pressure = True
        if spike_starts and limit < previous:
            checks["spike_resistance"] = "fail"
        if sample["state"] == "sampling":
            previous = limit
            continue

        delta = limit - previous
        floor = max(1, target - 2)
        qualified = sample.get("representative_gameplay") and sample["state"] in (
            "calibrated", "calibrating", "recovering",
        )
        surplus = qualified and reserve > target + 5 and previous < maximum
        release_windows = release_windows + 1 if surplus and phase == "release" else 0
        if phase == "release" and (delta > 0 or release_windows >= 6):
            if release_windows == 6 and delta == 1:
                checks.setdefault("upward_recovery", "pass")
            else:
                checks["upward_recovery"] = "fail"
            release_windows = 0
        if qualified and floor <= reserve < target:
            if delta:
                checks["tolerance"] = "fail"
            else:
                checks.setdefault("tolerance", "pass")
        if qualified and reserve < floor and previous > minimum:
            deficit = target - reserve
            step = 3 if deficit > 10 else 2 if deficit > 5 else 1
            if limit == max(minimum, previous - step):
                checks.setdefault("pressure_steps", "pass")
            else:
                checks["pressure_steps"] = "fail"

        stable = qualified and reserve >= floor and not surplus and delta == 0
        stable_windows = stable_windows + 1 if stable else 0
        saved = sample.get("learned_limit")
        if saved != learned or (stable_windows >= 6 and saved != limit):
            if stable_windows < 6 or saved != limit:
                checks["delayed_learning"] = "fail"
            else:
                checks.setdefault("delayed_learning", "pass")
        learned, previous = saved, limit
    if spike_starts == 3 and spike_pressure:
        checks.setdefault("spike_resistance", "pass")
    return {name: checks.get(name, "inconclusive") for name in (
        "pressure_steps", "tolerance", "upward_recovery", "spike_resistance", "delayed_learning",
    )}


class _SimulatedGame:
    """Deterministic telemetry and cap readback with no live RTSS writes."""
    headroom = 15
    limit = None

    def sample_for_scaling(self, target_pid, lossless_pid):
        return {"gpu_headroom_percent": self.headroom, "game_gpu_percent": 65,
                "lossless_gpu_percent": 10, "gpu_adapters": ["simulated"]}

    def apply_profile(self, profile, previous, configured_path, *, framerate_limit):
        self.limit = framerate_limit

    def read_limit(self, profile):
        return self.limit

    def close(self):
        pass


def simulate_limiter_restart(directory):
    """Run the production controller through a game exit and fresh disk reload."""
    manager = ProfileManager(directory)
    profile = Profile(id="restart-test", name="Simulated game", target_process="Game.exe",
                      rtss=RtssLimiterConfig(enabled=True, limit_mode="dynamic",
                                             maximum_framerate_limit=120, gpu_target_percent=15,
                                             managed_target_process="Game.exe"))
    manager.config.profiles = [profile]
    manager.config.active_profile_id = profile.id
    manager.config.rtss_frame_limiting_enabled = True
    manager.save_config()
    game = _SimulatedGame()
    state = AppState()
    state.is_scaling_active = True
    state.current_scaled_target = {"pid": 101}
    state.current_active_profile = profile
    now = 0
    running = True

    def controller(store):
        limiter = DynamicLimiterController(
            store, state, game, telemetry=game, time_fn=lambda: now,
            process_running_fn=lambda pid: running, process_age_fn=lambda pid: 0,
        )
        limiter._find_lossless_pid = lambda: 201
        return limiter

    limiter = controller(manager)

    def play(reserves):
        nonlocal now
        for reserve in reserves:
            now += 1
            game.headroom = reserve
            limiter.poll()

    play([15] * 10 + [4] * 5 + [8] * 5 + [12] * 5)
    checks = {"pressure_steps": game.limit == 114}
    play([14.9] * 25)
    checks["tolerance"] = game.limit == 114
    early = profile.rtss.learned_framerate_limit
    play([15] * 5)
    saved = profile.rtss.learned_framerate_limit
    checks["delayed_learning"] = early is None and saved == 114
    play([22] * 25)
    before = game.limit
    play([22] * 5)
    checks["upward_recovery"] = before == 114 and game.limit == 115
    play([2, 2, 15, 15, 15] * 3)
    checks["spike_resistance"] = game.limit == 115 and profile.rtss.learned_framerate_limit == saved
    running = state.is_scaling_active = False
    limiter.poll()
    restored = game.limit
    limiter.close()

    reloaded = ProfileManager(directory)
    state.current_active_profile = reloaded.get_profile_by_id(profile.id)
    state.current_scaled_target = {"pid": 102}
    running = state.is_scaling_active = True
    game.limit = None
    limiter = controller(reloaded)
    limiter.poll()
    limiter.close()
    checks["restart"] = restored == saved == game.limit == 114
    return {"checks": {key: "pass" if passed else "fail" for key, passed in checks.items()},
            "saved_fps": saved, "exit_fps": restored, "restart_fps": game.limit}
