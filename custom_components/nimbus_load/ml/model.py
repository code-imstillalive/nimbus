"""Training and prediction for Nimbus's load model.

Two model types, both pure-numpy (no scikit-learn -- confirmed live
2026-08-14 that it has no pre-built wheel for this Python version and
fails to build from source inside Home Assistant's own container, no C
compiler present at all):

  - k-NN (ml/model.py's original approach): a lazy learner, "find past
    moments that looked like this one, average what the load was then."
  - GBRT (ml/gbrt.py, added 2026-08-14): gradient-boosted regression
    trees, the same algorithm XGBoost/LightGBM implement, just without
    their compiled-code speed advantage -- not needed at this data scale.

Every retrain now VALIDATES both on real held-out (chronologically split,
never randomly -- a random split leaks future information into training
for a time series) data and picks whichever actually performs better for
THAT SPECIFIC load, rather than assuming one approach is universally
better. Confirmed via real backtesting (2026-08-14, 30 days of this
project's own live history, 4 different loads) that this matters: GBRT
won clearly with a full 30-day window on every load tested, but the
household's own real data showed real variation in the margin -- letting
each load's own retrain decide is more honest than hardcoding a winner
from one household's numbers.

Lag features (added the same session, same backtest): "what was this load
doing LAG_SHORT_STEPS/LAG_LONG_STEPS grid-steps ago" -- consistently among
the most important inputs for every load tested. At training time these
come straight from the same resampled history grid. At forecast time,
beyond the first couple of steps, no real "future" lag value exists yet --
predict() recursively feeds each step's own prediction back in as the lag
input for later steps (standard multi-step time-series forecasting
practice), then applies light exponential-smoothing (dampening) across the
output sequence so consecutive 15-minute steps don't jump unrealistically.

Model validation, extended further (2026-08-15): the knn-vs-gbrt
comparison above now also computes a seasonal-naive baseline ("what was
this load doing at this exact same time last week"), and reports MASE
alongside raw MAE -- validation error scaled by the load's own
week-over-week variability, letting accuracy be compared meaningfully
across loads of very different magnitudes (a raw kW MAE can't). Until
nimbus issue #110 (Mark Purcell, 2026-08-25), naive was reported
alongside knn/gbrt but never actually competed for deployment -- a load
whose real ML candidates were BOTH worse than naive still had one of
them deployed anyway, silently. model_type selection now genuinely picks
the lowest-MAE candidate among all three ("naive" only wins by being
strictly better than both real candidates, never merely tying one); a
deployed "naive" model's predict() path returns the seasonal average
directly (see `is_naive_model` below) rather than running either ML
model at all. GBRT's own fit() also gained early stopping (ml/gbrt.py),
used everywhere a real held-out validation set exists, so boosting stops
once it stops helping rather than always running the full fixed
n_estimators. Whichever model type wins can also get genuine model-
derived confidence bounds (two extra GBRT models predicting the low/high
quantile directly, not just a residual-based band) -- see
GBRT_QUANTILE_LOWER/UPPER and PredictionResult below; coordinator.py
falls back to calibrated_band()'s residual-based approach when these
aren't available (k-NN, or too little data to trust a quantile fit).

Every function in this module is blocking / CPU-bound and must always be
called from an executor thread (`hass.async_add_executor_job`), never
directly on Home Assistant's event loop -- see coordinator.py.
"""

from __future__ import annotations

import logging
import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np

from ..const import LAG_LONG_STEPS, LAG_SHORT_STEPS, VALIDATION_HOLDOUT_FRACTION
from .features import build_features
from .gbrt import GBRT

_LOGGER = logging.getLogger(__name__)

# Number of nearest neighbors averaged per k-NN prediction. Small enough to
# stay local (real seasonal/time-of-day structure), large enough to smooth
# out noisy individual readings.
K_NEIGHBORS = 15
# Added to distances before inverting to weights, so an exact (or
# near-exact) match doesn't produce a division by ~zero.
DISTANCE_EPSILON = 1e-6

# Exponential-smoothing weight applied to the raw forecast sequence, most
# recent point weighted highest. 1.0 = no smoothing at all; lower values
# damp harder. 0.65 was picked to visibly smooth 15-minute-step jitter
# without flattening genuine ramps (e.g. a load turning on) into mush --
# a judgement call, not backtested precisely; worth revisiting with a real
# smoothness-vs-accuracy sweep later.
DAMPING_ALPHA = 0.65

# Seasonal-anchor blend weight (2026-08-16) -- weight on the RAW MODEL
# prediction for a seasonal-anchored step; (1 - this) on the
# seasonal_lookup value at that SAME timestamp (not lag-shifted, unlike
# the value used as a LAG INPUT elsewhere). Found live the morning after
# the seasonal_lookup fix itself shipped: even with a fully-populated,
# correctly-bucketed table (confirmed directly: 672/672 real entries),
# the model's own predicted OUTPUT still produced real, visible flat
# runs spanning up to several hours -- confirmed the lag INPUTS
# genuinely varied smoothly across that exact window while the model's
# output didn't. Root cause: GBRT (GBRT_N_ESTIMATORS/GBRT_MAX_DEPTH
# below) is a piecewise-constant function; with only 60 shallow trees,
# small real differences between consecutive 15-min seasonal_lookup
# values (a few tenths of a kW) don't reliably cross a tree's split
# threshold. Tested (not assumed) whether simply increasing model
# capacity fixes this: it does eliminate the flat runs, but triples the
# isolated-spike count (3->9->10->15 across a real sweep) with NO
# accuracy improvement -- trading one visible artifact for a worse one,
# exactly the "chaotic" outcome this project is explicitly building
# against. This blend instead targets ONLY the mechanism actually
# responsible (the model's own coarse output for anchored steps),
# leaving model capacity and every non-anchored (real-lag-driven)
# prediction completely untouched.
#
# 0.5 was chosen from a real sweep against real Whole House household
# data (weight 1.0/0.85/0.7/0.5/0.3/0.15/0.0), each scored on flat-run
# count, isolated-spike count, AND a genuine held-out accuracy check (a
# real day excluded from training, predicted with zero real recent lag
# so every step is seasonal-anchored, exactly the worst-case scenario
# this fix targets). Every weight from 0.85 down to 0.0 eliminated flat
# runs entirely; accuracy improved MONOTONICALLY as weight decreased
# toward 0 (the seasonal average alone outperforms the model's own
# far-future recursive output -- a real, sensible finding: the model's
# lag-driven signal degrades with recursion depth, the historical
# average doesn't). 0.5 was picked as the best BALANCE, not the single
# best metric: it also achieved the fewest isolated spikes of any
# weight tested (1, vs 3 at the current default of 1.0/no blend), while
# still meaningfully beating the un-blended baseline on accuracy
# (1.828 vs 1.850 MAE on the held-out day).
SEASONAL_BLEND_WEIGHT = 0.5

# GBRT hyperparameters. Deliberately shallow/few trees -- this trains once
# a day inside a HA executor thread on a few thousand rows, not a
# standalone training job; kept small enough that it stays comfortably
# fast at that scale rather than tuned for maximum accuracy regardless of
# runtime.
GBRT_N_ESTIMATORS = 60
GBRT_MAX_DEPTH = 3
GBRT_LEARNING_RATE = 0.1
GBRT_MIN_SAMPLES_LEAF = 5
# Early stopping (both the mean-regression AND quantile GBRT fits below)
# -- stop boosting once held-out validation error hasn't improved for
# this many consecutive rounds, rather than always running the full
# GBRT_N_ESTIMATORS. Set well below it so it actually gets a chance to
# trigger on a load whose signal saturates early. Verified 2026-08-15 via
# a standalone test (a trivial already-converged target correctly
# stopped at round 0; a real-signal target ran unaffected) before this
# was wired in here.
GBRT_EARLY_STOPPING_ROUNDS = 10

# Confidence-band calibration (added 2026-08-15, adapted from
# psweens/ml-forecast-lab's own documented approach: split conformal
# prediction with a rolling residual buffer -- keep real, recent
# absolute forecast errors and derive a coverage band from their
# empirical quantile, no extra model or training needed). Scoped down
# from their full per-lead-bucket cohort system: this implementation
# calibrates against real ONE-UPDATE-CYCLE-AHEAD residuals only
# (UPDATE_INTERVAL_MINUTES apart, not RESAMPLE_MINUTES -- coordinator.py
# resolves the previous cycle's near-term prediction against reality on
# every new cycle, regardless of the model's own coarser forecast-grid
# spacing) -- that's the shortest horizon coordinator.py can actually
# resolve every single update cycle -- then widens the band for longer
# leads via sqrt(1 + lead_hours), the standard approximation for how
# uncertainty accumulates over a horizon for a random-walk-like error
# process. Deliberately not claiming directly-calibrated accuracy at
# every possible lead time the way a full per-bucket system would.
CONFORMAL_COVERAGE = 0.8
MIN_RESIDUALS_FOR_CALIBRATION = 10
# Before enough real residuals exist to calibrate from, fall back to a
# band scaled off the point value itself rather than a falsely
# confident zero-width band -- matches the source repo's own
# "Calibrating..." cold-start concept.
COLD_START_BAND_FRACTION = 0.3
# nimbus issue #352 (Mark Purcell): a negative point_value (a real,
# expected shape for a power-signal prediction under allow_negative --
# e.g. "charging at 20kW") multiplied by COLD_START_BAND_FRACTION alone
# produces a NEGATIVE half-width, silently inverting lower/upper at the
# caller (coordinator.py) for the first ~10 update cycles after install
# or a residual-file reset. A half-width is a magnitude, never signed --
# abs() here, plus a small absolute floor so a genuinely-zero point_value
# (e.g. a load never yet observed running) still gets a real, nonzero
# cold-start band instead of a falsely-confident zero-width one.
COLD_START_BAND_MIN_KW = 0.1
MAX_RESIDUALS_STORED = 200

# Genuine model-derived quantile bounds (2026-08-15) -- distinct from
# calibrated_band() above, which is residual-based and works for EITHER
# model type. When GBRT wins model selection AND there's a real
# validation set to early-stop against, two extra GBRT models are fit
# predicting the low/high quantile of the target directly (see
# ml/gbrt.py's own quantile-regression support) -- a genuinely different,
# model-derived source of uncertainty, not just "how wrong has this model
# been recently." Matches CONFORMAL_COVERAGE's own coverage target so
# both approaches mean the same thing ("80% of real outcomes should fall
# inside this band"). coordinator.py prefers these when available and
# falls back to calibrated_band() otherwise (k-NN, or too little
# validation data to trust a quantile fit) -- never mixes the two within
# one load's forecast.
GBRT_QUANTILE_LOWER = (1 - CONFORMAL_COVERAGE) / 2
GBRT_QUANTILE_UPPER = 1 - GBRT_QUANTILE_LOWER

# Seasonal-naive baseline / MASE scaling (2026-08-15) -- "what was this
# load doing at this exact same time, one full week ago." A week (not a
# day) deliberately captures weekday-vs-weekend patterns a same-day
# comparison alone would miss. Used two ways: as a trivial extra
# candidate in the validation_mae comparison (a real, non-ML sanity
# floor -- if a trained model can't beat "just look at last week," that's
# worth knowing), and as MASE's own scaling denominator (mean absolute
# week-over-week difference on the TRAINING portion) -- turns a raw kW
# MAE into a magnitude-independent ratio comparable across loads of very
# different sizes.
NAIVE_SEASONAL_STEPS_PER_WEEK_DAYS = 7
MIN_MASE_SCALE_POINTS = 20

# Recursive multi-step validation (nimbus issue #351, Mark Purcell): scoring
# model selection on one-step MAE with TRUE lags is apples-to-oranges --
# both against the naive baseline's own multi-step ("one week ago")
# forecast, AND against what predict() actually does in production. Past
# LAG_LONG_STEPS grid-steps into any real forecast, predict()'s own lag
# inputs are the MODEL'S OWN prior predictions, not ground truth (see this
# module's top-of-file "Recursive multi-step forecast" comment) -- a
# one-step comparison never exercises that self-feeding regime at all,
# structurally flattering knn/gbrt (both benefit from a true near-term
# lag every single validation row) while making the naive baseline
# "almost never win" per issue #351's own title, independent of whether
# naive would actually be the better DEPLOYED choice. Fixed by
# additionally scoring every candidate over real, multi-hour ROLLING-
# ORIGIN recursive windows within the validation region, using each
# candidate's own self-generated lag chain the same way predict() does --
# grid-index arithmetic here, not predict()'s own datetime/DST-safety
# machinery, which is unneeded since this only ever runs against the
# training grid's own already-DST-safe indices. model_type selection is
# now based on THIS metric when it can be computed; the one-step
# validation_mae above is still computed and exposed (diagnostics,
# MASE scaling, back-compat) -- it just no longer decides the winner.
# nimbus issue #353 (Mark Purcell, defect 2): resample_last_value()'s
# forward-fill has no staleness limit on its own -- see that function's
# own docstring for the "a real HA outage/unavailable sensor holds a
# stale value flat across the whole gap, trained on as genuine and
# folded into seasonal_lookup" story this bounds. 3 grid steps (not a
# fixed wall-clock duration) so this scales correctly with whatever
# resample_minutes a given call actually uses -- generous enough that a
# normal handful-of-minutes recorder polling gap (a brief HA restart, a
# Modbus hiccup) never trips it, tight enough that a real multi-hour-plus
# outage genuinely gets excluded rather than silently forward-filled.
MAX_TRAINING_STALENESS_GRID_STEPS = 3

RECURSIVE_VALIDATION_HORIZON_STEPS = 16
# Capped, not "every possible origin in the validation region" -- bounds
# this to a fixed, predictable extra cost (this runs synchronously in an
# executor thread on every retrain) regardless of how large the
# validation window happens to be for a given install/load.
RECURSIVE_VALIDATION_MAX_ORIGINS = 30

# nimbus issue #937, DIAGNOSTIC ONLY -- these horizons never decide
# model_type. Selection stays on RECURSIVE_VALIDATION_HORIZON_STEPS
# above, unchanged.
#
# The gap they exist to measure: at RESAMPLE_MINUTES = 15, selection's
# own 16 steps is FOUR HOURS, while the forecast it picks is used out to
# DEFAULT_FORECAST_HORIZON_HOURS = 48 and #937's measured -$0.71/day is
# scored DAY-AHEAD. So the winner is chosen on one twelfth of the
# horizon it is chosen for.
#
# That matters because recursive error does not grow at the same rate
# for every candidate -- which is the entire reason #351 exists. This
# module's own top-of-file notes record the mechanism: k-NN's prediction
# is a convex combination of observed y_train values and is therefore
# structurally bounded, while GBRT is an unbounded additive sum that can
# drift once the self-feeding lag chain walks its feature vector out of
# distribution. A ranking taken at 4 steps of drift need not survive to
# 96.
#
# So: score the same candidates at 48 and 96 steps (12 h, 24 h) and
# record all three. If the ranking is stable, selection at 4 h is fine
# and #937's item 3 is a dead end. If the WINNER changes with horizon,
# selection is demonstrably choosing on the wrong one -- and that is
# readable from a published attribute rather than arguable.
#
# Deliberately instrumentation rather than a behaviour change, the same
# shape as #919: it answers the question without altering what any
# install dispatches until there is evidence to alter it with.
RECURSIVE_VALIDATION_DIAGNOSTIC_HORIZON_STEPS = (48, 96)
# Fewer origins for the long walks, because cost scales with
# origins x steps and these are 3x and 6x the selection horizon. At 8
# origins the extra work is 8*(48+96) = 1152 predict steps against
# selection's own 30*16 = 480 -- about 3.4x this metric's cost, once a
# day, for a diagnostic that answers whether selection is measuring the
# right thing at all. Stated plainly rather than buried: it is a real
# cost, accepted deliberately and easy to revert by emptying the tuple
# above.
RECURSIVE_VALIDATION_DIAGNOSTIC_MAX_ORIGINS = 8

# nimbus issue #366 finding 3: bumped only for a genuine, meaning-changing
# TrainedModel shape/semantics break -- _load_model_from_disk() discards
# and retrains fresh on any mismatch, the same self-healing fallback
# already used for a feature-count (x_mean.shape) mismatch. A pickle from
# before this field existed at all has no schema_version in its restored
# __dict__ (see TrainedModel.__setstate__ below), which backfills it to 0
# -- always a mismatch against any real current version, so every
# already-deployed .pkl self-heals via one retrain the first time it's
# loaded under this code.
TRAINED_MODEL_SCHEMA_VERSION = 1


@dataclass
class TrainedModel:
    """Training data plus normalization stats, plus (for GBRT) the fitted
    tree ensemble. Both model types keep the standardized training set --
    k-NN needs it for every prediction, GBRT keeps it only so a future
    retrain-comparison or fallback path doesn't need to refit from
    scratch to get it back.
    """

    model_type: str  # "gbrt", "knn", or "naive"
    x_mean: np.ndarray
    x_std: np.ndarray
    x_train: np.ndarray  # standardized feature rows, shape (n, n_features)
    y_train: np.ndarray  # matching load values, shape (n,)
    gbrt: GBRT | None
    trained_at: datetime
    training_points: int
    validation_mae: dict[str, float] = field(default_factory=dict)
    # Scale-independent counterpart to validation_mae -- see
    # NAIVE_SEASONAL_STEPS_PER_WEEK_DAYS comment above. Empty dict (not
    # populated with zeros/None) when there wasn't enough training-set
    # history to compute a trustworthy scale -- an absent key is an
    # honest "couldn't compute this," not a fabricated number.
    validation_mase: dict[str, float] = field(default_factory=dict)
    # Nimbus issue #351 (Mark Purcell): what actually DECIDES model_type
    # now (see RECURSIVE_VALIDATION_HORIZON_STEPS's own comment above) --
    # rolling-origin recursive multi-step MAE, the same self-feeding lag
    # regime predict() itself runs in production, unlike validation_mae
    # above (one-step, true lags, never used for selection since this
    # issue). Empty dict when the validation region was too short to fit
    # even one recursive window (same "genuinely can't compute yet, not
    # broken" convention as validation_mase) -- model_type selection
    # falls back to validation_mae in that case.
    validation_recursive_mae: dict[str, float] = field(default_factory=dict)
    # nimbus issue #937: the SAME candidates scored at several
    # recursive horizons (see RECURSIVE_VALIDATION_DIAGNOSTIC_
    # HORIZON_STEPS), keyed by horizon in grid steps. Purely
    # diagnostic -- model_type is decided from validation_recursive_
    # mae above and nothing reads this. Exists to answer whether the
    # winner CHANGES with horizon, which is what would show that
    # selection is measuring the wrong thing. Empty dict on the same
    # honest 'genuinely could not compute' convention as its
    # siblings.
    validation_recursive_mae_by_horizon: dict[str, dict[str, float]] = field(
        default_factory=dict
    )
    # Nimbus issue #113 (Mark Purcell, 2026-08-25): "if MASE is meant to
    # be computed, it isn't" -- validation_mase's own empty-dict-on-
    # insufficient-data behaviour (above) is correct by design, but
    # exposed no way to tell "genuinely can't compute this yet" apart
    # from "broken." Computing MASE's own scale needs a full CALENDAR
    # WEEK of lookback before even the FIRST training row, so any
    # install without ~8+ real days of history gets an empty dict every
    # time -- this field makes that visible instead of a bare {}: how
    # many real week-over-week points were actually found (out of
    # MIN_MASE_SCALE_POINTS needed), regardless of whether that count
    # crossed the threshold.
    mase_scale_points: int = 0
    # Same issue's second finding: "the dump should say what resolution
    # it trained at and what window it actually got, because '30 days'
    # is currently aspirational." resample_minutes is the fixed grid
    # spacing every training row is built on (RESAMPLE_MINUTES,
    # constant across every load/install); training_span_days is the
    # REAL elapsed calendar time between the first and last row that
    # actually survived lag-availability filtering into x_train/y_train
    # -- the true "how many days did this model actually train on"
    # answer, independent of both the configured train_days (which is a
    # request, not a guarantee) and training_points (a row count that
    # silently means something different at a different resample
    # resolution).
    resample_minutes: int = 0
    training_span_days: float = 0.0
    # Genuine model-derived quantile bounds -- None (not a GBRT with no
    # trees) when unavailable, so predict() and coordinator.py can tell
    # "no quantile model at all" apart from "a quantile model that
    # happens to output a small band."
    gbrt_lower: GBRT | None = None
    gbrt_upper: GBRT | None = None
    # Seasonal (weekday, hour) -> mean value lookup, built from the FULL
    # resampled training grid (every row with a real load value, no
    # lag-availability filtering -- unlike x_train/y_train). Deliberately
    # NOT keyed by minute-of-hour too (an earlier version of this fix
    # was, and it silently never matched anything -- see below). Added
    # 2026-08-15 to fix a real, confirmed-live exposure-bias bug in the
    # recursive multi-step forecast for power-signal targets: predict()'s
    # own lag_at() self-feeds its own predictions as later lag inputs once
    # past the first ~hour of real history (LAG_LONG_STEPS grid steps),
    # and for a signal whose lag features are heavily weighted (confirmed
    # by real backtesting) this compounds into a runaway anchor toward
    # whatever the recursive chain's OWN early trajectory happened to be
    # (e.g. "still mid-transition from an afternoon charge") rather than
    # ever reverting to the true, clean hour-of-day pattern. Confirmed
    # live 2026-08-15: forecasting Battery power from a real "charging
    # just stopped" moment, trained on real 45-day history, converged to
    # ~5.9-6.1kW evening peaks -- repeated near-identically day after
    # day -- against a real 45-day median of ~13kW every single evening
    # (tight IQR, ~12.4-14.0). Used by predict() (allow_negative=True
    # callers only -- see its own docstring) as the lag SOURCE once a
    # step's lag lookback falls past the real data horizon, instead of
    # the self-generated buffer -- grounds every later lag input in a
    # real, historically-observed value for that specific weekday/hour/
    # minute rather than letting error compound indefinitely. Loads
    # (allow_negative=False) are unaffected -- their own genuine near-
    # term momentum carry-over (e.g. "still running 15 min from now")
    # stays exactly as it was, only power signals with a strong, clean
    # calendar-driven rhythm and no real momentum-carry-over need get
    # anchored back to history like this. Bucketed by (weekday, hour,
    # 15-min-of-hour) -- e.g. minute=37 -> bucket 30. NOT exact minute:
    # both the training grid (built from whatever arbitrary wall-clock
    # instant the daily retrain job actually ran at) and the predict-time
    # grid (dt_util.utcnow() at whatever instant the coordinator's own
    # 2-min tick lands) step in exact 15-min increments from two
    # DIFFERENT, essentially-random starting offsets -- confirmed live
    # 2026-08-15 that keying by EXACT minute silently never matched
    # anything at all (a target's raw minute is almost never one of the
    # training grid's own 0/15/30/45 values), which is why the very first
    # version of this fix produced an UNCHANGED result despite compiling
    # and running without error. FLOORING to the nearest 15-min mark
    # (rather than matching the raw minute exactly) fixes this: any two
    # timestamps within the same 15-min window collapse to the identical
    # bucket regardless of their own arbitrary sub-15-min offset. An
    # intermediate version of this fix bucketed by (weekday, hour) only
    # (no minute-of-hour at all) to sidestep the exact-match bug the
    # simplest way possible -- that version worked, but gave every 15-min
    # step within the same hour an IDENTICAL lag input, and combined with
    # predict()'s damping-skip (needed to keep a genuine sharp transition
    # from blurring) produced a real, confirmed-live hard stair-step
    # (flat for up to 4 consecutive grid points, then an instant jump) in
    # the published forecast instead of a smoothly-varying curve. 15-min
    # bucketing keeps midnight (23:45 vs 00:00, still fully separate
    # buckets) exactly as sharp while removing that artificial flatness.
    seasonal_lookup: dict[tuple[int, int, int], float] = field(default_factory=dict)
    # nimbus issue #366 (Mark Purcell) finding 3: the only compat gate a
    # persisted pickle had was _load_model_from_disk()'s own x_mean.shape
    # check -- no way to reject a genuinely incompatible schema change
    # that ISN'T a feature-count mismatch (e.g. a field whose stored
    # semantics change without a shape change). schema_version is bumped
    # only for that kind of real, meaning-changing shape/semantics break;
    # a purely additive new field does not need a bump (see __setstate__
    # below, which backfills those regardless of schema_version).
    schema_version: int = TRAINED_MODEL_SCHEMA_VERSION
    # DC-006 slice 2 (nimbus #1574, Mark Purcell, 21 Oct 2026): the sign
    # convention the battery/grid/solar power features were trained in.
    # "native" is each sensor's own sign (every model trained in `legacy`,
    # and every model from before this field); "canonical" is the device
    # contract's (battery discharge-positive, grid import-positive), used
    # for a model trained while the device setup is `active`. Prediction
    # feeds a model the sign it was trained with.
    power_feature_sign: str = "native"
    # nimbus #2129: for a load that runs in bursts (an AC, a washer), the
    # level it counts as running at and how long its past runs lasted, in
    # hours, learned by learn_run_profile(). None / () for any other load.
    run_threshold_kw: float | None = None
    run_hours: tuple[float, ...] = ()
    # Forgejo nimbus-issues #23 (6 Dec 2026): the model for the steps whose lag
    # inputs are still real readings, when it differs from `model_type`.
    # `model_type` is the recursive (4 h) winner, scored with the model fed
    # on its own output; the first steps are not fed on their own output,
    # and there the one-step winner is the better model. Seen on a solar
    # power signal: k-NN won the 4 h score, GBRT won one step ahead, and on
    # a clear morning ramp k-NN's first steps read about 0.3 kW against
    # 3-4 kW measured. None when the two winners agree, or `model_type` is
    # naive: nothing changes then.
    near_model_type: str | None = None

    def __setstate__(self, state: dict) -> None:
        """A plain @dataclass's default pickling restores an old
        persisted object's __dict__ verbatim on unpickle, skipping
        __init__ and every field(default_factory=...)/`= default` entirely
        (see this repo's own CLAUDE.md, which first found this the hard
        way for seasonal_lookup: an old .pkl written before that field
        existed unpickled with the attribute genuinely MISSING, raising a
        real AttributeError on the very next predict() call). Rather than
        keep adding a defensive getattr(trained, "x", default) at every
        call site for every field ever added after some already-deployed
        pickle was written, seed every CURRENT field's default here first,
        then overlay the pickle's own real state on top -- any field the
        old pickle didn't have keeps the default instead of being absent,
        so direct attribute access anywhere in the codebase is safe.
        schema_version above is the harder gate for a genuine breaking
        change; this only backfills additive fields for pickles from
        before they existed.
        """
        self.__dict__.update(
            {
                "validation_mae": {},
                "validation_mase": {},
                "validation_recursive_mae": {},
                "validation_recursive_mae_by_horizon": {},
                "mase_scale_points": 0,
                "resample_minutes": 0,
                "training_span_days": 0.0,
                "gbrt_lower": None,
                "gbrt_upper": None,
                "seasonal_lookup": {},
                "schema_version": 0,
                "power_feature_sign": "native",
                "run_threshold_kw": None,
                "run_hours": (),
                "near_model_type": None,
            }
        )
        self.__dict__.update(state)


def resample_last_value(
    events: list[tuple[datetime, float]],
    grid: list[datetime],
    max_staleness: timedelta | None = None,
) -> list[float | None]:
    """Forward-fill a series of (timestamp, value) events onto a fixed `grid`.

    `events` must already be sorted ascending by timestamp. Returns None for
    any grid point before the first event (nothing to fill from yet).

    `max_staleness` (nimbus issue #353, Mark Purcell, defect 2): when
    given, a grid point whose most recent real event is OLDER than this
    is treated the same as "nothing to fill from yet" (returns None)
    instead of forward-filling an arbitrarily stale value. Without this,
    an HA outage or a sensor going `unavailable` for (say) two real days
    holds the last-known value flat across the entire gap -- trained on
    as if it were genuine, continuously-observed load/temp/humidity/
    battery/grid/solar for every one of those grid points, and folded
    into `seasonal_lookup`'s own per-bucket averages as a real (but
    entirely fabricated) constant. `None` (the default) preserves the
    original unbounded forward-fill -- this is a pure function shared by
    every one of train_model()'s call sites, some of which may
    legitimately want a different staleness tolerance (or none at all)
    depending on the caller's own real update cadence, so the bound is
    opt-in per call, not baked into this function's own behaviour.

    nimbus issue #368: bisects on `_dst_safe_key()`-normalized (UTC)
    instants, not the raw tz-aware local datetimes -- see that
    function's own docstring for why a plain aware-to-aware comparison
    is fold-blind across a DST transition. `max_staleness` is likewise
    compared as a real elapsed-UTC-time difference, not wall-clock, for
    the identical reason.

    nimbus issue #1556: an event whose value is NaN is an explicit GAP
    marker -- the source was `unavailable`/`unknown`, or Home Assistant
    itself was not running -- and every grid point it covers, up to the
    next real event, is None. That is what lets a change-only source be
    held without a wall-clock staleness cap (see train_model()'s
    `change_only_from`): an outage no longer has to be guessed from the
    length of a gap, because the fetch layer says where it is.
    """
    times = [_dst_safe_key(e[0]) for e in events]
    values = [e[1] for e in events]
    out: list[float | None] = []
    for g in grid:
        g_key = _dst_safe_key(g)
        idx = bisect_right(times, g_key) - 1
        if idx < 0:
            out.append(None)
            continue
        if max_staleness is not None and (g_key - times[idx]) > max_staleness:
            out.append(None)
            continue
        if not math.isfinite(values[idx]):
            out.append(None)
            continue
        out.append(values[idx])
    return out


def thin_to_grid(
    events: list[tuple[datetime, float]], grid: list[datetime]
) -> list[tuple[datetime, float]]:
    """`events` cut down to what resample_last_value() and resample_observed_mask()
    read on `grid`: for each stretch up to a grid point (after the one before it), its
    last event; nothing after the last grid point. Both functions see only the last
    event at or before each grid point, so their output is identical on the full
    list and on this one (household, 3 Dec 2026: a retrain read 1.5 million grid-power
    readings over 30 days into Home Assistant's memory and used one in 180 of them).
    `events` must be sorted ascending, as both functions require; a list that is not
    is returned unchanged."""
    if not events or not grid:
        return list(events)
    keys = [_dst_safe_key(g) for g in grid]
    out: list[tuple[datetime, float]] = []
    slots: list[int] = []
    previous = None
    for event in events:
        key = _dst_safe_key(event[0])
        if previous is not None and key < previous:
            return list(events)
        previous = key
        slot = bisect_left(keys, key)
        if slot >= len(keys):
            continue  # after the last grid point: never read
        if slots and slots[-1] == slot:
            out[-1] = event
        else:
            out.append(event)
            slots.append(slot)
    return out


def resample_observed_mask(
    events: list[tuple[datetime, float]], grid: list[datetime]
) -> list[bool]:
    """Parallel to resample_last_value() above: True at a grid point only
    when it carries a genuinely NEW observation (the underlying source
    event index advanced since the previous grid point); False where the
    resampled value is a pure forward-fill carry-over with zero new
    information at that point.

    nimbus issue #350 (Mark Purcell): resample_last_value() forward-fills
    the LAST known value onto every grid point regardless of how sparse
    the real source events are -- for an hourly-cadence source (LTS
    statistics, or any load that just doesn't update often) resampled
    onto the 15-min training grid, three of every four consecutive grid
    points carry the IDENTICAL forward-filled value. train_model()'s own
    lag_short feature is "the value LAG_SHORT_STEPS grid points ago" --
    for exactly these forward-filled points, that's frequently the exact
    same source event as the target itself, so lag_short == y trivially
    for the row. Reproduced live (30 days of hourly LTS events resampled
    onto a 15-min grid): 75.0% of rows had lag_short identical to the
    target, and GBRT's own reported validation MAE was roughly HALF what
    the same data scored at its true, native hourly cadence -- the model
    was being rewarded for copying a lag input that IS the answer, not
    genuinely forecasting.

    Used by train_model() to skip emitting a training ROW at grid points
    where the TARGET itself isn't a genuine new observation -- the lag
    inputs feeding that row can still legitimately be forward-filled
    (a real "this was the last known value" fact), it's specifically the
    row's own y that must be real, or the row is manufactured, not
    observed.

    nimbus issue #368: same UTC-normalized bisect as resample_last_value()
    above, for the same DST-fold-blindness reason.
    """
    times = [_dst_safe_key(e[0]) for e in events]
    finite = [math.isfinite(e[1]) for e in events]
    out: list[bool] = []
    prev_idx = -1
    for g in grid:
        idx = bisect_right(times, _dst_safe_key(g)) - 1
        # nimbus issue #1556: a NaN gap marker is never an observation.
        out.append(idx >= 0 and idx != prev_idx and finite[idx])
        prev_idx = idx
    return out


def _dst_safe_add(dt: datetime, delta: timedelta) -> datetime:
    """Add a real-elapsed-time `delta` to a tz-aware LOCAL `dt`, computed
    in UTC so a DST transition inside the span can't distort it, then
    converted back to `dt`'s own local tzinfo.

    nimbus issue #368: `dt + delta` on a ZoneInfo-aware datetime is pure
    wall-clock arithmetic -- Python only ever touches the naive field
    values and reattaches the same tzinfo, it does NOT re-resolve the
    UTC offset for the result. Across a real DST transition this either
    marches straight through wall-clock times that never happened
    (spring-forward) or produces duplicate/out-of-order instants for the
    repeated hour (fall-back) -- confirmed live against Australia/Sydney
    for both directions (this repo's own reference household is
    Brisbane, which never observes DST, so this was invisible there).
    Doing the arithmetic in UTC first makes `delta` mean exactly what it
    says (real elapsed time) regardless of any local transition inside
    the span; converting back to local afterward keeps every existing
    caller's contract (a local, ZoneInfo-aware datetime) unchanged.
    """
    return (dt.astimezone(UTC) + delta).astimezone(dt.tzinfo)


def _dst_safe_key(dt: datetime) -> datetime:
    """UTC-normalized sort/comparison key for a tz-aware LOCAL datetime.

    nimbus issue #368: Python's own aware-datetime comparison only
    corrects for UTC offset when the two operands' `tzinfo` attributes
    are NOT the same object -- when both share the identical ZoneInfo
    instance (the normal case throughout this module: every timestamp
    carries the same configured local zone), comparison instead compares
    the NAIVE wall-clock fields directly and ignores `fold` entirely.
    During a real fall-back DST transition, the ambiguous repeated
    hour's two real, hour-apart instants (fold=0 and fold=1) then
    compare as EQUAL -- silently breaking the ascending-order assumption
    bisect_right() requires, and returning a value from the wrong
    occurrence of that hour (confirmed live against Australia/Sydney:
    got hour-6..9 values where hour-2..5 values were expected).
    Comparing the UTC-converted key instead is unambiguous regardless of
    fold, DST, or which local zone is in play.
    """
    return dt.astimezone(UTC)


def _build_grid(
    start: datetime, end: datetime, resample_minutes: int
) -> list[datetime]:
    step = timedelta(minutes=resample_minutes)
    grid = []
    t = start
    end_key = _dst_safe_key(end)
    while _dst_safe_key(t) <= end_key:
        grid.append(t)
        t = _dst_safe_add(t, step)
    return grid


def _knn_predict_batch(
    x_mean: np.ndarray,
    x_std: np.ndarray,
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_query_raw: np.ndarray,
) -> np.ndarray:
    x_query_std = (x_query_raw - x_mean) / x_std
    k = min(K_NEIGHBORS, len(y_train))
    preds = np.empty(len(x_query_std))
    for i, row in enumerate(x_query_std):
        dists = np.sqrt(np.sum((x_train - row) ** 2, axis=1))
        nearest_idx = np.argpartition(dists, k - 1)[:k]
        nearest_dists = dists[nearest_idx]
        weights = 1.0 / (nearest_dists + DISTANCE_EPSILON)
        preds[i] = float(np.sum(weights * y_train[nearest_idx]) / np.sum(weights))
    return preds


def _mae(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.mean(np.abs(a - b)))


def _recursive_multistep_mae(
    predict_at,
    *,
    grid: list[datetime],
    load_vals: list[float | None],
    load_observed: list[bool],
    origins: list[int],
    horizon_steps: int,
    default_lag: float,
) -> float | None:
    """Rolling-origin recursive multi-step MAE (nimbus issue #351).

    For each `origin` grid index, walks forward `horizon_steps` grid
    points calling `predict_at(i, lag_short_v, lag_long_v)` for a
    candidate's own prediction at index `i`. `lag_short_v`/`lag_long_v`
    come from real history for any index at or before `origin`, and from
    this SAME function's own earlier predictions for any index after it --
    exactly the self-feeding lag chain predict() runs in production (see
    RECURSIVE_VALIDATION_HORIZON_STEPS's own module-level comment), just
    against grid-index arithmetic rather than predict()'s own datetime/
    DST-safety machinery (unneeded here -- the training grid is already
    DST-safe by construction).

    `predict_at` is model-specific (k-NN/GBRT build a real feature row
    and query their own fitted model; naive does a plain "one week ago"
    lookup with `lag_long_v` as its fallback) -- this function owns only
    the origin/recursion bookkeeping shared by all three candidates.

    Returns None (not 0.0 or NaN) when no origin produced a single real,
    observed comparison point -- an honest "couldn't compute this," not
    a fabricated number silently treated as a genuine zero-error result.
    """
    errors: list[float] = []
    for origin in origins:
        generated: dict[int, float] = {}

        def value_at(i: int, _origin: int = origin, _generated=generated) -> float:
            if i <= _origin:
                v = load_vals[i] if 0 <= i < len(load_vals) else None
                if v is not None and math.isfinite(v):
                    return v
                return default_lag
            return _generated.get(i, default_lag)

        for i in range(origin + 1, min(origin + 1 + horizon_steps, len(grid))):
            lag_short_v = value_at(i - LAG_SHORT_STEPS)
            lag_long_v = value_at(i - LAG_LONG_STEPS)
            pred = predict_at(i, lag_short_v, lag_long_v)
            generated[i] = pred
            actual = load_vals[i] if i < len(load_vals) else None
            if (
                actual is not None
                and math.isfinite(actual)
                and i < len(load_observed)
                and load_observed[i]
            ):
                errors.append(abs(pred - actual))
    if not errors:
        return None
    return float(np.mean(errors))


def near_model_type_for(model_type: str, one_step_mae: dict[str, float]) -> str | None:
    """The one-step winner of k-NN and GBRT, when it differs from the
    recursive winner `model_type` (#23). None when they agree, when
    `model_type` is naive, or when the one-step scores are missing."""
    if model_type not in ("knn", "gbrt"):
        return None
    if "knn" not in one_step_mae or "gbrt" not in one_step_mae:
        return None
    best = "gbrt" if one_step_mae["gbrt"] < one_step_mae["knn"] else "knn"
    return best if best != model_type else None


def train_model(
    *,
    load_events: list[tuple[datetime, float]],
    temp_events: list[tuple[datetime, float]],
    humidity_events: list[tuple[datetime, float]],
    curtailment_events: list[tuple[datetime, float]],
    start: datetime,
    end: datetime,
    resample_minutes: int,
    min_training_points: int,
    schedule_start_hour: float | None = None,
    schedule_end_hour: float | None = None,
    battery_events: list[tuple[datetime, float]] | None = None,
    grid_events: list[tuple[datetime, float]] | None = None,
    solar_events: list[tuple[datetime, float]] | None = None,
    max_staleness_minutes: float | None = None,
    label: str | None = None,
    change_only_from: datetime | None = None,
) -> TrainedModel | None:
    """Build a fresh model from real (local-time) history events.

    Trains AND validates k-NN and GBRT, and computes a seasonal-naive
    baseline, on a chronological hold-out split, picks whichever of the
    three actually performed better on THAT held-out data for THIS load
    (nimbus issue #110: naive genuinely competes for deployment, not
    just for reporting), then refits the winner on the full dataset if
    it's an ML model (naive needs no refit -- predict() computes it
    directly from the seasonal_lookup table built earlier in this same
    function). The hold-out split is for model SELECTION only -- an ML
    winner trains on everything available, since more data is strictly
    better once the choice of model type is settled.

    Returns None (logging why) rather than raising, so a bad training
    cycle never takes the integration down -- the coordinator just keeps
    using whatever model it already has (or none yet) and tries again
    next cycle.

    label (nimbus issue #1206): the signal this call is training, used
    only to prefix this function's own log lines. Optional and defaulting
    to None so `ml/` stays HA-import-free -- this module has no access to
    entity names and should not acquire any; the caller supplies it.

    Why it exists: every line logged below described a model without
    naming which signal it belonged to. On the reference household that
    produced 43 unattributable "Only N usable training points" warnings
    across four days -- point counts of 57, 59, 63, 65, 165, 170, 294 --
    with no way to tell whether that was one chronically starved signal
    retrying or seven different ones, nor whether it was a new subentry
    warming up (expected) or one that had never trained (real). The
    executor reassigns `SyncWorker_N` between calls, so the thread name
    is not an answer either.

    max_staleness_minutes (nimbus issue #375, Mark Purcell, codebase
    review): overrides the default lag-staleness cap (resample_minutes *
    MAX_TRAINING_STALENESS_GRID_STEPS, #353's own outage-detection
    guard) when given. Real, live-reproduced mechanism this exists for:
    coordinator.py's own hybrid/lts training sources feed events derived
    from HA's hourly long-term-statistics buckets, a coarser cadence
    than this function's own 15-min training grid -- resample_observed_
    mask() (#350) correctly marks only ONE grid point per hour as a
    genuine observation, but that point's own LAG lookup (one grid step
    back) can land up to ~59 minutes after the PREVIOUS hour's LTS
    event, which the default 45-min cap (sized for recorder-cadence
    data) rejects as stale -- silently dropping every single LTS-derived
    training row. Confirmed live: a real install training on 60 days of
    hybrid history (55 days LTS + 5 days recorder) produced only
    ~470 usable rows -- exactly "5 days at native cadence," meaning the
    entire 55-day LTS contribution was silently zero. This module stays
    source-agnostic by design (no knowledge of "LTS" or HA at all) --
    the caller who DOES know which training_source is active passes the
    right cap in; None (the default) preserves the original, unchanged
    behaviour for the plain recorder-only path.

    change_only_from (nimbus issue #1556): from this instant on, every
    events list is CHANGE-ONLY history -- Home Assistant's recorder,
    which writes a row only when a value changes, so a circuit sitting
    at 0 W for six hours writes nothing for six hours and is genuinely
    at 0 W throughout. For grid points at or after it, a held value is
    therefore a real observation: it is forward-filled with no
    wall-clock staleness cap, and it counts as a training target. Real
    outages are marked explicitly by the caller as NaN events (see
    resample_last_value()), so they still drop out.

    Why it exists: under the #353 cap and the #350 observed-mask alone,
    an idle stretch longer than three grid steps became None, and a held
    point never became a training row, so a circuit's idle time
    contributed no rows at all. Measured on the reference household's
    real history: a heater with 15 usable points in 30 days and a
    laundry circuit with 437, both refusing to retrain, while the models
    served for them -- trained almost only on moments the circuit was
    switching or running -- forecast 3.3 kW and 0.42 kW against 0.00
    and 0.10 kW actual.

    Grid points BEFORE it keep the original rules exactly. That is what
    the long-term-statistics part of a hybrid window needs: hourly LTS
    buckets are one observation per hour, not change-only samples, and
    #350's mask is right for them. None (the default) applies the
    original rules everywhere: the LTS source, and any caller that does
    not know where its events came from.
    """
    # nimbus issue #1206: one prefix, applied to every line this
    # function logs, so a multi-subentry install can attribute any of
    # them. Empty string when no label is given, which keeps every
    # existing message byte-identical for callers that do not pass one
    # -- including the standalone/cron copy and every existing test.
    _pre = f"{label}: " if label else ""
    if not load_events:
        _LOGGER.warning(
            "%sNo load history available -- skipping this training cycle.", _pre
        )
        return None

    grid = _build_grid(start, end, resample_minutes)
    max_staleness = timedelta(
        minutes=max_staleness_minutes
        if max_staleness_minutes is not None
        else resample_minutes * MAX_TRAINING_STALENESS_GRID_STEPS
    )
    # nimbus issue #1556: grid points at or after change_only_from use the
    # change-only rule (see the docstring); earlier points keep the
    # original capped forward-fill.
    held_from = [
        change_only_from is not None
        and _dst_safe_key(g) >= _dst_safe_key(change_only_from)
        for g in grid
    ]

    def _resample(events: list[tuple[datetime, float]]) -> list[float | None]:
        capped = resample_last_value(events, grid, max_staleness=max_staleness)
        if not any(held_from):
            return capped
        held = resample_last_value(events, grid)
        return [
            h if hf else c for h, c, hf in zip(held, capped, held_from, strict=True)
        ]

    load_vals = _resample(load_events)
    # nimbus issue #350: see resample_observed_mask()'s own docstring --
    # used below (the x_rows loop) to skip emitting a training ROW where
    # the TARGET itself is a pure forward-fill carry-over, not a genuine
    # new observation. Deliberately NOT applied to the seasonal_lookup
    # table just below, which intentionally wants the widest possible
    # real-data coverage regardless of whether a given point happens to
    # also be freshly-observed (see that table's own comment).
    load_observed = resample_observed_mask(load_events, grid)
    # nimbus issue #1556: in the change-only segment a held value is a
    # genuine observation, so every point with a real value is a target.
    load_observed = [
        (lv is not None and math.isfinite(lv)) if hf else obs
        for lv, hf, obs in zip(load_vals, held_from, load_observed, strict=True)
    ]

    # Seasonal lookup (see TrainedModel.seasonal_lookup's own docstring) --
    # built from EVERY grid point with a real observed value, deliberately
    # BEFORE the lag-availability-filtered x_rows loop below (which drops
    # the first LAG_LONG_STEPS rows and any row with a lag gap) -- this
    # table needs the widest possible real-data coverage, not just rows
    # that happened to also have clean lag history.
    # Bucketed by (weekday, hour, 15-min-of-hour) -- NOT just (weekday,
    # hour) -- confirmed live 2026-08-15, the SAME day the hourly version
    # shipped: an hourly bucket gives every 15-min step within that hour
    # an IDENTICAL lag input, and combined with the damping-skip fix
    # below (needed to keep a genuine sharp transition, like midnight,
    # from blurring), the model's raw output for seasonal-anchored steps
    # came out as a hard stair-step (flat for up to 4 consecutive grid
    # points, then an instant jump at the hour boundary) instead of a
    # smoothly-varying curve -- real live example: Whole House held
    # exactly 1.399 for 2.5 hours straight (16:18 through 18:48) then
    # jumped. Bucketing by 15-min-of-hour instead gives every grid point
    # its own real seasonal value, letting the model vary smoothly across
    # the hour the same way it already does for a genuine sharp boundary
    # like midnight -- 23:45 and 00:00 are STILL fully separate buckets,
    # so this does NOT reintroduce the original 45-min midnight-blur bug;
    # it only removes the artificial flatness WITHIN an hour, which was
    # never a deliberate design goal, just an unexamined side effect of
    # choosing hourly granularity to sidestep the earlier exact-minute
    # alignment bug (see the exact-minute mismatch note below).
    seasonal_sums: dict[tuple[int, int, int], list[float]] = {}
    hour_sums: dict[int, list[float]] = {}
    for g, lv in zip(grid, load_vals, strict=True):
        # nimbus issue #353: a NaN load_vals entry (see
        # resample_last_value()'s own callers -- coordinator.py now
        # filters this at the fetch layer, but this is a cheap,
        # worthwhile second line of defense for any other caller) would
        # otherwise poison every seasonal_lookup bucket it lands in, since
        # sum([..., nan, ...]) is itself NaN.
        if lv is None or not math.isfinite(lv):
            continue
        minute_bucket = (g.minute // 15) * 15
        seasonal_sums.setdefault((g.weekday(), g.hour, minute_bucket), []).append(lv)
        # Shrinkage target stays hour-only (not hour+minute_bucket) --
        # deliberately the BROADEST reasonably-robust reference available
        # (every weekday AND every 15-min sub-bucket within that hour),
        # since a 15-min-granularity bucket has the same thin ~6-7-sample
        # count as the old hourly one did and needs an equally robust
        # target to shrink toward, not a narrower one.
        hour_sums.setdefault(g.hour, []).append(lv)
    # Shrinkage toward the overall per-hour average (2026-08-15, found
    # live the same day the seasonal fix itself was built): a 45-day
    # window gives only ~6-7 real samples per individual (weekday, hour)
    # bucket -- confirmed live that one genuinely quiet/anomalous Sunday
    # alone was enough to drag that one weekday's own evening average
    # down to ~8kW against every other weekday's ~13kW, with nothing in
    # this household's real automation history suggesting the underlying
    # pattern is actually weekday-dependent (the P2P sell automation runs
    # the same way every night). SHRINKAGE_K=5 means a bucket with 5 real
    # samples gets weighted 50/50 with the far more robust all-weekday
    # hourly average; a bucket with many more samples relies mostly on
    # its own genuine value; a bucket with very few leans almost entirely
    # on the broader hourly pattern instead of trusting a handful of
    # points. Standard empirical-Bayes-style shrinkage, not a special
    # per-load hack.
    SHRINKAGE_K = 5
    seasonal_lookup: dict[tuple[int, int, int], float] = {}
    for (wd, hr, mb), vs in seasonal_sums.items():
        hour_mean = sum(hour_sums[hr]) / len(hour_sums[hr])
        n = len(vs)
        seasonal_lookup[(wd, hr, mb)] = (sum(vs) + SHRINKAGE_K * hour_mean) / (
            n + SHRINKAGE_K
        )
    temp_vals = _resample(temp_events) if temp_events else [None] * len(grid)
    humidity_vals = (
        _resample(humidity_events) if humidity_events else [None] * len(grid)
    )
    curtailment_vals = (
        _resample(curtailment_events) if curtailment_events else [None] * len(grid)
    )
    battery_vals = _resample(battery_events) if battery_events else [None] * len(grid)
    grid_vals = _resample(grid_events) if grid_events else [None] * len(grid)
    solar_vals = _resample(solar_events) if solar_events else [None] * len(grid)

    x_rows: list[list[float]] = []
    y_vals: list[float] = []
    # Parallel to x_rows/y_vals (same length, same order, some grid
    # indices skipped whenever a row was None-filtered above) -- kept so
    # the seasonal-naive/MASE code below can look up "this row's actual
    # position in `grid`/`load_vals`" and "this row's own lag_long value"
    # without re-deriving either from scratch or assuming row index i
    # lines up with grid index i (it doesn't, once any rows are skipped).
    grid_indices: list[int] = []
    lag_long_vals: list[float] = []
    # Forgejo nimbus-issues #33 (Mark Purcell): True where a CONFIGURED
    # temperature or humidity input had no reading (an outage), so the row
    # was built with the 22 C / 50 % stand-in. Dropped below when enough real
    # rows remain.
    weather_missing: list[bool] = []
    # Start at LAG_LONG_STEPS so every row has real lag history behind it
    # from this same grid -- no separate fetch needed at training time,
    # unlike at forecast time where the lag has to come from somewhere.
    for i in range(LAG_LONG_STEPS, len(grid)):
        lv = load_vals[i]
        lag_short_v = load_vals[i - LAG_SHORT_STEPS]
        lag_long_v = load_vals[i - LAG_LONG_STEPS]
        if lv is None or lag_short_v is None or lag_long_v is None:
            continue
        # nimbus issue #353: a defensive second line against exactly the
        # NaN-poisoning chain the issue describes (one NaN row -> NaN
        # x_mean/x_std -> every validation_mae NaN -> min() over a NaN
        # dict still "picks" a model -> predict() silently returns 0.0
        # for every step) -- coordinator.py's fetch layer now filters
        # this at the source, this only guards a caller that bypasses it.
        if not (
            math.isfinite(lv)
            and math.isfinite(lag_short_v)
            and math.isfinite(lag_long_v)
        ):
            continue
        # nimbus issue #350: skip a row whose TARGET is a pure forward-
        # fill carry-over, not a genuine new observation -- see
        # resample_observed_mask()'s own docstring for the full "lag_
        # short == y trivially, for sparse sources resampled onto a
        # finer training grid" story this fixes. The row's own lag
        # inputs (lag_short_v/lag_long_v above) can still legitimately
        # be forward-filled -- only the target itself must be real, or
        # the row is manufactured, not observed.
        if not load_observed[i]:
            continue
        # mypy issue #384: narrowing a repeated subscript expression
        # (`temp_vals[i]`) doesn't work -- mypy can't assume two accesses
        # return the same value, so `temp_vals[i] if temp_vals[i] is not
        # None else ...` still infers `float | None` for the true branch.
        # Assigning the raw subscript to a local first makes the ternary
        # narrow correctly.
        _tv_raw = temp_vals[i]
        _hv_raw = humidity_vals[i]
        _cv_raw = curtailment_vals[i]
        _bv_raw = battery_vals[i]
        _gv_raw = grid_vals[i]
        _sv_raw = solar_vals[i]
        tv = _tv_raw if _tv_raw is not None else 22.0
        hv = _hv_raw if _hv_raw is not None else 50.0
        weather_missing.append(
            (bool(temp_events) and _tv_raw is None)
            or (bool(humidity_events) and _hv_raw is None)
        )
        cv = _cv_raw if _cv_raw is not None else 0.0
        bv = _bv_raw if _bv_raw is not None else 0.0
        gv = _gv_raw if _gv_raw is not None else 0.0
        sv = _sv_raw if _sv_raw is not None else 0.0
        x_rows.append(
            build_features(
                grid[i],
                tv,
                hv,
                lag_short_v,
                lag_long_v,
                cv,
                schedule_start_hour,
                schedule_end_hour,
                bv,
                gv,
                sv,
            )
        )
        y_vals.append(lv)
        grid_indices.append(i)
        lag_long_vals.append(lag_long_v)

    # Forgejo nimbus-issues #33: an hour whose configured temperature or
    # humidity input was down is not real weather. Training on the 22 C / 50 %
    # stand-in teaches the model that a 50-hour provider outage was 50 hours
    # of mild weather. Leave those rows out, unless that would leave too few
    # to train on (a new sensor with little history keeps the old behaviour).
    n_missing = sum(weather_missing)
    if n_missing and len(x_rows) - n_missing >= min_training_points:
        keep = [k for k, m in enumerate(weather_missing) if not m]
        x_rows = [x_rows[k] for k in keep]
        y_vals = [y_vals[k] for k in keep]
        grid_indices = [grid_indices[k] for k in keep]
        lag_long_vals = [lag_long_vals[k] for k in keep]
        _LOGGER.info(
            "%sLeft %d training points out: their temperature or humidity "
            "input had no reading.",
            _pre,
            n_missing,
        )
    elif n_missing:
        _LOGGER.info(
            "%s%d training points have no temperature or humidity reading; "
            "kept with stand-in values, since leaving them out would leave "
            "fewer than %d.",
            _pre,
            n_missing,
            min_training_points,
        )

    if len(x_rows) < min_training_points:
        _LOGGER.warning(
            "%sOnly %d usable training points (need >= %d) -- skipping this cycle.",
            _pre,
            len(x_rows),
            min_training_points,
        )
        return None

    x_all = np.array(x_rows, dtype=np.float64)
    y_all = np.array(y_vals, dtype=np.float64)
    grid_idx_all = np.array(grid_indices, dtype=np.int64)
    lag_long_all = np.array(lag_long_vals, dtype=np.float64)
    week_steps = round(NAIVE_SEASONAL_STEPS_PER_WEEK_DAYS * 24 * 60 / resample_minutes)

    # Chronological split -- x_rows/y_vals are already in time order since
    # the grid itself is, so a plain index cut is a real chronological
    # split, not a random one.
    split = int(len(x_all) * (1 - VALIDATION_HOLDOUT_FRACTION))
    split = max(
        split, min_training_points // 2
    )  # keep a real training set even on a small window
    x_tr, y_tr = x_all[:split], y_all[:split]
    x_val, y_val = x_all[split:], y_all[split:]
    grid_idx_tr, grid_idx_val = grid_idx_all[:split], grid_idx_all[split:]
    lag_long_val = lag_long_all[split:]

    x_mean = x_tr.mean(axis=0)
    x_std = x_tr.std(axis=0)
    x_std[x_std < 1e-9] = 1.0  # avoid divide-by-zero on a constant feature column
    x_tr_std = (x_tr - x_mean) / x_std

    validation_mae: dict[str, float] = {}
    validation_mase: dict[str, float] = {}
    recursive_mae: dict[str, float] = {}
    # nimbus issue #937: horizon -> {candidate: mae}. Diagnostic
    # only; model_type is never read from it.
    recursive_mae_by_horizon: dict[str, dict[str, float]] = {}
    mase_scale_points = 0
    model_type = (
        "knn"  # safe default if validation set is too small to compare meaningfully
    )
    gbrt_lower_final: GBRT | None = None
    gbrt_upper_final: GBRT | None = None

    if len(x_val) >= 20:
        # Both candidates are fit on x_tr_std (standardized against the
        # TRAINING portion's own mean/std), so both must be evaluated on
        # x_val standardized the SAME way, not raw. k-NN's own helper
        # re-standardizes its query rows internally (it's called with raw
        # x_val on purpose, matching its normal calling convention
        # elsewhere in this module); GBRT's predict() has no such built-in
        # step -- its tree thresholds were learned directly against
        # standardized values, so an un-standardized x_val here would
        # silently evaluate every split against the wrong scale and make
        # GBRT look far worse than it really is. Caught in review before
        # this ever ran against real data.
        x_val_std = (x_val - x_mean) / x_std

        knn_val_pred = _knn_predict_batch(x_mean, x_std, x_tr_std, y_tr, x_val)
        validation_mae["knn"] = _mae(y_val, knn_val_pred)

        # nimbus issue #351 (Mark Purcell): early stopping picked its own
        # best round using x_val_std/y_val -- the SAME points
        # validation_mae["gbrt"] was then scored on below. That's real
        # leakage: GBRT gets to peek at the exact set it's later
        # judged against and stop at whichever round scores best on it,
        # an optimistic bias neither k-NN (no per-round tuning at all)
        # nor naive (no tuning, period) receive. Fixed by early-stopping
        # against a further chronological split carved out of the
        # TRAINING portion instead -- x_val_std/y_val stays completely
        # untouched until the single, final MAE computation, a genuinely
        # held-out measurement of whatever round early stopping picked,
        # not the set that picked it. Falls back to the old fixed-
        # n_estimators fit (no early stopping at all) when the training
        # portion is too small to carve out a real early-stopping
        # sub-split without starving the fit itself -- same "no
        # legitimate held-out set, don't fake one" reasoning gbrt_final's
        # own no-early-stopping refit below already uses.
        gbrt_es_split = int(len(x_tr_std) * (1 - VALIDATION_HOLDOUT_FRACTION))
        gbrt_val = GBRT(
            n_estimators=GBRT_N_ESTIMATORS,
            max_depth=GBRT_MAX_DEPTH,
            learning_rate=GBRT_LEARNING_RATE,
            min_samples_leaf=GBRT_MIN_SAMPLES_LEAF,
        )
        if len(x_tr_std) - gbrt_es_split >= 20:
            gbrt_val.fit(
                x_tr_std[:gbrt_es_split],
                y_tr[:gbrt_es_split],
                x_val=x_tr_std[gbrt_es_split:],
                y_val=y_tr[gbrt_es_split:],
                early_stopping_rounds=GBRT_EARLY_STOPPING_ROUNDS,
            )
        else:
            gbrt_val.fit(x_tr_std, y_tr)
        gbrt_val_pred = gbrt_val.predict(x_val_std)
        validation_mae["gbrt"] = _mae(y_val, gbrt_val_pred)

        # Seasonal-naive baseline: "what was this load doing at this exact
        # same time one week ago" -- a genuine, trivial-to-compute
        # non-ML candidate in the same comparison, not just a separately
        # reported number. Falls back to the row's own lag_long value
        # (the same fallback predict() itself uses) on any validation
        # row where a week-ago grid point doesn't exist yet or wasn't
        # observed -- honest best-available reference, not a skipped row
        # (skipping would silently shrink the comparison's sample size
        # relative to knn/gbrt's own full validation set).
        naive_val_pred = np.empty(len(grid_idx_val))
        for j, idx in enumerate(grid_idx_val):
            week_ago_idx = int(idx) - week_steps
            week_val = load_vals[week_ago_idx] if week_ago_idx >= 0 else None
            # nimbus issue #353: this reads load_vals at an arbitrary
            # week-ago index, not one already isfinite-screened by the
            # x_rows loop above -- a NaN week-ago reading must fall
            # through to the same lag_long_val fallback as a genuinely
            # missing one, or it poisons this baseline's own MAE (and,
            # via min() over validation_mae, potentially model_type
            # selection itself) even though the ML candidates are clean.
            if week_val is not None and not math.isfinite(week_val):
                week_val = None
            naive_val_pred[j] = week_val if week_val is not None else lag_long_val[j]
        validation_mae["naive"] = _mae(y_val, naive_val_pred)

        # Nimbus issue #110 (Mark Purcell, 2026-08-25): "why can't the
        # overnight forecast be at least as good as the rolling 5-day
        # average" -- until this fix, it structurally couldn't be: the
        # naive seasonal baseline was computed and reported (above, and
        # for MASE scaling below) but never actually competed for
        # deployment, so a load whose real ML candidates were BOTH worse
        # than naive (validation_mase >= 1.0 for both) still had one of
        # them deployed anyway. Ties are broken in insertion order (knn,
        # then gbrt, then naive) -- unchanged from the old knn/gbrt-only
        # tie behaviour, and naive only wins by being strictly better
        # than both real candidates, never merely tying one.
        candidate_mae = {
            "knn": validation_mae["knn"],
            "gbrt": validation_mae["gbrt"],
            "naive": validation_mae["naive"],
        }
        _LOGGER.info(
            "%sModel validation (one-step): knn_mae=%.4f gbrt_mae=%.4f naive_mae=%.4f",
            _pre,
            validation_mae["knn"],
            validation_mae["gbrt"],
            validation_mae["naive"],
        )

        # Nimbus issue #351 (Mark Purcell): model_type is now decided by
        # rolling-origin RECURSIVE multi-step MAE, not the one-step
        # numbers just logged above -- see RECURSIVE_VALIDATION_HORIZON_
        # STEPS's own module-level comment for the full "one-step scoring
        # never exercises predict()'s own self-feeding lag regime, and
        # structurally flatters knn/gbrt over naive" story. Falls back to
        # the one-step candidate_mae only when the validation region is
        # too short to fit a single recursive origin (see origins' own
        # construction below) -- an honest degradation, not a silent one
        # (recursive_mae stays {} in that case, visible on TrainedModel).
        valid_origins = [int(idx) for idx in grid_idx_val if int(idx) + 1 < len(grid)]
        if len(valid_origins) > RECURSIVE_VALIDATION_MAX_ORIGINS:
            pick_every = len(valid_origins) / RECURSIVE_VALIDATION_MAX_ORIGINS
            origins = [
                valid_origins[int(k * pick_every)]
                for k in range(RECURSIVE_VALIDATION_MAX_ORIGINS)
            ]
        else:
            origins = valid_origins

        if origins:
            default_lag_val = float(np.mean(y_tr)) if len(y_tr) else 0.0

            def _knn_predict_at(i: int, lag_short_v: float, lag_long_v: float) -> float:
                # mypy issue #384: see the identical local-var-first note
                # on the training-row construction above -- narrowing a
                # repeated subscript expression doesn't work in mypy.
                _tv_raw = temp_vals[i]
                _hv_raw = humidity_vals[i]
                _cv_raw = curtailment_vals[i]
                _bv_raw = battery_vals[i]
                _gv_raw = grid_vals[i]
                _sv_raw = solar_vals[i]
                tv = _tv_raw if _tv_raw is not None else 22.0
                hv = _hv_raw if _hv_raw is not None else 50.0
                cv = _cv_raw if _cv_raw is not None else 0.0
                bv = _bv_raw if _bv_raw is not None else 0.0
                gv = _gv_raw if _gv_raw is not None else 0.0
                sv = _sv_raw if _sv_raw is not None else 0.0
                row = np.array(
                    [
                        build_features(
                            grid[i],
                            tv,
                            hv,
                            lag_short_v,
                            lag_long_v,
                            cv,
                            schedule_start_hour,
                            schedule_end_hour,
                            bv,
                            gv,
                            sv,
                        )
                    ],
                    dtype=np.float64,
                )
                return float(_knn_predict_batch(x_mean, x_std, x_tr_std, y_tr, row)[0])

            def _gbrt_predict_at(
                i: int, lag_short_v: float, lag_long_v: float
            ) -> float:
                # mypy issue #384: see the identical local-var-first note
                # on the training-row construction above -- narrowing a
                # repeated subscript expression doesn't work in mypy.
                _tv_raw = temp_vals[i]
                _hv_raw = humidity_vals[i]
                _cv_raw = curtailment_vals[i]
                _bv_raw = battery_vals[i]
                _gv_raw = grid_vals[i]
                _sv_raw = solar_vals[i]
                tv = _tv_raw if _tv_raw is not None else 22.0
                hv = _hv_raw if _hv_raw is not None else 50.0
                cv = _cv_raw if _cv_raw is not None else 0.0
                bv = _bv_raw if _bv_raw is not None else 0.0
                gv = _gv_raw if _gv_raw is not None else 0.0
                sv = _sv_raw if _sv_raw is not None else 0.0
                row = np.array(
                    [
                        build_features(
                            grid[i],
                            tv,
                            hv,
                            lag_short_v,
                            lag_long_v,
                            cv,
                            schedule_start_hour,
                            schedule_end_hour,
                            bv,
                            gv,
                            sv,
                        )
                    ],
                    dtype=np.float64,
                )
                row_std = (row - x_mean) / x_std
                return float(gbrt_val.predict(row_std)[0])

            def _naive_predict_at(
                i: int, _lag_short_v: float, lag_long_v: float
            ) -> float:
                week_ago_idx = i - week_steps
                week_val = load_vals[week_ago_idx] if week_ago_idx >= 0 else None
                if week_val is not None and not math.isfinite(week_val):
                    week_val = None
                return week_val if week_val is not None else lag_long_v

            for name, predict_at in (
                ("knn", _knn_predict_at),
                ("gbrt", _gbrt_predict_at),
                ("naive", _naive_predict_at),
            ):
                mae_val = _recursive_multistep_mae(
                    predict_at,
                    grid=grid,
                    load_vals=load_vals,
                    load_observed=load_observed,
                    origins=origins,
                    horizon_steps=RECURSIVE_VALIDATION_HORIZON_STEPS,
                    default_lag=default_lag_val,
                )
                if mae_val is not None:
                    recursive_mae[name] = mae_val

                # nimbus issue #937, diagnostic only -- see
                # RECURSIVE_VALIDATION_DIAGNOSTIC_HORIZON_STEPS. Runs
                # after the selection metric above and cannot influence
                # it: model_type is decided from `recursive_mae` alone,
                # a few lines below.
                for extra_steps in RECURSIVE_VALIDATION_DIAGNOSTIC_HORIZON_STEPS:
                    extra_origins = origins[
                        :RECURSIVE_VALIDATION_DIAGNOSTIC_MAX_ORIGINS
                    ]
                    if not extra_origins:
                        continue
                    extra_mae = _recursive_multistep_mae(
                        predict_at,
                        grid=grid,
                        load_vals=load_vals,
                        load_observed=load_observed,
                        origins=extra_origins,
                        horizon_steps=extra_steps,
                        default_lag=default_lag_val,
                    )
                    if extra_mae is not None:
                        recursive_mae_by_horizon.setdefault(str(extra_steps), {})[
                            name
                        ] = extra_mae

            # The selection horizon belongs in the same dict, so a reader
            # comparing rankings across horizons is comparing like with
            # like rather than one dict against a differently-shaped one.
            if recursive_mae:
                recursive_mae_by_horizon[str(RECURSIVE_VALIDATION_HORIZON_STEPS)] = (
                    dict(recursive_mae)
                )

        if len(recursive_mae) == len(candidate_mae):
            # mypy issue #384: dict.get (no default) types as
            # Callable[[K], V | None], which min()'s key= can't accept --
            # __getitem__ never returns None (KeyError instead), and is
            # always safe here since we're iterating the dict's own keys.
            model_type = min(recursive_mae, key=recursive_mae.__getitem__)
            # nimbus issue #937: also report what the FALLBACK criterion
            # would have chosen for this same load, and whether it agrees.
            #
            # Half the reference household's circuits cannot compute the
            # recursive metric at all and therefore select on one-step
            # error permanently (observation density, not warm-up -- see
            # the fallback branch below). Nothing said whether that
            # changes the answer, so the question had to be measured by
            # hand across the fleet. Measured 2026-09-18 on the nine
            # circuits carrying both metrics: the two criteria agree on
            # **seven**, and both disagreements are one-step preferring
            # `gbrt` where recursive prefers `knn` -- neither goes the
            # other way.
            #
            # That direction is not a coincidence and this package's own
            # docstring predicts it: k-NN's prediction is a weighted
            # average of observed `y_train` values, structurally bounded
            # by a convex combination, while GBRT is an unbounded
            # additive sum with no clipping. Recursive validation is the
            # only one of the two that feeds predictions back as inputs,
            # so it is the only one that can see the difference. One-step
            # selection therefore does not fail randomly -- it
            # systematically over-picks the model class most exposed to
            # recursive drift.
            #
            # Logged rather than published as an attribute deliberately:
            # this is evidence for a decision #937 has not taken, not a
            # signal anything consumes. A line per retrain per load is
            # also how the agreement RATE becomes observable over time,
            # which one hand-run query across one moment cannot be.
            one_step_choice = min(candidate_mae, key=candidate_mae.__getitem__)
            _LOGGER.info(
                "%sModel validation (recursive, %d origins x %d steps): "
                "knn_mae=%.4f gbrt_mae=%.4f naive_mae=%.4f -> using %s "
                "(one-step would have chosen %s -- %s)",
                _pre,
                len(origins),
                RECURSIVE_VALIDATION_HORIZON_STEPS,
                recursive_mae["knn"],
                recursive_mae["gbrt"],
                recursive_mae["naive"],
                model_type,
                one_step_choice,
                "agrees"
                if one_step_choice == model_type
                else "DIFFERS, so this load is one the fallback would get wrong",
            )
        else:
            model_type = min(candidate_mae, key=candidate_mae.__getitem__)
            # nimbus issue #937: this message used to say "Too few
            # origins" for BOTH ways the recursive metric can come back
            # empty, and only one of them is about origins.
            #
            # Measured on the reference household, 2026-09-18: nine of
            # eighteen circuits publish an empty `validation_recursive_
            # mae` and therefore select on one-step error. Several of
            # them carry 4,100-4,300 training points, so "too few
            # origins" sent a reader looking for more history -- which
            # cannot help, because the real gate is
            # `_recursive_multistep_mae()` finding no OBSERVED forward
            # point in any origin's window:
            #
            #     if (actual is not None and math.isfinite(actual)
            #             and i < len(load_observed) and load_observed[i]):
            #         errors.append(abs(pred - actual))
            #     ...
            #     if not errors:
            #         return None
            #
            # That is observation DENSITY, not history length, and on a
            # circuit whose sensor idles and reports on change it does
            # not improve with time -- the load selects on one-step error
            # permanently. Saying so is the difference between "wait" and
            # "this will never happen", which is the whole point of
            # naming a cause.
            if not origins:
                reason = (
                    "no validation origins (the validation region is too "
                    "short to fit a single recursive window)"
                )
            else:
                reason = (
                    f"{len(origins)} origin(s) available but no OBSERVED "
                    f"actual fell inside any {RECURSIVE_VALIDATION_HORIZON_STEPS}"
                    "-step forward window -- this load's sensor reports too "
                    "sparsely for recursive validation, which more history "
                    "will not change"
                )
            _LOGGER.info(
                "%sRecursive validation unavailable (%s) -- falling back to "
                "one-step selection -> using %s",
                _pre,
                reason,
                model_type,
            )

        # MASE: validation_mae scaled by the TRAINING set's own mean
        # absolute week-over-week difference -- turns a raw kW error into
        # a magnitude-independent ratio (MASE < 1.0 = model beats the
        # naive seasonal baseline; >= 1.0 = it doesn't), comparable across
        # loads of very different sizes in a way raw MAE never is. Scale
        # computed from TRAINING data only (never validation) since it's
        # meant to characterise the load's own inherent week-to-week
        # variability, not this particular validation split.
        mase_diffs: list[float] = []
        # mypy issue #384: ndarray.tolist()'s stub return type is a
        # recursive union covering every possible array rank, since numpy
        # can't know statically these are 1-D -- iterating the arrays
        # directly (same pattern already used for grid_idx_val above)
        # and casting each element explicitly avoids that ambiguity.
        for idx_raw, y_true_raw in zip(grid_idx_tr, y_tr, strict=True):
            y_true = float(y_true_raw)
            week_ago = int(idx_raw) - week_steps
            week_val = load_vals[week_ago] if week_ago >= 0 else None
            if week_val is not None:
                mase_diffs.append(abs(y_true - week_val))
        # Recorded regardless of whether the threshold below is met --
        # see TrainedModel.mase_scale_points's own docstring (nimbus
        # issue #113): an honest count, not just a pass/fail bit.
        mase_scale_points = len(mase_diffs)
        if len(mase_diffs) >= MIN_MASE_SCALE_POINTS:
            mase_scale = float(np.mean(mase_diffs))
            if mase_scale > 1e-9:
                validation_mase = {k: v / mase_scale for k, v in validation_mae.items()}
                _LOGGER.info(
                    "%sModel validation (MASE, scale=%.4f): knn=%.3f gbrt=%.3f "
                    "naive=%.3f",
                    _pre,
                    mase_scale,
                    validation_mase["knn"],
                    validation_mase["gbrt"],
                    validation_mase["naive"],
                )

        # Genuine model-derived quantile bounds -- only when GBRT actually
        # won (fitting quantile models for a model type that isn't even
        # deployed would be wasted work) and there's a real validation
        # set to early-stop against (fitting without it risks an
        # overfit, artificially-narrow band with no way to catch it here).
        # Deliberately trained on x_tr_std/y_tr only (the SAME split used
        # for model selection above), not x_all -- letting them see the
        # validation rows they're also early-stopping against would be
        # real leakage. This means these two models see slightly less
        # data than gbrt_final below (which legitimately retrains on
        # everything once the model TYPE is settled) -- an honest
        # trade-off for genuinely being able to use early stopping.
        if model_type == "gbrt":
            gbrt_lower_final = GBRT(
                n_estimators=GBRT_N_ESTIMATORS,
                max_depth=GBRT_MAX_DEPTH,
                learning_rate=GBRT_LEARNING_RATE,
                min_samples_leaf=GBRT_MIN_SAMPLES_LEAF,
                quantile=GBRT_QUANTILE_LOWER,
            )
            gbrt_lower_final.fit(
                x_tr_std,
                y_tr,
                x_val=x_val_std,
                y_val=y_val,
                early_stopping_rounds=GBRT_EARLY_STOPPING_ROUNDS,
            )
            gbrt_upper_final = GBRT(
                n_estimators=GBRT_N_ESTIMATORS,
                max_depth=GBRT_MAX_DEPTH,
                learning_rate=GBRT_LEARNING_RATE,
                min_samples_leaf=GBRT_MIN_SAMPLES_LEAF,
                quantile=GBRT_QUANTILE_UPPER,
            )
            gbrt_upper_final.fit(
                x_tr_std,
                y_tr,
                x_val=x_val_std,
                y_val=y_val,
                early_stopping_rounds=GBRT_EARLY_STOPPING_ROUNDS,
            )
    else:
        _LOGGER.info(
            "%sOnly %d validation points -- too few to compare models, "
            "defaulting to k-NN.",
            _pre,
            len(x_val),
        )

    # Refit the WINNING model type on everything (train + validation) --
    # the hold-out split above was for model selection only.
    x_mean_final = x_all.mean(axis=0)
    x_std_final = x_all.std(axis=0)
    x_std_final[x_std_final < 1e-9] = 1.0
    x_all_std = (x_all - x_mean_final) / x_std_final

    near_model_type = near_model_type_for(model_type, validation_mae)
    gbrt_final: GBRT | None = None
    if "gbrt" in (model_type, near_model_type):
        gbrt_final = GBRT(
            n_estimators=GBRT_N_ESTIMATORS,
            max_depth=GBRT_MAX_DEPTH,
            learning_rate=GBRT_LEARNING_RATE,
            min_samples_leaf=GBRT_MIN_SAMPLES_LEAF,
        )
        # No early stopping here, deliberately -- this refit trains on
        # x_all_std (train+val combined, once the model TYPE is already
        # settled), so there's no legitimate held-out set left to early-
        # stop against without leaking. Runs the full fixed
        # GBRT_N_ESTIMATORS, same as before this feature existed.
        gbrt_final.fit(x_all_std, y_all)

    # Real elapsed calendar span of the rows that actually survived
    # lag-availability filtering (grid_indices), not the full requested
    # [start, end) window -- see TrainedModel.training_span_days's own
    # docstring (nimbus issue #113).
    training_span_days = (
        (grid[grid_indices[-1]] - grid[grid_indices[0]]).total_seconds() / 86400.0
        if grid_indices
        else 0.0
    )

    _LOGGER.info("%sTrained %s model on %d points.", _pre, model_type, len(x_rows))
    run_threshold_kw, run_hours = learn_run_profile(load_vals, resample_minutes)
    return TrainedModel(
        model_type=model_type,
        x_mean=x_mean_final,
        x_std=x_std_final,
        x_train=x_all_std,
        y_train=y_all,
        gbrt=gbrt_final,
        trained_at=end,
        training_points=len(x_rows),
        validation_mae=validation_mae,
        validation_mase=validation_mase,
        validation_recursive_mae=recursive_mae,
        validation_recursive_mae_by_horizon=recursive_mae_by_horizon,
        mase_scale_points=mase_scale_points,
        resample_minutes=resample_minutes,
        training_span_days=round(training_span_days, 2),
        gbrt_lower=gbrt_lower_final,
        gbrt_upper=gbrt_upper_final,
        run_threshold_kw=run_threshold_kw,
        near_model_type=near_model_type,
        run_hours=run_hours,
        seasonal_lookup=seasonal_lookup,
    )


def calibration_half_width(residuals: list[float]) -> float | None:
    """The percentile-based half-width calibrated_band() derives from
    `residuals` alone (independent of any single point_value/lead_hours
    pair) -- exposed separately so a caller invoking calibrated_band()
    many times per cycle over the SAME residuals buffer (coordinator.py's
    per-horizon-point loop, ~385 points/tick, nimbus issue #366 finding 2)
    can compute this once and pass it back in via calibrated_band()'s
    `near_term_half_width` override, instead of paying np.percentile()'s
    cost again for every horizon point even though `residuals` never
    changes within a single cycle.

    Returns None when there isn't enough history yet -- calibrated_band()'s
    cold-start path doesn't use this value at all (it scales off
    point_value instead, which does vary per call).
    """
    if len(residuals) < MIN_RESIDUALS_FOR_CALIBRATION:
        return None
    return float(np.percentile(residuals, CONFORMAL_COVERAGE * 100))


def calibrated_band(
    residuals: list[float],
    point_value: float,
    lead_hours: float,
    *,
    near_term_half_width: float | None = None,
) -> float:
    """Half-width of the confidence band around `point_value` at
    `lead_hours` ahead, given a rolling buffer of real one-update-cycle-
    ahead absolute residuals (coordinator.py owns collecting/persisting
    these -- this function is a pure calculation, no I/O, no state).

    Always a nonnegative magnitude, never signed -- callers add/subtract
    this from point_value to get upper/lower, and a negative half-width
    would silently invert that pair for a negative point_value (see
    nimbus issue #352).

    `near_term_half_width`, if given, is used instead of recomputing
    np.percentile(residuals, ...) internally -- pass the result of
    calibration_half_width() above when calling this in a loop over many
    lead_hours/point_value pairs against the SAME residuals buffer.
    Ignored (recomputed as before) when residuals is too short for
    calibration at all, since the cold-start path never used it.
    """
    if len(residuals) < MIN_RESIDUALS_FOR_CALIBRATION:
        return max(abs(point_value) * COLD_START_BAND_FRACTION, COLD_START_BAND_MIN_KW)
    if near_term_half_width is None:
        near_term_half_width = float(np.percentile(residuals, CONFORMAL_COVERAGE * 100))
    return near_term_half_width * float(np.sqrt(1 + max(0.0, lead_hours)))


@dataclass
class PredictionResult:
    """Output of predict(). `model_lower`/`model_upper` are populated only
    when the underlying model produced genuine model-derived quantile
    bounds (GBRT with quantile sub-models fitted, ML path only -- never
    the deterministic path, which has no uncertainty to express at all).
    None (not a list of zeros) otherwise, so coordinator.py can tell
    "no quantile model available" apart from "a quantile model that
    happens to output a zero-width band" and fall back to
    calibrated_band()'s residual-based bands in the former case only --
    the two sources are never meant to be mixed within one load's single
    forecast.
    """

    values: list[float]
    model_lower: list[float] | None = None
    model_upper: list[float] | None = None


def _in_schedule(hour_frac: float, start: float, end: float) -> bool:
    """Same wrap-aware window test as ml/features.py's own in_schedule
    computation -- duplicated rather than imported to keep this module's
    only dependency on features.py at build_features() itself, and because
    this one deliberately takes an already-computed hour_frac rather than
    a datetime (predict()'s deterministic path below calls it once per
    timestamp in a tight loop with no need to re-derive hour_frac each
    time from scratch).
    """
    if start <= end:
        return start <= hour_frac < end
    return hour_frac >= start or hour_frac < end


def deterministic_values(
    timestamps: list[datetime],
    expected_load_kw: float,
    schedule_start_hour: float,
    schedule_end_hour: float,
) -> list[float]:
    """The deterministic mode's whole forecast: `expected_load_kw` inside
    the schedule window, 0.0 outside it, one value per timestamp.

    Needs no trained model. predict() returns exactly this when the mode
    applies, and the coordinator calls it directly when no model has
    trained yet (nimbus issue #1575), so the two paths cannot drift.
    """
    return [
        expected_load_kw
        if _in_schedule(
            ts.hour + ts.minute / 60.0, schedule_start_hour, schedule_end_hour
        )
        else 0.0
        for ts in timestamps
    ]


# nimbus #1703: how long a burst load must stay below its running threshold
# before the running hold treats it as switched off.
RUN_OFF_GRACE_MINUTES: int = 10

# nimbus #2129 (household, 28 Oct 2026: an AC forecast to run from 08:00 to
# midnight, when its runs last 3 to 8 hours: "not until 11pm... its not run
# that long in years"). A load that runs in bursts is held at its current draw
# for as long as its runs usually last, then its usual pattern takes over.
#: Fewer past runs than this, and a run is expected to last DEFAULT_RUN_HOURS.
MIN_RUNS_FOR_LENGTH: int = 3
DEFAULT_RUN_HOURS: float = 2.0
#: A run that has outlasted every past run is held this much longer, h.
RUN_OVERTIME_HOURS: float = 0.25
#: A load is bursty when its peak is at least this far above its usual level,
#: kW, and it runs no more than RUN_MAX_ON_FRACTION of the time.
RUN_MIN_SWING_KW: float = 0.2
RUN_MAX_ON_FRACTION: float = 0.5


def learn_run_profile(
    values: list[float | None], step_minutes: int
) -> tuple[float | None, tuple[float, ...]]:
    """(threshold kW, each past run's length in hours) for a load that runs in
    bursts, from its evenly spaced history; (None, ()) for any other load.

    The threshold is halfway between the load's usual level (its median) and
    its peak (99.5th percentile). A run is a stretch at or above it; a dip
    shorter than RUN_OFF_GRACE_MINUTES doesn't end one, and a gap in the
    history does."""
    finite = np.array([v for v in values if v is not None and math.isfinite(v)])
    if len(finite) < 96:
        return None, ()
    usual = float(np.median(finite))
    peak = float(np.percentile(finite, 99.5))
    if peak - usual < RUN_MIN_SWING_KW:
        return None, ()
    threshold = usual + (peak - usual) / 2
    if float(np.mean(finite >= threshold)) > RUN_MAX_ON_FRACTION:
        return None, ()
    grace = max(1, RUN_OFF_GRACE_MINUTES // step_minutes)
    runs: list[float] = []
    length = below = 0
    for v in [*values, None]:
        on = v is not None and math.isfinite(v) and v >= threshold
        if on:
            length += 1 + below
            below = 0
        elif length and v is not None and math.isfinite(v) and below + 1 < grace:
            below += 1
        else:
            if length:
                runs.append(length * step_minutes / 60.0)
            length = below = 0
    return round(threshold, 4), tuple(sorted(runs))


def expected_run_hours(run_hours: tuple[float, ...], age_hours: float) -> float:
    """How long a run already `age_hours` old lasts in all: the median of the
    past runs that lasted longer, else RUN_OVERTIME_HOURS past its age. With
    fewer than MIN_RUNS_FOR_LENGTH past runs, DEFAULT_RUN_HOURS."""
    if len(run_hours) < MIN_RUNS_FOR_LENGTH:
        return max(DEFAULT_RUN_HOURS, age_hours + RUN_OVERTIME_HOURS)
    longer = [h for h in run_hours if h > age_hours]
    if not longer:
        return age_hours + RUN_OVERTIME_HOURS
    return float(np.median(longer))


def run_started_at(
    readings: list[tuple[datetime, float]],
    threshold_kw: float,
    now: datetime | None = None,
) -> datetime | None:
    """When the run going on now started, from raw readings: the first
    reading of the trailing stretch at or above `threshold_kw` (a dip shorter
    than RUN_OFF_GRACE_MINUTES doesn't break it). None when not running.

    Home Assistant keeps only changes, so a steady load has no reading since it
    started or stopped: how long it has been off runs from the reading that
    said so until `now` (the last reading when not given)."""
    ordered = sorted(readings, key=lambda p: _dst_safe_key(p[0]))
    above = [p for p in ordered if p[1] >= threshold_kw]
    if not above:
        return None
    grace = timedelta(minutes=RUN_OFF_GRACE_MINUTES)
    last_on = _dst_safe_key(above[-1][0])
    off_since = next((t for t, _v in ordered if _dst_safe_key(t) > last_on), None)
    if ordered[-1][1] < threshold_kw and off_since is not None:
        until = _dst_safe_key(now if now is not None else ordered[-1][0])
        if until - _dst_safe_key(off_since) >= grace:
            return None
    start = above[-1][0]
    for t, v in reversed(ordered):
        if v >= threshold_kw:
            if _dst_safe_key(t) <= _dst_safe_key(start):
                start = t
        elif _dst_safe_key(start) - _dst_safe_key(t) >= grace:
            break
    return start


def predict(
    trained: TrainedModel,
    timestamps: list[datetime],
    temps: list[float],
    humidities: list[float],
    recent_load_values: list[tuple[datetime, float]],
    resample_minutes: int,
    curtailments: list[float] | None = None,
    schedule_start_hour: float | None = None,
    schedule_end_hour: float | None = None,
    expected_load_kw: float | None = None,
    batteries_kw: list[float] | None = None,
    grids_kw: list[float] | None = None,
    solars_kw: list[float] | None = None,
    allow_negative: bool = False,
    seasonal_anchor: bool = False,
    running_threshold_kw: float | None = None,
    run_hold_hours: float = 1.0,
    learned_when_off: bool = False,
    run_started: datetime | None = None,
    burst_stopped: bool = False,
    now: datetime | None = None,
) -> PredictionResult:
    """Predict load at each of `timestamps` (must be ascending, evenly
    spaced by `resample_minutes`), given matching `temps`/`humidities`/
    `curtailments`/`batteries_kw`/`grids_kw`/`solars_kw` (each one value
    per timestamp, already aligned by the caller; any may be omitted
    entirely for a load with that sensor unconfigured, in which case it's
    treated as 0.0 throughout). `curtailments` should come from the
    curtailment source's own forward *forecast* where available (some
    curtailment sources plan ahead) rather than a held-flat current value
    -- genuinely more informative when a real forecast exists.
    `batteries_kw`/`grids_kw`/`solars_kw` are REAL MEASURED values only
    (2026-08-15) -- these three have no forward-looking source of their
    own at all (unlike curtailment, which sometimes does), so the caller
    holds the current real reading flat across the whole horizon; see
    this repo's own CLAUDE.md PRIME DIRECTIVE for why this can never be
    an optimizer's own plan/forecast instead.

    `allow_negative` (2026-08-15, real bug found live): every point
    predicted by the ML path was being clamped to >= 0.0, correct for a
    load (physically can never draw negative power) but WRONG for a
    signed power-signal target like Battery (negative = charging) or
    Grid (negative = export) -- confirmed live: the real battery was
    charging at -29.9kW while Nimbus's own "right now" forecast showed
    exactly 0.0, because the model's own (correctly negative) raw
    prediction was being silently zeroed by this clamp on every single
    step. Defaults to False (unchanged behaviour for loads) -- callers
    forecasting a genuinely signed target must pass True.

    Deterministic override (2026-08-15): when `expected_load_kw` is given
    ALONGSIDE both schedule bounds, this load is in the user's explicit
    "I know exactly when this runs and exactly how much it draws" mode --
    skip the ML model entirely and return `expected_load_kw` inside the
    window, 0.0 outside it, for every timestamp. This is not a smarter
    guess; it's the literal rule the user configured. Confirmed live this
    matters for real loads with genuinely consistent rated power but
    inconsistent real-world on/off timing (manual top-ups, etc.) -- the ML
    path was averaging across that timing noise and blurring a true ~3.7kW
    load's forecast down to ~2kW, which no amount of model tuning fixes
    since the averaging is the correct behaviour for the ML path, just not
    the desired one for a load the user can fully characterise up front.

    Recursive multi-step forecast (ML path only): the first few steps can
    use REAL recent history (`recent_load_values`) for their lag features;
    once the horizon extends past that real history, each step's own
    just-made prediction becomes the lag input for later steps -- standard
    practice for lag-feature time-series forecasting, and the only option,
    since no real future data exists yet to use instead. This is also why
    this function predicts one step at a time rather than a single
    vectorized batch, unlike the old lag-free k-NN predict().

    A light exponential-smoothing pass (DAMPING_ALPHA) is applied to the
    raw ML output sequence before returning (deterministic path has no
    such pass -- there's nothing to smooth, it's already exact), so
    consecutive 15-minute steps don't jump unrealistically -- pure
    post-processing, doesn't feed back into the model itself. Model-
    derived quantile bounds (`PredictionResult.model_lower`/`model_upper`,
    2026-08-15), when available, are computed in RAW (pre-smoothing)
    space per step, then re-centered around the SMOOTHED point value
    (`smoothed[i] +/- raw_half_width[i]`) -- keeps the point curve's own
    smoothness while preserving the band's real, model-learned shape
    (typically widening with horizon) rather than smoothing the bounds
    independently and risking them drifting out of sync with the point
    estimate they're supposed to surround.
    """
    if (
        expected_load_kw is not None
        and schedule_start_hour is not None
        and schedule_end_hour is not None
    ):
        return PredictionResult(
            values=deterministic_values(
                timestamps, expected_load_kw, schedule_start_hour, schedule_end_hour
            )
        )

    # nimbus #1703 (household, 11 Oct 2026): the household's own YAML rule
    # for a washer, an oven, a cooktop, an AC or the EV charger. At or above
    # the threshold, forecast the current draw for the hold, then nothing;
    # below it, nothing at all. Re-evaluated every refresh (2 minutes, from
    # the raw readings), so a run that keeps going keeps extending and a
    # switch-off clears the held hour within one refresh. The household's
    # words: "scheduled for an hour... check if they switched off and then
    # reprogram them to nil". A load with no threshold keeps its learned
    # forecast; the threshold is the choice of this rule over the model.
    #
    # A dip below the threshold counts as switched off only once it has
    # lasted RUN_OFF_GRACE_MINUTES: an AC compressor cycling around the
    # threshold stays held rather than flicking between an hour and nil on
    # every refresh. The hold runs from the latest reading at or above it.
    def _learned_usual_runs(start: int) -> PredictionResult:
        """nimbus #1703 (household, 11 Oct 2026, for the ACs): the learned
        forecast from `start` on, its lags taken from the load's usual
        weekday/time pattern rather than chained from a held run or a zero,
        so runs it usually makes (a hot afternoon) are still forecast."""

        def tail(series: list[float] | None) -> list[float] | None:
            return None if series is None else series[start:]

        return predict(
            trained,
            timestamps[start:],
            temps[start:],
            humidities[start:],
            recent_load_values,
            resample_minutes,
            tail(curtailments),
            schedule_start_hour,
            schedule_end_hour,
            expected_load_kw,
            tail(batteries_kw),
            tail(grids_kw),
            tail(solars_kw),
            allow_negative,
            True,
        )

    if running_threshold_kw is not None and timestamps:
        ordered = sorted(recent_load_values, key=lambda p: _dst_safe_key(p[0]))
        above = [p for p in ordered if p[1] >= running_threshold_kw]
        if above and ordered:
            last_above = above[-1]
            below_for = _dst_safe_key(ordered[-1][0]) - _dst_safe_key(last_above[0])
            still_running = ordered[-1][1] >= running_threshold_kw or below_for < (
                timedelta(minutes=RUN_OFF_GRACE_MINUTES)
            )
            if still_running:
                hold_end = _dst_safe_key(
                    last_above[0] + timedelta(hours=run_hold_hours)
                )
                n_hold = sum(1 for t in timestamps if _dst_safe_key(t) < hold_end)
                held = [float(last_above[1])] * n_hold
                if not learned_when_off or n_hold == len(timestamps):
                    return PredictionResult(
                        values=held + [0.0] * (len(timestamps) - n_hold)
                    )
                rest = _learned_usual_runs(n_hold)
                return PredictionResult(values=held + rest.values)
        if not learned_when_off:
            return PredictionResult(values=[0.0] * len(timestamps))
        return _learned_usual_runs(0)

    # nimbus #2129: with no threshold set, a load that runs in bursts and is
    # running now (`run_started`, found by the caller from its raw readings)
    # keeps its learned forecast for as long as its runs usually last
    # (expected_run_hours), then its usual pattern takes over. Chained step
    # by step to the end instead, "it was just running" fed itself until
    # midnight. Only the run's end changes: inside it the learned forecast,
    # with its time-of-day and temperature features, stands -- so a load on
    # a fixed daily schedule, which the bursty rule also admits (Mark
    # Purcell's review), keeps its schedule-aware forecast for the run and
    # its usual pattern after.
    # nimbus #2137: the same load, off now. Chained from its recent readings,
    # a run that has just ended still looked like it was going: the
    # household's AC, off at 13:46, was forecast to run until 17:00. Its
    # usual pattern takes over at once instead.
    if burst_stopped and timestamps and not allow_negative:
        return _learned_usual_runs(0)
    threshold = trained.run_threshold_kw
    if (
        threshold is not None
        and run_started is not None
        and not allow_negative
        and timestamps
        and recent_load_values
    ):
        ordered = sorted(recent_load_values, key=lambda p: _dst_safe_key(p[0]))
        above = [p for p in ordered if p[1] >= threshold]
        if above:
            # To now, not to the last reading: a steady load's last one is the
            # moment it started, and it always looked as if it just had.
            until = _dst_safe_key(now if now is not None else ordered[-1][0])
            age = until - _dst_safe_key(run_started)
            total = expected_run_hours(
                trained.run_hours, max(0.0, age.total_seconds() / 3600.0)
            )
            hold_end = _dst_safe_key(run_started) + timedelta(hours=total)
            n_hold = sum(1 for t in timestamps if _dst_safe_key(t) < hold_end)
            if n_hold < len(timestamps):
                during = (
                    predict(
                        trained,
                        timestamps[:n_hold],
                        temps[:n_hold],
                        humidities[:n_hold],
                        recent_load_values,
                        resample_minutes,
                        None if curtailments is None else curtailments[:n_hold],
                        schedule_start_hour,
                        schedule_end_hour,
                        expected_load_kw,
                        None if batteries_kw is None else batteries_kw[:n_hold],
                        None if grids_kw is None else grids_kw[:n_hold],
                        None if solars_kw is None else solars_kw[:n_hold],
                        allow_negative,
                        seasonal_anchor,
                    ).values
                    if n_hold
                    else []
                )
                after = _learned_usual_runs(n_hold).values
                return PredictionResult(values=list(during) + list(after))

    step = timedelta(minutes=resample_minutes)
    # Rolling buffer of (timestamp, value), seeded from real history, that
    # we append our own predictions onto as we go -- this IS the lag
    # source for every step.
    buffer = sorted(recent_load_values, key=lambda p: _dst_safe_key(p[0]))
    # nimbus issue #368: kept UTC-normalized throughout, not the raw
    # local datetimes -- bisect_right() and the cutoff comparison below
    # both need this for the same DST-fold-blindness reason
    # _dst_safe_key() itself documents. The loop further down appends
    # each step's own prediction onto both this and buffer_vals as it
    # goes, so the buffer keeps growing with the same UTC keying.
    buffer_times_utc = [_dst_safe_key(p[0]) for p in buffer]
    buffer_vals = [p[1] for p in buffer]
    default_lag = float(np.mean(trained.y_train)) if len(trained.y_train) else 0.0
    # Boundary past which lag_at() would otherwise be forced to use a
    # SELF-GENERATED prediction rather than a real observed value --
    # captured BEFORE the loop below starts appending its own predictions
    # onto buffer_times_utc/buffer_vals. None (no real recent data at
    # all) means every lookup is beyond the cutoff. See TrainedModel.
    # seasonal_lookup's own docstring for why this matters.
    real_data_cutoff_utc = buffer_times_utc[-1] if buffer_times_utc else None

    # nimbus issue #390 (Mark Purcell), Forecaster-side half: a real
    # transient (his own case, a 43kW EV-charging spike) that legitimately
    # dominates the first few real-data-informed lag lookups can then get
    # PERPETUATED indefinitely once recursion crosses real_data_cutoff_utc
    # and starts feeding purely its own prior predictions back in as lag
    # input -- confirmed live: the load forecast rose to track the real
    # spike (13.9 -> 33.3 -> 39.3kW, correct so far) and then HELD at
    # ~39-40kW for 26 minutes straight instead of ever reverting, because
    # nothing in the self-referential buffer_vals feedback loop pulls a
    # runaway value back toward what this signal has ever actually done.
    # This is the same class of exposure-bias bug already fixed once
    # (CLAUDE.md bug #3, seasonal_lookup anchoring) -- but that fix only
    # covers seasonal-anchored subentries (Power Signals, plus one
    # hardcoded whole-house sensor name), leaving every plain per-circuit
    # Load subentry (Mark's own `sensor.nimbus_sigen_plant_total_load_
    # power_forecast` among them) fully exposed to unbounded recursive
    # drift with no seasonal fallback at all.
    #
    # Fix: clamp a lag lookup to this signal's own real observed range
    # (+/- a 20% margin) -- the EXACT SAME bound coordinator.py's own
    # confidence-band clamp already uses (bug #5, 2026-08-15) -- but ONLY
    # once the lookup target is past real_data_cutoff_utc, i.e. only for
    # values this recursion generated itself. A genuine real reading
    # (even a genuine extreme like a real 43kW spike) is never touched --
    # the model should still legitimately track a real spike for as long
    # as real data actually informs it; the bug is purely in what happens
    # once nothing but the model's own prior guess is left to lean on.
    if len(trained.y_train):
        _lag_y_min = float(np.min(trained.y_train))
        _lag_y_max = float(np.max(trained.y_train))
        _lag_margin = (
            (_lag_y_max - _lag_y_min) * 0.2
            if _lag_y_max > _lag_y_min + 1e-9
            else max(abs(_lag_y_max), 1.0) * 0.2
        )
        _lag_clamp_floor = _lag_y_min - _lag_margin
        _lag_clamp_ceiling = _lag_y_max + _lag_margin
    else:
        _lag_clamp_floor = None
        _lag_clamp_ceiling = None

    def lag_at(target: datetime) -> float:
        target_utc = _dst_safe_key(target)
        if seasonal_anchor and (
            real_data_cutoff_utc is None or target_utc > real_data_cutoff_utc
        ):
            # getattr(..., {}) not trained.seasonal_lookup directly --
            # plain @dataclass pickling restores an OLD persisted
            # TrainedModel's __dict__ verbatim, skipping __init__ and its
            # default_factory=dict entirely, so a .pkl saved under the
            # PREVIOUS code (before this field existed) unpickles with no
            # seasonal_lookup attribute at all. Caught before shipping,
            # not live -- would otherwise raise a real AttributeError on
            # the very first predict() call after this deploys, for
            # every load AND every signal (not just Battery), until each
            # one's next scheduled retrain replaces the stale pickle.
            target_bucket = (target.minute // 15) * 15
            seasonal_v = getattr(trained, "seasonal_lookup", {}).get(
                (target.weekday(), target.hour, target_bucket)
            )
            if seasonal_v is not None:
                return seasonal_v
            # No (weekday, hour) match for this particular bucket (e.g. a
            # training window that happened to never cover it) -- fall
            # through to the self-generated buffer below rather than
            # silently using the flat default_lag, which would be a
            # worse approximation than "whatever the chain currently
            # believes" for a single missing bucket.
        idx = bisect_right(buffer_times_utc, target_utc) - 1
        v = buffer_vals[idx] if idx >= 0 else default_lag
        # nimbus issue #390: only clamp a lookup that's necessarily
        # self-generated (past real_data_cutoff_utc) -- see this
        # function's own clamp-bound comment above for the full
        # reasoning. A real observed value is never touched.
        if (
            _lag_clamp_floor is not None
            and _lag_clamp_ceiling is not None
            and (real_data_cutoff_utc is None or target_utc > real_data_cutoff_utc)
        ):
            v = min(max(v, _lag_clamp_floor), _lag_clamp_ceiling)
        return v

    def seasonal_at(ts: datetime) -> float | None:
        """Same table, but keyed at TS ITSELF -- not lag-shifted like
        lag_at() above. Used only for SEASONAL_BLEND_WEIGHT blending
        (see that constant's own docstring for the full story): a
        step's LAG INPUT legitimately needs to look at an earlier
        point (that's what "lag" means), but this is asking a
        different question -- "what does history say THIS exact point
        itself should look like" -- to damp the model's own coarse
        tree-output artifact for seasonal-anchored steps.
        """
        mb = (ts.minute // 15) * 15
        return getattr(trained, "seasonal_lookup", {}).get((ts.weekday(), ts.hour, mb))

    curtailment_list = (
        curtailments if curtailments is not None else [0.0] * len(timestamps)
    )
    battery_list = batteries_kw if batteries_kw is not None else [0.0] * len(timestamps)
    grid_list = grids_kw if grids_kw is not None else [0.0] * len(timestamps)
    solar_list = solars_kw if solars_kw is not None else [0.0] * len(timestamps)
    has_quantile_models = (
        trained.gbrt_lower is not None and trained.gbrt_upper is not None
    )

    raw_preds: list[float] = []
    raw_half_widths: list[float] = []
    # gbrt_lower/gbrt_upper predictions don't feed the recursive lag chain
    # (unlike the main model's own `pred`, which future steps' lag_at()
    # calls depend on) -- collected here and batched into ONE predict()
    # call after the loop instead of one call per step (nimbus issue #366
    # finding 2: ~1.6s/cycle in the executor from 385 steps x 2 quantile
    # models). GBRT.predict() is already vectorized across rows with no
    # cross-row state, so batching is bit-identical to the old per-step
    # calls, just without ~770 redundant Python/numpy call overheads.
    x_rows_std: list[np.ndarray] = []
    # See the DAMPING_ALPHA-skip comment below, right before this list is
    # used -- tracked per-step here (not recomputed there) so it reflects
    # EXACTLY the same condition lag_at() itself used for this step's
    # lag_long lookup, not a second, independently-derived guess.
    seasonal_anchored: list[bool] = []
    for ts, temp, humidity, curtailment, battery_kw, grid_kw, solar_kw in zip(
        timestamps,
        temps,
        humidities,
        curtailment_list,
        battery_list,
        grid_list,
        solar_list,
        strict=True,
    ):
        lag_short_t = _dst_safe_add(ts, -LAG_SHORT_STEPS * step)
        lag_long_t = _dst_safe_add(ts, -LAG_LONG_STEPS * step)
        lag_short_v = lag_at(lag_short_t)
        lag_long_v = lag_at(lag_long_t)
        # A deployed "naive" model (nimbus issue #110) IS the seasonal
        # average, for every step -- always treated as seasonal-anchored
        # regardless of the caller's own seasonal_anchor flag, since
        # there's no ML momentum-based output here for damping to
        # legitimately smooth.
        is_naive_model = trained.model_type == "naive"
        seasonal_anchored.append(
            is_naive_model
            or (
                seasonal_anchor
                and (
                    real_data_cutoff_utc is None
                    or _dst_safe_key(lag_long_t) > real_data_cutoff_utc
                )
            )
        )

        x_row = np.array(
            [
                build_features(
                    ts,
                    temp,
                    humidity,
                    lag_short_v,
                    lag_long_v,
                    curtailment,
                    schedule_start_hour,
                    schedule_end_hour,
                    battery_kw,
                    grid_kw,
                    solar_kw,
                )
            ],
            dtype=np.float64,
        )
        x_row_std = (x_row - trained.x_mean) / trained.x_std

        # #23: while this step's lags are still real readings (not this
        # forecast's own output), the one-step winner predicts it.
        step_model = trained.model_type
        if trained.near_model_type is not None and (
            real_data_cutoff_utc is not None
            and _dst_safe_key(lag_long_t) <= real_data_cutoff_utc
        ):
            step_model = trained.near_model_type
        if is_naive_model:
            # The deployed model IS the seasonal baseline -- use it
            # directly rather than running the (unused) ML path at all.
            # Falls back to the lag chain on a bucket with no seasonal
            # history yet, same "honest best-available reference"
            # philosophy as the validation-time naive baseline above.
            seasonal_v = seasonal_at(ts)
            pred = seasonal_v if seasonal_v is not None else lag_long_v
        elif step_model == "gbrt" and (_gbrt := trained.gbrt) is not None:
            # mypy issue #384: narrowing `trained.gbrt is not None` doesn't
            # carry through to a later `trained.gbrt.predict(...)` access --
            # the walrus binds a local mypy CAN narrow.
            pred = float(_gbrt.predict(x_row_std)[0])
        else:
            pred = float(
                _knn_predict_batch(
                    trained.x_mean,
                    trained.x_std,
                    trained.x_train,
                    trained.y_train,
                    x_row,
                )[0]
            )

        # Seasonal blend (see SEASONAL_BLEND_WEIGHT's own docstring for
        # the full story) -- only for steps already seasonal-anchored,
        # only when a real entry exists for THIS exact timestamp (a
        # missing bucket, same as lag_at()'s own handling, means trust
        # the raw model prediction rather than silently skip blending
        # with nothing). Skipped for a naive model -- pred is already
        # seasonal_at(ts) itself there, so blending it with itself would
        # be a pure no-op at best.
        if seasonal_anchored[-1] and not is_naive_model:
            seasonal_v = seasonal_at(ts)
            if seasonal_v is not None:
                pred = (
                    SEASONAL_BLEND_WEIGHT * pred
                    + (1 - SEASONAL_BLEND_WEIGHT) * seasonal_v
                )

        if not allow_negative:
            pred = max(0.0, pred)

        if has_quantile_models:
            x_rows_std.append(x_row_std[0])

        raw_preds.append(pred)
        buffer_times_utc.append(_dst_safe_key(ts))
        buffer_vals.append(pred)

    if (
        has_quantile_models
        and x_rows_std
        and (_gbrt_lower := trained.gbrt_lower) is not None
        and (_gbrt_upper := trained.gbrt_upper) is not None
    ):
        # mypy issue #384: has_quantile_models (a plain bool computed
        # earlier from the same None-checks) doesn't carry narrowing
        # information forward to trained.gbrt_lower/gbrt_upper here --
        # re-narrowing via the walrus operator is what mypy can track.
        x_all_std = np.vstack(x_rows_std)
        lower_raw_arr = _gbrt_lower.predict(x_all_std)
        upper_raw_arr = _gbrt_upper.predict(x_all_std)
        # A quantile GBRT has no ordering constraint between separately
        # fit lower/upper models -- clamp to a real non-negative band
        # around the point estimate rather than trust the raw pair.
        raw_half_widths = [
            float(hw) for hw in np.maximum(0.0, upper_raw_arr - lower_raw_arr) / 2.0
        ]

    smoothed: list[float] = []
    prev = raw_preds[0] if raw_preds else 0.0
    for p, anchored in zip(raw_preds, seasonal_anchored, strict=True):
        # Skip damping entirely (alpha=1.0, trust the raw prediction as-
        # is) once a step is "seasonal_anchored" -- both its lag inputs
        # already come from TrainedModel.seasonal_lookup's pre-averaged
        # per-hour table, not noisy step-to-step momentum. Confirmed
        # live 2026-08-15, directly against real data: this household's
        # own P2P-sell-to-self-consume automation cuts battery discharge
        # from ~13kW to ~1-2kW in under a minute at exactly 00:00:00
        # every night (a real, deliberate, near-instant step, not
        # gradual decay) -- but DAMPING_ALPHA's exponential smoothing,
        # applied uniformly across the whole 96h sequence, was blurring
        # that genuine step into a fake ~45-minute ramp (00:00 -> 8.83,
        # 00:15 -> 3.28, 00:30 -> 2.11, 00:45 -> 1.70 instead of an
        # immediate drop). Damping still applies normally for the first
        # ~hour of any forecast (LAG_LONG_STEPS grid steps), where
        # consecutive raw predictions genuinely are closely correlated
        # (real recent momentum) and smoothing out step-to-step model
        # jitter is the whole point -- this is scoped narrowly to the
        # region where that reasoning no longer holds.
        alpha = 1.0 if anchored else DAMPING_ALPHA
        prev = alpha * p + (1 - alpha) * prev
        smoothed.append(prev)

    if not has_quantile_models:
        return PredictionResult(values=smoothed)

    if allow_negative:
        model_lower = [v - hw for v, hw in zip(smoothed, raw_half_widths, strict=True)]
    else:
        model_lower = [
            max(0.0, v - hw) for v, hw in zip(smoothed, raw_half_widths, strict=True)
        ]
    model_upper = [v + hw for v, hw in zip(smoothed, raw_half_widths, strict=True)]
    return PredictionResult(
        values=smoothed, model_lower=model_lower, model_upper=model_upper
    )
