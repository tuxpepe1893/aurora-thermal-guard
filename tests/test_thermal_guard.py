"""Comprehensive unit tests for aurora-thermal-guard."""

from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / "aurora-thermal-guard"


def _load_module():
    spec = importlib.util.spec_from_loader(
        "aurora_thermal_guard",
        importlib.machinery.SourceFileLoader("aurora_thermal_guard", str(SCRIPT_PATH)),
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aurora_thermal_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


atg = _load_module()

# Real M4 J715 OPP tables.
M4_P_AVAIL = (
    "912000 1260000 1512000 1800000 2088000 2352000 2616000 2868000 "
    "3096000 3300000 3468000 3624000 3756000 3876000 3936000 3984000 "
    "4044000 4104000"
)
M4_E_AVAIL = "900000 1080000 1476000 1860000 2172000 2496000 2808000 2892000"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeActions:
    def __init__(self, profile: str = "balanced", ppd_profile: str | None = None) -> None:
        self.sysfs_profile = profile
        self.ppd_profile = profile if ppd_profile is None else ppd_profile
        self.set_profile_calls: list[str] = []
        self.cap_writes: list[tuple[str, int]] = []
        self.releases: list[str] = []
        self.notifications: list[tuple[str, str]] = []
        self.suspend_calls: int = 0

    def read_sysfs_profile(self):
        return self.sysfs_profile

    def read_ppd_profile(self):
        return self.ppd_profile

    def set_profile(self, ppd_profile: str) -> bool:
        self.set_profile_calls.append(ppd_profile)
        self.sysfs_profile = ppd_profile
        self.ppd_profile = ppd_profile
        return True

    def write_scaling_max_freq(self, policy, khz: int) -> bool:
        self.cap_writes.append((policy.name, khz))
        return True

    def release_scaling_max_freq(self, policy) -> bool:
        self.releases.append(policy.name)
        return True

    def notify(self, title: str, body: str) -> None:
        self.notifications.append((title, body))

    def suspend(self) -> bool:
        self.suspend_calls += 1
        return True


def _make_fake_sysfs(
    tmp_path: Path,
    *,
    model: str = "Apple MacBook Air (15-inch, M4, 2025)",
    compatible: bytes = b"apple,j715\x00apple,t8132\x00apple,arm-platform\x00",
    with_fan: bool = False,
    with_system_battery: bool = True,
    with_peripheral_battery: bool = True,
):
    dt = tmp_path / "dt"
    dt.mkdir()
    (dt / "model").write_text(model + "\x00", encoding="utf-8")
    (dt / "compatible").write_bytes(compatible)

    hwmon = tmp_path / "hwmon"
    hwmon.mkdir()
    pmp = hwmon / "hwmon1"
    pmp.mkdir()
    (pmp / "name").write_text("apple_pmp\n")
    (pmp / "temp1_input").write_text("58000\n")
    (pmp / "temp1_label").write_text("PMP aggregate die hotspot\n")
    (pmp / "temp5_label").write_text("Tp000m\n")
    # Unreadable/faulty channel represented by invalid content
    (pmp / "temp5_input").write_text("N/A\n")
    (pmp / "temp6_label").write_text("Tp001m\n")
    # temp6_input intentionally missing or implausible
    (pmp / "temp6_input").write_text("-5000\n")

    smc = hwmon / "hwmon5"
    smc.mkdir()
    (smc / "name").write_text("macsmc_hwmon\n")
    (smc / "temp1_label").write_text("Battery Hotspot\n")
    (smc / "temp1_input").write_text("37400\n")
    (smc / "temp2_label").write_text("Charge Regulator Temp\n")
    (smc / "temp2_input").write_text("41000\n")
    (smc / "temp3_label").write_text("NAND Flash Temperature\n")
    (smc / "temp3_input").write_text("42000\n")
    (smc / "temp4_label").write_text("WiFi/BT Module Temp\n")
    (smc / "temp4_input").write_text("43500\n")
    if with_fan:
        (smc / "fan0_input").write_text("2400\n")

    tz = tmp_path / "thermal"
    tz.mkdir()
    tz0 = tz / "thermal_zone0"
    tz0.mkdir()
    (tz0 / "type").write_text("macsmc-battery\n")
    (tz0 / "temp").write_text("37000\n")
    tz1 = tz / "thermal_zone1"
    tz1.mkdir()
    (tz1 / "type").write_text("macsmc_soc_die\n")
    (tz1 / "temp").write_text("54700\n")
    tz2 = tz / "thermal_zone2"
    tz2.mkdir()
    (tz2 / "type").write_text("apple-pmp-die\n")
    (tz2 / "temp").write_text("55500\n")

    cpufreq = tmp_path / "cpufreq"
    cpufreq.mkdir()
    p0 = cpufreq / "policy0"
    p0.mkdir()
    (p0 / "affected_cpus").write_text("0 7 8 9\n")
    (p0 / "cpuinfo_min_freq").write_text("912000\n")
    (p0 / "cpuinfo_max_freq").write_text("4464000\n")
    (p0 / "scaling_max_freq").write_text("4464000\n")
    (p0 / "scaling_available_frequencies").write_text(M4_P_AVAIL + "\n")

    p1 = cpufreq / "policy1"
    p1.mkdir()
    (p1 / "affected_cpus").write_text("1 2 3 4 5 6\n")
    (p1 / "cpuinfo_min_freq").write_text("900000\n")
    (p1 / "cpuinfo_max_freq").write_text("2892000\n")
    (p1 / "scaling_max_freq").write_text("2892000\n")
    (p1 / "scaling_available_frequencies").write_text(M4_E_AVAIL + "\n")

    pp = tmp_path / "platform-profile"
    pp.mkdir()
    pp0 = pp / "platform-profile-0"
    pp0.mkdir()
    (pp0 / "name").write_text("apple-clpc\n")
    (pp0 / "profile").write_text("balanced\n")
    (pp0 / "choices").write_text("low-power balanced performance\n")

    psy = tmp_path / "power_supply"
    psy.mkdir()
    if with_system_battery:
        bat = psy / "macsmc-battery"
        bat.mkdir()
        (bat / "type").write_text("Battery\n")
    if with_peripheral_battery:
        mouse = psy / "hidpp_battery_0"
        mouse.mkdir()
        (mouse / "type").write_text("Battery\n")
        (mouse / "scope").write_text("Device\n")

    return atg.SystemPaths(
        dt_model=dt / "model",
        dt_compatible=dt / "compatible",
        hwmon_dir=hwmon,
        thermal_dir=tz,
        cpufreq_dir=cpufreq,
        platform_profile_dir=pp,
        power_supply_dir=psy,
        run_user_dir=tmp_path / "run_user",
    )


def _m4_policies(tmp_path: Path):
    paths = _make_fake_sysfs(tmp_path)
    return paths, atg.discover_cpu_policies(paths)


# --- Device Detection Tests ---

def test_detect_fanless_macbook_air(tmp_path: Path):
    paths = _make_fake_sysfs(tmp_path)
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 0
    assert dev.has_system_battery is True
    assert dev.is_fanless_mac is True
    active, _ = atg.should_activate("auto", dev)
    assert active is True


def test_detect_fan_cooled_macbook_pro(tmp_path: Path):
    paths = _make_fake_sysfs(
        tmp_path,
        model="Apple MacBook Pro (14-inch, M4, 2024)",
        compatible=b"apple,j604\x00apple,t8132\x00apple,arm-platform\x00",
        with_fan=True,
    )
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 1
    assert dev.is_fanless_mac is False
    active, reason = atg.should_activate("auto", dev)
    assert active is False
    assert "fan" in reason.lower()


def test_detect_desktop_mac_with_peripheral_battery_only(tmp_path: Path):
    paths = _make_fake_sysfs(
        tmp_path,
        model="Apple Mac mini (M4, 2024)",
        compatible=b"apple,j773g\x00apple,t8132\x00apple,arm-platform\x00",
        with_fan=False,
        with_system_battery=False,
        with_peripheral_battery=True,
    )
    dev = atg.detect_device(paths)
    assert dev.has_system_battery is False
    assert dev.is_fanless_mac is False
    active, _ = atg.should_activate("auto", dev)
    assert active is False


def test_detect_non_apple_silicon_and_modes(tmp_path: Path):
    paths = _make_fake_sysfs(
        tmp_path,
        model="Generic x86 Laptop",
        compatible=b"vendor,laptop\x00",
    )
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is False
    assert dev.is_fanless_mac is False
    assert atg.should_activate("auto", dev)[0] is False
    assert atg.should_activate("always", dev)[0] is True
    assert atg.should_activate("off", dev)[0] is False


# --- OPP Snapping Tests (real M4 tables) ---

def test_m4_opp_snapping_with_boost_max_above_available(tmp_path: Path):
    _, policies = _m4_policies(tmp_path)
    p0, p1 = policies
    assert p0.is_p_core is True
    assert p1.is_p_core is False
    assert p0.max_freq == 4464000
    assert max(p0.available_freqs) == 4104000

    assert atg.snap_freq(0.75, p0) == 3300000
    assert atg.snap_freq(0.59, p0) == 2616000
    assert atg.snap_freq(0.41, p0) == 1800000
    assert atg.snap_freq(0.76, p1) == 2172000
    assert atg.snap_freq(0.52, p1) == 1476000

    cfg = atg.Config()
    assert atg.compute_target_caps(atg.TIER_NORMAL, policies, cfg) == {}
    assert atg.compute_target_caps(atg.TIER_WARM, policies, cfg) == {"policy0": 3300000}
    assert atg.compute_target_caps(atg.TIER_HOT, policies, cfg) == {
        "policy0": 2616000,
        "policy1": 2172000,
    }
    assert atg.compute_target_caps(atg.TIER_CRITICAL, policies, cfg) == {
        "policy0": 1800000,
        "policy1": 1476000,
    }
    assert atg.compute_target_caps(atg.TIER_EMERGENCY, policies, cfg) == {
        "policy0": 912000,
        "policy1": 900000,
    }


def test_single_policy_treated_as_p_core(tmp_path: Path):
    paths = _make_fake_sysfs(tmp_path)
    p1 = paths.cpufreq_dir / "policy1"
    for f in p1.iterdir():
        f.unlink()
    p1.rmdir()
    policies = atg.discover_cpu_policies(paths)
    assert len(policies) == 1
    assert policies[0].is_p_core is True


# --- Multi-sensor reading ---

def test_read_sensors_handles_faulty_pmp_channels(tmp_path: Path):
    paths = _make_fake_sysfs(tmp_path)
    reading = atg.read_sensors(paths)
    assert reading.die_c == 58.0
    assert reading.battery_c == 37.4
    assert reading.board_c == 43.5
    assert any("Tp000m" in e for e in reading.errors)
    assert any("Tp001m" in e for e in reading.errors)


# --- State Machine, Hysteresis, Hold Timers & Profile Guard ---

def test_full_escalation_jump_and_hysteresis_step_down(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Normal: never writes scaling_max_freq!
    s = guard.step(sensors=atg.SensorReading(55.0, 35.0, 42.0))
    assert s["tier"] == atg.TIER_NORMAL
    assert actions.cap_writes == []
    assert actions.set_profile_calls == []

    # Immediate jump NORMAL -> CRITICAL
    s = guard.step(sensors=atg.SensorReading(95.0, 38.0, 50.0))
    assert s["tier"] == atg.TIER_CRITICAL
    assert guard.saved_profile == "balanced"
    assert actions.sysfs_profile == "power-saver"
    assert ("policy0", 1800000) in actions.cap_writes
    assert ("policy1", 1476000) in actions.cap_writes
    assert len(actions.notifications) == 1

    # Notification is rate-limited within 60s
    clock.advance(10.0)
    guard.step(sensors=atg.SensorReading(95.0, 38.0, 50.0))
    assert len(actions.notifications) == 1

    # Cool sensors below Tier 3 release (<86/<44/<68) and verify hold timer (15s)
    cool = atg.SensorReading(50.0, 35.0, 40.0)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_CRITICAL
    clock.advance(14.9)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_CRITICAL
    clock.advance(0.2)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_HOT

    # Hold resets on step down -> needs 12s to go HOT -> WARM
    guard.step(sensors=cool)  # starts HOT hold timer
    clock.advance(11.0)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_HOT
    clock.advance(1.1)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_WARM
    # E-core cap released when stepping HOT -> WARM
    assert "policy1" in actions.releases

    # Needs 10s to go WARM -> NORMAL
    guard.step(sensors=cool)  # starts WARM hold timer
    clock.advance(9.0)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_WARM
    clock.advance(1.1)
    guard.step(sensors=cool)
    assert guard.tier == atg.TIER_NORMAL
    assert "policy0" in actions.releases
    assert actions.sysfs_profile == "balanced"
    assert guard.saved_profile is None

    # Once back in NORMAL, stops writing scaling_max_freq
    writes_before = len(actions.cap_writes)
    guard.step(sensors=cool)
    assert len(actions.cap_writes) == writes_before


def test_battery_and_board_soak_triggers(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    guard.step(sensors=atg.SensorReading(50.0, 43.2, 40.0))
    assert guard.tier == atg.TIER_WARM

    guard.step(sensors=atg.SensorReading(50.0, 40.0, 70.5))
    assert guard.tier == atg.TIER_HOT

    guard.step(sensors=atg.SensorReading(50.0, 47.0, 40.0))
    assert guard.tier == atg.TIER_CRITICAL


def test_performance_profile_demotion_never_restored(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(profile="performance")
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Demoted immediately in NORMAL
    s = guard.step(sensors=atg.SensorReading(50.0, 35.0, 40.0))
    assert actions.sysfs_profile == "balanced"
    assert s["performance_demotions"] == 1
    assert "performance" not in actions.set_profile_calls

    # Escalate to HOT while user tries setting performance again
    actions.sysfs_profile = "performance"
    actions.ppd_profile = "performance"
    s = guard.step(sensors=atg.SensorReading(90.0, 38.0, 45.0))
    assert s["tier"] == atg.TIER_HOT
    assert s["performance_demotions"] == 2
    assert guard.saved_profile == "balanced"
    assert actions.sysfs_profile == "power-saver"
    assert "performance" not in actions.set_profile_calls


def test_reasserts_caps_against_aurora_power_budget(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    guard.step(sensors=atg.SensorReading(84.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_WARM
    assert actions.cap_writes == [("policy0", 3300000)]

    # Next tick re-asserts cap even if another daemon raised scaling_max_freq.
    clock.advance(0.5)
    guard.step(sensors=atg.SensorReading(83.0, 35.0, 40.0))
    assert actions.cap_writes == [("policy0", 3300000), ("policy0", 3300000)]


def test_smc_sleep_watcher_and_emergency_suspend_grace(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    watcher = atg.JournalWatcher(clock=clock)

    assert watcher.record_line("normal kernel message", cooldown_s=20.0) is False
    assert watcher.record_line("apple-smc: SMC Thermal pressure initiated Sleep", cooldown_s=20.0) is True

    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )
    guard.journal_watcher = watcher

    s = guard.step(sensors=atg.SensorReading(70.0, 38.0, 50.0))
    assert s["tier"] == atg.TIER_EMERGENCY
    assert s["smc_event_count"] == 1
    assert actions.suspend_calls == 0

    # Second event 10s later -> still inside 15s grace
    clock.advance(10.0)
    assert watcher.record_line("systemctl: sleep OS (1)", cooldown_s=20.0) is True
    guard.step(sensors=atg.SensorReading(70.0, 38.0, 50.0))
    assert actions.suspend_calls == 0

    # Persistent SMC sleep event past 15s grace triggers clean suspend
    clock.advance(6.0)
    s = guard.step(sensors=atg.SensorReading(70.0, 38.0, 50.0))
    assert actions.suspend_calls == 1
    assert s["suspend_triggered"] is True


def test_sustained_emergency_die_triggers_suspend(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    guard.step(sensors=atg.SensorReading(109.0, 38.0, 50.0))
    assert guard.tier == atg.TIER_EMERGENCY
    assert actions.suspend_calls == 0

    clock.advance(9.0)
    guard.step(sensors=atg.SensorReading(109.0, 38.0, 50.0))
    assert actions.suspend_calls == 0

    clock.advance(1.5)
    guard.step(sensors=atg.SensorReading(109.0, 38.0, 50.0))
    assert actions.suspend_calls == 1


def test_shutdown_and_einval_cap_release_fallback(tmp_path: Path, monkeypatch):
    paths, policies = _m4_policies(tmp_path)
    p0 = policies[0]
    smax = p0.path / "scaling_max_freq"

    written: list[str] = []
    orig_write = Path.write_text

    def fake_write(self: Path, data: str, *args, **kwargs):
        if self == smax:
            written.append(data.strip())
            if data.strip() == str(atg.MAX_FREQ_RELEASE_KHZ):
                raise OSError(errno.EINVAL, "Invalid argument")
        return orig_write(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fake_write)
    sa = atg.SystemActions(paths, dry_run=False)
    assert sa.release_scaling_max_freq(p0) is True
    assert written == [str(atg.MAX_FREQ_RELEASE_KHZ), str(p0.max_freq)]

    # Verify ThermalGuard.cleanup releases active caps & restores balanced profile
    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )
    guard.step(sensors=atg.SensorReading(90.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_HOT
    guard.cleanup()
    assert set(actions.releases) == {"policy0", "policy1"}
    assert actions.sysfs_profile == "balanced"


# --- Config & CLI Tests ---

def test_config_parser_and_validation(tmp_path: Path):
    # Repo default config parses cleanly
    cfg = atg.load_config(PROJECT_ROOT / "thermal-guard.conf")
    assert cfg.mode == "auto"

    custom = tmp_path / "custom.conf"
    custom.write_text(
        "[general]\n"
        "mode = always # inline comment\n"
        "tier1_die_c = 80\n"
        "tier1_release_die_c = 74\n"
        "emergency_suspend = false\n",
        encoding="utf-8",
    )
    cfg2 = atg.load_config(custom)
    assert cfg2.mode == "always"
    assert cfg2.tier1_die_c == 80.0
    assert cfg2.emergency_suspend is False

    bad = tmp_path / "bad.conf"
    bad.write_text("unknown_key = 123\n", encoding="utf-8")
    with pytest.raises(atg.ConfigError):
        atg.load_config(bad)

    bad_order = tmp_path / "bad_order.conf"
    bad_order.write_text("tier1_release_die_c = 90\n", encoding="utf-8")
    with pytest.raises(atg.ConfigError):
        atg.load_config(bad_order)


def test_atomic_status_and_cli_flags(tmp_path: Path, capsys):
    status_file = tmp_path / "run" / "status.json"
    assert atg.write_status_atomic(status_file, {"tier": 0, "ok": True}) is True
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["ok"] is True

    cfg_file = tmp_path / "tg.conf"
    cfg_file.write_text(f"status_file = {status_file}\n", encoding="utf-8")

    assert atg.main(["--config", str(cfg_file), "--check-config"]) == 0
    assert "Configuration OK" in capsys.readouterr().out

    assert atg.main(["--config", str(cfg_file), "--status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    missing_cfg = tmp_path / "missing_status.conf"
    missing_cfg.write_text(f"status_file = {tmp_path / 'nope.json'}\n", encoding="utf-8")
    assert atg.main(["--config", str(missing_cfg), "--status"]) == 1
    assert "not found" in capsys.readouterr().err.lower()

    assert atg.main(["--once", "--dry-run"]) == 0
    once_out = json.loads(capsys.readouterr().out)
    assert once_out["version"] == atg.VERSION
    assert "sensors" in once_out
