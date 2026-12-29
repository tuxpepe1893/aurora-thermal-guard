"""Shared pytest fixtures for aurora-thermal-guard tests."""

from __future__ import annotations

from pathlib import Path

import pytest

import test_thermal_guard as tg

atg = tg.atg
_ORIGINAL_DEFAULT_STATUS_PATH = atg.DEFAULT_STATUS_PATH


@pytest.fixture(autouse=True)
def _isolate_default_limits_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Prevent tests using default Config() from reading/writing host /run state.

    Tests that pass an explicit status_file or limits_state_file (such as
    multi-instance crash-recovery tests) keep their exact configured path.
    """
    orig_init = atg.ThermalGuard.__init__
    counter = 0

    def _wrapped_init(self, cfg, *args, limits_state_file=None, **kwargs):
        nonlocal counter
        if limits_state_file is None and cfg.status_file in (
            _ORIGINAL_DEFAULT_STATUS_PATH,
            atg.DEFAULT_STATUS_PATH,
        ):
            counter += 1
            limits_state_file = (
                tmp_path
                / "_isolated_limits_state"
                / str(counter)
                / atg.DEFAULT_LIMITS_STATE_FILENAME
            )
        return orig_init(
            self, cfg, *args, limits_state_file=limits_state_file, **kwargs
        )

    monkeypatch.setattr(atg.ThermalGuard, "__init__", _wrapped_init)
