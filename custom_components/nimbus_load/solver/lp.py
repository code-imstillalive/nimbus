"""A small, general-purpose linear program solver -- a thin builder layer
over `highspy` (HiGHS), the same real compiled LP/MIP solver the sibling
HAEO integration already uses via `from highspy import Highs` (see the
sibling repo's own haeo_repo/custom_components/haeo/core/model/network.py).

## Why this changed (2026-08-18)

This module used to be a genuine from-scratch two-phase revised-simplex-
on-a-dense-tableau implementation, deliberately avoiding highspy/scipy/
PuLP on the assumption (written into this docstring at the time) that no
compiled LP library had "confirmed wheel availability... inside the HA
container it deploys into." That assumption was correct about the
CONTAINER (HA's own custom_component runtime, which really doesn't have
a C compiler) -- but this solver was never actually running there.
`nimbus_solver_forecast_writer.py` is a plain HOST cron script (see its
own module docstring), a completely different Python environment from
HA's container, with its own separate `pip`.

Once the real Nimbus Solver horizon grew to a genuine ~365-period,
several-thousand-variable problem (2026-08-16's 96h tiered grid), the
from-scratch dense simplex became a real, live bottleneck (10-11 minute
solves against a live NUC, confirmed via this project's own repeated
production log evidence) even after a hybrid Dantzig/Bland pivot rule
fix resolved its earlier non-convergence crash the same day. Directly
testing `highspy` against the REAL host environment (not assumed,
confirmed live: `sudo apt install python3-pip && pip install
--break-system-packages highspy` installed a real matching manylinux
wheel for this project's own NUC hosts, cp312-x86_64, and solved a
synthetic problem at the real production scale -- ~4000 variables,
~1500 constraints -- in ~0.03s) showed the original constraint never
actually applied to this specific script at all.

This module keeps the exact same public API (`LPProblem`, `LPResult`,
`add_variable`/`set_cost`/`add_ub_constraint`/`add_eq_constraint`/
`solve`/`value_of`/`values_of`) that network.py and every existing test
already depend on -- only the INTERNAL solve mechanism changed, from a
from-scratch simplex to a thin highspy translation layer. No caller
needed to change, and none of the existing tests needed to change either
(they only ever exercised this public API, never the old simplex
internals directly).

Problem form accepted (the "natural" LP form -- callers never build
standard-form arrays themselves):

    minimize    c^T x
    subject to  A_ub x <= b_ub      (any number of rows, may be empty)
                A_eq x  = b_eq      (any number of rows, may be empty)
                lb <= x <= ub       (per-variable, -inf/+inf allowed)

Free variables (lb=-inf) are passed straight through to highspy as a
genuinely unbounded-below column (`-highspy.kHighsInf`) -- HiGHS
supports this natively, so the manual positive/negative variable-
splitting technique the old from-scratch solver needed is no longer
necessary at all; this is a real simplification, not just a swap.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, NoReturn

import highspy
import numpy as np
from numpy.typing import NDArray

_LOGGER = logging.getLogger(__name__)

# nimbus issue #696, Stage 1: a real primary/secondary objective
# architecture, ported from the sibling HAEO integration's own
# `custom_components/haeo/core/model/network.py` (`LexOptions` /
# `BlendedOptions` / `CalibratedOptions`, fetched and read in full via
# `gh api repos/purcell-lab/haeo/contents/...` before writing this --
# not reconstructed from a summary). Motivation: this project has grown
# FOUR independent hand-tuned epsilon tie-break mechanisms (network.py's
# proximal_weight, smoothness_weight, battery_charge_earliness_budget_kw,
# adequacy_earliness_budget_kw), each summed directly into the one real
# cost objective and each individually verified "far enough below real
# tariff granularity" -- but nothing structurally guarantees that stays
# true as more get added, or that they never compose badly in some
# untested combination. HAEO's answer: every cost contribution declares
# itself PRIMARY (a real economic cost) or SECONDARY (a tie-break
# preference among primary-optimal solutions), and the solve mode
# decides how secondary influences the answer:
#
# - `LexOptions`: genuine three-phase lexicographic optimization.
#   Phase 1 minimizes primary alone. Phase 2 minimizes secondary with
#   primary HARD-constrained (`<=` its own phase-1 optimal value) --
#   secondary can never make primary worse, not even by an epsilon.
#   Phase 3 re-minimizes primary with a tiny relative epsilon slack on
#   secondary, purely to recover clean duals/reduced costs at (or
#   negligibly close to) the phase-2 point without perturbing it.
# - `BlendedOptions`: a plain single-solve weighted sum, `primary +
#   blend_weight * secondary` -- the exact architecture this project's
#   own existing tie-break mechanisms already use today, just now named
#   and made an explicit, opt-in solve mode rather than baked silently
#   into every `set_cost()` call.
# - `CalibratedOptions`: HAEO's own default. Runs phases 1+2 once (the
#   real lex optimum), then binary-searches log10 space for the LARGEST
#   blend weight whose single-solve primary cost still stays within
#   `calibration_tolerance` of that true optimum, steps back one log10
#   decade for safety margin, then does one final blended solve at that
#   weight. A searched-safe magnitude, not a hand-picked one -- the
#   real answer to "how do N independent epsilons compose safely" this
#   project's own tie-break mechanisms have so far solved by manual
#   verification alone.
#
# `LPProblem.solve(options=None)` (the default) is BYTE-IDENTICAL to
# this module's own pre-#696 behavior -- a single blended solve using
# only `_cost` (secondary is never even read). No existing caller or
# test needed to change for this stage; migrating network.py's own
# four mechanisms onto `set_secondary_cost()` is deliberately a
# SEPARATE, later PR (#696's own Stage 2), with its own dedicated
# devhub verification, once this architecture is proven correct here
# in isolation first.
#
# Deliberate scope cut vs. HAEO: no `SimplexTuning`/HiGHS solver-option
# dataclasses ported -- `_solve_highs()` already sets its own solver
# options (time_limit, output_flag) directly, unrelated to the
# primary/secondary architecture itself. Also deliberately NOT ported:
# HAEO's cross-call `_calibrated_weight` caching on a persistent
# `Network` object -- Nimbus's own `LPProblem` is built fresh every
# solve (no persistent object across solve cycles), so `CalibratedOptions`
# here re-runs the full lex+calibration search on EVERY call rather than
# reusing a cached weight. A future optimization (network.py threading a
# previous solve's calibrated weight through, mirroring how it already
# threads a previous PLAN through for proximal regularization) is
# possible but out of scope for this stage -- tracked in #696 if real
# solve-latency measurements ever call for it.
_CAL_LOG_LO: float = -12.0
_CAL_LOG_HI: float = -1.0
_CAL_MAX_STEPS: int = 40
_CAL_CONVERGENCE: float = 0.01
_CAL_MARGIN: float = 1.0


@dataclass(frozen=True)
class LexOptions:
    """Three-phase lexicographic optimization. See this module's own
    top-of-file comment for the full phase-by-phase description."""

    mode: Literal["lex"] = "lex"


@dataclass(frozen=True)
class BlendedOptions:
    """Single-solve weighted sum: primary + blend_weight * secondary.
    The exact architecture this project's own pre-#696 tie-break
    mechanisms already used, now an explicit opt-in mode."""

    mode: Literal["blended"] = "blended"
    blend_weight: float = 1e-3


@dataclass(frozen=True)
class CalibratedOptions:
    """Two-phase lex once, then a calibrated blended fast path -- see
    this module's own top-of-file comment for the full mechanism.
    `calibration_tolerance` is the max RELATIVE degradation of the
    primary objective the calibrated weight is allowed to risk,
    relative to the true lex-optimal primary value."""

    mode: Literal["calibrated"] = "calibrated"
    calibration_tolerance: float = 1e-4


SolveOptions = LexOptions | BlendedOptions | CalibratedOptions

# nimbus issue #356: bounds a genuinely stuck solve (see _solve_highs's own
# comment at its call site for the full reasoning) -- not a performance
# tuning knob, a safety backstop.
DEFAULT_TIME_LIMIT_SECONDS: float = 60.0

# #2552 (17 Nov 2026): a main-plan MIP that has run this long and is
# within this relative gap of proven best stops and keeps its plan. Saved
# slow main solves (Mark Purcell's install, the test box) had the plan at the
# root node in about a second, then spent up to 60 s proving the last 0.0123%
# (about 6 cents of $509) without improving it. Measured on the test box's
# saved model: stopped at 10.8 s (HiGHS 1.15.1) and 11.4 s (1.16.0) with the
# identical objective. A solve that finishes before the stall time never
# meets the rule, so it can't change one.
MAIN_PLAN_STALL_SECONDS: float = 10.0
MAIN_PLAN_STALL_MIP_GAP: float = 2e-4

# nimbus issue #773: per-CALL timing for every HiGHS solve invocation.
#
# Added after three separate hypotheses for this issue's "Time limit
# reached" failures were each measured and refuted -- a large fleet
# pushing the lex phase infeasible, wall-clock contention between
# concurrent solves, and the offer-curve ranging walk. What survived all
# three is the shape of the thing: on a real install, a whole solve cycle
# takes 0.6s and the entire offer-curve sweep takes 47ms, while roughly
# once a minute a single HiGHS call runs past DEFAULT_TIME_LIMIT_SECONDS.
# Same code, same problem shape, three orders of magnitude apart.
#
# That bimodality cannot be diagnosed from outside the process, and this
# module's own docstring sets the expectation it violates: "every real
# solve this project has ever measured completes in well under a second
# even at full production scale (~4000 variables, ~1500 constraints)".
# So the next step is a measurement, not a fourth theory.
#
# `simplex_iterations` is the field that actually discriminates: a stalled
# call with a huge iteration count is degeneracy/cycling (HiGHS pivoting
# forever without improving), while a stalled call with a small one is
# stuck somewhere that is not the simplex loop at all -- presolve, a MIP
# branch-and-bound tree, or numerical trouble. Those two answers point at
# completely different fixes, and nothing currently logged can tell them
# apart.
#
# 5s is deliberately far below the 60s limit: the point is to catch a call
# that is going wrong while it is still only somewhat wrong, and to
# confirm that the other calls in the same cycle are NOT slow. On a
# healthy install this never fires.
_SLOW_LP_CALL_SECONDS: float = 5.0

# nimbus issue #773: the level split, added once the diagnostic above had
# actually answered its question.
#
# The 5s line found the answer in a day -- but on a real install it then
# fires roughly once a MINUTE at WARNING, for a condition understood at the
# time as an expensive root LP relaxation (mip_node_count=1, mip_gap=0.0,
# so branch-and-bound not involved at all). A permanent warning for a known,
# non-actionable condition is exactly the log noise v0.94.297 had to clean up
# for this project's own #757 diag lines, and leaving it would repeat that.
#
# CORRECTED 2026-09-16, and the rest of this reasoning survives it: that
# root-only description holds for `phase1_primary`, NOT for
# `phase2_secondary`. 16 consecutive cycles on a real install measured
# phase2_secondary at mip_node_count 9-60 and 80k-155k simplex
# iterations -- branch-and-bound is genuinely searching there, and the
# condition is neither root-only nor non-actionable. The level split is
# still right (a once-a-minute WARNING for a condition nobody can act on
# is still noise); what changed is that "nobody can act on it" was a
# claim about the wrong phase.
#
# So: still measured and still logged at every crossing of the 5s line, but
# at DEBUG. WARNING is reserved for a call that is genuinely heading for
# trouble -- one that did NOT reach optimal, or one past this second
# threshold, which is half the per-call limit and therefore the point where
# the next slightly-harder instance starts timing out for real.
_ALARMING_LP_CALL_SECONDS: float = DEFAULT_TIME_LIMIT_SECONDS / 2

# nimbus issue #773 (Mark Purcell's own proposed next step, 2026-09-17):
# dump the REAL failing instance instead of building more synthetic ones.
#
# The reasoning is what makes this worth doing rather than another
# hypothesis. Two independent synthetic reproduction attempts have now
# failed to produce the shape that matters -- the second topped out at a
# 3.1x slowdown and INVERTED at the largest size, against production's
# measured 21-60x -- and a third would be the same method again. HiGHS
# can hand over the actual model it choked on, at which point "what makes
# the root relaxation go fractional" is answerable by reading one real
# instance rather than by guessing at a generator.
#
# Gated on exactly the #945 two-tier condition that already decides
# WARNING vs DEBUG (slow past the alarming threshold, or non-optimal), so
# a healthy install never writes a byte.
#
# Named per phase and overwritten rather than timestamped: an MPS file
# for a 12k-variable model is megabytes, and an intermittent fault that
# fires for hours would otherwise quietly fill a household's disk. There
# are ~4 distinct phases, so the on-disk cost is bounded by construction
# rather than by a counter someone has to trust. Each phase is written at
# most once per process anyway -- the first capture of a given failure is
# the one worth having, and later ones are the same shape.
_LP_DUMP_DIR_ENV = "NIMBUS_LP_DUMP_DIR"
_LP_DUMPED_PHASES: set[str] = set()


# nimbus issue #1797: the two-stage stochastic joint solve (shadow, or a
# drive cycle that falls back to the deterministic plan on failure) is
# allowed to time out. Its failure is reported once, as a WARNING with a
# `fallback_reason`, by its caller -- so on that solve this module's own
# #773/#1179 diagnostics stay quiet: the slow/failed-call lines drop to
# DEBUG, no model is dumped (which would also use up the once-per-process
# dump slot the LIVE solve's own failures need), and a lex/calibration
# failure does not start the module-wide cooldown that would skip the live
# solve's calibration. Thread-local because the native runtime solves on
# executor threads; set only by LPProblem.solve() for a problem whose
# `quiet_diagnostics` is True.
_QUIET = threading.local()


def _diagnostics_quiet() -> bool:
    return bool(getattr(_QUIET, "on", False))


def _dump_failing_model(h: Any, label: str, *, issue: str = "773") -> str | None:
    """Write the model HiGHS is currently holding to an MPS file, once
    per label per process. Returns the path written, or None.

    Returns None rather than raising on ANY failure, including a missing
    `writeModel` on an older highspy. This is a diagnostic on a path
    that is already going badly; it must never be the reason a solve
    cycle dies, which is the same discipline #363 established after a
    bare `except: pass` hid a real bug for days -- except that here the
    swallowed failure is reported at DEBUG rather than silently, so
    "the dump did not happen" is itself discoverable.

    `issue` names the issue the capture belongs to and goes in the
    FILENAME (nimbus issue #1179). Defaults to "773", so every existing
    call site keeps writing byte-identical paths. It exists because the
    filename is the only label that survives to whoever finds the file:
    a #1179 terminal-solve capture written as `nimbus_773_*.mps` would be
    attached to the wrong issue by an operator doing exactly what the log
    line told them.
    """
    if _diagnostics_quiet():
        return None
    if label in _LP_DUMPED_PHASES:
        return None
    try:
        import os
        import re
        import tempfile

        base = os.environ.get(_LP_DUMP_DIR_ENV) or tempfile.gettempdir()
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            # A configured folder that cannot be created (read-only config,
            # a path from another host) must not lose the capture.
            base = tempfile.gettempdir()
        # The label carries a phase name that reaches this from a
        # caller-supplied string; keep it to a filename-safe subset
        # rather than trusting it to be one.
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", label)[:60]
        safe_issue = re.sub(r"[^A-Za-z0-9]", "", issue)[:12]
        path = os.path.join(base, f"nimbus_{safe_issue}_{safe}.mps")
        h.writeModel(path)
    except Exception as e:  # noqa: BLE001 -- see docstring
        _LOGGER.debug("Nimbus #773: could not dump the failing model (%s)", e)
        return None
    # nimbus issue #1074 (Mark Purcell, IV&V since #1058): marked AFTER
    # the write succeeds, never before.
    #
    # This used to sit above the `try`, so a transient failure -- a
    # momentarily read-only /tmp, a backup holding a lock, a
    # tmpfiles-cleanup race -- left the label recorded anyway. Every
    # later occurrence of that same phase then returned at the first
    # line without attempting `writeModel()` again, for the rest of the
    # process. #773 is an intermittent fault that can recur for hours
    # between restarts, so one unlucky moment during the FIRST
    # occurrence permanently defeated the diagnostic for all of them --
    # the exact opposite of "capture the next live occurrence".
    #
    # Worth recording why the original test missed it: it asserted that
    # a write failure returns None, which was true, and never that a
    # RETRY was still possible. The defect was one line above the thing
    # being tested.
    _LP_DUMPED_PHASES.add(label)
    return path


def _dump_location_note() -> str:
    """Whether a dump just written will still be there later, as a
    sentence for the log line (nimbus issue #773).

    **Why this is worth a function.** Both call sites used to end with
    "Set NIMBUS_LP_DUMP_DIR to choose where these land" -- which frames a
    persistent location as a *preference*. It is not. Unset, the dump
    goes to `tempfile.gettempdir()`, and on a container deployment that
    is cleared on restart.

    Observed 2026-09-18: the first real capture this apparatus ever
    produced -- the instance two synthetic reproductions could not match,
    and the reason the whole diagnostic was built -- was written to a
    temp path on an install that restarts several times an evening
    during normal release verification. Nothing in the message said it
    was perishable, so the default outcome is: capture the artefact,
    announce it, lose it, and repeat on the next occurrence.

    That is the same shape as #944 -- the code did the right thing and
    said so only in a way nobody would act on in time.
    """
    # Local import, matching _dump_failing_model() directly above: this
    # module keeps `os`/`tempfile` off the import surface because neither
    # is needed on the solve path, only on this diagnostic one.
    import os

    if os.environ.get(_LP_DUMP_DIR_ENV):
        return (
            "It persists across restarts. In Home Assistant it is in the "
            "nimbus_diagnostics folder inside the config folder: download it "
            "with the File editor, Studio Code Server or Samba add-on."
        )
    return (
        "This is a TEMPORARY directory: it will not survive a restart or a "
        "tmpfiles sweep, so copy the file out NOW if you want it. Set "
        f"{_LP_DUMP_DIR_ENV} to a persistent path so the next capture is not "
        "lost the same way."
    )


def dump_location_note() -> str:
    """Public alias for `_dump_location_note()` (nimbus issue #1179).

    `solver_writer.py` reports a #1179 capture from its own warning path and
    needs this sentence there. Reaching across modules for the private name
    would make a future rename in here a silent cross-module break, and the
    sentence itself is part of the diagnostic's contract with whoever reads
    the log -- not an implementation detail.
    """
    return _dump_location_note()


# nimbus issue #1179: the HiGHS `getInfo()` fields worth carrying off a
# failed terminal solve, in the order a reader wants them.
#
# Deliberately the SAME set `_run_phase()` already logs for an
# intermediate-phase failure (see its own `_LOGGER.error` call), so the two
# failure routes are directly comparable instead of each reporting its own
# ad-hoc selection. `simplex_iteration_count` is first because it is the
# one that discriminates -- see `LPResult.highs_info`'s own docstring.
_HIGHS_INFO_FIELDS: tuple[str, ...] = (
    "simplex_iteration_count",
    "mip_node_count",
    "mip_gap",
    "mip_dual_bound",
    "primal_solution_status",
    "dual_solution_status",
    "basis_validity",
    "num_primal_infeasibilities",
    "max_primal_infeasibility",
    "num_dual_infeasibilities",
    "max_dual_infeasibility",
    "objective_function_value",
)


def _highs_info_snapshot(h: Any) -> dict[str, float]:
    """Every `_HIGHS_INFO_FIELDS` entry HiGHS actually exposes, as floats.

    Returns `{}` rather than raising on any failure, and skips an
    individual field that this highspy build does not have -- same
    discipline as `_dump_failing_model()` above, for the same reason: this
    runs on a path that is already going badly and must never be the
    reason a solve cycle dies. A field that is missing is simply absent
    from the dict, which is honest; a zero would read as a measurement.
    """
    try:
        info = h.getInfo()
    except Exception as e:  # noqa: BLE001 -- see docstring
        _LOGGER.debug("Nimbus #1179: could not read HiGHS getInfo() (%s)", e)
        return {}
    snapshot: dict[str, float] = {}
    for name in _HIGHS_INFO_FIELDS:
        try:
            value = getattr(info, name)
        except Exception:  # noqa: BLE001, S112 -- absent on this build
            continue
        if value is None:
            continue
        try:
            snapshot[name] = float(value)
        except (TypeError, ValueError):
            continue
    return snapshot


def format_highs_info(info: dict[str, float]) -> str:
    """`highs_info` as one `k=v k=v` fragment for a single log line.

    Integral values print without a trailing `.0` -- `simplex_iterations=0`
    is the reading #1179 needs to be unmissable, and `0.0` invites being
    read as a float that happened to round.

    Returns a literal `"unavailable"` for an empty dict, never an empty
    string: a log line that silently loses its tail cannot be told apart
    from one whose tail was empty, which is the same "a check that cannot
    fail is indistinguishable from a check that works" trap #757 records.
    """
    if not info:
        return "unavailable"

    def _one(name: str, value: float) -> str:
        short = name.replace("simplex_iteration_count", "simplex_iterations")
        # `math.isfinite` first, and it is not defensive padding: HiGHS
        # returns `mip_gap = inf` on a pure LP, and `int(float("inf"))`
        # raises OverflowError. Caught by running the real solver against a
        # forced time limit rather than by reading this code -- the first
        # draft of this function crashed on the very first real snapshot it
        # was handed, on a formatter whose entire job is to run on a path
        # that is already failing.
        if math.isfinite(value) and value == int(value) and abs(value) < 1e15:
            return f"{short}={int(value)}"
        return f"{short}={value:.6g}"

    parts = [_one(n, info[n]) for n in _HIGHS_INFO_FIELDS if n in info]
    # Anything the caller added that this module does not know about still
    # gets printed -- dropping it silently would make the formatter the
    # reason a future field is invisible.
    parts += [_one(n, info[n]) for n in sorted(set(info) - set(_HIGHS_INFO_FIELDS))]
    return " ".join(parts)


# nimbus issue #773: a per-solve breakdown across EVERY lex phase, not
# just the ones slow enough to cross the 5s line on their own.
#
# Measured on a real install, 16 consecutive cycles: `phase2_secondary`
# took 30.1-56.8s every single cycle against a 60s per-call limit, with
# 80k-155k simplex iterations across 9-60 branch-and-bound nodes. Over
# the same window `phase1_primary` never crossed the 5s threshold at all.
#
# That asymmetry is the whole lead, and the logging could not show it:
# phase 1 solves the SAME model without the tie constraint, so it is the
# natural control for what the tie constraint and the secondary
# objective cost -- and being fast, it never logged. Only the expensive
# phase was visible, which makes it look like a property of the model
# rather than of one phase.
#
# So every phase is now recorded, and one summary line is emitted per
# solve WHEN some phase crossed the slow line. A healthy install stays
# silent exactly as before; a slow one gets the comparison instead of a
# single number with nothing to compare it against.
#
# Thread-local rather than a module global: solves run on HA's executor
# threads, and a summary must describe one solve rather than whatever
# else happened to overlap it.
_PHASE_LOG = threading.local()


def _phase_record(entry: tuple[str, float, object, object, object, object]) -> None:
    """Append one phase's measurements to this thread's current solve, if
    a solve is collecting. Never raises: a diagnostic must not be the
    reason a solve cycle dies."""
    try:
        log = getattr(_PHASE_LOG, "entries", None)
        if log is not None:
            log.append(entry)
    except Exception:  # noqa: BLE001, S110 - diagnostics never fail a solve
        pass


#: Phase 2 stopped on its own budget (PHASE2_SECONDARY_BUDGET_SECONDS): an
#: expected outcome, so neither the slow-call diagnostic nor the per-solve
#: breakdown treats it as alarming, and no model is dumped for it.
_BUDGET_SPENT = "Budget spent"
#: The main plan's #2552 stall rule stopped it holding a feasible plan within
#: the rule's gap: the rule doing its job, not a slow-call alarm (#2566).
_STALL_ACCEPTED = "Stall accepted"
_NOT_ALARMING_STATUSES = frozenset({"Optimal", _BUDGET_SPENT, _STALL_ACCEPTED})


def _stopped_within_gap(h: Any, limit: float) -> bool:
    """True when `h` was interrupted holding a feasible incumbent whose
    mip_gap is within `limit`: the #2552 stall rule's own stop."""
    if h.getModelStatus() != highspy.HighsModelStatus.kInterrupt:
        return False
    info = h.getInfo()
    feasible = int(info.primal_solution_status) == int(
        highspy.SolutionStatus.kSolutionStatusFeasible
    )
    return feasible and float(info.mip_gap) <= limit


def _status_label(
    h: Any, *, budgeted: bool, stall_accept_gap: float | None = None
) -> str:
    status = h.getModelStatus()
    if budgeted and status == highspy.HighsModelStatus.kTimeLimit:
        return _BUDGET_SPENT
    if stall_accept_gap is not None and _stopped_within_gap(h, stall_accept_gap):
        return _STALL_ACCEPTED
    return str(h.modelStatusToString(status))


@contextlib.contextmanager
def _phase_breakdown():
    """Collect every timed phase of one solve and emit a single summary.

    Deliberately reports the whole sequence rather than only the slow
    member: "phase2_secondary took 46s" is a number, while
    "phase1_primary 0.6s / phase2_secondary 46.0s on the same model" is
    a finding.
    """
    previous = getattr(_PHASE_LOG, "entries", None)
    _PHASE_LOG.entries = []
    try:
        yield
    finally:
        try:
            entries = _PHASE_LOG.entries
            _PHASE_LOG.entries = previous
            if entries and any(e[1] >= _SLOW_LP_CALL_SECONDS for e in entries):
                alarming = any(
                    e[1] >= _ALARMING_LP_CALL_SECONDS
                    or (e[5] is not None and e[5] not in _NOT_ALARMING_STATUSES)
                    for e in entries
                )
                rendered = " | ".join(
                    f"{label}: {elapsed:.1f}s iters={iters} nodes={nodes} "
                    f"gap={gap} status={status}"
                    for label, elapsed, iters, nodes, gap, status in entries
                )
                log = _LOGGER.warning if alarming else _LOGGER.debug
                log(
                    "Nimbus #773 phase breakdown (%d phases, %.1fs total) -- %s",
                    len(entries),
                    sum(e[1] for e in entries),
                    rendered,
                )
        except Exception:  # noqa: BLE001, S110 - diagnostics never fail a solve
            pass


@contextlib.contextmanager
def _timed_lp_call(
    h: Any,
    label: str,
    *,
    n_vars: int | None = None,
    n_binary: int | None = None,
    budgeted: bool = False,
    stall_accept_gap: float | None = None,
):
    """Time one HiGHS solve invocation, logging at WARNING when it exceeds
    `_SLOW_LP_CALL_SECONDS`. See that constant's own comment for why this
    exists and what the logged fields are for.

    Wraps the call in `try/finally` so a call that raises is still timed
    and still reported -- a solve that blows up after 55 seconds is at
    least as interesting as one that returns slowly, and the exception
    itself carries no timing.

    Deliberately never raises on its own. Reading HiGHS's own info struct
    is best-effort: if that read fails, the elapsed time and the label are
    still worth having, and a diagnostic must never be the reason a real
    solve cycle dies (same posture as every other defensive read in this
    project).
    """
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - started
        # nimbus issue #773: read the info struct for EVERY call, not
        # only the slow ones. The fast phases are the control -- see
        # _phase_breakdown() -- and they are exactly the ones the old
        # threshold gate discarded. getInfo() is a cheap struct read.
        iterations: object = None
        status: object = None
        nodes: object = None
        gap: object = None
        try:
            _info = h.getInfo()
            iterations = int(_info.simplex_iteration_count)
            nodes = _info.mip_node_count
            gap = _info.mip_gap
            status = _status_label(
                h, budgeted=budgeted, stall_accept_gap=stall_accept_gap
            )
        except Exception:  # noqa: BLE001, S110 - diagnostics never fail a solve
            pass
        _phase_record((label, elapsed, iterations, nodes, gap, status))
        if elapsed >= _SLOW_LP_CALL_SECONDS:
            try:
                info = h.getInfo()
                # Re-read rather than reusing the values above purely so
                # this branch keeps working unchanged if the read above
                # ever fails for a reason this one would not.
                iterations = int(info.simplex_iteration_count)
                # nimbus issue #773: these two separate the only two
                # explanations left for a call that runs 100x longer than
                # the same model shape does in a synthetic fixture. A large
                # mip_node_count means branch-and-bound is exploring a huge
                # search tree (a formulation/bound problem). A node count of
                # 0 or 1 means the solver never got past the ROOT -- the LP
                # relaxation itself is what is slow, and no amount of
                # tightening the integer side would help. mip_gap says
                # whether it was close to proving optimality or nowhere
                # near. Both are already read by _ensure_optimal_value()
                # for its own failure line; they were simply never on the
                # slow-call line, which is the one that actually fires.
                nodes = info.mip_node_count
                gap = info.mip_gap
                status = _status_label(
                    h, budgeted=budgeted, stall_accept_gap=stall_accept_gap
                )
            except Exception:  # noqa: BLE001, S110 -- a diagnostic must
                # never be the reason a solve cycle dies, and the elapsed
                # time plus the label are worth logging without it.
                pass
            # A successful, merely-slow call is information, not an alarm;
            # a non-optimal one always is, regardless of how long it took.
            alarming = elapsed >= _ALARMING_LP_CALL_SECONDS or (
                status is not None and status not in _NOT_ALARMING_STATUSES
            )
            log = (
                _LOGGER.warning
                if alarming and not _diagnostics_quiet()
                else _LOGGER.debug
            )
            log(
                "Nimbus #773 diag: HiGHS call %r took %.1fs "
                "(threshold %.0fs, per-call limit %.0fs) -- "
                "simplex_iterations=%s, mip_node_count=%s, mip_gap=%s, "
                "status=%s, n_vars=%s, n_binary=%s",
                label,
                elapsed,
                _SLOW_LP_CALL_SECONDS,
                DEFAULT_TIME_LIMIT_SECONDS,
                iterations,
                nodes,
                gap,
                status,
                n_vars,
                n_binary,
            )
            # nimbus issue #773: the `phase2_secondary` timeout is the
            # case Mark Purcell named specifically -- 30.1-56.8s every
            # cycle against a 60s limit, where a synthetic model of the
            # same shape runs in under a second. Dumping it here is what
            # turns "what makes the root relaxation go fractional" from
            # a hypothesis-and-test loop into something answerable by
            # reading the constraint structure directly.
            #
            # Gated on `alarming`, the same two-tier condition that
            # already decides WARNING vs DEBUG above, so a merely-slow
            # but healthy call writes nothing.
            if alarming and not _diagnostics_quiet():
                dump_path = _dump_failing_model(h, f"slow_{label}")
                if dump_path is not None:
                    _LOGGER.warning(
                        "Nimbus #773: wrote the slow model to %s -- this is "
                        "the real instance two synthetic reproductions "
                        "could not match. Attach it to nimbus issue #773. %s",
                        dump_path,
                        _dump_location_note(),
                    )


# nimbus issue #490: below this, a ranging interval is treated as
# genuinely zero-width (a real tie in the optimal basis, HAEO #465's own
# "saturated" concept) rather than a tiny nonzero float HiGHS's own
# numerics happened to report -- same tolerance #465 itself uses.
_RANGING_DEGENERATE_TOL = 1e-9


@dataclass(frozen=True)
class RangingRecord:
    """One HiGHS ranging entry (nimbus issue #490) -- the absolute
    bound/RHS/cost value at which the current optimal basis stops being
    optimal (`value`), the objective value AT that point (`objective`),
    and which variable would enter/leave the basis there (`in_var`/
    `out_var`, `None` for HiGHS's own -1 "no variable" sentinel -- see
    `_var_name_or_none()`)."""

    value: float
    objective: float
    in_var: str | None
    out_var: str | None


@dataclass(frozen=True)
class SweepRangingStep:
    """One step of `LPResult.sweep_cost_with_ranging()` (nimbus issue
    #676) -- `value` is the swept variable's own resulting value at this
    step's cost coefficient, same meaning as one entry of plain
    `sweep_cost()`'s own return list. `cost_dn`/`cost_up` are that SAME
    variable's own real HiGHS cost-ranging AT this exact re-solved basis
    -- the genuine, exact interval (not a sampled bracket) the swept cost
    coefficient could move through in either direction before `value`
    itself would change. Both `None` when ranging came back invalid at
    this specific step (HiGHS reports a real tie/degenerate basis, or
    ranging itself failed) -- represented honestly rather than papered
    over, same convention `LPResult.bound_headroom()` already uses for
    the same situation.

    Values here are in the LP's own raw internal cost-coefficient units
    (whatever `sweep_cost_with_ranging()`'s own `costs` argument was
    expressed in) -- this module has no notion of $/kWh vs. period-scaled
    $ vs. any other domain unit, same as every other ranging field on
    this class. A caller translating this into a real price (e.g.
    network.py's offer curve, dividing by that period's own `hours[t]`
    the same way nimbus issue #662 already established for the plain
    per-period dual) is responsible for that conversion itself.
    """

    value: float
    cost_dn: RangingRecord | None
    cost_up: RangingRecord | None
    # nimbus issue #1990: the whole re-solved point, when the caller asked
    # for it (`sweep_costs_with_ranging(..., with_solution=True)`), so it can
    # tell whether the point is one a real plan would publish.
    x: NDArray[np.float64] | None = None
    # ... and its objective, a lower bound on any one-way plan at this point.
    objective: float | None = None


@dataclass(frozen=True)
class Headroom:
    """Real room to move, in each direction, before the optimal basis
    changes (nimbus issue #490) -- `down`/`up` are always >= 0.0.
    `degenerate=True` when either side was clamped up from a genuinely
    zero-width (< 1e-9) interval: the current solution sits at a real
    tie in the LP, so that side's own headroom is honestly "none right
    now", not a rounding artifact. HAEO #465 silently treats this same
    condition as "saturated" and falls back to a different number;
    Nimbus reports it explicitly instead, exactly as nimbus issue
    #489's own research doc calls for."""

    down: float
    up: float
    degenerate: bool


def _headroom_from(down_raw: float, up_raw: float) -> Headroom:
    degenerate = down_raw < _RANGING_DEGENERATE_TOL or up_raw < _RANGING_DEGENERATE_TOL
    down = 0.0 if down_raw < _RANGING_DEGENERATE_TOL else down_raw
    up = 0.0 if up_raw < _RANGING_DEGENERATE_TOL else up_raw
    return Headroom(down=down, up=up, degenerate=degenerate)


@dataclass(frozen=True)
class LPResult:
    """Outcome of solve(). `status` is one of "optimal", "infeasible",
    "unbounded", or "error" -- never an exception for a genuinely
    infeasible/unbounded problem, since both are real, expected outcomes a
    caller (network.py) needs to handle explicitly, not treat as a crash.
    `x`/`objective` are only meaningful when status == "optimal".

    nimbus issue #356 (Mark Purcell): "error" (2026-09-04) is a distinct
    outcome from "infeasible" -- HiGHS can report several genuine
    SOLVER-level failures (hit the time limit, hit an iteration/solution
    limit, an internal model/solve error, or a plain "unknown" status) that
    are NOT the same thing as a model that was actually proven infeasible.
    Before this fix, every one of those was silently collapsed into
    `status="infeasible"`, misleading every downstream consumer (and any
    operator reading a log) into thinking the model itself has no feasible
    dispatch, when the real problem is that the SOLVER gave up/timed out
    on a model that may well have a feasible answer. Confirmed safe to add
    as a genuinely new value (not just a naming change): every existing
    consumer of `.status`/`Plan.status` in this repo (network.py,
    stochastic.py, solver_writer.py) only ever checks `== "optimal"` or
    `!= "optimal"`, never `== "infeasible"` specifically -- so introducing
    "error" changes no existing control-flow branch, it only adds
    diagnostic precision for whichever branch already runs for "not
    optimal". `raw_status` carries HiGHS's own status name (e.g.
    "kTimeLimit") whenever status is "error", so a caller/log line can name
    the real cause instead of sending an operator hunting for a modeling
    bug that doesn't exist.

    `duals` (2026-08-18): one entry per named constraint ROW, keyed by
    whatever `name=` was passed to add_ub_constraint()/add_eq_constraint()
    (or an auto-generated `ub_{i}`/`eq_{i}` fallback for unnamed rows --
    every row always gets an entry, naming is purely for readability, never
    required for coverage). The dual value is the marginal change in the
    objective per unit of RHS relaxation -- e.g. a per-period power-balance
    row's dual is literally that period's real-time shadow price of energy.

    `reduced_costs`: one entry per VARIABLE, keyed by variable name. Only
    meaningful (nonzero) when that variable is sitting AT one of its own
    bounds in the optimal solution -- this is the direct answer to "is this
    specific cap actually binding right now" for anything modeled as a
    variable bound rather than a separate constraint row (e.g. a grid
    export limit or a battery max-power cap set via add_variable(ub=...)
    rather than an explicit row).

    Both are empty dicts (never None) on a non-optimal result, matching
    this class's own existing "x/objective only meaningful when optimal"
    convention -- an empty dict is a safe, iterable default a caller can
    treat uniformly instead of needing an extra None-check.
    """

    status: str
    x: NDArray[np.float64] | None = None
    objective: float | None = None
    iterations: int = 0
    duals: dict[str, float] = field(default_factory=dict)
    reduced_costs: dict[str, float] = field(default_factory=dict)
    raw_status: str | None = None

    # nimbus issue #1179: did THIS solve's calibration fall back to the
    # minimum blend weight (1e-12)?
    #
    # The 2026-09-20 episode on the reference household produced 153
    # failed solve cycles in 2.7h, 44 "no blend weight preserves primary
    # cost" warnings, and 37 of those 44 shared a timestamp-SECOND with a
    # failure -- correlated only by the clock, because nothing tied the
    # two log lines to the same cycle. That is exactly what the issue
    # named as the thing that would settle it: whether the FAILING solves
    # are the ones that took the fallback.
    #
    # False (not None) when calibration ran and found a usable weight;
    # False when no calibration ran at all (options=None/BlendedOptions
    # never call `_calibrate_blend_weight()`), because "did not take the
    # fallback" is the honest answer in both cases and a caller only ever
    # asks this to explain a failure. Purely diagnostic -- nothing branches
    # on it, and the solve is byte-identical either way.
    calibration_min_weight_fallback: bool = False

    # nimbus issue #1179, second half: WHY the fallback was taken, because the
    # two possible reasons point in OPPOSITE causal directions and the bool
    # above cannot tell them apart.
    #
    #   "probe_not_optimal"  -- the bracket probes came back non-optimal, so the
    #                           model was already failing before any weight was
    #                           chosen. The blend collapse is then a SYMPTOM,
    #                           not a cause, and this warning and the solve
    #                           failure are two views of one event.
    #   "cost_not_preserved" -- both probes solved fine, but no weight in the
    #                           bracket held the primary cost within tolerance.
    #                           A genuine calibration verdict, and the only
    #                           branch in which #1179's original hypothesis --
    #                           that handing HiGHS 1e-12 is itself what breaks
    #                           the solve -- is even available.
    #
    # None when no fallback was taken (including when no calibration ran),
    # mirroring the bool's own "did not take it" posture. Purely diagnostic;
    # nothing branches on it and the solve is byte-identical either way.
    calibration_fallback_reason: str | None = None

    # nimbus issue #1179. The blend weight the final blended solve actually
    # ran at. `_calibrate_blend_weight()` has always returned this as its
    # first element and the caller discarded it, so the one number that
    # separates "this failing cycle was handed 1e-12" from "this failing
    # cycle ran at a healthy weight" never reached the result.
    #
    # #1179's own "What would settle it": 44 blend warnings and 153 solve
    # failures, correlated ONLY by sharing a timestamp-second (37 of 44).
    # A weight carried on the result turns that inference into a read.
    #
    # None when no calibration ran -- the same posture as the two fields
    # above. Purely diagnostic; nothing branches on it and the solve is
    # byte-identical either way. Deliberately NOT a change to the tolerance
    # or the minimum weight, which #1179 explicitly rules out until the
    # mechanism is established.
    calibration_weight_used: float | None = None

    # nimbus issue #1179: HiGHS's own `getInfo()` numbers, captured at the
    # moment the terminal solve came back non-optimal-and-not-an-answer
    # (`status == "error"`). Empty dict on every other status, including
    # "optimal" -- there is nothing to diagnose on a solve that worked, and
    # a dict populated only when it means something cannot be misread as
    # "looked, found nothing".
    #
    # **Why this exists, stated as a gap rather than a theory.** #1179's
    # signature is a 0.1s failure against a 1.16s healthy solve, and the
    # question that decides it is whether HiGHS rejected the model
    # immediately or worked and gave up. This module's own comment above
    # `_SLOW_LP_CALL_SECONDS` already names the field that answers it:
    # "`simplex_iterations` is the field that actually discriminates: a
    # stalled call with a huge iteration count is degeneracy/cycling ...
    # while a stalled call with a small one is stuck somewhere that is not
    # the simplex loop at all -- presolve, a MIP branch-and-bound tree, or
    # numerical trouble." `_solve_with_options()`'s own docstring records
    # having seen exactly that first signature on an INTERMEDIATE phase:
    # "an instant presolve rejection with zero simplex iterations".
    #
    # `_run_phase()` logs all of this for an intermediate phase. The
    # terminal path -- the one #1179's failures actually take, and the only
    # one whose failure skips the publish entirely (#757) -- logged none of
    # it, so the 2026-09-20 episode produced 153 failures and not one
    # iteration count. Diagnostic only; nothing branches on it.
    highs_info: dict[str, float] = field(default_factory=dict)

    # nimbus issue #1179: where the failing model was written as MPS, or
    # None if it was not written (not an error path, an older highspy with
    # no `writeModel`, an unwritable dump dir, or this label already
    # captured once in this process -- `_dump_failing_model()` is
    # once-per-label by design).
    #
    # #773 already dumps the real instance on an intermediate-phase
    # failure, for the reason its own comment gives: two synthetic
    # reproductions failed to match production's shape, so the next step is
    # reading the actual model. #1179 has the same problem and had no such
    # capture -- the offending inputs of all 153 failures are gone.
    failing_model_path: str | None = None

    # nimbus issue #490 (Signals 1/7 of #489): HiGHS ranging, opt-in via
    # LPProblem.solve(ranging=True) -- see this module's own docstring on
    # `solve()` for the full mechanism. `ranging_valid` is None when
    # ranging wasn't requested at all (the caller never asked, so there's
    # nothing to say either way -- distinct from HAVING asked and HiGHS
    # saying no), False when HiGHS itself reports `valid=False` (a
    # genuinely non-optimal status, or ranging requested on a MIP whose
    # pinned-relax pass didn't reach kOptimal), True otherwise. Every
    # ranging dict below is empty (never populated with zeros/garbage)
    # whenever ranging_valid is not True -- same "represent honestly"
    # convention `duals`/`reduced_costs` already use for a non-optimal
    # result.
    ranging_valid: bool | None = None
    # Keyed by VARIABLE name, one RangingRecord per variable -- how far
    # that variable's own bound (col_bound_*) or objective coefficient
    # (col_cost_*) can move before the current optimal basis changes.
    col_bound_up: dict[str, RangingRecord] = field(default_factory=dict)
    col_bound_dn: dict[str, RangingRecord] = field(default_factory=dict)
    col_cost_up: dict[str, RangingRecord] = field(default_factory=dict)
    col_cost_dn: dict[str, RangingRecord] = field(default_factory=dict)
    # Keyed by ROW (constraint) name, same convention as `duals` -- how
    # far that row's own RHS can move before the basis changes.
    row_bound_up: dict[str, RangingRecord] = field(default_factory=dict)
    row_bound_dn: dict[str, RangingRecord] = field(default_factory=dict)
    # Variable value by name (nimbus issue #490) -- x's own array indexed
    # by name, same insertion order as duals/reduced_costs/col_bound_*
    # above. Exists purely so bound_headroom() can look up "this
    # variable's own current value" without needing LPProblem's own
    # name->index map plumbed through (LPResult has no back-reference to
    # the LPProblem that produced it, by design -- see value_of()/
    # values_of() on LPProblem for the normal, problem-side way to read
    # x by name). Empty whenever x itself is None (non-optimal result).
    _x_by_name: dict[str, float] = field(default_factory=dict)
    # Same idea as `_x_by_name`, for rhs_headroom() -- each row's own
    # REAL achieved LHS value (HiGHS's `row_value`), keyed by row name,
    # same order `duals` was built from. For an equality row this always
    # equals that row's own rhs exactly; for a ub row it can sit strictly
    # below rhs whenever the constraint isn't binding, which is exactly
    # why rhs_headroom() needs the real achieved value here rather than
    # just re-reporting the raw row_bound_dn/up endpoints.
    _row_value_by_name: dict[str, float] = field(default_factory=dict)

    # nimbus issue #494 (Signals 5/7 of #489): the live highspy instance
    # this result came off of, retained ONLY when the caller opted in via
    # LPProblem.solve(keep_basis=True) -- see sweep_cost()'s own
    # docstring. None (the default, same "opt-in, no ambient cost"
    # convention as ranging_valid=None) for every ordinary solve, so a
    # ordinary caller never keeps a live C++ object alive for a
    # capability it never asked for. `compare=False`/`repr=False`: a
    # highspy.Highs instance has no meaningful equality/repr for this
    # dataclass's own purposes, and no existing caller ever compares two
    # LPResult instances for equality (confirmed via a repo-wide search
    # before adding this).
    _highs: Any = field(default=None, repr=False, compare=False)
    # Copy of the LPProblem's own name->column-index map, needed by
    # sweep_cost() to call h.changeColCost(col, ...) -- LPResult has no
    # back-reference to the LPProblem that produced it, by design (same
    # reasoning as _x_by_name's own docstring above), so this is copied
    # in at solve() time instead. Empty whenever _highs is None.
    _var_index: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    # This variable's own objective coefficient AT SOLVE TIME, one entry
    # per variable name -- sweep_cost() restores it after sweeping so a
    # caller sweeping several different variables off the SAME LPResult
    # (network.py's own import/export offer-curve pair) never sees one
    # sweep's leftover cost bleed into the next. Empty whenever _highs is
    # None.
    _orig_cost_by_name: dict[str, float] = field(
        default_factory=dict, repr=False, compare=False
    )
    # nimbus issue #1990: the solved LP's own column bounds, read once on the
    # first `resolve_variant()` (copying the LP per call costs more than the
    # warm re-solve itself).
    _variant_bounds: dict[str, NDArray[np.float64]] = field(
        default_factory=dict, repr=False, compare=False
    )
    # nimbus issue #676: the full ordered variable/row name lists, same
    # ones _build_ranging_dict() uses to resolve a raw HiGHS in_var_/
    # ou_var_ index back to a real name -- needed by
    # sweep_cost_with_ranging() to decode a per-step h.getRanging() call
    # the same way the original solve's own ranging block already does.
    # Copied in at solve() time for the same reason _var_index is (no
    # back-reference to the LPProblem that produced this result). Empty
    # whenever _highs is None -- only ever needed alongside a retained
    # live basis.
    _var_names: list[str] = field(default_factory=list, repr=False, compare=False)
    _row_names: list[str] = field(default_factory=list, repr=False, compare=False)

    def sweep_cost(self, var: str, costs: list[float]) -> list[float]:
        """Re-solve this LP once per entry in `costs`, resetting `var`'s
        own objective coefficient to that value each time, and return
        `var`'s own resulting value at each step (same order as
        `costs`) -- nimbus issue #494 (Signals 5/7 of #489), the
        mechanism behind the offer-curve price sweep.

        Warm-started from THIS result's own already-loaded optimal
        basis -- each step is a genuine HiGHS re-optimize from a near-
        optimal starting point, not a cold solve from scratch, which is
        the entire reason to do this here (inside the live `h`) instead
        of building N brand-new LPProblems. Only the ONE named
        variable's cost coefficient changes between steps; every bound
        and constraint is untouched, so the feasible region never
        changes -- a step can change WHICH vertex is optimal, never
        whether the problem has a feasible/bounded answer at all.

        `var`'s own cost coefficient is restored to its original
        (solve-time) value before this method returns, regardless of
        what `costs` swept through -- see `_orig_cost_by_name`'s own
        docstring for why.

        Raises ValueError if this LPResult didn't retain a live HiGHS
        instance (`solve(keep_basis=True)` wasn't passed) or if any
        sweep step doesn't come back optimal (a real anomaly worth
        surfacing loudly, not silently returning a garbage value from
        an unsolved re-optimize).
        """
        if self._highs is None:
            msg = (
                f"sweep_cost({var!r}) requires solve(keep_basis=True) -- "
                "this LPResult did not retain its own HiGHS instance"
            )
            raise ValueError(msg)
        if var not in self._var_index:
            msg = f"Unknown variable {var!r}"
            raise KeyError(msg)
        h = self._highs
        col = self._var_index[var]
        original_cost = self._orig_cost_by_name.get(var, 0.0)
        values: list[float] = []
        try:
            for cost in costs:
                h.changeColCost(col, cost)
                with _timed_lp_call(h, "sweep_cost"):
                    _run(h)
                if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
                    msg = (
                        f"sweep_cost({var!r}): re-solve at cost={cost} did not "
                        f"reach optimal (status={h.modelStatusToString(h.getModelStatus())!r})"
                    )
                    raise ValueError(msg)
                values.append(float(h.getSolution().col_value[col]))
        finally:
            h.changeColCost(col, original_cost)
        return values

    def sweep_cost_with_ranging(
        self, var: str, costs: list[float]
    ) -> list[SweepRangingStep]:
        """Same warm-started re-solve loop as `sweep_cost()` (nimbus issue
        #676), additionally computing `var`'s own exact cost-ranging at
        EVERY step, not only its resulting value -- each returned
        `SweepRangingStep.cost_dn`/`cost_up` is the real, exact price
        interval that step's own `value` holds for, straight from HiGHS's
        own post-solve ranging on that exact re-solved basis, not a
        bracket inferred from neighbouring sample points.

        This is genuinely more expensive than plain `sweep_cost()` -- a
        real HiGHS ranging pass on top of every single re-solve, not
        free. A caller that only needs the sampled values (no exact-
        interval need) should keep using `sweep_cost()`; this method
        exists for callers that specifically want per-step sensitivity
        (the offer curve's own `#676`), not as a strict replacement.

        Does NOT require `solve(ranging=True)` on the ORIGINAL solve --
        `h.getRanging()` reads whatever solved state `h` currently holds
        at the moment it's called, the same way the original solve's own
        ranging block (`_solve_highs()`) calls it after `h.run()`; this
        method simply calls it again after each of ITS OWN re-solves.
        Only `solve(keep_basis=True)` is required, same as `sweep_cost()`.

        Raises the same ValueError/KeyError as `sweep_cost()` or wasn't
        passed `keep_basis=True`, or `var` doesn't exist, or a re-solve
        step doesn't reach optimal. A step where ranging itself comes
        back invalid (`rng.valid` is `False` -- a genuine edge case, not
        the common case) does NOT raise: that step's own `cost_dn`/
        `cost_up` are simply `None`, the same honest-representation
        convention `bound_headroom()` already uses, rather than treating
        a per-step ranging failure as fatal to the whole sweep.

        `var`'s own cost coefficient is restored to its original value
        before returning, identical guarantee to `sweep_cost()`.
        """
        return self.sweep_costs_with_ranging(var, [{var: cost} for cost in costs])

    def resolve_variant(
        self, cost_map: dict[str, float], zero: tuple[str, ...]
    ) -> tuple[float, NDArray[np.float64]] | None:
        """Warm re-solve with `cost_map`'s costs and every variable in `zero`
        held at 0 (nimbus issue #1990), returning (objective, solution), or
        None when it does not reach optimal. Every cost and bound touched is
        restored. One one-way direction binary (#238) on a single period is
        exactly the cheaper of the two variants that hold one side at 0, at
        the price of two warm solves instead of a MIP."""
        if self._highs is None:
            msg = "resolve_variant requires solve(keep_basis=True)"
            raise ValueError(msg)
        h = self._highs
        bounds = self._variant_bounds
        if not bounds:
            lp = h.getLp()
            bounds["lower"] = np.asarray(lp.col_lower_, dtype=np.float64)
            bounds["upper"] = np.asarray(lp.col_upper_, dtype=np.float64)
        held = {
            name: (
                float(bounds["lower"][self._var_index[name]]),
                float(bounds["upper"][self._var_index[name]]),
            )
            for name in zero
        }
        moved = self._moved_costs(cost_map)
        try:
            for name, cost in moved.items():
                h.changeColCost(self._var_index[name], cost)
            for name in zero:
                h.changeColBounds(self._var_index[name], 0.0, 0.0)
            with _timed_lp_call(h, "resolve_variant"):
                _run(h)
            if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
                return None
            return (
                float(h.getInfo().objective_function_value),
                np.asarray(h.getSolution().col_value, dtype=np.float64),
            )
        finally:
            for name in moved:
                h.changeColCost(
                    self._var_index[name], self._orig_cost_by_name.get(name, 0.0)
                )
            for name, (lo, hi) in held.items():
                h.changeColBounds(self._var_index[name], lo, hi)

    def _moved_costs(self, cost_map: dict[str, float]) -> dict[str, float]:
        """The entries of `cost_map` that differ from the solved LP's own
        cost: setting an unchanged cost is call overhead for nothing."""
        orig = self._orig_cost_by_name
        return {k: v for k, v in cost_map.items() if v != orig.get(k, 0.0)}

    def sweep_costs_with_ranging(
        self,
        var: str,
        cost_maps: list[dict[str, float]],
        *,
        with_solution: bool = False,
    ) -> list[SweepRangingStep]:
        """`sweep_cost_with_ranging()` with several costs moved at each step
        (nimbus issue #1990). Each map sets every listed variable's cost
        before the warm-started re-solve; `var`'s value and its own cost
        ranging are read as before. Every touched variable's cost is
        restored before returning.

        Why: a real plan at a different period-0 price is not the same LP
        with one cost changed. The battery loss tie-break (#732) and the
        import valve (#390) are priced from the import price too, so an
        offer curve that moved only the import cost described an LP no real
        solve would ever build.
        """
        if self._highs is None:
            msg = (
                f"sweep_cost_with_ranging({var!r}) requires solve(keep_basis=True) -- "
                "this LPResult did not retain its own HiGHS instance"
            )
            raise ValueError(msg)
        touched = {var}.union(*(m.keys() for m in cost_maps)) if cost_maps else {var}
        for name in touched:
            if name not in self._var_index:
                msg = f"Unknown variable {name!r}"
                raise KeyError(msg)
        h = self._highs
        col = self._var_index[var]
        var_names = self._var_names
        row_names = self._row_names
        steps: list[SweepRangingStep] = []
        current: dict[str, float] = {}
        for cost_map in cost_maps:
            bad = sorted(k for k, v in cost_map.items() if not math.isfinite(v))
            if bad:
                # nimbus issue #2054: HiGHS's dual simplex never returns on
                # a NaN cost, whatever its time and iteration limits.
                msg = (
                    f"sweep_costs_with_ranging({var!r}): non-finite cost for {bad[:5]}"
                )
                raise ValueError(msg)
        try:
            for cost_map in cost_maps:
                for name, cost in cost_map.items():
                    if cost != current.get(
                        name, self._orig_cost_by_name.get(name, 0.0)
                    ):
                        h.changeColCost(self._var_index[name], cost)
                        current[name] = cost
                with _timed_lp_call(h, "sweep_cost_with_ranging"):
                    _run(h)
                status = h.getModelStatus()
                if status == highspy.HighsModelStatus.kUnknown:
                    # nimbus #2186 (Mark Purcell): the same interior-point
                    # retry the main solve gets (#1360). Crossover leaves a
                    # basis, so ranging still reads.
                    status = _retry_unknown_with_ipm(
                        h, "offer-curve interior-point re-solve"
                    )
                if status != highspy.HighsModelStatus.kOptimal:
                    # #2186: what HiGHS knew at the failure, so a recurrence
                    # leaves more than a status string (#1179's snapshot).
                    info = _highs_info_snapshot(h)
                    msg = (
                        f"sweep_cost_with_ranging({var!r}): re-solve at costs={cost_map} did "
                        f"not reach optimal (status={h.modelStatusToString(status)!r}, "
                        f"highs_info={info})"
                    )
                    raise ValueError(msg)
                solution = h.getSolution().col_value
                value = float(solution[col])
                _rng_status, rng = h.getRanging()
                if rng.valid:
                    cost_dn = RangingRecord(
                        value=float(rng.col_cost_dn.value_[col]),
                        objective=float(rng.col_cost_dn.objective_[col]),
                        in_var=_ranging_name_or_none(
                            int(rng.col_cost_dn.in_var_[col]), var_names, row_names
                        ),
                        out_var=_ranging_name_or_none(
                            int(rng.col_cost_dn.ou_var_[col]), var_names, row_names
                        ),
                    )
                    cost_up = RangingRecord(
                        value=float(rng.col_cost_up.value_[col]),
                        objective=float(rng.col_cost_up.objective_[col]),
                        in_var=_ranging_name_or_none(
                            int(rng.col_cost_up.in_var_[col]), var_names, row_names
                        ),
                        out_var=_ranging_name_or_none(
                            int(rng.col_cost_up.ou_var_[col]), var_names, row_names
                        ),
                    )
                else:
                    cost_dn = None
                    cost_up = None
                steps.append(
                    SweepRangingStep(
                        value=value,
                        cost_dn=cost_dn,
                        cost_up=cost_up,
                        x=np.asarray(solution, dtype=np.float64)
                        if with_solution
                        else None,
                        objective=float(h.getInfo().objective_function_value)
                        if with_solution
                        else None,
                    )
                )
        finally:
            for name in current:
                h.changeColCost(
                    self._var_index[name], self._orig_cost_by_name.get(name, 0.0)
                )
        return steps

    def bound_headroom(self, var: str) -> Headroom | None:
        """Real (down, up) headroom on variable `var`'s own bound before
        the optimal basis changes -- `x[var] - col_bound_dn[var].value`
        and `col_bound_up[var].value - x[var]`, so a caller never has to
        re-derive this delta convention itself. None when ranging isn't
        available (not requested, or HiGHS reported it invalid) or
        `var` has no ranging entry (e.g. ranging was requested on a
        different, earlier-solved LPResult).

        See `Headroom`'s own docstring for the zero-width/`degenerate`
        convention (nimbus issue #490, following HAEO #465's own
        "saturated" concept, but reported explicitly rather than
        silently folded into a fallback)."""
        if var not in self.col_bound_up or var not in self.col_bound_dn:
            return None
        x_val = self._x_by_name[var]
        return _headroom_from(
            x_val - self.col_bound_dn[var].value,
            self.col_bound_up[var].value - x_val,
        )

    def rhs_headroom(self, row: str) -> Headroom | None:
        """Same shape as `bound_headroom()`, for a constraint row's own
        RHS instead of a variable's own bound -- `row_value[row] -
        row_bound_dn[row].value` and `row_bound_up[row].value -
        row_value[row]`, where `row_value` is that row's own REAL
        achieved LHS sum (equal to `rhs` exactly for an equality row;
        can sit strictly below `rhs` for a ub row that isn't currently
        binding)."""
        if row not in self.row_bound_up or row not in self.row_bound_dn:
            return None
        row_val = self._row_value_by_name[row]
        return _headroom_from(
            row_val - self.row_bound_dn[row].value,
            self.row_bound_up[row].value - row_val,
        )


@dataclass
class LPProblem:
    """A linear program in natural form. Build one with add_variable() /
    add_ub_constraint() / add_eq_constraint(), then call solve().

    Deliberately a thin, explicit builder rather than raw numpy arrays --
    real callers (network.py) are assembling a problem from many small
    per-element contributions across many periods, and naming variables
    by index alone (as raw scipy.optimize.linprog-style arrays require)
    is exactly the kind of silent-off-by-one risk this project's own
    history (interval-mismatch bugs, elsewhere in this codebase) warns
    against. Named variables/constraints make a wrong index a loud
    KeyError instead of a silent wrong answer.
    """

    _var_names: list[str] = field(default_factory=list)
    _var_index: dict[str, int] = field(default_factory=dict)
    _lb: list[float] = field(default_factory=list)
    _ub: list[float] = field(default_factory=list)
    _cost: dict[str, float] = field(default_factory=dict)
    # nimbus issue #696, Stage 1: the SECONDARY objective channel --
    # see this module's own top-of-file comment for the full
    # primary/secondary architecture. Only ever read when `solve()` is
    # given a real `options=` value; a plain `solve()` (options=None,
    # the default) never looks at this dict at all, so populating it on
    # a problem that never opts into `options=` is a harmless no-op,
    # not a behavior change.
    _secondary_cost: dict[str, float] = field(default_factory=dict)
    _ub_rows: list[tuple[dict[str, float], float]] = field(default_factory=list)
    _eq_rows: list[tuple[dict[str, float], float]] = field(default_factory=list)
    # Parallel name lists (2026-08-18, dual-value extraction) -- kept
    # SEPARATE from _ub_rows/_eq_rows (rather than folding name into each
    # row tuple) so every existing caller's `(terms, rhs)` unpacking
    # elsewhere in this module keeps working unchanged. Always exactly
    # len(_ub_rows)/len(_eq_rows) long, entries default to None (auto-named
    # at solve time) when a caller doesn't pass name=.
    _ub_row_names: list[str | None] = field(default_factory=list)
    _eq_row_names: list[str | None] = field(default_factory=list)
    # Per-variable integrality flag (2026-08-27, nimbus issue #238).
    # Always exactly len(_var_names) long; all-False means this problem is
    # a pure LP and _solve_highs() takes its original single-solve path
    # unchanged, byte-identical to before binaries existed.
    _binary: list[bool] = field(default_factory=list)
    # nimbus issue #1797 (two-stage stochastic dispatch): a per-problem
    # HiGHS time limit. None (the default, every existing caller) keeps
    # DEFAULT_TIME_LIMIT_SECONDS exactly. The stochastic joint solve sets a
    # tighter one so a slow joint MIP gives up and the cycle falls back to
    # the deterministic plan instead of holding the executor thread.
    time_limit_seconds: float | None = None
    # nimbus issue #1797: see _QUIET. False (every existing caller) changes
    # nothing.
    quiet_diagnostics: bool = False
    # nimbus issue #1805: on a BlendedOptions MIP that hits its time limit,
    # keep HiGHS's incumbent when its MIP gap is at or below this. None
    # (the default, every existing caller) keeps today's behaviour exactly:
    # a timed-out MIP is an "error". Measured on devhub: the stochastic
    # joint MIP stopped at 20 s with gap 3.7e-5, then failed only because
    # HiGHS's time limit counts the whole Highs object's run time, so the
    # instant pinned-LP refresh after it hit the same, already-spent limit.
    accept_time_limited_mip_gap: float | None = None
    # #2025: the gap of the time-limited incumbent the last solve kept, read
    # before the pin refresh resets HiGHS's info. None when none was kept.
    accepted_mip_gap: float | None = None
    # #2552: when both are set, a MIP that has run `stall_accept_after_seconds`
    # and is within `stall_accept_mip_gap` of proven best stops there and
    # keeps its incumbent (`_install_stall_rule`, `_accept_stalled_incumbent`).
    # None (every caller but the main plan) changes nothing.
    stall_accept_after_seconds: float | None = None
    stall_accept_mip_gap: float | None = None
    # nimbus #2047, part 2: a wall-clock deadline (`time.monotonic()`) for
    # the whole solve, every HiGHS run in it included: the pinned-LP
    # refresh after a timed-out incumbent, the IPM retry, the blend
    # calibration. `time_limit_seconds` bounds each run on its own; this
    # bounds their sum. None (every caller but the stochastic joint solve)
    # changes nothing.
    wall_deadline: float | None = None

    @property
    def is_mip(self) -> bool:
        """True when any variable has been registered as binary. Callers use
        this to reason about solve cost -- a MIP is branch-and-bound, not a
        single simplex solve, so the timing characteristics differ.
        """
        return any(self._binary)

    def add_variable(
        self,
        name: str,
        *,
        lb: float = 0.0,
        ub: float = float("inf"),
        cost: float = 0.0,
        binary: bool = False,
    ) -> str:
        """Register a new variable. Returns `name` unchanged, so this can be
        chained inline where a variable is first used (`x = p.add_variable(...)`).
        Raises if `name` is already registered -- a silent overwrite here
        would be exactly the kind of bug this whole named-variable design
        exists to prevent.

        `binary=True` (2026-08-27, nimbus issue #238) registers the variable
        as an integer restricted to [0, 1], turning the whole problem into a
        MIP. HiGHS is a real MIP solver (this module has always been a thin
        highspy layer, see the module docstring), so this needs no separate
        backend -- but it does change the solve from one simplex run to
        branch-and-bound, and it removes meaningful duals from the MIP solve
        itself. `_solve_highs()` handles the latter by fixing every binary to
        its solved value and re-solving the resulting pure LP, so callers that
        depend on duals/reduced costs (network.py's power-balance dual, the
        single most economically meaningful number the model produces) keep
        working unchanged. Passing an explicit lb/ub alongside binary=True is
        rejected rather than silently ignored.
        """
        if name in self._var_index:
            msg = f"Variable {name!r} already registered"
            raise ValueError(msg)
        if binary:
            if lb != 0.0 or ub != float("inf"):
                msg = (
                    f"Variable {name!r}: binary=True fixes bounds to [0, 1]; "
                    f"got lb={lb}, ub={ub}. Drop the explicit bounds."
                )
                raise ValueError(msg)
            lb, ub = 0.0, 1.0
        if lb > ub:
            msg = f"Variable {name!r} has lb={lb} > ub={ub}"
            raise ValueError(msg)
        self._var_index[name] = len(self._var_names)
        self._var_names.append(name)
        self._lb.append(lb)
        self._ub.append(ub)
        self._binary.append(binary)
        if cost != 0.0:
            self._cost[name] = cost
        return name

    def upper_bound(self, name: str) -> float:
        """The upper bound `name` was registered with (nimbus issue #238:
        direction binaries use each variable's own per-period bound as
        their big-M, so a gated or pinned period needs no binary at all)."""
        if name not in self._var_index:
            msg = f"Unknown variable {name!r}"
            raise KeyError(msg)
        return self._ub[self._var_index[name]]

    def lower_bound(self, name: str) -> float:
        """The lower bound `name` was registered with (nimbus #2684: which
        of its two bounds a variable's reduced cost belongs to)."""
        if name not in self._var_index:
            msg = f"Unknown variable {name!r}"
            raise KeyError(msg)
        return self._lb[self._var_index[name]]

    def set_cost(self, name: str, cost: float) -> None:
        """Add to (not replace) this variable's objective coefficient --
        multiple cost contributions (e.g. a discharge cost AND a shadow
        P2P price on the same variable) are additive, and forcing every
        caller to pre-sum them before calling this would be real, avoidable
        friction for network.py's own per-element cost assembly.
        """
        if name not in self._var_index:
            msg = f"Unknown variable {name!r}"
            raise KeyError(msg)
        self._cost[name] = self._cost.get(name, 0.0) + cost

    def set_secondary_cost(self, name: str, cost: float) -> None:
        """Same additive-not-replace semantics as `set_cost()`, on the
        SECONDARY objective channel instead (nimbus issue #696, Stage
        1) -- a tie-break PREFERENCE among primary-optimal solutions,
        never a real economic cost. Only meaningful when `solve()` is
        given a real `options=` value; a plain `solve()` never reads
        this channel at all. See this module's own top-of-file comment
        for the full primary/secondary architecture."""
        if name not in self._var_index:
            msg = f"Unknown variable {name!r}"
            raise KeyError(msg)
        self._secondary_cost[name] = self._secondary_cost.get(name, 0.0) + cost

    def add_ub_constraint(
        self, terms: dict[str, float], rhs: float, *, name: str | None = None
    ) -> None:
        """sum(coef * var for var, coef in terms) <= rhs.

        `name` (2026-08-18, optional, backward compatible) tags this row so
        LPResult.duals can report its shadow price by a meaningful key
        (e.g. "export_bonus_cap_2026-08-18") instead of an anonymous row
        index. Unnamed rows still get a dual value at solve time (auto-
        named `ub_{i}`) -- naming is purely for readability, never required
        for a row to be covered.
        """
        self._check_terms(terms)
        self._ub_rows.append((dict(terms), rhs))
        self._ub_row_names.append(name)

    def add_eq_constraint(
        self, terms: dict[str, float], rhs: float, *, name: str | None = None
    ) -> None:
        """sum(coef * var for var, coef in terms) == rhs. This is the
        mechanism every real power-balance constraint (§ network.py) uses --
        "power in equals power out at this node, this period" is always an
        equality, never a bound.

        `name`: see add_ub_constraint()'s own docstring -- identical
        purpose and same auto-naming fallback (`eq_{i}`) here.
        """
        self._check_terms(terms)
        self._eq_rows.append((dict(terms), rhs))
        self._eq_row_names.append(name)

    def _check_terms(self, terms: dict[str, float]) -> None:
        unknown = [name for name in terms if name not in self._var_index]
        if unknown:
            msg = f"Unknown variable(s) in constraint: {unknown}"
            raise KeyError(msg)

    @property
    def n_variables(self) -> int:
        return len(self._var_names)

    def has_variable(self, name: str) -> bool:
        """True when `name` is registered (nimbus issue #1797)."""
        return name in self._var_index

    def primary_cost_of(
        self,
        result: LPResult,
        *,
        within: LPProblem | None = None,
        prefix: str = "",
    ) -> float:
        """This problem's own PRIMARY objective at `result`'s solution:
        sum of `_cost[v] * x[v]` over this problem's variables only, at
        this problem's own (unscaled) costs.

        nimbus issue #1797: `result` may come from a larger problem this
        one was absorbed into (see `absorb()`). `within` is that larger
        problem and `prefix` the prefix this one was absorbed under; their
        defaults read `result` as this problem's own. This is what gives one
        scenario's cost out of the joint stochastic solve."""
        if result.x is None:
            msg = f"Cannot cost a non-optimal result (status={result.status!r})"
            raise ValueError(msg)
        index = (within or self)._var_index
        x = result.x
        return float(
            sum(
                cost * float(x[index[prefix + name]])
                for name, cost in self._cost.items()
            )
        )

    def absorb(self, other: LPProblem, *, prefix: str, cost_scale: float) -> None:
        """Copy every variable, row and cost of `other` into this problem,
        each variable renamed `prefix + name` and every primary and
        secondary cost multiplied by `cost_scale` (nimbus issue #1797).

        Used to build the two-stage stochastic joint problem: one complete
        deterministic model per scenario in ONE problem. Rows keep their
        given name with the prefix; an unnamed row is named the way
        `_solve_highs()` would have auto-named it in `other` (`ub_{i}` /
        `eq_{i}`), prefixed, so its dual stays findable and never collides
        with this problem's own auto-named rows.

        Absorbing into an EMPTY problem with `prefix=""` and
        `cost_scale=1.0` reproduces `other` exactly, same variable order and
        same row order -- which is what lets the joint result be read back
        through `other`'s own `values_of()`.
        """
        if prefix == "" and self._var_names:
            msg = "absorb(prefix='') is only allowed into an empty problem"
            raise ValueError(msg)
        for i, name in enumerate(other._var_names):
            new = prefix + name
            if new in self._var_index:
                msg = f"Variable {new!r} already registered"
                raise ValueError(msg)
            self._var_index[new] = len(self._var_names)
            self._var_names.append(new)
            self._lb.append(other._lb[i])
            self._ub.append(other._ub[i])
            self._binary.append(other._binary[i])
        for name, cost in other._cost.items():
            self._cost[prefix + name] = self._cost.get(prefix + name, 0.0) + (
                cost * cost_scale
            )
        for name, cost in other._secondary_cost.items():
            self._secondary_cost[prefix + name] = self._secondary_cost.get(
                prefix + name, 0.0
            ) + (cost * cost_scale)
        for i, ((terms, rhs), given) in enumerate(
            zip(other._ub_rows, other._ub_row_names, strict=True)
        ):
            self._ub_rows.append(({prefix + v: c for v, c in terms.items()}, rhs))
            self._ub_row_names.append(
                given if prefix == "" else prefix + (given or f"ub_{i}")
            )
        for i, ((terms, rhs), given) in enumerate(
            zip(other._eq_rows, other._eq_row_names, strict=True)
        ):
            self._eq_rows.append(({prefix + v: c for v, c in terms.items()}, rhs))
            self._eq_row_names.append(
                given if prefix == "" else prefix + (given or f"eq_{i}")
            )

    def solve(
        self,
        *,
        ranging: bool = False,
        keep_basis: bool = False,
        options: SolveOptions | None = None,
    ) -> LPResult:
        """`ranging=True` (nimbus issue #490) additionally computes
        HiGHS's own post-solve ranging (see `LPResult`'s own docstring
        for the full field-by-field meaning) -- opt-in, since it's a
        real extra solver pass most callers never need. On a MIP
        (`is_mip`), ranging is computed on the pinned-and-relaxed pure
        LP AFTER branch-and-bound has already chosen the integer
        assignment (the same pass `_solve_highs()` already runs to
        recover meaningful duals on a MIP, see that function's own
        comment) -- valid at the real chosen assignment, something HAEO
        (LP-only) structurally can't offer.

        `keep_basis=True` (nimbus issue #494) additionally retains the
        live highspy instance on the returned LPResult, enabling
        `LPResult.sweep_cost()` -- see that method's own docstring. Also
        opt-in, for the same reason: an ordinary caller never needs a
        live C++ object to outlive this call, and every LPResult that
        doesn't ask for one stays exactly as cheap to solve/discard as
        before this parameter existed.

        `options=` (nimbus issue #696, Stage 1) opts into the real
        primary/secondary objective architecture -- see this module's
        own top-of-file comment. `None` (the default) is BYTE-IDENTICAL
        to this module's pre-#696 behavior: a single blended solve using
        only `_cost`, `_secondary_cost` never read at all.

        On a MIP (`is_mip`), nimbus issue #702 (#696's own tracked
        follow-up) extends this: the binaries are solved ONCE against
        the primary objective alone (a plain branch-and-bound pass,
        `_secondary_cost` never involved), then pinned to that real
        chosen assignment and relaxed to continuous -- the same
        "pin-and-relax" technique `_solve_highs()` already uses to
        recover meaningful duals on a MIP, reused here for a different
        reason (so the phased/calibrated machinery below sees a genuine
        LP, not a mix of integrality and multi-phase objectives, which
        is genuinely new, unexplored territory with no HAEO precedent
        to port from). The residual pure LP then runs the exact same
        lex/blended/calibrated logic as the non-MIP path. This means
        the secondary objective's own guarantee (never overriding a
        real primary difference) extends to which CONTINUOUS variables
        get tie-broken once the binary assignment is fixed, but never
        second-guesses the binary assignment itself -- that was already
        decided by the primary-only MIP solve before any secondary cost
        is read.
        """
        self.accepted_mip_gap = None
        previous_deadline = getattr(_WALL_DEADLINE, "at", None)
        _WALL_DEADLINE.at = self.wall_deadline
        previous = _diagnostics_quiet()
        if self.quiet_diagnostics:
            _QUIET.on = True
        try:
            return _solve_highs(
                self, ranging=ranging, keep_basis=keep_basis, options=options
            )
        except _WallDeadlineSpent:
            return LPResult(status="error", raw_status="wall_deadline_spent")
        finally:
            _QUIET.on = previous
            _WALL_DEADLINE.at = previous_deadline

    def value_of(self, result: LPResult, name: str) -> float:
        """Read one named variable's value out of a solved LPResult.
        The public counterpart to indexing result.x directly by raw
        position -- callers (network.py) should never need to know that
        LPProblem keeps its own name->index mapping internally.
        """
        if result.x is None:
            msg = f"Cannot read variable values from a non-optimal result (status={result.status!r})"
            raise ValueError(msg)
        return float(result.x[self._var_index[name]])

    def values_of(self, result: LPResult, names: list[str]) -> NDArray[np.float64]:
        """Vectorized counterpart to value_of() -- the common case in
        network.py is reading a whole period-indexed array of one
        variable kind at once (e.g. every battery_charge_{t}).
        """
        if result.x is None:
            msg = f"Cannot read variable values from a non-optimal result (status={result.status!r})"
            raise ValueError(msg)
        return np.array([result.x[self._var_index[name]] for name in names])


def _ranging_name_or_none(
    idx: int, var_names: list[str], row_names: list[str]
) -> str | None:
    """Maps one HiGHS ranging `in_var_`/`ou_var_` index back to a real
    name (nimbus issue #490). `-1` is HiGHS's own "no variable" sentinel
    (a problem's own outermost breakpoint can genuinely have nothing
    entering/leaving the basis there). Confirmed directly against a live
    highspy install: an index `>= len(var_names)` is NOT out of range --
    HiGHS indexes the combined [structural columns][row slacks] basis
    space here, so index `len(var_names) + k` names the k-th ROW's own
    slack, not a structural variable at all. Reported as that row's own
    name (the natural reading: "this constraint's own slack entered/left
    the basis"), never a raw index or a crash."""
    if idx < 0:
        return None
    if idx < len(var_names):
        return var_names[idx]
    row_idx = idx - len(var_names)
    if row_idx < len(row_names):
        return row_names[row_idx]
    # Defensive only -- every index HiGHS has ever returned in testing
    # fell into one of the two cases above; never silently mis-attribute
    # an unrecognized index to the wrong name if this assumption is ever
    # wrong on some future HiGHS version.
    return None


def _build_ranging_dict(
    keys: list[str],
    rec: Any,
    var_names: list[str],
    row_names: list[str],
    *,
    limit: int | None = None,
) -> dict[str, RangingRecord]:
    # `limit` (nimbus issue #490): highspy's own col_cost_up/col_cost_dn
    # ranging records come back ONE ELEMENT LONGER than the real number
    # of columns (confirmed directly against a live highspy install,
    # every other ranging record -- col_bound_*, row_bound_* -- is
    # exactly the expected length) -- a real, undocumented quirk of the
    # binding, not a modeling choice of this project's own. The trailing
    # extra entry doesn't correspond to any real variable, so callers
    # for col_cost_up/dn pass `limit=len(var_names)` to drop it rather
    # than risk a `keys[i]` IndexError or, worse, a silently wrong
    # off-by-one variable attribution.
    n_use = limit if limit is not None else len(keys)
    return {
        keys[i]: RangingRecord(
            value=float(rec.value_[i]),
            objective=float(rec.objective_[i]),
            in_var=_ranging_name_or_none(int(rec.in_var_[i]), var_names, row_names),
            out_var=_ranging_name_or_none(int(rec.ou_var_[i]), var_names, row_names),
        )
        for i in range(n_use)
    }


def _dense_cost_vector(
    problem: LPProblem, cost: dict[str, float]
) -> NDArray[np.float64]:
    """nimbus issue #696: build a dense per-column cost vector from a
    name-keyed cost dict, in the same var_array/column order
    `_solve_highs()` itself uses -- the array form single-call
    objective switching (`h.changeColsCost`) needs. Adapted from HAEO's
    own `network.py::_build_cost_vectors()`, which does the equivalent
    starting from a `highs_linear_expression` rather than a plain dict."""
    vec = np.zeros(problem.n_variables, dtype=np.float64)
    for i, name in enumerate(problem._var_names):
        vec[i] = cost.get(name, 0.0)
    return vec


def _set_cost_vector(
    h: highspy.Highs, col_indices: NDArray[np.int32], costs: NDArray[np.float64]
) -> None:
    """Set the full objective cost vector in a single C call --
    `col_indices` covers ALL variables, so every column's cost is
    replaced; no stale cost from a previous phase can persist. Verbatim
    technique from HAEO's own `network.py::_set_cost_vector()`."""
    h.changeColsCost(len(col_indices), col_indices, costs)
    h.changeObjectiveOffset(0.0)


# nimbus issue #773 follow-up (2026-09-13, a real devhub outage): an
# intermediate lex/calibration phase failure is often NOT a one-off --
# confirmed live, the SAME phase ('phase2_pin_resolve') failed 14 times
# in under 8 minutes on the same install/data shape. Each attempt costs
# a full, genuinely expensive MIP solve (~4 minutes measured live)
# before _solve_highs()'s own except ValueError branch below falls back
# to the cheap options=None path for that one cycle -- but "the next
# cycle retries the full phased solve normally" (that branch's own
# original comment) means a DETERMINISTIC failure (the same too-hard
# problem shape, not a transient blip) gets re-attempted, and re-fails
# the same expensive way, on literally every subsequent cycle. Combined
# with price-change-triggered solves firing more often than the 1-
# minute periodic timer alone, this turned one real phase failure into
# sustained executor-thread starvation severe enough to fail
# `homeassistant.components.backup`'s own recorder-lock acquisition and
# degrade the whole instance -- a real, live-confirmed incident, not a
# hypothetical. This cooldown caps the wasted cost: once a phase fails,
# skip straight to the cheap path for a real window instead of
# hammering the same failing multi-minute MIP every single cycle.
_LEX_CALIBRATION_COOLDOWN_S = 300.0  # 5 minutes
# How far a solved binary may sit from 0/1 before pinning it by rounding
# becomes suspect (nimbus issue #773). HiGHS's own default MIP
# integrality tolerance is 1e-6; anything materially beyond that was
# never a clean integer assignment to begin with.
_BINARY_INTEGRALITY_TOLERANCE = 1e-6

# nimbus issue #773: numerical slack on the lex phase-2 tie bound. Sized
# to HiGHS's own primal feasibility tolerance (1e-7), which is the
# precision the row activity is actually checked to -- not to any
# economic quantity. In dollars this is ~1e-7, a ten-millionth of a
# cent, so it cannot express a price signal and the "secondary never
# overrides primary, not even by an epsilon" guarantee is untouched.
#
# The relative term exists because the absolute one stops being enough
# once the primary objective is large: float error in a ~12k-term sum
# scales with the magnitude being summed.
_LEX_PRIMARY_TIE_ABS_SLACK = 1e-7
_LEX_PRIMARY_TIE_REL_SLACK = 1e-9
# nimbus #2545: a pinned tie-break LP that ends non-optimal is retried once
# with the primary-bound row opened by this much more ($). Measured on a
# real dumped instance (HiGHS 1.16.0): the row's own ~$2e-7 slack left a
# feasible but extremely thin region where every simplex variant ended
# `Unknown`; +$3e-7 solved it, so $1e-5 (a thousandth of a cent) gives a
# 30x margin while staying far below any real price difference. Solves
# that reach optimal at the original slack are untouched.
_LEX_PINNED_RETRY_ABS_SLACK = 1e-5
_lex_calibration_failed_until: float = 0.0


def _ensure_optimal_value(
    h: highspy.Highs,
    *,
    phase: str = "",
    problem: LPProblem | None = None,
    binary_cols: list[int] | None = None,
) -> float:
    """Run the solver and return its objective value, raising if the
    result isn't optimal. An intermediate lex/calibration PHASE failing
    to reach optimal is a genuine anomaly here (every phase operates on
    the exact same feasible region the caller's own variables/
    constraints already established) -- unlike the CALLER's own final
    result, where "infeasible"/"error" are normal, expected `LPResult`
    outcomes (see that class's own docstring).

    nimbus issue #773: real, install-independent, intermittent reports
    of exactly this ValueError firing (both on devhub and on a real
    household, byte-identical traceback, different fleet shapes) with
    no root cause found yet -- extensive randomized-MIP reproduction
    attempts (semicontinuous adequacy-load shapes at realistic period
    counts) failed to reproduce it locally, so whatever triggers this
    depends on real production data this project doesn't have a local
    copy of. `phase`/`problem`/`binary_cols` (all optional, no behavior
    change for a caller that omits them) exist purely so that WHEN this
    next fires for real, the log line carries enough HiGHS-internal
    detail (MIP node count/gap/dual bound, infeasibility magnitudes,
    problem shape) to actually root-cause it, rather than just the bare
    "status='Infeasible'" this project has only ever had to go on so
    far -- same diagnostic-logging-before-guessing discipline already
    used for #757."""
    # Phase 2 on its own budget (_Phase2Budget): a spent budget is expected.
    budgeted = phase == "phase2_secondary" and _phase2_budgeted()
    with _timed_lp_call(
        h,
        f"lex_phase:{phase}",
        n_vars=problem.n_variables if problem is not None else None,
        n_binary=len(binary_cols) if binary_cols is not None else None,
        budgeted=budgeted,
    ):
        _run(h)
    status = h.getModelStatus()
    if budgeted and status == highspy.HighsModelStatus.kTimeLimit:
        # Phase 2 on its own budget: expected, so no dump and no error.
        msg = f"{phase} used its {PHASE2_SECONDARY_BUDGET_SECONDS:g} s budget"
        raise _Phase2BudgetSpent(msg)
    if status != highspy.HighsModelStatus.kOptimal:
        _raise_failed_phase(h, status, phase, problem, binary_cols)
    return float(h.getObjectiveValue())


def _raise_failed_phase(
    h: highspy.Highs,
    status: Any,
    phase: str,
    problem: LPProblem | None,
    binary_cols: list[int] | None,
) -> NoReturn:
    """Log what HiGHS knew when `phase` ended without an optimum, and raise."""
    info = h.getInfo()
    # nimbus issue #773: capture the real instance. Two synthetic
    # reproductions have already failed to match production's shape,
    # so the next step is reading the actual model rather than
    # generating another approximation of it.
    dump_path = _dump_failing_model(h, f"fail_{phase}")
    if dump_path is not None:
        _LOGGER.warning(
            "Nimbus #773: wrote the failing model to %s -- this is the "
            "real instance two synthetic reproductions could not "
            "match. Attach it to nimbus issue #773. %s",
            dump_path,
            _dump_location_note(),
        )
    (_LOGGER.debug if _diagnostics_quiet() else _LOGGER.error)(
        "Nimbus #773 diag: lex/calibration phase %r failed to reach "
        "optimal (status=%r, n_vars=%s, n_binary=%s, mip_node_count=%s, "
        "mip_gap=%s, mip_dual_bound=%s, primal_solution_status=%s, "
        "max_primal_infeasibility=%s, num_primal_infeasibilities=%s, "
        "simplex_iterations=%s)",
        phase,
        h.modelStatusToString(status),
        problem.n_variables if problem is not None else None,
        len(binary_cols) if binary_cols is not None else None,
        info.mip_node_count,
        info.mip_gap,
        info.mip_dual_bound,
        info.primal_solution_status,
        info.max_primal_infeasibility,
        info.num_primal_infeasibilities,
        info.simplex_iteration_count,
    )
    msg = (
        "LPProblem.solve(options=...): an internal lex/calibration "
        f"phase failed to reach optimal (status={h.modelStatusToString(status)!r})"
    )
    raise ValueError(msg)


@contextlib.contextmanager
def _lp_tolerance_matching_mip(h: highspy.Highs):
    """Run a post-pin LP under the tolerance its own solution was
    ACCEPTED under (nimbus issue #773).

    HiGHS's defaults are not the same on both sides:

        mip_feasibility_tolerance      1e-06
        primal_feasibility_tolerance   1e-07

    So a branch-and-bound incumbent is accepted while satisfying the
    rows to 1e-6, and the pinned re-solve -- a pure LP -- then demands
    1e-7, ten times tighter. An incumbent sitting anywhere in that band
    is simultaneously feasible for the MIP that produced it and
    infeasible for the LP asked to reproduce it.

    That is the `phase2_pin_resolve failed to reach optimal
    (status='Infeasible')` this project has been chasing, and it
    explains every observation: the binaries really are integral (the
    integrality diagnostic in _pin_binaries_to_current_solution() has
    never once fired on a failing cycle, so the worst gap is under
    1e-6); pinning changes only COLUMN bounds, so no row bound moves and
    the incumbent's own row activities are untouched; and the failure is
    intermittent because it needs the incumbent to land in the 1e-7..1e-6
    band rather than below it.

    Deliberately scoped to its call sites rather than set globally: the
    tighter default is the right one for a genuine LP solve, and is what
    every other phase should keep. These are the places asking an LP to
    re-certify a point a MIP already accepted, which is exactly where the
    looser tolerance is the honest one.

    **This docstring used to say "the single place", and that was wrong
    (2026-09-18).** `phase3_lex_restore` is a second one: it runs after
    the same `_pin_binaries_to_current_solution()`, so its binaries are
    equally MIP-accepted, and it was re-certifying them at the tighter
    tolerance. Reproduced deterministically through `build_plan()` --
    16 loads x 24 periods, seed 0, `LexOptions` -- at
    `max_primal_infeasibility=2.812066e-07`, squarely inside the band
    described above, and cleared by wrapping that phase too.

    The mechanism was confirmed by ELIMINATION rather than assumed.
    Phase 3 also adds a `secondary_expr <= secondary_value + epsilon`
    row, which is the #981 hazard class (a bound derived from a
    solver-reported value), so that was the competing explanation.
    Widening that epsilon **one hundred fold** left the failure
    bit-identical -- same 2.812066e-07, same single violated row -- so
    the secondary row is not what is being violated, and the pinned
    column bounds are.

    Restores the previous value on the way out, including on failure --
    a diagnostic-shaped widening must not leak into the phases after it.
    """
    previous: float | None = None
    try:
        # getOptionValue returns (status, value) and the value type is a
        # union across every option kind (presolve is a str, for
        # instance), so both are coerced explicitly rather than compared
        # as whatever came back.
        _status, raw_lp = h.getOptionValue("primal_feasibility_tolerance")
        _status, raw_mip = h.getOptionValue("mip_feasibility_tolerance")
        lp_tol = float(raw_lp)  # type: ignore[arg-type]
        mip_tol = float(raw_mip)  # type: ignore[arg-type]
        if mip_tol > lp_tol:
            h.setOptionValue("primal_feasibility_tolerance", mip_tol)
            previous = lp_tol
    except Exception:  # noqa: BLE001 - never let a tolerance read kill a solve
        previous = None
    try:
        yield
    finally:
        if previous is not None:
            try:
                h.setOptionValue("primal_feasibility_tolerance", float(previous))
            except Exception:  # noqa: BLE001, S110 - restore is best-effort
                pass


# nimbus #1805: seconds the pinned-LP refresh gets after an accepted
# timed-out MIP incumbent. That refresh is a pure LP at a fixed integer
# point; measured on the joint stochastic problem it takes well under 1 s.
PIN_REFRESH_SECONDS: float = 5.0

# nimbus #2047, part 2: LPProblem.wall_deadline for the solve running on
# this thread, read by `_run()` before every HiGHS run.
_WALL_DEADLINE = threading.local()


class _WallDeadlineSpent(RuntimeError):
    """The solve's wall-clock deadline passed before a HiGHS run started."""


def _bound_by_wall_deadline(h: highspy.Highs) -> None:
    """Cut `h`'s time limit to what is left of the solve's wall-clock
    deadline (#2047, part 2), before a run. Without a deadline it does
    nothing.

    HiGHS counts a MIP run's limit from the run's own start and an LP run's
    from the handle's total run time (`_Phase2Budget`), so a MIP gets the
    time left and an LP the run time so far plus the time left. Raises
    `_WallDeadlineSpent` when none is left."""
    deadline = getattr(_WALL_DEADLINE, "at", None)
    if deadline is None:
        return
    left = deadline - time.monotonic()
    if left <= 0.0:
        raise _WallDeadlineSpent
    try:
        _status, raw = h.getOptionValue("time_limit")
        mip = any(int(v) for v in h.getLp().integrality_)
        cap = left if mip else h.getRunTime() + left
        h.setOptionValue("time_limit", min(float(raw), cap))
    except Exception:  # a bound must never break a solve
        _LOGGER.debug("Nimbus #2047: wall deadline not applied", exc_info=True)


def _run(h: highspy.Highs) -> None:
    """`h.run()` within the solve's wall-clock deadline (#2047, part 2)."""
    _bound_by_wall_deadline(h)
    h.run()


# Speed (household, 22 Oct 2026): phase 2 only breaks
# ties among plans phase 1 already proved equally cheap, yet on a site with
# an EV and switchable loads it took 42-53 s of a solve whose phase 1 took
# about 1 s. It now gets this budget. Spent, the tie-break is finished as an
# LP on the better of two integral assignments, phase 1's and the best one
# phase 2 had found (#773's tier 2, widened); the primary cost is unchanged
# by construction, since both satisfy the primary-bound row.
PHASE2_SECONDARY_BUDGET_SECONDS: float = 5.0


class _Phase2BudgetSpent(ValueError):
    """Phase 2 stopped on its own budget: expected, not a failure."""


_PHASE2_BUDGET = threading.local()


def _phase2_budgeted() -> bool:
    """True while phase 2 runs on its own budget (this thread)."""
    return bool(getattr(_PHASE2_BUDGET, "active", False))


class _Phase2Budget:
    """Phase 2's run-time budget on `h`, and a fresh limit for the phases
    after it.

    HiGHS (highspy 1.15.1, measured 22 Oct 2026) counts `time_limit`
    differently by problem: a MIP run is limited from its own start, but an
    LP run on the same handle is limited by `getRunTime()`, the handle's
    total so far. So the budget is the limit itself (phase 2 is a MIP), and
    the phases after it -- the pinned LPs -- get `getRunTime()` plus the
    previous limit, not the previous limit: with the absolute value, a long
    phase 1 + 2 left them no time at all (0 iterations, "Time limit reached",
    then the single-objective fallback; seen twice on a test install,
    22 Oct 19:14 and 19:22 AEST)."""

    def __init__(self, h: highspy.Highs) -> None:
        self._h = h
        self._previous: float | None = None
        try:
            _status, raw = h.getOptionValue("time_limit")
            self._previous = float(raw)  # type: ignore[arg-type]
            h.setOptionValue(
                "time_limit",
                min(self._previous, PHASE2_SECONDARY_BUDGET_SECONDS),
            )
            _PHASE2_BUDGET.active = True
        except Exception:  # noqa: BLE001 - a budget must never break a solve
            self._previous = None

    def restore(self) -> None:
        _PHASE2_BUDGET.active = False
        if self._previous is not None:
            self._h.setOptionValue("time_limit", self._h.getRunTime() + self._previous)
            self._previous = None


def _feasible_incumbent(h: highspy.Highs) -> list[float] | None:
    """The best integral point a time-limited MIP holds, or None. Read
    before the model changes: pinning resets HiGHS's info."""
    try:
        feasible = int(h.getInfo().primal_solution_status) == int(
            highspy.SolutionStatus.kSolutionStatusFeasible
        )
        return list(h.getSolution().col_value) if feasible else None
    except Exception:  # noqa: BLE001
        return None


@contextlib.contextmanager
def _quiet_diagnostics() -> Iterator[None]:
    """This thread's #773 diagnostics at DEBUG with no dump, for an attempt
    whose failure is handled right after (see _QUIET)."""
    previous = _diagnostics_quiet()
    _QUIET.on = True
    try:
        yield
    finally:
        _QUIET.on = previous


def _widen_row_upper(h: Any, row: int, extra: float) -> bool:
    """Raise one row's upper bound by `extra`; False if HiGHS refuses."""
    try:
        lp_ = h.getLp()
        lower = float(lp_.row_lower_[row])
        upper = float(lp_.row_upper_[row])
        status = h.changeRowBounds(row, lower, upper + extra)
        return status != highspy.HighsStatus.kError
    except Exception:  # a retry must never break a solve
        _LOGGER.debug("Nimbus #2545: could not widen row %d", row, exc_info=True)
        return False


def _lp_tie_break(h: highspy.Highs, problem: LPProblem, bound_row: int | None) -> float:
    """Phase 2 for a plan without on/off choices, with the second try a plan
    with them has had since #2545.

    The primary-bound row leaves a feasible but extremely thin region, and
    HiGHS now and then ends there with `Unknown` or a tiny violation. One such
    end dropped every tie-break for five minutes and left an error on the
    status chip (a real home, 28 Dec 2026: 0 binaries, 249 iterations). Now
    the row is opened by `_LEX_PINNED_RETRY_ABS_SLACK` and the step run again;
    a solve still `Unknown` gets the interior-point retry (#1360). A step
    that ran out of time is not tried again. Only a failure after all that is
    logged, dumped and raised, exactly as before."""
    phase = "phase2_secondary"

    def attempt() -> float | None:
        with _quiet_diagnostics():
            try:
                return _ensure_optimal_value(h, phase=phase, problem=problem)
            except ValueError:
                return None

    value = attempt()
    if value is not None:
        return value
    status = h.getModelStatus()
    if (
        status != highspy.HighsModelStatus.kTimeLimit
        and bound_row is not None
        and _widen_row_upper(h, bound_row, _LEX_PINNED_RETRY_ABS_SLACK)
    ):
        value = attempt()
        if value is not None:
            _LOGGER.debug(
                "Nimbus: the tie-break reached optimal on its second try, "
                "with the primary bound opened by $%g",
                _LEX_PINNED_RETRY_ABS_SLACK,
            )
            return value
        status = h.getModelStatus()
    if status == highspy.HighsModelStatus.kUnknown:
        status = _retry_unknown_with_ipm(h, "tie-break interior-point re-solve")
        if status == highspy.HighsModelStatus.kOptimal:
            if not _diagnostics_quiet():
                UNKNOWN_RETRIES["recovered"] += 1
            return float(h.getObjectiveValue())
    _raise_failed_phase(h, status, phase, problem, [])


def _best_pinned_tie_break(
    h: highspy.Highs,
    binary_cols: list[int],
    candidates: list[list[float]],
    problem: LPProblem,
    *,
    bound_row: int | None = None,
) -> float:
    """Pin each candidate's binaries, minimise the secondary as an LP, and
    leave `h` holding the best. The first candidate is phase 1's point,
    feasible by construction; a later one that fails is skipped.

    nimbus #2545: with `bound_row` (the primary-bound row), a pinned LP that
    ends non-optimal is retried once with that row opened by
    `_LEX_PINNED_RETRY_ABS_SLACK`, before any failure is reported. The
    first attempt's diagnostics are quiet; only a failed retry logs and
    dumps, exactly as before."""
    widened = False

    def attempt() -> float:
        # Same tolerance band as every other pinned re-solve -- the pinned
        # values were accepted by branch-and-bound under
        # mip_feasibility_tolerance, and a pure LP would otherwise re-check
        # them ten times tighter. See _lp_tolerance_matching_mip().
        with _lp_tolerance_matching_mip(h):
            return _ensure_optimal_value(
                h,
                phase="phase2_secondary_pinned_lp",
                problem=problem,
                binary_cols=binary_cols,
            )

    def solve_pinned(point: list[float]) -> float:
        nonlocal widened
        _pin_binaries_to_values(h, binary_cols, point)
        if bound_row is None or widened:
            return attempt()
        try:
            with _quiet_diagnostics():
                return attempt()
        except _Phase2BudgetSpent:
            raise
        except ValueError:
            if not _widen_row_upper(h, bound_row, _LEX_PINNED_RETRY_ABS_SLACK):
                raise
            widened = True
            _LOGGER.debug(
                "Nimbus #2545: the pinned tie-break LP did not reach optimal; "
                "retrying once with the primary bound opened by $%g",
                _LEX_PINNED_RETRY_ABS_SLACK,
            )
            return attempt()

    best: tuple[float, int] | None = None
    last = -1
    for k, point in enumerate(candidates):
        try:
            value = solve_pinned(point)
        except ValueError:
            if k == 0:
                raise
            continue
        last = k
        if best is None or value < best[0] - 1e-9 * max(1.0, abs(value)):
            best = (value, k)
    if best is None:
        msg = "phase 2: no pinned tie-break reached optimal"
        raise ValueError(msg)
    if best[1] != last:
        solve_pinned(candidates[best[1]])
    return best[0]


def _accept_timed_out_incumbent(h: Any, problem: LPProblem) -> bool:
    """True when `h` just stopped on its time limit holding a feasible
    incumbent within `problem.accept_time_limited_mip_gap` (#1805).

    Read before pinning: changing the model resets HiGHS's info, after
    which `mip_gap` reads inf. False for every problem that leaves the
    field None, so their timed-out MIPs stay errors exactly as before."""
    limit = problem.accept_time_limited_mip_gap
    if limit is None:
        return False
    if h.getModelStatus() != highspy.HighsModelStatus.kTimeLimit:
        return False
    info = h.getInfo()
    feasible = int(info.primal_solution_status) == int(
        highspy.SolutionStatus.kSolutionStatusFeasible
    )
    gap = float(info.mip_gap)
    if not feasible or not gap <= limit:
        return False
    problem.accepted_mip_gap = gap
    _LOGGER.info(
        "Nimbus #1805: keeping a time-limited MIP incumbent (mip_gap=%.3g <= %.3g)",
        gap,
        limit,
    )
    return True


def _stall_rule(problem: LPProblem) -> tuple[float, float] | None:
    """(seconds, gap) of `problem`'s #2552 stall rule, or None."""
    after = problem.stall_accept_after_seconds
    gap = problem.stall_accept_mip_gap
    if after is None or gap is None:
        return None
    return float(after), float(gap)


def _install_stall_rule(h: Any, problem: LPProblem) -> None:
    """Interrupt `h`'s MIP once it has run the stall time within the stall
    gap (#2552). A callback that can't be installed leaves the solve as it
    was; it never breaks one."""
    rule = _stall_rule(problem)
    if rule is None:
        return
    after, limit = rule

    def _check(
        _type: Any, _message: Any, data_out: Any, data_in: Any, _user: Any
    ) -> None:
        if float(data_out.running_time) >= after and float(data_out.mip_gap) <= limit:
            data_in.user_interrupt = True

    try:
        h.setCallback(_check, None)
        h.startCallback(highspy.cb.HighsCallbackType.kCallbackMipInterrupt)
    except Exception:  # a rule must never break a solve
        _LOGGER.debug("Nimbus #2552: stall rule not installed", exc_info=True)


def _remove_stall_rule(h: Any, problem: LPProblem) -> None:
    """Stop the #2552 interrupt callback `_install_stall_rule` started.
    Leaves the status and solution as they are."""
    if _stall_rule(problem) is None:
        return
    try:
        h.stopCallback(highspy.cb.HighsCallbackType.kCallbackMipInterrupt)
    except Exception:  # a rule must never break a solve
        _LOGGER.debug("Nimbus #2552: stall rule not stopped", exc_info=True)


def _accept_stalled_incumbent(h: Any, problem: LPProblem) -> bool:
    """True when `h` was stopped by the #2552 stall rule holding a feasible
    incumbent within the rule's gap. Read before pinning (as #1805's)."""
    rule = _stall_rule(problem)
    if rule is None or not _stopped_within_gap(h, rule[1]):
        return False
    gap = float(h.getInfo().mip_gap)
    problem.accepted_mip_gap = gap
    _LOGGER.info(
        "Nimbus #2552: main plan kept after %.1f s at mip_gap=%.3g (<= %.3g)",
        float(h.getRunTime()),
        gap,
        rule[1],
    )
    return True


def _pin_binaries_to_current_solution(
    h: highspy.Highs, var_array: list[Any], binary_cols: list[int]
) -> None:
    """Pin every binary column to its CURRENT solved value (whatever
    solve last ran against `h`) and relax it to continuous. Same
    "solve, pin, relax" technique `_solve_highs()` already uses to
    recover meaningful duals on a MIP (see that function's own "Recover
    duals on a MIP" comment) -- factored out here so `_solve_with_
    options()` can call it at the RIGHT point in its own phase sequence
    (see nimbus issue #702's real design finding below), not before any
    phase has run.

    Mutates `h` in place -- returns nothing, matching
    `_solve_with_options()`'s own "mutate the live solver state"
    convention. No-op when `binary_cols` is empty (a pure LP)."""
    if not binary_cols:
        return
    x = _column_values(h, var_array)
    # nimbus issue #773 diagnostic (2026-09-16). Measurement only --
    # nothing about the pinning below changes.
    #
    # 'phase2_pin_resolve' has been observed returning Infeasible, which
    # contradicts this function's own invariant: every binary is pinned to
    # the value the previous solve just returned, so that solution stays
    # feasible by construction and the re-solve should reproduce it.
    # Infeasible means the pinned assignment is NOT the one just found.
    #
    # Two candidates. The rounding below is unconditional, so a value that
    # is not actually near-integral gets snapped anyway -- and against a
    # tight semi-continuous linking constraint (#616's power[t] <=
    # max_power * on[t]) a snapped assignment can genuinely be infeasible.
    # The other candidate was that h.val() returned something other than
    # getSolution()'s point. It can't: highspy's val() reads
    # getSolution().col_value, which `_column_values()` now reads directly
    # (#2199).
    #
    # This separates them for the cost of one max(): a materially
    # off-integral value confirms the rounding path, while crisply integral
    # values point at the read-back path instead. WARNING rather than DEBUG
    # because it stays silent on a healthy solve -- it fires only when the
    # anomaly is genuinely present, and an install logging at WARNING is
    # exactly the one that needs to see it.
    worst_integrality_gap = max(
        (abs(float(x[i]) - round(float(x[i]))) for i in binary_cols),
        default=0.0,
    )
    if worst_integrality_gap > _BINARY_INTEGRALITY_TOLERANCE:
        _LOGGER.warning(
            "Nimbus #773 diag: about to pin %d binaries, but the worst sits "
            "%.3e away from integral (tolerance %.0e). Rounding it anyway is "
            "how a supposedly-identical pin resolve can come back Infeasible "
            "-- see _pin_binaries_to_current_solution().",
            len(binary_cols),
            worst_integrality_gap,
            _BINARY_INTEGRALITY_TOLERANCE,
        )
    for i in binary_cols:
        fixed = float(round(x[i]))
        h.changeColIntegrality(i, highspy.HighsVarType.kContinuous)
        h.changeColBounds(i, fixed, fixed)


def _column_values(h: highspy.Highs, var_array: list[Any]) -> NDArray[np.float64]:
    """Every column's value in the solution just found, in `var_array`'s
    order, from one read of HiGHS's solution.

    `h.val(var)` copies the whole solution on every call (highspy builds
    `getSolution().col_value` each time), so reading n columns one at a time
    cost n full copies: 0.66 s of a 0.88 s joint stochastic solve at 5,400
    columns, and tens of seconds at the ~16,000 a production joint solve has,
    outside HiGHS's time limit (#2199, #2025). The values are the same ones
    `h.val()` returns."""
    col_value = np.asarray(h.getSolution().col_value, dtype=float)
    return col_value[[var.index for var in var_array]]


def _capture_integral_point(h: highspy.Highs) -> list[float] | None:
    """Read the FULL column vector of the solve that just ran against `h`,
    for later use as a MIP start (`_offer_mip_start()`) or an explicit pin
    (`_pin_binaries_to_values()`).

    Reads `h.getSolution().col_value`, the documented accessor for the
    solved point. `h.val()` reads the same array (highspy's own `val()` is
    `getSolution().col_value[index]`), so the two can't disagree after a
    MIP solve; every read now takes the array once (`_column_values()`,
    #2199).

    Returns None rather than raising if the accessor gives nothing usable,
    so every caller can treat a capture as best-effort."""
    try:
        vals = list(h.getSolution().col_value)
    except Exception:  # noqa: BLE001
        return None
    return vals or None


def _offer_mip_start(h: highspy.Highs, col_values: list[float], *, phase: str) -> bool:
    """Offer `col_values` to HiGHS as a starting incumbent for the next
    `run()`. Returns whether HiGHS accepted it.

    nimbus issue #773. This is the measured fix for the phase-2 timeout,
    and the measurement belongs next to the code because it also overturns
    an earlier negative result on the same issue.

    On the real captured failing instance (`nimbus_773_fail_phase2_
    secondary.mps`, 1,412 integer columns of 12,138), at production's own
    60 s per-call limit:

        unseeded, 60 s      Time limit reached, 0 MIP nodes, NO solution
                            -- identical across EIGHT HiGHS option
                            configurations (default, solver=ipm,
                            presolve=off, simplex_strategy=4,
                            mip_heuristic_effort=0.5,
                            mip_detect_symmetry=off, run_crossover=off,
                            simplex_scale_strategy=5). Zero nodes means
                            branch-and-bound never begins: the budget is
                            gone before the search starts, so no option
                            tuning the SEARCH could ever have helped.
        unseeded, 900 s     Optimal, 253.4 s, 1,314,628 iterations,
                            1,017 nodes.
        SEEDED, 60 s        Optimal, 31.0 s, 62,816 iterations, 52 nodes.
        integers pinned     Optimal, 0.2 s (a pure LP -- see
                            `_pin_binaries_to_values()`).

    Same objective to 16 significant figures in every case that reached
    optimal, so this buys time, not a different answer.

    Why a seed is available for free: phase 2's feasible set is phase 1's
    intersected with the primary-bound row, and phase 1's own optimum
    satisfies that row BY CONSTRUCTION -- that is what the row is built
    from. So by the time phase 2 runs, an integer-feasible point for it is
    already in hand, and unseeded phase 2 was spending its entire budget
    failing to rediscover a point the caller was holding.

    This also resolves the one honestly-open half of nimbus issue #999,
    whose warm-start experiment measured no improvement and concluded a
    MIP start does not help here. That experiment seeded the LP
    RELAXATION's optimum, which is FRACTIONAL -- HiGHS must repair it into
    an integer point via a sub-MIP, and on this instance evidently cannot.
    Seeding a genuinely INTEGRAL point is a materially different ask, and
    the two measurements above are 900 s-class failure versus 31 s proven-
    optimal on the same file. #999's result was correct for what it
    tested; the conclusion drawn from it was too broad.

    Best-effort by design: `setSolution()`'s availability and return
    convention vary across highspy builds, and a refused seed must leave a
    solve that would otherwise have worked completely unharmed. A seed
    cannot change WHICH optimum is proven -- it only supplies an upper
    bound -- so declining one is always safe."""
    try:
        seed = highspy.HighsSolution()
        seed.col_value = col_values
        status = h.setSolution(seed)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Nimbus #773: this highspy build would not take a MIP start "
            "for %s (%s: %s) -- solving without one, which is the "
            "pre-#773 behaviour",
            phase,
            type(exc).__name__,
            exc,
        )
        return False
    ok = status is None or status == highspy.HighsStatus.kOk
    _LOGGER.debug(
        "Nimbus #773: offered %s a starting incumbent from phase 1 "
        "(%d columns) -- accepted=%s",
        phase,
        len(col_values),
        ok,
    )
    return ok


def _pin_binaries_to_values(
    h: highspy.Highs, binary_cols: list[int], col_values: list[float]
) -> None:
    """Pin every binary column to its value in `col_values` (an EXPLICITLY
    captured point) and relax it to continuous.

    The sibling of `_pin_binaries_to_current_solution()`, which pins to
    whatever solve last ran against `h`. This one exists for the case
    where that is precisely what must NOT happen: nimbus issue #773's
    phase-2 timeout leaves `h` holding either nothing at all (0 MIP nodes,
    objective inf -- the measured case) or an unproven node relaxation.
    Pinning from there would fix binaries to garbage. Pinning from phase
    1's captured, integer-feasible, primary-optimal point instead is
    well-defined and keeps the architecture's guarantee intact -- see
    `_solve_with_options()`'s own tier-2 comment.

    No-op when `binary_cols` is empty, matching its sibling."""
    if not binary_cols:
        return
    for i in binary_cols:
        fixed = float(round(col_values[i]))
        h.changeColIntegrality(i, highspy.HighsVarType.kContinuous)
        h.changeColBounds(i, fixed, fixed)


def _bisect_boundary(
    lo: float,
    hi: float,
    predicate: Callable[[float], bool],
    *,
    max_steps: int,
    convergence: float,
) -> float:
    """Binary search for the boundary where `predicate` flips True ->
    False. Assumes `predicate(lo)` is True and `predicate(hi)` is
    False. Returns the highest value where predicate still holds.
    Verbatim technique from HAEO's own `network.py::_bisect_boundary()`."""
    for _ in range(max_steps):
        if hi - lo < convergence:
            break
        mid = (lo + hi) / 2
        if predicate(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _calibrate_blend_weight(
    h: highspy.Highs,
    col_indices: NDArray[np.int32],
    primary_vec: NDArray[np.float64],
    secondary_vec: NDArray[np.float64],
    lex_primary_cost: float,
    tolerance: float,
) -> tuple[float, float, bool, str | None]:
    """Find the largest blend weight whose single-solve primary cost
    stays within `tolerance` (relative) of the true lex-optimal primary
    cost, then run one final blended solve at that weight -- so `h`'s
    own live state (duals/reduced costs/ranging read off it afterward)
    reflects a genuine single blended solve, the same guarantee HAEO's
    own implementation gives itself. Adapted directly from that
    project's own `network.py::_calibrate_blend_weight()` -- same log10
    bisection, same one-sided "primary cost must not exceed the lex
    optimum by more than tolerance" acceptance criterion, same
    `_CAL_MARGIN` step-back for robustness against coefficient drift.

    nimbus issue #776: returns `(weight, true_primary_cost,
    min_weight_fallback, fallback_reason)` (the last two are nimbus issue
    #1179's -- see `LPResult.calibration_min_weight_fallback` and
    `LPResult.calibration_fallback_reason`; the reason separates "the probes
    themselves did not solve", where this fallback is a SYMPTOM of an
    already-failing model, from "both probes solved and no weight held the
    primary cost", where the collapsed weight is a candidate cause), not just
    `weight` -- `h.getObjectiveValue()` after the final blended solve
    below is `primary + weight * secondary`, a MIXED-UNIT number (real
    dollar primary cost plus whatever arbitrary scale the secondary/
    tie-break cost happens to use) that is never itself a meaningful
    "total cost" figure, regardless of how carefully `weight` was
    calibrated to protect primary optimality -- calibration only
    bounds how far the blended optimum's PRIMARY cost can drift, it
    says nothing about the secondary term's own absolute magnitude.
    `true_primary_cost` (`primary_vec @` the final blended solution) is
    the real dollar cost of the solution actually being returned, and
    is what `_solve_with_options()`/`_solve_highs()` now report as
    `LPResult.objective` for a CalibratedOptions solve -- see
    `_solve_with_options()`'s own CalibratedOptions branch."""
    if lex_primary_cost == 0.0 and not np.any(primary_vec):
        weight = 1e-3  # safe default -- no primary cost to distort
        blended = primary_vec + weight * secondary_vec
        _set_cost_vector(h, col_indices, blended)
        with _lp_tolerance_matching_mip(h), _timed_lp_call(h, "calibrate_blend_probe"):
            _run(h)
        bl_vals = np.asarray(h.getSolution().col_value)
        # nimbus issue #1179: False -- this branch picks a safe DEFAULT
        # weight (1e-3) because there is no primary cost to distort, which
        # is not the minimum-weight fallback the issue is about.
        return weight, float(primary_vec @ bl_vals), False, None

    abs_tol = max(1e-8, abs(lex_primary_cost) * tolerance)
    min_weight_fallback = False
    fallback_reason: str | None = None

    # nimbus issue #1179: `probe_reasons` records why each end of the bracket
    # was rejected, because "non-optimal probe" and "cost drifted" are the
    # difference between this fallback being a symptom of an already-failing
    # model and being a genuine calibration verdict. Written by the closure,
    # read only if the fallback is actually taken.
    probe_reasons: dict[float, str] = {}

    def _primary_acceptable(log_w: float) -> bool:
        w = 10.0**log_w
        blended = primary_vec + w * secondary_vec
        _set_cost_vector(h, col_indices, blended)
        with (
            _lp_tolerance_matching_mip(h),
            _timed_lp_call(h, "primary_acceptable_probe"),
        ):
            _run(h)
        if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            # The probe did not solve. Nothing about the WEIGHT is implicated
            # -- the model was already failing at this point.
            probe_reasons[log_w] = "probe_not_optimal"
            return False
        bl_vals = np.asarray(h.getSolution().col_value)
        bl_primary_cost = float(primary_vec @ bl_vals)
        if bl_primary_cost <= lex_primary_cost + abs_tol:
            probe_reasons[log_w] = "ok"
            return True
        probe_reasons[log_w] = "cost_not_preserved"
        return False

    lo, hi = _CAL_LOG_LO, _CAL_LOG_HI
    if _primary_acceptable(hi):
        upper = hi
    elif _primary_acceptable(lo):
        upper = _bisect_boundary(
            lo,
            hi,
            _primary_acceptable,
            max_steps=_CAL_MAX_STEPS,
            convergence=_CAL_CONVERGENCE,
        )
    else:
        # nimbus issue #1179, second half: name WHY both ends were rejected.
        # If either end reports `probe_not_optimal`, the model was already
        # failing before a weight was chosen and this fallback is a symptom
        # rather than a cause -- which is the distinction that decides the
        # whole issue, and was previously unrecorded.
        reasons = {probe_reasons.get(hi, "unknown"), probe_reasons.get(lo, "unknown")}
        fallback_reason = (
            "probe_not_optimal"
            if "probe_not_optimal" in reasons
            else "cost_not_preserved"
        )
        _LOGGER.warning(
            "LPProblem.solve(options=CalibratedOptions(...)): no blend weight "
            "preserves primary cost within tolerance (%.2e); using minimum "
            "weight %.2e. Reason: %s (hi=%s, lo=%s) -- `probe_not_optimal` "
            "means the probe solves themselves did not complete, so the model "
            "was ALREADY failing before any weight was chosen and this is a "
            "symptom, not a cause; `cost_not_preserved` means both probes "
            "solved and no weight held the primary cost (nimbus issue #1179)",
            abs_tol,
            10.0**lo,
            fallback_reason,
            probe_reasons.get(hi, "unknown"),
            probe_reasons.get(lo, "unknown"),
        )
        upper = lo
        # nimbus issue #1179: reported back on LPResult so a failing cycle
        # can name this, instead of leaving the warning above and the
        # failure warning correlated only by timestamp-second.
        min_weight_fallback = True

    weight_log = max(lo, upper - _CAL_MARGIN)
    weight = 10.0**weight_log

    blended = primary_vec + weight * secondary_vec
    _set_cost_vector(h, col_indices, blended)
    with _lp_tolerance_matching_mip(h), _timed_lp_call(h, "calibrate_blend_final"):
        _run(h)
    bl_vals = np.asarray(h.getSolution().col_value)
    return (
        weight,
        float(primary_vec @ bl_vals),
        min_weight_fallback,
        fallback_reason if min_weight_fallback else None,
    )


def _solve_with_options(
    h: highspy.Highs,
    var_array: list[Any],
    col_indices: NDArray[np.int32],
    problem: LPProblem,
    options: SolveOptions,
    binary_cols: list[int],
) -> tuple[list[str], float | None, bool, str | None, float | None]:
    """Runs the real phased/blended/calibrated solve against an ALREADY
    fully-constructed HiGHS model (every variable/constraint already
    added by `_solve_highs()`) -- mutates `h`'s own live state so the
    existing post-solve reading code (duals, reduced costs, ranging,
    keep_basis) in `_solve_highs()` works completely unchanged
    regardless of which mode ran. Direct, adapted port of HAEO's own
    `network.py::optimize()`/`_solve_lex()`/`_solve_blended()` dispatch
    -- see this module's own top-of-file comment for the full
    architecture and the deliberate scope cuts versus that source.

    Returns `(extra_row_names, objective_override,
    calibration_min_weight_fallback, calibration_fallback_reason)` -- the
    last two are #1179's diagnostics, see `LPResult`'s own fields.
    `extra_row_names`
    is the names of any EXTRA constraint rows this function added to
    `h` beyond the caller's own -- unlike HAEO (which has no equivalent
    concern), `_solve_highs()` builds a `row_names` list that must stay
    in exact 1:1 order with `h`'s own rows for its `duals` dict
    extraction (`zip(row_names, solution.row_dual, strict=True)`) -- a
    lex-phase constraint row that isn't accounted for there would
    silently break that zip. Empty for `BlendedOptions` (adds no rows
    at all).

    `objective_override` (nimbus issue #776) is `None` for
    `BlendedOptions`/`LexOptions` -- both leave `h`'s own live cost
    vector set to something whose objective value IS the real dollar
    total (Blended's own single blended cost by design; Lex's own
    phase-3 restore to primary-only before its final solve) --
    `_solve_highs()` keeps reading `h.getObjectiveValue()` directly for
    those, unchanged. `CalibratedOptions` is the one path where this
    isn't true: the function's own final action is a blended solve
    (needed so `h`'s live basis/duals reflect a genuine single solve at
    the calibrated weight), and that solve's own objective value is
    `primary + weight * secondary` -- a mixed-unit number, since
    calibration only bounds how far the blended optimum's PRIMARY cost
    can drift from lex-optimal, it says nothing about the secondary
    term's own absolute scale. Reporting that mixed value as `.objective`
    (and therefore as `Plan.total_cost`) silently inflated the real
    dollar cost by whatever the secondary term happened to contribute --
    confirmed live on #776 (~$1295 of a reported $1335 was this
    contribution, misattributed downstream to `terminal_value_credit`
    since that figure is computed as a residual against `total_cost`,
    see `solver_writer.py::cost_breakdown()`'s own docstring). Fixed by
    returning the REAL primary-only cost of the actual final solution
    (`_calibrate_blend_weight()`'s own `true_primary_cost`) here instead,
    so `_solve_highs()` can substitute it for `h.getObjectiveValue()`
    without needing a second, solution-changing re-solve the way Lex's
    own phase-3 restore does.

    Deliberately does NOT call `h.clearLinearObjectives()` the way
    HAEO's own `_solve_lex()`/`_solve_blended()` do at their start --
    that exists there to clear a PERSISTENT solver instance's prior
    objective between repeated calls over a `Network`'s lifetime.
    Nimbus's own `_solve_highs()` builds a brand-new `highspy.Highs()`
    for every single call (no persistent reuse), so there is no prior
    objective state to clear, and `_set_cost_vector()`'s own
    `changeColsCost` call already overwrites every column each time
    it's used regardless.

    `binary_cols` (nimbus issue #702): when non-empty, EVERY solve this
    function performs up to and including the phase that fixes the real
    binary assignment (see below) keeps integrality ACTIVE -- a genuine
    branch-and-bound pass, not a pre-pinned LP. This was a real, wrong
    first design tried for #702: pinning binaries to a PRIMARY-ONLY MIP
    solve's own result BEFORE any secondary cost is read seemed safe
    (never overrides a real primary difference), but empirically
    neuters any tie-break whose only expression is via which binaries
    get chosen -- confirmed directly on a real adequacy-load scenario
    where multiple binary assignments tie on true primary cost:
    `adequacy_earliness_budget_kw`'s own secondary cost, which should
    prefer the EARLIEST tied assignment, had no continuous variable
    left free to express that preference once the binaries were already
    locked in by a solve that never looked at it -- the result landed
    on an ARBITRARY (in this case the LATEST) tied assignment instead,
    a real regression versus this project's own pre-#702 MIP fallback
    behavior (which bakes the same preference directly into primary and
    reliably prefers early). The fix: keep integrality active through
    phase 2 as well (secondary, hard-constrained not to worsen primary)
    -- a real second branch-and-bound pass, letting the binary
    assignment move freely among every PRIMARY-tied integer solution to
    find the one that also minimizes secondary. Only once that real
    tie-break has happened is the (now correctly chosen) binary
    assignment pinned and relaxed, via `_pin_binaries_to_current_
    solution()`, so any further phase (Lex's epsilon-restore, or
    Calibrated's blend-weight search) sees a genuine LP -- same
    reasoning as before, just moved to the right point in the sequence.
    `BlendedOptions` needs no separate phase for this: a single MIP
    solve on the blended objective directly already lets the binary
    respond to secondary cost the same way a continuous variable would,
    since there's no separate hard-constrained phase to sequence around
    at all -- pinning still happens immediately after, purely so `h`'s
    own live state carries genuine LP duals rather than raw branch-and-
    bound output.

    Two full branch-and-bound passes (plus whatever Lex/Calibrated need
    afterward) is real, understood extra solve cost versus the single
    MIP solve `options=None` performs -- accepted for now given every
    real MIP this project solves today is small (a handful of adequacy
    loads' own on/off + start binaries, see #616), well within
    `DEFAULT_TIME_LIMIT_SECONDS`'s per-call budget; worth revisiting if
    a much larger real MIP ever appears in practice."""
    primary_vec = _dense_cost_vector(problem, problem._cost)
    secondary_vec = _dense_cost_vector(problem, problem._secondary_cost)

    if isinstance(options, BlendedOptions):
        blended = primary_vec + options.blend_weight * secondary_vec
        _set_cost_vector(h, col_indices, blended)
        with _timed_lp_call(
            h,
            "options_blended",
            n_vars=problem.n_variables,
            n_binary=len(binary_cols),
        ):
            _run(h)
        accepted_timed_out_incumbent = _accept_timed_out_incumbent(h, problem)
        _pin_binaries_to_current_solution(h, var_array, binary_cols)
        if binary_cols:
            if accepted_timed_out_incumbent:
                # The time limit counts every run on `h`, so without this
                # the pinned LP below starts already out of time (#1805).
                h.setOptionValue("time_limit", h.getRunTime() + PIN_REFRESH_SECONDS)
            # Refresh h's own live state on the now-continuous, pinned
            # problem -- same point as _ensure_optimal_value() would
            # make, but a blended-cost solve's result is never checked
            # against any acceptance criterion the way Lex/Calibrated's
            # own phases are, so a plain re-run is enough here.
            with _timed_lp_call(
                h,
                "options_blended_pin_refresh",
                n_vars=problem.n_variables,
                n_binary=len(binary_cols),
            ):
                _run(h)
        # nimbus #1179: no calibration ran on this path, so there is no
        # weight to report -- None, matching the two sibling fields.
        return [], None, False, None, None

    # LexOptions and CalibratedOptions both start with the same phase 1
    # + phase 2: minimize primary alone, then minimize secondary with
    # primary HARD-constrained not to get worse than its own phase-1
    # optimum -- the real guarantee this whole architecture exists for
    # (secondary can never override a real price signal, not even by an
    # epsilon). Both phases keep integrality active when binary_cols is
    # non-empty (see this function's own docstring) -- phase 2 is a
    # real second branch-and-bound pass specifically so the binary
    # assignment itself can respond to secondary cost among every
    # primary-tied integer solution, not just whichever one phase 1
    # happened to find first.
    _set_cost_vector(h, col_indices, primary_vec)
    primary_value = _ensure_optimal_value(
        h, phase="phase1_primary", problem=problem, binary_cols=binary_cols
    )

    # nimbus issue #773: capture phase 1's own solved point while it is
    # still the live one. On a MIP this is an INTEGER-FEASIBLE, PRIMARY-
    # OPTIMAL point, and it is feasible for phase 2 by construction (see
    # `_offer_mip_start()`'s own docstring for the measurement, and for
    # why unseeded phase 2 was spending its whole budget rediscovering
    # it). Used twice below: as phase 2's starting incumbent, and -- if
    # phase 2 still cannot finish -- as the explicit pin for a tier-2
    # pure-LP phase 2.
    #
    # Costs one accessor call, and only on the MIP path.
    phase1_point = _capture_integral_point(h) if binary_cols else None

    # nimbus issue #773: the bound carries a NUMERICAL slack, not an
    # economic one.
    #
    # Observed live: `phase2_secondary` returned `Infeasible` on a cycle
    # where `phase1_primary` had just returned `Optimal` (0.9s, 1906
    # iterations). That is a contradiction -- phase 2's feasible set is
    # phase 1's intersected with this very row, and phase 1's own
    # optimum satisfies it by construction, so phase 2 cannot be empty.
    #
    # Unless the bound excludes that optimum, which is exactly what
    # using it verbatim does. `primary_value` is the objective value
    # HiGHS REPORTS; the row activity HiGHS then recomputes from
    # `primary_expr` sums ~12k float terms independently. The two agree
    # only to rounding, and if the recomputed activity lands above
    # `primary_value` by more than the feasibility tolerance, the
    # phase-1 point is cut off by its own bound. Classic lexicographic
    # implementation pitfall: never use an exact optimum as a hard
    # bound.
    #
    # THE ARCHITECTURE'S GUARANTEE IS UNCHANGED. This function's own
    # docstring commits to secondary never overriding a real price
    # signal "not even by an epsilon", and that still holds: the slack
    # below is the solver's own primal feasibility tolerance made
    # explicit -- on the order of 1e-7 DOLLARS, a ten-millionth of a
    # cent. It is not a price and cannot express one. What it buys is
    # that "equal primary cost" means equal to within the precision the
    # solver actually computes in, rather than to a bit pattern.
    #
    # Same shape as the epsilon this file already applies on the
    # SECONDARY side in LexOptions phase 3 (`max(1e-6, abs(secondary_
    # value) * 1e-6)`), and deliberately far tighter than it.
    tie_slack = max(
        _LEX_PRIMARY_TIE_ABS_SLACK,
        abs(primary_value) * _LEX_PRIMARY_TIE_REL_SLACK,
    )
    # #1837 (found by a property on small random LPs): when every primary
    # coefficient sits at or below HiGHS's smallest matrix value (~1e-9),
    # HiGHS refuses this row and highspy raises a bare Exception. That
    # escaped `solve()`, where every other phase failure becomes the plain
    # single-objective fallback below. Raised as ValueError, it takes that
    # same path: the primary optimum, without the tie-breaks, for this cycle.
    try:
        _add_row(
            h,
            enumerate(primary_vec),
            -highspy.kHighsInf,
            primary_value - _dropped_contribution(h, primary_vec) + tie_slack,
        )
    except Exception as err:  # highspy raises a bare Exception here
        msg = f"lexicographic primary bound row refused by HiGHS: {err}"
        raise ValueError(msg) from err
    extra_row_names = ["_lex_primary_le_optimum"]
    try:
        primary_bound_row: int | None = int(h.getNumRow()) - 1
    except Exception:  # the retry is optional (#2545)
        _LOGGER.debug("Nimbus #2545: no row count; no pinned retry", exc_info=True)
        primary_bound_row = None
    _set_cost_vector(h, col_indices, secondary_vec)

    # nimbus issue #773, tier 1: hand phase 2 phase 1's integral point as
    # a starting incumbent. Measured 900 s-class failure -> 31 s proven-
    # optimal on the real captured instance, same objective to 16
    # significant figures. See `_offer_mip_start()`.
    #
    # This does NOT weaken #702's tie-break guarantee. A MIP start only
    # supplies an upper bound; the solve still proves optimality, so phase
    # 2 still finds the genuine secondary optimum among every primary-tied
    # integer solution. What changes is only how long it takes to get
    # there.
    budget: _Phase2Budget | None = None
    if binary_cols and phase1_point is not None:
        _offer_mip_start(h, phase1_point, phase="phase2_secondary")
        budget = _Phase2Budget(h)

    try:
        if binary_cols:
            secondary_value = _ensure_optimal_value(
                h,
                phase="phase2_secondary",
                problem=problem,
                binary_cols=binary_cols,
            )
        else:
            secondary_value = _lp_tie_break(h, problem, primary_bound_row)
    except _Phase2BudgetSpent:
        # Budget spent: finish the tie-break as an LP on the better of
        # phase 1's switch choices and the best phase 2 had found. Both
        # satisfy the primary-bound row, so the cost is unchanged.
        assert budget is not None and phase1_point is not None
        incumbent = _feasible_incumbent(h)
        budget.restore()
        candidates = [phase1_point] + ([incumbent] if incumbent is not None else [])
        secondary_value = _best_pinned_tie_break(
            h, binary_cols, candidates, problem, bound_row=primary_bound_row
        )
        _LOGGER.debug(
            "Nimbus: phase 2's tie-break used its %g s budget; finished as "
            "an LP on %d candidate switch assignment(s), cost unchanged",
            PHASE2_SECONDARY_BUDGET_SECONDS,
            len(candidates),
        )
    except ValueError:
        if budget is not None:
            budget.restore()
        # nimbus issue #773, tier 2. Before this, a phase-2 failure fell
        # straight off a cliff: the caller caught the ValueError and
        # re-solved the whole problem single-objective, discarding the
        # secondary channel ENTIRELY for that cycle -- all four tie-break
        # mechanisms routed through it (proximal/smoothness weights,
        # adequacy/battery earliness budgets) -- plus a 5-minute cooldown
        # during which every subsequent cycle also went without them.
        #
        # There is a middle tier, and it is this project's OWN pre-#702
        # behaviour: pin the binaries to phase 1's assignment and solve
        # phase 2 as a pure LP. Measured at 0.2 s on the very instance
        # where the MIP could not finish in 900 s.
        #
        # What it keeps: the primary guarantee, exactly. Phase 1's point
        # is integer-feasible and satisfies the primary-bound row by
        # construction, so this LP is non-empty and every solution in it
        # is primary-optimal to within `tie_slack`. Secondary is then
        # genuinely minimized over the continuous variables.
        #
        # What it costs, stated honestly: the binary assignment can no
        # longer move among primary-tied integer solutions, so a tie-break
        # whose ONLY expression is via WHICH binaries get chosen lands on
        # phase 1's arbitrary choice rather than the secondary-best one.
        # That is the exact regression #702 was filed to fix, which is why
        # this is tier 2 and not the default -- but the honest comparison
        # is not against tier 1, which just failed. It is against the
        # fallback, which loses the secondary channel altogether. A
        # continuous tie-break preserved beats every tie-break discarded.
        #
        # Pinned from the EXPLICIT capture, never from `h`'s live state: a
        # timed-out phase 2 holds either no solution at all (the measured
        # case -- 0 nodes, objective inf) or an unproven node relaxation.
        # See `_pin_binaries_to_values()`.
        if not binary_cols or phase1_point is None:
            raise
        _LOGGER.warning(
            "Nimbus #773: phase2_secondary could not reach optimal even "
            "with phase 1's own point as a starting incumbent (%d "
            "binaries, %d variables) -- pinning phase 1's binary "
            "assignment and solving phase 2 as a pure LP instead. Primary "
            "cost is unaffected and the secondary tie-break is kept for "
            "every continuous variable; only a tie-break expressed purely "
            "through WHICH binaries are chosen is lost this cycle (nimbus "
            "issue #702). A real quality cost, and strictly smaller than "
            "the single-objective fallback it replaces.",
            len(binary_cols),
            problem.n_variables,
        )
        secondary_value = _best_pinned_tie_break(
            h, binary_cols, [phase1_point], problem, bound_row=primary_bound_row
        )
    finally:
        # Whatever leaves phase 2 -- including an exception neither handler
        # above catches (HiGHS can raise a bare Exception) -- the per-thread
        # budget flag is cleared, or a later solve on this reused executor
        # thread would read it as budgeted (Mark Purcell's review of #2010;
        # the same try/finally discipline as _phase_breakdown()). restore()
        # is idempotent: the handlers above restore earlier, before their
        # pinned LPs need the fresh window.
        if budget is not None:
            budget.restore()

    # nimbus issue #702: the real binary assignment is now decided --
    # phase 2's own (possibly MIP) solve just chose, among every
    # PRIMARY-tied integer solution, the one that also minimizes
    # secondary. Pin it now so every phase from here on (Lex's epsilon
    # restore, or Calibrated's blend-weight search) operates on a
    # genuine LP.
    _pin_binaries_to_current_solution(h, var_array, binary_cols)
    if binary_cols:
        # Re-solve (now a pure LP) so h's own live state -- read by the
        # phases below, and by _solve_highs()'s own duals/ranging
        # extraction afterward -- reflects a genuine LP result at this
        # exact point, not raw branch-and-bound internals. Pinning
        # fixed every binary to the value it already held, so this
        # reproduces the identical solution; the point is a clean solve
        # record, not a different answer.
        _set_cost_vector(h, col_indices, secondary_vec)
        # nimbus issue #773: under the tolerance the pinned solution was
        # actually accepted under -- see _lp_tolerance_matching_mip().
        with _lp_tolerance_matching_mip(h):
            _ensure_optimal_value(
                h, phase="phase2_pin_resolve", problem=problem, binary_cols=binary_cols
            )

    if isinstance(options, LexOptions):
        # Phase 3: re-minimize primary with a tiny relative epsilon
        # slack on secondary -- restores clean primary duals/reduced
        # costs without perturbing the phase-2 point. HAEO's own
        # reasoning, ported verbatim.
        epsilon = max(1e-6, abs(secondary_value) * 1e-6)
        _add_row(
            h,
            enumerate(secondary_vec),
            -highspy.kHighsInf,
            secondary_value - _dropped_contribution(h, secondary_vec) + epsilon,
        )
        extra_row_names.append("_lex_secondary_le_optimum")
        _set_cost_vector(h, col_indices, primary_vec)
        # nimbus issue #773: phase 3 is the SECOND pinned LP re-solve, not
        # a fresh one -- _pin_binaries_to_current_solution() above fixed
        # every binary to a value branch-and-bound accepted under
        # mip_feasibility_tolerance, and this asks a pure LP to reproduce
        # it under the ten-times-tighter primal_feasibility_tolerance.
        # Same band, same failure. See _lp_tolerance_matching_mip().
        with _lp_tolerance_matching_mip(h):
            _ensure_optimal_value(
                h, phase="phase3_lex_restore", problem=problem, binary_cols=binary_cols
            )
        # nimbus #1179: the lex-restore path runs no calibration either.
        return extra_row_names, None, False, None, None

    # CalibratedOptions: h's own live basis already sits at the phase-2
    # (true lex) optimum -- read it off directly rather than re-solving,
    # then search for a safe blend weight and do one final blended solve.
    lex_values = np.asarray(h.getSolution().col_value)
    lex_primary_cost = float(primary_vec @ lex_values)
    (
        # nimbus #1179: was `_`. This is the weight the final blended solve
        # actually ran at -- the field that tells a failed cycle apart from a
        # healthy one, rather than inferring it from a shared log second.
        calibration_weight_used,
        true_primary_cost,
        min_weight_fallback,
        calibration_fallback_reason,
    ) = _calibrate_blend_weight(
        h,
        col_indices,
        primary_vec,
        secondary_vec,
        lex_primary_cost,
        options.calibration_tolerance,
    )
    # nimbus issue #776: `h`'s own live objective right now is the final
    # blended solve's `primary + weight * secondary` -- a mixed-unit
    # number, not a real dollar total (see this function's own
    # docstring). `true_primary_cost` is the actual solution's real
    # primary-only cost; `_solve_highs()` substitutes it for
    # `h.getObjectiveValue()` rather than reporting the blended figure.
    return (
        extra_row_names,
        true_primary_cost,
        min_weight_fallback,
        calibration_fallback_reason,
        calibration_weight_used,
    )


_UNKNOWN_RETRY_NOTED: set[str] = set()
#: nimbus #1360: Unknown retries this process, and how many ended optimal.
#: Published in `solve_diagnostics` beside `solver_failures`, because a
#: rescued solve is not a failure and its one WARNING per process is lost at
#: the next restart. A calibrated solve whose plain fallback also returns
#: Unknown and is rescued by the interior-point retry counts twice.
UNKNOWN_RETRIES: dict[str, int] = {"attempted": 0, "recovered": 0}


def _note_unknown_retry(how: str) -> None:
    """One WARNING per retry kind per process (nimbus #1360); every retry is
    counted in `UNKNOWN_RETRIES`.

    A `quiet_diagnostics` problem (the stochastic joint solve, #1797) is
    neither counted nor logged: these counters are the LIVE solve's, and
    `solve_diagnostics` publishes them as such."""
    if _diagnostics_quiet():
        return
    UNKNOWN_RETRIES["attempted"] += 1
    if how in _UNKNOWN_RETRY_NOTED:
        return
    _UNKNOWN_RETRY_NOTED.add(how)
    _LOGGER.warning(
        "Nimbus #1360: HiGHS returned Unknown; retrying with a %s before "
        "keeping the previous plan (logged once)",
        how,
    )


def _retry_unknown_with_ipm(h: Any, how: str = "interior-point solve") -> Any:
    """Re-run `h` once with HiGHS's interior-point solver after an Unknown
    status, and return the new model status (nimbus #1360). The options are
    restored afterwards whatever the outcome, so a later solve on a reused
    handle starts from the same settings as before."""
    _note_unknown_retry(how)
    try:
        h.setOptionValue("solver", "ipm")
        h.setOptionValue("run_crossover", "on")
        h.clearSolver()
        with _timed_lp_call(h, "unknown_retry_ipm"):
            _run(h)
        return h.getModelStatus()
    finally:
        h.setOptionValue("solver", "choose")


# HiGHS's `small_matrix_value`: a matrix entry at or below it is dropped with
# a warning, and highspy 1.15's `addConstr` turns that warning into an
# exception raised AFTER the row is added (HAEO #501/#511). A single float-noise
# coefficient in any row did it. Rows are therefore added through `addRow`,
# with those entries dropped first: the model HiGHS would have built anyway.
_HIGHS_SMALL_MATRIX_VALUE = 1e-9


def _add_row(
    h: Any, terms: Iterable[tuple[int, float]], lower: float, upper: float
) -> None:
    """Add one row over (column, coefficient) pairs, dropping coefficients at
    or below `_HIGHS_SMALL_MATRIX_VALUE` in magnitude. An empty row is still
    added, so its bounds keep their meaning and row order is unchanged."""
    kept = [(i, float(c)) for i, c in terms if abs(c) > _HIGHS_SMALL_MATRIX_VALUE]
    status = h.addRow(
        lower,
        upper,
        len(kept),
        np.array([i for i, _ in kept], dtype=np.int32),
        np.array([c for _, c in kept], dtype=np.float64),
    )
    # HiGHS drops at or below 1e-9 (measured on highspy 1.15.1: exactly 1e-9
    # warns), hence `>` above; HAEO #511 keeps `>= 1e-9`. A warning can no
    # longer come from a coefficient; an error is a real refusal.
    if status == highspy.HighsStatus.kError:
        msg = f"HiGHS refused a row ({len(kept)} terms, bounds {lower}..{upper})"
        raise ValueError(msg)


def _dropped_contribution(h: Any, vec: Any) -> float:
    """The objective contribution, at `h`'s current solution, of the entries
    `_add_row` would drop from `vec`. A bound row built without them must
    shift its right-hand side by this much, or it can cut off the very point
    it was built from."""
    small = np.abs(vec) <= _HIGHS_SMALL_MATRIX_VALUE
    if not np.any(small & (vec != 0.0)):
        return 0.0
    x = np.asarray(h.getSolution().col_value, dtype=np.float64)
    return float(np.dot(np.where(small, vec, 0.0), x))


def _solve_highs(
    problem: LPProblem,
    *,
    ranging: bool = False,
    keep_basis: bool = False,
    options: SolveOptions | None = None,
) -> LPResult:
    """Translate an LPProblem into a highspy model, solve it, and translate
    the result back. See this module's own docstring for why highspy
    (not a from-scratch simplex) is the real solver backend here.

    `ranging` (nimbus issue #490): see LPProblem.solve()'s own docstring.
    `keep_basis` (nimbus issue #494): see LPProblem.solve()'s own docstring.
    `options` (nimbus issue #696): see LPProblem.solve()'s own docstring.
    """
    n = problem.n_variables
    if n == 0:
        return LPResult(status="optimal", x=np.zeros(0), objective=0.0, iterations=0)

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    # nimbus issue #356 (Mark Purcell): no time limit was ever set, so a
    # genuinely pathological problem (e.g. a MIP -- see issue #238's own
    # binary-variable groundwork -- that branch-and-bound can't close
    # quickly) could block indefinitely. This runs on HA's own shared
    # executor thread pool (solver_writer.py's `hass.async_add_executor_
    # job()`), a limited, shared resource -- an unbounded solve there
    # doesn't just delay one solve cycle, it can starve whatever else HA
    # is trying to run on that same pool. Every real solve this project
    # has ever measured completes in well under a second even at full
    # production scale (~4000 variables, ~1500 constraints, per this
    # module's own docstring) -- 60s is generous headroom for a
    # legitimately large problem, while still bounding a genuinely stuck
    # solve to a small fraction of even the fastest solve cadence this
    # project runs (the native runtime's own 1-minute timer).
    h.setOptionValue(
        "time_limit",
        DEFAULT_TIME_LIMIT_SECONDS
        if problem.time_limit_seconds is None
        else float(problem.time_limit_seconds),
    )

    # Real, confirmed live (2026-08-18): highspy's own batched
    # addVariables(n, lb=array, ub=array) form REJECTS per-variable array
    # bounds ("Invalid parameter") -- only a single shared scalar bound
    # across all n variables works there (exactly HAEO's own usage
    # pattern -- node.py's `solver.addVariables(n, lb=0, ...)`, where
    # every one of those n variables genuinely does share the same
    # bound). Nimbus's own variables have real per-variable bounds
    # (different max_charge_kw per battery, a real nonzero lb on SoC,
    # etc.), so this adds one at a time instead -- confirmed via a real
    # timing test at production scale (~4000 variables) that this loop
    # costs ~0.05s, nowhere near a real bottleneck at this problem size.
    var_array: list[Any] = []
    for i in range(n):
        lb = problem._lb[i]
        ub = problem._ub[i]
        highs_lb = -highspy.kHighsInf if lb == float("-inf") else lb
        highs_ub = highspy.kHighsInf if ub == float("inf") else ub
        var_array.append(h.addVariable(lb=highs_lb, ub=highs_ub))

    # Integrality (2026-08-27, nimbus issue #238). Applied AFTER every
    # column exists so the column indices here match insertion order
    # exactly -- same ordering guarantee row_names below relies on.
    # problem._binary is all-False for every pre-existing caller, so this
    # loop is a no-op and the solve below stays the identical single
    # simplex run it has always been.
    binary_cols = [i for i in range(n) if problem._binary[i]]
    for i in binary_cols:
        h.changeColIntegrality(i, highspy.HighsVarType.kInteger)

    # Row names, built in the EXACT same order rows are added below (ub
    # rows first, then eq rows) -- this order is what h.getSolution().
    # row_dual is indexed by, so it must match precisely or a dual value
    # would silently get attributed to the wrong constraint. Auto-named
    # per-list (ub_0, ub_1, ... / eq_0, eq_1, ...) rather than one global
    # counter, so names stay stable/predictable regardless of how many of
    # each kind exist.
    row_names: list[str] = [
        given or f"ub_{i}" for i, given in enumerate(problem._ub_row_names)
    ] + [given or f"eq_{i}" for i, given in enumerate(problem._eq_row_names)]

    index = problem._var_index
    for terms, rhs in problem._ub_rows:
        _add_row(
            h,
            ((index[name], coef) for name, coef in terms.items()),
            -highspy.kHighsInf,
            rhs,
        )
    for terms, rhs in problem._eq_rows:
        _add_row(h, ((index[name], coef) for name, coef in terms.items()), rhs, rhs)

    extra_row_names: list[str] = []
    objective_override: float | None = None
    # nimbus issue #1179: False unless the CalibratedOptions path below
    # actually takes the minimum-weight fallback. Initialised here, with
    # the other pre-branch defaults, so every LPResult return below can
    # carry it regardless of which solve path ran (options=None and the
    # #773 ValueError fallback both leave it False, which is correct --
    # neither calibrates).
    calibration_min_weight_fallback = False
    # nimbus #1179 -- None means no calibration ran this solve.
    calibration_weight_used: float | None = None
    # nimbus issue #1179, second half: initialised alongside the bool for the
    # same reason -- every LPResult return below carries it whichever solve
    # path ran, and None is the honest value on the paths that never
    # calibrate.
    calibration_fallback_reason: str | None = None
    if options is None:
        # Dense-style cost expression (every variable, defaulting missing
        # entries to 0.0) -- matches the old from-scratch solver's own
        # `phase2_cost = np.zeros(...)` convention, and guarantees the qsum
        # generator always has n >= 1 terms (n == 0 already returned above),
        # never an empty one, regardless of whether ANY set_cost() call was
        # ever actually made for this particular problem. Byte-identical to
        # this module's pre-#696 behavior -- `_secondary_cost` is never
        # even read on this path.
        cost_expr = highspy.Highs.qsum(
            problem._cost.get(name, 0.0) * var_array[i]
            for i, name in enumerate(problem._var_names)
        )
        if binary_cols:
            _install_stall_rule(h, problem)
        try:
            stall = _stall_rule(problem) if binary_cols else None
            with _timed_lp_call(
                h,
                "primary_minimize",
                n_vars=n,
                n_binary=len(binary_cols),
                stall_accept_gap=stall[1] if stall else None,
            ):
                _bound_by_wall_deadline(h)
                h.minimize(cost_expr)
        finally:
            # The rule is for this run only: the pinned-LP refresh after it
            # (and any later run on `h`) goes without it.
            if binary_cols:
                _remove_stall_rule(h, problem)
    else:
        col_indices = np.arange(n, dtype=np.int32)
        # nimbus issue #702 (#696's own tracked MIP follow-up):
        # binary_cols passed straight through -- _solve_with_options()
        # itself now handles a MIP's own binary pinning at the RIGHT
        # point in its phase sequence (see that function's own
        # docstring for the real design finding that drove this). Empty
        # for every non-MIP caller, so this stays a zero-cost pass-
        # through on the pre-#702 path.
        #
        # nimbus issue #773: an intermediate lex/calibration PHASE
        # (_ensure_optimal_value, above) occasionally fails to reach
        # optimal on real production data -- confirmed independently on
        # two real installs, byte-identical traceback, two distinct
        # HiGHS-internal signatures (an instant presolve rejection with
        # zero simplex iterations, and a genuine time-limit/search
        # difficulty on a large MIP), root cause not yet found despite
        # extensive randomized-MIP reproduction attempts. Before this
        # fix, that ValueError propagated straight out of build_plan()
        # UNCAUGHT -- unlike the final solve's own non-optimal result
        # (handled gracefully via _infeasible_plan() a few lines below
        # in network.py), an intermediate-phase failure crashed the
        # whole solve cycle, taking sensor.nimbus_solver_battery_
        # forecast and sensor.nimbus_offer_curve fully `unavailable`
        # for several minutes on a real household (see #773's own
        # comment thread for that live severity finding).
        #
        # The fix does not (yet) resolve WHY a phase fails -- nobody has
        # a repro -- but it stops that failure from taking dispatch down
        # at all: fall back to a plain, single-objective solve (the path
        # every report agrees "solves fine most of the time") for this
        # one cycle only. The four tie-break mechanisms routed through
        # the secondary channel (proximal/smoothness weights, adequacy/
        # battery earliness budgets) are skipped for this cycle -- a
        # real, honest quality cost, but strictly better than no plan at
        # all. `_ensure_optimal_value()` has already logged a full
        # HiGHS diagnostic ERROR line for the failing phase before this
        # ever runs, so no diagnostic detail is lost by falling back.
        #
        # nimbus issue #773 follow-up (2026-09-13): a failure here used
        # to mean "the next solve cycle retries the full phased solve
        # normally" -- fine for a genuinely transient blip, but a real
        # devhub incident confirmed the SAME phase failing 14 times in
        # under 8 minutes on the same install, each attempt burning a
        # full ~4-minute MIP solve before falling back here, which
        # starved HA's own executor threads badly enough to fail live
        # backups and degrade the whole instance. `_lex_calibration_
        # failed_until` (module-level, see its own comment above) now
        # gates the NEXT attempt: skip the expensive phased path
        # entirely for a real cooldown window after a failure, instead
        # of re-attempting (and re-failing, the same expensive way)
        # every single cycle.
        global _lex_calibration_failed_until
        now = time.monotonic()
        # A BlendedOptions solve has no phases, so the phased path's cooldown
        # has nothing to protect; gating it here silently turned the
        # stochastic joint solve (#1797, its only user) into a primary-only
        # solve still reported as "blended".
        if now < _lex_calibration_failed_until and not isinstance(
            options, BlendedOptions
        ):
            _LOGGER.debug(
                "Nimbus #773: skipping the phased lex/calibration solve "
                "-- still within the %.0fs cooldown after a recent phase "
                "failure (retrying again in %.0fs)",
                _LEX_CALIBRATION_COOLDOWN_S,
                _lex_calibration_failed_until - now,
            )
            return _solve_highs(
                problem, ranging=ranging, keep_basis=keep_basis, options=None
            )
        try:
            # nimbus issue #773: collect every phase of this one solve so
            # a slow phase is reported next to the fast ones it should be
            # compared against, rather than alone. Wrapped here rather
            # than inside _solve_with_options() so the breakdown also
            # covers a phase that raises -- which is the case most worth
            # seeing the rest of the sequence for.
            with _phase_breakdown():
                (
                    extra_row_names,
                    objective_override,
                    calibration_min_weight_fallback,
                    calibration_fallback_reason,
                    calibration_weight_used,
                ) = _solve_with_options(
                    h, var_array, col_indices, problem, options, binary_cols
                )
        except ValueError:
            if not _diagnostics_quiet():
                _lex_calibration_failed_until = (
                    time.monotonic() + _LEX_CALIBRATION_COOLDOWN_S
                )
            (_LOGGER.debug if _diagnostics_quiet() else _LOGGER.warning)(
                "Nimbus #773: an intermediate lex/calibration phase failed "
                "to reach optimal this cycle (see the ERROR line just above "
                "for full HiGHS diagnostic detail) -- falling back to a "
                "plain single-objective solve so dispatch doesn't go "
                "unavailable. The calibrated/lex tie-break guarantee is "
                "skipped for this cycle, and the full phased solve won't "
                "be re-attempted for another %.0fs -- a deterministic "
                "failure would otherwise re-fail the same expensive way "
                "every cycle (confirmed live, a real devhub incident).",
                _LEX_CALIBRATION_COOLDOWN_S,
            )
            return _solve_highs(
                problem, ranging=ranging, keep_basis=keep_basis, options=None
            )

    # nimbus issue #696: a lex/calibrated phase adds real extra
    # constraint ROWS to `h` beyond the caller's own (see
    # `_solve_with_options()`'s own docstring) -- appended here, in the
    # same order they were added to `h`, so `row_names` stays in exact
    # 1:1 order with `h`'s own rows for the duals extraction below.
    # Empty for options=None and for BlendedOptions, so this is a
    # no-op on every pre-#696 path.
    row_names = row_names + extra_row_names

    # nimbus issue #490: on any non-optimal status below, ranging_valid
    # is False (not None) whenever ranging was actually requested -- the
    # caller asked, and the honest answer is "no, this model isn't in a
    # state ranging is meaningful for". None (the default) is reserved
    # for "never asked".
    _ranging_valid_on_non_optimal = False if ranging else None

    status = h.getModelStatus()
    # nimbus #1360 (a tester's install, 11 Oct 2026): HiGHS returned
    # "Unknown" 169 times in three hours -- about 100 simplex iterations, a
    # few primal infeasibilities of up to ~7 left, objective ~-$888 with a
    # $23/kWh price spike in the horizon against 1c fees. "Unknown" is
    # HiGHS giving up, not a verdict on the model, and the plan froze for
    # the whole spike. Before keeping the previous plan, try once more:
    #   * a calibrated/lex solve falls back to the plain single-objective
    #     solve (the #773 fallback), whose objective is its own;
    #   * a plain solve is re-run once with the interior-point solver
    #     (crossover on, so it still ends with a basis).
    # A MIP is left alone: these remedies are for the LP simplex path.
    if status == highspy.HighsModelStatus.kUnknown and not binary_cols:
        if options is not None:
            _note_unknown_retry("plain single-objective solve")
            retried = _solve_highs(
                problem, ranging=ranging, keep_basis=keep_basis, options=None
            )
            if retried.status == "optimal":  # noqa: SIM102
                # Nested, not merged: #1360's source test pins the line above.
                if not _diagnostics_quiet():
                    UNKNOWN_RETRIES["recovered"] += 1
            return retried
        status = _retry_unknown_with_ipm(h)
        if status == highspy.HighsModelStatus.kOptimal:  # noqa: SIM102
            # Nested, not merged: #1360's source test pins the line above.
            if not _diagnostics_quiet():
                UNKNOWN_RETRIES["recovered"] += 1
    # #2025: the plain solve keeps a time-limited MIP incumbent under the
    # same rule the blended one does (#1805). The MIP pin below then
    # re-solves the pinned LP, so it gets time of its own: the limit counts
    # the whole Highs object's run time, already spent.
    if (
        options is None
        and binary_cols
        and (
            _accept_timed_out_incumbent(h, problem)
            or _accept_stalled_incumbent(h, problem)
        )
    ):
        h.setOptionValue("time_limit", h.getRunTime() + PIN_REFRESH_SECONDS)
        status = highspy.HighsModelStatus.kOptimal
    iterations = int(h.getInfo().simplex_iteration_count)
    if status == highspy.HighsModelStatus.kInfeasible:
        return LPResult(
            status="infeasible",
            calibration_min_weight_fallback=calibration_min_weight_fallback,
            calibration_weight_used=calibration_weight_used,
            calibration_fallback_reason=calibration_fallback_reason,
            iterations=iterations,
            ranging_valid=_ranging_valid_on_non_optimal,
        )
    if status == highspy.HighsModelStatus.kUnbounded:
        return LPResult(
            status="unbounded",
            calibration_min_weight_fallback=calibration_min_weight_fallback,
            calibration_weight_used=calibration_weight_used,
            calibration_fallback_reason=calibration_fallback_reason,
            iterations=iterations,
            ranging_valid=_ranging_valid_on_non_optimal,
        )
    if status != highspy.HighsModelStatus.kOptimal:
        # nimbus issue #356 (Mark Purcell): every other non-optimal status
        # (kTimeLimit, kIterationLimit, kSolutionLimit, kUnknown,
        # kUnboundedOrInfeasible, kModelError, kSolveError) used to be
        # surfaced as "infeasible" too -- indistinguishable from a model
        # HiGHS actually proved has no feasible dispatch at all. None of
        # these are that: they're all genuine SOLVER-level failures (gave
        # up, hit a limit, hit an internal error) on a model whose real
        # feasibility was never actually determined either way. Reported
        # as "error" instead, with HiGHS's own status name preserved in
        # raw_status so a caller/log line can name the real cause.
        #
        # nimbus issue #1179: a status name on its own turned out not to be
        # enough. The 2026-09-20 episode published `raw_status="Unknown"`
        # 153 times in 2.7h and nothing else -- no iteration count, no
        # infeasibility magnitudes, no model. "Unknown" is HiGHS declining
        # to say, so the whole diagnosis lives in the numbers beside it, and
        # this is the one non-optimal exit in this module that captured
        # none of them (`_run_phase()` captures all of them for an
        # intermediate phase; see `LPResult.highs_info` for the argument).
        #
        # Taken BEFORE the dump, because `writeModel()` touches `h`.
        highs_info = _highs_info_snapshot(h)
        # Once per status per process (`_dump_failing_model()`'s own
        # contract), so a multi-hour episode writes one file, not 153.
        failing_model_path = _dump_failing_model(
            h, f"terminal_{h.modelStatusToString(status)}", issue="1179"
        )
        return LPResult(
            status="error",
            calibration_min_weight_fallback=calibration_min_weight_fallback,
            calibration_weight_used=calibration_weight_used,
            calibration_fallback_reason=calibration_fallback_reason,
            iterations=iterations,
            raw_status=h.modelStatusToString(status),
            highs_info=highs_info,
            failing_model_path=failing_model_path,
            ranging_valid=_ranging_valid_on_non_optimal,
        )

    x = _column_values(h, var_array)
    objective = float(h.getObjectiveValue())
    # nimbus issue #776: for a CalibratedOptions solve, `h`'s own live
    # objective right now is `primary + weight * secondary` (see
    # `_solve_with_options()`'s own CalibratedOptions branch docstring)
    # -- a mixed-unit number, not the real dollar cost of the solution.
    # `objective_override` carries the actual primary-only cost of the
    # returned solution in that case; None (this line's own read stands
    # unchanged) for every other path (options=None, BlendedOptions,
    # LexOptions), each of which already leaves `h`'s live objective as
    # a genuine real-cost figure.
    if objective_override is not None:
        objective = objective_override

    # Recover duals on a MIP (2026-08-27, nimbus issue #238). A MIP has no
    # meaningful dual solution -- branch-and-bound doesn't produce one, and
    # HiGHS returns zeros/garbage in row_dual rather than raising. Every
    # dual consumer downstream (network.py's power_balance_t{t} dual, the
    # reduced costs the quality report reads) would silently get wrong
    # numbers rather than an error, which is exactly the failure class this
    # module's named-variable design exists to avoid.
    #
    # Standard fix: once branch-and-bound has chosen the integer
    # assignment, that assignment IS the answer -- pinning each binary to
    # its solved value and relaxing integrality leaves a pure LP whose
    # optimum is the same point, and whose duals are the real marginal
    # prices of the constraints AT that assignment. Values are rounded
    # before pinning because HiGHS returns integers within its own
    # tolerance (0.9999999) rather than exactly.
    #
    # nimbus issue #702: on the options-not-None MIP path, this pinning
    # already happened -- BEFORE _solve_with_options() ran, via
    # _pin_binaries_to_mip_optimum() -- so every solve since then
    # (including the phased/calibrated machinery's own final one) was
    # already against the pinned, continuous problem, and `h`'s current
    # live state already carries real LP duals. Redoing this block would
    # be harmless (bounds are already fixed to the same values) but a
    # wasted extra solve every MIP+options cycle -- skipped here rather
    # than silently re-running it.
    if binary_cols and options is None:
        for i in binary_cols:
            fixed = float(round(x[i]))
            h.changeColIntegrality(i, highspy.HighsVarType.kContinuous)
            h.changeColBounds(i, fixed, fixed)
        with _timed_lp_call(
            h, "mip_pin_reoptimise", n_vars=n, n_binary=len(binary_cols)
        ):
            _run(h)
        if h.getModelStatus() == highspy.HighsModelStatus.kOptimal:
            # Re-read from the pinned LP: x is unchanged by construction
            # (every binary pinned, every continuous variable re-optimised
            # against the same constraints), but the objective and the
            # solution struct below now carry real LP duals.
            x = _column_values(h, var_array)
            objective = float(h.getObjectiveValue())

    # Dual values (row_dual) and reduced costs (col_dual), 2026-08-18 --
    # both come off the same HighsSolution struct, indexed by row/column
    # insertion order respectively. row_dual's ORDER must match row_names
    # built above exactly (ub rows then eq rows, in the order each list
    # was appended) -- both are built from problem._ub_rows/_eq_rows in
    # that same fixed order, so this is safe by construction, not by
    # coincidence.
    solution = h.getSolution()
    duals = dict(zip(row_names, solution.row_dual, strict=True))
    reduced_costs = dict(zip(problem._var_names, solution.col_dual, strict=True))

    # nimbus issue #490 (Signals 1/7 of #489): ranging computed here, on
    # the SAME `h` the duals/reduced_costs above just came off of -- for
    # a MIP that means AFTER the pin-and-relax re-solve above, valid at
    # the real chosen integer assignment, never the original branch-and-
    # bound tree. `rng.valid` is HiGHS's own honest answer to "is this
    # actually usable" (False on the rare pin-and-relax-itself-non-
    # optimal edge case too, with no special-casing needed here) --
    # trusted directly rather than re-derived from `status` a second
    # time.
    ranging_valid: bool | None = None
    col_bound_up: dict[str, RangingRecord] = {}
    col_bound_dn: dict[str, RangingRecord] = {}
    col_cost_up: dict[str, RangingRecord] = {}
    col_cost_dn: dict[str, RangingRecord] = {}
    row_bound_up: dict[str, RangingRecord] = {}
    row_bound_dn: dict[str, RangingRecord] = {}
    x_by_name: dict[str, float] = {}
    row_value_by_name: dict[str, float] = {}
    if ranging:
        _log_start = time.monotonic()
        _rng_status, rng = h.getRanging()
        ranging_valid = bool(rng.valid)
        if ranging_valid:
            col_bound_up = _build_ranging_dict(
                problem._var_names, rng.col_bound_up, problem._var_names, row_names
            )
            col_bound_dn = _build_ranging_dict(
                problem._var_names, rng.col_bound_dn, problem._var_names, row_names
            )
            col_cost_up = _build_ranging_dict(
                problem._var_names,
                rng.col_cost_up,
                problem._var_names,
                row_names,
                limit=n,
            )
            col_cost_dn = _build_ranging_dict(
                problem._var_names,
                rng.col_cost_dn,
                problem._var_names,
                row_names,
                limit=n,
            )
            row_bound_up = _build_ranging_dict(
                row_names, rng.row_bound_up, problem._var_names, row_names
            )
            row_bound_dn = _build_ranging_dict(
                row_names, rng.row_bound_dn, problem._var_names, row_names
            )
            x_by_name = dict(zip(problem._var_names, x, strict=True))
            row_value_by_name = dict(zip(row_names, solution.row_value, strict=True))
        # nimbus issue #490's own "Cost" section: log the ranging pass's
        # own time at DEBUG, next to the existing iteration count -- the
        # same visibility HAEO #465 gives itself for this same real,
        # measurable extra solver cost.
        _LOGGER.debug(
            "Nimbus lp.py: ranging pass took %.4fs (valid=%s)",
            time.monotonic() - _log_start,
            ranging_valid,
        )

    # nimbus issue #494: captured unconditionally (cheap -- a dict
    # comprehension over n names) so it's ready the moment keep_basis
    # wants it, but only actually STORED on the result (via the
    # conditional below) when keep_basis=True -- an ordinary solve pays
    # for building this dict but not for retaining `h` itself, which is
    # the real, measured cost this parameter exists to gate.
    orig_cost_by_name = {
        name: problem._cost.get(name, 0.0) for name in problem._var_names
    }

    return LPResult(
        status="optimal",
        x=x,
        objective=objective,
        iterations=iterations,
        # nimbus issue #1179: carried on a SUCCESSFUL solve too, so the
        # question "do the failures take the fallback more often than the
        # successes?" is answerable from a base rate rather than from
        # failures alone.
        calibration_min_weight_fallback=calibration_min_weight_fallback,
        calibration_weight_used=calibration_weight_used,
        calibration_fallback_reason=calibration_fallback_reason,
        ranging_valid=ranging_valid,
        col_bound_up=col_bound_up,
        col_bound_dn=col_bound_dn,
        col_cost_up=col_cost_up,
        col_cost_dn=col_cost_dn,
        row_bound_up=row_bound_up,
        row_bound_dn=row_bound_dn,
        _x_by_name=x_by_name,
        _row_value_by_name=row_value_by_name,
        duals=duals,
        reduced_costs=reduced_costs,
        _highs=h if keep_basis else None,
        _var_index=dict(problem._var_index) if keep_basis else {},
        _orig_cost_by_name=orig_cost_by_name if keep_basis else {},
        # nimbus issue #676: needed by sweep_cost_with_ranging() to decode
        # a per-step h.getRanging() call the same way this function's own
        # ranging block above does -- same keep_basis-gated, only-pay-for-
        # it-if-retained convention as _var_index/_orig_cost_by_name.
        _var_names=list(problem._var_names) if keep_basis else [],
        _row_names=list(row_names) if keep_basis else [],
    )
