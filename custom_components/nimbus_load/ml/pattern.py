"""Learn how the house is using power right now, and forecast from that.

Drop-in adaptation layer for the Nimbus load forecast. Pure Python + numpy,
no Home Assistant imports, about 0.2 s a call on 60 days of 15-minute data.
Same call as ml/pattern.py:

    adapt_forecast(base, stamps, series, profile_fn) -> (values, info)

plus three optional keyword inputs (all default to None):

    sub_meters  {name: {step_start: kW}}  15-minute means of big loads that
                are INSIDE the total and run in bursts (a car charger). Each
                is taken out of the total before learning, forecast on its
                own, and added back. Without it, one-off bursts are found
                from the total itself (cruder).
    temps       {step_start: degC}  measured temperature for the past and
                the forecast for the hours ahead. Used by the state expert
                only; small measured gain; safe to leave out.
    past_bases  {origin: [kW, ...]}  the model's own earlier forecasts. With
                them the model is scored on what it really said; without
                them its weekday-and-time profile stands in. No measured
                gain on the reference house; kept for houses where the model
                is strong.

How it works
------------
1. Experts. Several simple forecasters each say what the house (total minus
   burst loads) will do, from the load's own history only:
     profile  the model's weekday-and-time profile (profile_fn)
     d1/d3/d7 the same time of day over the last 1 / 3 / 7 days
     m9       the median of the same time of day over the last 9 days
     ana      pattern match: the days whose previous 24 h looked most like
              the last 24 h, and what the house did next on those days
     reg      the state expert (class _State): how far the house is from
              its usual day right now (last hour, last 6 h, last 24 h,
              yesterday at the target's time, forecast temperature), and
              how much of that carries to each later hour, with the
              carry-over LEARNT from this house by a small ridge regression
              per (horizon, time of day)
     model    the trained model's own forecast (`base`)
   The profile-like experts also come "anchored" (+a2, +a6): shifted by how
   far the last hour sits from what that expert expected for it, the shift
   fading over about 1.5 h or 6 h.
2. Self-check (no look-ahead). The same experts are re-run at earlier
   moments (every 3 h over the last 10 days), each from only what was known
   then, and scored against what the house then did. Scores are kept per
   horizon band (0-1 h, 1-4 h, 4-12 h, 12-24 h) AND time of day of the
   target (night, morning, daytime, evening): the best view of tonight is
   rarely the best view of tomorrow's midday. Recent moments, and moments
   at this time of day, count more.
3. Blend. In each cell the experts are weighted by 1 / error**SKILL_POWER,
   so the forecast follows whichever view of the house has been right
   lately and changes its mind when the house changes.
4. Recent-miss correction. Part of what the blend itself got wrong at each
   time of day over the last days (fading with age) is added back.
5. Burst loads (car charger) are forecast apart and added on top: a running
   session carries on for what is left of a typical run; a habit "on days
   like today" (already ran today, or not) comes back at its usual time.

Nothing at or after the first stamp is ever read from `series`.

info: "pattern" (on / off / too_little_history), "pattern_weights" (top
experts per cell), "p10"/"p90" (an 80 % band from the blend's own recent
misses), "sub_forecast" (the burst-load part of the values), "sub_expected"
(chance-weighted burst load, for energy planning), "sub_meters" (notes),
"temperature" (used / not given), "weather" (the part that follows the
temperature, weather_load.py: on / why not, and its strengths).
"""

from __future__ import annotations

import math
import warnings
from bisect import bisect_right
from datetime import datetime, timedelta

import numpy as np

try:
    from .weather_load import split as _split_weather
except ImportError:  # run outside the package (tests, tools)
    from weather_load import split as _split_weather  # type: ignore[no-redef]

STEP_MINUTES = 15
STEPS_PER_DAY = 24 * 60 // STEP_MINUTES
# History used (days). 60 covers the model's 45 days and a few same weekdays.
HISTORY_DAYS = 60
# Pattern match: hours of recent load compared, and how many closest days used.
MATCH_WINDOW_STEPS = STEPS_PER_DAY
ANALOGUE_COUNT = 5
# In the pattern match, a day this many days old counts half as much.
ANALOGUE_HALF_LIFE_DAYS = 10.0
# A window needs this share of real values to be used.
MIN_COVERAGE = 0.7
# Anchoring: the last hour's surprise fades with these time constants (steps).
ANCHOR_STEPS = 2
ANCHOR_TAUS = {"a2": 6.0, "a6": 24.0}
# Self-check: earlier moments re-forecast, every SKILL_STRIDE steps back.
SKILL_DAYS = 10
SKILL_STRIDE = 12
# A self-check moment this many days old counts half.
SKILL_HALF_LIFE_DAYS = 3.0
# Moments at the opposite time of day count this much (same time counts 1).
SKILL_OFF_TOD_WEIGHT = 0.35
# Horizon bands (steps): 0-1 h, 1-4 h, 4-12 h, 12-24 h, beyond.
HORIZON_BANDS = ((0, 4), (4, 16), (16, 48), (48, 96), (96, 10_000))
# Targets are also scored apart by time of day (hours): night, morning,
# daytime, evening. The best view of tonight is rarely the best view of
# tomorrow's midday.
# In the stamps' own time (UTC). Measured 26 Dec 2026: it makes no difference
# where in the day the edges sit (one house at seven offsets, and simulated homes
# in four time zones: within 3 % either way), so they are not moved to local time.
TOD_BUCKET_EDGES = (0, 6, 9, 16, 22)  # 22-24 joins the night bucket
# Each (band, time-of-day) score is steadied by this many "samples" of the
# band's score over all times of day.
POOL_SAMPLES = 20.0
# Misses are scored as |error| ** LOSS_EXP (1 = absolute, 2 = squared), and
# weights go as 1 / mean-score ** SKILL_POWER. 12 is sharp: an expert 10 %
# better than another gets about 3 times its weight. Measured: 4, 8, 16 all
# within 0.005 kW of each other; sharper helps the night a little.
LOSS_EXP = 1.0
SKILL_POWER = 12.0
# The experts kept (others were tried and add nothing on the reference
# house; see RESULTS.md). None = keep every variant.
EXPERTS: tuple | None = (
    "profile+a6",
    "d1+a2",
    "d3+a2",
    "d7",
    "d7+a2",
    "d7+a6",
    "m9+a2",
    "ana",
    "ana+a2",
    "ana+a6",
)
# Without past_bases, the model is scored through this stand-in.
MODEL_STAND_IN = "profile+a6"
# The state expert is re-fitted at checkpoints this many days apart, so its
# earlier forecasts are scored with coefficients fitted before them.
REG_CHECK_DAYS = 2
# Share of the burst loads' weekday-and-time average taken out of the
# model's forecast (the model leans about half on that average).
MODEL_SUB_SHARE = 0.5
# Experts switched off (names or prefixes), for trials.
DISABLED: tuple = ()
# Share of the blend's own recent time-of-day miss added back, and its fade.
MISS_SHARE = 0.3
MISS_HALF_LIFE_DAYS = 2.0
# Sub-meter (car charger): on above this power. A habit is "on at this time
# on at least HABIT_SHARE of the days like today among the last HABIT_DAYS"
# (see _sub_forecast).
SUB_ON_KW = 1.0
HABIT_DAYS = 45
HABIT_SHARE = 0.6
# Without a sub-meter: a step this far above the 24-hour median is a burst;
# bursts near this time on BURST_HABIT_DAYS of the last 7 days are a habit.
BURST_KW = 5.0
BURST_HABIT_DAYS = 3
# A load is running now when the house has held this much more than the forecast
# explains for HELD_MINUTES (a kettle has not), and has stopped when the house
# has held this much less.
JUMP_KW = 3.0
HELD_MINUTES = 5


# --------------------------------------------------------------------------
# series helpers
# --------------------------------------------------------------------------
def grid_means(events, start: datetime, end: datetime) -> dict[datetime, float]:
    """Time-weighted 15-minute means of a change-only (time, value) series.

    A value holds until the next event; NaN marks a gap; a step with less
    than half its time covered is left out. Keys are step starts from
    `start` (on a quarter hour). Same contract as ml/pattern.py.
    """
    out: dict[datetime, float] = {}
    if not events:
        return out
    times = [e[0] for e in events]
    step = timedelta(minutes=STEP_MINUTES)
    half = step.total_seconds() / 2
    t = start
    j = bisect_right(times, t) - 1
    n = len(events)
    while t < end:
        b = t + step
        while j + 1 < n and times[j + 1] <= t:
            j += 1
        covered = total = 0.0
        cur_t = t
        k = j
        cur_v = events[k][1] if k >= 0 and times[k] <= t else None
        if cur_v is None:
            k = -1 if (k < 0 or times[k] > t) else k
        i = k + 1
        while True:
            nxt = times[i] if i < n and times[i] < b else b
            if cur_v is not None and math.isfinite(cur_v) and nxt > cur_t:
                secs = (nxt - cur_t).total_seconds()
                covered += secs
                total += cur_v * secs
            if nxt >= b:
                break
            cur_t, cur_v = nxt, events[i][1]
            i += 1
        if covered >= half:
            out[t] = total / covered
        t = b
    return out


def _dense(series: dict[datetime, float], anchor: datetime, n: int) -> np.ndarray:
    """`series` as an array of the n steps before `anchor` (NaN = no value)."""
    out = np.full(n, np.nan)
    step = timedelta(minutes=STEP_MINUTES)
    start = anchor - step * n
    for t, v in series.items():
        if t < start or t >= anchor or v is None:
            continue
        i = int((t - start).total_seconds() // (STEP_MINUTES * 60))
        if 0 <= i < n and (t - start) == step * i:
            out[i] = v
    return out


def _nanmean(a: np.ndarray, axis=None, weights=None):
    """Mean ignoring NaN (optionally weighted along axis 0); NaN if empty."""
    ok = np.isfinite(a)
    if weights is None:
        w = ok.astype(float)
    else:
        w = ok * weights.reshape((-1,) + (1,) * (a.ndim - 1))
    num = np.where(ok, a, 0.0) * w
    den = w.sum(axis=axis)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(
            den > 0, num.sum(axis=axis) / np.where(den > 0, den, 1.0), np.nan
        )


def _take(y: np.ndarray, idx: np.ndarray, end: int) -> np.ndarray:
    """y[idx] where 0 <= idx < end, NaN elsewhere (nothing at or after `end`
    is ever read: that is the no-look-ahead guard)."""
    ok = (idx >= 0) & (idx < end)
    out = np.full(idx.shape, np.nan)
    out[ok] = y[idx[ok]]
    return out


# --------------------------------------------------------------------------
# experts
# --------------------------------------------------------------------------
def _tod_mean(y, e, s, days, half_life):
    """Same time of day over the last `days` days, from y[:e]; s = step
    offsets (may be negative = hindcast)."""
    d = np.arange(1, days + 1)[:, None]
    extra = np.maximum(s, 0)[None, :] // STEPS_PER_DAY  # beyond 24 h use older days
    idx = e + s[None, :] - STEPS_PER_DAY * (d + extra)
    w = 0.5 ** ((np.arange(days)) / half_life)
    return _nanmean(_take(y, idx, e), axis=0, weights=w)


def _tod_median(y, e, s, days):
    """Median of the same time of day over the last `days` days."""
    d = np.arange(1, days + 1)[:, None]
    extra = np.maximum(s, 0)[None, :] // STEPS_PER_DAY
    idx = e + s[None, :] - STEPS_PER_DAY * (d + extra)
    v = _take(y, idx, e)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # an all-NaN column is fine: NaN out
        return np.nanmedian(v, axis=0)


def _analogue(y, e, s):
    """Pattern match from y[:e]: forecast at offsets s (negative = what the
    matched days did in their own last hour)."""
    W = MATCH_WINDOW_STEPS
    if e < 2 * W:
        return np.full(s.shape, np.nan)
    now = y[e - W : e]
    if np.isfinite(now).mean() < MIN_COVERAGE:
        return np.full(s.shape, np.nan)
    maxd = min(HISTORY_DAYS - 1, (e - W) // STEPS_PER_DAY)
    if maxd < 1:
        return np.full(s.shape, np.nan)
    d = np.arange(1, maxd + 1)
    wi = (e - W + np.arange(W))[None, :] - STEPS_PER_DAY * d[:, None]
    cand = y[wi]
    diff = np.abs(cand - now[None, :])
    ok = np.isfinite(diff)
    cover = ok.mean(axis=1)
    dist = np.where(cover >= MIN_COVERAGE, _nanmean(diff, axis=1), np.inf)
    if not np.isfinite(dist).any():
        return np.full(s.shape, np.nan)
    scale = max(float(np.median(dist[np.isfinite(dist)])), 1e-3)
    w = np.exp(-dist / scale) * 0.5 ** ((d - 1) / ANALOGUE_HALF_LIFE_DAYS)
    top = np.argsort(-w)[:ANALOGUE_COUNT]
    fi = e + s[None, :] - STEPS_PER_DAY * d[top][:, None]
    return _nanmean(_take(y, fi, e), axis=0, weights=w[top])


def _experts(
    y: np.ndarray, prof: np.ndarray, e: int, steps: int
) -> dict[str, np.ndarray]:
    """Every expert's forecast for `steps` steps from index e, from y[:e].

    `prof` is the model profile on the same index axis (extends past len(y)).
    """
    A = ANCHOR_STEPS
    s = np.arange(-A, steps)
    last = y[e - A : e] if e >= A else np.full(A, np.nan)
    raw = {
        "profile": _take(prof, e + s, len(prof)),
        "d1": _tod_mean(y, e, s, 1, 1.0),
        "d3": _tod_mean(y, e, s, 3, 2.0),
        "d7": _tod_mean(y, e, s, 7, 4.0),
        "m9": _tod_median(y, e, s, 9),
        "ana": _analogue(y, e, s),
    }
    for name in list(raw):
        if any(name == x or name.startswith(x) for x in DISABLED):
            del raw[name]
    out: dict[str, np.ndarray] = {}
    k = np.arange(steps)
    for name, f in raw.items():
        fc = f[A:]
        out[name] = fc
        r0 = _nanmean(last - f[:A])
        if not np.isfinite(r0):
            continue
        for tag, tau in ANCHOR_TAUS.items():
            fade = 1.0 if math.isinf(tau) else np.exp(-(k + 1) / tau)
            out[f"{name}+{tag}"] = (
                np.maximum(fc + r0 * fade, 0.0) if name != "profile" else fc + r0 * fade
            )
    if EXPERTS is not None:
        out = {m: v for m, v in out.items() if m in EXPERTS}
    return out


def _band_index(steps: int) -> np.ndarray:
    b = np.zeros(steps, dtype=int)
    for i, (lo, hi) in enumerate(HORIZON_BANDS):
        b[lo : min(hi, steps)] = i
    return b


# --------------------------------------------------------------------------
# sub-meters and bursts
# --------------------------------------------------------------------------
def _runs(on: np.ndarray) -> list[tuple[int, int]]:
    """(start, end) of every stretch that is on."""
    edges = np.flatnonzero(np.diff(np.r_[0, on.astype(int), 0]))
    return [(int(a), int(b)) for a, b in zip(edges[0::2], edges[1::2], strict=True)]


def _steps_left(earlier: list[int], elapsed: int) -> int:
    """How many more steps a run that has lasted `elapsed` goes on: as the
    typical earlier run that lasted longer did, or an hour when none did."""
    longer = [r for r in earlier if r > elapsed]
    if longer:
        return max(1, round(float(np.median(longer)) - elapsed))
    return STEPS_PER_DAY // 24


def _runs_like(c: np.ndarray, kw: float) -> list[int]:
    """Lengths of the earlier runs in c of about this power, in steps. A run
    shorter than its quarter hours shows less than its power there."""
    out = []
    for a, b in _runs(c > SUB_ON_KW):
        low = 0.25 if b - a <= 2 else 0.6
        if b < len(c) and low * kw <= float(c[a:b].max()) <= 1.6 * kw:
            out.append(b - a)
    return out


def _cycles(c: np.ndarray) -> bool:
    """Whether a load has been going on and off by itself over the last three
    hours (a heat pump, a thermostat): one reading of it then says little. A
    charger that now and then changes its power has not."""
    last = c[-STEPS_PER_DAY // 8 :]
    if np.count_nonzero(np.diff((last > SUB_ON_KW).astype(int))) >= 3:
        return True
    return bool(
        np.count_nonzero(np.abs(np.diff(last)) > 0.25 * last.max())
        >= STEPS_PER_DAY // 19
    )


def _sub_forecast(
    c: np.ndarray,
    steps: int,
    tod_now: int,
    now_kw: float | None = None,
    metered: bool = False,
) -> tuple[np.ndarray, np.ndarray, str]:
    """(forecast, expected, note) for one burst load from its history c[:n].

    `forecast` is the most likely course (what goes into the load forecast);
    `expected` is the chance-weighted average, for a planner that wants
    energy rather than the most likely course.

    Running now: it carries on at its present power for what is left of a
    typical run (the median length of earlier runs that lasted at least
    this long; at least one more step).
    Habit, learnt from days like today: the past HABIT_DAYS days are split
    by whether the load had already run by this time of day. Among the days
    that match today, the share that ran at each later time is the chance;
    at HABIT_SHARE or more it goes into the forecast at its usual power.
    (A car that charged this morning and paused often resumes after lunch;
    a car that has not charged by mid-afternoon rarely starts.)
    `tod_now` is the time-of-day step (0..95) of the first forecast step.
    `now_kw`, when given, is its power at this moment: it settles whether it
    is running, and at what power, unless the load goes on and off by itself
    (told only for one with its own meter, `metered`).
    """
    n = len(c)
    out: np.ndarray = np.zeros(steps)
    expected: np.ndarray = np.zeros(steps)
    on = np.nan_to_num(c) > SUB_ON_KW
    note = "off"
    if not on.any() and (now_kw is None or now_kw <= SUB_ON_KW):
        return out, expected, "never ran"
    # run lengths of earlier sessions
    every = _runs(on)
    runs = [e - s0 for s0, e in every if e < n]
    cycling = metered and _cycles(c)
    # One that was on stays on down to half the threshold, so a load that
    # hovers around it doesn't flicker.
    running = bool(on[-1]) and (now_kw is None or now_kw > SUB_ON_KW / 2)
    running = running or (now_kw is not None and now_kw > SUB_ON_KW)
    if cycling:
        # Its average, for the next hour; its habit below says the rest.
        running = False
        note = "on and off"
    if running:
        begun = every[-1][0] if on[-1] else n
        elapsed = n - begun if on[-1] else 0
        left = _steps_left(runs, elapsed)
        out[: min(left, steps)] = (
            now_kw if now_kw is not None else float(np.mean(c[max(begun, n - 2) : n]))
        )
        note = f"running, about {left * STEP_MINUTES} min left"
    # days like today
    days = min(HABIT_DAYS, (n - tod_now) // STEPS_PER_DAY)
    if days >= 3:
        d = np.arange(1, days + 1)
        day0 = n - tod_now - STEPS_PER_DAY * d  # index of each past day's midnight
        ran_by_now = (
            np.array([on[i : i + tod_now].any() for i in day0])
            if tod_now
            else np.zeros(days, dtype=bool)
        )
        today = bool(on[n - tod_now : n].any()) if tod_now else False
        like = ran_by_now == today
        if like.sum() >= 3:
            s = np.arange(steps)
            # the rest of today from days like today; later days from all days
            same_day = (tod_now + s) < STEPS_PER_DAY
            # a target beyond today maps to the same time of day on past days
            wrap = ((tod_now + s) // STEPS_PER_DAY) * STEPS_PER_DAY
            idx = day0[:, None] + (tod_now + s - wrap)[None, :]
            v = np.where(
                (idx >= 0) & (idx < n), np.nan_to_num(c)[np.clip(idx, 0, n - 1)], 0.0
            )
            ran = v > SUB_ON_KW
            wl = np.where(same_day[None, :], like[:, None], True)
            cnt = wl.sum(axis=0)
            share = (ran & wl).sum(axis=0) / np.maximum(cnt, 1)
            usual = np.where(ran & wl, v, 0.0).sum(axis=0) / np.maximum(
                (ran & wl).sum(axis=0), 1
            )
            expected = share * usual
            habit = (share >= HABIT_SHARE) & (out == 0)
            if habit.any():
                # what it averages at that time, not only while it is on
                out = np.where(habit, expected if cycling else usual, out)
                note += ", habit on days like today"
    if cycling:
        out[: STEPS_PER_DAY // 24] = float(np.mean(c[-STEPS_PER_DAY // 8 :]))
    # An ordinary load (an air conditioner, a pump) is on at different hours: at
    # those its average, not nothing, or the house's forecast loses it. A burst (a
    # car) stays the most likely course.
    if metered and float(c.max(initial=0.0)) < BURST_KW:
        out = np.where(out > 0, out, expected)
    expected = np.where(out > 0, out, expected)
    return out, expected, note


def _strip_bursts(y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(y without one-off bursts, the burst part). Used when no sub-meter is
    given. A burst is a step BURST_KW above the median of the 24 h around
    it; kept when it is a habit (near this time on BURST_HABIT_DAYS of the
    previous 7 days)."""
    n = len(y)
    half = STEPS_PER_DAY // 2
    med = np.full(n, np.nan)
    for i in range(n):
        w = y[max(0, i - half) : min(n, i + half)]
        w = w[np.isfinite(w)]
        if w.size:
            med[i] = np.median(w)
    burst = np.isfinite(y) & (y - med > BURST_KW)
    near = burst.copy()
    for j in range(1, 5):
        near[j:] |= burst[:-j]
        near[:-j] |= burst[j:]
    days = np.zeros(n, dtype=int)
    for d in range(1, 8):
        sh = np.zeros(n, dtype=bool)
        sh[d * STEPS_PER_DAY :] = (
            near[: n - d * STEPS_PER_DAY] if n > d * STEPS_PER_DAY else False
        )
        days += sh
    one_off = burst & (days < BURST_HABIT_DAYS)
    clean = np.where(one_off, med, y)
    return clean, np.where(one_off, y - med, 0.0)


# --------------------------------------------------------------------------
# the state expert ("reg"): what the house's present state says about later
# --------------------------------------------------------------------------
# The house's usual day is the 7-day same-time mean (expert d7). How far the
# house is from that right now carries forward, and how much of it carries
# to which hours is LEARNT from this house's own history, not assumed:
#   r1   last hour above/below usual        (someone is cooking; AC is on)
#   r6   last 6 hours above/below usual
#   r24  last 24 hours above/below usual    (a full house, a hot spell)
#   xy   yesterday at the target's time of day above/below usual
#        (guests who were here last night are likely here tonight)
#   ta   forecast temperature at the target above/below the same hours of
#        the last 7 days (only when temperatures are given)
# One small ridge regression per (horizon band, time of day of the target).
REG_FEATURES = 5
REG_RIDGE = 5.0
# A training sample this many days old counts half.
REG_HALF_LIFE_DAYS = 10.0
# Training origins every this many steps (1 h).
REG_STRIDE = 4
REG_BASE_DAYS = 7
REG_BASE_HALF_LIFE = 4.0
# "Yesterday at the target's time" is averaged over +- this many steps.
REG_XY_HALF = 2
# Robust fit: after a first least-squares pass, samples that missed by more
# than this (kW) are down-weighted (Huber), REG_ROBUST_PASSES times, so a
# kettle or an oven does not bend the coefficients. 0 passes = plain ridge.
REG_HUBER_KW = 0.5
REG_ROBUST_PASSES = 0


def _roll(x: np.ndarray, w: int) -> np.ndarray:
    """out[e] = mean of x[e-w:e] ignoring NaN (NaN if under half present)."""
    ok = np.isfinite(x)
    c = np.concatenate([[0.0], np.cumsum(np.where(ok, x, 0.0))])
    k = np.concatenate([[0], np.cumsum(ok)])
    out = np.full(len(x) + 1, np.nan)
    i = np.arange(w, len(x) + 1)
    cnt = k[i] - k[i - w]
    out[w:] = np.where(
        cnt >= max(1, w // 2), (c[i] - c[i - w]) / np.maximum(cnt, 1), np.nan
    )
    return out


def _usual(x: np.ndarray, length: int) -> np.ndarray:
    """Same-time mean of the previous REG_BASE_DAYS days, for indices
    0..length-1 (may run past len(x): then only values inside x are used,
    older days standing in beyond 24 h)."""
    n = len(x)
    i = np.arange(length)
    extra = np.maximum(i - n, 0) // STEPS_PER_DAY
    d = np.arange(1, REG_BASE_DAYS + 1)[:, None]
    idx = i[None, :] - STEPS_PER_DAY * (d + extra[None, :])
    w = 0.5 ** (np.arange(REG_BASE_DAYS) / REG_BASE_HALF_LIFE)
    return _nanmean(_take(x, idx, n), axis=0, weights=w)


class _State:
    """Everything the state expert needs, computed once from y[:n]."""

    def __init__(
        self,
        y: np.ndarray,
        steps: int,
        temp: np.ndarray | None,
        bucket_of_tod: np.ndarray,
        tod0: int,
        nq: int,
    ):
        n = len(y)
        self.n, self.y, self.nq = n, y, nq
        self.usual = _usual(y, n + steps)
        self.R = y - self.usual[:n]
        self.r1 = _roll(self.R, 4)
        self.r6 = _roll(self.R, 24)
        self.r24 = _roll(self.R, STEPS_PER_DAY)
        self.rc = _roll(self.R, 2 * REG_XY_HALF + 1)
        self.rl = _roll(self.R, REG_XY_HALF + 1)
        self.bucket_of_tod = bucket_of_tod
        self.tod0 = tod0  # time-of-day step of index 0
        if temp is not None and np.isfinite(temp).sum() > 3 * STEPS_PER_DAY:
            full = np.full(n + steps, np.nan)
            m = min(len(temp), n + steps)
            full[:m] = temp[:m]
            self.ta = full - _usual(full[:n], n + steps)
        else:
            self.ta = None

    def features(self, e: np.ndarray, s: np.ndarray) -> np.ndarray:
        """(len(e), len(s), REG_FEATURES); only y[:e] is used for origin e."""
        n = self.n
        E = e[:, None]
        S = s[None, :]
        j = E + S - STEPS_PER_DAY  # yesterday at the target's time
        k = REG_XY_HALF
        centred = np.where(
            (j + k + 1 <= E) & (j - k >= 0), self.rc[np.clip(j + k + 1, 0, n)], np.nan
        )
        left = np.where(
            (j + 1 <= E) & (j - k >= 0), self.rl[np.clip(j + 1, 0, n)], np.nan
        )
        xy = np.where(np.isfinite(centred), centred, left)
        X = np.zeros((len(e), len(s), REG_FEATURES))
        X[:, :, 0] = self.r1[e][:, None]
        X[:, :, 1] = self.r6[e][:, None]
        X[:, :, 2] = self.r24[e][:, None]
        X[:, :, 3] = xy
        if self.ta is not None:
            t = E + S
            X[:, :, 4] = np.where(
                t < len(self.ta), self.ta[np.clip(t, 0, len(self.ta) - 1)], np.nan
            )
        return np.nan_to_num(X)

    def cell(self, e: np.ndarray, s: np.ndarray) -> np.ndarray:
        band = _band_index(int(s.max()) + 1)[s]
        band = np.minimum(band, len(HORIZON_BANDS) - 2)  # beyond 24 h: as 12-24 h
        q = self.bucket_of_tod[(self.tod0 + e[:, None] + s[None, :]) % STEPS_PER_DAY]
        return band[None, :] * self.nq + q

    def fit(self, fit_end: int) -> np.ndarray | None:
        """Coefficients from every (origin, target) pair whose target lies
        before fit_end."""
        first = (REG_BASE_DAYS + 1) * STEPS_PER_DAY
        # start where a week of history exists
        known = np.flatnonzero(np.isfinite(self.y))
        if known.size:
            first = max(first, int(known[0]) + 3 * STEPS_PER_DAY)
        e = np.arange(first, fit_end, REG_STRIDE)
        if len(e) < 2 * STEPS_PER_DAY // REG_STRIDE:
            return None
        s = np.arange(STEPS_PER_DAY)
        X = self.features(e, s)
        tgt = e[:, None] + s[None, :]
        ok = tgt < fit_end
        t = np.where(ok, self.R[np.clip(tgt, 0, self.n - 1)], np.nan)
        ok &= np.isfinite(t)
        w = np.where(
            ok, 0.5 ** ((fit_end - tgt) / STEPS_PER_DAY / REG_HALF_LIFE_DAYS), 0.0
        )
        c = self.cell(e, s)
        ncell = (len(HORIZON_BANDS) - 1) * self.nq
        beta = np.zeros((ncell, REG_FEATURES))
        Xf = X.reshape(-1, REG_FEATURES)
        wf = w.ravel()
        tf = np.nan_to_num(t).ravel()
        cf = c.ravel()
        eye = REG_RIDGE * np.eye(REG_FEATURES)
        for cc in range(ncell):
            m = (cf == cc) & (wf > 0)
            if m.sum() < 50:
                continue
            Xm = Xf[m]
            wm = wf[m]
            tm = tf[m]
            Xw = Xm * wm[:, None]
            b = np.linalg.solve(Xw.T @ Xm + eye, Xw.T @ tm)
            for _ in range(REG_ROBUST_PASSES):
                r = np.abs(tm - Xm @ b)
                hw = wm * np.where(
                    r > REG_HUBER_KW, REG_HUBER_KW / np.maximum(r, 1e-9), 1.0
                )
                Xw = Xm * hw[:, None]
                b = np.linalg.solve(Xw.T @ Xm + eye, Xw.T @ tm)
            beta[cc] = b
        return beta

    def forecast(self, beta: np.ndarray, e: int, h: int) -> np.ndarray:
        s = np.arange(h)
        ea = np.array([e])
        X = self.features(ea, s)[0]
        c = self.cell(ea, s)[0]
        # For an earlier origin (h <= 24 h) usual[e + s] only reads y before e.
        usual = self.usual[e : e + h]
        return np.maximum(usual + (X * beta[c]).sum(axis=1), 0.0)


# --------------------------------------------------------------------------
# the forecast
# --------------------------------------------------------------------------
def adapt_forecast(
    base: list[float],
    stamps: list[datetime],
    series: dict[datetime, float],
    profile_fn,
    *,
    sub_meters: dict[str, dict[datetime, float]] | None = None,
    temps: dict[datetime, float] | None = None,
    past_bases: dict[datetime, list[float]] | None = None,
    weather: bool = True,
    local_offset_steps: int = 0,
    older: dict[datetime, float] | None = None,
    sub_now: dict[str, float] | None = None,
    held_now: tuple[float, float] | None = None,
    planned_now: float = 0.0,
    _debug: bool = False,
) -> tuple[list[float], dict]:
    """The model's forecast `base` (one value per stamp; the first stamp may
    be an off-grid "now", the rest 15-minute steps) replaced by the blend of
    experts that has tracked the house best lately. Returns (values, info).

    series      {step_start: kW} the load's own 15-minute means up to now
                (grid_means()); 10+ days wanted, 60 used.
    profile_fn  profile_fn(ts) -> the model's weekday-and-time value or None.
    sub_meters  optional {name: {step_start: kW}}: burst loads inside the
                total (car charger), same grid as `series`.
    temps       optional {step_start: degC}: measured temperature for the
                past AND the forecast for the stamps ahead, on the same
                grid (gaps are fine; held up to 90 minutes).
    past_bases  optional {origin: [kW per 15 min from origin]}: the model's
                own earlier forecasts, to score the model on what it said.
    weather     with `temps`: take the part that follows the temperature out
                before learning, and add it back for the temperatures ahead.
    local_offset_steps  local time minus the stamps' own, in 15-minute steps:
                people cool and heat by the local time of day.
    older       the load's hourly means, on the same grid, from before `series`
                begins: Home Assistant keeps readings for 10 days unless told
                otherwise, too few hot and cold days to learn the weather from.
                Only the weather's part is learned from them.
    sub_now     optional {name: kW}: what each burst load draws at this
                moment, so one that started (or stopped) since the last full
                quarter hour is seen at once.
    held_now    optional (lowest, highest) kW of the load itself over the last
                HELD_MINUTES: a big load without a meter of its own shows as
                a level the forecast can't explain.
    planned_now what loads that are planned on their own draw of it now, kW:
                explained, so never carried on here.

    With too little history (under 3 days, or the last 24 h mostly missing)
    `base` is returned unchanged and info["pattern"] says why.
    """
    info: dict = {"pattern": "off"}
    if len(base) < 2 or not series or len(base) != len(stamps):
        return list(base), info
    step = timedelta(minutes=STEP_MINUTES)
    first = stamps[0].replace(second=0, microsecond=0)
    anchor = first - timedelta(minutes=first.minute % STEP_MINUTES)
    # An off-grid "now" stands for the quarter hour it is in: that is the first
    # step to forecast, and the quarter before it the last one measured.
    # (Until 26 Dec 2026 the first step was the next quarter, so the one just
    # begun, still empty, counted as history: a running car charger always
    # read "off", and the last hour's surprise was judged one step late.)
    offset = 0
    if len(stamps) > 1 and stamps[1] != anchor + step:
        # not "now, then every quarter hour": from the first stamp on the grid
        if anchor < stamps[0]:
            anchor += step
        offset = next((i for i, t in enumerate(stamps) if t >= anchor), len(stamps))
    steps = len(stamps) - offset
    if steps <= 0:
        return list(base), info
    n = HISTORY_DAYS * STEPS_PER_DAY
    total = _dense(series, anchor, n)
    known = np.isfinite(total)
    if known[-STEPS_PER_DAY:].mean() < MIN_COVERAGE or known.sum() < 3 * STEPS_PER_DAY:
        info["pattern"] = "too_little_history"
        return list(base), info

    tod_first = anchor.hour * 4 + anchor.minute // STEP_MINUTES
    # ---- take the burst loads out ---------------------------------------
    sub_fc = np.zeros(steps)
    sub_exp = np.zeros(steps)
    sub_notes = {}
    sub_more = 0.0  # what metered loads draw now beyond their forecast
    if sub_meters:
        sub_hist = np.zeros(n)
        for name, sm in sub_meters.items():
            c = np.nan_to_num(_dense(sm, anchor, n))
            drawn = (sub_now or {}).get(name)
            # Only what it draws above SUB_ON_KW is forecast apart, so only
            # that is taken out; below it the house's own forecast carries it.
            # Taken out whole, a load that never reaches 1 kW (a 0.5 kW hot
            # water heat pump) was gone from the house (nimbus #2872, noosso).
            small = bool(c.any()) and not (c > SUB_ON_KW).any()
            c = np.where(c > SUB_ON_KW, c, 0.0)
            sub_hist += c
            f, ex_kw, note = _sub_forecast(c, steps, tod_first, drawn, metered=True)
            if small and note == "never ran":
                note = "small, forecast with the house"
            if drawn is not None and drawn > SUB_ON_KW:
                sub_more += max(drawn - float(f[0]), 0.0)
            sub_fc += f
            sub_exp += ex_kw
            sub_notes[name] = note
        y = np.maximum(total - sub_hist, 0.0)
    else:
        y, sub_hist = _strip_bursts(total)
        if sub_hist.any():
            still = None
            if held_now is not None and sub_hist[-1] > SUB_ON_KW:
                # The last quarter hour had a burst: is it still there?
                quiet = float(_nanmean(y[-4:]))
                still = held_now[1] - (quiet if math.isfinite(quiet) else 0.0)
                still = max(still, 0.0) if still > JUMP_KW / 2 else 0.0
            sub_fc, sub_exp, note = _sub_forecast(sub_hist, steps, tod_first, still)
            sub_notes["bursts"] = note
    has_sub = bool(sub_hist.any())

    # ---- take the weather's part out (weather_load.py) ------------------
    # What is left is what the experts learn from; the weather's part of the
    # hours ahead is added back to their forecast at the end.
    temp_arr = _dense_hold(temps, anchor - step * n, n + steps) if temps else None
    weather_load = None
    weather_note = "off"
    if temp_arr is not None and weather:
        seen = y
        if older:
            seen = np.where(np.isfinite(y), y, _dense(older, anchor, n))
        weather_load, weather_note = _split_weather(
            seen, temp_arr, (tod_first + local_offset_steps - n) % STEPS_PER_DAY
        )
    lift = 0.0
    if weather_load is not None:
        # The rest can fall below zero in single hours (the strengths are one
        # per part of the day). Lifted by a constant while it is learned, so
        # nothing is cut off, and lowered again at the end.
        lift = float(weather_load.past.max())
        y = y - weather_load.past + lift

    # ---- the model profile on the index axis ----------------------------
    span = n + steps
    t0 = anchor - step * n
    wd0 = t0.weekday()
    tod0 = t0.hour * 4 + t0.minute // STEP_MINUTES
    i_all = np.arange(span)
    tod_all = (tod0 + i_all) % STEPS_PER_DAY
    wd_all = (wd0 + (tod0 + i_all) // STEPS_PER_DAY) % 7
    key_all = wd_all * STEPS_PER_DAY + tod_all
    table = np.full(7 * STEPS_PER_DAY, np.nan)
    if profile_fn is not None:
        for i in range(min(span, 7 * STEPS_PER_DAY)):
            v = profile_fn(t0 + step * i)
            if v is not None:
                table[key_all[i]] = float(v)
    if has_sub:
        # The model's profile was learnt on the total: take the burst loads'
        # average at each weekday-and-time (last 45 days) back out of it.
        cut = max(0, n - 45 * STEPS_PER_DAY)
        num = np.bincount(
            key_all[cut:n], weights=sub_hist[cut:n], minlength=7 * STEPS_PER_DAY
        )
        cnt = np.bincount(key_all[cut:n], minlength=7 * STEPS_PER_DAY)
        table = np.maximum(table - num / np.maximum(cnt, 1), 0.0)
    if weather_load is not None:
        # The same for the weather's average part.
        cut = max(0, n - 45 * STEPS_PER_DAY)
        num = np.bincount(
            key_all[cut:n],
            weights=weather_load.past[cut:n],
            minlength=7 * STEPS_PER_DAY,
        )
        cnt = np.bincount(key_all[cut:n], minlength=7 * STEPS_PER_DAY)
        table = table - num / np.maximum(cnt, 1) + lift
    prof = table[key_all]

    # ---- cells: (horizon band, time of day of the target) ---------------
    nb = len(HORIZON_BANDS)
    nq = len(TOD_BUCKET_EDGES)
    ncell = nb * nq
    tod_now = anchor.hour * 4 + anchor.minute // STEP_MINUTES
    hours = np.arange(STEPS_PER_DAY) / 4.0
    bucket_of_tod = (
        np.searchsorted(np.asarray(TOD_BUCKET_EDGES, dtype=float), hours, side="right")
        - 1
    )
    bucket_of_tod[hours >= TOD_BUCKET_EDGES[-1]] = 0  # late evening joins the night

    def cells(e_tod: int, h: int) -> np.ndarray:
        return (
            _band_index(h) * nq + bucket_of_tod[(e_tod + np.arange(h)) % STEPS_PER_DAY]
        )

    # ---- the state expert, fitted now and at earlier checkpoints --------
    state = _State(y, steps, temp_arr, bucket_of_tod, tod0, nq)
    beta_now = state.fit(n) if "reg" not in DISABLED else None
    checkpoints: list[tuple[int, np.ndarray]] = []
    if beta_now is not None:
        for kback in range(REG_CHECK_DAYS, SKILL_DAYS + REG_CHECK_DAYS, REG_CHECK_DAYS):
            fe = n - kback * STEPS_PER_DAY
            fitted = state.fit(fe)
            if fitted is not None:
                checkpoints.append((fe, fitted))

    # ---- experts now, and re-run at earlier moments ---------------------
    now = _experts(y, prof, n, steps)
    if beta_now is not None:
        now["reg"] = state.forecast(beta_now, n, steps)
    base_arr = np.asarray(base[offset:], dtype=float)

    def model_house(vals: np.ndarray, e: int) -> np.ndarray:
        """The model's forecast with the burst loads' part taken out."""
        if not has_sub:
            return vals
        h = len(vals)
        cut = MODEL_SUB_SHARE * _sub_profile(sub_hist, e, h)
        running = float(sub_hist[e - 1]) if e > 0 else 0.0
        if running > SUB_ON_KW:
            cut[: min(ANCHOR_STEPS, h)] = running
        return np.maximum(vals - cut, 0.0)

    if "model" not in DISABLED:
        own = model_house(base_arr, n)
        if weather_load is not None:
            # The model knows the temperature ahead, so its forecast already
            # holds the weather's part: taken out, not counted twice.
            own = own - weather_load.ahead + lift
        now["model"] = own
    names = list(now)
    loss = {m: np.zeros(ncell) for m in names}
    wsum = {m: np.zeros(ncell) for m in names}
    past_fc: list[tuple[int, dict[str, np.ndarray]]] = []
    pb = {}
    if past_bases:
        for o, vals in past_bases.items():
            j = round((anchor - o).total_seconds() / (STEP_MINUTES * 60))
            if j > 0:
                pb[j] = vals
    for back in range(SKILL_STRIDE, SKILL_DAYS * STEPS_PER_DAY + 1, SKILL_STRIDE):
        e = n - back
        if e < 3 * STEPS_PER_DAY or not np.isfinite(y[e - STEPS_PER_DAY : e]).any():
            break
        h = min(back, STEPS_PER_DAY)  # only targets already measured
        ex = _experts(y, prof, e, h)
        if "reg" in now:
            # scored with coefficients fitted before that moment
            coef = next((cb for fe, cb in checkpoints if fe <= e), None)
            if coef is not None:
                ex["reg"] = state.forecast(coef, e, h)
        if "model" in now:
            if back in pb and len(pb[back]) >= h:
                ex["model"] = model_house(np.asarray(pb[back][:h], dtype=float), e)
                if weather_load is not None:
                    ex["model"] = ex["model"] - weather_load.past[e : e + h] + lift
            elif not pb:
                stand_in = ex.get(MODEL_STAND_IN)
                if stand_in is not None:
                    ex["model"] = stand_in
        act = y[e : e + h]
        age_days = back / STEPS_PER_DAY
        dt = abs(
            ((back % STEPS_PER_DAY) + STEPS_PER_DAY // 2) % STEPS_PER_DAY
            - STEPS_PER_DAY // 2
        ) / (STEPS_PER_DAY / 2)
        w = 0.5 ** (age_days / SKILL_HALF_LIFE_DAYS) * (
            SKILL_OFF_TOD_WEIGHT + (1 - SKILL_OFF_TOD_WEIGHT) * (1 - dt)
        )
        ch = cells((tod_now - back) % STEPS_PER_DAY, h)
        for m in names:
            fm = ex.get(m)
            if fm is None:
                continue
            err = np.abs(fm - act) ** LOSS_EXP
            ok = np.isfinite(err)
            if not ok.any():
                continue
            loss[m] += w * np.bincount(ch[ok], weights=err[ok], minlength=ncell)
            wsum[m] += w * np.bincount(ch[ok], minlength=ncell)
        past_fc.append((e, ex))

    # ---- weights per cell -----------------------------------------------
    weights = {m: np.zeros(ncell) for m in names}
    for b in range(nb):
        sl = slice(b * nq, (b + 1) * nq)
        pooled = {}
        for m in names:
            ws = wsum[m][sl].sum()
            if ws >= 8 and np.isfinite(now[m]).any():
                pooled[m] = loss[m][sl].sum() / ws
        for q in range(nq):
            cell = b * nq + q
            if not pooled:
                if b > 0:  # a band never scored yet (beyond 24 h): as the band before
                    for m in names:
                        weights[m][cell] = weights[m][cell - nq]
                continue
            raw = {}
            for m, pm in pooled.items():
                sc = (loss[m][cell] + POOL_SAMPLES * pm) / (
                    wsum[m][cell] + POOL_SAMPLES
                )
                raw[m] = 1.0 / max(sc, 1e-3) ** SKILL_POWER
            tot = sum(raw.values())
            for m, v in raw.items():
                weights[m][cell] = v / tot
    if not any(w.any() for w in weights.values()):
        # nothing could be scored yet (a few days of history): equal say
        for m in names:
            weights[m][:] = 1.0

    def blend(ex: dict[str, np.ndarray], e_tod: int, h: int) -> np.ndarray:
        ch = cells(e_tod, h)
        ms = [m for m in names if ex.get(m) is not None]
        F = np.vstack([ex[m] for m in ms])
        Wt = np.vstack([weights[m][ch] for m in ms])
        ok = np.isfinite(F) & (Wt > 0)
        Wt = np.where(ok, Wt, 0.0)
        den = Wt.sum(axis=0)
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(
                den > 0, (Wt * np.where(ok, F, 0.0)).sum(axis=0) / den, np.nan
            )

    house = blend(now, tod_now, steps)

    # ---- recent-miss correction and the 80 % band -----------------------
    miss_num = np.zeros(STEPS_PER_DAY)
    miss_den = np.zeros(STEPS_PER_DAY)
    resid: list[list[float]] = [[] for _ in range(nb)]
    for e, ex in past_fc:
        h = len(next(iter(ex.values())))
        f = blend(ex, (tod_now - (n - e)) % STEPS_PER_DAY, h)
        err = y[e : e + h] - f
        ok = np.isfinite(err)
        if not ok.any():
            continue
        tod = (tod_now - (n - e) + np.arange(h)) % STEPS_PER_DAY
        age = (n - (e + np.arange(h))) / STEPS_PER_DAY
        w = 0.5 ** (age / MISS_HALF_LIFE_DAYS)
        np.add.at(miss_num, tod[ok], (w * err)[ok])
        np.add.at(miss_den, tod[ok], w[ok])
        bh = _band_index(h)
        for b in range(nb):
            sel = ok & (bh == b)
            if sel.any():
                resid[b].extend(err[sel].tolist())
    corr = np.zeros(steps)
    if MISS_SHARE:
        miss = np.where(miss_den > 0, miss_num / np.maximum(miss_den, 1e-9), 0.0)
        # smooth over +-30 min so one odd quarter hour does not print through
        kern = np.array([1, 2, 3, 2, 1], dtype=float)
        kern /= kern.sum()
        miss = np.convolve(
            np.concatenate([miss[-2:], miss, miss[:2]]), kern, mode="valid"
        )
        corr = MISS_SHARE * miss[(tod_now + np.arange(steps)) % STEPS_PER_DAY]
    house_c = np.where(np.isfinite(house), np.maximum(house + corr, 0.0), np.nan)
    if weather_load is not None:
        house_c = np.maximum(house_c - lift + weather_load.ahead, 0.0)

    out = list(base)
    final = np.where(np.isfinite(house_c), house_c + sub_fc, base_arr)
    explained = float(final[0]) + sub_more
    if held_now is not None and held_now[0] - planned_now - explained > JUMP_KW:
        # Something big is running that nothing above accounts for: it has no
        # meter of its own, or started since the last full quarter hour. It
        # goes on for as long as this load's earlier runs of that size did.
        jump = float(held_now[0] - planned_now - explained)
        # An hour at most: a shower and a car look alike for the first minutes,
        # and the next quarter hours tell them apart.
        left = min(_steps_left(_runs_like(sub_hist, jump), 0), STEPS_PER_DAY // 24)
        left = min(left, steps)
        final[:left] += jump
        sub_notes["now"] = (
            f"{jump:.1f} kW more than forecast, about {left * STEP_MINUTES} min"
        )
    elif held_now is not None and explained - max(held_now[1], 0.0) > JUMP_KW:
        # The other way: something the forecast carries on has stopped, or
        # draws less now. Nothing is taken below what the load draws.
        now_kw = max(held_now[1], 0.0)
        soon = final[: STEPS_PER_DAY // 24]
        drop = float(final[0]) - now_kw
        soon[:] = np.minimum(soon, np.maximum(soon - drop, now_kw))
        sub_notes["now"] = f"{drop:.1f} kW less than forecast"
    for k in range(steps):
        out[offset + k] = float(final[k])
    if offset > 0:
        # an off-grid "now" stamp before the first grid step: move it by the
        # same amount as the first grid step
        for i in range(offset):
            out[i] = float(base[i] + (final[0] - base_arr[0]))

    bsel = _band_index(steps)
    p10 = np.zeros(steps)
    p90 = np.zeros(steps)
    for b in range(nb):
        r = resid[b] or (resid[b - 1] if b > 0 else None) or [0.0]
        if not resid[b]:
            resid[b] = list(r)
        lo, hi = np.percentile(r, [10, 90])
        p10[bsel == b] = lo
        p90[bsel == b] = hi
    top = {}
    ch_now = cells(tod_now, steps)
    cids: list[int] = sorted({int(x) for x in ch_now.tolist()})
    for cid in cids:
        order = sorted(names, key=lambda nm: -weights[nm][cid])[:4]
        tot = sum(weights[m][cid] for m in names) or 1.0
        top[f"band{cid // nq}/tod{cid % nq}"] = {
            m: round(float(weights[m][cid] / tot), 2) for m in order
        }
    info = {
        "pattern": "on",
        "pattern_weights": top,
        "p10": [round(float(max(final[k] + p10[k], 0.0)), 3) for k in range(steps)],
        "p90": [round(float(final[k] + p90[k]), 3) for k in range(steps)],
        "sub_forecast": [round(float(v), 3) for v in sub_fc],
        "sub_expected": [round(float(v), 3) for v in sub_exp],
        "sub_meters": sub_notes,
        "temperature": "used" if state.ta is not None else "not given",
        "weather": {"state": weather_note}
        | (weather_load.describe() if weather_load is not None else {}),
    }
    if _debug:
        fb = now.get("model", base_arr)
        info["_experts"] = {
            m: (np.where(np.isfinite(v), v, fb) + sub_fc) for m, v in now.items()
        }
    return out, info


def _dense_hold(values: dict[datetime, float], t0: datetime, length: int) -> np.ndarray:
    """`values` on the index axis from t0, each value held up to 90 minutes."""
    out = np.full(length, np.nan)
    step_s = STEP_MINUTES * 60
    for t, v in values.items():
        if v is None:
            continue
        i = round((t - t0).total_seconds() / step_s)
        if 0 <= i < length and math.isfinite(v):
            out[i] = v
    last = np.nan
    age = 99
    for i in range(length):
        if np.isfinite(out[i]):
            last, age = out[i], 0
        else:
            age += 1
            if age <= 6:
                out[i] = last
    return out


def _sub_profile(sub_hist: np.ndarray, e: int, steps: int) -> np.ndarray:
    """The burst loads' average at each weekday-and-time over the 45 days
    before index e: the part of the model's forecast that is theirs."""
    s = np.arange(steps)
    w = np.arange(1, 7)[:, None]
    idx = e + s[None, :] - 7 * STEPS_PER_DAY * (w + s[None, :] // (7 * STEPS_PER_DAY))
    v = _take(sub_hist, idx, e)
    return np.nan_to_num(_nanmean(v, axis=0))
