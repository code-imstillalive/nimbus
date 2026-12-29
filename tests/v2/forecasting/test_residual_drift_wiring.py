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
    coord._skill_hours = []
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

    # test_the_drift_warning_weighs_a_day_against_its_own_days (household, 13
    # Dec 2026: warn by design, with no forecast left out).
    from custom_components.nimbus_load import anomaly

    def days(*each, hours=24):
        """One (error, change) per day, oldest first; `hours` with readings."""
        return [
            (24 * d + h, e * 30, m * 30, 30)
            for d, (e, m) in enumerate(each)
            for h in range(24 - hours, 24)
        ]

    usual = [(0.2, 0.1)] * 7  # worse than "it stays as it is", every day: normal
    cases = [
        (days(*usual, (0.2, 0.1)), False),
        # A stormy day, or a battery on a busier plan: the reading moved more too.
        (days(*usual, (0.8, 0.4)), False),
        # A calm day: worse for the change, but no bigger error than usual.
        (days(*usual, (0.2, 0.01)), False),
        # The forecast slips: a bigger error with the reading moving as usual.
        (days(*usual, (0.5, 0.1)), True),
        # It was that bad four days ago (a load that runs some days): normal here.
        (days(*usual[:3], (0.45, 0.1), *usual[:3], (0.5, 0.1)), False),
        # Three days before is too few to go by; so is a day of gaps.
        (days(*usual[:3], (0.5, 0.1)), False),
        (days(*usual, (0.5, 0.1), hours=19), False),
        # Always exactly right (a load that is off): nothing to weigh.
        (days(*[(0.0, 0.0)] * 7, (0.5, 0.1)), False),
    ]
    for n, (hours, warned) in enumerate(cases):
        caplog.clear()
        coord = _make_bare_coordinator()
        coord._skill_hours = hours
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            coord._check_residual_drift()
            coord._check_residual_drift()  # said once, not every hour
        worse = [r for r in caplog.records if "has got worse" in r.getMessage()]
        assert len(worse) == int(warned), n
    status = anomaly.skill_status(cases[1][0])
    assert status["watching"] and status["days_before"] == 7
    assert status["hours_kept"] == 192
    assert (
        anomaly.skill_status(coord._skill_hours[:3])["hours_kept"] == 3
    )  # not watching yet
    assert abs(status["times_error"] - 4) < 1e-9
    assert abs(status["times_for_the_change"] - 1) < 1e-9
    # Nights are inside each day: a solar forecast that is right all night and
    # 0.4 out by day is the same at noon and at midnight.
    solar = [
        (h, 0.4 if 6 <= h % 24 < 18 else 0.0, 0.3 if 6 <= h % 24 < 18 else 0.0, 1)
        for h in range(24 * 8)
    ]
    for end in range(24 * 6, 24 * 8 + 1):
        assert anomaly.detect_skill_loss(solar[:end]) is None, end

    # test_a_forecast_is_judged_fifteen_minutes_ahead_against_the_reading_then:
    # through the coordinator's own two steps, and saved as each hour closes.
    import asyncio
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    t0 = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
    grid = [t0 + timedelta(minutes=5 * k) for k in range(12)]
    preds = [1.0, 1.5, 2.0, 2.8, 2.9, 3.0] + [3.0] * 6
    coord = _make_bare_coordinator()
    coord._skill_pending = []
    coord.hass = MagicMock()
    coord.hass.async_add_executor_job = AsyncMock(return_value=None)
    coord._queue_skill_check(grid, preds, [(t0 - timedelta(seconds=20), 1.0)], t0)
    assert coord._skill_pending == [(grid[3], 2.8, 1.0)]
    later = t0 + timedelta(minutes=16)
    readings = [(t0, 1.0), (grid[3] - timedelta(seconds=10), 3.0), (later, 3.1)]
    asyncio.run(coord._async_resolve_skill(readings, later))
    assert coord._skill_pending == []
    ((hour, error, change, count),) = coord._skill_hours
    assert (hour, count) == (int(t0.timestamp() // 3600), 1)
    assert abs(error - 0.2) < 1e-9 and abs(change - 2.0) < 1e-9
    coord.hass.async_add_executor_job.assert_not_awaited()  # the hour is still open
    # Not yet due: kept, nothing judged.
    coord._queue_skill_check(grid, preds, [(t0, 1.0)], t0)
    asyncio.run(coord._async_resolve_skill(readings, t0 + timedelta(minutes=5)))
    assert len(coord._skill_pending) == 1 and coord._skill_hours[0][3] == 1
    # The next hour closes this one: saved once, then the new hour starts.
    coord._skill_pending = [(t0 + timedelta(hours=1), 3.0, 3.0)]
    asyncio.run(coord._async_resolve_skill(readings, t0 + timedelta(hours=1)))
    coord.hass.async_add_executor_job.assert_awaited_once()
    assert [h[0] - hour for h in coord._skill_hours] == [0, 1]
    # Older than eight days drops off.
    kept = anomaly.add_skill(coord._skill_hours, hour + 192, 0.1, 0.1)
    assert [h[0] - hour for h in kept] == [1, 192]
