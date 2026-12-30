"""Comprehensive unit tests for aurora-thermal-guard."""

from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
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
    def __init__(
        self,
        profile: str = "balanced",
        ppd_profile: str | None = None,
        *,
        fail_set_profile: bool = False,
        fail_hold_profile: bool = False,
        fail_cap_write: bool = False,
    ) -> None:
        self.underlying_profile = profile
        self.sysfs_profile = profile
        self.ppd_profile = profile if ppd_profile is None else ppd_profile
        self.fail_set_profile = fail_set_profile
        self.fail_hold_profile = fail_hold_profile
        self.fail_cap_write = fail_cap_write
        self.set_profile_calls: list[str] = []
        self.hold_calls: list[str] = []
        self.release_hold_calls: int = 0
        self.holding: bool = False
        self.cap_writes: list[tuple[str, int]] = []
        self.cap_reads: list[str] = []
        self.current_caps: dict[str, int] = {}
        self.releases: list[str] = []
        self.notifications: list[tuple[str, str]] = []
        self.suspend_calls: int = 0

    def read_sysfs_profile(self):
        return self.sysfs_profile

    def read_ppd_profile(self):
        return self.ppd_profile

    def set_profile(self, ppd_profile: str) -> bool:
        self.set_profile_calls.append(ppd_profile)
        if self.fail_set_profile:
            return False
        self.underlying_profile = ppd_profile
        self.sysfs_profile = ppd_profile
        self.ppd_profile = ppd_profile
        return True

    def is_holding_profile(self) -> bool:
        return self.holding

    def hold_profile(
        self,
        ppd_profile: str,
        reason: str = "aurora-thermal-guard: thermal throttling",
    ) -> bool:
        if ppd_profile != "power-saver":
            raise ValueError(f"Refusing to hold disallowed profile: {ppd_profile!r}")
        self.hold_calls.append(ppd_profile)
        if self.fail_hold_profile:
            return False
        self.holding = True
        self.sysfs_profile = ppd_profile
        self.ppd_profile = ppd_profile
        return True

    def release_profile_hold(self) -> bool:
        self.release_hold_calls += 1
        if self.holding:
            self.holding = False
            self.sysfs_profile = self.underlying_profile
            self.ppd_profile = self.underlying_profile
        return True

    def read_scaling_max_freq(self, policy):
        self.cap_reads.append(policy.name)
        return self.current_caps.get(policy.name, policy.max_freq)

    def write_scaling_max_freq(self, policy, khz: int) -> bool:
        self.cap_writes.append((policy.name, khz))
        if self.fail_cap_write:
            return False
        self.current_caps[policy.name] = khz
        return True

    def release_scaling_max_freq(self, policy) -> bool:
        self.releases.append(policy.name)
        self.current_caps[policy.name] = policy.max_freq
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

@pytest.mark.parametrize(
    "compat,soc,model",
    [
        ("apple,j313", "apple,t8103", "Apple MacBook Air (M1, 2020)"),
        ("apple,j413", "apple,t8112", "Apple MacBook Air (13-inch, M2, 2022)"),
        ("apple,j415", "apple,t8112", "Apple MacBook Air (15-inch, M2, 2023)"),
        ("apple,j613", "apple,t8122", "Apple MacBook Air (13-inch, M3, 2024)"),
        ("apple,j615", "apple,t8122", "Apple MacBook Air (15-inch, M3, 2024)"),
        ("apple,j700", "apple,t8140", "Apple MacBook Neo (A18 Pro, 2026)"),
        ("apple,j713", "apple,t8132", "Apple MacBook Air (13-inch, M4, 2025)"),
        ("apple,j715", "apple,t8132", "Apple MacBook Air (15-inch, M4, 2025)"),
        ("apple,j813", "apple,t8142", "Apple MacBook Air (13-inch, M5, 2026)"),
        ("apple,j815", "apple,t8142", "Apple MacBook Air (15-inch, M5, 2026)"),
    ],
)
def test_detect_all_fanless_apple_compatibles(
    tmp_path: Path, compat: str, soc: str, model: str
):
    assert compat in atg.FANLESS_APPLE_COMPATIBLES
    raw = f"{compat}\x00{soc}\x00apple,arm-platform\x00".encode("utf-8")
    paths = _make_fake_sysfs(
        tmp_path,
        model=model,
        compatible=raw,
        with_fan=False,
        with_system_battery=False,
    )
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 0
    assert dev.is_fanless_mac is True
    active, reason = atg.should_activate("auto", dev)
    assert active is True
    assert compat in reason


def test_fanless_allowlist_matches_tested_set():
    expected = {
        "apple,j313",
        "apple,j413",
        "apple,j415",
        "apple,j613",
        "apple,j615",
        "apple,j700",
        "apple,j713",
        "apple,j715",
        "apple,j813",
        "apple,j815",
    }
    assert atg.FANLESS_APPLE_COMPATIBLES == expected


def test_detect_fanless_macbook_air(tmp_path: Path):
    paths = _make_fake_sysfs(tmp_path)
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 0
    assert dev.has_system_battery is True
    assert dev.is_fanless_mac is True
    active, _ = atg.should_activate("auto", dev)
    assert active is True


def test_detect_fanless_air_with_simulated_fan_stays_inactive(tmp_path: Path):
    paths = _make_fake_sysfs(
        tmp_path,
        model="Apple MacBook Air (15-inch, M4, 2025)",
        compatible=b"apple,j715\x00apple,t8132\x00apple,arm-platform\x00",
        with_fan=True,
        with_system_battery=True,
    )
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 1
    assert dev.is_fanless_mac is False
    active, reason = atg.should_activate("auto", dev)
    assert active is False
    assert "fan" in reason.lower()


@pytest.mark.parametrize(
    "compat,soc,model",
    [
        ("apple,j293", "apple,t8103", "Apple MacBook Pro (13-inch, M1, 2020)"),
        ("apple,j314s", "apple,t6000", "Apple MacBook Pro (14-inch, M1 Pro, 2021)"),
        ("apple,j316c", "apple,t6001", "Apple MacBook Pro (16-inch, M1 Max, 2021)"),
        ("apple,j414s", "apple,t6020", "Apple MacBook Pro (14-inch, M2 Pro, 2023)"),
        ("apple,j493", "apple,t8112", "Apple MacBook Pro (13-inch, M2, 2022)"),
        ("apple,j504", "apple,t8122", "Apple MacBook Pro (14-inch, M3, 2023)"),
        ("apple,j604", "apple,t8132", "Apple MacBook Pro (14-inch, M4, 2024)"),
        ("apple,j614s", "apple,t6040", "Apple MacBook Pro (14-inch, M4 Pro)"),
        ("apple,j704", "apple,t8142", "Apple MacBook Pro (14-inch, M5, 2025)"),
        ("apple,j804", "apple,t8152", "Apple MacBook Pro (14-inch, M6)"),
    ],
)
def test_detect_macbook_pro_without_fan_sensors_stays_inactive(
    tmp_path: Path, compat: str, soc: str, model: str
):
    """Fan-cooled MacBook Pros must stay inactive even before macsmc-hwmon probes."""
    raw = f"{compat}\x00{soc}\x00apple,arm-platform\x00".encode("utf-8")
    paths = _make_fake_sysfs(
        tmp_path,
        model=model,
        compatible=raw,
        with_fan=False,
        with_system_battery=True,
    )
    dev = atg.detect_device(paths)
    assert dev.is_apple_silicon is True
    assert dev.fan_count == 0
    assert dev.has_system_battery is True
    assert dev.is_fanless_mac is False
    active, reason = atg.should_activate("auto", dev)
    assert active is False
    assert "allowlist" in reason.lower()


def test_detect_model_string_alone_cannot_bypass_allowlist(tmp_path: Path):
    """Model substring or T2 MacBook Air compatible must not activate auto mode."""
    paths = _make_fake_sysfs(
        tmp_path,
        model="Apple T2 MacBookAir9,1 (j230k) MacBook Air",
        compatible=b"apple,j230k\x00apple,t8012\x00apple,arm-platform\x00",
        with_fan=False,
        with_system_battery=True,
    )
    dev = atg.detect_device(paths)
    assert dev.is_fanless_mac is False
    assert atg.should_activate("auto", dev)[0] is False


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

    # Even a matching board compatible without apple,arm-platform stays inactive.
    no_platform_dir = tmp_path / "no_platform"
    no_platform_dir.mkdir()
    non_platform = _make_fake_sysfs(
        no_platform_dir,
        model="Spoofed Air",
        compatible=b"apple,j715\x00",
        with_fan=False,
        with_system_battery=True,
    )
    dev_np = atg.detect_device(non_platform)
    assert dev_np.is_apple_silicon is False
    assert dev_np.is_fanless_mac is False
    assert atg.should_activate("auto", dev_np)[0] is False


def test_shipped_preset_priority_and_default_config(capsys):
    preset = PROJECT_ROOT / "80-aurora-thermal-guard.preset"
    assert preset.is_file()
    assert not (PROJECT_ROOT / "90-aurora-thermal-guard.preset").exists()
    assert preset.name < "90-default.preset"
    assert preset.read_text(encoding="utf-8").strip() == "enable aurora-thermal-guard.service"

    default_conf = PROJECT_ROOT / "thermal-guard.conf"
    assert atg.main(["--config", str(default_conf), "--check-config"]) == 0
    assert "Configuration OK" in capsys.readouterr().out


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
    cfg = atg.Config(power_budget_status_file="")
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Normal: never writes scaling_max_freq!
    s = guard.step(sensors=atg.SensorReading(55.0, 35.0, 42.0), cpu_busy_pct=20.0)
    assert s["tier"] == atg.TIER_NORMAL
    assert actions.cap_writes == []
    assert actions.set_profile_calls == []
    assert actions.hold_calls == []

    # Immediate jump NORMAL -> CRITICAL (bypasses entry debounce)
    s = guard.step(sensors=atg.SensorReading(103.0, 38.0, 50.0), cpu_busy_pct=90.0)
    assert s["tier"] == atg.TIER_CRITICAL
    assert guard.saved_profile is None  # HoldProfile mode never uses saved_profile
    assert actions.holding is True
    assert s["profile_hold_active"] is True
    assert actions.sysfs_profile == "power-saver"
    assert actions.set_profile_calls == []
    assert ("policy0", 1800000) in actions.cap_writes
    assert ("policy1", 1476000) in actions.cap_writes
    assert len(actions.notifications) == 1

    # Notification is rate-limited within 60s
    clock.advance(10.0)
    guard.step(sensors=atg.SensorReading(103.0, 38.0, 50.0), cpu_busy_pct=90.0)
    assert len(actions.notifications) == 1

    # Cool sensors below Tier 3 release (<94/<44/<68) and verify hold timer (15s)
    cool = atg.SensorReading(50.0, 35.0, 40.0)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_CRITICAL
    clock.advance(14.9)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_CRITICAL
    clock.advance(0.2)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_HOT

    # Hold resets on step down -> needs 12s to go HOT -> WARM
    guard.step(sensors=cool, cpu_busy_pct=20.0)  # starts HOT hold timer
    clock.advance(11.0)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_HOT
    clock.advance(1.1)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_WARM
    # E-core cap released when stepping HOT -> WARM; power-saver restore cooldown starts (15s)
    assert "policy1" in actions.releases
    assert actions.holding is True

    # Needs 10s to go WARM -> NORMAL
    guard.step(sensors=cool, cpu_busy_pct=20.0)  # starts WARM hold timer
    clock.advance(9.0)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_WARM
    clock.advance(1.1)
    s = guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert guard.tier == atg.TIER_NORMAL
    assert "policy0" in actions.releases
    # power-saver hold remains latched for the remaining ~4.9s of the 15s cooldown
    assert actions.holding is True
    assert s["profile_restore_pending"] is True

    clock.advance(4.8)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert actions.holding is True

    clock.advance(0.2)
    s = guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert actions.holding is False
    assert s["profile_hold_active"] is False
    assert s["profile_restore_pending"] is False
    # Releasing hold restored underlying balanced without calling set_profile('balanced')
    assert actions.sysfs_profile == "balanced"
    assert actions.set_profile_calls == []

    # Once back in NORMAL, stops writing scaling_max_freq
    writes_before = len(actions.cap_writes)
    guard.step(sensors=cool, cpu_busy_pct=20.0)
    assert len(actions.cap_writes) == writes_before


def test_battery_and_board_soak_triggers(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        atg.Config(tier1_enter_debounce_s=0.0, tier2_enter_debounce_s=0.0),
        paths=paths,
        actions=actions,
        clock=clock,
        policies=policies,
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
        atg.Config(tier2_enter_debounce_s=0.0),
        paths=paths,
        actions=actions,
        clock=clock,
        policies=policies,
    )

    # Demoted immediately in NORMAL
    s = guard.step(sensors=atg.SensorReading(50.0, 35.0, 40.0))
    assert actions.sysfs_profile == "balanced"
    assert s["performance_demotions"] == 1
    assert "performance" not in actions.set_profile_calls

    # Escalate to CRITICAL while user tries setting performance again: demote FIRST, then hold
    actions.sysfs_profile = "performance"
    actions.ppd_profile = "performance"
    actions.underlying_profile = "performance"
    s = guard.step(sensors=atg.SensorReading(103.0, 38.0, 45.0))
    assert s["tier"] == atg.TIER_CRITICAL
    assert s["performance_demotions"] == 2
    assert actions.set_profile_calls == ["balanced", "balanced"]
    assert actions.holding is True
    assert actions.underlying_profile == "balanced"
    assert actions.sysfs_profile == "power-saver"
    assert "performance" not in actions.set_profile_calls


def test_edge_triggered_cap_writes_and_readback_verification(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    cfg = atg.Config(
        tier1_enter_debounce_s=0.0,
        tier2_enter_debounce_s=0.0,
        cap_verify_interval_s=5.0,
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Enter WARM: writes policy0 once.
    guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_WARM
    assert actions.cap_writes == [("policy0", 3300000)]
    # Verify ownership once before writing. Steady polling stays edge triggered.
    assert actions.cap_reads == ["policy0"]
    actions.cap_reads.clear()

    # 20 steady ticks over 4.0s (< cap_verify_interval_s): zero extra writes or reads.
    for _ in range(20):
        clock.advance(0.2)
        guard.step(sensors=atg.SensorReading(94.5, 35.0, 40.0))
    assert actions.cap_writes == [("policy0", 3300000)]
    assert actions.cap_reads == []

    # Lower cap set by kernel or aurora-power-budget: read-back at 5.0s does NOT lift it.
    actions.current_caps["policy0"] = 2500000
    clock.advance(1.1)
    guard.step(sensors=atg.SensorReading(94.5, 35.0, 40.0))
    assert actions.cap_reads == ["policy0"]
    assert actions.cap_writes == [("policy0", 3300000)]

    # Equal cap: still no write.
    actions.current_caps["policy0"] = 3300000
    clock.advance(5.0)
    guard.step(sensors=atg.SensorReading(94.5, 35.0, 40.0))
    assert actions.cap_reads == ["policy0", "policy0"]
    assert actions.cap_writes == [("policy0", 3300000)]

    # Upward drift (cur > target): re-writes after cap_verify_interval_s!
    actions.current_caps["policy0"] = 4464000
    clock.advance(5.0)
    s = guard.step(sensors=atg.SensorReading(94.5, 35.0, 40.0))
    assert actions.cap_reads == ["policy0", "policy0", "policy0"]
    assert actions.cap_writes == [("policy0", 3300000), ("policy0", 3300000)]
    assert s["sysfs_writes"] == 2

    # Same zero-redundancy behavior in HOT.
    guard.step(sensors=atg.SensorReading(99.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_HOT
    writes_after_hot = len(actions.cap_writes)
    for _ in range(20):
        clock.advance(0.2)
        guard.step(sensors=atg.SensorReading(99.0, 35.0, 40.0))
    assert len(actions.cap_writes) == writes_after_hot


def test_cap_write_failure_does_not_record_active_cap(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(fail_cap_write=True)
    guard = atg.ThermalGuard(
        atg.Config(tier1_enter_debounce_s=0.0),
        paths=paths,
        actions=actions,
        clock=clock,
        policies=policies,
    )

    s = guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_WARM
    assert guard.active_caps == {}
    assert s["active_caps_khz"] == {}
    assert s["sysfs_writes"] == 0

    # Once write succeeds, cap is recorded and counter incremented.
    actions.fail_cap_write = False
    clock.advance(0.5)
    s = guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.active_caps == {"policy0": 3300000}
    assert s["sysfs_writes"] == 1


def test_set_profile_never_writes_apple_clpc_directly(tmp_path: Path, monkeypatch):
    paths = _make_fake_sysfs(tmp_path)
    prof_file = paths.platform_profile_dir / "platform-profile-0" / "profile"
    assert prof_file.read_text(encoding="utf-8").strip() == "balanced"

    # Case 1: powerprofilesctl missing
    sa = atg.SystemActions(paths, dry_run=False)
    sa._ppd_bin = None
    assert sa.set_profile("power-saver") is False
    assert prof_file.read_text(encoding="utf-8").strip() == "balanced"

    # Case 2: powerprofilesctl fails with non-zero rc
    sa._ppd_bin = "/usr/bin/powerprofilesctl"

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, "", "dbus error")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert sa.set_profile("power-saver") is False
    assert prof_file.read_text(encoding="utf-8").strip() == "balanced"


def test_set_mode_failure_retry_cooldown_and_manual_override_safety(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(profile="balanced", fail_set_profile=True)
    cfg = atg.Config(
        profile_method="set",
        tier2_enter_debounce_s=0.0,
        profile_retry_cooldown_s=5.0,
        profile_restore_cooldown_s=0.0,
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # First attempt fails: saved_profile stays None!
    guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=80.0)
    assert guard.tier == atg.TIER_CRITICAL
    assert guard.saved_profile is None
    assert actions.set_profile_calls == ["power-saver"]

    # Within retry cooldown (5s): no retry spam.
    clock.advance(4.0)
    guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=80.0)
    assert actions.set_profile_calls == ["power-saver"]

    # After cooldown expires and succeeds: saved_profile becomes "balanced".
    actions.fail_set_profile = False
    clock.advance(1.5)
    guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=80.0)
    assert actions.set_profile_calls == ["power-saver", "power-saver"]
    assert guard.saved_profile == "balanced"
    assert actions.sysfs_profile == "power-saver"

    # Step down CRITICAL -> HOT, then user manually switches back to balanced -> clears saved_profile!
    cool = atg.SensorReading(50.0, 35.0, 40.0)
    guard.step(sensors=cool, cpu_busy_pct=10.0)
    clock.advance(15.5)
    guard.step(sensors=cool, cpu_busy_pct=10.0)
    assert guard.tier == atg.TIER_HOT
    assert guard.saved_profile == "balanced"

    actions.sysfs_profile = "balanced"
    actions.ppd_profile = "balanced"
    actions.underlying_profile = "balanced"
    guard.step(
        sensors=cool,
        force_ppd=True,
        cpu_busy_pct=10.0,
    )
    assert guard.saved_profile is None
    # Cleanup must NOT call set_profile('balanced') because saved_profile was cleared.
    calls_before_cleanup = len(actions.set_profile_calls)
    guard.cleanup()
    assert len(actions.set_profile_calls) == calls_before_cleanup


def test_hold_profile_stale_reacquire_battery_preservation_and_perf_guard(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    cfg = atg.Config(
        profile_method="hold",
        tier2_enter_debounce_s=0.0,
        profile_retry_cooldown_s=5.0,
        profile_restore_cooldown_s=10.0,
        power_budget_status_file="",
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Acquire hold on CRITICAL.
    s = guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=80.0)
    assert actions.hold_calls == ["power-saver"]
    assert actions.holding is True
    assert s["profile_hold_active"] is True

    # Simulate battery-profile.py calling `powerprofilesctl set balanced` externally
    # (PPD releases hold silently while launch proc stays alive -> stale hold).
    actions.sysfs_profile = "balanced"
    actions.ppd_profile = "balanced"
    actions.underlying_profile = "balanced"
    guard.step(
        sensors=atg.SensorReading(103.0, 35.0, 40.0),
        force_ppd=True,
        cpu_busy_pct=80.0,
    )
    assert actions.release_hold_calls == 1
    assert actions.hold_calls == ["power-saver", "power-saver"]
    assert actions.holding is True
    assert actions.sysfs_profile == "power-saver"

    # Simulate battery unplug changing underlying profile to power-saver before release.
    actions.underlying_profile = "power-saver"
    cool = atg.SensorReading(50.0, 35.0, 40.0)
    guard.step(sensors=cool, cpu_busy_pct=10.0)  # start CRITICAL hold
    clock.advance(15.5)
    guard.step(sensors=cool, cpu_busy_pct=10.0)  # CRITICAL -> HOT
    assert guard.tier == atg.TIER_HOT
    assert actions.holding is True

    guard.step(sensors=cool, cpu_busy_pct=10.0)  # start HOT hold
    clock.advance(12.5)
    guard.step(sensors=cool, cpu_busy_pct=10.0)  # HOT -> WARM (starts 10s restore cooldown)
    assert guard.tier == atg.TIER_WARM
    assert actions.holding is True

    guard.step(sensors=cool, cpu_busy_pct=10.0)  # start WARM hold
    clock.advance(10.5)
    guard.step(sensors=cool, cpu_busy_pct=10.0)  # WARM -> NORMAL & cooldown elapsed -> release
    assert guard.tier == atg.TIER_NORMAL
    assert actions.holding is False
    assert actions.set_profile_calls == []  # NEVER calls set balanced!
    assert actions.sysfs_profile == "power-saver"  # preserves battery power-saver!

    # If performance demotion fails, do NOT hold power-saver on top of performance.
    actions.sysfs_profile = "performance"
    actions.ppd_profile = "performance"
    actions.underlying_profile = "performance"
    actions.fail_set_profile = True
    holds_before = len(actions.hold_calls)
    guard.step(
        sensors=atg.SensorReading(103.0, 35.0, 40.0),
        force_ppd=True,
        cpu_busy_pct=80.0,
    )
    assert len(actions.hold_calls) == holds_before


def test_system_actions_hold_and_release_subprocess(tmp_path: Path, monkeypatch):
    paths = _make_fake_sysfs(tmp_path)
    sa = atg.SystemActions(paths, dry_run=False)
    sa._ppd_bin = "/usr/bin/powerprofilesctl"

    class FakeProc:
        def __init__(self):
            self.pid = 424242
            self.returncode = None
            self.stderr = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

    spawned_cmds: list[list[str]] = []
    killed: list[tuple[int, int]] = []
    fake_proc = FakeProc()

    def fake_popen(cmd, **kwargs):
        spawned_cmds.append(list(cmd))
        return fake_proc

    def fake_killpg(pid, sig):
        killed.append((pid, sig))
        fake_proc.returncode = -sig

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(atg.time, "sleep", lambda _s: None)

    assert sa.hold_profile("power-saver") is True
    assert sa.is_holding_profile() is True
    assert spawned_cmds[0][:3] == ["/usr/bin/powerprofilesctl", "launch", "-p"]
    assert "power-saver" in spawned_cmds[0]
    assert "aurora-thermal-guard" in spawned_cmds[0]
    assert spawned_cmds[0][-1] == "infinity"

    assert sa.release_profile_hold() is True
    assert sa.is_holding_profile() is False
    assert len(killed) == 1
    assert killed[0][0] == 424242


def test_cooperative_release_with_power_budget(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    pb_file = tmp_path / "pb_status.json"
    cfg = atg.Config(
        tier1_enter_debounce_s=0.0,
        tier2_enter_debounce_s=0.0,
        power_budget_status_file=str(pb_file),
    )
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Both capping=True caps_khz and gpu_headroom capping -> picks min per policy.
    pb_file.write_text(
        json.dumps({
            "capping": True,
            "caps_khz": {"policy0": 3624000, "policy1": 2496000},
            "gpu_headroom": {
                "state": "capping",
                "caps_khz": {"policy0": 3468000, "policy1": 2808000},
            },
        }),
        encoding="utf-8",
    )
    guard.step(sensors=atg.SensorReading(99.0, 35.0, 40.0), cpu_busy_pct=80.0)
    assert guard.tier == atg.TIER_HOT
    actions.cap_writes.clear()
    actions.releases.clear()

    guard.cleanup()
    assert ("policy0", 3468000) in actions.cap_writes
    assert ("policy1", 2496000) in actions.cap_writes
    assert actions.releases == []

    # A malformed budget must not lift the known lower ceiling from the first run.
    pb_file.write_text("{not valid json", encoding="utf-8")
    inherited = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )
    inherited.step(sensors=atg.SensorReading(95.0, 35.0, 40.0), cpu_busy_pct=20.0)
    assert actions.current_caps["policy0"] == 3300000
    inherited.cleanup()
    assert actions.current_caps["policy0"] == 3468000
    assert actions.releases == []

    # With no external cap, missing / malformed JSON retains the original fallback.
    actions.current_caps.clear()
    guard2 = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )
    actions.cap_writes.clear()
    actions.releases.clear()
    guard2.step(sensors=atg.SensorReading(95.0, 35.0, 40.0), cpu_busy_pct=20.0)
    guard2.cleanup()
    assert actions.releases == ["policy0"]

    pb_file.unlink()
    guard3 = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )
    actions.releases.clear()
    guard3.step(sensors=atg.SensorReading(95.0, 35.0, 40.0), cpu_busy_pct=20.0)
    guard3.cleanup()
    assert actions.releases == ["policy0"]


def test_entry_debounce_and_direct_hot_or_critical_bypass(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions()
    guard = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions, clock=clock, policies=policies
    )

    # 1-tick 95C spike is ignored.
    guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_NORMAL
    clock.advance(0.5)
    guard.step(sensors=atg.SensorReading(70.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_NORMAL

    # Sustained 95C for 5.0s enters WARM.
    clock.advance(0.5)
    guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_NORMAL
    clock.advance(4.9)
    guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_NORMAL
    clock.advance(0.1)
    guard.step(sensors=atg.SensorReading(95.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_WARM

    # Reset via new guard: 99C for 2.0s enters HOT directly before WARM's 5.0s expires.
    clock2 = FakeClock()
    actions2 = FakeActions()
    guard2 = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions2, clock=clock2, policies=policies
    )
    guard2.step(sensors=atg.SensorReading(99.0, 35.0, 40.0))
    assert guard2.tier == atg.TIER_NORMAL
    clock2.advance(1.9)
    guard2.step(sensors=atg.SensorReading(99.0, 35.0, 40.0))
    assert guard2.tier == atg.TIER_NORMAL
    clock2.advance(0.1)
    guard2.step(sensors=atg.SensorReading(99.0, 35.0, 40.0))
    assert guard2.tier == atg.TIER_HOT

    # CRITICAL bypasses debounce immediately.
    clock3 = FakeClock()
    actions3 = FakeActions()
    guard3 = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions3, clock=clock3, policies=policies
    )
    guard3.step(sensors=atg.SensorReading(103.0, 35.0, 40.0))
    assert guard3.tier == atg.TIER_CRITICAL

    # SMC event bypasses debounce immediately -> EMERGENCY.
    clock4 = FakeClock()
    actions4 = FakeActions()
    guard4 = atg.ThermalGuard(
        atg.Config(), paths=paths, actions=actions4, clock=clock4, policies=policies
    )
    guard4.record_smc_event()
    guard4.step(sensors=atg.SensorReading(60.0, 35.0, 40.0))
    assert guard4.tier == atg.TIER_EMERGENCY


def test_boot_minus_2_rebound_scenario(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    cfg = atg.Config(power_budget_status_file="")
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Escalate to CRITICAL (immediate): acquires power-saver hold.
    guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0), cpu_busy_pct=95.0)
    assert guard.tier == atg.TIER_CRITICAL
    assert actions.holding is True

    # Cool down to 66.5C while CPU is still saturated at 95%:
    # CRITICAL -> HOT -> WARM, then WARM keeps P-core cap while busy,
    # BUT power-saver hold releases after profile_restore_cooldown_s (15s)
    # so sustained workloads are not trapped at apple-clpc's 5 W low-power floor!
    cool = atg.SensorReading(66.5, 36.0, 45.0)
    guard.step(sensors=cool, cpu_busy_pct=95.0)  # start CRITICAL hold
    clock.advance(15.5)
    guard.step(sensors=cool, cpu_busy_pct=95.0)  # CRITICAL -> HOT
    assert guard.tier == atg.TIER_HOT
    assert actions.holding is True

    guard.step(sensors=cool, cpu_busy_pct=95.0)  # start HOT hold
    clock.advance(12.5)
    guard.step(sensors=cool, cpu_busy_pct=95.0)  # HOT -> WARM (starts 15s profile cooldown)
    assert guard.tier == atg.TIER_WARM
    assert actions.holding is True

    guard.step(sensors=cool, cpu_busy_pct=95.0)  # start WARM hold
    clock.advance(12.0)
    guard.step(sensors=cool, cpu_busy_pct=95.0)  # still busy & <15s cooldown -> WARM + hold
    assert guard.tier == atg.TIER_WARM
    assert actions.holding is True
    assert "policy0" in guard.active_caps

    clock.advance(3.5)
    guard.step(sensors=cool, cpu_busy_pct=95.0)  # >=15s in WARM -> hold released, P-cap stays!
    assert guard.tier == atg.TIER_WARM
    assert actions.holding is False
    assert "policy0" in guard.active_caps

    # Dropping load to 15.0% releases WARM caps cleanly.
    s = guard.step(sensors=cool, cpu_busy_pct=15.0)
    assert guard.tier == atg.TIER_NORMAL
    assert guard.active_caps == {}
    assert actions.holding is False

    # Rebound spike within rebound_bypass_s (15s) re-enters WARM immediately (0s debounce).
    clock.advance(5.0)
    s = guard.step(sensors=atg.SensorReading(95.0, 36.0, 45.0), cpu_busy_pct=90.0)
    assert guard.tier == atg.TIER_WARM
    assert s["profile_restore_pending"] is False


def test_status_throttling_telemetry_and_cpu_busy_sampler(tmp_path: Path):
    paths, policies = _m4_policies(tmp_path)
    proc_stat = tmp_path / "proc_stat"
    proc_stat.write_text("cpu  100 0 100 800 0 0 0 0 0 0\n", encoding="utf-8")
    paths.proc_stat = proc_stat

    status_file = tmp_path / "run" / "status.json"
    clock = FakeClock()
    actions = FakeActions()
    cfg = atg.Config(
        status_file=str(status_file),
        status_write_interval_s=5.0,
        poll_interval_normal_s=1.0,
        enable_journal_watcher=False,
        power_budget_status_file="",
        mode="always",
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # First sample seeds baseline -> None; second sample computes busy %.
    s1 = guard.step(sensors=atg.SensorReading(50.0, 35.0, 40.0))
    assert s1["cpu_busy_pct"] is None
    proc_stat.write_text("cpu  160 0 120 820 0 0 0 0 0 0\n", encoding="utf-8")
    # delta: user+60, sys+20, idle+20 -> total=100, busy=80.0%
    s2 = guard.step(sensors=atg.SensorReading(50.0, 35.0, 40.0))
    assert s2["cpu_busy_pct"] == 80.0

    # Verify throttling in run(): 4 steady ticks inside 5s write only initial + shutdown.
    stop_event = threading.Event()
    ticks = 0
    orig_step = guard.step

    def counting_step(*args, **kwargs):
        nonlocal ticks
        ticks += 1
        clock.advance(1.0)
        res = orig_step(sensors=atg.SensorReading(50.0, 35.0, 40.0), cpu_busy_pct=20.0)
        if ticks >= 4:
            stop_event.set()
        return res

    guard.step = counting_step  # type: ignore[method-assign]
    guard.run(stop_event)
    final_status = json.loads(status_file.read_text(encoding="utf-8"))
    assert ticks == 4
    # 1st tick + final shutdown write = 2 (middle 3 ticks throttled!)
    assert final_status["status_writes"] == 2
    assert "sysfs_writes" in final_status
    assert "profile_writes" in final_status
    assert "cpu_busy_pct" in final_status
    assert "profile_method" in final_status
    assert "profile_hold_active" in final_status
    assert "profile_restore_pending" in final_status
    assert "last_tier_transition_ts" in final_status


def test_enodata_channel_caching(tmp_path: Path, monkeypatch):
    paths = _make_fake_sysfs(tmp_path)
    pmp_dead = paths.hwmon_dir / "hwmon1" / "temp5_input"
    orig_read_text = Path.read_text
    dead_reads = 0

    def fake_read_text(self: Path, *args, **kwargs):
        nonlocal dead_reads
        if self == pmp_dead:
            dead_reads += 1
            raise OSError(errno.ENODATA, "No data available")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    cache: set[Path] = set()
    r1 = atg.read_sensors(paths, unavailable_paths=cache)
    assert dead_reads == 1
    assert pmp_dead in cache
    assert any("Tp000m" in e for e in r1.errors)

    r2 = atg.read_sensors(paths, unavailable_paths=cache)
    assert dead_reads == 1  # Not even re-read!
    assert not any("Tp000m" in e for e in r2.errors)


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

    guard.step(sensors=atg.SensorReading(111.0, 38.0, 50.0))
    assert guard.tier == atg.TIER_EMERGENCY
    assert actions.suspend_calls == 0

    clock.advance(9.0)
    guard.step(sensors=atg.SensorReading(111.0, 38.0, 50.0))
    assert actions.suspend_calls == 0

    clock.advance(1.5)
    guard.step(sensors=atg.SensorReading(111.0, 38.0, 50.0))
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

    # Verify ThermalGuard.cleanup releases active caps & releases hold (restoring balanced)
    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    guard = atg.ThermalGuard(
        atg.Config(tier2_enter_debounce_s=0.0, power_budget_status_file=""),
        paths=paths,
        actions=actions,
        clock=clock,
        policies=policies,
    )
    guard.step(sensors=atg.SensorReading(103.0, 35.0, 40.0))
    assert guard.tier == atg.TIER_CRITICAL
    assert actions.holding is True
    guard.cleanup()
    assert set(actions.releases) == {"policy0", "policy1"}
    assert actions.holding is False
    assert actions.sysfs_profile == "balanced"


def test_mtpl_sensor_reading_and_tier_control(tmp_path: Path):
    """SMC thermal_pressure_level (mTPL) drives tiers, cooldown, and emergency suspend."""
    paths, policies = _m4_policies(tmp_path)
    tpl_file = paths.hwmon_dir / "hwmon5" / "thermal_pressure_level"
    tpl_file.write_text("0\n", encoding="utf-8")

    r0 = atg.read_sensors(paths)
    assert r0.thermal_pressure == 0
    assert "hwmon:macsmc_hwmon:thermal_pressure_level" in r0.primary

    clock = FakeClock()
    actions = FakeActions(profile="balanced")
    cfg = atg.Config(
        power_budget_status_file="",
        tier1_enter_debounce_s=0.0,
        tier2_enter_debounce_s=0.0,
    )
    guard = atg.ThermalGuard(
        cfg, paths=paths, actions=actions, clock=clock, policies=policies
    )

    # Normal macOS operating envelope (91 C die, mTPL=0): stays in NORMAL!
    s = guard.step(sensors=atg.SensorReading(91.0, 32.0, 46.0, thermal_pressure=0))
    assert s["tier"] == atg.TIER_NORMAL
    assert s["sensors"]["thermal_pressure"] == 0
    assert actions.cap_writes == []
    assert actions.holding is False

    # mTPL=1 (Moderate) enters WARM even with cool die, stays balanced.
    s = guard.step(sensors=atg.SensorReading(70.0, 35.0, 45.0, thermal_pressure=1))
    assert s["tier"] == atg.TIER_WARM
    assert actions.holding is False

    # mTPL=2 (Heavy) enters HOT, caps P+E, still stays balanced (power_saver_min_tier=3).
    s = guard.step(sensors=atg.SensorReading(70.0, 35.0, 45.0, thermal_pressure=2))
    assert s["tier"] == atg.TIER_HOT
    assert actions.holding is False
    assert set(guard.active_caps) == {"policy0", "policy1"}

    # mTPL=3 (Trapping) jumps immediately to CRITICAL and acquires power-saver hold.
    s = guard.step(sensors=atg.SensorReading(70.0, 35.0, 45.0, thermal_pressure=3))
    assert s["tier"] == atg.TIER_CRITICAL
    assert actions.holding is True

    # While mTPL stays at 3, cool die cannot step down out of CRITICAL.
    clock.advance(20.0)
    s = guard.step(sensors=atg.SensorReading(50.0, 32.0, 40.0, thermal_pressure=3))
    assert s["tier"] == atg.TIER_CRITICAL

    # mTPL=4 (Sleeping) enters EMERGENCY immediately and suspends after smc_sleep_grace_s.
    s = guard.step(sensors=atg.SensorReading(70.0, 35.0, 45.0, thermal_pressure=4))
    assert s["tier"] == atg.TIER_EMERGENCY
    assert actions.suspend_calls == 0
    clock.advance(16.0)
    s = guard.step(sensors=atg.SensorReading(70.0, 35.0, 45.0, thermal_pressure=4))
    assert actions.suspend_calls == 1
    guard.cleanup()


def test_config_parser_and_validation(tmp_path: Path):
    # Repo default config parses cleanly
    cfg = atg.load_config(PROJECT_ROOT / "thermal-guard.conf")
    assert cfg.mode == "auto"
    assert cfg.profile_method == "hold"
    assert cfg.power_saver_min_tier == atg.TIER_CRITICAL
    assert cfg.tier1_die_c == 94.0
    assert cfg.tier2_die_c == 98.0
    assert cfg.tier3_die_c == 102.0
    assert cfg.tier4_die_c == 106.0
    assert cfg.tier1_mtpl == 1
    assert cfg.tier2_mtpl == 2
    assert cfg.tier3_mtpl == 3
    assert cfg.tier4_mtpl == 4
    assert cfg.tier1_enter_debounce_s == 5.0
    assert cfg.tier2_enter_debounce_s == 2.0
    assert cfg.cap_verify_interval_s == 5.0
    assert cfg.profile_retry_cooldown_s == 5.0
    assert cfg.release_max_cpu_busy_pct == 65.0
    assert cfg.profile_restore_cooldown_s == 15.0
    assert cfg.rebound_bypass_s == 15.0
    assert cfg.status_write_interval_s == 5.0
    assert cfg.power_budget_status_file == "/run/aurora-power-budget/status.json"

    custom = tmp_path / "custom.conf"
    custom.write_text(
        "[general]\n"
        "mode = always # inline comment\n"
        "profile_method = set\n"
        "power_saver_min_tier = 2\n"
        "tier1_enter_debounce_s = 0\n"
        "tier2_enter_debounce_s = 0.5\n"
        "cap_verify_interval_s = 3.0\n"
        "profile_retry_cooldown_s = 4.0\n"
        "release_max_cpu_busy_pct = 50.0\n"
        "profile_restore_cooldown_s = 20.0\n"
        "rebound_bypass_s = 10.0\n"
        "status_write_interval_s = 2.0\n"
        "power_budget_status_file = \n"
        "tier1_die_c = 80\n"
        "tier1_release_die_c = 74\n"
        "emergency_suspend = false\n",
        encoding="utf-8",
    )
    cfg2 = atg.load_config(custom)
    assert cfg2.mode == "always"
    assert cfg2.profile_method == "set"
    assert cfg2.power_saver_min_tier == 2
    assert cfg2.tier1_enter_debounce_s == 0.0
    assert cfg2.power_budget_status_file == ""
    assert cfg2.tier1_die_c == 80.0
    assert cfg2.emergency_suspend is False

    bad = tmp_path / "bad.conf"
    bad.write_text("unknown_key = 123\n", encoding="utf-8")
    with pytest.raises(atg.ConfigError):
        atg.load_config(bad)

    bad_order = tmp_path / "bad_order.conf"
    bad_order.write_text("tier1_release_die_c = 96\n", encoding="utf-8")
    with pytest.raises(atg.ConfigError):
        atg.load_config(bad_order)

    for invalid_line in (
        "profile_method = invalid\n",
        "power_saver_min_tier = 1\n",
        "power_saver_min_tier = 5\n",
        "tier1_mtpl = 0\n",
        "tier2_mtpl = 4\ntier3_mtpl = 3\n",
        "tier1_enter_debounce_s = -1\n",
        "tier2_enter_debounce_s = -0.1\n",
        "cap_verify_interval_s = 0\n",
        "profile_retry_cooldown_s = 0\n",
        "release_max_cpu_busy_pct = 0\n",
        "release_max_cpu_busy_pct = 101\n",
        "profile_restore_cooldown_s = -1\n",
        "rebound_bypass_s = -5\n",
        "status_write_interval_s = 0\n",
        "power_budget_status_file = relative/path.json\n",
    ):
        bf = tmp_path / "bad_v2.conf"
        bf.write_text(invalid_line, encoding="utf-8")
        with pytest.raises(atg.ConfigError):
            atg.load_config(bf)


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
