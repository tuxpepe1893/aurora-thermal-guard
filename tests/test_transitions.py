"""Thermal guard boundary tests using synthetic sensor values and an in-memory provider."""

import json
import threading

import pytest

from test_profile_sampling import PendingCall
from test_thermal_guard import FakeActions, FakeClock, _m4_policies, atg


def _guard(tmp_path, *, profile="balanced", hold=True, budget=False):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock(0.0)
    actions = FakeActions(profile=profile)
    actions.calls = []
    actions.get_stalls = False

    def start(*, setting):
        assert all(job.poll() is not None for job in actions.calls)
        job = PendingCall(clock, setting)
        if not setting and not actions.get_stalls:
            job.returncode = 0
            output = (actions.ppd_profile or "").encode()
            job.communicate = lambda timeout: (output, None)
        actions.calls.append(job)
        return job

    actions.start_profile_call = start
    config = atg.Config(
        profile_method="hold" if hold else "set", enable_journal_watcher=False,
        power_budget_status_file=str(tmp_path / "budget.json") if budget else "",
        tier1_enter_debounce_s=0.0, tier2_enter_debounce_s=0.0,
    )
    guard = atg.ThermalGuard(
        config, paths=paths, policies=policies, actions=actions, clock=clock, wall_clock=clock,
    )
    if hold:
        guard._profile_stop = threading.Event()
    return guard, actions, clock


def _tick(guard, clock, at, die):
    clock.t = at
    return guard.step(sensors=atg.SensorReading(die, 33, 38), cpu_busy_pct=10)


def _at_minimum(guard):
    return {policy.name: policy.min_freq for policy in guard.policies}


def _uncap(guard, actions):
    actions.current_caps.update({p.name: p.max_freq for p in guard.policies})


@pytest.mark.parametrize("rc", [0, 1, None])
@pytest.mark.parametrize("last_die", [55, 103])
def test_repair_setter_override_on_retained_tier(tmp_path, rc, last_die):
    guard, actions, clock = _guard(tmp_path, profile="performance")
    _tick(guard, clock, 0, 103)
    assert actions.calls[-1].setting
    before = actions.current_caps.copy()
    job = actions.calls[-1]
    _uncap(guard, actions)
    job.returncode = rc
    actions.sysfs_profile = "balanced"
    status = _tick(guard, clock, 0.5, last_die)
    assert status["tier"] == atg.TIER_CRITICAL
    assert before == status["active_caps_khz"]
    assert actions.current_caps == before
    _tick(guard, clock, 1, 103)
    assert actions.current_caps == before
    guard.cleanup()


@pytest.mark.parametrize("profile", [None, "unknown"])
def test_no_hold_from_cached_profile_between_queries(tmp_path, profile):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 55)
    assert guard.active_profile == "balanced"
    actions.get_stalls = True
    actions.sysfs_profile = profile
    actions.ppd_profile = actions.underlying_profile = "performance"
    _tick(guard, clock, 0.5, 103)
    assert not actions.hold_calls
    assert not any(job.setting for job in actions.calls)
    assert len(actions.current_caps) == 2
    guard.cleanup()
    assert not actions.release_hold_calls


def test_resume_after_observation_returns(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 55)
    actions.sysfs_profile = actions.ppd_profile = None
    _tick(guard, clock, 0.5, 103)
    assert not actions.holding
    actions.sysfs_profile = actions.ppd_profile = "balanced"
    _tick(guard, clock, 1.0, 103)
    assert actions.holding
    guard.cleanup()
    assert actions.release_hold_calls == 1


@pytest.mark.parametrize("die", [95, 99, 103, 108])
def test_preexisting_stricter_limit_does_not_become_owned(tmp_path, die):
    guard, actions, clock = _guard(tmp_path)
    limits = _at_minimum(guard)
    actions.current_caps.update(limits)
    _tick(guard, clock, 0, die)
    assert actions.current_caps == limits
    assert not actions.cap_writes
    guard.cleanup()
    assert not actions.releases


@pytest.mark.parametrize("hold", [True, False])
@pytest.mark.parametrize("next_die", [55, 99, 103, 108])
def test_external_tightening_during_guard_ownership(tmp_path, hold, next_die):
    guard, actions, clock = _guard(tmp_path, hold=hold)
    _tick(guard, clock, 0, 99)
    assert actions.current_caps == {"policy0": 2616000, "policy1": 2172000}
    limits = _at_minimum(guard)
    actions.current_caps.update(limits)
    actions.cap_writes.clear()
    _tick(guard, clock, 1, next_die)
    assert not actions.cap_writes
    assert actions.current_caps == limits
    guard.cleanup()
    assert actions.current_caps == limits
    assert not actions.releases


def test_external_limit_survives_hot_to_warm_and_normal(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 99)
    limits = _at_minimum(guard)
    actions.current_caps.update(limits)
    for at, tier in [(1, 2), (13, 1), (14, 1), (24, 0)]:
        status = _tick(guard, clock, at, 55)
        assert status["tier"] == tier
        assert actions.current_caps == limits
    assert not guard.active_caps
    assert not actions.releases
    guard.cleanup()


@pytest.mark.parametrize("initial", [True, False])
def test_restore_external_ceiling_after_deeper_throttling(tmp_path, initial):
    guard, actions, clock = _guard(tmp_path)
    if not initial:
        _tick(guard, clock, 0, 99)
    external = {"policy0": 2088000, "policy1": 1860000}
    actions.current_caps.update(external)
    _tick(guard, clock, 1, 103)
    assert actions.current_caps == {"policy0": 1800000, "policy1": 1476000}
    _tick(guard, clock, 2, 55)
    _tick(guard, clock, 17, 55)
    assert actions.current_caps == external
    guard.cleanup()
    assert actions.current_caps == external


def test_budget_becomes_tighter_before_cooldown(tmp_path):
    guard, actions, clock = _guard(tmp_path, budget=True)
    _tick(guard, clock, 0, 103)
    budget = {"policy0": 1512000, "policy1": 1080000}
    (tmp_path / "budget.json").write_text(json.dumps({
        "capping": True, "caps_khz": {"policy0": 2352000, "policy1": 1860000},
        "gpu_headroom": {"state": "capping", "caps_khz": budget},
    }))
    _tick(guard, clock, 1, 55)
    _tick(guard, clock, 16, 55)
    assert actions.current_caps == budget
    guard.cleanup()
    assert actions.current_caps == budget


def test_observed_limit_removal_does_not_disable_thermal_protection(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    actions.current_caps.update(_at_minimum(guard))
    _tick(guard, clock, 0, 103)
    assert actions.cap_writes == []
    _uncap(guard, actions)
    _tick(guard, clock, 0.5, 103)
    assert actions.current_caps == {"policy0": 1800000, "policy1": 1476000}
    guard.cleanup()
    assert set(actions.releases) == {"policy0", "policy1"}


@pytest.mark.parametrize("unavailable", [None, 0, -1])
def test_invalid_read_cannot_authorize_relaxation_or_suppress_urgent_limit(tmp_path, unavailable):
    guard, actions, clock = _guard(tmp_path)
    actions.read_scaling_max_freq = lambda policy: unavailable
    _tick(guard, clock, 0, 103)
    first = actions.current_caps.copy()
    assert first == {"policy0": 1800000, "policy1": 1476000}
    _tick(guard, clock, 1, 55)
    _tick(guard, clock, 16, 55)
    assert actions.current_caps == first
    guard.cleanup()
    assert actions.current_caps == first
    assert not actions.releases


def test_profile_change_rechecks_warm_limits_before_interval(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 95)
    original = actions.current_caps["policy0"]
    actions.sysfs_profile = "power-saver"
    _uncap(guard, actions)
    _tick(guard, clock, 0.5, 95)
    assert actions.current_caps["policy0"] == original
    guard.cleanup()


def test_synchronous_hold_cannot_reuse_missing_profile(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    guard._profile_stop = None
    _tick(guard, clock, 0, 55)
    actions.sysfs_profile = actions.ppd_profile = None
    _tick(guard, clock, 0.5, 103)
    assert not actions.holding
    assert len(actions.current_caps) == 2
    guard.cleanup()


def test_failed_repair_relinquishes_removed_cap_and_retries(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 103)
    before = actions.current_caps.copy()
    _uncap(guard, actions)
    actions.fail_cap_write = True
    failed = _tick(guard, clock, 5.1, 103)
    assert not failed["active_caps_khz"]
    actions.fail_cap_write = False
    repaired = _tick(guard, clock, 5.6, 103)
    assert repaired["active_caps_khz"] == actions.current_caps == before
    guard.cleanup()


def test_failed_first_write_cannot_restore_unowned_limit(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    actions.current_caps["policy0"] = 3468000
    actions.fail_cap_write = True
    _tick(guard, clock, 0, 95)
    _uncap(guard, actions)
    actions.fail_cap_write = False
    _tick(guard, clock, 1, 95)
    guard.cleanup()
    assert actions.releases == ["policy0"]


def test_normal_keeps_failed_release_for_next_valid_observation(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 95)
    _tick(guard, clock, 0.5, 55)
    original = actions.read_scaling_max_freq
    actions.read_scaling_max_freq = lambda policy: None
    status = _tick(guard, clock, 10.5, 55)
    assert status["tier"] == atg.TIER_NORMAL
    assert status["active_caps_khz"] == {"policy0": 3300000}
    assert not actions.releases
    actions.read_scaling_max_freq = original
    _tick(guard, clock, 11, 55)
    assert actions.releases == ["policy0"]
    assert not guard.active_caps
    guard.cleanup()


def test_changed_policy_is_not_released_after_an_io_error(tmp_path):
    guard, actions, clock = _guard(tmp_path)
    _tick(guard, clock, 0, 95)
    _tick(guard, clock, 0.5, 55)
    original = actions.release_scaling_max_freq
    actions.release_scaling_max_freq = lambda policy: False
    _tick(guard, clock, 10.5, 55)
    assert guard.active_caps == {"policy0": 3300000}
    actions.current_caps["policy0"] = 1800000
    actions.release_scaling_max_freq = original
    _tick(guard, clock, 11, 55)
    assert actions.current_caps["policy0"] == 1800000
    assert not guard.active_caps
    assert not actions.releases
    guard.cleanup()


def test_equal_budget_handoff_needs_no_redundant_write(tmp_path):
    guard, actions, clock = _guard(tmp_path, budget=True)
    _tick(guard, clock, 0, 103)
    (tmp_path / "budget.json").write_text(json.dumps({
        "capping": True, "caps_khz": actions.current_caps,
    }))
    actions.cap_writes.clear()
    _tick(guard, clock, 1, 55)
    _tick(guard, clock, 16, 55)
    assert not actions.cap_writes
    assert not actions.releases
    guard.cleanup()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "false", "0", "-100", "100"])
def test_invalid_budget_cannot_override_observed_limit(tmp_path, value):
    guard, actions, clock = _guard(tmp_path, budget=True)
    actions.current_caps["policy0"] = 3468000
    _tick(guard, clock, 0, 95)
    (tmp_path / "budget.json").write_text(
        '{"capping": true, "caps_khz": {"policy0": ' + value + '}}'
    )
    guard.cleanup()
    assert actions.current_caps["policy0"] == 3468000
    assert not actions.releases
