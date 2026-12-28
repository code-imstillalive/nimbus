"""The day-ahead forecast snapshot store (#937): what tomorrow's forecast
regret is scored against (#1837).

Today's published plan is captured once a day, per config entry, survives a
restart through Home Assistant's Store, keeps 35 days, and is served from a
cache only when exactly one entry is loaded. Covers what lived in #937's
stage files and the snapshot-store files.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from zoneinfo import ZoneInfo

import numpy as np
import pytest

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

fss = importlib.import_module("custom_components.nimbus_load.forecast_snapshot_store")

BNE = ZoneInfo("Australia/Brisbane")


class Disk:
    """Home Assistant's Store, kept in a dict that outlives the cache."""

    files: ClassVar[dict[str, dict]] = {}
    saves: ClassVar[list[str]] = []
    fail_load = False

    def __init__(self, hass, version, key):
        self.key = key

    async def async_load(self):
        if Disk.fail_load:
            raise OSError("disk")
        return Disk.files.get(self.key)

    async def async_save(self, data):
        Disk.saves.append(self.key)
        Disk.files[self.key] = data


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(Disk, "files", {})
    monkeypatch.setattr(Disk, "saves", [])
    monkeypatch.setattr(Disk, "fail_load", False)
    monkeypatch.setattr(fss, "Store", Disk)
    clock = {"now": datetime(2026, 9, 20, 15, 0, tzinfo=BNE)}
    monkeypatch.setattr(
        fss,
        "dt_util",
        SimpleNamespace(
            now=lambda: clock["now"], parse_datetime=datetime.fromisoformat
        ),
    )
    fss.reset_snapshot_cache()
    yield clock
    fss.reset_snapshot_cache()


def _hass(rows):
    state = None if rows is None else SimpleNamespace(attributes={"forecast": rows})
    return SimpleNamespace(
        states=SimpleNamespace(
            get=lambda eid: state if eid == fss._SOURCE_ENTITY else None
        )
    )


def _rows(start, n=4):
    return [
        {
            "time": (start + timedelta(minutes=30 * i)).isoformat(),
            "solar_kw": float(i),
            "load_kw": 1.0 + i,
        }
        for i in range(n)
    ]


def _run(coro):
    return asyncio.run(coro)


# --- The nightly record (energy_ledger.py, night_record.py) -----------------
# Called from the tests below: the suite's size is capped, so these are parts.

K = 1.0  # kWh the plan takes 1 % of this 100 kWh battery to deliver


def _night_plan(now, house=2.0, end_at=8):
    """17:00 to midnight sells 5 kW, then the battery covers the house until
    the sun does at `end_at`; charged from noon the next day."""
    rows, level = [], 90.0
    for i in range(34 * 2):
        t = now.replace(minute=0) + timedelta(minutes=30 * i)
        evening = t.hour >= 17
        dark = evening or t.hour < end_at
        sold = 5.0 if evening and i < 24 else 0.0
        battery = house + sold if dark else (-10.0 if 12 <= t.hour < 15 else 0.0)
        level = min(100.0, max(0.0, level - battery * 0.5 / K))
        rows.append(
            {
                "time": t.isoformat(),
                "hours": 0.5,
                "load_kw": house,
                "solar_kw": 0.0 if dark else 6.0,
                "grid_import_kw": 0.0,
                "grid_export_kw": sold,
                "battery_kw": battery,
                "soc_pct": level,
            }
        )
    return rows


def _hours(sold, house=2.0, unseen=0.0, loss=0.02):
    """15 measured hours; `unseen` kW feeds something no meter reads."""
    out = []
    for i in range(15):
        s = sold if i < 7 else 0.0
        out.append(
            {
                "house": house,
                "solar": 0.0,
                "grid_in": 0.0,
                "grid_out": s,
                "battery_out": (house + s) * (1 + loss) + unseen,
                "battery_in": 0.0,
                "cars_outside": 0.0,
            }
        )
    return out


def _the_ledger_accounts_for_every_kwh():
    ledger = importlib.import_module("custom_components.nimbus_load.energy_ledger")
    now = datetime(2026, 9, 20, 16, 30, tzinfo=BNE)
    plan = ledger.capture(_night_plan(now), now, 90.0)
    assert plan["start"][11:16] == "17:00" and plan["end"][8:16] == "21T08:00"
    assert (plan["house"], plan["grid_out"], plan["grid_in"]) == (30.0, 35.0, 0.0)
    # The start is the plan's own level at 17:00, the end its level at 08:00.
    assert plan["level_start"] == 90.0 and plan["level_end"] == 25.0
    # The nights the clocks change (26 Dec 2026: the hour that isn't there cut
    # the plan off, and the night was never recorded). Sydney, 14 and 16 hours.
    sydney = ZoneInfo("Australia/Sydney")
    for day, hours_long in (((2026, 10, 3), 14), ((2026, 4, 4), 16)):
        eve = datetime(*day, 16, 30, tzinfo=sydney)
        flat = _night_plan(datetime(*day, 16, 30, tzinfo=UTC))
        rows = [
            {
                **r,
                "time": (
                    eve.astimezone(UTC) + timedelta(minutes=30 * i - 30)
                ).isoformat(),
            }
            for i, r in enumerate(flat)
        ]
        night = ledger.capture(rows, eve, 90.0)
        begin, until = (datetime.fromisoformat(night[k]) for k in ("start", "end"))
        assert begin.hour == 17 and (until - begin) == timedelta(hours=15)
        assert until.hour == 8 + (1 if hours_long == 14 else -1)

    # A battery that charges ends the night, sun or not.
    early = [
        {**r, "battery_kw": -5.0} if "T03" <= r["time"][10:13] < "T08" else r
        for r in _night_plan(now)
    ]
    assert ledger.capture(early, now, 90.0)["end"][8:16] == "21T03:00"
    # No night: the horizon ends inside it, or the sun covers everything.
    assert ledger.capture(_night_plan(now)[:20], now, 90.0) is None
    sunny = [{**r, "solar_kw": 9.0, "battery_kw": 0.0} for r in _night_plan(now)]
    assert ledger.capture(sunny, now, 90.0) is None

    # A dark winter (#2895): the sun never covers the house, so the run goes on
    # through the day. The night is its dark hours and two of light either side.
    def winter(at, light=range(9, 16), covers=()):
        rows = _night_plan(at, end_at=17)
        for r in rows:
            hour = int(r["time"][11:13])
            r["solar_kw"] = 9.0 if hour in covers else 0.7 * (hour in light)
            if hour in covers:
                r["battery_kw"] = 0.0
        return ledger.capture(rows, at, 90.0)

    def hours_of(night):
        return night["start"][8:13], night["end"][8:13]

    noon = datetime(2026, 12, 27, 12, 30, tzinfo=BNE)
    assert hours_of(winter(noon)) == ("27T14", "28T11")
    # With no end in the plan at all, or one the next afternoon: the same night.
    assert hours_of(winter(noon, covers=(13, 14))) == ("27T15", "28T11")
    # Just before dawn it is the coming night, not the hour that is left.
    dawn = noon.replace(hour=6)
    assert hours_of(winter(dawn)) == ("27T14", "28T11")
    # Eighteen hours or fewer stay as they are, light and all.
    assert hours_of(winter(noon, covers=(11, 12, 13, 14, 15))) == ("27T16", "28T11")
    # No light at all (snow on the panels): nothing to go by, no known end.
    assert winter(noon, light=()) is None

    # A car in the plan: the published level mixes it with the home battery, and
    # the plan buys 14 kWh for it. The night is still the home battery's.
    home, ev, mixed = [], [], []
    for row in _night_plan(now):
        kw = 7.0 if row["time"][11:13] in ("01", "02") else 0.0
        at = {"time": row["time"]}
        home.append({**at, "soc_pct": row["soc_pct"]})
        ev.append({**at, "charge_kw": kw, "discharge_kw": 0.0, "soc_pct": 5.0})
        mixed.append(
            {
                **row,
                "soc_pct": 40.0,
                "battery_kw": row["battery_kw"] - kw,
                "grid_import_kw": kw,
            }
        )
    both = [{"name": "home", "forecast": home}, {"name": "car", "forecast": ev}]
    drive = ledger.capture(mixed, now, 40.0, both)
    assert (drive["start"], drive["end"]) == (plan["start"], plan["end"])
    assert (drive["level_start"], drive["level_end"]) == (90.0, 25.0)
    assert (drive["cars"], drive["grid_in"], plan["cars"]) == (14.0, 14.0, 0.0)
    # The car never came: nothing was bought, and that is all that changed.
    r = ledger.settle(
        drive, _hours(5.0), level_start=90.0, level_end=25.0, kwh_per_point=K
    )
    assert r["causes_kwh"]["house"] == 14.0 == r["miss_kwh"]
    assert r["causes_kwh"]["battery_and_losses"] == 0
    assert "the house and cars used less (+14.0)" in ledger.summary(r)
    # A battery whose forecast is missing leaves a gap, never a mixture.
    assert ledger.capture(mixed, now, 40.0, [both[0], {"name": "car"}]) is None

    def settled(hours, start=90.0, end=25.0, **kw):
        return ledger.settle(
            plan, hours, level_start=start, level_end=end, kwh_per_point=K, **kw
        )

    # Exactly as planned, but for 2 % conversion: named, not folded away.
    r = settled(_hours(5.0))
    assert r["miss_kwh"] == 0 and r["missing"] == []
    assert r["balance"]["remainder_kwh"] == 1.3  # 2 % of 65 kWh
    assert r["battery"]["kwh_per_point"] == 1.0
    assert "right to within half a kWh" in ledger.summary(r)

    # The house used 0.5 kW more and 0.2 kW more was sold. Bought 3 kWh.
    more = _hours(5.2, house=2.5)
    more[-1]["grid_in"], more[-1]["battery_out"] = 3.0, 0.0
    r = settled(more, end=19.1)
    assert r["miss_kwh"] == -8.9
    causes = r["causes_kwh"]
    assert causes["house"] == -7.5 and causes["export"] == -1.4
    # Whatever happened, the causes add up to the miss.
    assert abs(sum(causes.values()) - r["miss_kwh"]) < 0.02
    text = ledger.summary(r)
    assert "8.9 kWh worse" in text and "the house used more (-7.5)" in text

    # The Energy dashboard's counter reads 8 % more: said, never used.
    r = settled(_hours(5.0), counters={"grid_out": 37.8, "house": 30.2, "solar": None})
    assert r["real"]["grid_out"] == 35.0
    assert r["second_opinion"] == {
        "grid_out": {"meter_kwh": 35.0, "counter_kwh": 37.8, "percent": 8.0}
    }
    assert "export counter reads 8 % more" in ledger.summary(r)
    assert "second_opinion" not in settled(_hours(5.0), counters={"grid_out": 90.0})

    # A missing reading is named; nothing is worked out from a guess.
    gap = _hours(5.0)
    gap[3]["house"] = None
    r = settled(gap, end=None)
    assert r["missing"] == ["house", "battery_level"]
    assert "miss_kwh" not in r and "balance" not in r
    assert "missing: house, battery level" in ledger.summary(r)
    assert ledger.watch(r, []) == {"status": "not_measured"}

    # Energy no meter sees. Twenty ordinary nights with some noise first.
    past = []

    def night(**kw):
        r = settled(_hours(5.0, **kw))
        r["watch"] = ledger.watch(r, past)
        past.append(r)
        return r["watch"]

    seen = [
        night(unseen=0.01 * (i % 3), loss=0.02 + 0.001 * (i % 2)) for i in range(20)
    ]
    assert {w["status"] for w in seen} == {"learning", "normal"}
    assert seen[6]["status"] == "learning" and seen[7]["status"] == "normal"
    # A 0.1 kW load behind no meter: seen the first night, sure the second.
    first, second = night(unseen=0.11), night(unseen=0.11)
    assert (first["status"], first["kind"]) == ("check", "quiet_hours")
    assert second["status"] == "alert" and "100 W" in second["text"]
    # A meter that starts reading 2 % off moves the hours that export.
    del past[-2:]
    odd = [night(loss=0.045), night(loss=0.045)]
    assert [w["kind"] for w in odd] == ["exporting_hours"] * 2
    assert odd[1]["status"] == "alert" and "a meter is more likely" in odd[1]["text"]


def _a_night(miss, planned=20.0, reserve=5.0, ranged=True):
    """A recorded night that ended `miss` points from its plan; what is below the
    reserve was bought."""
    end = planned + miss
    bought = max(0.0, reserve - end)
    return {
        "plan": {"level_end": planned, "grid_in": 0.0},
        "real": {"level_end": max(end, reserve), "grid_in": bought * K},
        **({"range": {"reserve": reserve}} if ranged else {}),
    }


def _the_range_is_honest():
    nr = importlib.import_module("custom_components.nimbus_load.night_range")
    plan = {"level_end": 20.0, "grid_in": 0.0}

    def ask(nights, planned=plan, reserve=5.0):
        return nr.tonight(planned, nights, reserve=reserve, kwh_per_point=K)

    # Nothing to say yet, and it says so.
    early = ask([_a_night(1.0)] * 13)
    assert "level_low" not in early and "needs 14" in nr.sentence(early)

    # 8 in 10 means 8 in 10, on nights it has not seen, rough spell included.
    rng = np.random.default_rng(5)
    nights, held = [], []
    for i in range(400):
        spread = 9.0 if 200 <= i < 240 else 3.0
        said = ask(nights[-90:])
        night = _a_night(float(rng.normal(-1.0, spread)))
        night["range"] = nr.judge(said, night["real"], K)
        nights.append(night)
        held.append(night["range"].get("held"))
    assert held[13] is None and held[14] is not None
    assert 0.77 <= np.mean(held[14:]) <= 0.9
    assert np.mean(held[205:240]) >= 0.7  # five rough nights in, it has widened
    assert nr.track(nights) == {"held": sum(held[-30:]), "of": 30}

    # The same misses, the rough ones last or long ago: rough nights come
    # together, so the first is wider.
    calm, rough = (
        [_a_night(m) for m in (-3.0, 3.0) * 12],
        [_a_night(m) for m in (-9.0, 9.0, -9.0, 9.0, -9.0)],
    )
    wide, narrow = ask(calm + rough), ask(rough + calm)
    assert wide["position_high"] - wide["position_low"] > 1.8 * (
        narrow["position_high"] - narrow["position_low"]
    )

    # A car's night teaches nothing, is not judged, and gets no range itself.
    odd = _a_night(-40.0)
    odd["real"]["cars_outside"] = 20.0
    calm = [_a_night(0.0) for _ in range(20)]
    quiet = {"level_end": 20.0, "grid_in": 0.0}
    said = nr.tonight(quiet, calm, reserve=5.0, kwh_per_point=K)
    assert nr.tonight(quiet, [*calm, odd], reserve=5.0, kwh_per_point=K) == said
    assert nr.was_short(odd, K) is None
    assert "held" not in nr.judge(said, odd["real"], K)
    none = nr.tonight({**quiet, "cars": 9.0}, calm, reserve=5.0, kwh_per_point=K)
    assert "level_low" not in none and "charges a car" in nr.sentence(none)
    # Nights that keep ending lower take the range down with them.
    low = ask([_a_night(m) for m in (-4.0, -6.0) * 10])
    assert low["position_high"] < 20 and low["buying"] == "unlikely"
    # The level never shows below the reserve: what is missing is bought.
    bad = ask([_a_night(m) for m in (-22.0, -18.0) * 10])
    assert bad["level_low"] == bad["level_high"] == 5.0
    assert bad["may_buy_kwh"] == 7.0 and bad["buying"] == "more likely than not"
    assert "at its reserve, 5 %" in nr.sentence(bad)
    assert "7 kWh or more" in nr.sentence(bad)
    # A night is short by the reserve it had, not by tonight's.
    assert nr.was_short(_a_night(-16.0), K) and not nr.was_short(_a_night(-15.0), K)
    assert nr.was_short(_a_night(-16.0, ranged=False), K) is None


def _the_nightly_record_from_plan_to_store():
    """Frozen when the night starts, settled when it is over, kept on disk."""
    nr = importlib.import_module("custom_components.nimbus_load.night_record")
    disk, sent = {}, []

    class _Store:
        def __init__(self, hass, version, key):
            self.key = key

        async def async_load(self):
            return disk.get(self.key)

        def async_delay_save(self, data_func, _delay):
            disk[self.key] = data_func()

        async def async_save(self, data):
            disk[self.key] = data

    clock = {"now": datetime(2026, 9, 20, 15, 30, tzinfo=BNE)}
    evening = clock["now"].replace(hour=16)
    plan = {"rows": _night_plan(evening)}
    config = {
        "solver_battery_capacity_kwh": 100.0,
        "solver_battery_soh_percent": 100.0,
        "solver_efficiency_percent": 100.0,
        "solver_battery_power_positive_is_charge": False,
        "solver_grid_meter_positive_is_import": True,
        "solver_battery_min_soc_percent": 5.0,
        "solver_battery_reserve_percent": 10.0,
        "solver_battery_reserve_release_price": 0.3,
        "solver_battery_reserve_start_hour": 0.0,
        "solver_battery_reserve_end_hour": 6.0,
    }
    states = {
        nr._PLAN: lambda: SimpleNamespace(
            attributes={"forecast": plan["rows"], "batteries": plan.get("batteries")}
        ),
        nr._CONFIG: lambda: SimpleNamespace(attributes=config),
    }
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda e: states[e]() if e in states else None)
    )
    car = SimpleNamespace(
        subentry_type=nr.SUBENTRY_TYPE_BATTERY_PARTICIPANT,
        data={
            nr.CONF_BATTERY_PARTICIPANT_POWER_SENSOR: "sensor.car",
            nr.CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE: True,
        },
    )
    entry = SimpleNamespace(
        entry_id="E1",
        subentries={},
        options={
            nr.CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR: "sensor.house",
            nr.CONF_SOLVER_SOLAR_POWER_SENSOR: "sensor.solar",
            nr.CONF_SOLVER_BATTERY_POWER_SENSOR: "sensor.battery",
            nr.CONF_GRID_SENSOR: "sensor.grid",
            nr.CONF_SOLVER_BATTERY_SOC_SENSOR: "sensor.level",
        },
    )
    start = evening.replace(hour=17, minute=0)
    power = {}

    def meters(car_kw=0.0):
        """5-minute means: the plan, plus a car charging 01:00 to 03:00."""
        power.clear()
        for i in range(-6, 15 * 12 + 1):
            t = start + timedelta(minutes=5 * i)
            sold = 5.0 if 0 <= i < 84 else 0.0
            c = car_kw if 96 <= i < 120 else 0.0
            m = max(i + 0.5, 0)  # the middle of the 5 minutes
            level = 90.0 - (7.0 * min(m, 84) + 2.0 * max(m - 84, 0)) / 12
            for name, v in (
                ("house", 2.0),
                ("solar", 0.0),
                ("battery", 2.0 + sold + c),
                ("grid", -sold),
                ("level", level),
                ("car", c),
            ):
                power.setdefault(f"sensor.{name}", {})[int(t.timestamp())] = v

    async def statistics(_hass, ids, _a, _b, period, _kind):
        if period == "hour":  # the Energy dashboard's counters
            return {s: {i: 5.6 if i < 7 else 0.0 for i in range(15)} for s in ids}
        return {s: power[s] for s in ids if s in power}

    async def prefs(_hass):
        return {"energy_sources": [{"type": "grid", "stat_energy_to": "sensor.sold"}]}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(nr, "Store", _Store)
        patch.setattr(nr, "_async_statistics", statistics)
        patch.setattr(nr, "_async_energy_prefs", prefs)
        patch.setattr(nr, "_announce", lambda _h, e: sent.append(e))
        patch.setattr(
            nr,
            "dt_util",
            SimpleNamespace(
                now=lambda: clock["now"], as_utc=lambda t: t, as_local=lambda t: t
            ),
        )
        nr.reset_night_record()

        def solve(at):
            clock["now"] = at
            _run(nr.async_after_solve(hass, entry))
            return disk.get("nimbus_load_E1_night_record")

        meters()
        assert solve(start - timedelta(minutes=80)) is None  # too early
        assert solve(start - timedelta(minutes=20))["pending"]["house"] == 30.0
        plan["rows"] = _night_plan(evening, house=2.2)
        assert solve(start - timedelta(minutes=2))["pending"]["house"] == 33.0
        # On: what later solves plan for the same night is not what was promised.
        plan["rows"] = _night_plan(evening, house=9.0)
        nr.reset_night_record()  # and a restart in the night loses nothing
        assert solve(start + timedelta(hours=5))["pending"]["house"] == 33.0
        end = start + timedelta(hours=15)
        assert solve(end + timedelta(minutes=5))["pending"] is not None
        kept = solve(end + timedelta(minutes=11))
        assert kept["pending"] is None and len(kept["nights"]) == 1
        night = nr.nights("E1")[-1]
        assert night["real"]["house"] == 30.0 and night["real"]["grid_out"] == 35.0
        assert night["causes_kwh"]["house"] == 3.0
        assert night["balance"]["remainder_kwh"] == 0
        assert abs(night["battery"]["kwh_per_point"] - 1.0) < 0.003
        assert night["second_opinion"]["grid_out"]["percent"] == 12.0
        # Said before the night, and judged after it.
        assert sent == ["E1"] * 2 and night["range"]["needs"] == 14
        assert nr.tonight("E1") == {}
        # The night ends at 08:00: the reserve until 06:00 still decides, one
        # until 05:00 doesn't, nor one that is never released.
        assert nr._reserve(hass, end) == 10.0
        config["solver_battery_reserve_end_hour"] = 5.0
        assert nr._reserve(hass, end) == 5.0
        config["solver_battery_reserve_end_hour"] = 0.0  # all day
        assert nr._reserve(hass, end) == 10.0
        config["solver_battery_reserve_release_price"] = 0.0
        assert nr._reserve(hass, end) == 5.0
        assert night["summary"] and night["watch"]["status"] == "learning"

        # A car that doesn't say which side of the house meter it is on is
        # taken the way the night balances.
        entry.subentries = {"c": car}
        hours, _levels, derived = _run(nr._async_readings(hass, entry, start, end))
        assert sum(h["cars_outside"] for h in hours) == 0 and not derived
        meters(car_kw=7.0)
        hours, _levels, _derived = _run(nr._async_readings(hass, entry, start, end))
        assert round(sum(h["cars_outside"] for h in hours), 3) == 14.0
        # A car feeding the house and the grid is a source, like the sun
        # (nimbus-issues #43): left out, the night doesn't balance.
        meters(car_kw=-7.0)
        for metering in (None, nr.PARTICIPANT_CHARGER_METERING_OUTSIDE):
            car.data[nr.CONF_BATTERY_PARTICIPANT_CHARGER_METERING] = metering
            hours, _levels, _d = _run(nr._async_readings(hass, entry, start, end))
            assert round(sum(h["cars_outside"] for h in hours), 3) == -14.0
            left = sum(nr.ledger.remainder_of(h) for h in hours)
            assert abs(left) < 0.01
        # One car, two chargers: what the one inside the meter took is in the
        # house's reading already.
        meters(car_kw=7.0)
        power["sensor.wallbox"] = dict(power["sensor.car"])
        car.data[nr.CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR] = "sensor.wallbox"
        hours, _levels, _d = _run(nr._async_readings(hass, entry, start, end))
        assert round(sum(h["cars_outside"] for h in hours), 3) == 0.0
        del car.data[nr.CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR]
        meters(car_kw=-7.0)
        # Charging somewhere else is no part of this night.
        away = [(start, True), (start + timedelta(hours=9), False)]

        async def spans(*_a):
            return away

        patch.setattr(nr.car_home, "async_spans", spans)
        hours, _levels, _d = _run(nr._async_readings(hass, entry, start, end))
        assert round(sum(h["cars_outside"] for h in hours), 3) == -7.0
        # Five minutes not recorded: the rest keep their own time. It left at
        # half past, so 5 of that hour's 11 readings are from home, not 6.
        left_at = start + timedelta(hours=8, minutes=30)
        away[1] = (left_at, False)
        del power["sensor.car"][int((left_at - timedelta(minutes=20)).timestamp())]
        hours, _levels, _d = _run(nr._async_readings(hass, entry, start, end))
        assert round(sum(h["cars_outside"] for h in hours), 3) == -3.182
        del car.data[nr.CONF_BATTERY_PARTICIPANT_CHARGER_METERING]
        # Without a house meter, the house is what balances the rest.
        meters()
        del entry.options[nr.CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR]
        hours, _levels, derived = _run(nr._async_readings(hass, entry, start, end))
        assert derived and round(sum(h["house"] for h in hours), 3) == 30.0

        # With a car in the plan, the home battery's own level is what is kept.
        entry.subentries = {}
        disk.clear()
        nr.reset_night_record()
        rows = plan["rows"] = _night_plan(evening)
        idle = [{"time": r["time"], "soc_pct": 5.0} for r in rows]
        plan["batteries"] = [{"forecast": rows}, {"forecast": idle}]
        plan["rows"] = [{**r, "soc_pct": 40.0} for r in rows]
        assert solve(start - timedelta(minutes=2))["pending"]["level_end"] == 25.0
        plan["batteries"] = None

        # Readings that never come: waited for, then recorded as missing.
        plan["rows"] = _night_plan(evening)
        entry.subentries = {}
        disk.clear()
        nr.reset_night_record()
        solve(start - timedelta(minutes=2))
        soon = nr.tonight("E1")
        assert soon["nights"] == 0 and "No range yet" in soon["text"]
        assert soon["reserve"] == 5.0 and soon["track_record"] is None
        power.pop("sensor.grid")
        assert solve(end + timedelta(minutes=11))["pending"] is not None
        late = solve(end + timedelta(hours=3, minutes=1))["nights"][-1]
        assert "grid_in" in late["missing"] and "miss_kwh" not in late
        # And a broken read costs nothing.
        patch.setattr(nr.ledger, "capture", None)
        solve(start - timedelta(minutes=2))
        nr.reset_night_record()


# --- What the battery really gives (battery_curve.py, battery_learner.py) ----


def _battery_history(days, size=1.0, seed=3, grow_on=None, spoil=()):
    """Hourly means of a battery worth 1.2 kWh per 1 % above half full, 1.1 down
    to 20 % and 0.9 below, x `size`. A night sells, then runs the house."""
    rng = np.random.default_rng(seed)
    power, level = {}, {}
    first = datetime(2026, 7, 1, 12, tzinfo=BNE)
    for d in range(days):
        s = size * (1.5 if grow_on is not None and d >= grow_on else 1.0)
        soc, at = 100.0, first + timedelta(days=d)
        sell = float(rng.uniform(13, 15)) * s
        for h in range(24):
            kw = 0.0 if h < 5 else sell if h < 12 else 1.2 * s if h < 18 else -20.0 * s
            if d in spoil and h == 8:
                kw = 0.0  # the power sensor drops out for an hour
            real = sell if d in spoil and h == 8 else kw
            fine = []
            for _ in range(60):
                worth = s * (1.2 if soc >= 50 else 1.1 if soc >= 20 else 0.9)
                soc = min(100.0, max(1.0, soc - real / 60 / worth))
                fine.append(soc)
            hour = int((at + timedelta(hours=h)).timestamp())
            power[hour], level[hour] = kw, float(np.mean(fine))
    return power, level, first.date()


def _the_battery_is_learned_from_its_own_nights():
    bc = importlib.import_module("custom_components.nimbus_load.battery_curve")
    learner = importlib.import_module("custom_components.nimbus_load.battery_learner")

    def nights(days, **how):
        power, level, first = _battery_history(days, **how)
        return bc.find_nights(
            power, level, first, first + timedelta(days=days - 1), BNE
        )

    # Too few to say anything, then one number, then the shape.
    assert bc.learn(nights(2)) is None
    few = bc.learn(nights(8))
    assert not few.shaped and len(set(few.bands)) == 1
    full = nights(40)
    learned = bc.learn(full)
    low, middle, high = (1 / b for b in learned.bands)
    assert learned.shaped and learned.changed is None
    assert low < middle < high and abs(high - 1.2) < 0.05
    # It beats the best single number through the night, unseen nights only.
    one = float(np.median([n.points_per_kwh for n in full]))
    tested = bc.test_nights(full, one)
    assert np.mean([t.path for t in tested[-20:]]) < 0.6 * np.mean(
        [t.settings_path for t in tested[-20:]]
    )
    assert bc.half_width(tested) < 3 and bc.half_width(tested[:5]) is None

    # A dropped-out sensor teaches it nothing wrong.
    spoiled = nights(40, spoil=(22, 23, 24, 30, 35))
    typical = 1 / 1.1
    assert sum(bc.faulty(n, typical) for n in spoiled) == 5
    assert not any(bc.faulty(n, typical) for n in full)
    assert abs(1 / bc.learn(spoiled).bands[2] - high) < 0.03

    # Half as big again from night 30: known three nights later, dated right.
    grown = nights(36, grow_on=30)
    assert bc.learn(grown[:32]).changed is None
    after = bc.learn(grown[:33])
    assert after.changed == full[30].day and after.nights == 3
    assert abs(1 / after.bands[0] - 1.5 * 1.1) < 0.12

    # The Home Assistant side: from statistics to the sensor, once a day.
    power, level, _first = _battery_history(40)
    noon = datetime(2026, 7, 1, 12, tzinfo=BNE)
    clock = {"now": noon + timedelta(days=40, minutes=30)}
    asked, sent, tasks = [], [], []
    kept = {
        "sensor.battery": {t: -v for t, v in power.items()},  # positive charges
        "sensor.level": level,
        # 2 % is lost on the way; the grid meter counts selling as positive.
        "sensor.house": dict.fromkeys(power, 1.0),
        "sensor.grid": {t: 0.98 * v - 1.0 for t, v in power.items()},
    }

    async def statistics(_hass, ids, _a, _b, period, kind):
        asked.append((period, kind))
        return {s: kept[s] for s in ids if s in kept}

    async def job(func, *args):
        return func(*args)

    config = {
        "solver_battery_capacity_kwh": 100.0,
        "solver_battery_soh_percent": 100.0,
        "solver_efficiency_percent": 99.0,
        "solver_battery_power_positive_is_charge": True,
        "solver_grid_meter_positive_is_import": False,
    }
    hass = SimpleNamespace(
        states=SimpleNamespace(
            get=lambda e: (
                SimpleNamespace(attributes=config)
                if e == "sensor.nimbus_solver_config"
                else None
            )
        ),
        async_add_executor_job=job,
    )
    entry = SimpleNamespace(
        entry_id="E1",
        options={
            learner.CONF_SOLVER_BATTERY_POWER_SENSOR: "sensor.battery",
            learner.CONF_SOLVER_BATTERY_SOC_SENSOR: "sensor.level",
            learner.CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR: "sensor.house",
            learner.CONF_GRID_SENSOR: "sensor.grid",
        },
        async_create_background_task=lambda _h, coro, _name: tasks.append(coro),
    )

    def after_solve():
        learner.schedule(hass, entry)
        while tasks:
            _run(tasks.pop())
        return learner.result("E1")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(learner, "_async_statistics", statistics)
        patch.setattr(
            learner,
            "dt_util",
            SimpleNamespace(
                now=lambda: clock["now"], get_default_time_zone=lambda: BNE
            ),
        )
        patch.setattr(learner, "_announce", lambda _h, e: sent.append(e))
        learner.reset_battery_learner()
        assert learner.result("E1") == {}
        found = after_solve()
        assert found["status"] == "shape" and found["nights"] == 40
        assert found["arriving_share"] == 0.98
        assert found["kwh_per_point_low"] < found["kwh_per_point_high"]
        assert abs(found["kwh_per_point_planned"] - 0.995) < 0.001
        assert found["test"]["nights"] == 30
        assert found["test"]["learned_error"] < found["test"]["settings_error"]
        assert found["test"]["learned_closer"] > 25
        assert len(found["last_nights"]) == 14 and len(sent) == 1

        # Not again until the next noon.
        clock["now"] += timedelta(hours=20)
        after_solve()
        assert len(asked) == 1
        clock["now"] += timedelta(hours=4)
        after_solve()
        assert len(asked) == 2 and asked[0] == ("hour", "mean")

        # A meter that can't be right is no conversion loss.
        house = kept["sensor.house"]
        kept["sensor.house"] = dict.fromkeys(power, 9.0)
        learner.reset_battery_learner()
        assert after_solve()["arriving_share"] is None
        kept["sensor.house"] = house
        # No statistics is said, and asked for again an hour later.
        gone = kept.pop("sensor.level")
        learner.reset_battery_learner()
        assert after_solve() == {"status": "no_history"}
        kept["sensor.level"] = gone
        clock["now"] += timedelta(minutes=61)
        assert after_solve()["status"] == "shape"
        # Switched off it says so once and reads nothing; on, it learns at once.
        read, before = len(asked), hass.states.get
        hass.states.get = lambda e: (
            SimpleNamespace(state="off")
            if e == "switch.nimbus_battery_learning_enabled"
            else before(e)
        )
        sent.clear()
        assert after_solve() == after_solve() == {"status": "off"}
        assert (len(asked), len(sent)) == (read, 1)
        hass.states.get = before
        assert after_solve()["status"] == "shape"
        # Nothing set up, or a read that fails, costs no solve.
        del entry.options[learner.CONF_SOLVER_BATTERY_SOC_SENSOR]
        learner.reset_battery_learner()
        assert after_solve() == {"status": "not_set_up"}
        patch.setattr(learner, "_async_learn", None)
        learner.reset_battery_learner()
        assert after_solve() == {}
        clock["now"] = None  # nor does one that can't even be started
        learner.reset_battery_learner()
        assert after_solve() == {}
        learner.reset_battery_learner()


def test_todays_plan_is_captured_once_and_survives_a_restart(store):
    _the_range_is_honest()
    hass = _hass(_rows(store["now"]))
    assert _run(fss.async_capture_todays_snapshot(hass, "E1")) is True
    assert _run(fss.async_capture_todays_snapshot(hass, "E1")) is False  # once a day
    assert len(Disk.saves) == 1
    key = fss.day_key_for(store["now"])
    snap = fss.get_cached_snapshot(key)
    assert snap is not None
    fss.reset_snapshot_cache()  # a restart: only the disk remains
    assert fss.get_cached_snapshot(key) is None
    assert _run(fss.async_load_snapshot(hass, "E1", key)) == snap
    assert _run(fss.async_load_snapshot(hass, "E1", "1999-01-01")) is None
    _the_ledger_accounts_for_every_kwh()
    _the_battery_is_learned_from_its_own_nights()


@pytest.mark.parametrize(
    "rows",
    [
        None,
        [],
        [{"time": "not a time", "solar_kw": 1, "load_kw": 1}],
        [{"time": "2026-09-20T15:00:00+10:00"}],
        ["x"],
    ],
    ids=["no_entity", "no_rows", "bad_time", "no_values", "not_a_row"],
)
def test_nothing_usable_published_is_no_snapshot(store, rows):
    assert _run(fss.async_capture_todays_snapshot(_hass(rows), "E1")) is False
    assert Disk.saves == []


def test_a_failing_store_never_raises(store):
    Disk.fail_load = True
    hass = _hass(_rows(store["now"]))
    assert _run(fss.async_capture_todays_snapshot(hass, "E1")) is False
    assert _run(fss.async_load_snapshot(hass, "E1", "x")) is None
    _run(fss.async_ensure_snapshots_loaded(hass, "E1"))
    _the_nightly_record_from_plan_to_store()
