"""Keeps the nightly record (energy_ledger.py): freezes the plan as the night
begins, reads the meters when it is over, and stores what came of it.

* **The plan is the published one**, taken from the entity after each solve in
  the last hour and a quarter before the night, and frozen when it starts.
* **The meters are the ones the plan is made from** (the Solver's battery, solar
  and whole-house sensors and the grid meter), read as Home Assistant's own
  5-minute statistics, which weigh each reading by how long it held. A plain
  average of unevenly reported readings was up to 0.9 kW wrong.
* **The Energy dashboard's counters are the second opinion**, where there are
  any. They never replace a meter.
* **It changes no plan.** Nothing in the Solver reads it.
* **Never raises**, and writes a few times a night: a record-keeper must not
  cost a solve.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import car_home, night_range
from . import energy_ledger as ledger
from .const import (
    CONF_BATTERY_PARTICIPANT_CHARGER_METERING,
    CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR,
    CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE,
    CONF_BATTERY_PARTICIPANT_POWER_SENSOR,
    CONF_GRID_SENSOR,
    CONF_SOLVER_BATTERY_MIN_SOC_PERCENT,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_RESERVE_END_HOUR,
    CONF_SOLVER_BATTERY_RESERVE_PERCENT,
    CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE,
    CONF_SOLVER_BATTERY_RESERVE_START_HOUR,
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SWITCHBOARD_GRID_METER_SENSOR,
    DOMAIN,
    PARTICIPANT_CHARGER_METERING_INSIDE,
    PARTICIPANT_CHARGER_METERING_OUTSIDE,
    SUBENTRY_TYPE_BATTERY_PARTICIPANT,
)

_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATED = f"{DOMAIN}_night_record_{{}}"

_STORE_VERSION = 1
_SAVE_DELAY_SECONDS = 60
_PLAN = "sensor.nimbus_solver_battery_forecast"
_CONFIG = "sensor.nimbus_solver_config"

#: The plan is taken from this long before the night starts.
_CAPTURE_AHEAD = timedelta(minutes=75)
#: Home Assistant has compiled the last 5 minutes by then.
_SETTLE_AFTER = timedelta(minutes=10)
#: Readings still missing this long after the night: record it without them.
_GIVE_UP_AFTER = timedelta(hours=3)
_RETRY_EVERY = timedelta(minutes=10)
_SLOT = timedelta(minutes=5)
#: Of an hour's twelve 5-minute means, how many it needs.
_MIN_SLOTS = 10

_STORES: dict[str, Store[dict[str, Any]]] = {}
_CACHE: dict[str, dict[str, Any]] = {}
_RETRY_AT: dict[str, datetime] = {}


def _store_for(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    store = _STORES.get(entry_id)
    if store is None:
        store = Store(hass, _STORE_VERSION, f"{DOMAIN}_{entry_id}_night_record")
        _STORES[entry_id] = store
    return store


async def _async_state(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    state = _CACHE.get(entry_id)
    if state is None:
        stored = await _store_for(hass, entry_id).async_load()
        state = stored if isinstance(stored, dict) else {}
        state.setdefault("nights", [])
        state.setdefault("pending", None)
        _CACHE[entry_id] = state
    return state


async def async_ensure_loaded(hass: HomeAssistant, entry_id: str) -> None:
    """Make the stored nights readable by `nights()`. Never raises."""
    try:
        await _async_state(hass, entry_id)
    except Exception:
        _LOGGER.debug("Nimbus: nightly record not loaded", exc_info=True)


def nights(entry_id: str) -> list[dict[str, Any]]:
    """The recorded nights, oldest first."""
    return list((_CACHE.get(entry_id) or {}).get("nights") or [])


def tonight(entry_id: str) -> dict[str, Any]:
    """What to expect of the coming (or running) night, {} when none is near."""
    state = _CACHE.get(entry_id) or {}
    pending = state.get("pending") or {}
    expected = pending.get("range")
    if not expected:
        return {}
    return {
        "start": pending["start"],
        "end": pending["end"],
        "planned_level": pending["level_end"],
        **expected,
        "text": night_range.sentence(expected),
        "track_record": night_range.track(state.get("nights") or []),
    }


def reset_night_record() -> None:
    """Unload/test hook: module state must not leak between entries."""
    _STORES.clear()
    _CACHE.clear()
    _RETRY_AT.clear()


async def async_after_solve(hass: HomeAssistant, entry: Any) -> None:
    """Called after every solve that published a plan. Never raises."""
    try:
        now = dt_util.now()
        state = await _async_state(hass, entry.entry_id)
        pending = state["pending"]
        if pending is not None:
            start = datetime.fromisoformat(pending["start"])
            end = datetime.fromisoformat(pending["end"])
            if now >= end + _SETTLE_AFTER:
                await _async_settle(hass, entry, state, pending, start, end, now)
                return
            if now >= start:
                return  # frozen: the night is on
        plan = hass.states.get(_PLAN)
        rows = plan.attributes.get("forecast") if plan is not None else None
        if not isinstance(rows, list) or not rows:
            return
        captured = ledger.capture(
            rows,
            now,
            _number(plan.attributes.get("soc_pct")) if plan else None,
            plan.attributes.get("batteries") if plan else None,
        )
        if captured is None:
            return
        if datetime.fromisoformat(captured["start"]) - now > _CAPTURE_AHEAD:
            return
        captured["range"] = night_range.tonight(
            captured,
            state["nights"],
            reserve=_reserve(hass, datetime.fromisoformat(captured["end"])),
            kwh_per_point=_planned_kwh_per_point(hass),
        )
        changed = night_range.sentence(captured["range"]) != night_range.sentence(
            (pending or {}).get("range") or {}
        )
        state["pending"] = captured
        if changed:
            _announce(hass, entry.entry_id)
        _store_for(hass, entry.entry_id).async_delay_save(
            lambda: state, _SAVE_DELAY_SECONDS
        )
    except Exception:
        _LOGGER.debug("Nimbus: nightly record skipped", exc_info=True)


async def _async_settle(
    hass: HomeAssistant,
    entry: Any,
    state: dict[str, Any],
    pending: dict[str, Any],
    start: datetime,
    end: datetime,
    now: datetime,
) -> None:
    retry_at = _RETRY_AT.get(entry.entry_id)
    if retry_at is not None and now < retry_at:
        return
    _RETRY_AT[entry.entry_id] = now + _RETRY_EVERY
    hours, levels, derived = await _async_readings(hass, entry, start, end)
    counters = await _async_counters(hass, start, end)
    record = ledger.settle(
        pending,
        hours,
        level_start=levels[0],
        level_end=levels[1],
        kwh_per_point=_planned_kwh_per_point(hass),
        counters=counters,
    )
    if record["missing"] and now < end + _GIVE_UP_AFTER:
        return
    if pending.get("range"):
        record["range"] = night_range.judge(
            pending["range"], record["real"], _planned_kwh_per_point(hass)
        )
    if derived:
        # The house is what balances the rest, so nothing can be left over.
        record["house_worked_out"] = True
        record.pop("balance", None)
    record["watch"] = ledger.watch(record, state["nights"])
    record["summary"] = ledger.summary(record)
    updated = {
        "nights": [*state["nights"], record][-ledger.KEEP_NIGHTS :],
        "pending": None,
    }
    await _store_for(hass, entry.entry_id).async_save(updated)
    _CACHE[entry.entry_id] = updated
    _RETRY_AT.pop(entry.entry_id, None)
    _announce(hass, entry.entry_id)
    if (record["watch"] or {}).get("status") == "alert":
        _LOGGER.warning(
            "Nimbus: two nights running, %s. See sensor.nimbus_night_record",
            record["watch"]["text"],
        )


def _announce(hass: HomeAssistant, entry_id: str) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    async_dispatcher_send(hass, SIGNAL_UPDATED.format(entry_id))


def _number(value: Any) -> float | None:
    return ledger.number(value)


def _config(hass: HomeAssistant, entry: Any, key: str) -> Any:
    """A Solver setting as it is now: the dashboard's switch or number when it
    has one, else the option."""
    config = hass.states.get(_CONFIG)
    live = config.attributes.get(key) if config is not None else None
    return live if live is not None else entry.options.get(key)


def _planned_kwh_per_point(hass: HomeAssistant) -> float:
    """What the plan takes 1 % of the battery to deliver, kWh."""
    config = hass.states.get(_CONFIG)
    attrs = config.attributes if config is not None else {}
    capacity = _number(attrs.get("solver_battery_capacity_kwh")) or 0.0
    health = _number(attrs.get("solver_battery_soh_percent")) or 100.0
    round_trip = _number(attrs.get("solver_efficiency_percent")) or 95.0
    one_way = min(round_trip / 100.0, 0.999) ** 0.5
    return capacity * health / 100.0 * one_way / 100.0


def _reserve(hass: HomeAssistant, end: datetime) -> float:
    """The level a night ending then stops at: the overnight reserve where it is
    on and lasts until about then, else the battery's minimum."""
    config = hass.states.get(_CONFIG)
    attrs = config.attributes if config is not None else {}

    def of(key: str) -> float:
        return _number(attrs.get(key)) or 0.0

    lowest = of(CONF_SOLVER_BATTERY_MIN_SOC_PERCENT)
    reserve = of(CONF_SOLVER_BATTERY_RESERVE_PERCENT)
    if reserve <= lowest or of(CONF_SOLVER_BATTERY_RESERVE_RELEASE_PRICE) <= 0:
        return lowest
    first = of(CONF_SOLVER_BATTERY_RESERVE_START_HOUR)
    last = of(CONF_SOLVER_BATTERY_RESERVE_END_HOUR)
    if first == last:  # all day
        return reserve
    # Two hours' grace: it still decides where a night ending soon after it ends.
    local = dt_util.as_local(end)
    into = (local.hour + local.minute / 60 - first) % 24
    return reserve if into <= (last - first) % 24 + 2 else lowest


def _participants(entry: Any) -> tuple[list, list]:
    """The cars' power sensors as (sensor, positive is charge, settings):
    (outside the whole-house meter, not said)."""
    outside, unsaid = [], []
    for sub in (getattr(entry, "subentries", None) or {}).values():
        if sub.subentry_type != SUBENTRY_TYPE_BATTERY_PARTICIPANT:
            continue
        sensor = sub.data.get(CONF_BATTERY_PARTICIPANT_POWER_SENSOR)
        where = sub.data.get(CONF_BATTERY_PARTICIPANT_CHARGER_METERING)
        if sensor and sub.data.get(CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR):
            # What its charger inside the meter took comes off (_chargers).
            where = PARTICIPANT_CHARGER_METERING_OUTSIDE
        if not sensor or where == PARTICIPANT_CHARGER_METERING_INSIDE:
            continue
        row = (
            sensor,
            bool(sub.data.get(CONF_BATTERY_PARTICIPANT_POWER_POSITIVE_IS_CHARGE)),
            sub.data,
        )
        (outside if where == PARTICIPANT_CHARGER_METERING_OUTSIDE else unsaid).append(
            row
        )
    return outside, unsaid


def _chargers(cars: list) -> set[str]:
    """The chargers inside the meter that `cars` name, each once."""
    return {
        c
        for _s, _p, data in cars
        if (c := data.get(CONF_BATTERY_PARTICIPANT_METERED_CHARGER_SENSOR))
    }


async def _async_statistics(
    hass: HomeAssistant,
    ids: set[str],
    start: datetime,
    end: datetime,
    period: str,
    kind: str,
) -> dict[str, dict[int, float]]:
    """{statistic: {start as epoch seconds: value}}, in kW, kWh or %."""
    if not ids:
        return {}
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    raw = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.as_utc(start),
        dt_util.as_utc(end),
        ids,
        period,
        {"power": "kW", "energy": "kWh"},
        {kind},
    )
    out: dict[str, dict[int, float]] = {}
    for key, rows in raw.items():
        series = out.setdefault(key, {})
        for row in rows:
            value, when = _number(row.get(kind)), row.get("start")
            if value is None or when is None:
                continue
            series[int(when.timestamp() if hasattr(when, "timestamp") else when)] = (
                value
            )
    return out


async def _async_readings(
    hass: HomeAssistant, entry: Any, start: datetime, end: datetime
) -> tuple[list[dict[str, float | None]], tuple[float | None, float | None], bool]:
    """The night's clock hours in kWh, the battery level at its two ends, and
    whether the house had to be worked out from the rest."""

    def sensor(key: str) -> str | None:
        value = entry.options.get(key)
        return value if isinstance(value, str) and value else None

    house = sensor(CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR)
    solar = sensor(CONF_SOLVER_SOLAR_POWER_SENSOR)
    battery = sensor(CONF_SOLVER_BATTERY_POWER_SENSOR)
    grid = sensor(CONF_SWITCHBOARD_GRID_METER_SENSOR) or sensor(CONF_GRID_SENSOR)
    level = sensor(CONF_SOLVER_BATTERY_SOC_SENSOR)
    outside, unsaid = _participants(entry)
    ids = {s for s in (house, solar, battery, grid, level) if s}
    ids |= {s for s, _positive, _data in outside + unsaid} | _chargers(outside)
    home = {
        s: await car_home.async_spans(hass, data, start, end)
        for s, _positive, data in outside + unsaid
    }
    data = await _async_statistics(
        hass, ids, start - 6 * _SLOT, end + _SLOT, "5minute", "mean"
    )

    def timed(key: str | None, hour: datetime) -> list[tuple[int, float]] | None:
        """(which 5 minutes of the hour, value): one that is missing is left
        out, and the others keep their own time."""
        series = data.get(key or "") or {}
        first = int(hour.timestamp())
        got = [
            (i, series[first + 300 * i]) for i in range(12) if first + 300 * i in series
        ]
        return got if len(got) >= _MIN_SLOTS else None

    def slots(key: str | None, hour: datetime) -> list[float] | None:
        got = timed(key, hour)
        return None if got is None else [v for _i, v in got]

    def split(key: str | None, hour: datetime, positive: bool):
        """(kWh the positive way, kWh the other way) of a signed meter."""
        got = slots(key, hour)
        if got is None:
            return None, None
        up = sum(v for v in got if v > 0) / len(got)
        down = -sum(v for v in got if v < 0) / len(got)
        return (up, down) if positive else (down, up)

    def into(cars: list, hour: datetime) -> float:
        """What went into `cars` over the hour, kWh, less what came out of
        them (a car can feed the house or the grid), while they were here."""
        total = 0.0
        for key, positive, _settings in cars:
            got = timed(key, hour)
            if got is None:
                continue
            kwh = sum(
                v for i, v in got if car_home.was_here(home[key], hour + _SLOT * i)
            ) / len(got)
            total += kwh if positive else -kwh
        for key in _chargers(cars):
            total -= split(key, hour, True)[0] or 0.0
        return total

    battery_charge_positive = bool(
        _config(hass, entry, CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE)
    )
    import_positive = _config(hass, entry, CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT)
    import_positive = True if import_positive is None else bool(import_positive)

    hours: list[dict[str, float | None]] = []
    unsaid_kwh: list[float] = []
    count = round((end - start).total_seconds() / 3600)
    for i in range(count):
        hour = start + timedelta(hours=i)
        charged, given = split(battery, hour, battery_charge_positive)
        bought, sold = split(grid, hour, import_positive)
        sun = slots(solar, hour)
        used = slots(house, hour)
        unsaid_kwh.append(into(unsaid, hour))
        hours.append(
            {
                "house": sum(used) / len(used) if used else None,
                # No solar sensor is a house without solar, not a missing one.
                "solar": (max(0.0, sum(sun) / len(sun)) if sun else None)
                if solar
                else 0.0,
                "battery_out": given,
                "battery_in": charged,
                "grid_in": bought,
                "grid_out": sold,
                "cars_outside": into(outside, hour),
            }
        )

    derived = house is None
    if derived:
        for row in hours:
            row["house"] = 0.0
            left = ledger.remainder_of(row)
            row["house"] = None if left is None else max(0.0, left)
    elif sum(abs(v) for v in unsaid_kwh) > 0.5:
        # A car that doesn't say whether it is inside the house meter is taken
        # the way the night balances best.
        left = [ledger.remainder_of(row) for row in hours]
        if all(v is not None for v in left):
            total = sum(v or 0.0 for v in left)
            if abs(total - sum(unsaid_kwh)) < abs(total):
                for row, kwh in zip(hours, unsaid_kwh, strict=True):
                    row["cars_outside"] = (row["cars_outside"] or 0.0) + kwh

    def level_at(when: datetime) -> float | None:
        """The level at a moment: between the 5 minutes before and after it."""
        series = data.get(level or "") or {}
        at = int(when.timestamp())
        if at - 300 in series and at in series:
            return (series[at - 300] + series[at]) / 2
        for back in range(1, 7):
            if at - 300 * back in series:
                return series[at - 300 * back]
        return None

    return hours, (level_at(start), level_at(end)), derived


async def _async_energy_prefs(hass: HomeAssistant) -> dict[str, Any]:
    try:
        from homeassistant.components.energy.data import async_get_manager

        return dict((await async_get_manager(hass)).data or {})
    except Exception:  # noqa: BLE001 -- no Energy dashboard: no second opinion
        return {}


async def _async_counters(
    hass: HomeAssistant, start: datetime, end: datetime
) -> dict[str, float | None]:
    """The night by the Energy dashboard's counters, kWh, where it has them."""
    prefs = await _async_energy_prefs(hass)
    sources = prefs.get("energy_sources") or []
    found: dict[str, list[str]] = {}

    def add(term: str, statistic: Any) -> None:
        if isinstance(statistic, str) and statistic:
            found.setdefault(term, []).append(statistic)

    for source in sources:
        kind = source.get("type")
        if kind == "solar":
            add("solar", source.get("stat_energy_from"))
        elif kind == "battery":
            add("battery_out", source.get("stat_energy_from"))
            add("battery_in", source.get("stat_energy_to"))
        elif kind == "grid":
            add("grid_in", source.get("stat_energy_from"))
            add("grid_out", source.get("stat_energy_to"))
            for flow in source.get("flow_from") or []:
                add("grid_in", flow.get("stat_energy_from"))
            for flow in source.get("flow_to") or []:
                add("grid_out", flow.get("stat_energy_to"))
    data = await _async_statistics(
        hass, {s for ids in found.values() for s in ids}, start, end, "hour", "change"
    )
    count = round((end - start).total_seconds() / 3600)
    out: dict[str, float | None] = {}
    for term, ids in found.items():
        whole = all(len(data.get(s) or {}) == count for s in ids)
        out[term] = sum(sum(data[s].values()) for s in ids) if whole else None
    return out
