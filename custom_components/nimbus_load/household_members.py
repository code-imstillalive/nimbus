"""Household members: who is home, for the load forecast.

Each person is a Nimbus subentry with a switch, "<name> home". Nobody needs to
be a Home Assistant user. Past stays come, in this order, from what the switch
was told, from anything in their room that shows they were there, and from their
usual days. What a person adds to each load is learned (`ml/members.py`).

A stay is counted by the night. What the switch says at 04:00 settles the night,
so leaving in the morning does not undo it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import recording
from .const import (
    CONF_HOUSEHOLD_MEMBER_FOLLOWS,
    CONF_HOUSEHOLD_MEMBER_SIGN,
    CONF_HOUSEHOLD_MEMBER_USUAL_DAYS,
    DOMAIN,
    SUBENTRY_TYPE_HOUSEHOLD_MEMBER,
)
from .ml import members as load_members

_LOGGER = logging.getLogger(__name__)

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_FROM_HOUR = 16  # a stay's day runs from here to the same hour the next day
_SETTLED_HOUR = 4
# Until this hour a phone or calendar that says "away" may only mean "not yet".
_LATE_HOUR = 22
_KEEP_DAYS = 120
_LEARN_DAYS = 60
_SIGN_HOURS = 1.0
_NOT_THERE = {
    "off", "unavailable", "unknown", "not_home", "idle", "standby", "closed",
    "none", "", "0", "0.0",
}  # fmt: skip


def members(entry: ConfigEntry) -> list[ConfigSubentry]:
    """The household members set up, in a stable order."""
    subs = (getattr(entry, "subentries", None) or {}).values()
    found = [s for s in subs if s.subentry_type == SUBENTRY_TYPE_HOUSEHOLD_MEMBER]
    return sorted(found, key=lambda s: s.subentry_id)


def stay_day(local: datetime) -> date:
    """The day whose night `local` belongs to."""
    return (local - timedelta(hours=_FROM_HOUR)).date()


def is_there(entity_id: str, state: str | None) -> bool:
    """Whether a state shows that someone is there. A person or phone in some
    other named zone (work, school) is not."""
    value = (state or "").strip().lower()
    if entity_id.split(".")[0] in ("person", "device_tracker"):
        return value == "home"
    return value not in _NOT_THERE


def night_of(local: datetime) -> date:
    """The night a tap at `local` is about: from 04:00 on, the coming one."""
    if _SETTLED_HOUR <= local.hour < _FROM_HOUR:
        return local.date()
    return stay_day(local)


def usual(data: Mapping[str, Any], day: date) -> bool | None:
    """Whether they usually stay on `day`; None when no usual days are given."""
    days = data.get(CONF_HOUSEHOLD_MEMBER_USUAL_DAYS) or []
    return WEEKDAYS[day.weekday()] in days if days else None


def after_the_tap(
    data: Mapping[str, Any], told: bool, told_on: date, day: date
) -> bool | None:
    """What a tap on `told_on` says about `day`: it stands until their usual
    nights next change over (then None), or for good without usual nights."""
    before = usual(data, told_on)
    for i in range(1, min((day - told_on).days, 7) + 1):
        if usual(data, told_on + timedelta(days=i)) != before:
            return None
    return told


class MemberLog:
    """What each member's switch was told, by night, kept over restarts."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        from homeassistant.helpers.storage import Store

        self._store: Any = Store(hass, 1, f"{DOMAIN}_{entry_id}_household_members")
        self._data: dict[str, Any] | None = None

    async def async_load(self) -> None:
        if self._data is None:
            stored = await self._store.async_load()
            self._data = stored if isinstance(stored, dict) else {}

    def row(self, member_id: str) -> dict[str, Any]:
        data = self._data if self._data is not None else {}
        return data.setdefault(member_id, {"nights": {}, "tap": None})

    def tapped(self, member_id: str, home: bool, now: datetime) -> None:
        self.row(member_id)["tap"] = [home, night_of(now).isoformat()]
        self.saw(member_id, home, now)

    def saw(self, member_id: str, home: bool, now: datetime) -> None:
        """Note tonight's answer, until 04:00 settles it."""
        if _SETTLED_HOUR <= now.hour < _FROM_HOUR:
            return
        nights = self.row(member_id)["nights"]
        nights[stay_day(now).isoformat()] = home
        oldest = (now.date() - timedelta(days=_KEEP_DAYS)).isoformat()
        for key in [d for d in nights if d < oldest]:
            del nights[key]

    def save(self) -> None:
        if self._data is not None:
            self._store.async_delay_save(lambda: self._data or {}, 5)


async def async_log(hass: HomeAssistant, entry: ConfigEntry) -> MemberLog:
    logs = hass.data.setdefault(f"{DOMAIN}_household_members", {})
    log = logs.setdefault(entry.entry_id, MemberLog(hass, entry.entry_id))
    await log.async_load()
    return log


def expected(
    hass: HomeAssistant, sub: ConfigSubentry, log: MemberLog, day: date, now: datetime
) -> bool:
    """Whether `sub` is home on the night of `day`, today or later."""
    follows = sub.data.get(CONF_HOUSEHOLD_MEMBER_FOLLOWS)
    today = stay_day(now)
    if follows:
        state = hass.states.get(follows)
        if state is not None and state.state not in ("unavailable", "unknown"):
            if day <= today and is_there(follows, state.state):
                return True
            late = now.hour >= _LATE_HOUR or now.hour < _SETTLED_HOUR
            if day <= today and late:
                return False
            # Not home yet, or a later night: their usual nights, or else as
            # they were the last night that is settled.
            often = usual(sub.data, day)
            if often is not None:
                return often
            nights = log.row(sub.subentry_id)["nights"]
            before = [d for d in nights if d < today.isoformat()]
            return bool(nights[max(before)]) if before else False
    tap = log.row(sub.subentry_id)["tap"]
    if tap:
        told = after_the_tap(sub.data, bool(tap[0]), date.fromisoformat(tap[1]), day)
        if told is not None:
            return told
    return bool(usual(sub.data, day))


def is_known(sub: ConfigSubentry, log: MemberLog) -> bool:
    """Whether the switch says anything worth keeping: once they have usual
    nights, something to follow, or a first tap, a wrong switch is corrected."""
    return bool(
        sub.data.get(CONF_HOUSEHOLD_MEMBER_FOLLOWS)
        or sub.data.get(CONF_HOUSEHOLD_MEMBER_USUAL_DAYS)
        or log.row(sub.subentry_id)["tap"]
    )


async def _async_sign_nights(
    hass: HomeAssistant, entity_id: str, start: datetime, end: datetime
) -> dict[date, bool]:
    """Nights on which something in their room was in use for an hour or more,
    from the recorder; only nights it has readings for."""
    from homeassistant.components.recorder import get_instance, history

    recording.note_read(hass, entity_id)
    found = await get_instance(hass).async_add_executor_job(
        lambda: history.state_changes_during_period(
            hass,
            start,
            end,
            entity_id,
            no_attributes=True,
            include_start_time_state=True,
        )
    )
    rows = found.get(entity_id) or []
    hours: dict[date, float] = {}
    for i, row in enumerate(rows):
        at = max(row.last_changed, start)
        until = rows[i + 1].last_changed if i + 1 < len(rows) else end
        there = is_there(entity_id, row.state)
        while at < until:
            local = dt_util.as_local(at)
            day = stay_day(local)
            turn = local.replace(hour=_FROM_HOUR, minute=0, second=0, microsecond=0)
            if turn <= local:
                turn += timedelta(days=1)
            stop = min(until, dt_util.as_utc(turn))
            hours.setdefault(day, 0.0)
            if there:
                hours[day] += (stop - at).total_seconds() / 3600
            at = stop
    return {d: h >= _SIGN_HOURS for d, h in hours.items()}


async def async_presence(
    hass: HomeAssistant, entry: ConfigEntry, start: datetime, steps: int, now: datetime
) -> tuple[list[str], np.ndarray]:
    """(names, home[member, step]) for `steps` quarter hours from `start` (UTC):
    1 home, 0 away, nan where nothing says."""
    subs = members(entry)
    home: np.ndarray = np.full((len(subs), steps), np.nan)
    if not subs:
        return [], home
    log = await async_log(hass, entry)
    local_now = dt_util.as_local(now)
    today = stay_day(local_now)
    days = [
        stay_day(dt_util.as_local(start + timedelta(minutes=15 * k)))
        for k in range(steps)
    ]
    cache = hass.data.setdefault(f"{DOMAIN}_household_signs", {})
    for m, sub in enumerate(subs):
        signs: dict[date, bool] = {}
        sign = sub.data.get(CONF_HOUSEHOLD_MEMBER_SIGN)
        if sign:
            key = (sign, today)
            if key not in cache:
                try:
                    cache[key] = await _async_sign_nights(hass, sign, start, now)
                except Exception:  # a missing history must not cost a forecast
                    _LOGGER.debug("Nimbus: no history for %s", sign, exc_info=True)
                    cache[key] = {}
                for old in [k for k in cache if k[1] != today]:
                    del cache[old]
            signs = cache[key]
        nights = log.row(sub.subentry_id)["nights"]
        answer: dict[date, float] = {}
        for day in dict.fromkeys(days):
            if day >= today:
                answer[day] = float(expected(hass, sub, log, day, local_now))
                continue
            said: bool | None = nights.get(day.isoformat())
            if said is None:
                said = signs.get(day)
            # Never their usual nights: that would be a guess to learn from.
            answer[day] = np.nan if said is None else float(said)
        home[m] = [answer[d] for d in days]
    return [s.title for s in subs], home


class People:
    """What the household members add to one load, and when."""

    def __init__(
        self,
        names: list[str],
        effect: np.ndarray,
        home: np.ndarray,
        start: datetime,
        now_step: int,
        y: np.ndarray,
        rest: np.ndarray,
    ) -> None:
        self._start = start
        tod0 = _quarter_of_day(start)
        past = home[:, :now_step]
        # A night nobody can say anything about holds their average share.
        average = np.array(
            [float(np.nanmean(h)) if np.isfinite(h).any() else 0.0 for h in past]
        )
        filled = np.where(np.isfinite(home), home, average[:, None])
        self._added = load_members.adds(effect, filled, tod0)
        # Off the load less its metered parts: those keep their own history.
        left = load_members.take_out(y - rest, self._added[:now_step], tod0) + rest
        self._left = left
        # What the model and the weekday profile already hold of them: their
        # share of each weekday over the same days.
        k = np.arange(now_step) + tod0
        slot = (k // load_members.DAY + _weekday(start)) % 7 * load_members.DAY
        slot = slot + k % load_members.DAY
        size = 7 * load_members.DAY
        count = np.maximum(np.bincount(slot, minlength=size), 1)
        self._typical = np.bincount(slot, self._added[:now_step], size) / count
        self.now = float(self._added[now_step])
        self.summary = {
            name: {
                part: round(float(kw), 2)
                for part, kw in zip(
                    ("evening", "night", "day", "afternoon"), row, strict=True
                )
            }
            for name, row in zip(names, effect, strict=True)
            if row.any()
        }

    def _step(self, stamp: datetime) -> int:
        return int((stamp - self._start).total_seconds() // 900)

    def _at(self, stamp: datetime) -> float:
        return float(self._added[min(max(self._step(stamp), 0), len(self._added) - 1)])

    def _typically(self, stamp: datetime) -> float:
        slot = _weekday(stamp) * load_members.DAY + _quarter_of_day(stamp)
        return float(self._typical[slot])

    def without(self, series: dict[datetime, float]) -> dict[datetime, float]:
        return {
            t: float(self._left[k])
            for t in series
            if 0 <= (k := self._step(t)) < len(self._left)
        }

    def typical_off(self, preds: list[float], stamps: list[datetime]) -> list[float]:
        return [
            max(v - self._typically(t), 0.0)
            for v, t in zip(preds, stamps, strict=False)
        ] + preds[len(stamps) :]

    def typical_off_profile(
        self, profile: Callable[[datetime], float | None]
    ) -> Callable[[datetime], float | None]:
        def without(stamp: datetime) -> float | None:
            value = profile(stamp)
            return None if value is None else max(value - self._typically(stamp), 0.0)

        return without

    def back_in(self, values: list[float], stamps: list[datetime]) -> list[float]:
        return [v + self._at(t) for v, t in zip(values, stamps, strict=False)] + list(
            values[len(stamps) :]
        )


def _weekday(stamp: datetime) -> int:
    return dt_util.as_local(stamp).weekday()


def _quarter_of_day(stamp: datetime) -> int:
    local = dt_util.as_local(stamp)
    return local.hour * 4 + local.minute // 15


def home_now(hass: HomeAssistant, entry: ConfigEntry) -> tuple[bool, ...]:
    """Who is home tonight, by their switches."""
    logs = hass.data.get(f"{DOMAIN}_household_members") if members(entry) else None
    log = (logs or {}).get(entry.entry_id)
    if log is None:
        return ()
    now = dt_util.now()
    return tuple(expected(hass, s, log, stay_day(now), now) for s in members(entry))


async def async_people(
    hass: HomeAssistant,
    entry: ConfigEntry,
    series: dict[datetime, float],
    quarter: datetime,
    steps: int,
    temps: dict[datetime, float] | None,
    metered: list[dict[datetime, float]],
) -> People | None:
    """Learn what everyone adds to the load `series` (kW by quarter hour, UTC),
    less the parts of it that are `metered` and forecast on their own."""
    start = max(min(series, default=quarter), quarter - timedelta(days=_LEARN_DAYS))
    past = int((quarter - start).total_seconds() // 900)
    if past < 2 * load_members.AROUND * load_members.DAY // 2:
        return None
    names, home = await async_presence(hass, entry, start, past + steps, quarter)
    at = [start + timedelta(minutes=15 * k) for k in range(past)]
    y = np.array([series.get(t, np.nan) for t in at])
    if np.nanmin(y, initial=0.0) < -0.05:
        return None  # a net meter: solar in it would be taken for a person
    rest: np.ndarray = np.zeros(past)
    for part in metered:
        rest += np.array([part.get(t, 0.0) for t in at])
    rest = np.minimum(rest, np.nan_to_num(np.maximum(y, 0.0)))
    temp = np.array([temps.get(t, np.nan) for t in at]) if temps else None
    tod0 = _quarter_of_day(start)
    effect = await hass.async_add_executor_job(
        load_members.learn, y - rest, home[:, :past], tod0, temp, _weekday(start)
    )
    if not effect.any():
        return None
    return await hass.async_add_executor_job(
        People, names, effect, home, start, past, y, rest
    )
