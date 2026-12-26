"""Deterministic tests for slow profile providers in hold mode."""

import subprocess
import threading

from test_thermal_guard import FakeActions, FakeClock, _m4_policies, atg


class PendingCall:
    def __init__(self, clock, setting):
        self.clock = clock
        self.setting = setting
        self.returncode = None

    def poll(self):
        return self.returncode

    def communicate(self, timeout):
        assert 0 < timeout <= 0.01
        if self.returncode is None:
            self.clock.advance(timeout)
            raise subprocess.TimeoutExpired("fake", timeout)
        return b"performance\n", None

    def kill(self):
        assert self.returncode is None
        self.returncode = -9


def _fixture(tmp_path):
    paths, policies = _m4_policies(tmp_path)
    clock = FakeClock(0.0)
    actions = FakeActions(profile="performance")
    calls = []

    def start_profile_call(*, setting):
        assert all(call.poll() is not None for call in calls)
        calls.append(PendingCall(clock, setting))
        return calls[-1]

    actions.start_profile_call = start_profile_call
    guard = atg.ThermalGuard(
        atg.Config(enable_journal_watcher=False, power_budget_status_file=""),
        paths=paths, policies=policies, actions=actions, clock=clock, wall_clock=clock,
    )
    guard._profile_stop = threading.Event()
    return guard, actions, calls, clock


def _sample(guard, temperature):
    guard.step(sensors=atg.SensorReading(temperature, 33, 38), cpu_busy_pct=10)


def test_short_heat_pulse_during_provider_timeouts(tmp_path):
    guard, actions, calls, clock = _fixture(tmp_path)
    samples = []
    while clock() < 10:
        assert len(samples) < 25
        samples.append(clock())
        _sample(guard, 108 if 0.1 <= clock() < 8 else 55)
        if len(samples) == 2:
            assert {name for name, _ in actions.cap_writes} == {"policy0", "policy1"}
        clock.advance(guard._loop_wait())

    gaps = [b - a for a, b in zip(samples, samples[1:])]
    assert max(gaps) <= 1.021
    assert max(gaps[1:]) <= 0.521
    assert [c.setting for c in calls] == [False, True, False]
    assert not actions.suspend_calls
    assert not actions.hold_calls
    guard._profile_stop.set()
    guard.cleanup()
    guard.cleanup()
    assert all(call.returncode == -9 for call in calls)
    assert sorted(actions.releases) == ["policy0", "policy1"]


def test_stale_reply_cannot_override_changed_profile(tmp_path):
    guard, actions, calls, clock = _fixture(tmp_path)
    _sample(guard, 55)
    clock.advance(guard._loop_wait())
    actions.sysfs_profile = "power-saver"
    calls[0].returncode = 0
    _sample(guard, 55)
    assert [c.setting for c in calls] == [False]
    assert guard._profile_pending is None
    assert actions.sysfs_profile == "power-saver"
    guard.cleanup()
