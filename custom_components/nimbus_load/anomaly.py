"""Cross-signal / self-diagnosis anomaly detection (2026-08-25, direct
household ask: "is there anything... we could add ot make the whole
thing next level smart", narrowed via "the second one interests me
more" to a shared anomaly layer over auto-tuning).

Real motivation, grounded in this project's own bug history rather than
a generic idea: looking back at Mark Purcell's own bug reports (#105
phantom load, #107 solar-export cap, #114 invisible curtailment, #148
wrong load source silently used), nearly all of them share the same
shape -- a real data-quality or config problem that only got caught
because a human stared at a live chart and noticed something looked
wrong. This module's job is to catch that same shape of problem
automatically, continuously, without needing a human watching.

Deliberately pure numpy/stdlib, zero Home Assistant dependencies,
matching every other module in this package (ml/blend.py, ml/model.py)
-- these functions are plain math, testable and reusable independent of
where a caller wires them in.

STRICTLY OBSERVATIONAL BY DESIGN: every function here takes real data
in and returns an anomaly record (or None) out -- nothing in this
module ever raises on bad input in a way that could interrupt a solve
or a forecast cycle, and nothing here has any path back into the
Solver's own dispatch decisions (network.py/elements.py never import
this module). A caller's own job is to log whatever this module
returns; that's the full extent of this module's blast radius. This is
the direct answer to "only if it doesn't kill overall function" -- it
structurally cannot.

Every threshold here is SELF-calibrated from a signal's own recent
history, never a fixed global constant -- same discipline already
proven in solver_writer.py's own apply_price_band()/compute_price_
percentile_band(), and the direct lesson of coordinator.py's own
confidence-band clamp-to-observed-range fix (bug #5 in this project's
own documented history: an unbounded fixed-shape band grew to a real,
confirmed +100kW absurdity before being clamped to each signal's own
real training range).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class ResidualDriftStatus:
    """Always-descriptive telemetry for the residual-drift check itself
    (2026-08-25, real-install IV&V ask, nimbus issue #187, Mark Purcell:
    "a positive 'I'm watching N signals, calibration windows W, current
    worst residual = X' telemetry field would let operators confirm the
    anomaly layer is live without waiting for something to break").

    Unlike detect_residual_drift() (which returns None whenever nothing
    is currently wrong), this is unconditional -- it reports the SAME
    recent-vs-baseline comparison regardless of whether it crosses the
    drift_multiplier threshold, so a caller can show "watching, ratio
    1.3x, not yet flagged" instead of nothing at all.
    """

    watching: bool
    """False only when there isn't yet enough history for the
    comparison to be meaningful (see detect_residual_drift()'s own
    min_history/recent_window guardrails) -- a real, honest "not
    watching yet" during a signal's own cold-start, not a fake positive."""

    sample_count: int
    recent_mean_error: float | None = None
    baseline_mean_error: float | None = None
    ratio: float | None = None


def residual_drift_status(
    residuals: list[float],
    *,
    min_history: int = 20,
    recent_window: int = 10,
) -> ResidualDriftStatus:
    """The unconditional counterpart to detect_residual_drift() -- same
    recent-vs-baseline comparison, always returned, never gated on
    drift_multiplier. Exists purely so an operator can confirm the check
    is genuinely running (and see how close it currently is to firing)
    without needing to wait for an actual anomaly."""
    if len(residuals) < min_history or len(residuals) <= recent_window:
        return ResidualDriftStatus(watching=False, sample_count=len(residuals))
    recent = residuals[-recent_window:]
    baseline = residuals[:-recent_window]
    if not baseline:
        return ResidualDriftStatus(watching=False, sample_count=len(residuals))
    recent_mean = sum(recent) / len(recent)
    baseline_mean = sum(baseline) / len(baseline)
    ratio = recent_mean / baseline_mean if baseline_mean > 1e-9 else None
    return ResidualDriftStatus(
        watching=True,
        sample_count=len(residuals),
        recent_mean_error=recent_mean,
        baseline_mean_error=baseline_mean,
        ratio=ratio,
    )


@dataclass(frozen=True)
class ResidualDriftAnomaly:
    """A signal's recent one-step-ahead forecast error is significantly
    worse than that SAME signal's own historical baseline -- the model
    has degraded, the underlying sensor has drifted, or new curtailment/
    contamination is corrupting recent readings. Which of these it is
    isn't this module's job to diagnose further; naming that the
    residual itself has drifted is already the useful signal, matching
    this project's own "diagnostic exposure, not automatic remediation"
    convention for genuinely ambiguous root causes.
    """

    recent_mean_error: float
    baseline_mean_error: float
    ratio: float


def detect_residual_drift(
    residuals: list[float],
    *,
    min_history: int = 20,
    recent_window: int = 10,
    drift_multiplier: float = 2.0,
) -> ResidualDriftAnomaly | None:
    """Compares the mean of the most recent `recent_window` one-step-
    ahead residuals against the mean of everything BEFORE that window
    (the signal's own recent baseline) -- flags drift only when the
    recent mean exceeds the baseline mean by `drift_multiplier`.

    Deliberately reuses `residuals` as already maintained by
    NimbusCoordinator (`self._residuals`, the same rolling |predicted -
    actual| list already feeding ml/model.py's own calibrated_band()) --
    this function adds no new data collection, only a second, cheap
    analysis pass over data a coordinator already computes every cycle.

    `min_history` (need enough total residuals for the comparison to be
    meaningful at all) and requiring a FULL `recent_window` (not a
    single noisy blip) are the alert-fatigue guardrails -- a signal that
    just started accumulating residuals, or had one unlucky miss, must
    not flag. Returns None whenever there isn't enough history, or the
    baseline itself is ~zero (a division-by-a-near-perfect-baseline
    would produce a meaningless, wildly oversensitive ratio).
    """
    if len(residuals) < min_history or len(residuals) <= recent_window:
        return None
    recent = residuals[-recent_window:]
    baseline = residuals[:-recent_window]
    if not baseline:
        return None
    recent_mean = sum(recent) / len(recent)
    baseline_mean = sum(baseline) / len(baseline)
    if baseline_mean <= 1e-9:
        return None
    ratio = recent_mean / baseline_mean
    if ratio <= drift_multiplier:
        return None
    return ResidualDriftAnomaly(
        recent_mean_error=recent_mean,
        baseline_mean_error=baseline_mean,
        ratio=ratio,
    )


#: How far ahead each forecast is judged beside "it stays as it is": far
#: enough that the reading really can change, near enough to be the plan's
#: next decisions.
SKILL_LEAD = timedelta(minutes=15)
#: Forecasts waiting for their time: 15 minutes at 2-minute cycles, with room.
SKILL_PENDING_MAX = 20
#: The last day is judged against up to this many days before it, each a whole
#: 24 hours, so a night is always weighed with a day around it.
SKILL_DAYS_BEFORE = 7
SKILL_MIN_DAYS_BEFORE = 4
#: A day counts with readings in at least this many of its 24 hours.
SKILL_MIN_HOURS = 20
SKILL_HOURS_STORED = 24 * (SKILL_DAYS_BEFORE + 1)
#: Warn at this many times the worst of the days before. Against their median a
#: load that runs some days and not others (an air conditioner) kept warning:
#: 17 times in 27 days over eight signals, against 5 (replayed, 29 Dec 2026).
SKILL_WORSE_BY = 1.5
#: Below this mean change (kW, or the signal's own unit) a day is flat, and the
#: change is counted as this much.
SKILL_FLAT = 1e-3

#: One hour's judged forecasts: (hour since 1970, sum of the forecast's errors,
#: sum of how much the reading moved in the same steps, how many).
SkillHour = tuple[int, float, float, int]


@dataclass(frozen=True)
class SkillLoss:
    """A forecast is worse than on any of the days before, and the readings
    don't explain it (household, 13 Dec 2026: warn by design and logic, with no
    forecast left out).

    `times_error` is the last day's mean error over the worst of the days
    before. `times_for_the_change` is the same with each day's error divided
    by how much the reading moved that day: a stormy day, or a battery
    following a busier plan, moves the reading more, so it doesn't count
    against the forecast. Both must be high."""

    times_error: float
    times_for_the_change: float
    day_error: float
    worst_before: float


def add_skill(
    hours: list[SkillHour], hour: int, error: float, change: float
) -> list[SkillHour]:
    """`hours` with one judged forecast added, the oldest hours dropped."""
    out = [h for h in hours if hour - SKILL_HOURS_STORED < h[0] <= hour]
    if out and out[-1][0] == hour:
        _, e, c, n = out.pop()
        return [*out, (hour, e + error, c + change, n + 1)]
    return [*out, (hour, error, change, 1)]


def skill_status(hours: list[SkillHour]) -> dict[str, float | int | bool | None]:
    """The last day against the days before, always reported (watching or not)."""
    out: dict[str, float | int | bool | None] = {
        "watching": False,
        "hours_kept": len(hours),
        "days_before": 0,
        "day_error": None,
        "worst_before": None,
        "times_error": None,
        "times_for_the_change": None,
    }
    if not hours:
        return out
    newest = hours[-1][0]
    days: list[tuple[float, float] | None] = []
    for back in range(SKILL_DAYS_BEFORE + 1):
        day = [h for h in hours if back * 24 <= newest - h[0] < (back + 1) * 24]
        n = sum(h[3] for h in day)
        days.append(
            (sum(h[1] for h in day) / n, sum(h[2] for h in day) / n)
            if len(day) >= SKILL_MIN_HOURS
            else None
        )
    before = [d for d in days[1:] if d is not None]
    out["days_before"] = len(before)
    last = days[0]
    if last is None or len(before) < SKILL_MIN_DAYS_BEFORE:
        return out
    worst = max(e for e, _c in before)
    worst_for_change = max(e / max(c, SKILL_FLAT) for e, c in before)
    out.update(watching=True, day_error=last[0], worst_before=worst)
    if worst > 1e-9:
        out["times_error"] = last[0] / worst
        out["times_for_the_change"] = (
            last[0] / max(last[1], SKILL_FLAT) / worst_for_change
        )
    return out


def detect_skill_loss(hours: list[SkillHour]) -> SkillLoss | None:
    """Flags a forecast whose last day is SKILL_WORSE_BY times the worst of the
    days before, both in error and for how much the reading moved. None while
    there are too few days, or all of them were exactly right."""
    s = skill_status(hours)
    error, change = s["times_error"], s["times_for_the_change"]
    day, worst = s["day_error"], s["worst_before"]
    if error is None or change is None or day is None or worst is None:
        return None
    if min(error, change) < SKILL_WORSE_BY:
        return None
    return SkillLoss(float(error), float(change), float(day), float(worst))
