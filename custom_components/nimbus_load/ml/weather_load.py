"""How much of a load follows the weather: cooling on hot days, heating on
cold nights.

The pattern learner (pattern.py) repeats what the load did lately, so the day a
heatwave breaks it still expects the heatwave. This module splits a load's
history into the part that follows the temperature and the rest. The learner
forecasts the rest, and the weather's part is added back for the temperature
forecast ahead.

Two effects, each learned from the load's own history:

* hot: how far the highest temperature of the last hours stands above a base. A
  house stays warm for hours after the hottest moment.
* cold: how far the average of the last hours falls below a base.

Each has its own strength at night, in the morning, by day and in the evening,
and is never negative. The bases are learned too, from a range wide enough for
a cold or a tropical climate, and so is how many hours the building remembers. Nothing is configured, and a load that ignores
the weather (gas heating, no air conditioning, a pool pump) learns zero.

It checks itself: the weather's part is used only if the load's days really
rise and fall with it, and only while it doesn't make the last
CHECK_FOLDS * CHECK_DAYS days harder to forecast.

Pure numpy, no Home Assistant imports.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

STEPS_PER_DAY = 96
# Hours remembered (quarter hours): 4 or 16 for heat, 1, 6 or 24 for cold.
HOT_WINDOWS = (16, 64)
COLD_WINDOWS = (4, 24, 96)
HOT_BASES = (18.0, 20.0, 22.0, 24.0, 26.0, 28.0, 30.0, 32.0)
COLD_BASES = (6.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0)
# Local time of day (15-minute step) at which each part starts: night 02:00, day
# 08:00, afternoon 16:00, evening 19:00 (to 02:00: a warm house is cooled, and a
# cold one heated, well past midnight).
PART_EDGES = (8, 32, 64, 76)
PARTS = 4
# A day this old counts half as much.
HALF_LIFE_DAYS = 25.0
# Steadies the strengths until enough hot or cold hours have been seen
# (degrees squared, summed over quarter hours).
RIDGE = 40.0
# Beyond the hottest (coldest) hours on record the effect grows this many
# degrees more, and no further.
BEYOND_SEEN_C = 3.0
# Days of load and temperature before strengths are learned at all.
MIN_FIT_DAYS = 5
# Smaller than this share of the load at its most: no effect worth the name.
SMALLEST_SHARE = 0.05
# Cooling and heating together must explain this many times what the better
# one explains alone.
SECOND_EFFECT_GAIN = 1.1
# Of each effect, this many of the best settings are tried together.
TRIED_TOGETHER = 4
# The self-check: this many stretches of this many days, each forecast with
# strengths learned before it.
CHECK_FOLDS = 4
CHECK_DAYS = 4
# Against doing nothing, those stretches may come out at most this much worse:
# more means the effect has gone (an air conditioner removed).
CHECK_MAY_REACH = 1.15
# The load's days must rise and fall with the weather's part of them. Measured
# on one house and made-up homes: loads that cool or heat 0.6 to 0.97, chance
# fits (the best of 40 settings) on loads that don't, up to about 0.5.
MUST_FOLLOW = 0.5
# With less history than this, days that agree prove little: the stretches must
# then come out clearly better.
LONG_DAYS = 14
SHORT_MUST_REACH = 0.85
# A temperature hole up to this long takes the last reading; a longer one the
# same time a day earlier.
HOLD_STEPS = 24


def fill_temperature(temp: np.ndarray, n: int) -> np.ndarray | None:
    """`temp` without holes, or None when too little of its first n steps (the
    past) was really read."""
    ok = np.isfinite(temp)
    if ok[:n].sum() < MIN_FIT_DAYS * STEPS_PER_DAY:
        return None
    out = temp.astype(float).copy()
    first = int(np.flatnonzero(ok)[0])
    out[:first] = out[first]
    last = first
    for i in range(first + 1, len(out)):
        if ok[i]:
            last = i
        elif i - last <= HOLD_STEPS or i < STEPS_PER_DAY:
            out[i] = out[last]
        else:
            out[i] = out[i - STEPS_PER_DAY]
    return out


def _rolling_max(a: np.ndarray, w: int) -> np.ndarray:
    padded = np.concatenate([np.full(w - 1, a[0]), a])
    return np.lib.stride_tricks.sliding_window_view(padded, w).max(axis=1)


def _rolling_mean(a: np.ndarray, w: int) -> np.ndarray:
    padded = np.concatenate([[0.0], np.full(w - 1, a[0]), a])
    c = np.cumsum(padded)
    return (c[w:] - c[:-w]) / w


def _part_of_day(tod: np.ndarray) -> np.ndarray:
    return (np.searchsorted(np.asarray(PART_EDGES), tod, side="right") - 1) % PARTS


def _not_negative(gram: np.ndarray, xy: np.ndarray) -> np.ndarray:
    """Ridge least squares with every strength at or above zero."""
    keep = np.ones(len(xy), dtype=bool)
    beta = np.zeros(len(xy))
    for _ in range(len(xy)):
        beta[:] = 0.0
        if not keep.any():
            break
        beta[keep] = np.linalg.solve(gram[np.ix_(keep, keep)], xy[keep])
        if (beta >= 0).all():
            break
        keep &= beta > 0
    return np.maximum(beta, 0.0)


@dataclass(frozen=True)
class _Effect:
    """One effect: a temperature remembered over a window, past a base."""

    hot: bool
    window: int
    base: float

    def degrees(self, remembered: np.ndarray) -> np.ndarray:
        past = remembered - self.base if self.hot else self.base - remembered
        return np.maximum(past, 0.0)


_EFFECTS = tuple(
    [_Effect(True, w, b) for w in HOT_WINDOWS for b in HOT_BASES]
    + [_Effect(False, w, b) for w in COLD_WINDOWS for b in COLD_BASES]
)
_Fitted = list[tuple[_Effect, np.ndarray]]


class _Features:
    def __init__(self, temp: np.ndarray, tod0: int, n: int) -> None:
        self.n = n
        self.tod = (tod0 + np.arange(len(temp))) % STEPS_PER_DAY
        self.part = _part_of_day(self.tod)
        self.remembered = {(True, w): _rolling_max(temp, w) for w in HOT_WINDOWS}
        self.remembered |= {(False, w): _rolling_mean(temp, w) for w in COLD_WINDOWS}

    def fit(self, y: np.ndarray, end: int) -> _Fitted:
        """The effects and their strengths learned from y[:end]."""
        k = np.flatnonzero(np.isfinite(y[:end]))
        if len(k) < MIN_FIT_DAYS * STEPS_PER_DAY:
            return []
        w = 0.5 ** ((end - k) / STEPS_PER_DAY / HALF_LIFE_DAYS)
        tod, part = self.tod[k], self.part[k]
        total = np.bincount(tod, w, STEPS_PER_DAY) + 1e-9

        def centred(v: np.ndarray) -> np.ndarray:
            return v - (np.bincount(tod, w * v, STEPS_PER_DAY) / total)[tod]

        x = np.empty((len(k), len(_EFFECTS) * PARTS))
        for i, effect in enumerate(_EFFECTS):
            degrees = effect.degrees(self.remembered[effect.hot, effect.window][k])
            for q in range(PARTS):
                x[:, i * PARTS + q] = centred(np.where(part == q, degrees, 0.0))
        yc = centred(y[k])
        xw = x * w[:, None]
        gram, xy = xw.T @ x, xw.T @ yc

        def strengths(*effects: int) -> tuple[float, np.ndarray]:
            cols = np.concatenate(
                [np.arange(i * PARTS, (i + 1) * PARTS) for i in effects]
            )
            g, v = gram[np.ix_(cols, cols)], xy[cols]
            beta = _not_negative(g + RIDGE * np.eye(len(cols)), v)
            # what it explains, less the ridge's own cost
            return (
                float(2 * beta @ v - beta @ g @ beta - RIDGE * beta @ beta),
                beta,
            )

        alone = {i: strengths(i) for i in range(len(_EFFECTS))}
        ranked = sorted(alone, key=lambda i: -alone[i][0])
        gain, beta = alone[ranked[0]]
        if gain <= 0:
            return []
        best: _Fitted = [(_EFFECTS[ranked[0]], beta)]
        # Both only where the second one earns its place: on a load that only
        # cools, a little "heating" would otherwise mop up what is left over.
        to_beat = SECOND_EFFECT_GAIN * gain
        for h in [i for i in ranked if _EFFECTS[i].hot][:TRIED_TOGETHER]:
            for c in [i for i in ranked if not _EFFECTS[i].hot][:TRIED_TOGETHER]:
                if _EFFECTS[c].base >= _EFFECTS[h].base:
                    continue
                gain, beta = strengths(h, c)
                if gain > to_beat:
                    to_beat = gain
                    best = [(_EFFECTS[h], beta[:PARTS]), (_EFFECTS[c], beta[PARTS:])]
        return best

    def effect(self, fitted: _Fitted, end: int) -> np.ndarray:
        """The weather's part at every step, for strengths learned to `end`."""
        out = np.zeros(len(self.tod))
        for effect, beta in fitted:
            t = self.remembered[effect.hot, effect.window]
            seen = t[:end]
            t = (
                np.minimum(t, seen.max() + BEYOND_SEEN_C)
                if effect.hot
                else np.maximum(t, seen.min() - BEYOND_SEEN_C)
            )
            out += effect.degrees(t) * beta[self.part]
        return out


@dataclass(frozen=True)
class WeatherLoad:
    """The weather's part of a load, in the load's own unit."""

    past: np.ndarray
    ahead: np.ndarray
    fitted: _Fitted

    def describe(self) -> dict:
        """What was learned, for the forecast's attributes."""
        out: dict = {}
        for effect, beta in self.fitted:
            word = "cooling" if effect.hot else "heating"
            out[f"{word}_from_c"] = effect.base
            out[f"{word}_hours_remembered"] = effect.window / 4
            out[f"{word}_kw_per_c"] = [round(float(b), 4) for b in beta]
        out["next_24h_kwh"] = round(float(self.ahead[:STEPS_PER_DAY].sum()) / 4, 2)
        return out


def _follows(y: np.ndarray, effect: np.ndarray) -> bool:
    """Whether the load's daily means rise and fall with the weather's part."""
    days = len(y) // STEPS_PER_DAY
    by_day = y[len(y) - days * STEPS_PER_DAY :].reshape(days, STEPS_PER_DAY)
    part = effect[len(y) - days * STEPS_PER_DAY : len(y)].reshape(by_day.shape)
    known = np.isfinite(by_day)
    whole = known.mean(axis=1) >= 0.7
    if whole.sum() < MIN_FIT_DAYS:
        return False
    count = known[whole].sum(axis=1)
    a = np.where(known, by_day, 0.0)[whole].sum(axis=1) / count
    b = np.where(known, part, 0.0)[whole].sum(axis=1) / count
    if a.std() <= 0 or b.std() <= 0:
        return False
    return float(np.corrcoef(a, b)[0, 1]) >= MUST_FOLLOW


def _helps(feat: _Features, y: np.ndarray) -> bool:
    """Whether it would have kept the last weeks at least as easy to forecast:
    each quarter of a day from the three days before it, with and without the
    change in weather."""
    n, quarter = feat.n, STEPS_PER_DAY // 4
    without = with_it = 0.0
    for fold in range(CHECK_FOLDS, 0, -1):
        start = n - fold * CHECK_DAYS * STEPS_PER_DAY
        if start < MIN_FIT_DAYS * STEPS_PER_DAY:
            continue
        fitted = feat.fit(y, start)
        if not fitted:
            continue
        effect = feat.effect(fitted, start)
        for a in range(start, start + CHECK_DAYS * STEPS_PER_DAY, quarter):
            idx = np.arange(a, a + quarter)
            back = [idx - d * STEPS_PER_DAY for d in (1, 2, 3)]
            ok = np.isfinite(y[idx]) & np.isfinite(sum(y[b] for b in back))
            if ok.sum() < quarter // 2:
                continue
            miss = (y[idx] - sum(y[b] for b in back) / 3)[ok].mean()
            change = (effect[idx] - sum(effect[b] for b in back) / 3)[ok].mean()
            without += abs(miss)
            with_it += abs(miss - change)
    known = np.isfinite(y).sum() / STEPS_PER_DAY
    reach = CHECK_MAY_REACH if known >= LONG_DAYS else SHORT_MUST_REACH
    # Nothing could be checked: not used.
    return without > 0 and with_it <= reach * without


def split(y: np.ndarray, temp: np.ndarray, tod0: int) -> tuple[WeatherLoad | None, str]:
    """The weather's part of `y` and of the steps ahead, and a word on why.

    y     the load's quarter-hour means up to now (NaN where unknown)
    temp  temperature on the same axis, running on through the steps ahead
    tod0  local time-of-day step (0-95) of index 0
    """
    n = len(y)
    filled = fill_temperature(temp, n)
    if filled is None:
        return None, "too_little_temperature"
    # Learned only from hours whose temperature was really read.
    y = np.where(np.isfinite(temp[:n]), y, np.nan)
    feat = _Features(filled, tod0, n)
    fitted = feat.fit(y, n)
    if not fitted:
        return None, "no_effect"
    effect = feat.effect(fitted, n)
    if effect.max() < SMALLEST_SHARE * np.nanmean(np.abs(y)):
        return None, "no_effect"
    if not _follows(y, effect[:n]):
        return None, "no_effect"
    if not _helps(feat, y):
        return None, "not_better"
    return WeatherLoad(past=effect[:n], ahead=effect[n:], fitted=fitted), "on"
