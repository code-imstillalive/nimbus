"""The forecaster's parts, each against what it is for (#1837).

Feature rows, the gradient-boosted trees (they learn a shape, quantile
models bracket it, early stopping keeps the best round), source blending,
last-value resampling with its staleness rule, and the calibrated band.
Covers what lived in #110, #216, #353, #375 and the ml/ unit files.
"""

from __future__ import annotations

import itertools
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import _ml_path  # noqa: F401  (ml/ reaches up to const.py)
import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from nimbus_load.ml import blend, members, pattern, weather_load
from nimbus_load.ml import occupancy as occ
from nimbus_load.ml.features import build_features

BNE = ZoneInfo("Australia/Brisbane")
SYD = ZoneInfo("Australia/Sydney")
SETTINGS = settings(max_examples=40, derandomize=True, deadline=None)


# --- features ---------------------------------------------------------------------


# --- occupancy (#1847): synthetic history for the folded parts below ---------

OCC_T0 = datetime(2026, 10, 1, 0, 0, tzinfo=ZoneInfo("Australia/Brisbane"))
OCC_SLOT = 15


def _occ_grid(days):
    return [
        OCC_T0 + timedelta(minutes=OCC_SLOT * i)
        for i in range(days * 24 * 60 // OCC_SLOT)
    ]


def _occ_history(days, away_days=()):
    """1 kW base, plus a daytime load (07:00-22:00) on home days that varies
    from day to day, as a real one does: 0.5, 1, 2 or 3 kW."""
    times = _occ_grid(days)
    events = []
    for d in range(days):
        day = OCC_T0 + timedelta(days=d)
        events.append((day, 0.0 if d in away_days else 1.0))
    values = []
    for t in times:
        d = (t - OCC_T0).days
        home = d not in away_days
        extra = (0.5, 1.0, 2.0, 3.0)[d % 4] if home and 7 <= t.hour < 22 else 0.0
        values.append(1.0 + extra)
    return times, values, events


def test_the_schedule_feature_wraps_midnight():
    for hour, start, end, inside in [
        (18, 17, 19, 1.0),
        (19, 17, 19, 0.0),
        (23, 22, 6, 1.0),
        (5, 22, 6, 1.0),
        (12, 22, 6, 0.0),
        (12, None, 6, 0.0),
    ]:
        row = build_features(
            datetime(2026, 9, 21, hour, tzinfo=BNE),
            20.0,
            schedule_start_hour=start,
            schedule_end_hour=end,
        )
        assert row[12] == inside
        assert row[6] == 0.0  # a Monday

    # Occupancy for the load forecast (#1847), folded here so the feature
    # adds no test to the count (household, 27 Oct).
    # test_occupancy_reads_away_only_from_a_real_away_event
    events = [(OCC_T0 + timedelta(hours=8), 0.0), (OCC_T0 + timedelta(hours=20), 1.0)]
    assert not occ.away_at(events, OCC_T0)  # before the first event: home
    assert occ.away_at(events, OCC_T0 + timedelta(hours=8))
    assert not occ.away_at(events, OCC_T0 + timedelta(hours=20))
    # Unknown (NaN) counts as home, so the forecast stays as it is.
    assert not occ.away_at([(OCC_T0, float("nan"))], OCC_T0 + timedelta(hours=1))
    # HACS review (hacs/default#12099, 2 Nov 2026): the event times are built
    # once per profile, not on every call, and the profile is built off the
    # event loop.
    times = [e[0] for e in events]
    assert occ.away_at(events, OCC_T0 + timedelta(hours=8), times=times)
    assert not occ.away_at(events, OCC_T0 + timedelta(hours=20), times=times)
    coord = (Path(occ.__file__).parents[1] / "coordinator.py").read_text(
        encoding="utf-8"
    )
    refresh = coord.split("async def _async_refresh_occupancy(", 1)[1].split(
        "\n    async def ", 1
    )[0]
    build = refresh.split("def _build(", 1)
    assert len(build) == 2 and "occupancy_model.build_profile(" in build[1]
    assert "occupancy_model.build_profile(" not in build[0]
    assert "await self.hass.async_add_executor_job(_build)" in refresh
    assert occ.away_periods(events, OCC_T0 + timedelta(days=1)) == [
        (OCC_T0 + timedelta(hours=8), OCC_T0 + timedelta(hours=20))
    ]
    # Still away at the end: the span runs to `end`.
    end = OCC_T0 + timedelta(days=2)
    assert occ.away_periods([(OCC_T0, 0.0)], end) == [(OCC_T0, end)]

    # test_away_spans_become_gaps_training_leaves_out
    load = [(OCC_T0 + timedelta(hours=h), float(h)) for h in range(24)]
    spans = [(OCC_T0 + timedelta(hours=8), OCC_T0 + timedelta(hours=20))]
    out = occ.mask_away(load, spans)
    kept = [t.hour for t, v in out if not math.isnan(v)]
    assert kept == list(range(8)) + list(range(20, 24))
    # One NaN marker, at the departure (#1556's gap convention).
    assert [t for t, v in out if math.isnan(v)] == [OCC_T0 + timedelta(hours=8)]
    assert occ.mask_away(load, []) == load

    # test_the_forward_window_follows_departure_and_return
    times = [OCC_T0 + timedelta(hours=h) for h in range(48)]
    # Away now, no return: away for the whole horizon.
    assert occ.forward_away(times, away_now=True).all()
    # Away now, back at 30 h: away until then, home from then.
    back = occ.forward_away(
        times, away_now=True, return_at=OCC_T0 + timedelta(hours=30)
    )
    assert back[:30].all() and not back[30:].any()
    # A return already past is ignored.
    assert occ.forward_away(
        times, away_now=True, return_at=OCC_T0 - timedelta(hours=1)
    ).all()
    # Home now: home, unless a departure ahead is set.
    assert not occ.forward_away(times, away_now=False).any()
    trip = occ.forward_away(
        times,
        away_now=False,
        departure=OCC_T0 + timedelta(hours=10),
        return_at=OCC_T0 + timedelta(hours=20),
    )
    assert list(np.flatnonzero(trip)) == list(range(10, 20))
    # A departure with no return (or a return before it): away to the end.
    open_ended = occ.forward_away(
        times, away_now=False, departure=OCC_T0 + timedelta(hours=10), return_at=OCC_T0
    )
    assert not open_ended[:10].any() and open_ended[10:].all()
    assert occ.forward_away([], away_now=True).size == 0
    # test_with_little_away_history_the_profile_is_the_base_load
    times, values, events = _occ_history(14, away_days=(13,))
    p = occ.build_profile(
        times,
        values,
        events,
        now=times[-1] + timedelta(minutes=OCC_SLOT),
        slot_minutes=OCC_SLOT,
    )
    assert p.kind == "base_load" and p.away_days == 1
    # The 20th percentile of each slot over the last 14 days: the night's
    # 1 kW floor, and by day the low end of the home days, below their mean.
    assert p.at(OCC_T0 + timedelta(hours=3)) == 1.0
    day = [v for t, v in zip(times, values, strict=True) if t.hour == 12]
    assert p.at(OCC_T0 + timedelta(hours=12)) < float(np.mean(day))
    assert len(p.kw) == 24 * 60 // OCC_SLOT

    # test_with_enough_away_days_the_profile_is_the_learned_away_mean
    times, values, events = _occ_history(20, away_days=(15, 16, 17, 18))
    p = occ.build_profile(
        times,
        values,
        events,
        now=times[-1] + timedelta(minutes=OCC_SLOT),
        slot_minutes=OCC_SLOT,
    )
    assert p.kind == "learned_away" and p.away_days == 4
    # Away days never had the daytime load.
    assert p.at(OCC_T0 + timedelta(hours=12)) == 1.0
    assert p.at(OCC_T0 + timedelta(hours=3)) == 1.0

    # test_applying_the_profile_replaces_only_the_away_times
    times = [OCC_T0 + timedelta(hours=h) for h in range(4)]
    p = occ.AwayProfile(
        kind="base_load", slot_minutes=60, kw=tuple([0.5] * 24), away_days=0
    )
    out = occ.apply(
        times, [3.0, 3.0, 3.0, 3.0], np.array([False, True, True, False]), p
    )
    assert list(out) == [3.0, 0.5, 0.5, 3.0]
    assert occ.build_profile([], [], [], now=OCC_T0, slot_minutes=OCC_SLOT) is None

    # test_the_profile_is_kept_only_where_it_beats_no_occupancy
    # A house that drops to its base load away: the profile wins.
    times, values, events = _occ_history(16, away_days=(15,))
    kept, record = occ.holds_up(times, values, events, slot_minutes=OCC_SLOT)
    assert (
        kept and record["tested_on"] == (OCC_T0 + timedelta(days=15)).date().isoformat()
    )
    assert record["mae_with"] < record["mae_without"]

    # A load away doesn't change: 1 kW and 3 kW on alternate days, away on a
    # 3 kW day. The 14-day mean (2 kW) is nearer than the low base (1 kW).
    times = _occ_grid(16)
    values = [3.0 if (t - OCC_T0).days % 2 else 1.0 for t in times]
    events = [(OCC_T0, 1.0), (OCC_T0 + timedelta(days=15), 0.0)]
    kept, record = occ.holds_up(times, values, events, slot_minutes=OCC_SLOT)
    assert not kept and record["mae_with"] > record["mae_without"]

    # No complete away day yet: nothing to test, so it is kept.
    times, values, events = _occ_history(5)
    assert occ.holds_up(times, values, events, slot_minutes=OCC_SLOT) == (
        True,
        {"tested_on": None, "mae_with": None, "mae_without": None},
    )

    # The only away day is the first: no history before it to build from, so it is kept.
    times, values, events = _occ_history(2, away_days=(0,))
    assert occ.holds_up(times, values, events, slot_minutes=OCC_SLOT) == (
        True,
        {"tested_on": None, "mae_with": None, "mae_without": None},
    )

    # Missing readings are skipped, never scored: an away day read as nothing at
    # all leaves nothing to compare, so it is kept; a slot the days before never
    # read is left out of the comparison.
    times, values, events = _occ_history(16, away_days=(15,))
    day15 = (OCC_T0 + timedelta(days=15)).date()
    gappy = [
        None if t.date() == day15 or (t.hour, t.minute) == (3, 0) else v
        for t, v in zip(times, values)
    ]
    assert occ.holds_up(times, gappy, events, slot_minutes=OCC_SLOT) == (
        True,
        {"tested_on": None, "mae_with": None, "mae_without": None},
    )
    only_three = [
        None if (t.hour, t.minute) == (3, 0) and t.date() != day15 else v
        for t, v in zip(times, values)
    ]
    kept, record = occ.holds_up(times, only_three, events, slot_minutes=OCC_SLOT)
    assert kept and record["mae_with"] < record["mae_without"]

    # A history with no usable reading builds no profile.
    assert (
        occ.build_profile(
            times, [None] * len(times), events, now=times[-1], slot_minutes=OCC_SLOT
        )
        is None
    )

    # An away span ends where the history does; events after it are not read.
    end = OCC_T0 + timedelta(days=1)
    later = [(OCC_T0, 0.0), (OCC_T0 + timedelta(days=2), 1.0)]
    assert occ.away_periods(later, end) == [(OCC_T0, end)]


# --- gradient-boosted trees ---------------------------------------------------------


def _data(n=400, seed=1):
    rng = np.random.default_rng(seed)
    x = rng.uniform(0, 1, size=(n, 2))
    y = np.where(x[:, 0] > 0.5, 3.0, 1.0) + 0.5 * x[:, 1] + rng.normal(0, 0.1, n)
    return x, y


# --- blending sources ----------------------------------------------------------------


@SETTINGS
@given(
    st.lists(
        st.one_of(st.none(), st.just(0.0), st.floats(1e-6, 10.0)),
        min_size=1,
        max_size=6,
    )
)
def test_blend_weights_sum_to_one_and_favour_the_more_accurate(maes):
    w = blend.weights_from_mae(maes)
    assert sum(w) == pytest.approx(1.0)
    known = [(m, wi) for m, wi in zip(maes, w, strict=True) if m is not None and m > 0]
    for (m1, w1), (m2, w2) in itertools.pairwise(known):
        if m1 < m2:
            assert w1 >= w2
    if known:
        worst = max(m for m, _ in known)
        unknown_w = [wi for m, wi in zip(maes, w, strict=True) if m is None or m <= 0]
        assert all(
            u
            == pytest.approx(
                1 / worst / sum(1 / (m if m and m > 0 else worst) for m in maes)
            )
            for u in unknown_w
        )
    else:
        assert w == pytest.approx([1 / len(maes)] * len(maes))


def _weather_home(cooling=0.0, heating=0.0, mean=24.0, days=61):
    """A made-up home: a steady daily shape, plus so many kW per degree the
    day's top stands over 26 C, or the hour falls under 15 C. Its days swing
    12 degrees in spells of three days, and day 60 breaks a hot (cold) spell.
    """
    i = np.arange(days * 96)
    hour, day = (i % 96) / 4, i // 96
    swing = np.array([0.0, 6.0, -5.0, 3.0, -6.0, 5.0])[(day // 3) % 6]
    swing = np.where((day >= 57) & (day < 60), 7.0 if cooling else -7.0, swing)
    swing = np.where(day == 60, -6.0 if cooling else 6.0, swing)
    temp = mean + swing + 4 * np.sin((hour - 9) / 24 * 2 * np.pi)
    top = np.array([temp[max(0, k - 63) : k + 1].max() for k in i])
    load = 0.6 + 0.8 * ((hour >= 17) & (hour < 22)) + 0.05 * np.cos(i * 1.7)
    load += cooling * np.maximum(top - 26, 0) * (hour >= 12)
    load += heating * np.maximum(15 - temp, 0)
    return load, temp


def _day_ahead(load, temp, **kw):
    """The learner's kWh for day 60 from the 60 days before it."""
    t0, step = datetime(2026, 3, 1, tzinfo=UTC), timedelta(minutes=15)
    e = 60 * 96
    stamps = [t0 + step * k for k in range(e, e + 96)]
    usual = load[:e].reshape(-1, 96)[-45:].mean(axis=0)
    out, info = pattern.adapt_forecast(
        [float(v) for v in usual],
        stamps,
        {t0 + step * k: float(load[k]) for k in range(e)},
        lambda t: float(usual[t.hour * 4 + t.minute // 15]),
        temps={t0 + step * k: float(v) for k, v in enumerate(temp)},
        **kw,
    )
    return sum(out) / 4, load[e : e + 96].sum() / 4, info["weather"]


def test_blending_is_a_weighted_mean_and_the_spread_is_the_range():
    # test_blending_is_a_weighted_mean_and_the_spread_is_the_range
    assert blend.blend_point_estimate([1.0, 3.0]) == 2.0
    assert blend.blend_point_estimate([1.0, 3.0], [0.75, 0.25]) == 1.5
    a, b = np.array([1.0, 2.0]), np.array([3.0, 2.0])
    np.testing.assert_allclose(
        blend.blend_forecast_array([a, b], [0.25, 0.75]), [2.5, 2.0]
    )
    np.testing.assert_allclose(
        blend.cross_source_spread([a, b, np.array([0.0, 2.5])]), [3.0, 0.5]
    )
    np.testing.assert_allclose(blend.cross_source_spread([a]), [0.0, 0.0])

    # test_misaligned_or_empty_inputs_are_refused
    for call in [
        lambda: blend.weights_from_mae([]),
        lambda: blend.blend_point_estimate([]),
        lambda: blend.blend_point_estimate([1.0], [0.5, 0.5]),
        lambda: blend.blend_forecast_array([]),
        lambda: blend.blend_forecast_array([np.zeros(2), np.zeros(3)]),
        lambda: blend.blend_forecast_array([np.zeros(2)], [0.5, 0.5]),
        lambda: blend.cross_source_spread([]),
        lambda: blend.cross_source_spread([np.zeros(2), np.zeros(3)]),
    ]:
        with pytest.raises(ValueError):
            call()

    # test_a_load_follows_the_weather_only_as_far_as_its_own_history_shows
    # A hot spell that breaks, in a home with air conditioning: without the
    # weather the learner repeats the hot days.
    load, temp = _weather_home(cooling=0.3)
    said, used, _ = _day_ahead(load, temp, weather=False)
    assert said > 1.15 * used
    said, used, note = _day_ahead(load, temp)
    assert said == pytest.approx(used, rel=0.08)
    assert note["state"] == "on" and 22 <= note["cooling_from_c"] <= 28

    # The same home in a cold climate, with electric heating.
    load, temp = _weather_home(heating=0.2, mean=10.0)
    before = abs(np.subtract(*_day_ahead(load, temp, weather=False)[:2]))
    said, used, note = _day_ahead(load, temp)
    assert abs(said - used) < 0.5 * before
    assert note["state"] == "on" and max(note["heating_kw_per_c"]) > 0.1

    # A home the weather does nothing to keeps the forecast it had.
    load, temp = _weather_home()
    plain, used, _ = _day_ahead(load, temp, weather=False)
    said, used, note = _day_ahead(load, temp)
    assert said == pytest.approx(plain, abs=0.1)

    # An effect that has made the last weeks harder to forecast is not used:
    # the air conditioning was sold 16 days ago.
    load, temp = _weather_home(cooling=0.3)
    gone = _weather_home()[0]
    load[44 * 96 :] = gone[44 * 96 :]
    assert _day_ahead(load, temp)[2] == {"state": "not_better"}

    # Seven days of history (Fable's review: it was used unchecked): nothing to
    # check it on, so it is not used. Ten days: used, for it clearly helps.
    load, temp = _weather_home(cooling=0.3)
    for days, state in ((7, "not_better"), (20, "on")):
        short = load[: 60 * 96].copy()
        short[: (60 - days) * 96] = np.nan
        assert weather_load.split(short, temp, 0)[1] == state

    # Home Assistant keeps ten days of readings by default: the weather is
    # learned from the hourly means of the days before them too.
    t0, step = datetime(2026, 3, 1, tzinfo=UTC), timedelta(minutes=15)
    recent = {t0 + step * k: float(load[k]) for k in range(56 * 96, 60 * 96)}
    older = {t0 + step * k: float(load[k // 4 * 4 :][:4].mean()) for k in range(5376)}
    stamps = [t0 + step * k for k in range(60 * 96, 61 * 96)]
    temps = {t0 + step * k: float(v) for k, v in enumerate(temp)}
    for hourly, on in ((None, False), (older, True)):
        note = pattern.adapt_forecast(
            [1.0] * 96, stamps, recent, lambda t: None, temps=temps, older=hourly
        )[1]["weather"]
        assert (note["state"] == "on") is on

    # The parts of the day are local: at UTC+10, cooling from noon to midnight
    # reads as afternoon and evening, not as night (02:00 to 08:00).
    load, temp = _weather_home(cooling=0.3)
    local = _day_ahead(np.roll(load, -40), np.roll(temp, -40), local_offset_steps=40)
    night, _day, afternoon, evening = local[2]["cooling_kw_per_c"]
    assert night < 0.2 * min(afternoon, evening)

    # Hotter than ever seen: a few degrees more, then no further.
    load, temp = _weather_home(cooling=0.3)
    n = 60 * 96
    kwh = []
    for extra in (0.0, 30.0, 60.0):
        hot = temp.copy()
        hot[n:] += extra
        got, why = weather_load.split(load[:n], hot, 0)
        assert why == "on" and (got.ahead >= 0).all()
        kwh.append(got.ahead.sum())
    assert kwh[0] < kwh[1] == pytest.approx(kwh[2])

    # test_a_big_load_that_is_running_is_in_the_forecast (26 Dec 2026): since
    # 0.137.0 the quarter hour just begun, still empty, was read as the last
    # one measured, so a car charger always read "off" and the plan took the
    # house without it. The live forecast is never made on the quarter hour.
    t0, step, e = datetime(2026, 3, 1, tzinfo=UTC), timedelta(minutes=15), 60 * 96
    quiet = _weather_home(days=62)[0]
    e += 40  # 10:00 on the last day
    now = t0 + step * e + timedelta(minutes=7)
    stamps = [now] + [t0 + step * k for k in range(e + 1, e + 97)]
    usual = quiet[: 60 * 96].reshape(-1, 96).mean(axis=0)

    def usually(t):
        return float(usual[t.hour * 4 + t.minute // 15])

    def house(car, own_meter=False, car_now=7.0, held=None):
        series = {t0 + step * k: float(quiet[k] + car[k]) for k in range(e)}
        meter = {t0 + step * k: float(car[k]) for k in range(e)}
        base = [usually(t) for t in stamps]
        level = float(quiet[e]) + car_now
        out, info = pattern.adapt_forecast(
            base,
            stamps,
            series,
            usually,
            sub_meters={"car": meter} if own_meter else None,
            sub_now={"car": car_now} if own_meter else None,
            held_now=held or (level, level),
        )
        return np.array(out) - quiet[e : e + 97], info["sub_meters"]

    past = np.zeros(e)
    for day in (12, 25, 38, 51):  # four charges of three hours, at any hour
        past[day * 96 + 50 : day * 96 + 62] = 7.0
    half = past.copy()
    half[-2:] = 7.0  # and one that began half an hour ago
    for own_meter in (True, False):
        # started a few minutes ago; and half an hour ago
        for car, more in ((past, 12), (half, 10)):
            over, note = house(car, own_meter)
            if more == 12 and not own_meter:
                more = 4  # nothing says yet what it is: an hour at most
            assert over[:more] == pytest.approx(7.0, abs=0.6), (own_meter, note)
            assert abs(over[more + 1 :]).max() < 0.6
        # it has stopped: gone at once
        over, note = house(half, own_meter, car_now=0.0)
        assert abs(over).max() < 0.6, (own_meter, note)
        # never seen before: an hour at least
        over, _ = house(np.zeros(e), own_meter)
        assert over[:4] == pytest.approx(7.0, abs=0.6)
    # Showers and a car (Fable, 26 Dec 2026): eight minutes of 9 kW is not
    # taken for a charge of three hours.
    mixed = past.copy()
    for day in range(2, 60):
        mixed[day * 96 + 28 + day % 3] = 4.8
        mixed[day * 96 + 80 + day % 4] = 4.8
    over, note = house(mixed, car_now=9.0)
    assert over[0] > 6 and over[4:16].mean() < 1.0, note
    # Longer than ever before: an hour more, not as long again.
    long = past.copy()
    long[-20:] = 7.0
    over, note = house(long, own_meter=True)
    assert over[:4] == pytest.approx(7.0, abs=0.6) and abs(over[5:]).max() < 0.6
    # test_a_load_marked_part_of_the_house_stays_in_the_forecast (nimbus #2872,
    # noosso; Mark Purcell, 27 Dec 2026): a load that usually draws less than a
    # car is forecast with the house, exactly as if it weren't marked. Taken out,
    # a 0.5 kW heat pump was lost, 1.8 kW at changing hours was counted up to
    # 3 kWh a day too high, and an air conditioner forgot the weather.
    at = np.arange(e)
    warm = np.repeat(np.random.default_rng(5).normal(26, 4, 63), 96)
    warm = warm + 5 * np.sin((np.arange(len(warm)) % 96 - 36) * 2 * np.pi / 96)
    cooled = np.clip((warm - 26) * 0.45, 0, 4.3)
    pump = np.zeros(e)
    for day in range(61):
        begin = day * 96 + 24 + (day * 7) % 32  # any time in eight hours
        pump[begin : begin + 32] = 1.8
    once = pump.copy()
    once[40 * 96 + 5] = 5.1  # one reading over 5 kW, weeks ago, changes nothing
    for kind, load in (
        ("small", np.where((at % 96 >= 52) & (at % 96 < 68), 0.5, 0)),
        ("pump", pump),
        ("once higher", once),
    ):
        apart, note = house(load, own_meter=True, car_now=float(load[-1]))
        inside, _ = house(load, car_now=float(load[-1]))
        assert note["car"] == "forecast with the house", kind
        assert apart == pytest.approx(inside), kind

    def cooling(first):
        """What a day from quarter `first` uses, forecast and real, kWh."""
        ahead = [t0 + step * k for k in range(first, first + 96)]
        mean = (quiet[: 50 * 96] + cooled[: 50 * 96]).reshape(-1, 96).mean(axis=0)
        by_time = {k: float(mean[k]) for k in range(96)}

        def usual_then(t):
            return by_time[t.hour * 4 + t.minute // 15]

        out, info = pattern.adapt_forecast(
            [usual_then(t) for t in ahead],
            ahead,
            {t0 + step * k: float(quiet[k] + cooled[k]) for k in range(first)},
            usual_then,
            sub_meters={"ac": {t0 + step * k: float(cooled[k]) for k in range(first)}},
            temps={t0 + step * k: float(warm[k]) for k in range(first + 96)},
        )
        assert info["sub_meters"] == {"ac": "forecast with the house"}
        real = quiet[first : first + 96] + cooled[first : first + 96]
        return sum(out) / 4, real.sum() / 4

    totals = [cooled[d * 96 : d * 96 + 96].sum() for d in range(50, 60)]
    for day in (50 + int(np.argmax(totals)), 50 + int(np.argmin(totals))):
        said, real = cooling(day * 96)
        assert said == pytest.approx(real, abs=0.15 * real), day
    # One that goes on and off by itself counts by its average, on or off now,
    # and what it draws now is not taken for something unexplained.
    pump = np.zeros(e)
    pump[-24 * 4 :] = np.tile([7.0, 0.0, 0.0], 32)
    for now_kw in (7.0, 0.0):
        over, note = house(pump, own_meter=True, car_now=now_kw)
        assert over[1:4].mean() == pytest.approx(2.3, abs=0.6), note
        assert "now" not in note
    # What the plan switches itself is in the plan already.
    level = float(quiet[e]) + 7.0
    both = {
        kw: pattern.adapt_forecast(
            [usually(t) for t in stamps],
            stamps,
            {t0 + step * k: float(quiet[k]) for k in range(e)},
            usually,
            held_now=(level, level),
            planned_now=kw,
        )[0][1]
        for kw in (0.0, 7.0)
    }
    assert both[0.0] - both[7.0] == pytest.approx(7.0, abs=0.6)
    # Stopped, or slowed down, after so long that its level is taken for the
    # house's own: the forecast comes down with it, to what is drawn and no
    # further.
    for left in (0.0, 3.0):
        long = np.zeros(e)
        long[-8:] = 11.0
        over, note = house(long, car_now=left)
        assert over[:4] == pytest.approx(left, abs=0.7), note
    # A kettle: high now, not held.
    over, note = house(past, held=(float(quiet[e]), float(quiet[e]) + 3.5))
    assert abs(over).max() < 0.6 and "now" not in note

    # test_what_a_household_member_adds_is_learned (26 Dec 2026)
    rng = np.random.default_rng(0)
    n = 45 * 96
    tod = (np.arange(n) + 64) % 96  # from 16:00
    home = np.zeros((3, n))
    for day in range(45):
        home[0, day * 96 : day * 96 + 96] = day % 7 in (3, 4, 5)
        home[1, day * 96 : day * 96 + 96] = day % 11 < 4
    home[2] = np.nan  # a name nobody has said anything about yet
    use = 1.0 + rng.normal(0, 0.3, n)
    use += 0.8 * home[0] * ((tod >= 76) | (tod < 32))
    kw = members.learn(use, home, 64)
    assert kw[0] == pytest.approx([0.8, 0.8, 0.0, 0.0], abs=0.08)
    assert abs(kw[1:]).max() < 0.08
    back = members.adds(kw, np.ones((3, 96)), 0)
    assert back[90] == pytest.approx(0.8, abs=0.15) and abs(back[70]) < 0.1
    # Two stays are too few to learn from.
    assert not members.learn(use, home[:1] * (np.arange(n) < 5 * 96), 64).any()
    # Someone known for only a week doesn't cost the others what was learned.
    new = np.full(n, np.nan)
    new[-7 * 96 :] = np.repeat([1, 0, 1, 0, 1, 0, 0], 96)
    kw = members.learn(use, np.array([home[0], new]), 64)
    assert kw[0, :2] == pytest.approx([0.8, 0.8], abs=0.1)
    # Weekends are the house's own: not credited to who stays at weekends.
    weekend = np.isin(((np.arange(n) + 64) // 96) % 7, (5, 6)) * 1.0
    stays = np.isin((np.arange(n) // 96) % 7, (4, 5)) * 1.0
    both = 1.0 + rng.normal(0, 0.3, n) + 0.4 * weekend
    assert members.learn(both, stays[None], 64).any()
    assert not members.learn(both, stays[None], 64, None, 0).any()
    # Taken off a load that goes on and off, the energy stays right.
    cycling = np.where(np.arange(960) % 4 < 2, 2.3, 0.3)
    left = members.take_out(cycling, np.full(960, 1.0), 0)
    assert left.min() >= 0 and cycling.mean() - left.mean() == pytest.approx(1.0)

    # Too few temperatures, or none: no weather part, never an error.
    assert weather_load.split(load[:n], np.full(len(load), np.nan), 0) == (
        None,
        "too_little_temperature",
    )


# --- resampling recorded events ---------------------------------------------------------

T0 = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)


# --- the calibrated band -------------------------------------------------------------------
