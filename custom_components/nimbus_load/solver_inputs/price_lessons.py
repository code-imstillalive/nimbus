"""What this home's own price forecasts have taught it (household, 27 Dec 2026).

Every hour the forecast the plan is about to use is kept, half hour by half
hour, and beside it what each half hour then really cost. Two lessons come out
of it, each learned only from what had already happened:

* **How far to believe it.** `believe[band]`: of the distance between a forecast
  and the usual price at that time of day, how much turned out to be real, by
  how far ahead it was said. 1: all of it. 0: the usual price was the better
  guess. A least-squares slope, the last week weighing most.
* **Which way it leans.** `lean[band][part of day]`: the median miss, for each
  three hours of the day, held back while there are few to go by.

The corrected price is the average of the two. The next hour is never touched:
that close, the forecast is right.

Why both, and why averaged: replayed on one real home, 23 December days, with
real P2P blocks and the plan solved again every hour, each alone was worth about
50 c a day and the average 57 c, with fewer bad days. Two days made over half of
it, so `price_whatif` proves it again on every home before it may be used.

Pure: numpy only, no Home Assistant, no I/O. Prior art (CHECK PRIOR ART
directive): EMHASS neither / HAEO neither. Nimbus's own: `price_trust` weighs a
forecast past the retailer's rows by its spread; this learns from the final
price the plan uses, whatever its source.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import numpy as np

SLOT_SECONDS = 1800
SLOTS_PER_DAY = 48
#: Half hours ahead that are kept: a day and a half.
AHEAD = 72
#: The lessons are drawn from the last two weeks of forecasts.
LEARN_HOURS = 24 * 14
#: The usual price: the median at that half hour over the last week.
USUAL_DAYS = 7
#: Nothing is said before three days of forecasts.
MIN_HOURS = 72
MIN_PAIRS = 200
#: Half hours ahead where a new band starts. Band 0, the next hour, is left alone.
BAND_EDGES = (2, 6, 12, 24, 48)
N_BANDS = len(BAND_EDGES) + 1
PARTS_OF_DAY = 8
HALF_LIFE_DAYS = 7.0
MOST_BELIEVED = 1.2
MIN_MISSES = 40
#: Misses a lean needs before half of it is used.
LEAN_PRIOR = 60.0
SIDES = ("buy", "sell")
#: Prices are stored as whole hundredths of a cent.
_SCALE = 10_000


def slot_of(t: datetime) -> int:
    return int(t.timestamp() // SLOT_SECONDS)


def part_of_day(t: datetime) -> int:
    """The half hour of `t`'s own day, 0 to 47: pass local times."""
    return t.hour * 2 + t.minute // 30


def _bands(ahead: Any) -> Any:
    return np.digitize(ahead, BAND_EDGES)


class PriceLessons:
    """The forecasts of the last two weeks, what the prices were, and the
    lessons drawn from them."""

    def __init__(self) -> None:
        # hour (its first slot) -> {side: [price or None] * AHEAD}
        self.said: dict[int, dict[str, list[float | None]]] = {}
        # slot -> [seconds, buy x seconds, sell x seconds]
        self.was: dict[int, list[float]] = {}
        # half hour of the local day of slot 0 of the epoch, as last seen
        self.offset = 0
        self.lessons: dict[str, dict[str, Any]] = {}

    # -- what happened -------------------------------------------------------
    def saw(self, local_now: datetime, seconds: float, buy: float, sell: float) -> None:
        """The price in force for the last `seconds`."""
        if seconds <= 0 or not np.isfinite([buy, sell]).all():
            return
        cell = self.was.setdefault(slot_of(local_now), [0.0, 0.0, 0.0])
        cell[0] += seconds
        cell[1] += buy * seconds
        cell[2] += sell * seconds
        self.offset = (part_of_day(local_now) - slot_of(local_now)) % SLOTS_PER_DAY

    def real(self, side: str, first: int, last: int) -> np.ndarray:
        """The price of each slot in [first, last), NaN where unknown."""
        i = 1 + SIDES.index(side)
        out = np.full(max(last - first, 0), np.nan)
        for k in range(first, last):
            cell = self.was.get(k)
            if cell and cell[0] > 0:
                out[k - first] = cell[i] / cell[0]
        return out

    # -- what was said -------------------------------------------------------
    def heard(
        self,
        local_now: datetime,
        times: Sequence[datetime],
        hours: Sequence[float],
        buy: Sequence[float],
        sell: Sequence[float],
    ) -> bool:
        """Keep this hour's forecast, once an hour. True when it was new."""
        first = slot_of(local_now) // 2 * 2
        if first in self.said or not len(times):
            return False
        start = np.array([t.timestamp() for t in times]) / SLOT_SECONDS - first
        end = start + np.asarray(hours, float) * 3600 / SLOT_SECONDS
        cover = np.clip(
            np.minimum(end[None, :], np.arange(1, AHEAD + 1)[:, None])
            - np.maximum(start[None, :], np.arange(AHEAD)[:, None]),
            0.0,
            None,
        )
        total = cover.sum(axis=1)
        kept: dict[str, list[float | None]] = {}
        for side, prices in (("buy", buy), ("sell", sell)):
            mean = cover @ np.asarray(prices, float) / np.maximum(total, 1e-9)
            kept[side] = [
                float(p) if c > 0.8 and np.isfinite(p) else None
                for p, c in zip(mean, total)
            ]
        self.said[first] = kept
        self._forget(first)
        self.learn(first)
        return True

    def _forget(self, first: int) -> None:
        oldest = first - 2 * LEARN_HOURS
        self.said = {k: v for k, v in self.said.items() if oldest <= k <= first}
        self.was = {k: v for k, v in self.was.items() if oldest <= k <= first + 1}

    # -- the lessons ---------------------------------------------------------
    def learn(self, first: int) -> None:
        """Draw both sides' lessons from what is known at slot `first`."""
        self.lessons = {}
        issued = sorted(k for k in self.said if k < first)
        if not issued or first - issued[0] < 2 * MIN_HOURS or len(issued) < MIN_HOURS:
            return
        at = np.array(issued)
        slot = at[:, None] + np.arange(AHEAD)[None, :]
        band = np.broadcast_to(_bands(np.arange(AHEAD)), slot.shape)
        tod = (slot + self.offset) % SLOTS_PER_DAY
        age_days = np.broadcast_to(((first - at) / SLOTS_PER_DAY)[:, None], slot.shape)
        for side in SIDES:
            usual = self._usual(side, first)
            if usual is None:
                return
            said = np.array(
                [
                    [np.nan if p is None else p for p in self.said[k][side]]
                    for k in issued
                ]
            )
            past = self.real(side, int(at[0]), first)
            index = slot - at[0]
            was = np.where(slot < first, past[np.clip(index, 0, len(past) - 1)], np.nan)
            known = np.isfinite(said) & np.isfinite(was)
            believe = np.ones(N_BANDS)
            lean = np.zeros((N_BANDS, PARTS_OF_DAY))
            part = tod // (SLOTS_PER_DAY // PARTS_OF_DAY)
            for b in range(1, N_BANDS):
                here = known & (band == b)
                if here.sum() >= MIN_PAIRS:
                    base = usual[tod[here]]
                    a, y = said[here] - base, was[here] - base
                    ok = np.isfinite(a)
                    a, y = a[ok], y[ok]
                    w = 0.5 ** (age_days[here][ok] / HALF_LIFE_DAYS)
                    slope = (w * a * y).sum() / ((w * a * a).sum() + 1e-6)
                    believe[b] = min(max(float(slope), 0.0), MOST_BELIEVED)
                for z in range(PARTS_OF_DAY):
                    miss = (was - said)[here & (part == z)]
                    if len(miss) >= MIN_MISSES:
                        lean[b, z] = (
                            np.median(miss) * len(miss) / (len(miss) + LEAN_PRIOR)
                        )
            self.lessons[side] = {"usual": usual, "believe": believe, "lean": lean}

    def _usual(self, side: str, first: int) -> np.ndarray | None:
        past = self.real(side, first - USUAL_DAYS * SLOTS_PER_DAY, first)
        if np.isfinite(past).sum() < SLOTS_PER_DAY:
            return None
        tod = (np.arange(first - len(past), first) + self.offset) % SLOTS_PER_DAY
        out = np.full(SLOTS_PER_DAY, np.nan)
        for q in range(SLOTS_PER_DAY):
            seen = past[tod == q]
            seen = seen[np.isfinite(seen)]
            if len(seen):
                out[q] = np.median(seen)
        return out

    def ready(self) -> bool:
        return len(self.lessons) == len(SIDES)

    def corrected(
        self,
        side: str,
        local_now: datetime,
        local_times: Sequence[datetime],
        prices: Sequence[float],
    ) -> list[float]:
        """`prices` with what was learned put right; as they were while there is
        nothing to say, and always for the next hour."""
        out = [float(p) for p in prices]
        lesson = self.lessons.get(side)
        if lesson is None:
            return out
        hour = slot_of(local_now) // 2 * 2
        for i, t in enumerate(local_times):
            band = int(_bands(slot_of(t) - hour))
            if band == 0:
                continue
            tod = part_of_day(t)
            said, usual = out[i], lesson["usual"][tod]
            trusted = (
                usual + lesson["believe"][band] * (said - usual)
                if np.isfinite(usual)
                else said
            )
            level = said + lesson["lean"][band, tod // (SLOTS_PER_DAY // PARTS_OF_DAY)]
            both = (trusted + level) / 2.0
            if np.isfinite(both):
                out[i] = float(both)
        return out

    def summary(self) -> dict[str, Any]:
        """The lessons in a few plain figures, for the card."""
        out: dict[str, Any] = {"hours": len(self.said)}
        for side, lesson in self.lessons.items():
            out[side] = {
                "believe_percent": [round(100 * float(b)) for b in lesson["believe"]],
                "lean_cents": [round(100 * float(x), 1) for x in lesson["lean"][3]],
                "miss_cents": self._miss(side),
            }
        return out

    def _miss(self, side: str) -> list[float | None] | None:
        """The mean miss, 12 to 24 hours ahead: [as forecast, corrected now]."""
        if side not in self.lessons:
            return None
        now = max(self.said)
        les = self.lessons[side]
        plain, learned = [], []
        for k, both in self.said.items():
            for m in range(24, 48):
                said, cell = both[side][m], self.was.get(k + m)
                if said is None or not cell or k + m >= now:
                    continue
                was = cell[1 + SIDES.index(side)] / cell[0]
                tod = (k + m + self.offset) % SLOTS_PER_DAY
                usual = les["usual"][tod]
                if not np.isfinite(usual):
                    continue
                fixed = (
                    usual
                    + les["believe"][4] * (said - usual)
                    + said
                    + les["lean"][4, tod // (SLOTS_PER_DAY // PARTS_OF_DAY)]
                ) / 2.0
                plain.append(abs(said - was))
                learned.append(abs(fixed - was))
        if not plain:
            return None
        return [
            round(100 * float(np.mean(plain)), 1),
            round(100 * float(np.mean(learned)), 1),
        ]

    # -- the file ------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        def packed(row: list[float | None]) -> list[int | None]:
            return [None if p is None else round(p * _SCALE) for p in row]

        return {
            "offset": self.offset,
            "said": {
                str(k): [packed(v[side]) for side in SIDES]
                for k, v in self.said.items()
            },
            "was": {
                str(k): [
                    round(c[0]),
                    round(c[1] / c[0] * _SCALE),
                    round(c[2] / c[0] * _SCALE),
                ]
                for k, c in self.was.items()
                if c[0] >= 1
            },
        }

    @classmethod
    def from_dict(cls, data: Any) -> PriceLessons:
        """What was stored; empty when there is nothing or it can't be read."""
        new = cls()
        if not isinstance(data, dict):
            return new
        try:
            new.offset = int(data["offset"])
            for k, rows in data["said"].items():
                sides = {
                    side: [None if p is None else p / _SCALE for p in row]
                    for side, row in zip(SIDES, rows, strict=True)
                }
                if all(len(row) == AHEAD for row in sides.values()):
                    new.said[int(k)] = sides
            for k, (seconds, buy, sell) in data["was"].items():
                new.was[int(k)] = [
                    float(seconds),
                    buy / _SCALE * seconds,
                    sell / _SCALE * seconds,
                ]
            if new.said:
                new.learn(max(new.said))
        except (KeyError, TypeError, ValueError, AttributeError):
            return cls()
        return new
