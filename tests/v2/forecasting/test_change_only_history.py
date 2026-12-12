"""A meter that records only its changes is read as held between them, so a
load model does not learn "always on" (#1556) (#1837).
"""

from __future__ import annotations

import asyncio
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import _ml_path  # noqa: F401
from nimbus_load.ml import model as M

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

import homeassistant.util as _ha_util

_ha_util.dt.as_local = lambda x: x
_ha_util.dt.as_utc = lambda x: x
_ha_util.dt.utcnow = lambda: datetime.now(UTC)

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from custom_components.nimbus_load import coordinator as coordinator_module
from custom_components.nimbus_load.const import (
    STALE_MODEL_WARN_DAYS,
)
from custom_components.nimbus_load.coordinator import NimbusCoordinator

START = datetime(2026, 9, 1, tzinfo=UTC)
END = START + timedelta(days=30)
NAN = float("nan")


def _idle_heater_events() -> list[tuple[datetime, float]]:
    """0 kW for 30 days except one 2-hour run a week: a change-only meter
    writes a row only at each switch."""
    ev = [(START, 0.0)]
    for week in range(4):
        on = START + timedelta(days=7 * week + 3, hours=15)
        ev.append((on, 3.0))
        ev.append((on + timedelta(hours=2), 0.0))
    return ev


def _train(events, change_only_from):
    return M.train_model(
        load_events=events,
        temp_events=[],
        humidity_events=[],
        curtailment_events=[],
        start=START,
        end=END,
        resample_minutes=15,
        min_training_points=500,
        change_only_from=change_only_from,
    )


# --- the model: change-only semantics ---------------------------------------


# --- the coordinator: markers, downtime, boundary, stale model ---------------


class _FakeState:
    def __init__(self, state, last_changed, unit="kW"):
        self.state = state
        self.last_changed = last_changed
        self.attributes = {"unit_of_measurement": unit}


def _bare(options=None):
    coord = NimbusCoordinator.__new__(NimbusCoordinator)
    coord.hass = MagicMock()

    async def _run_executor(func, *args, **kwargs):
        return func(*args, **kwargs)

    executor = MagicMock()
    executor.async_add_executor_job = AsyncMock(side_effect=_run_executor)
    coordinator_module.get_instance = MagicMock(return_value=executor)
    coord.entry = MagicMock()
    coord.entry.options = options or {}
    coord.subentry = MagicMock()
    coord.subentry.title = "CB-PW HEATER Power"
    return coord


def _states(rows):
    coordinator_module.get_significant_states = MagicMock(
        return_value={"sensor.x": [_FakeState(s, t) for t, s in rows]}
    )


def test_training_fetch_marks_unavailable_and_unknown_as_gaps(caplog):
    # test_training_fetch_marks_unavailable_and_unknown_as_gaps
    # test_training_fetch_marks_unavailable_and_unknown_as_gaps
    coord = _bare()
    t = START
    _states(
        [
            (t, "0.0"),
            (t + timedelta(hours=1), "unavailable"),
            (t + timedelta(hours=2), "0.0"),
            (t + timedelta(hours=3), "unknown"),
        ]
    )
    ev = asyncio.run(coord._async_fetch_training_history("sensor.x", START, END))
    assert ev[0][1] == 0.0
    assert math.isnan(ev[1][1]) and math.isnan(ev[3][1])
    assert len(ev) == 4

    # test_forecast_path_fetch_still_drops_non_numeric_states
    coord = _bare()
    _states([(START, "0.0"), (START + timedelta(hours=1), "unavailable")])
    ev = asyncio.run(coord._async_fetch_recorder_history("sensor.x", START, END))
    assert ev == [(START, 0.0)]

    # test_a_retrain_reads_its_history_in_chunks_and_keeps_only_what_training_reads
    # (household, 3 Dec 2026: one 30-day read of a 2-second grid sensor held about
    # 1.5 million full states in Home Assistant's memory, a 1-2 GB spike per retrain;
    # on a default install that is 03:00-03:59, when a tester's Pi restarted).
    import random

    rng = random.Random(1654)
    t, dense = START - timedelta(minutes=7), []
    while t < END + timedelta(minutes=40):
        roll = rng.random()
        state = "unavailable" if roll < 0.01 else f"{rng.uniform(-9, 9):.2f}"
        dense.append((t, state))
        if rng.random() < 0.05:
            dense.append((t, state))  # the same moment twice, as an attribute update
        t += timedelta(seconds=rng.choice([1, 2, 7, 30, 900, 3600]))
    rows = [_FakeState(v, at) for at, v in dense]
    for row in rows:
        row.last_updated = row.last_changed
    calls = []

    def windowed(hass, lo, hi, ids, include_start_time_state=True, **kw):
        """Like the recorder: rows in the window, plus the state at its start."""
        calls.append((lo, hi))
        inside = [r for r in rows if lo <= r.last_updated <= hi]
        before = [r for r in rows if r.last_updated < lo]
        if include_start_time_state and before:
            inside = [before[-1], *inside]
        return {"sensor.x": inside}

    coordinator_module.get_significant_states = windowed
    coord = _bare()
    full = asyncio.run(
        coord._async_fetch_recorder_history("sensor.x", START, END, gap_markers=True)
    )
    assert len(calls) == 30 * 4  # 6-hour chunks, not one 30-day read
    expected = [
        (r.last_changed, NAN if r.state == "unavailable" else float(r.state))
        for r in [
            max(
                (r for r in rows if r.last_updated < START),
                key=lambda r: r.last_updated,
            )
        ]
        + [r for r in rows if START <= r.last_updated <= END]
    ]
    assert len(full) == len(expected)
    assert all(
        a[0] == b[0] and (a[1] == b[1] or (math.isnan(a[1]) and math.isnan(b[1])))
        for a, b in zip(full, expected, strict=True)
    )
    # thinned to the training grid: training sees exactly the same values
    grid = M._build_grid(START, END, coordinator_module.RESAMPLE_MINUTES)
    thin = asyncio.run(
        coord._async_fetch_training_history("sensor.x", START, END, thin=True)
    )
    # at most one reading per training slot, however dense the sensor
    assert len(thin) <= len(grid) + 1 and len(thin) < len(full)
    for cap in (None, timedelta(minutes=45), timedelta(minutes=75)):
        assert M.resample_last_value(full, grid, max_staleness=cap) == (
            M.resample_last_value(thin, grid, max_staleness=cap)
        )
    assert M.resample_observed_mask(full, grid) == M.resample_observed_mask(thin, grid)
    # a list out of order is left as it is, never thinned on a guess
    assert M.thin_to_grid(full[::-1], grid) == full[::-1]

    # test_ha_downtime_becomes_a_gap_marker
    coord = _bare()
    down = START + timedelta(days=3)
    coord._retrain_downtime = [(down, down + timedelta(hours=4))]
    _states([(START, "0.0"), (down + timedelta(hours=4), "0.0")])
    ev = asyncio.run(coord._async_fetch_training_history("sensor.x", START, END))
    assert [t for t, _ in ev] == [START, down, down + timedelta(hours=4)]
    assert math.isnan(ev[1][1])

    # test_a_failing_retrain_flags_a_stale_model_once
    caplog.clear()
    coord = _bare()
    coord._trained = MagicMock()
    coord._trained.trained_at = datetime.now(UTC) - timedelta(
        days=STALE_MODEL_WARN_DAYS + 25
    )
    with caplog.at_level("WARNING"):
        coord._note_retrain_without_model()
        coord._note_retrain_without_model()
    stale = [
        r for r in caplog.records if "still serving the model trained" in r.getMessage()
    ]
    assert len(stale) == 1
    assert "CB-PW HEATER Power" in stale[0].getMessage()
    assert coord._retrain_failing_since is not None

    # test_a_recent_model_is_not_flagged
    caplog.clear()
    coord = _bare()
    coord._trained = MagicMock()
    coord._trained.trained_at = datetime.now(UTC) - timedelta(days=1)
    with caplog.at_level("WARNING"):
        coord._note_retrain_without_model()
    assert not [r for r in caplog.records if "still serving" in r.getMessage()]
    assert coord._retrain_failing_since is not None

    # test_model_age_helper
    age = coordinator_module._model_age_days(datetime.now(UTC) - timedelta(days=3))
    assert age is not None and 2.99 < age < 3.01
    assert coordinator_module._model_age_days(None) is None
    assert coordinator_module._model_age_days(datetime(2026, 1, 1)) is None  # noqa: DTZ001 -- naive on purpose

    # test_hours_with_no_temperature_reading_are_left_out (Forgejo
    # nimbus-issues #33): a 2-day temperature outage trained as 22 C. Those
    # rows are now left out, unless that leaves too few to train on.
    load = [(START + timedelta(hours=h), 1.0 + (h % 24) / 10) for h in range(30 * 24)]
    temps = [(START + timedelta(hours=h), 20.0 + (h % 24) / 4) for h in range(30 * 24)]
    gap_from, gap_to = START + timedelta(days=10), START + timedelta(days=12)
    with_gap = [e for e in temps if not gap_from <= e[0] < gap_to]
    with_gap.append((gap_from, NAN))
    with_gap.sort(key=lambda e: e[0])

    def _fit(temp_events, minimum):
        return M.train_model(
            load_events=load,
            temp_events=temp_events,
            humidity_events=[],
            curtailment_events=[],
            start=START,
            end=END,
            resample_minutes=15,
            min_training_points=minimum,
            change_only_from=START,
        )

    full = _fit(temps, 500)
    gapped = _fit(with_gap, 500)
    assert full is not None and gapped is not None
    lost = full.training_points - gapped.training_points
    assert 180 <= lost <= 2 * 24 * 4  # about two days of 15-minute rows
    # Too few left to train: the stand-in rows are kept, as before.
    kept = _fit(with_gap, full.training_points - 10)
    assert kept is not None and kept.training_points == full.training_points
