"""What each household member adds to a load, learned from when they were home.

On the days someone was home, how much more did this load use than on the days
around them, at night, by day, in the afternoon and in the evening, with the
temperature allowed for? That part is taken out of the history before the
pattern learner sees it and put back for the hours they are expected. Nobody's
room or meter is asked for: a load a person doesn't touch learns nothing.

A stay is counted by the night: a "day" runs from 16:00 to 16:00.

EMHASS: neither / HAEO: neither. Pure: no Home Assistant import.
"""

from __future__ import annotations

import numpy as np

DAY = 96  # quarter hours
FROM = 64  # 16:00
# Local quarter hours where night, day, afternoon and evening begin.
PART_EDGES = (8, 32, 64, 76)
AROUND = 7  # days either side a day is compared with
MIN_DAYS = 3  # home, and away, before anything is learned
RIDGE = 0.2
# How much larger than its own uncertainty an effect must be.
SURE = 1.5
WARM_FROM = (20.0, 25.0)  # °C


def _part(quarter: np.ndarray) -> np.ndarray:
    found: np.ndarray = np.searchsorted(PART_EDGES, quarter, side="right") % 4
    return found


def learn(
    y: np.ndarray, home: np.ndarray, tod0: int, temp: np.ndarray | None = None
) -> np.ndarray:
    """kW each member adds, [member, part of the day].

    y[k] is the load (nan for a gap), home[m, k] is 0..1 (nan for not known),
    temp[k] °C; k = 0 is the local quarter hour of the day `tod0`."""
    members = len(home)
    out: np.ndarray = np.zeros((members, 4))
    k = np.arange(len(y)) + tod0
    day = (k - FROM) // DAY
    day = day - day.min()
    days = int(day.max()) + 1
    part = _part(k % DAY)
    # Only people with nights both home and away; one nobody has told Nimbus
    # about must not stop it learning the others.
    evening = part == 0
    who = [
        j
        for j in range(members)
        if len(np.unique(day[evening & (home[j] > 0.5)])) >= MIN_DAYS
        and len(np.unique(day[evening & (home[j] < 0.5)])) >= MIN_DAYS
    ]
    if not who:
        return out
    known = np.isfinite(y) & np.isfinite(home[who]).all(axis=0)
    extra = (
        [np.nan_to_num(np.maximum(temp - b, 0.0)) for b in WARM_FROM]
        if temp is not None
        else []
    )
    for p in range(4):
        m = (part == p) & known
        count = np.bincount(day[m], minlength=days)
        ok = count > 0

        def mean(
            v: np.ndarray,
            m: np.ndarray = m,
            count: np.ndarray = count,
            ok: np.ndarray = ok,
        ) -> np.ndarray:
            total = np.bincount(day[m], v[m], days)
            return np.where(ok, total / np.maximum(count, 1), np.nan)

        level = mean(y)
        x = np.array([mean(v) for v in [*home[who], *extra]])
        rows, use_kw = [], []
        for i in np.flatnonzero(ok):
            near = slice(max(0, i - AROUND), i + AROUND + 1)
            if np.count_nonzero(ok[near]) >= AROUND:
                rows.append(x[:, i] - np.nanmean(x[:, near], axis=1))
                use_kw.append(level[i] - np.nanmean(level[near]))
        if len(rows) < 2 * MIN_DAYS:
            continue
        a, b = np.array(rows), np.array(use_kw)
        limit = 3 * float(np.median(np.abs(b))) + 1e-9
        b = np.clip(b, -limit, limit)  # one wild day must not decide it
        use = [
            j
            for j in range(len(who))
            if np.count_nonzero(x[j][ok] > 0.5) >= MIN_DAYS
            and np.count_nonzero(x[j][ok] < 0.5) >= MIN_DAYS
        ]
        while use:
            cols = [*use, *range(len(who), a.shape[1])]
            inverse = np.linalg.inv(
                a[:, cols].T @ a[:, cols] + RIDGE * np.eye(len(cols))
            )
            kw = inverse @ a[:, cols].T @ b
            spread = float(np.sum((b - a[:, cols] @ kw) ** 2)) / max(
                len(b) - len(cols), 1
            )
            sure = kw / np.sqrt(np.maximum(np.diag(inverse) * spread, 1e-12))
            weakest = int(np.argmin(sure[: len(use)]))
            if sure[weakest] >= SURE:
                out[[who[j] for j in use], p] = kw[: len(use)]
                break
            use.pop(weakest)
    return out


def adds(effect: np.ndarray, home: np.ndarray, tod0: int) -> np.ndarray:
    """kW all members add at each step of home[m, k]."""
    parts = _part((np.arange(home.shape[1]) + tod0) % DAY)
    total: np.ndarray = (effect[:, parts] * np.nan_to_num(home)).sum(axis=0)
    return total
