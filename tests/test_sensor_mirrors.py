"""Verify conditional use of the SMC thermal zone mirrors."""

from test_thermal_guard import _m4_policies, atg


def _mirror(paths, name, value):
    sensor = paths.hwmon_dir / "hwmon27"
    sensor.mkdir()
    (sensor / "name").write_text(name)
    (sensor / "temp1_input").write_text(str(value))
    return sensor


def test_die_mirror_does_not_hide_zone_failure(tmp_path):
    paths, _ = _m4_policies(tmp_path)
    _mirror(paths, "macsmc_soc_die", 101000)
    assert atg.read_sensors(paths).die_c == 58.0
    (paths.thermal_dir / "thermal_zone1" / "temp").write_text("0")
    reading = atg.read_sensors(paths)
    assert reading.die_c == 101.0
    assert "tz:macsmc_soc_die" not in reading.primary


def test_battery_mirror_excludes_ambient_channel(tmp_path):
    paths, _ = _m4_policies(tmp_path)
    sensor = _mirror(paths, "macsmc_battery", 48000)
    (sensor / "temp1_label").write_text("temp")
    (sensor / "temp2_label").write_text("ambient temp")
    (sensor / "temp2_input").write_text("125000")
    assert atg.read_sensors(paths).battery_c == 37.4
    (paths.thermal_dir / "thermal_zone0" / "temp").write_text("0")
    reading = atg.read_sensors(paths)
    assert reading.battery_c == 48.0
    assert "tz:macsmc-battery" not in reading.primary
