"""Concurrent policy changes without any PPD profile change."""

import pytest

from test_transitions import _at_minimum, _guard, _tick, _uncap


@pytest.mark.parametrize("die", [99, 103, 108])
@pytest.mark.parametrize("cooling", [False, True])
def test_repair_unannounced_budget_release_at_next_sample(tmp_path, die, cooling):
    guard, actions, clock = _guard(tmp_path, profile="power-saver")
    _tick(guard, clock, 0, die)
    _tick(guard, clock, 0.5, die)
    before = actions.current_caps.copy()
    actions.cap_writes.clear()
    _uncap(guard, actions)
    status = _tick(guard, clock, 1.0, 55 if cooling else die)
    assert status["active_caps_khz"] == before
    assert actions.current_caps == before
    assert sorted(actions.cap_writes) == sorted(before.items())
    _tick(guard, clock, 1.5, 55 if cooling else die)
    assert sorted(actions.cap_writes) == sorted(before.items())
    guard.cleanup()


@pytest.mark.parametrize("die", [99, 103, 108])
def test_clpc_masks_userspace_release(tmp_path, die):
    guard, actions, clock = _guard(tmp_path, profile="power-saver")
    effective_max = {p.name: p.max_freq for p in guard.policies}
    request = actions.read_scaling_max_freq
    actions.read_scaling_max_freq = lambda p: min(request(p), effective_max[p.name])
    _tick(guard, clock, 0, die)
    before = actions.current_caps.copy()
    actions.cap_writes.clear()
    # The kernel has an independent ceiling. A budget daemon
    # can release the shared userspace request without affecting readback.
    effective_max.update(_at_minimum(guard))
    _uncap(guard, actions)
    _tick(guard, clock, 0.5, die)
    assert not actions.cap_writes
    # At the emergency minimum the two requests are indistinguishable.
    assert guard.active_caps == {
        name: khz for name, khz in before.items() if khz == effective_max[name]
    }
    effective_max.update(actions.current_caps)
    _tick(guard, clock, 1.0, die)
    assert actions.current_caps == before
    assert sorted(actions.cap_writes) == sorted(before.items())
    guard.cleanup()


def test_do_not_restore_displaced_limit_after_its_writer_exits(tmp_path):
    guard, actions, clock = _guard(tmp_path, profile="power-saver")
    actions.current_caps.update({"policy0": 3096000, "policy1": 2496000})
    before = _tick(guard, clock, 0, 103)["active_caps_khz"]
    assert len(before) == 2
    _uncap(guard, actions)
    _tick(guard, clock, 5.0, 103)
    assert actions.current_caps == before
    guard.cleanup()
    assert set(actions.releases) == set(before)


def test_unannounced_release_during_critical_to_hot(tmp_path):
    guard, actions, clock = _guard(tmp_path, profile="power-saver")
    actions.current_caps.update({"policy0": 2088000, "policy1": 1860000})
    _tick(guard, clock, 0, 103)
    _tick(guard, clock, 1, 55)
    _uncap(guard, actions)
    _tick(guard, clock, 16, 55)
    assert actions.current_caps == {"policy0": 2616000, "policy1": 2172000}
    guard.cleanup()
    assert set(actions.releases) == {"policy0", "policy1"}


def test_sigterm_cleanup_releases_caps_masked_by_clpc_low_power(tmp_path):
    """Reproduce live J715 leak: power-saver CLPC masks guard caps before SIGTERM."""
    guard, actions, clock = _guard(tmp_path, profile="balanced")
    clpc_ceiling = {"policy0": 4464000, "policy1": 2892000}
    orig_read = actions.read_scaling_max_freq
    orig_release_hold = actions.release_profile_hold

    def masked_read(p):
        return min(orig_read(p), clpc_ceiling[p.name])

    def release_hold_and_lift_clpc():
        ok = orig_release_hold()
        clpc_ceiling.update({"policy0": 4464000, "policy1": 2892000})
        return ok

    actions.read_scaling_max_freq = masked_read
    actions.release_profile_hold = release_hold_and_lift_clpc

    # Tick 0: enters CRITICAL, holds power-saver, writes 1800/1476 MHz userspace caps.
    _tick(guard, clock, 0, 103)
    assert actions.holding is True
    assert actions.current_caps == {"policy0": 1800000, "policy1": 1476000}

    # Kernel apple-clpc low-power clamps effective readback below our caps.
    clpc_ceiling.update({"policy0": 1260000, "policy1": 1080000})
    _tick(guard, clock, 0.5, 103)
    assert guard.active_caps == {}
    # Userspace request is still 1800/1476 MHz underneath CLPC's 1260/1080 MHz!
    assert actions.current_caps == {"policy0": 1800000, "policy1": 1476000}

    # SIGTERM cleanup must release power-saver hold first, reveal our 1800/1476
    # caps, and release both clusters cleanly to max_freq.
    guard.cleanup()
    assert actions.holding is False
    assert set(actions.releases) == {"policy0", "policy1"}
    assert actions.current_caps == {"policy0": 4464000, "policy1": 2892000}


def test_normal_cooldown_releases_caps_masked_during_critical(tmp_path):
    """After CLPC masks CRITICAL caps, releasing hold unmasks and frees them."""
    guard, actions, clock = _guard(tmp_path, profile="balanced")
    clpc_ceiling = {"policy0": 4464000, "policy1": 2892000}
    orig_read = actions.read_scaling_max_freq
    orig_release_hold = actions.release_profile_hold

    actions.read_scaling_max_freq = lambda p: min(orig_read(p), clpc_ceiling[p.name])

    def release_hold_and_lift():
        ok = orig_release_hold()
        clpc_ceiling.update({"policy0": 4464000, "policy1": 2892000})
        return ok

    actions.release_profile_hold = release_hold_and_lift

    _tick(guard, clock, 0, 103)
    assert actions.current_caps == {"policy0": 1800000, "policy1": 1476000}
    clpc_ceiling.update({"policy0": 1260000, "policy1": 1080000})
    _tick(guard, clock, 0.5, 103)

    # Cool down CRITICAL -> HOT -> WARM -> NORMAL while power-saver stays latched.
    _tick(guard, clock, 1.0, 55)
    _tick(guard, clock, 16.5, 55)  # CRITICAL -> HOT
    assert guard.tier == 2
    _tick(guard, clock, 17.0, 55)
    _tick(guard, clock, 29.5, 55)  # HOT -> WARM (starts 15s profile cooldown)
    assert guard.tier == 1
    _tick(guard, clock, 30.0, 55)
    _tick(guard, clock, 40.5, 55)  # WARM -> NORMAL
    assert guard.tier == 0
    assert actions.holding is True

    # After profile_restore_cooldown_s (15 s from HOT->WARM), hold drops -> CLPC lifts ->
    # guard detects its revealed 1800/1476 caps and releases both clusters!
    _tick(guard, clock, 45.0, 55)
    assert actions.holding is False
    assert set(actions.releases) == {"policy0", "policy1"}
    assert actions.current_caps == {"policy0": 4464000, "policy1": 2892000}
    guard.cleanup()


def test_crash_recovery_adopts_persisted_masked_caps(tmp_path):
    """If killed while CLPC masked our caps, restart releases them once CLPC lifts."""
    from test_thermal_guard import FakeClock, _make_fake_sysfs, atg

    paths = _make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
        tier2_enter_debounce_s=0.0,
    )
    clock = FakeClock()
    actions1 = atg.SystemActions(paths, dry_run=False)
    orig_read = actions1.read_scaling_max_freq
    clpc_ceiling = {"policy0": 4464000, "policy1": 2892000}
    actions1.read_scaling_max_freq = lambda p: min(orig_read(p), clpc_ceiling[p.name])
    actions1.hold_profile = lambda _p, reason="": True
    actions1.is_holding_profile = lambda: True

    guard1 = atg.ThermalGuard(cfg, paths=paths, actions=actions1, clock=clock)
    guard1.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=90.0)
    clpc_ceiling.update({"policy0": 1260000, "policy1": 1080000})
    clock.advance(0.5)
    guard1.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=90.0)
    assert guard1.active_caps == {}
    assert (run_dir / "applied-limits.json").is_file()
    del guard1  # Crash without cleanup while masked

    # Restart after CLPC low-power lifted (sysfs now shows our 1800/1476 caps).
    guard2 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths, dry_run=False), clock=clock
    )
    assert guard2.active_caps == {"policy0": 1800000, "policy1": 1476000}
    guard2.step(sensors=atg.SensorReading(50.0, 35.0, 40.0), cpu_busy_pct=5.0)
    p0_val = int((paths.cpufreq_dir / "policy0" / "scaling_max_freq").read_text().strip())
    p1_val = int((paths.cpufreq_dir / "policy1" / "scaling_max_freq").read_text().strip())
    assert p0_val == atg.MAX_FREQ_RELEASE_KHZ
    assert p1_val == atg.MAX_FREQ_RELEASE_KHZ
    assert not (run_dir / "applied-limits.json").exists()
