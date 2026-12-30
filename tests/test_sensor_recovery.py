"""Exercise incomplete sensor data using a synthetic sysfs tree."""

from test_thermal_guard import FakeActions, FakeClock, _m4_policies, atg


def test_missing_aggregate_bypasses_optional_channel_cache(tmp_path):
    paths, _ = _m4_policies(tmp_path)
    pmp = paths.hwmon_dir / "hwmon1"
    optional = pmp / "temp5_input"
    optional.write_text("101000")
    gated = {optional}
    assert atg.read_sensors(paths, gated).die_c == 58.0
    (pmp / "temp1_input").write_text("0")
    reading = atg.read_sensors(paths, gated)
    assert "hwmon:apple_pmp:aggregate" not in reading.primary
    assert reading.die_c == 101.0
    assert optional not in gated


def test_partial_sensor_loss_blocks_cooldown_until_recovery(tmp_path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    guard = atg.ThermalGuard(
        atg.Config(enable_journal_watcher=False, power_budget_status_file=""),
        paths=paths, policies=policies, actions=FakeActions(), clock=clock, wall_clock=clock,
    )
    pmp = paths.thermal_dir / "thermal_zone2" / "temp"
    smc = paths.thermal_dir / "thermal_zone1" / "temp"
    assert guard.step(cpu_busy_pct=10)["tier"] == 0
    pmp.write_text("0")
    smc.write_text("103000")
    clock.advance(1)
    hot = guard.step(cpu_busy_pct=10)
    assert hot["tier"] == atg.TIER_CRITICAL
    assert hot["sensors"]["missing_primary"] == ["tz:apple-pmp-die"]
    smc.write_text("50000")
    for seconds in (1, 45):
        clock.advance(seconds)
        assert guard.step(cpu_busy_pct=10)["tier"] == atg.TIER_CRITICAL
    pmp.write_text("51000")
    clock.advance(1)
    assert guard.step(cpu_busy_pct=10)["tier"] == atg.TIER_CRITICAL
    clock.advance(45)
    assert guard.step(cpu_busy_pct=10)["tier"] < atg.TIER_CRITICAL
    guard.cleanup()
