"""Crash-restart limit persistence and recovery tests."""

from __future__ import annotations

import json
from pathlib import Path
import stat

import test_thermal_guard as tg

atg = tg.atg


def _sensor(die_c: float, battery_c: float = 35.0, board_c: float = 40.0):
    return atg.SensorReading(
        die_c=die_c,
        battery_c=battery_c,
        board_c=board_c,
        primary=frozenset({"die", "battery", "board"}),
    )


def test_crash_recovery_restores_both_clusters_without_cleanup(tmp_path: Path):
    """Reproduce SIGKILL/OOM while throttling at 101 C, then restart at 50 C."""
    paths = tg._make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    clock = tg.FakeClock()

    # Instance 1 throttles at 101 C using real SystemActions writing fake sysfs.
    actions1 = atg.SystemActions(paths, dry_run=False)
    guard1 = atg.ThermalGuard(cfg, paths=paths, actions=actions1, clock=clock)
    guard1.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    clock.advance(5.0)
    guard1.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)

    p0_path = paths.cpufreq_dir / "policy0" / "scaling_max_freq"
    p1_path = paths.cpufreq_dir / "policy1" / "scaling_max_freq"
    assert int(p0_path.read_text().strip()) == 912000
    assert int(p1_path.read_text().strip()) == 900000

    state_file = run_dir / "applied-limits.json"
    assert state_file.is_file()
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["policies"]["policy0"]["limit_khz"] == 912000
    assert saved["policies"]["policy1"]["limit_khz"] == 900000

    # Simulate SIGKILL / OOM kill: abandon guard1 WITHOUT calling cleanup().
    del guard1

    # Instance 2 starts fresh at 50 C.
    actions2 = atg.SystemActions(paths, dry_run=False)
    guard2 = atg.ThermalGuard(cfg, paths=paths, actions=actions2, clock=clock)
    assert guard2.active_caps == {"policy0": 912000, "policy1": 900000}

    status = guard2.step(sensors=_sensor(50.0), cpu_busy_pct=5.0)
    assert status["tier"] == atg.TIER_NORMAL
    assert status["active_caps_khz"] == {}
    assert int(p0_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert int(p1_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert not state_file.exists()


def test_crash_recovery_leaves_externally_modified_limit_untouched(tmp_path: Path):
    """If another writer changed scaling_max_freq after crash, do not overwrite it."""
    paths = tg._make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    clock = tg.FakeClock()

    guard1 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    guard1.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    del guard1  # Crash without cleanup()

    p0_path = paths.cpufreq_dir / "policy0" / "scaling_max_freq"
    p1_path = paths.cpufreq_dir / "policy1" / "scaling_max_freq"
    # External writer sets policy0 to a different cap; policy1 remains at our 900000.
    p0_path.write_text("2616000\n", encoding="utf-8")

    guard2 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    assert guard2.active_caps == {"policy1": 900000}

    guard2.step(sensors=_sensor(50.0), cpu_busy_pct=5.0)
    assert int(p0_path.read_text().strip()) == 2616000
    assert int(p1_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert not (run_dir / "applied-limits.json").exists()


def test_crash_recovery_preserves_displaced_baseline(tmp_path: Path):
    """A pre-guard external limit displaced during throttling is restored on recovery."""
    paths = tg._make_fake_sysfs(tmp_path)
    p0_path = paths.cpufreq_dir / "policy0" / "scaling_max_freq"
    p1_path = paths.cpufreq_dir / "policy1" / "scaling_max_freq"
    p0_path.write_text("3300000\n", encoding="utf-8")

    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    clock = tg.FakeClock()

    guard1 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    guard1.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    assert int(p0_path.read_text().strip()) == 912000
    assert int(p1_path.read_text().strip()) == 900000
    del guard1  # Crash without cleanup()

    guard2 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    guard2.step(sensors=_sensor(50.0), cpu_busy_pct=5.0)
    assert int(p0_path.read_text().strip()) == 3300000
    assert int(p1_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert not (run_dir / "applied-limits.json").exists()


def test_state_is_persisted_before_scaling_max_freq_write(tmp_path: Path):
    """State file must already contain the target limit before writing sysfs."""
    paths = tg._make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    state_file = run_dir / "applied-limits.json"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    clock = tg.FakeClock()
    seen_before_write: list[tuple[str, int, dict]] = []

    class RecordingActions(tg.FakeActions):
        def write_scaling_max_freq(self, policy, khz: int) -> bool:
            assert state_file.is_file(), "applied-limits.json must exist before sysfs write"
            payload = json.loads(state_file.read_text(encoding="utf-8"))
            seen_before_write.append((policy.name, khz, payload))
            return super().write_scaling_max_freq(policy, khz)

    actions = RecordingActions()
    guard = atg.ThermalGuard(cfg, paths=paths, actions=actions, clock=clock)
    guard.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)

    assert len(seen_before_write) == 2
    for pol_name, khz, payload in seen_before_write:
        assert payload["policies"][pol_name]["limit_khz"] == khz

    guard.cleanup()
    assert not state_file.exists()


def test_crash_during_inflight_transition_recovers_previous_limit(tmp_path: Path):
    """Crash between pre-write persist and sysfs write still adopts previous_limit_khz."""
    paths = tg._make_fake_sysfs(tmp_path)
    p0_path = paths.cpufreq_dir / "policy0" / "scaling_max_freq"
    p0_path.write_text("3300000\n", encoding="utf-8")

    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    run_dir.mkdir(parents=True)
    state_file = run_dir / "applied-limits.json"
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "policies": {
                    "policy0": {
                        "limit_khz": 912000,
                        "previous_limit_khz": 3300000,
                        "displaced_khz": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=tg.FakeClock()
    )
    assert guard.active_caps == {"policy0": 3300000}
    guard.step(sensors=_sensor(50.0), cpu_busy_pct=5.0)
    assert int(p0_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert not state_file.exists()


def test_crash_recovery_while_still_hot_then_cooldown_releases_limits(tmp_path: Path):
    """Restarting while still hot keeps ownership and releases after normal cooldown."""
    paths = tg._make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
        tier1_hold_s=1.0,
        tier2_hold_s=1.0,
        tier3_hold_s=1.0,
        tier4_hold_s=1.0,
    )
    clock = tg.FakeClock()

    guard1 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    guard1.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    del guard1  # Crash without cleanup()

    guard2 = atg.ThermalGuard(
        cfg, paths=paths, actions=atg.SystemActions(paths), clock=clock
    )
    guard2.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    assert guard2.tier == atg.TIER_EMERGENCY

    # Step down EMERGENCY -> CRITICAL -> HOT -> WARM -> NORMAL
    for _ in range(10):
        guard2.step(sensors=_sensor(50.0), cpu_busy_pct=5.0)
        clock.advance(1.5)

    p0_path = paths.cpufreq_dir / "policy0" / "scaling_max_freq"
    p1_path = paths.cpufreq_dir / "policy1" / "scaling_max_freq"
    assert guard2.tier == atg.TIER_NORMAL
    assert int(p0_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert int(p1_path.read_text().strip()) == atg.MAX_FREQ_RELEASE_KHZ
    assert not (run_dir / "applied-limits.json").exists()


def test_dry_run_does_not_touch_persisted_state(tmp_path: Path):
    paths = tg._make_fake_sysfs(tmp_path)
    run_dir = tmp_path / "run" / "aurora-thermal-guard"
    cfg = atg.Config(
        status_file=str(run_dir / "status.json"),
        power_budget_status_file="",
        notify_enabled=False,
        emergency_suspend=False,
        disallow_performance_on_fanless=False,
    )
    guard = atg.ThermalGuard(cfg, paths=paths, dry_run=True, clock=tg.FakeClock())
    guard.step(sensors=_sensor(107.0), cpu_busy_pct=90.0)
    assert not (run_dir / "applied-limits.json").exists()


def test_service_unit_preserves_runtime_directory_on_restart():
    unit = (tg.PROJECT_ROOT / "aurora-thermal-guard.service").read_text(encoding="utf-8")
    assert "RuntimeDirectory=aurora-thermal-guard" in unit
    assert "RuntimeDirectoryPreserve=restart" in unit
