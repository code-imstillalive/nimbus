"""What 1 % of the battery is really worth, learned from the nights it has run.

Pure functions, no Home Assistant imports. `battery_learner.py` feeds them.

The plan takes every 1 % to be worth the same: capacity x health x efficiency.
Measured, it isn't: the last percents can give clearly less than the first, so a
single number, set or learned, can be right by morning and wrong all evening.

**The model:** level points used in an hour = energy out x the band's points per
kWh + a steady standby draw. Three bands (below 20 %, 20-50 %, above 50 %), a
shape fitted on up to 60 nights, then scaled to the last 10, because the level
drifts faster than the shape.

**What it guards against:**

* *Little history.* Below 14 nights it is one number, the median of the last 7:
  the shape did no better there.
* *A band seldom visited* is pulled towards the plain ratio, not extrapolated.
* *Faulty readings.* A night with an hour in which energy flowed and the level
  stood still, or the reverse, isn't learned from.
* *A changed battery* (a module added, one failed). Nights that agree with each
  other and not with the ones before mean a new battery: the old ones are
  forgotten.

Prior art: EMHASS fits one capacity and one round-trip efficiency from history
(advisory). That is the one-number case here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo

import numpy as np

HOUR = 3600
BAND_EDGES = (20.0, 50.0)
SHAPE_NIGHTS = 60
LEVEL_NIGHTS = 10
FEWEST_FOR_SHAPE = 14
FEWEST = 3
#: A night worth learning from: this many hours, and this many points used.
MIN_HOURS = 5
MIN_POINTS = 15.0
#: Nights that must agree with each other before the battery counts as changed.
CHANGE_NIGHTS = 3
CHANGE = 0.12
AGREE = 0.08
_RIDGE = 20.0
_HUBER = 2.0


@dataclass(frozen=True)
class Night:
    """One stretch of discharging: energy out per hour, and the level at each
    hour's ends (one more than the hours)."""

    day: date
    start: int
    energy: np.ndarray
    level: np.ndarray

    @property
    def used(self) -> float:
        return float(self.level[0] - self.level[-1])

    @property
    def points_per_kwh(self) -> float:
        return self.used / float(self.energy.sum())


@dataclass(frozen=True)
class Curve:
    """Points per kWh by band (low, middle, high) and points an hour of standby."""

    bands: tuple[float, float, float]
    standby: float
    nights: int
    shaped: bool
    changed: date | None = None

    def run(self, energy: Sequence[float] | np.ndarray, start: float) -> np.ndarray:
        """The level hour by hour, from `start` and the energy taken out."""
        level = float(start)
        out = [level]
        for kwh in energy:
            after = level
            for _ in range(2):  # the band is that of the hour's middle
                band = self.bands[_band((level + after) / 2)]
                after = level - kwh * band - self.standby
            level = after
            out.append(level)
        return np.array(out)


def _band(level: float) -> int:
    return sum(level >= edge for edge in BAND_EDGES)


def find_nights(
    power: Mapping[int, float],
    level: Mapping[int, float],
    first: date,
    last: date,
    tz: tzinfo,
) -> list[Night]:
    """The longest discharge of each noon-to-noon day, from hourly means keyed by
    the hour's start (epoch seconds). `power` is kW, positive out of the battery.

    An hour's mean level is its level half-way through, so the energy between two
    such points is half of each hour."""
    out = []
    day = first
    while day <= last:
        noon = int(datetime(day.year, day.month, day.day, 12, tzinfo=tz).timestamp())
        day_of, day = day, day + timedelta(days=1)
        hours = [noon - noon % HOUR + HOUR * h for h in range(24)]
        if any(h not in power or h not in level for h in hours):
            continue
        p = np.array([power[h] for h in hours])
        lv = np.array([level[h] for h in hours])
        energy = (p[:-1] + p[1:]) / 2
        a, b = _longest(energy > 0.05)
        if b - a < MIN_HOURS or lv[a] - lv[b] < MIN_POINTS:
            continue
        out.append(
            Night(day_of, hours[a] + HOUR // 2, energy[a:b].copy(), lv[a : b + 1])
        )
    return out


def _longest(on: np.ndarray) -> tuple[int, int]:
    best = (0, 0)
    start: int | None = None
    for i, flag in enumerate([*on, False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    return best


def faulty(night: Night, points_per_kwh: float) -> bool:
    """Whether some hour of it can't be true: energy without the level moving, or
    the level moving without energy."""
    expected = night.energy * points_per_kwh
    seen = night.level[:-1] - night.level[1:]
    stuck = (expected > 5.0) & (seen < 0.25 * expected)
    jumped = (seen > 8.0) & (expected < 0.65 * seen)
    # Full, many batteries hold 100 % for a while: that hour is no fault.
    stuck &= night.level[1:] < 97.0
    return bool((stuck | jumped).any())


def _since_change(nights: Sequence[Night]) -> tuple[list[Night], date | None]:
    """The nights since the battery last changed, and that day."""
    q = [n.points_per_kwh for n in nights]
    for s in range(len(nights) - CHANGE_NIGHTS, 2, -1):
        before = float(np.median(q[max(0, s - 10) : s]))
        new = np.array(q[s : s + CHANGE_NIGHTS])
        moved = new / before - 1
        agree = bool((np.abs(new / np.median(new) - 1) <= AGREE).all())
        if agree and ((moved > CHANGE).all() or (moved < -CHANGE).all()):
            # The new nights soon fill the median too: step back to where the
            # new battery's own nights begin.
            now = float(np.median(new))
            while s > 3 and abs(q[s - 1] / now - 1) <= AGREE:
                s -= 1
            return list(nights[s:]), nights[s].day
    return list(nights), None


def usable(nights: Sequence[Night]) -> tuple[list[Night], date | None]:
    """The nights to learn from, oldest first, and when the battery changed."""
    recent = list(nights[-SHAPE_NIGHTS:])
    if len(recent) < FEWEST:
        return recent, None
    q = [n.points_per_kwh for n in recent]
    good = [
        n
        for i, n in enumerate(recent)
        if not faulty(n, float(np.median(q[max(0, i - 7) : i + 8])))
    ]
    return _since_change(good if len(good) >= FEWEST else recent)


def learn(nights: Sequence[Night]) -> Curve | None:
    """The curve these nights show (oldest first), or None for too few."""
    kept, changed = usable(nights)
    if len(kept) < FEWEST:
        return None
    if len(kept) < FEWEST_FOR_SHAPE:
        one = float(np.median([n.points_per_kwh for n in kept[-7:]]))
        return Curve((one, one, one), 0.0, len(kept), False, changed)
    shape = _fit(kept)
    scale = float(
        np.median(
            [
                n.used / max(n.level[0] - shape.run(n.energy, n.level[0])[-1], 1e-6)
                for n in kept[-LEVEL_NIGHTS:]
            ]
        )
    )
    low, middle, high = (b * scale for b in shape.bands)
    return Curve(
        (low, middle, high), shape.standby * scale, shape.nights, True, changed
    )


def _fit(nights: Sequence[Night]) -> Curve:
    energy = np.concatenate([n.energy for n in nights])
    used = np.concatenate([n.level[:-1] - n.level[1:] for n in nights])
    middle = np.concatenate([(n.level[:-1] + n.level[1:]) / 2 for n in nights])
    x = np.zeros((len(energy), 4))
    x[np.arange(len(energy)), np.digitize(middle, BAND_EDGES)] = energy
    x[:, 3] = 1.0
    plain = used.sum() / energy.sum()
    prior = np.array([plain, plain, plain, 0.0])
    pull = np.diag([_RIDGE, _RIDGE, _RIDGE, 1e-6])
    b = prior
    for _ in range(3):  # Huber weights: one odd hour must not bend the shape
        off = np.abs(used - x @ b) / np.maximum(0.8, 0.25 * np.abs(x @ b))
        w = np.where(off > _HUBER, _HUBER / np.maximum(off, 1e-9), 1.0)
        xw = x * w[:, None]
        b = np.linalg.solve(xw.T @ x + pull, xw.T @ used + pull @ prior)
    # A battery doesn't gain charge by standing, nor by giving energy.
    low, mid, high = (float(max(v, 0.25 * plain)) for v in b[:3])
    return Curve((low, mid, high), float(max(b[3], 0.0)), len(nights), True)


@dataclass(frozen=True)
class Tested:
    """One night predicted from the nights before it, given the energy that
    really left the battery. Points of level; `end` is signed (model - real)."""

    day: date
    end: float
    path: float
    settings_end: float
    settings_path: float
    faulty: bool


def test_nights(
    nights: Sequence[Night],
    settings_points_per_kwh: float | Mapping[date, float],
    last: int = 60,
) -> list[Tested]:
    """Every one of the last nights, predicted without having seen it."""
    out = []
    for i in range(max(FEWEST, len(nights) - last), len(nights)):
        curve = learn(nights[:i])
        if curve is None:
            continue
        n = nights[i]
        per = (
            settings_points_per_kwh.get(n.day)
            if isinstance(settings_points_per_kwh, Mapping)
            else settings_points_per_kwh
        )
        if per is None:
            continue
        mine = curve.run(n.energy, n.level[0]) - n.level
        fixed = n.level[0] - per * np.r_[0.0, np.cumsum(n.energy)] - n.level
        kept, _ = usable(nights[:i])
        typical = float(np.median([k.points_per_kwh for k in kept[-7:]]))
        out.append(
            Tested(
                n.day,
                float(mine[-1]),
                float(np.abs(mine[1:]).mean()),
                float(fixed[-1]),
                float(np.abs(fixed[1:]).mean()),
                faulty(n, typical),
            )
        )
    return out


def half_width(tested: Sequence[Tested], share: float = 0.9) -> float | None:
    """How far off, in points, the end of the night was on `share` of nights: the
    honest range round the next one. None below 10 nights."""
    off = sorted(abs(t.end) for t in tested[-60:])
    if len(off) < 10:
        return None
    return off[min(len(off), math.ceil(share * (len(off) + 1))) - 1]
