"""The coordinator's residual-drift check wired to the anomaly layer (#1837)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from custom_components.nimbus_load.coordinator import NimbusCoordinator

_LOGGER_NAME = "custom_components.nimbus_load.coordinator"


def _make_bare_coordinator(title: str = "Pool Pump") -> NimbusCoordinator:
    coord = NimbusCoordinator.__new__(NimbusCoordinator)
    coord.subentry = MagicMock(title=title)
    coord._residuals = []
    coord._skill_pairs = []
    coord._residual_drift_flagged = False
    return coord


def test_a_broken_check_logs_a_warning_and_never_raises(caplog):
    # The defensive guarantee this module's own docstring promises: the
    # anomaly layer must never break the real forecast cycle it's
    # observing, even if it breaks itself.
    coord = _make_bare_coordinator()
    coord._residuals = [1.0] * 30
    with (
        patch(
            "custom_components.nimbus_load.coordinator.detect_skill_loss",
            side_effect=RuntimeError("boom"),
        ),
        caplog.at_level(logging.WARNING, logger=_LOGGER_NAME),
    ):
        coord._check_residual_drift()  # must not raise
    assert len(caplog.records) == 1
    assert "failed" in caplog.records[0].getMessage().lower()

    # test_the_warning_judges_skill_against_the_simple_guess (household, 13
    # Dec 2026: warn only when a forecast loses its edge over "the reading
    # stays as it is", never because its error grew for an honest reason).
    from custom_components.nimbus_load import anomaly

    day = anomaly.SKILL_PAIRS_STORED
    recent = anomaly.SKILL_RECENT_WINDOW
    usual = [(0.2, 0.5)] * (day - recent)  # usually 40 % of the guess's error
    cases = [
        # Weather turns / the plan moves a battery: both errors grow together.
        (usual + [(0.8, 2.0)] * recent, False),
        # The forecast really slips: now worse than the simple guess.
        (usual + [(0.6, 0.5)] * recent, True),
        # A little worse but still beating the guess: not flagged.
        (usual + [(0.35, 0.5)] * recent, False),
        # Too little history: not watching.
        ([(0.6, 0.5)] * recent, False),
    ]
    for pairs, warned in cases:
        caplog.clear()
        coord = _make_bare_coordinator()
        coord._skill_pairs = list(pairs)
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            coord._check_residual_drift()
        lost = [r for r in caplog.records if "lost its edge" in r.getMessage()]
        assert bool(lost) is warned, (pairs[-1], len(pairs))
    status = anomaly.skill_status(usual + [(0.8, 2.0)] * recent)
    assert status["watching"] and abs(status["recent_skill"] - 0.4) < 1e-9

    # test_skill_is_judged_fifteen_minutes_ahead_against_the_reading_then
    # (review, 13 Dec 2026: the guess and the "actual" were the same reading,
    # so the skill meant nothing). A forecast made now for 15 minutes ahead,
    # with the reading now as the simple guess, is judged against the
    # reading at that time, through the coordinator's own two steps.
    import asyncio
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    t0 = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
    grid = [t0 + timedelta(minutes=5 * k) for k in range(12)]
    preds = [1.0, 1.5, 2.0, 2.8, 2.9, 3.0] + [3.0] * 6
    coord = _make_bare_coordinator()
    coord._skill_pending = []
    coord._skill_pairs = []
    coord.hass = MagicMock()
    coord.hass.async_add_executor_job = AsyncMock(return_value=None)
    coord._queue_skill_check(grid, preds, [(t0 - timedelta(seconds=20), 1.0)], t0)
    assert coord._skill_pending == [(grid[3], 2.8, 1.0)]
    later = t0 + timedelta(minutes=16)
    readings = [(t0, 1.0), (grid[3] - timedelta(seconds=10), 3.0), (later, 3.1)]
    asyncio.run(coord._async_resolve_skill(readings, later))
    assert coord._skill_pending == []
    ((model_err, guess_err),) = coord._skill_pairs
    assert abs(model_err - 0.2) < 1e-9 and abs(guess_err - 2.0) < 1e-9
    # Not yet due: kept, nothing judged.
    coord._queue_skill_check(grid, preds, [(t0, 1.0)], t0)
    asyncio.run(coord._async_resolve_skill(readings, t0 + timedelta(minutes=5)))
    assert len(coord._skill_pending) == 1 and len(coord._skill_pairs) == 1
