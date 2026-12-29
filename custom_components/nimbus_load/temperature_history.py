"""The temperature the load forecasts learn from and look ahead with.

One history per temperature sensor, shared by every load of the hub, as
quarter-hour means of what the sensor read, followed by the hours ahead.

A weather service forecasts for its own spot, not for the sensor. Its usual
difference from the sensor is learned here, by part of the day, and added to
its forecast; what is left of the difference right now fades over a few hours.
Without a forecast, or beyond its end, an hour takes the same hour a day
earlier.
"""

from __future__ import annotations

import asyncio
import math
from bisect import bisect_left
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta

from .const import DOMAIN
from .ml.pattern import HISTORY_DAYS, grid_means

_STEP = timedelta(minutes=15)
_DAY = timedelta(days=1)
_KEY = "temperature_history"
# The part of the difference that isn't usual fades with this time constant.
_FADE_HOURS = 6.0
# The usual difference: quarter hours averaged for each quarter of the day,
# and how many it takes before it counts half.
_USUAL_COUNT = 72
_USUAL_HALF = 24
_MAX_DIFFERENCE_C = 8.0
# A forecast that only starts later than this says nothing about now.
_NOW_WITHIN = timedelta(hours=1)

Series = Sequence[tuple[datetime, float]]


def _at(series: Series, t: datetime) -> float | None:
    """`series` (sorted) at t, between its points; None outside them."""
    i = bisect_left(series, t, key=lambda p: p[0])
    if i < len(series) and series[i][0] == t:
        return series[i][1]
    if i == 0:
        return series[0][1] if series and series[0][0] - t <= _NOW_WITHIN else None
    if i == len(series):
        return None
    (t0, a), (t1, b) = series[i - 1], series[i]
    return a + (b - a) * ((t - t0) / (t1 - t0))


class TemperatureHistory:
    """What one sensor read, and the forecast's usual difference from it."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.past: dict[datetime, float] = {}
        self.end: datetime | None = None
        self._tail: tuple[datetime, float] | None = None
        self._usual: dict[int, tuple[float, int]] = {}
        self._ready: tuple[datetime, dict[datetime, float]] | None = None

    async def async_extend(
        self,
        quarter: datetime,
        fetch: Callable[[datetime, datetime], Awaitable[list[tuple[datetime, float]]]],
        run: Callable[..., Awaitable[dict[datetime, float]]],
    ) -> None:
        """Read what the sensor said since the last call (at first, all of
        it), up to `quarter`."""
        async with self.lock:
            oldest = quarter - timedelta(days=HISTORY_DAYS + 1)
            start = max(self.end or oldest, oldest)
            if quarter <= start:
                return
            events = sorted(
                {e[0]: e for e in await fetch(start, quarter) if e[0] >= start}.values()
            )
            if self._tail is not None:
                events.insert(0, (start, self._tail[1]))
            self.past.update(await run(grid_means, events, start, quarter))
            if events:
                self._tail = events[-1]
            for t in [t for t in self.past if t < oldest]:
                del self.past[t]
            self.end = quarter

    def with_forecast(
        self, quarter: datetime, forecast: Series, until: datetime, hour: int
    ) -> dict[datetime, float]:
        """Every quarter hour's temperature: read, then expected. The same
        answer for every load within the quarter hour. `hour` is the local
        hour at `quarter`."""
        if self._ready is not None and self._ready[0] == quarter:
            known = self._ready[1]
            if max(known, default=quarter) >= until - _STEP:
                return known
        out = dict(self.past)
        last = self.past.get(quarter - _STEP)
        said = _at(forecast, quarter) if forecast else None
        part = hour // 6
        fresh = self._ready is None or self._ready[0] != quarter
        if last is not None and said is not None and fresh:
            mean, count = self._usual.get(part, (0.0, 0))
            count = min(count + 1, _USUAL_COUNT)
            gap = max(-_MAX_DIFFERENCE_C, min(_MAX_DIFFERENCE_C, last - said))
            self._usual[part] = (mean + (gap - mean) / count, count)

        def usual(t: datetime) -> float:
            shift = int((t - quarter).total_seconds() // 3600)
            mean, count = self._usual.get(((hour + shift) % 24) // 6, (0.0, 0))
            return mean * count / (count + _USUAL_HALF)

        def expected(t: datetime) -> float | None:
            v = _at(forecast, t) if forecast else None
            return out.get(t - _DAY) if v is None else v + usual(t)

        now = expected(quarter)
        off = last - now if last is not None and now is not None else 0.0
        t = quarter
        while t < until:
            v = expected(t)
            if v is not None and math.isfinite(v):
                hours = (t - quarter).total_seconds() / 3600
                out[t] = v + off * math.exp(-hours / _FADE_HOURS)
            t += _STEP
        self._ready = (quarter, out)
        return out


def celsius(
    hass, entity_id: str, series: list[tuple[datetime, float]]
) -> list[tuple[datetime, float]]:
    """`series` of `entity_id` in °C. A weather entity's forecast comes in its
    own `temperature_unit`, a sensor's readings in its unit of measurement."""
    state = hass.states.get(entity_id)
    attributes = state.attributes if state is not None else {}
    unit = attributes.get("temperature_unit") or attributes.get("unit_of_measurement")
    if unit == "°F":
        return [(t, (v - 32.0) / 1.8) for t, v in series]
    if unit == "K":
        return [(t, v - 273.15) for t, v in series]
    return series


def history_for(hass, sensor: str) -> TemperatureHistory:
    """The shared history of `sensor`, made on first use."""
    store = hass.data.setdefault(DOMAIN, {}).setdefault(_KEY, {})
    return store.setdefault(sensor, TemperatureHistory())
