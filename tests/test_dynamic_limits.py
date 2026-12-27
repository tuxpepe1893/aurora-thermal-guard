"""Concurrent policy changes without any PPD profile change."""

import pytest

from test_transitions import _at_minimum, _guard, _tick, _uncap


@pytest.mark.parametrize("die", [90, 96, 108])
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


@pytest.mark.parametrize("die", [90, 96, 108])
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
    before = _tick(guard, clock, 0, 96)["active_caps_khz"]
    assert len(before) == 2
    _uncap(guard, actions)
    _tick(guard, clock, 5.0, 96)
    assert actions.current_caps == before
    guard.cleanup()
    assert set(actions.releases) == set(before)


def test_unannounced_release_during_critical_to_hot(tmp_path):
    guard, actions, clock = _guard(tmp_path, profile="power-saver")
    actions.current_caps.update({"policy0": 2088000, "policy1": 1860000})
    _tick(guard, clock, 0, 96)
    _tick(guard, clock, 1, 55)
    _uncap(guard, actions)
    _tick(guard, clock, 16, 55)
    assert actions.current_caps == {"policy0": 2616000, "policy1": 2172000}
    guard.cleanup()
    assert set(actions.releases) == {"policy0", "policy1"}
