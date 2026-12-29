"""Learns what the battery really gives (battery_curve.py), once a day, and
tests it against the plan's own settings. **In shadow: no plan reads it.**

* **From Home Assistant's own hourly long-term statistics**, which are kept for
  good. So it knows the battery on the day it is installed, and nothing is
  stored here that a restart could lose.
* **Tested honestly:** each of the last nights is predicted from the nights
  before it only, once by what was learned and once by today's settings, both
  given the energy that really left the battery.
* **Can be switched off** (`switch.nimbus_battery_learning_enabled`).
* **Never raises**, and works in the background: a solve never waits for it.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, tzinfo
from statistics import median
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import battery_curve as curve
from .const import (
    CONF_BATTERY_LEARNING_ENABLED,
    CONF_GRID_SENSOR,
    CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE,
    CONF_SOLVER_BATTERY_POWER_SENSOR,
    CONF_SOLVER_BATTERY_SOC_SENSOR,
    CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT,
    CONF_SOLVER_SOLAR_POWER_SENSOR,
    CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR,
    CONF_SWITCHBOARD_GRID_METER_SENSOR,
    DOMAIN,
)
from .night_record import _async_statistics, _config, _planned_kwh_per_point

_LOGGER = logging.getLogger(__name__)

SIGNAL_UPDATED = f"{DOMAIN}_battery_learned_{{}}"

#: Nights tested, and the days of history that takes (60 to learn from each).
_TEST_NIGHTS = 30
_HISTORY_DAYS = 110
#: A failed or empty reading is tried again this much later.
_RETRY = timedelta(hours=1)

_OFF = {"status": "off"}

_RESULT: dict[str, dict[str, Any]] = {}
_NEXT: dict[str, datetime] = {}


def reset_battery_learner() -> None:
    """Unload/test hook: module state must not leak between entries."""
    _RESULT.clear()
    _NEXT.clear()


def result(entry_id: str) -> dict[str, Any]:
    """What was last learned, {} before the first time."""
    return _RESULT.get(entry_id) or {}


def schedule(hass: HomeAssistant, entry: Any) -> None:
    """Called after every solve: learns after each noon, in the background.
    Never raises."""
    try:
        switch = hass.states.get(f"switch.nimbus_{CONF_BATTERY_LEARNING_ENABLED}")
        if switch is not None and switch.state == "off":
            # Forgotten, so switching it on again learns after the next solve.
            _NEXT.pop(entry.entry_id, None)
            if _RESULT.get(entry.entry_id) != _OFF:
                _RESULT[entry.entry_id] = dict(_OFF)
                _announce(hass, entry.entry_id)
            return
        now = dt_util.now()
        if now < _NEXT.get(entry.entry_id, now):
            return
        _NEXT[entry.entry_id] = now + _RETRY
        entry.async_create_background_task(
            hass, async_learn(hass, entry), "nimbus battery learner"
        )
    except Exception:
        _LOGGER.debug("Nimbus: battery learner not started", exc_info=True)


async def async_learn(hass: HomeAssistant, entry: Any) -> None:
    """Read, learn, test, publish. Never raises."""
    try:
        now = dt_util.now()
        found = await _async_learn(hass, entry, now)
    except Exception:
        _LOGGER.debug("Nimbus: battery not learned", exc_info=True)
        return
    _RESULT[entry.entry_id] = found
    if found.get("status") != "no_history":
        noon = now.replace(hour=12, minute=20, second=0, microsecond=0)
        _NEXT[entry.entry_id] = noon if now < noon else noon + timedelta(days=1)
    _announce(hass, entry.entry_id)


def _announce(hass: HomeAssistant, entry_id: str) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    async_dispatcher_send(hass, SIGNAL_UPDATED.format(entry_id))


async def _async_learn(hass: HomeAssistant, entry: Any, now: datetime) -> dict:
    def sensor(key: str) -> str | None:
        value = entry.options.get(key)
        return value if isinstance(value, str) and value else None

    power = sensor(CONF_SOLVER_BATTERY_POWER_SENSOR)
    level = sensor(CONF_SOLVER_BATTERY_SOC_SENSOR)
    if power is None or level is None:
        return {"status": "not_set_up"}
    house = sensor(CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR)
    solar = sensor(CONF_SOLVER_SOLAR_POWER_SENSOR)
    grid = sensor(CONF_SWITCHBOARD_GRID_METER_SENSOR) or sensor(CONF_GRID_SENSOR)

    data = await _async_statistics(
        hass,
        {s for s in (power, level, house, solar, grid) if s},
        now - timedelta(days=_HISTORY_DAYS),
        now,
        "hour",
        "mean",
    )
    if not data.get(power) or not data.get(level):
        return {"status": "no_history"}
    sign = (
        -1.0
        if _config(hass, entry, CONF_SOLVER_BATTERY_POWER_POSITIVE_IS_CHARGE)
        else 1.0
    )
    out = {hour: sign * kw for hour, kw in data[power].items()}
    importing = _config(hass, entry, CONF_SOLVER_GRID_METER_POSITIVE_IS_IMPORT)
    import_sign = 1.0 if importing is None or importing else -1.0

    arrives: dict[int, float] = {}
    if house and grid:
        sun = data.get(solar or "") or {}
        bought = data.get(grid) or {}
        for hour, kw in (data.get(house) or {}).items():
            if hour in bought and (solar is None or hour in sun):
                arrives[hour] = kw - import_sign * bought[hour] - sun.get(hour, 0.0)

    today = now.date()
    return await hass.async_add_executor_job(
        work_out,
        out,
        data[level],
        arrives,
        _planned_kwh_per_point(hass),
        today - timedelta(days=_HISTORY_DAYS - 1),
        # Noon to noon: today's night is over from noon on, not before.
        today - timedelta(days=1 if now.hour >= 12 else 2),
        dt_util.get_default_time_zone(),
    )


def arriving_share(
    nights: list[curve.Night], out: dict[int, float], arrives: dict[int, float]
) -> float | None:
    """Of what leaves the battery's terminals, the share the house and the grid
    receive: what the plan calls battery power. The median of the last nights."""
    shares = []
    for n in nights[-30:]:
        hours = [
            n.start - curve.HOUR // 2 + curve.HOUR * i for i in range(1, len(n.energy))
        ]
        if not hours or any(h not in out or h not in arrives for h in hours):
            continue
        gone = sum(out[h] for h in hours)
        if gone > 0:
            shares.append(sum(arrives[h] for h in hours) / gone)
    if len(shares) < 5:
        return None
    share = median(shares)
    # Outside this it is a meter that is wrong, not a conversion loss.
    return share if 0.8 <= share <= 1.05 else None


def work_out(
    out: dict[int, float],
    level: dict[int, float],
    arrives: dict[int, float],
    planned_kwh_per_point: float,
    first: date,
    last: date,
    tz: tzinfo,
) -> dict[str, Any]:
    """Everything the sensor shows, from hourly means. Pure."""
    nights = curve.find_nights(out, level, first, last, tz)
    learned = curve.learn(nights)
    if learned is None:
        return {"status": "learning", "nights": len(nights)}
    share = arriving_share(nights, out, arrives)
    k = share if share is not None else 1.0

    def per_point(low: float, high: float) -> float:
        """kWh the house and grid get out of 1 % in this part, at a steady
        average hour, standby included."""
        kept, _ = curve.usable(nights)
        hour = median(float(n.energy.mean()) for n in kept[-curve.LEVEL_NIGHTS :])
        band = learned.bands[curve._band((low + high) / 2)]
        return k * hour / (hour * band + learned.standby)

    kept, _ = curve.usable(nights)
    overall = k * median(1 / n.points_per_kwh for n in kept[-7:])
    found: dict[str, Any] = {
        "status": "shape" if learned.shaped else "one_number",
        "nights": learned.nights,
        "kwh_per_point": round(overall, 4),
        "kwh_per_point_low": round(per_point(0, 20), 4),
        "kwh_per_point_middle": round(per_point(20, 50), 4),
        "kwh_per_point_high": round(per_point(50, 100), 4),
        "arriving_share": round(share, 4) if share is not None else None,
    }
    if learned.changed is not None:
        found["battery_changed"] = learned.changed.isoformat()
    if planned_kwh_per_point <= 0:
        return found
    found["kwh_per_point_planned"] = round(planned_kwh_per_point, 4)
    tested = [
        t
        for t in curve.test_nights(nights, k / planned_kwh_per_point, _TEST_NIGHTS)
        if not t.faulty
    ]
    if tested:
        width = curve.half_width(tested)
        found["test"] = {
            "nights": len(tested),
            "learned_error": _mean(t.path for t in tested),
            "settings_error": _mean(t.settings_path for t in tested),
            "learned_error_at_end": _mean(abs(t.end) for t in tested),
            "settings_error_at_end": _mean(abs(t.settings_end) for t in tested),
            "learned_closer": sum(t.path < t.settings_path for t in tested),
            "nine_in_ten_within": round(width, 1) if width is not None else None,
        }
        found["last_nights"] = [
            {
                "night": t.day.isoformat(),
                "learned_error": round(t.path, 2),
                "settings_error": round(t.settings_path, 2),
            }
            for t in tested[-14:]
        ]
    return found


def _mean(values: Any) -> float:
    v = list(values)
    return round(sum(v) / len(v), 2)
