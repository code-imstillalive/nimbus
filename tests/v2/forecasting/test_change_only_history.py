"""A meter that records only its changes is read as held between them, so a
load model does not learn "always on" (#1556) (#1837).
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import _ml_path  # noqa: F401
import pytest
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
from custom_components.nimbus_load import recording, temperature_history
from custom_components.nimbus_load.const import (
    CONF_TEMPERATURE_SENSOR,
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

    # test_history_switched_off_is_a_gap_not_a_flat_day (nimbus-issues #63): a
    # tester's recorder left the house meter out for 3.5 days, and its last
    # reading was learned as 3.5 flat days.
    off_from, off_to = START + timedelta(days=20), START + timedelta(days=23, hours=12)
    keep = {"sensor.x": False}
    run = {"start": off_from}

    class _Kept:
        saved = None

        async def async_load(self):
            return _Kept.saved

        def async_delay_save(self, data_func, _delay):
            _Kept.saved = data_func()

    def _home():
        """A coordinator whose recorder leaves out what `keep` says."""
        c = _bare()
        c.hass.data = {}
        c.hass.loop.call_soon_threadsafe = lambda func, *args: func(*args)
        executor = coordinator_module.get_instance(c.hass)
        executor.entity_filter = lambda entity_id: keep.get(entity_id, True)
        executor.recorder_runs_manager.recording_start = run["start"]
        recorder = sys.modules["homeassistant.components.recorder"]
        recorder.get_instance = lambda _hass: executor
        asyncio.run(recording.async_setup(c.hass))
        return c

    recorder = sys.modules["homeassistant.components.recorder"]
    real_instance, real_kept = recorder.get_instance, recording._store
    recording._store = lambda _hass: _Kept()
    try:
        rows = [(START + timedelta(hours=h), f"{h % 24 / 10}") for h in range(720)]
        held = [r for r in rows if not off_from <= r[0] < off_to]
        # While it is off: the notice names it, and what was held is a gap.
        c = _home()
        _states([r for r in held if r[0] < off_from])
        assert recording.not_recorded(c.hass) == []  # nothing read yet
        ev = asyncio.run(c._async_fetch_training_history("sensor.x", START, off_to))
        assert ev[-1][0] == off_from and math.isnan(ev[-1][1])
        assert recording.not_recorded(c.hass) == ["sensor.x"]
        # The forecast's own recent readings: none, not one days old.
        _states([(off_to - timedelta(hours=1), "2.3")])
        assert not asyncio.run(
            c._async_fetch_recorder_history(
                "sensor.x", off_to - timedelta(hours=1), off_to
            )
        )
        # Restarted and still off: one span, from when it first was.
        run["start"] = off_from + timedelta(days=1)
        c = _home()
        recording.note_read(c.hass, "sensor.x")
        assert recording.spans(c.hass, "sensor.x") == [(off_from, None)]
        # Switched on again: the notice clears, the gap stays, also after another start.
        keep["sensor.x"] = True
        for start in (off_to, off_to + timedelta(days=2)):
            run["start"] = start
            c = _home()
            _states(held)
            ev = asyncio.run(c._async_fetch_training_history("sensor.x", START, END))
            assert [t for t, v in ev if math.isnan(v)] == [off_from]
            assert len(ev) == len(held) + 1
            assert recording.not_recorded(c.hass) == []
            assert recording.spans(c.hass, "sensor.x") == [(off_from, off_to)]
        # What the learner sees: no quarter hour of the hole, every other one.
        learned = coordinator_module.load_pattern.grid_means(ev, START, END)
        assert not [t for t in learned if off_from <= t < off_to]
        assert len(learned) == 30 * 96 - 84 * 4
        # A sensor always recorded is read exactly as before.
        coordinator_module.get_significant_states = MagicMock(
            return_value={"sensor.y": [_FakeState("1.0", START)]}
        )
        ev = asyncio.run(c._async_fetch_training_history("sensor.y", START, END))
        assert ev == [(START, 1.0)]
        # Older than any training window: forgotten.
        old = {"sensor.x": [(off_from, off_to)]}
        assert not recording._closed(
            old, lambda _e: True, END, off_to + recording.KEEP + timedelta(days=1)
        )
    finally:
        recorder.get_instance, recording._store = real_instance, real_kept

    # test_the_pattern_learner_moves_the_forecast_and_its_band (13 Dec 2026:
    # the house forecast learns its recent usage, ml/pattern.py). The
    # adjustment is computed once per quarter hour and reused by position;
    # a failure is cached for the quarter; the band moves with the value.
    from custom_components.nimbus_load.ml.model import PredictionResult

    class _Coord(NimbusCoordinator):
        _allow_negative = False
        _load_sensor = "sensor.x"
        _convert_power_for_target = False

    coord = _bare()
    coord.__class__ = _Coord

    async def _job(func, *args):
        return func(*args)

    coord.hass.async_add_executor_job = AsyncMock(side_effect=_job)
    coord._trained = MagicMock()
    coord._trained.seasonal_lookup = {}
    q = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
    coord._pattern_state = "ready"
    coord._pattern_grids = {"sensor.x": {q - timedelta(minutes=15): 2.0}}
    coord.entry.subentries = {}
    coord._pattern_grid_end = q
    coord._pattern_tails = {"sensor.x": (q - timedelta(minutes=5), 2.0)}
    coord._pattern_cache, coord._pattern_older = None, {}
    coord._pattern_home = ()
    _states([])
    calls = []

    def _adapt(base, stamps, series, profile, **_kw):
        calls.append(stamps[0])
        return [b + 1.0 for b in base], {"pattern": "on"}

    real_adapt = coordinator_module.load_pattern.adapt_forecast
    coordinator_module.load_pattern.adapt_forecast = _adapt
    try:
        stamps = [q + timedelta(minutes=3)] + [
            q + timedelta(minutes=15 * k) for k in range(1, 4)
        ]
        res = PredictionResult(
            values=[1.0, 1.0, 1.0, 1.0],
            model_lower=[0.5] * 4,
            model_upper=[1.5] * 4,
        )
        out = asyncio.run(
            coord._async_pattern_adjust(stamps, res, q + timedelta(minutes=3))
        )
        assert out.values == [2.0, 2.0, 2.0, 2.0]
        assert out.model_lower == [1.5] * 4 and out.model_upper == [2.5] * 4
        # Two minutes later, same quarter: reused, not recomputed.
        out2 = asyncio.run(
            coord._async_pattern_adjust(stamps, res, q + timedelta(minutes=5))
        )
        assert out2.values == out.values and len(calls) == 1
        # The model moves with every reading; the learned forecast stands.
        moved = dataclasses.replace(res, values=[9.0] * 4)
        again = asyncio.run(
            coord._async_pattern_adjust(stamps, moved, q + timedelta(minutes=6))
        )
        assert again.values == out.values and len(calls) == 1
        # A big load starts: forecast again at once, not at the next quarter.
        at = q + timedelta(minutes=9)
        for kettle in ([(at - timedelta(minutes=2), 9.0)], []):
            recent = [(q, 2.0), *kettle, (at - timedelta(minutes=1), 2.0)]
            asyncio.run(coord._async_pattern_adjust(stamps, res, at, recent=recent))
        assert len(calls) == 1
        recent = [(q, 2.0), (q + timedelta(minutes=3), 9.0)]
        asyncio.run(coord._async_pattern_adjust(stamps, res, at, recent=recent))
        assert len(calls) == 2
        # What it could not explain then is no reason to make it again...
        for later in (4, 5):
            at = q + timedelta(minutes=6 + later)
            asyncio.run(coord._async_pattern_adjust(stamps, res, at, recent=recent))
        assert len(calls) == 2
        # ...and a reading too old says nothing.
        assert coordinator_module._held(recent, q + timedelta(minutes=30)) is None
        calls.pop()

        def _boom(*a, **k):
            raise RuntimeError("bad")

        coordinator_module.load_pattern.adapt_forecast = _boom
        nxt = q + timedelta(minutes=16)
        out3 = asyncio.run(coord._async_pattern_adjust(stamps, res, nxt))
        assert out3.values == res.values  # the model's own forecast
        assert coord._pattern_cache[2] == {"pattern": "error"}
        coordinator_module.load_pattern.adapt_forecast = _adapt
        asyncio.run(
            coord._async_pattern_adjust(stamps, res, nxt + timedelta(minutes=2))
        )
        assert len(calls) == 1  # the failed quarter is not retried
        # Not filled yet: the model's forecast, and the fill starts in the
        # background (never inline).
        coord._pattern_state = "empty"
        coord.subentry.subentry_id = "01ABC"
        coord.entry.async_create_background_task = MagicMock(
            side_effect=lambda hass, c, name: c.close()
        )
        out4 = asyncio.run(coord._async_pattern_adjust(stamps, res, nxt))
        assert out4 is res and coord._pattern_state == "filling"
        assert coord.entry.async_create_background_task.call_count == 1

        # test_the_learner_is_given_the_temperature_so_far_and_ahead (26 Dec
        # 2026: it had a place for it that nothing filled). Read once for
        # every load, joined to the forecast, moved to the sensor's own level.
        given = []

        def _keep(base, stamps, series, profile, **kw):
            given.append(kw["temps"])
            return list(base), {"pattern": "on", "weather": {"state": "on"}}

        coordinator_module.load_pattern.adapt_forecast = _keep
        coord.entry.options = {CONF_TEMPERATURE_SENSOR: "sensor.t"}
        coord.hass.data = {}
        coord.hass.states.is_state = MagicMock(return_value=False)
        coord._pattern_state, coord._pattern_grid_end = "ready", nxt
        history = temperature_history.history_for(coord.hass, "sensor.t")
        said = [(q + timedelta(hours=h), 20.0) for h in range(30)]
        coord._pattern_cache = None
        asyncio.run(coord._async_pattern_adjust(stamps, res, nxt, said))
        assert given == [None]  # its history is not read yet
        coord._pattern_cache = None
        history.end = q - timedelta(hours=1)
        history.past = {q - timedelta(hours=1, minutes=15): 24.0}
        coordinator_module.get_significant_states = MagicMock(
            side_effect=lambda hass, lo, hi, ids, **kw: {
                ids[0]: [_FakeState("24.0", q - timedelta(hours=1), "°C")]
            }
        )
        asyncio.run(coord._async_pattern_adjust(stamps, res, nxt, said))
        quarter = q + timedelta(minutes=15)
        temps = given[1]
        assert temps[quarter - timedelta(minutes=15)] == 24.0
        assert temps[quarter] == pytest.approx(24.0)  # joins what was read
        assert coord._pattern_cache[2]["weather"] == {"state": "on"}
        # Hours later the difference has faded towards what is usual.
        far = history.with_forecast(quarter, said, q + timedelta(days=2), 11)
        assert 20.0 < far[q + timedelta(hours=20)] < 20.5
        # Past the forecast's end an hour takes the same hour a day earlier.
        late = q + timedelta(hours=40)
        assert far[late] == pytest.approx(far[late - timedelta(days=1)], abs=0.3)
        # The days before the readings begin: hourly means on the quarter-hour
        # grid, less the loads marked part of this one.
        rows = {"sensor.x": 3.0, "sensor.car": 1.0}

        async def _means(sensor, start, end, *, convert_power=False):
            return [(q - timedelta(hours=5), rows[sensor])]

        coord._async_fetch_lts_history = _means
        coord.__class__ = type(
            "_Part", (_Coord,), {"_pattern_sub_meters": ["sensor.car"]}
        )
        early = asyncio.run(coord._async_pattern_older(q - timedelta(days=9), q))
        assert list(early.values()) == [2.0] * 4
        assert min(early) == q - timedelta(hours=5)
        # In °F, readings and forecasts are turned into °C.
        coord.hass.states.get = lambda _eid: SimpleNamespace(
            state="unknown", attributes={"unit_of_measurement": "°F"}
        )
        hot = temperature_history.celsius(coord.hass, "sensor.t", [(q, 86.0)])
        assert hot == [(q, pytest.approx(30.0))]
        # Switched off: the learner goes without.
        coord._pattern_cache = None
        coord.hass.states.is_state = MagicMock(return_value=True)
        asyncio.run(coord._async_pattern_adjust(stamps, res, nxt, said))
        assert given[2] is None
    finally:
        coordinator_module.load_pattern.adapt_forecast = real_adapt

    # test_what_was_learned_outlives_a_restart (25 Dec 2026): the learner's
    # history and the away profile are both read in the background after a
    # start, and the model's bare forecast was planned on meanwhile. The last
    # finished forecast is held instead, whichever of the two is missing.
    from custom_components.nimbus_load import forecast_hold

    class _Disk:
        saved = None

        def async_delay_save(self, data_func, _delay):
            _Disk.saved = data_func()

        async def async_load(self):
            return _Disk.saved

    def _start(sensor="sensor.x", *, learner=True, away=None):
        """A coordinator just after a start: nothing in memory, neither built.
        `away` is the home/away entity, for a load that has one."""
        c = _bare()
        c.__class__ = type(
            "_C",
            (_Coord,),
            {
                "_load_sensor": sensor,
                "_pattern_eligible": learner,
                "_occupancy_entity": away,
            },
        )
        c.hass.data = {}
        c.subentry.subentry_id = "01ABC"
        c._pattern_state, c._pattern_cache = "empty", None
        c._occupancy = c._hold_quarter = c._held_from = None
        return c

    def _finish(c, at, first, model, preds):
        grid = [at] + [first + timedelta(minutes=15 * k) for k in range(3)]
        return asyncio.run(c._async_hold_forecast(grid, model, preds, at))

    quarter = timedelta(minutes=15)
    made = q + timedelta(minutes=3)
    bare = PredictionResult([9.0] * 4, [8.5] * 4, [9.5] * 4)  # the model alone
    learned = [2.0, 2.0, 3.0, 4.0]  # now, then q+15, q+30, q+45
    real_store = forecast_hold._store
    forecast_hold._store = lambda _hass, _data: _Disk()
    try:
        before = _start(away="person.x")
        # The learner is there, the away profile isn't yet: not kept.
        before._pattern_state = "ready"
        before._pattern_cache = (q, [1.0], {"pattern": "on"})
        assert _finish(before, made, q + quarter, bare, learned) == (bare, learned)
        assert _Disk.saved is None
        before._occupancy = {"kept": True}
        assert _finish(before, made, q + quarter, bare, learned) == (bare, learned)
        assert _Disk.saved["01ABC"]["values"] == [2.0, 3.0, 4.0]
        assert before._pattern_attr() == {"pattern": "on"}

        # Restarted 15 minutes later: held by the clock, not by position. The
        # step past its end takes the last value (there is no day before).
        for after in (_start(), _start(learner=False, away="person.x")):
            result, preds = _finish(after, made + quarter, q + 2 * quarter, bare, [9.0])
            assert preds == result.values == [2.0, 3.0, 4.0, 4.0]
            assert result.model_lower == [1.5, 2.5, 3.5, 3.5]
            assert after._pattern_attr()["held_from"] == made.isoformat()
        # A calculation that failed for this quarter holds it too, from memory.
        before._pattern_cache = (q, [], {"pattern": "error"})
        _result, preds = _finish(before, made + quarter, q + 2 * quarter, bare, [9.0])
        assert preds == [2.0, 3.0, 4.0, 4.0]
        # So does a learner that is reading its history again (a sub-meter was
        # added), whatever it worked out before.
        before._pattern_state = "filling"
        before._pattern_cache = (q, [1.0], {"pattern": "on"})
        _result, preds = _finish(before, made + quarter, q + 2 * quarter, bare, [9.0])
        assert preds == [2.0, 3.0, 4.0, 4.0]
        # Past its end, the same time a day earlier.
        day = {**_Disk.saved["01ABC"], "values": [float(k) for k in range(96)]}
        c = _start()
        c.hass.data = {"nimbus_load": {"forecast_hold": {"01ABC": day}}}
        far = q + quarter + timedelta(hours=24, minutes=30)
        got = asyncio.run(
            forecast_hold.async_held(c.hass, "01ABC", "sensor.x", [far], made)
        )
        assert got == ([2.0], made)

        # Nothing usable: the model's own forecast, exactly as before.
        def _bare_forecast(c, at):
            out = _finish(c, at, at, bare, bare.values)
            return out == (bare, bare.values) and c._held_from is None

        assert _bare_forecast(_start(), made + timedelta(hours=6) + quarter)
        # The household picks the longest: past it the model's own is used.
        for chosen, longest in (
            ("10_minutes", 10),
            ("30_minutes", 30),
            ("1_hour", 60),
            ("3_hours", 180),
            ("6_hours", 360),
            ("unavailable", 360),  # its setting isn't restored yet
        ):

            def _chose(at, chosen=chosen):
                c = _start()
                c.hass.states = SimpleNamespace(
                    get=lambda e: (
                        SimpleNamespace(state=chosen)
                        if e == "select.nimbus_forecast_hold_time"
                        else None
                    )
                )
                return _bare_forecast(c, at)

            past = made + timedelta(minutes=longest) + quarter
            assert _chose(past), chosen
            assert not _chose(past - timedelta(seconds=1)), chosen
        assert _bare_forecast(_start("sensor.y"), made + quarter)
        # A load nothing adjusts is left alone, and never kept.
        assert _bare_forecast(_start(learner=False), made + quarter)
        good = _Disk.saved["01ABC"]
        for broken in (
            None,
            {"01ABC": {"sensor": "sensor.x"}},
            {"01ABC": {**good, "values": [1.0, float("nan")]}},
        ):
            _Disk.saved = broken
            assert _bare_forecast(_start(), made + quarter)
    finally:
        forecast_hold._store = real_store

    # test_the_learner_follows_a_new_usage_pattern (13 Dec 2026). Synthetic:
    # 20 days at 1.3 kW overnight, then three nights at 2.7 kW (guests, heat,
    # anything). A model still saying 1.3 kW is pulled most of the way up;
    # nothing at or after the forecast start is read; with too little history
    # the model's forecast comes back unchanged; and a sub-meter (a car
    # charger inside the total) that is charging now carries on.
    from custom_components.nimbus_load.ml import pattern as P

    step = timedelta(minutes=15)
    origin = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)  # 20:00 at UTC+10
    first = origin - timedelta(days=23)

    def _night(t):
        return (t.hour + 10) % 24 < 6  # 00:00-06:00 at UTC+10

    grid = {}
    t = first
    while t < origin + timedelta(days=1):
        hot = t >= origin - timedelta(days=3)
        grid[t] = (2.7 if hot else 1.3) if _night(t) else 1.8
        t += step
    stamps = [origin + step * k for k in range(48)]
    base = [1.3 if _night(s) else 1.8 for s in stamps]

    def _profile(ts):
        return 1.3 if _night(ts) else 1.8

    past = {k: v for k, v in grid.items() if k < origin}
    out, info = P.adapt_forecast(base, stamps, past, _profile)
    nights = [o for o, s in zip(out, stamps, strict=True) if _night(s)]
    assert info["pattern"] == "on"
    assert sum(nights) / len(nights) > 2.2  # 1.3 from the model alone
    same, _ = P.adapt_forecast(base, stamps, grid, _profile)  # future values present
    assert same == out
    short = {k: v for k, v in past.items() if k >= origin - timedelta(days=1)}
    assert P.adapt_forecast(base, stamps, short, _profile)[0] == base

    charger = {k: 0.0 for k in past}
    for d in (3, 6, 9):  # earlier charges lasted four hours
        for k in range(16):
            charger[origin - timedelta(days=d) - step * (k + 1)] = 10.0
    for k in range(8):  # charging at 10 kW for the last two hours
        charger[origin - step * (k + 1)] = 10.0
    total = {k: v + charger[k] for k, v in past.items()}
    with_sub, _info2 = P.adapt_forecast(
        base, stamps, total, _profile, sub_meters={"charger": charger}
    )
    # The running charge carries on for about the two hours a typical one has
    # left, then stops.
    assert with_sub[6] > base[6] + 5.0
    assert with_sub[12] < base[12] + 2.0
    assert len(with_sub) == len(base)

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
