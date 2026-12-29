"""Planned curtailment as the plan publishes it, and a day-by-day record of
what the plan expected to hold back beside what the site measured.

Curtailment in the plan (6 Dec 2026): before Nimbus writes to any inverter,
the plan shows where it expects solar to be held back and why, and those predictions
are checked against what the site does. Nothing here writes to a device.

Two parts:

- `planned()`: each curtailed row of the published plan gets its reason (the
  solver's own, `network.solar_curtailment_reasons`), and the plan gets its
  totals: what it holds back now, the kWh it expects to hold back over the
  rest of today and over tomorrow, and when the next curtailment starts.
- `update_record()`: per local day, the kWh the plan expected to hold back,
  and, where the install has a measured curtailment signal (the solar
  forecaster's "Measured curtailment signal" setting), the minutes that signal
  was on and an estimate of the kWh held back in them. Where the signal is the
  inverter's limit itself, a number, its lowest value in each curtailed 5
  minutes is kept too, in the file only.

The record's "expected so far" is added up from the plan's NEXT period, not
its present one. The present period's solar is the live reading where the
install has one, and on a site that really curtails that reading is already
held back, so the present period would show nothing left to curtail.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

try:
    from .. import solver_shared
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]

from . import solar

# Under this, a period is not curtailing (kW): network.CURTAILED_MIN_KW.
MIN_KW = 0.005
# Days the record keeps, and days of it the plan sensor publishes (the whole
# record is in its file, CURTAILMENT_RECORD_PATH).
RECORD_DAYS = 60
PUBLISHED_DAYS = 7
SLOT_MINUTES = 5
# Two solves further apart than this (a restart, an outage) add nothing for
# the time between them: what happened there is not known.
MAX_GAP = timedelta(minutes=15)


def _held_back_kw(plan: Any) -> list[float]:
    """The kW of solar the plan leaves unused, per period: the solar it counted
    on less the solar it used."""
    effective = getattr(plan, "effective_solar_kw", None)
    used = getattr(plan, "solar_used_kw", None)
    if effective is None or used is None or len(effective) != len(used):
        return []
    return [max(0.0, float(e) - float(u)) for e, u in zip(effective, used, strict=True)]


def _local_day(when: datetime) -> str:
    return when.astimezone(solver_shared.LOCAL_TZ).date().isoformat()


def _local_slot(when: datetime) -> str:
    local = when.astimezone(solver_shared.LOCAL_TZ)
    return f"{local.hour:02d}:{local.minute - local.minute % SLOT_MINUTES:02d}"


def planned(
    plan: Any,
    forecast: list[dict[str, Any]],
    grid_times: list[datetime],
    hours: list[float],
) -> dict[str, Any]:
    """The plan's curtailment, for publishing. Each row that curtails gets
    `curtailment_reason` and `curtailment_battery`; the returned dict is the
    plan's own totals. Always the same keys, so none appears and vanishes."""
    out: dict[str, Any] = {
        "planned_curtailment_kw": 0.0,
        "curtailment_reason": None,
        "curtailment_battery": None,
        "expected_curtailment_kwh_rest_of_today": 0.0,
        "expected_curtailment_kwh_tomorrow": 0.0,
        "next_curtailment_from": None,
        "curtailment_cost": round(
            float(getattr(plan, "solar_curtailment_cost", 0.0) or 0.0), 4
        ),
    }
    held = _held_back_kw(plan)
    n = min(len(held), len(forecast), len(grid_times), len(hours))
    if n == 0:
        return out
    reasons = tuple(getattr(plan, "solar_curtailment_reason", ()) or ())
    battery = tuple(getattr(plan, "solar_curtailment_battery", ()) or ())
    today = _local_day(grid_times[0])
    tomorrow = _local_day(grid_times[0] + timedelta(days=1))
    rest_of_today = 0.0
    tomorrow_kwh = 0.0
    for i in range(n):
        if held[i] <= MIN_KW:
            continue
        row = forecast[i]
        row["curtailment_reason"] = reasons[i] if i < len(reasons) else None
        row["curtailment_battery"] = battery[i] if i < len(battery) else None
        if out["next_curtailment_from"] is None:
            out["next_curtailment_from"] = row.get("time")
        day = _local_day(grid_times[i])
        if day == today:
            rest_of_today += held[i] * float(hours[i])
        elif day == tomorrow:
            tomorrow_kwh += held[i] * float(hours[i])
    if held[0] > MIN_KW:
        out["planned_curtailment_kw"] = round(held[0], 3)
        out["curtailment_reason"] = forecast[0].get("curtailment_reason")
        out["curtailment_battery"] = forecast[0].get("curtailment_battery")
    out["expected_curtailment_kwh_rest_of_today"] = round(rest_of_today, 2)
    out["expected_curtailment_kwh_tomorrow"] = round(tomorrow_kwh, 2)
    return out


def command_now(
    cfg: dict, out: dict[str, Any], forecast: list[dict[str, Any]]
) -> dict[str, Any]:
    """Curtailment step 2 (household, 10 Dec 2026): what the battery dispatch
    blueprint's "Hold solar back" actions act on.

    `curtail_now` is True only when the site's Curtailment control switch is
    on and the plan holds solar back in its first period; `curtail_export_kw`
    is the plan's grid export then (kW), for an inverter limited by an export
    target instead of an on/off switch. With the switch off, the plan only
    counts on what the export limit clips, which the inverter does by itself,
    so there is nothing to command."""
    on = bool(cfg.get("solver_curtailment_control", False))
    now_kw = float(out.get("planned_curtailment_kw") or 0.0)
    export_kw = None
    if forecast:
        try:
            export_kw = round(
                max(0.0, float(forecast[0].get("grid_export_kw") or 0.0)), 3
            )
        except (TypeError, ValueError):
            export_kw = None
    return {
        "curtailment_control": on,
        "curtail_now": on and now_kw > MIN_KW,
        "curtail_export_kw": export_kw,
    }


def unknown_fields() -> dict[str, Any]:
    """The same keys with nothing known, for a solve where the fields could
    not be worked out: the plan is still published. Nothing to hold back: a
    blueprint that was holding solar back lets it go."""
    out = planned(None, [], [], [])
    del out["expected_curtailment_kwh_rest_of_today"]
    return {
        **out,
        "expected_curtailment_kwh_today": None,
        "curtailment_record": {},
        "curtailment_control": None,
        "curtail_now": False,
        "curtail_export_kw": None,
    }


def expected_next_kw(plan: Any) -> float:
    """What the plan, from its forecast, expects to hold back about now: its
    next period's figure (see the module docstring for why not the present
    one). 0.0 with fewer than two periods."""
    held = _held_back_kw(plan)
    return held[1] if len(held) > 1 and held[1] > MIN_KW else 0.0


def update_record(
    record: dict[str, Any] | None,
    *,
    now: datetime,
    expected_kw: float,
    rest_of_today_kwh: float,
    tomorrow_kwh: float | None,
    measured_curtailing: bool | None,
    measured_held_kw: float | None,
    measured_limit: tuple[float, str | None] | None = None,
) -> dict[str, Any]:
    """The record after this solve.

    The time since the last solve is added at what that solve saw: the kW the
    plan expected to hold back, whether the measured signal was on, and the kW
    it estimated held back. Then this solve's figures are kept for the next
    one. `measured_curtailing` is None on an install with no measured signal,
    and `measured_held_kw` None where the kWh cannot be estimated (no live
    solar reading); both then stay out of the day's record. `measured_limit`
    is the inverter's limit and its unit while it curtails: the lowest value
    in each 5 minutes stays in the day's `limits`."""
    state: dict[str, Any] = dict(record) if isinstance(record, dict) else {}
    days: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in (state.get("days") or {}).items()
        if isinstance(v, dict)
    }
    last_at = None
    try:
        last_at = datetime.fromisoformat(str(state.get("at")))
    except (TypeError, ValueError):
        last_at = None
    if last_at is not None and timedelta(0) < now - last_at <= MAX_GAP:
        elapsed_h = (now - last_at).total_seconds() / 3600.0
        day = days.setdefault(_local_day(last_at), {})
        day["so_far_kwh"] = float(day.get("so_far_kwh") or 0.0) + (
            float(state.get("expected_kw") or 0.0) * elapsed_h
        )
        if state.get("measured_curtailing") is not None:
            day["measured_minutes"] = float(day.get("measured_minutes") or 0.0) + (
                elapsed_h * 60.0 if state.get("measured_curtailing") else 0.0
            )
            if state.get("measured_held_kw") is not None:
                day["measured_kwh"] = float(day.get("measured_kwh") or 0.0) + (
                    float(state["measured_held_kw"]) * elapsed_h
                    if state.get("measured_curtailing")
                    else 0.0
                )
    today = days.setdefault(_local_day(now), {})
    today["so_far_kwh"] = float(today.get("so_far_kwh") or 0.0)
    today["expected_kwh"] = today["so_far_kwh"] + float(rest_of_today_kwh)
    if measured_curtailing is not None:
        today.setdefault("measured_minutes", 0.0)
        if measured_held_kw is not None:
            today.setdefault("measured_kwh", 0.0)
    if measured_curtailing and measured_limit is not None:
        value, unit = measured_limit
        limits = dict(today.get("limits") or {})
        slot = _local_slot(now)
        limits[slot] = min(round(value, 2), limits.get(slot, value))
        today["limits"] = limits
        today["limit_unit"] = unit
    if tomorrow_kwh is not None:
        # What the plan expects for tomorrow, kept as it stood at the last
        # solve before that day began.
        days.setdefault(_local_day(now + timedelta(days=1)), {})["day_ahead_kwh"] = (
            float(tomorrow_kwh)
        )
    for old in sorted(days)[:-RECORD_DAYS]:
        del days[old]
    return {
        "at": now.isoformat(),
        "expected_kw": float(expected_kw),
        "measured_curtailing": measured_curtailing,
        "measured_held_kw": measured_held_kw,
        "days": days,
    }


def published_record(record: dict[str, Any], days: int = PUBLISHED_DAYS) -> dict:
    """The record's last `days` days, rounded, newest last: per day the kWh the
    plan expected to hold back (`expected_kwh`: as it went, plus what was still
    ahead at the last solve of the day), what it expected the day before
    (`day_ahead_kwh`), and the measured minutes and kWh (None with no measured
    signal). The limits by 5 minutes stay in the file."""
    out: dict[str, dict[str, float | None]] = {}
    kept = record.get("days") or {}
    for key in sorted(kept)[-days:]:
        day = kept[key]

        def _r(name: str, digits: int, day: dict[str, Any] = day) -> float | None:
            value = day.get(name)
            return None if value is None else round(float(value), digits)

        out[key] = {
            "expected_kwh": _r("expected_kwh", 2),
            "day_ahead_kwh": _r("day_ahead_kwh", 2),
            "measured_minutes": _r("measured_minutes", 0),
            "measured_kwh": _r("measured_kwh", 2),
        }
    return out


def load_record(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_record(path: str, record: dict[str, Any]) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(record, f)
    except OSError:
        pass


def is_curtailing(state: Any) -> bool:
    """Whether one state of the install's measured curtailment signal means
    "held back now": "on", or a number under 100 (an export or output limit
    in percent). The same reading as the solar forecaster's
    (`solar_forecaster.runner.curtailing`); a test keeps the two in step."""
    if state is None:
        return False
    if state == "on":
        return True
    try:
        return float(state) < 100.0
    except (TypeError, ValueError):
        return False


def _measured(
    sw: Any, cfg: dict
) -> tuple[bool | None, float | None, tuple[float, str | None] | None]:
    """(whether the install's measured curtailment signal is on, the kW held
    back by the estimate, the limit's value and unit): all None with no signal
    set or readable. The estimate is what the forecast said for now less the
    live solar reading, never below zero, and None with no live reading. The
    limit is None for an on/off signal, and where the forecast has no solar
    now: a limit left standing overnight holds nothing back."""
    sensor = cfg.get("solar_curtailment_sensor")
    if not sensor or not sw.entity_exists(sensor):
        return None, None, None
    try:
        reading = sw.ha_get(sensor)
        state = reading["state"]
    except (KeyError, TypeError, ValueError, OSError):
        return None, None, None
    forecast_kw, live_kw = solar.NOW_KW.get("forecast_kw"), solar.NOW_KW.get("live_kw")
    held = None
    if forecast_kw is not None and live_kw is not None:
        held = max(0.0, float(forecast_kw) - float(live_kw))
    limit = None
    if forecast_kw is None or float(forecast_kw) > MIN_KW:
        try:
            unit = (reading.get("attributes") or {}).get("unit_of_measurement")
            limit = (float(state), unit)
        except (TypeError, ValueError):
            limit = None
    return is_curtailing(state), held, limit


def publish_fields(
    sw: Any,
    cfg: dict,
    plan: Any,
    forecast: list[dict[str, Any]],
    grid_times: list[datetime],
    hours: list[float],
    now: datetime,
) -> dict[str, Any]:
    """The plan sensor's curtailment attributes for this solve: `planned()`'s,
    today's expected kWh held back (so far, plus the rest of today), and the
    last days of the record. Marks the rows and brings the record up to date."""
    out = planned(plan, forecast, grid_times, hours)
    rest_of_today = float(out.pop("expected_curtailment_kwh_rest_of_today"))
    covers_tomorrow = bool(grid_times) and _local_day(grid_times[-1]) > _local_day(
        now + timedelta(days=1)
    )
    measured_curtailing, measured_held_kw, measured_limit = _measured(sw, cfg)
    record = update_record(
        load_record(sw.CURTAILMENT_RECORD_PATH),
        now=now,
        expected_kw=expected_next_kw(plan),
        rest_of_today_kwh=rest_of_today,
        tomorrow_kwh=(
            float(out["expected_curtailment_kwh_tomorrow"]) if covers_tomorrow else None
        ),
        measured_curtailing=measured_curtailing,
        measured_held_kw=measured_held_kw,
        measured_limit=measured_limit,
    )
    save_record(sw.CURTAILMENT_RECORD_PATH, record)
    out["expected_curtailment_kwh_today"] = round(
        float(record["days"][_local_day(now)]["expected_kwh"]), 2
    )
    out["curtailment_record"] = published_record(record)
    out.update(command_now(cfg, out, forecast))
    return out
