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


#: How far ahead each forecast is judged against "it stays as it is": far
#: enough that the reading really can change (a 2-minute lead is almost
#: always won by the guess), near enough to be the plan's next decisions.
SKILL_LEAD = timedelta(minutes=15)
#: Forecasts waiting for their time: 15 minutes at 2-minute cycles, with room.
SKILL_PENDING_MAX = 20
#: Two minutes a pair: 720 is a day, the window "lost its edge" is judged over.
SKILL_PAIRS_STORED = 720
SKILL_RECENT_WINDOW = 720 // 4  # the last 6 hours
SKILL_MIN_HISTORY = 720 // 2  # 12 hours before it watches


@dataclass(frozen=True)
class SkillLoss:
    """A forecast has lost its edge over the simplest guess, "the reading
    stays as it is" (household, 13 Dec 2026: warn when a forecast stops
    earning its keep, not when its error grows for an honest reason).

    `recent_skill` and `baseline_skill` are the forecast's mean one-step
    error divided by the simple guess's over the same steps: below 1 the
    forecast is better than the guess. Weather turning or a plan changing
    a battery's power make both errors grow together, so the ratio holds
    and nothing is flagged; a model that is really slipping falls behind
    the guess."""

    recent_skill: float
    baseline_skill: float
    recent_mean_error: float
    recent_guess_error: float


def skill_status(
    pairs: list[tuple[float, float]],
    *,
    min_history: int = SKILL_MIN_HISTORY,
    recent_window: int = SKILL_RECENT_WINDOW,
) -> dict[str, float | int | bool | None]:
    """The skill comparison, always reported (watching or not)."""
    out: dict[str, float | int | bool | None] = {
        "watching": False,
        "pairs": len(pairs),
        "recent_skill": None,
        "baseline_skill": None,
    }
    if len(pairs) < min_history or len(pairs) <= recent_window:
        return out
    recent, baseline = pairs[-recent_window:], pairs[:-recent_window]
    r_model = sum(m for m, _g in recent)
    r_guess = sum(g for _m, g in recent)
    b_model = sum(m for m, _g in baseline)
    b_guess = sum(g for _m, g in baseline)
    out["watching"] = True
    out["recent_skill"] = r_model / r_guess if r_guess > 1e-9 else None
    out["baseline_skill"] = b_model / b_guess if b_guess > 1e-9 else None
    return out


def detect_skill_loss(
    pairs: list[tuple[float, float]],
    *,
    min_history: int = SKILL_MIN_HISTORY,
    recent_window: int = SKILL_RECENT_WINDOW,
    worse_by: float = 1.5,
) -> SkillLoss | None:
    """Flags a forecast that, over the last `recent_window` steps, is no
    better than the simple guess AND has lost ground against its own
    usual skill by `worse_by`. None while there is too little history, or
    the guess's error is ~zero (a flat reading: nothing to judge)."""
    status = skill_status(pairs, min_history=min_history, recent_window=recent_window)
    recent, baseline = status["recent_skill"], status["baseline_skill"]
    if not status["watching"] or recent is None or baseline is None:
        return None
    assert isinstance(recent, float) and isinstance(baseline, float)
    if recent < 1.0 or recent <= worse_by * baseline:
        return None
    window = pairs[-recent_window:]
    return SkillLoss(
        recent_skill=recent,
        baseline_skill=baseline,
        recent_mean_error=sum(m for m, _g in window) / len(window),
        recent_guess_error=sum(g for _m, g in window) / len(window),
    )
