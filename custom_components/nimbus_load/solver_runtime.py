"""Native, in-process runtime for the Nimbus Solver -- the "pure
integration" path (2026-08-22).

Real motivation, not a nice-to-have: Mark Purcell hit a genuine wall
trying to install nimbus_solver_app (this repo's HAOS Supervisor add-on
at the time -- removed entirely in nimbus issue #357) against this
private repo -- Supervisor's own "Add repository" flow does
a raw, unauthenticated `git clone`, no PAT support at all, so it fails
outright (`fatal: could not read Username for 'https://github.com'`)
regardless of the HACS integration itself already working fine for him
(HACS CAN authenticate). Separately, and more importantly, he flagged
the deeper architectural point directly: "EMHASS had the addon, which
was always a complication for access logs and sending commands... HAEO
runs as a pure integration." Right on both counts -- Nimbus has zero
live control today so that complication hasn't bitten yet, but it's the
right foundation to have in place BEFORE it ever does.

This module is the fix: it runs solver_writer.py (this same package,
BYTE-IDENTICAL to the reference household's own scripts/
nimbus_solver_forecast_writer.py -- see that file's own module docstring
for the full "why one script, kept in sync" story) natively, in-process,
on a timer -- no separate device, no cron, no addon, no Add-on Store
auth wall, no manual token file. Install via HACS, run the "Solver
settings" wizard, done.

HOW, without rewriting solver_writer.py's own ~2400 lines of already-
correct, already-live-tested business logic: that file already funnels
every single HA interaction through exactly three functions (ha_get,
ha_post_state, fetch_price_history) -- see its own "PURE INTEGRATION
seam" comment. set_native_hass(hass), called once below, switches all
three from REST calls to native hass.states/recorder calls. Every one
of the other ~2400 lines still just calls those three functions BY NAME,
completely unchanged, whether running standalone (cron/addon, REST
mode) or natively here.

THREADING MODEL, stated plainly (a real, deliberate tradeoff, not an
oversight): solver_writer.main() -- gathering every live sensor input
AND running the actual LP solve -- runs as ONE unit inside
hass.async_add_executor_job() below, on a worker thread, not the event
loop. Two real consequences, both accepted:
  1. The actual LP solve is genuinely blocking CPU work (real, measured
     ~0.4s at this project's own production scale) -- this is exactly
     what async_add_executor_job() exists for, no different from any
     other integration offloading real compute off the event loop.
  2. solver_writer.ha_get() therefore calls hass.states.get() FROM that
     worker thread, not the event loop -- a plain, synchronous, in-
     memory dict lookup under CPython's own GIL, which is safe in
     practice (no real data-race risk, worst case a very slightly stale
     read) even though HA's own documented convention is event-loop-only
     state access. This is the pragmatic, low-risk choice given the real
     alternative (restructuring ~2400 lines of interleaved fetch/compute
     logic into a strict "gather on the loop, then compute" two-phase
     shape) -- flagged here plainly rather than glossed over, per this
     project's own standing "don't overclaim, state the real tradeoff"
     discipline. solver_writer.ha_post_state()'s own native branch does
     NOT take this shortcut -- writing back to HA's state machine
     genuinely must happen on the event loop, so it hops back via
     hass.add_job() (HA's own thread-safe scheduling primitive),
     regardless of which thread called it from.

NOT YET LIVE-VERIFIED against a real HA instance -- built and reasoned
through carefully (see this project's own many "verify before shipping"
sessions for what that discipline normally looks like), including a live
web check of the real HA core recorder API this module's own
solver_writer.py native branch calls, but there is no live HA instance
in this dev environment to actually run it against. Every failure mode
here (missing entity, solve error, not-yet-configured) is caught and
logged rather than propagated, so a wrong assumption should surface as
a clear log line on the very first real test, not a crash that takes
down the rest of the integration.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.error
from datetime import datetime

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import report_helper, solver_shared
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Issues #294/#295 (Mark Purcell, 2026-08-31) -- a tiny, module-level
# registry, deliberately NOT in __init__.py or sensor.py: __init__.py's
# own price-watcher/cron code (the only real caller of record_solve_
# completed()/time_since_last_solve() below) already imports this module
# at top level, and sensor.py already imports it lazily inside async_
# setup_entry (see that file's own comment next to `from . import
# solver_runtime`) -- putting the registry here means neither of those
# two files needs a NEW import of the other, which would be circular
# (sensor.py -> __init__.py already can't happen; __init__.py already
# imports FROM sensor.py for object_id_from_source).
#
# _last_solve_completed_monotonic is monotonic, not wall-clock -- only
# elapsed time matters for issue #295's suppression window, and
# monotonic sidesteps any clock-skew/DST edge case, same reasoning
# _NimbusSolverPushSensor's own `_last_updated` field in sensor.py
# already uses. _price_latency_sensor is a single instance (only ever
# one hub, same "one per hub" assumption issue #294's own sensor class
# docstring makes) rather than a dict keyed by entry_id.
_last_solve_completed_monotonic: float | None = None
_price_latency_sensor = None

# nimbus issue #365 (Mark Purcell, codebase review), item 4 -- the harder
# half. `hass.async_add_executor_job(_run_one_cycle, hass)` returns a
# genuine asyncio Future backed by a worker thread; cancelling whichever
# Task happens to be AWAITING that future (as async_unload_entry already
# does for the startup-retry task) does NOT stop the underlying thread
# once it has actually started running -- sw.main() keeps executing,
# including its own ha_post_state() calls, regardless. This module-level
# reference to the CURRENTLY in-flight executor future -- set by every
# call to async_run_solve() below, the single funnel point every solve
# trigger (periodic cron, price-watcher debounce, startup-retry) already
# goes through -- lets async_unload_entry() await it directly via
# wait_for_in_flight_solve(), independent of whichever caller originally
# started it or whether that caller's own Task gets cancelled in the
# meantime. A plain asyncio.Future supports more than one simultaneous
# awaiter with no interference, so this adds a second, harmless awaiter
# rather than disturbing the original one.
_in_flight_future: asyncio.Future[bool] | None = None
# True from taking the cycle lock to releasing it: a cycle is running now,
# whichever caller started it (29 Oct 2026: _in_flight_future is replaced by
# a tick that only finds the lock taken, so it can't say this).
_cycle_running = False

# nimbus issue #315 (Mark Purcell, 2026-08-31) -- "freshness watchdog trips
# every ~44 min after reload, main-loop cadence degraded". Real, measured
# root mechanism, not the issue's own hypothesis #2 (watchdog threshold too
# aggressive): sw.acquire_lock() returning False (a previous cycle's own
# sw.main() call still genuinely running) was only ever logged at DEBUG --
# invisible on this project's default WARNING logger level. If one cycle's
# sw.main() call runs unusually long (a slow external call inside one of
# its own try/except-wrapped non-essential publishes -- weather mirrors,
# quality report, counterfactual, backtest, solar delivery ratio -- none of
# which currently has its own timeout), EVERY subsequent phase-locked
# 5-minute tick silently skips via this same path until the slow one
# finally returns, reproducing exactly the "fires every ~44 min" pattern
# (roughly 8-9 skipped ticks in a row) with zero log breadcrumb explaining
# why. Fixed below: consecutive skips are now counted and logged at
# WARNING (not silently at DEBUG), and sw.main()'s own wall-clock duration
# is measured and logged at WARNING if it exceeds _SLOW_CYCLE_THRESHOLD_S --
# turning "the watchdog tripped, no idea why" into "cycle N took Xs,
# here's roughly when it started" the very next time this recurs. This is
# diagnostic-only, matching issue #315's own proposed fixes #1/#3 -- it
# does not change solve behaviour, timeout anything, or touch the
# individual non-essential publish call sites inside solver_writer.main()
# itself (a much larger, riskier change deferred for a follow-up once
# these logs identify which specific publish is actually slow, if any).
_consecutive_lock_skips = 0

#: nimbus issue #1296 (Mark Purcell, IV&V #1289): consecutive cycles that
#: raised fetch_solver_config()'s "not configured yet" RuntimeError.
#:
#: Tiered rather than warned-on-sight for the same reason
#: `_consecutive_lock_skips` above is: `sensor.py`'s own #85 comment
#: documents a ONE-TICK false positive -- a `number.nimbus_solver_*` entity
#: briefly `unknown` during `RestoreEntity` on startup makes
#: `sensor.nimbus_solver_config` read as unconfigured for a single cycle,
#: then self-heals. A flat WARNING made that indistinguishable from a
#: genuinely unconfigured install.
#:
#: Reset to 0 on any cycle that does NOT raise it, so the count always means
#: "consecutive", never "ever".
_consecutive_not_configured = 0

#: nimbus issue #1482: the same time-based startup grace, for the dispatch
#: dry-run's two "entity not there yet" lines. Keyed per condition; value is
#: the monotonic time the current absence began, and `_STARTUP_ABSENCE_WARNED`
#: holds the keys already warned about this episode.
_STARTUP_ABSENCE_SINCE: dict[str, float] = {}
_STARTUP_ABSENCE_WARNED: set[str] = set()


def _startup_absence(key: str, present: bool) -> bool:
    """True when an absence has lasted past the #1466 grace and has not been
    warned about yet this episode (so the caller should WARN now); False
    otherwise, including whenever `present` is True, which ends the episode.

    A solve cycle can start before a platform has registered its entities --
    measured on devhub, the very first line after a restart (#1482). That is
    a race, not "unexpected", and cycle counts vary by install, so the
    threshold is time. A genuinely missing entity still warns.
    """
    if present:
        _STARTUP_ABSENCE_SINCE.pop(key, None)
        _STARTUP_ABSENCE_WARNED.discard(key)
        return False
    now = time.monotonic()
    since = _STARTUP_ABSENCE_SINCE.setdefault(key, now)
    if now - since < _NOT_CONFIGURED_WARN_AFTER_S or key in _STARTUP_ABSENCE_WARNED:
        return False
    _STARTUP_ABSENCE_WARNED.add(key)
    return True


#: nimbus issue #1466: how long "not configured" must persist, CONTINUOUSLY,
#: before it is a real WARNING -- in seconds, not cycles.
#:
#: #1296 set this as "2 consecutive cycles" on the premise that the startup
#: false positive lasts exactly one tick. It does not, and a cycle count
#: cannot express it: the value comes from `sensor.nimbus_solver_config`, a
#: POLLED bridge (HA's default 30 s), read by solve cycles whose cadence
#: varies by install (~17 s on the reference household). And the underlying
#: cause -- `number.nimbus_solver_*` restoring during startup -- scales with
#: how heavy the restart is. On a real install after the v0.94.430 upgrade it
#: outlasted 2 cycles and self-healed within ~3 minutes (#1466). Ten minutes
#: covers that with margin. A genuinely unconfigured install loses little by
#: waiting: the first-setup persistent notification already tells it what to
#: do, and it never self-heals, so it still crosses this threshold.
_NOT_CONFIGURED_WARN_AFTER_S = 600.0
#: Monotonic time the current not-configured episode began, or None.
_not_configured_since: float | None = None
#: Whether the current episode has already been warned about -- once per
#: episode, not once per cycle forever on an install that stays unconfigured.
_not_configured_warned = False
#: What a plan was last missing (solver_shared.MissingInput), said once.
_missing_input: str | None = None


def _log_missing_input(what: str | None) -> None:
    """Say once that a needed reading is missing, and once that it is back."""
    global _missing_input
    if what is not None and _missing_input is None:
        _LOGGER.warning(
            "Nimbus Solver: no plan for now, %s. A missing reading is never "
            "taken as zero. An automation that follows the plan goes to its "
            "fallback once the last plan is too old; planning starts again by "
            "itself when it reads.",
            what,
        )
    elif what is None and _missing_input is not None:
        _LOGGER.info("Nimbus Solver: planning again (%s before)", _missing_input)
    _missing_input = what


# nimbus issue #945: cumulative count of SINGLE-tick overlaps (the kind
# that self-heal on the next tick and are therefore logged at DEBUG).
# Deliberately not reset on a successful acquire, unlike
# _consecutive_lock_skips -- the whole point is to notice a persistent
# skip/succeed alternation, which by definition resets the consecutive
# counter every time.
_single_skip_total = 0

# Speed, D (household, 22 Oct 2026): a tick or price
# change that finds a cycle still running used to be dropped, so a price
# change landing mid-solve waited for the next tick. It now leaves this
# request, and the running cycle runs ONE follow-up when it finishes. A
# cycle that starts clears it (it reads fresh inputs), and a follow-up never
# chains another, so the solver cannot run back to back indefinitely.
_rerun_requested = False
# nimbus #294 / #945: a price change whose own solve found a cycle running
# leaves its latency context here. The follow-up that running cycle runs is
# the solve that answers the change, so its latency is recorded there; before
# this, a box whose cycles overlap every price change never recorded one.
_deferred_price_trigger: dict | None = None
# Cycles that took the lock, ever: async_run_solve() compares it before and
# after its own job to know whether that job ran a cycle or found one running.
_cycles_started = 0
# How many single-tick overlaps between summary WARNINGs. At the rate
# measured on a real install (99/hour) this is roughly 4 lines an hour;
# on a healthy install it is silent for days, which is the intent.
_SINGLE_SKIP_SUMMARY_EVERY = 25
# Real, measured baseline per acquire_lock()'s own docstring: "45-52s solve
# time" for a genuine LP solve. 120s (roughly 2.5x that measured ceiling)
# is comfortably above any legitimate single-cycle duration seen so far,
# while still catching a genuinely runaway cycle within one 5-minute
# window rather than waiting for the freshness watchdog's own, much
# coarser 300s/skipped-cycles signal.
_SLOW_CYCLE_THRESHOLD_S = 120.0


def register_price_latency_sensor(sensor) -> None:
    """Called once, from sensor.py's async_setup_entry, so the price-
    watcher/cron code in __init__.py has something to push observations
    into. `sensor` is a NimbusSolverPriceResponseLatencySensor -- typed
    loosely here (no import) so this module's own top-level scope stays
    free of homeassistant.components.sensor, which nothing else in this
    file needs."""
    global _price_latency_sensor
    _price_latency_sensor = sensor


def record_solve_completed(
    *,
    trigger_source: str,
    triggering_entity: str | None = None,
    price_change_at: datetime | None = None,
    debounce_s: float | None = None,
) -> None:
    """Record that a solve just completed -- the single call site both
    issue #295 (cron suppression, via time_since_last_solve() below) and
    issue #294 (the price-response-latency sensor) build on. Called from
    __init__.py's three real solve-trigger call sites (the phase-locked
    cron, the debounced event-driven price-change handler, and the
    startup-retry loop) immediately after `await async_run_solve(hass)`
    returns True -- deliberately NOT from inside async_run_solve() /
    _blocking() itself, since neither of those has any visibility into
    WHICH of the three triggered this particular cycle or what the
    triggering price event's own timestamp was; that context only exists
    at each call site in __init__.py.

    `trigger_source` is a plain string, not an enum, matching this
    project's own existing convention for this class of internal-only
    tag (e.g. solver_writer.py's own `dispatch_direction`) -- expected
    values are "cron", "price_change", and "startup", but nothing here
    validates that; an unrecognised value just means the sensor update
    below is skipped, exactly like "cron"/"startup" already are.

    Per issue #294's own explicit design ("For trigger_source=cron,
    last_price_change_at is null and latency is null... so the sensor
    sits at its last event-driven value"): only trigger_source==
    "price_change" ever updates sensor.nimbus_solver_price_response_
    latency. A cron or startup solve still updates _last_solve_completed_
    monotonic (issue #295 needs that unconditionally, regardless of
    which trigger produced the most recent solve) but leaves the
    latency sensor's own published state untouched.
    """
    global _last_solve_completed_monotonic
    _last_solve_completed_monotonic = time.monotonic()
    if trigger_source != "price_change" or _price_latency_sensor is None:
        return
    solve_at = dt_util.utcnow()
    latency_s = (
        (solve_at - price_change_at).total_seconds()
        if price_change_at is not None
        else None
    )
    _price_latency_sensor.record(
        latency_s=latency_s,
        trigger_source=trigger_source,
        triggering_entity=triggering_entity,
        price_change_at=price_change_at,
        solve_at=solve_at,
        debounce_s=debounce_s,
    )


def time_since_last_solve() -> float | None:
    """Seconds since the last successful solve completed, from ANY
    trigger source, or None if no solve has completed yet this process
    (a fresh install/restart -- the cron should never suppress its very
    first tick just because nothing has run yet).

    Issue #295: the phase-locked periodic cron in __init__.py calls this
    before running its own solve, and skips entirely if a solve already
    completed within _CRON_SUPPRESS_WINDOW_S seconds -- treating the
    cron as a timeout/watchdog ("guarantee at least one solve per 5-min
    block") rather than a heartbeat that always fires regardless of
    whether an event-driven solve already covered this block.
    """
    if _last_solve_completed_monotonic is None:
        return None
    return time.monotonic() - _last_solve_completed_monotonic


# Lazily imported (see _ensure_ready() below) -- this module's own
# env-var-overridable state/lock file paths (NIMBUS_SOLVER_PLAN_STATE_
# PATH / NIMBUS_SOLVER_LOCK_PATH / NIMBUS_SOLVER_LOAD_ERROR_NOTIFIED_
# PATH) are read ONCE, as plain module-level
# `os.environ.get(...)` assignments, at first import -- they MUST be set
# before that import happens, not after, or they'd silently fall back to
# this file's own /opt/... NUC-specific defaults (wrong, and very likely
# unwritable, inside a real HA container).
_solver_writer = None
# In-memory only (2026-08-23, Bronze test-before-setup): a real HA
# restart is the honest re-check point for "is highspy importable now" --
# a file-based sentinel (like the load-forecast-error one below) would
# keep suppressing the notification across restarts even after e.g. a
# genuine architecture/wheel fix, which is exactly backwards for a
# dependency problem. Reset to False on every fresh import of this
# module, i.e. every HA start/reload.
_import_error_notified = False


def reset_module_state() -> None:
    """Clears every module-level global this file caches, for
    `__init__.py`'s own `async_unload_entry()` to call on a genuine
    unload.

    nimbus issue #365 (Mark Purcell, codebase review), item 4: `_solver_
    writer`/`_last_solve_completed_monotonic`/`_import_error_notified`
    used to live for the lifetime of the PROCESS, not the config entry --
    since this integration is `single_config_entry: true` (nimbus issue
    #359), the only way a "different" entry ever exists is a genuine
    remove-then-re-add, but even that rare case deserves a clean slate
    rather than silently inheriting the previous entry's own state:
    `_last_solve_completed_monotonic` reporting a stale "solved N seconds
    ago" from an entry that no longer exists (feeding issue #295's own
    cron-suppression window with the wrong entry's history), and
    `_import_error_notified` permanently suppressing a fresh missing-
    dependency notification for a new entry even after the underlying
    problem was actually fixed and recurred differently. Resetting
    `_solver_writer` to `None` is cheap and always safe regardless --
    `_ensure_ready()` just re-imports/re-binds on the next call, exactly
    as it already does on every process's own first call.

    `_in_flight_future` deliberately isn't touched here -- by the time
    __init__.py calls this, it has already `await`ed wait_for_in_flight_
    solve() (item 4's harder half), so async_run_solve()'s own `finally`
    has already reset it to None on its own.
    """
    global _solver_writer, _last_solve_completed_monotonic, _import_error_notified
    global _price_latency_sensor, _consecutive_lock_skips, _single_skip_total
    global _consecutive_not_configured, _not_configured_since, _not_configured_warned
    _solver_writer = None
    _last_solve_completed_monotonic = None
    _import_error_notified = False
    _price_latency_sensor = None
    _consecutive_lock_skips = 0
    global _rerun_requested, _deferred_price_trigger
    _rerun_requested = False
    _deferred_price_trigger = None
    # nimbus issue #1296: cleared with its siblings, so a re-added entry does
    # not inherit a previous entry's consecutive count and warn immediately.
    _consecutive_not_configured = 0
    _not_configured_since = None
    _not_configured_warned = False
    # nimbus issue #1482: same reason -- a re-added entry starts clean.
    _STARTUP_ABSENCE_SINCE.clear()
    _STARTUP_ABSENCE_WARNED.clear()
    # nimbus issue #945: "since startup" in the summary WARNING means
    # since this reset, so a reload gives a clean count rather than
    # carrying a previous config entry's overlaps into a new one.
    _single_skip_total = 0

    # nimbus issue #937 stage 3: the day-ahead snapshot cache lives in
    # forecast_snapshot_store, but it is module-level state of exactly the
    # kind this function exists to clear, and the Store it is primed from
    # is per-ENTRY. A remove-then-re-add would otherwise leave the previous
    # entry's forecast in memory, where the scorer would read it as this
    # entry's own -- a stale snapshot scores as a real forecast rather than
    # as a missing one, which is the one failure worse than no cache.
    #
    # Imported here rather than at module scope to keep this module's
    # import graph unchanged; the call is a dict.clear() and cannot fail.
    from .forecast_snapshot_store import reset_snapshot_cache

    reset_snapshot_cache()

    # nimbus issue #1355: the quality-history archive is per-entry module
    # state of the same kind, cleared for the same reason.
    from .quality_history_store import reset_quality_history_cache

    reset_quality_history_cache()

    # nimbus issue #1657 gate 2: per-entry decision-input buffers, same reason.
    from .decision_inputs_store import reset_decision_inputs_cache

    reset_decision_inputs_cache()

    # The nightly record: per-entry module state, same reason.
    from .night_record import reset_night_record

    reset_night_record()
    from .battery_learner import reset_battery_learner

    reset_battery_learner()
    from .solver_inputs import price_learning

    price_learning.reset()


def set_default_env_vars(hass: HomeAssistant) -> None:
    """The env vars solver_writer.py's own module-level code needs
    ALREADY set, correctly, before it is EVER imported anywhere in this
    package -- os.environ.setdefault()/hass.config.path() calls and
    tempfile.gettempdir(), whose FIRST call in a process writes and
    deletes a probe file. So it is never called on the event loop: both
    call sites (sensor.py's async_setup_entry, via
    hass.async_add_executor_job since the HACS review of 23 Nov 2026, and
    _ensure_ready() below) run it in a worker thread.

    Real bug found live (nimbus issue #89, Mark Purcell, 2026-08-23):
    this used to be inlined ONLY inside _ensure_ready() below, which
    is called ONLY from solver_runtime.async_run_solve()'s own worker
    thread. sensor.py's async_setup_entry does its OWN, separate,
    direct `from . import solver_writer` (to reach
    register_entity_handler() -- see that file's own comment) --
    which, on a fresh HA start, is genuinely the FIRST import of
    solver_writer.py in the whole process, happening well before
    async_run_solve() is ever scheduled. At that point none of these
    four env vars had been set yet, so solver_writer.py's own
    module-level `sys.path.insert(0, os.environ.get("NIMBUS_SOLVER_
    PATH", <this household's own hardcoded NUC path>))` fell straight
    through to that hardcoded default -- which doesn't exist on any
    install except this one -- and the subsequent bare `from ml.blend
    import ...` / `from solver import ...` crashed with
    ModuleNotFoundError on literally every restart, on Mark's own
    real HACS install. Since Python only executes a module's
    top-level code on its FIRST import (later `from . import
    solver_writer` calls, e.g. from _ensure_ready() below, just
    return the already-cached module object), a crash here isn't a
    "one bad cycle, try again next tick" failure -- it's permanent
    for the life of the process, and the same is true for the OTHER
    three defaults (LOCK_PATH/PLAN_STATE_PATH/LOAD_FORECAST_ERROR_
    NOTIFIED_PATH all baked in wrong too, even on an install where the
    import happens not to crash) unless this runs before that very
    first import, from EVERY call site that can trigger it, not just
    one.
    """
    import os

    os.environ.setdefault(
        "NIMBUS_SOLVER_PATH", os.path.dirname(os.path.abspath(__file__))
    )
    # HA's own real, persistent, always-writable storage location --
    # correct on Docker, Supervised, and HAOS alike, unlike the sibling
    # standalone script's own NUC-specific /opt/... defaults.
    os.environ.setdefault(
        "NIMBUS_SOLVER_PLAN_STATE_PATH",
        hass.config.path("nimbus_solver_last_plan.json"),
    )
    # A tester's real solver-failure capture (11 Oct 2026) was written to the
    # HA container's /tmp, which a household cannot reach without docker and
    # which a restart wipes. Captures now go in /config/nimbus_diagnostics,
    # where the File editor, Samba and backups already reach. Safe for
    # backups (#1324's failure was a file DELETED mid-walk; a capture is only
    # ever written, once per failure kind, and never removed).
    os.environ.setdefault("NIMBUS_LP_DUMP_DIR", hass.config.path("nimbus_diagnostics"))
    # nimbus issue #1324: these two must NOT live under /config, and the
    # reason is a real production failure rather than tidiness. HA's automatic
    # backup aborted at 04:45 AEST 2026-09-27 after 24 seconds and ~20 MB:
    #
    #   FileNotFoundError: '/config/nimbus_solver_writer.lock'
    #   securetar -> tarfile.add() -> gettarinfo() -> os.lstat()
    #
    # securetar enumerates /config, then lstat()s each entry it found. The
    # solver released its lock and DELETED the file in between, and one missing
    # entry aborts the whole archive. The lock is written and removed on every
    # cycle -- ~1,440 collision windows a night against one backup walk -- so
    # this is a recurring coin-flip, and it fails quietly: no repair is raised,
    # the backup entity simply keeps its last good timestamp.
    #
    # The property that breaks a tar walk is DELETION, not writing: an
    # overwritten file still exists when lstat() reaches it. That is why only
    # these two move. PLAN_STATE_PATH and SOLAR_DELIVERY_RATIO_PATH above are
    # plain overwrites that are never unlinked, AND they are real state a
    # restore should bring back, so /config remains correct for them.
    #
    # These two are pure runtime scaffolding -- a PID-overlap guard and a
    # notification de-dupe sentinel -- with no reason to survive a restore.
    #
    # `tempfile.gettempdir()` rather than a hardcoded /tmp: portable across HA
    # Container, Supervised and HAOS.
    #
    # The per-install hash matters. /config is per-install; /tmp is shared. Two
    # HA instances on one host would otherwise collide on a lock whose entire
    # job is to keep them apart, which would be a worse bug than the one being
    # fixed.
    #
    # Stale locks need no new handling: a /tmp file survives a container restart
    # (only a host reboot clears it), but acquire_lock() has been stale-safe
    # since 2026-08-17 -- it reads the PID from the file and ignores a lock
    # whose process is gone.
    import hashlib
    import tempfile

    _install_key = hashlib.sha256(
        hass.config.config_dir.encode("utf-8", "replace")
    ).hexdigest()[:12]
    _runtime_dir = tempfile.gettempdir()
    os.environ.setdefault(
        "NIMBUS_SOLVER_LOCK_PATH",
        os.path.join(_runtime_dir, f"nimbus_solver_writer_{_install_key}.lock"),
    )
    os.environ.setdefault(
        "NIMBUS_SOLVER_LOAD_ERROR_NOTIFIED_PATH",
        os.path.join(
            _runtime_dir, f"nimbus_solver_load_forecast_error_{_install_key}.txt"
        ),
    )
    os.environ.setdefault(
        "NIMBUS_SOLVER_SOLAR_DELIVERY_RATIO_PATH",
        hass.config.path("nimbus_solver_solar_delivery_ratio.json"),
    )
    os.environ.setdefault(
        "NIMBUS_SOLVER_AMBER_SPOT_PATH",
        hass.config.path("nimbus_solver_amber_spot.json"),
    )
    # nimbus #1786: the per-source price running error survives restarts.
    os.environ.setdefault(
        "NIMBUS_SOLVER_PRICE_CONSOLIDATION_PATH",
        hass.config.path("nimbus_solver_price_consolidation.json"),
    )
    # nimbus #1807: the solar forecast's error history survives restarts.
    os.environ.setdefault(
        "NIMBUS_SOLVER_SOLAR_QUANTILES_PATH",
        hass.config.path("nimbus_solver_solar_quantiles.json"),
    )
    # nimbus #1797: the signed price-forecast error history survives restarts.
    os.environ.setdefault(
        "NIMBUS_SOLVER_PRICE_ERROR_HISTORY_PATH",
        hass.config.path("nimbus_solver_price_error_history.json"),
    )
    # The planned-against-measured curtailment record survives restarts.
    os.environ.setdefault(
        "NIMBUS_SOLVER_CURTAILMENT_RECORD_PATH",
        hass.config.path("nimbus_solver_curtailment_record.json"),
    )
    # What this home's price forecasts taught, and its proof, survive restarts.
    os.environ.setdefault(
        "NIMBUS_SOLVER_PRICE_LEARNING_PATH",
        hass.config.path("nimbus_solver_price_learning.json"),
    )


def _ensure_ready(hass: HomeAssistant):
    global _solver_writer
    if _solver_writer is not None:
        return _solver_writer

    set_default_env_vars(hass)
    from . import (
        solver_writer as _sw,
    )

    _sw.set_native_hass(hass)
    # nimbus #1797: in Home Assistant the stochastic shadow solve runs on its
    # own thread, off the dispatch path. Everywhere else (the cron copy, tests,
    # the golden master) it stays in-line and deterministic.
    from . import solver_plan as _sp

    _sp.STOCHASTIC_SHADOW_IN_BACKGROUND = True
    # nimbus #2891: so do the daily reports, their maths in a helper process.
    _sw.DAILY_REPORTS_IN_BACKGROUND = True
    report_helper.ENABLED = True
    from .solver_inputs import price_learning

    price_learning.ENABLED = True
    _solver_writer = _sw
    return _solver_writer


class _PostedState:
    """The two fields `_log_dispatch_dry_run` reads from a State, for a plan
    taken from `last_posted()` instead of the state machine (nimbus #1658)."""

    def __init__(self, state: object, attributes: dict) -> None:
        self.state = state
        self.attributes = attributes


def _log_dispatch_dry_run(hass: HomeAssistant, sw) -> None:
    """Real-dispatch groundwork, phase 1 (2026-08-27, hardened 2026-08-28):
    observe-only.

    **THIS FUNCTION** never writes to an inverter, and nothing here changes
    that. What it must not be read as saying -- and what it did say until
    nimbus issue #1333 -- is that *Nimbus* never writes to an inverter. On the
    reference household Nimbus has driven real Modbus dispatch daily for weeks,
    through an HA automation that reads the published plan. The write happens
    outside this integration, which is why this code can be honestly
    observe-only while the system it belongs to is not.

    The distinction is load-bearing rather than pedantic: a reader who takes
    the narrow claim as the broad one concludes the published plan is inert,
    and that misreading has already produced a real production false alarm.

    When `switch.nimbus_solver_dispatch_
    dry_run` is on, it records what the CURRENT period's plan says the
    battery should be doing -- both a log line (unchanged from the
    original 2026-08-27 version, still useful for live tailing when the
    logger level is turned up) AND a real, durable sensor update via
    `sensor.nimbus_solver_dispatch_dry_run` (see NimbusDispatchDryRun-
    Sensor in sensor.py) -- so a household can watch several real
    cycles' worth of "what would have been sent" via HA's own History
    graphs / long-term statistics, not just whatever happens to still
    be in the log buffer.

    2026-08-28 finding, not theoretical: on a real live install
    (devhub), the switch had genuinely been on and the Solver genuinely
    solving on schedule, but nimbus_load's own effective logger level
    (WARNING by default) sits above this function's original bare
    _LOGGER.info() call -- meaning zero dry-run observations had ever
    actually been recorded anywhere, despite the mechanism "working."
    A dry run nobody can review afterward isn't evidence of anything.
    The sensor push below doesn't depend on logger level at all.

    There is deliberately no hass.services.call() anywhere near this
    function -- phase 2 (a real write path, its own separate switch, and
    a hard safety-clamp independent of the LP's own constraints) is a
    later, separate change, not something this toggle can accidentally
    reach early.

    Called from _blocking() on the same worker thread as sw.main() and
    solver_writer.ha_get()'s own native branch -- see this module's own
    top-of-file docstring for why a plain hass.states.get() from that
    thread is the accepted, already-established pattern here, not a new
    risk this function introduces. `sw` (the already-imported
    solver_writer module) is passed in from that same caller rather
    than re-imported here, so this function has no import concerns of
    its own. sw.ha_post_state() is itself thread-safe in native mode
    (routes through hass.add_job() internally -- see its own docstring),
    so calling it from this worker thread is the same already-proven
    pattern every other native-mode entity push in this codebase uses.
    Wrapped so a bug here can never turn a successful solve into a
    failed one -- this is pure observation, never worth costing the
    real plan a publish.
    """
    try:
        dry_run = hass.states.get("switch.nimbus_solver_dispatch_dry_run")
        # Two genuinely different conditions, split (2026-09-02, nimbus
        # issue #326, Mark Purcell). A MISSING entity is an install-
        # integrity problem worth surfacing; a switch that is simply OFF
        # is the ordinary steady state for every household not currently
        # evaluating dry-run, and warning about it once per ~5-minute
        # solve cycle drowns real signal -- measured live on Mark's
        # install at 11 of these lines in a 16-minute window, part of a
        # 41-of-100-line recurring-WARNING log share.
        #
        # This does NOT weaken the 2026-08-28 hardening above: that
        # argument was about the dry-run OBSERVATION log (the INFO line
        # further down, reporting what a real run would have dispatched),
        # which stays where it is. Absence-of-a-run is not observation-
        # of-a-run. The three sibling warnings below stay WARNING too --
        # each is a genuine anomaly in the dry-run mechanism itself.
        if _startup_absence("dry_run_switch", dry_run is not None):
            _LOGGER.warning(
                "Nimbus Dispatch (dry-run): switch.nimbus_solver_dispatch_dry_run "
                "entity has been missing for over %.0f s -- longer than any "
                "startup race, dispatch dry-run cannot proceed (nimbus issue #1482)",
                _NOT_CONFIGURED_WARN_AFTER_S,
            )
        if dry_run is None:
            return
        if dry_run.state != "on":
            _LOGGER.debug(
                "Nimbus Dispatch (dry-run): skipping this cycle -- switch state is "
                "%s (expected 'on')",
                dry_run.state,
            )
            return
        # nimbus #1658: this solve's own published plan, not hass.states --
        # in native mode the publish lands asynchronously, so the state
        # machine still holds the previous solve's plan at this point.
        last_posted = getattr(sw, "last_posted", None)
        posted = (
            last_posted("sensor.nimbus_solver_battery_forecast")
            if callable(last_posted)
            else None
        )
        forecast_state = (
            _PostedState(posted[0], posted[1])
            if isinstance(posted, tuple) and isinstance(posted[1], dict)
            else hass.states.get("sensor.nimbus_solver_battery_forecast")
        )
        if _startup_absence("battery_forecast", forecast_state is not None):
            _LOGGER.warning(
                "Nimbus Dispatch (dry-run): skipping -- "
                "sensor.nimbus_solver_battery_forecast has had no state for over "
                "%.0f s (nimbus issue #1482)",
                _NOT_CONFIGURED_WARN_AFTER_S,
            )
        if forecast_state is None:
            return
        periods = forecast_state.attributes.get("forecast") or []
        if not periods:
            _LOGGER.warning(
                "Nimbus Dispatch (dry-run): skipping this cycle -- "
                "sensor.nimbus_solver_battery_forecast exists (state=%s) but its "
                "own 'forecast' attribute is empty -- the main solve just pushed "
                "a state update this same cycle, so this is a real, otherwise-"
                "silent gap worth knowing about if it recurs",
                forecast_state.state,
            )
            return
        current = periods[0]
        battery_kw = current.get("battery_kw")
        if battery_kw is None:
            _LOGGER.warning(
                "Nimbus Dispatch (dry-run): skipping this cycle -- "
                "forecast[0] has no 'battery_kw' key (keys present: %s)",
                sorted(current.keys()) if isinstance(current, dict) else type(current),
            )
            return
        # nimbus issue #1333: say WHICH dispatch path is meant. The previous
        # wording was "no command sent, live dispatch is not implemented yet"
        # -- true of this function, false as a statement about the install, and
        # nothing in the line said which. On the reference household Nimbus has
        # driven real Modbus dispatch daily for weeks via an HA automation that
        # reads the published plan; a reader (or an agent reading a log) had
        # every reason to conclude from this line that the plan was inert. That
        # exact misreading already produced a production false alarm, and it is
        # the kind of claim that ages badly in silence: it was accurate when
        # written, and what changed was elsewhere, so nothing ever prompted a
        # revisit of this file.
        _LOGGER.info(
            "Nimbus Dispatch (dry-run): current-period plan is %.2f kW "
            "(positive=discharge, negative=charge) -- this integration-internal "
            "dispatch path sends no command. Whether anything acts on this plan "
            "depends on the install's own dispatch automation, which this code "
            "cannot see.",
            battery_kw,
        )
        sw.ha_post_state(
            "sensor.nimbus_solver_dispatch_dry_run",
            round(float(battery_kw), 3),
            {
                "soc_pct": current.get("soc_pct"),
                "grid_import_kw": current.get("grid_import_kw"),
                "grid_export_kw": current.get("grid_export_kw"),
                "import_price": current.get("import_price"),
                "export_price": current.get("export_price"),
                "period_time": current.get("time"),
                "dry_run_enabled": True,
                "dispatch_direction": current.get("dispatch_direction"),
                "dispatch_source_a_label": current.get("dispatch_source_a_label"),
                "dispatch_source_a_pct": current.get("dispatch_source_a_pct"),
                "dispatch_source_b_label": current.get("dispatch_source_b_label"),
                "dispatch_source_b_pct": current.get("dispatch_source_b_pct"),
            },
        )
    except Exception:  # observation-only, must never affect the real solve
        _LOGGER.exception("Nimbus Dispatch (dry-run): logging failed, ignoring")


def _run_one_cycle(hass: HomeAssistant) -> bool:
    """The actual blocking body of one Solver cycle -- module-level, not a
    nested closure inside async_run_solve(), specifically (2026-09-03) so
    it's directly, synchronously unit-testable (`_run_one_cycle(fake_hass)`)
    without needing to also mock hass.async_add_executor_job's own
    thread/executor-job plumbing just to exercise this function's own
    logic. Called from async_run_solve() below via
    `hass.async_add_executor_job(_run_one_cycle, hass)`, unchanged in
    behaviour from when this was inline.
    """
    # _ensure_ready() deliberately called IN HERE, not before
    # hass.async_add_executor_job() below (2026-08-23, real bug found
    # live on the reference household's own first-ever restart with
    # this feature enabled -- HA's own blocking-call detector caught
    # solver_writer.py's module-level TOKEN_PATH file read happening
    # ON THE EVENT LOOP, because _ensure_ready()'s own lazy `from .
    # import solver_writer` -- which executes that module's full
    # top-level code, including the token read, the FIRST time it's
    # called -- was being invoked synchronously before this executor
    # job even started. Only ever bites the very first call (every
    # later call just returns the already-cached module, a trivial,
    # genuinely non-blocking check) -- matches exactly one warning
    # in the real log, not one per cycle. Moving the whole call in
    # here means even that first-ever import (and its own blocking
    # disk I/O) correctly happens on the worker thread.
    global _import_error_notified
    try:
        sw = _ensure_ready(hass)
    except (ImportError, ModuleNotFoundError) as e:
        # Bronze test-before-setup/test-before-configure (2026-08-23):
        # before this, an import failure here (most commonly no
        # highspy wheel for this host's architecture -- see the top-
        # level README's own 64-bit-host caveat) propagated straight
        # out of this function, up through async_run_solve() -- directly
        # violating that function's own documented "never raises"
        # contract, and __init__.py's own periodic-solve callback has
        # zero try/except of its own, trusting that contract
        # completely. The real, user-visible effect was a generic
        # "Error in periodic task" from HA's own dispatcher every
        # _SOLVER_INTERVAL, with the actual cause (a missing
        # dependency) buried in a traceback nobody would think to
        # read as "go check your architecture." Fixed the same way
        # solver_writer.py's own _notify_load_forecast_error_once()
        # already handles a different class of setup failure -- a
        # real, clear persistent_notification, fired once (not every
        # cycle; see _import_error_notified's own comment above for
        # why in-memory, not a file sentinel, is the right choice
        # here specifically).
        _LOGGER.error(
            "Nimbus Solver: failed to import required dependencies (%s) -- "
            "the Solver cannot run until this is fixed. See the top-level "
            "README's 64-bit-host (amd64/aarch64) requirement.",
            e,
        )
        if not _import_error_notified:
            _import_error_notified = True
            hass.add_job(
                hass.services.async_call,
                "persistent_notification",
                "create",
                {
                    "title": "Nimbus Solver: missing dependency",
                    "message": (
                        f"The Solver failed to start: {e}\n\n"
                        "This usually means `highspy` has no compiled wheel "
                        "for this host's CPU architecture -- confirmed "
                        "available for amd64/aarch64 only. Check `uname -m` "
                        "and see the top-level README's Solver section. "
                        "The Nimbus Forecaster (load predictions) is "
                        "completely unaffected and continues working "
                        "normally regardless."
                    ),
                    "notification_id": "nimbus_solver_import_error",
                },
            )
        return False
    global _consecutive_lock_skips, _single_skip_total, _consecutive_not_configured
    global _not_configured_since, _not_configured_warned
    global _rerun_requested
    if not sw.acquire_lock():
        _consecutive_lock_skips += 1
        _rerun_requested = True
        # nimbus issue #315 made this a WARNING, because the silent-skip
        # mechanism behind "fires every ~44 min" had zero log breadcrumb,
        # and added the count so "a real multi-tick stall (several of
        # these in a row) is visibly distinct from one ordinary, harmless
        # overlap."
        #
        # nimbus issue #945: it was not distinct -- both logged at
        # WARNING, so telling them apart meant reading the number.
        # Measured on a real install: 99 WARNINGs in 63 minutes, every
        # one of them `consecutive skips: 1`. Since the counter resets on
        # every successful acquire, that is skip/succeed/skip/succeed --
        # a stream of exactly the case #315 itself called harmless, and
        # expected whenever a cycle runs longer than a tick (acquire_
        # lock()'s own docstring records a measured 45-52 s solve).
        #
        # A WARNING stream that is almost always benign is how the #757
        # and #773 signals got buried; v0.94.306 and v0.94.297 both had
        # to clean up precisely this. So the tiers now say what #315
        # meant:
        if _consecutive_lock_skips == 1:
            _single_skip_total += 1
            _LOGGER.debug(
                "Nimbus Solver: previous cycle still in progress -- "
                "skipping this tick (single overlap, self-heals next "
                "tick; %d since startup)",
                _single_skip_total,
            )
            # ...but a PERSISTENT skip/succeed alternation is not
            # harmless even though each skip is: it means main()
            # routinely overruns the tick, so the solver is effectively
            # running at a fraction of its configured cadence. Quieting
            # the single skip outright would delete the only signal that
            # exists for that today, so it is summarised periodically
            # instead -- roughly 4 lines an hour at the rate measured
            # above, against 99.
            #
            # solve_seconds cannot answer this: it times the LP solve,
            # not the whole cycle, which also runs every non-essential
            # publish (weather mirrors, quality report, counterfactual,
            # backtest, solar delivery ratio) -- none of which has its
            # own timeout, per this module's own note above.
            if _single_skip_total % _SINGLE_SKIP_SUMMARY_EVERY == 0:
                _LOGGER.warning(
                    "Nimbus Solver: %d single-tick overlaps since startup "
                    "-- each one self-healed, but a cycle routinely "
                    "overrunning its tick means the solver is running "
                    "below its configured cadence (nimbus issue #945)",
                    _single_skip_total,
                )
        else:
            _LOGGER.warning(
                "Nimbus Solver: previous cycle still in progress -- skipping "
                "this tick (consecutive skips: %d)",
                _consecutive_lock_skips,
            )
        return False
    global _cycles_started, _cycle_running
    _consecutive_lock_skips = 0
    _rerun_requested = False
    _cycles_started += 1
    _cycle_running = True
    cycle_started = time.monotonic()
    try:
        sw.main()
        _log_dispatch_dry_run(hass, sw)
        # nimbus issue #1296: a cycle that got this far is configured, so the
        # consecutive count must go back to zero -- otherwise one transient
        # tick early in an uptime would make an unrelated transient hours
        # later look like a persistent misconfiguration.
        if _not_configured_warned:
            _LOGGER.info(
                "Nimbus Solver: configured again after %d not-configured "
                "cycles -- solving normally (nimbus issue #1466)",
                _consecutive_not_configured,
            )
        _consecutive_not_configured = 0
        _not_configured_since = None
        _not_configured_warned = False
        _log_missing_input(None)
        return True
    except solver_shared.MissingInput as e:
        # No plan rather than one built on a zero (solver_shared.needed_num).
        # Said once until it reads again; the setup check raises the Repair
        # if it lasts.
        _log_missing_input(str(e))
        return False
    except RuntimeError as e:
        # fetch_solver_config()'s own "Solver settings not configured
        # yet" message -- expected on a fresh install before the
        # wizard's been run, not a real error.
        #
        # nimbus issue #1296 (Mark Purcell, IV&V #1289): TIERED, the same way
        # the lock-skip path above (#945) and the HTTPError race below (#365
        # item 6) already are. This branch warned unconditionally, and
        # `sensor.py`'s own #85 comment documents the one-tick false positive
        # it could not distinguish: a `number.nimbus_solver_*` entity briefly
        # `unknown` during `RestoreEntity` makes
        # `sensor.nimbus_solver_config` read as unconfigured for a single
        # cycle and then self-heal. Warning on that is the "#757/#773 signal
        # buried in noise" pattern #945 was written to avoid.
        #
        # The escalation is what keeps this honest: a genuinely unconfigured
        # install never self-heals, so it crosses the threshold on its very
        # next cycle and gets a louder message than before, naming the
        # persistence. Only the transient case is quieted.
        _consecutive_not_configured += 1
        now = time.monotonic()
        if _not_configured_since is None:
            _not_configured_since = now
        persisted_s = now - _not_configured_since
        if persisted_s < _NOT_CONFIGURED_WARN_AFTER_S or _not_configured_warned:
            _LOGGER.debug(
                "Nimbus Solver: %s (occurrence %d, %.0f s into this episode "
                "-- not warning: startup restore self-heals, nimbus issues "
                "#1296/#1466)",
                e,
                _consecutive_not_configured,
                persisted_s,
            )
        else:
            _not_configured_warned = True
            _LOGGER.warning(
                "Nimbus Solver: %s (persisted for %.0f s across %d consecutive "
                "cycles -- longer than any startup restore, so this is a real "
                "configuration gap; logged once per episode -- nimbus issues "
                "#1296/#1466)",
                e,
                persisted_s,
                _consecutive_not_configured,
            )
        return False
    except urllib.error.HTTPError as e:
        # nimbus issue #365 (Mark Purcell, codebase review), item 6: a
        # genuine, EXPECTED race on startup -- the startup-solve task
        # (__init__.py) can fire before the `sensor` platform's own
        # async_setup_entry has finished adding NimbusSolverConfigSensor.
        # ha_get()'s native branch (solver_writer.py's own
        # _native_http_error()) correctly raises exactly this shaped
        # 404 when hass.states.get() finds nothing yet -- this is NOT
        # evidence _NATIVE_HASS itself failed to register (confirmed by
        # reading the code: _ensure_ready() always calls set_native_hass()
        # before sw.main() runs, on every attempt including the first).
        # Previously fell through to the generic `except Exception`
        # below, dumping a full traceback on every startup-retry attempt
        # until the sensor platform caught up. Recognized by name here
        # instead: one clean line, self-recovers via the existing
        # bounded startup-retry loop exactly as before, zero behaviour
        # change beyond the log line itself.
        if e.code == 404 and e.url == "native://sensor.nimbus_solver_config":
            _LOGGER.warning(
                "Nimbus Solver: sensor.nimbus_solver_config not registered yet "
                "(startup race with the sensor platform) -- will retry"
            )
            return False
        _LOGGER.exception("Nimbus Solver: solve cycle failed")
        return False
    except Exception:
        _LOGGER.exception("Nimbus Solver: solve cycle failed")
        return False
    finally:
        cycle_duration = time.monotonic() - cycle_started
        # nimbus issue #315's own proposed fix #3 (degraded-cadence
        # warning), scoped to the one call (sw.main()) that actually
        # holds the lock for its whole duration -- if THIS is ever
        # what's slow, it now shows up here instead of only inferred
        # after the fact from a string of skipped ticks above.
        if cycle_duration > _SLOW_CYCLE_THRESHOLD_S:
            _LOGGER.warning(
                "Nimbus Solver: cycle took %.1fs (> %.0fs threshold) -- "
                "this cycle held the lock long enough to cause "
                "subsequent phase-locked ticks to skip",
                cycle_duration,
                _SLOW_CYCLE_THRESHOLD_S,
            )
        else:
            _LOGGER.debug("Nimbus Solver: cycle took %.1fs", cycle_duration)
        _cycle_running = False
        sw.release_lock()


def request_follow_up_if_running() -> bool:
    """True when a cycle is running now: it is asked for one follow-up when
    it finishes (the same request a tick that finds it running leaves), so
    the caller need not start another. False when nothing is running."""
    global _rerun_requested
    if not _cycle_running:
        return False
    _rerun_requested = True
    return True


def defer_price_trigger(**context) -> bool:
    """Leave a price change's latency context for the follow-up the running
    cycle will run (`record_solve_completed()`'s keyword arguments). Only
    while that follow-up is still pending: once it has started, a sample
    recorded later would time another solve, so the sample is dropped
    instead. Returns whether it was left."""
    global _deferred_price_trigger
    if not _rerun_requested:
        return False
    _deferred_price_trigger = dict(context)
    return True


def _answer_deferred_price_trigger(ok: bool) -> None:
    global _deferred_price_trigger
    context, _deferred_price_trigger = _deferred_price_trigger, None
    if ok and context is not None:
        record_solve_completed(**context)


def _take_rerun_request() -> bool:
    global _rerun_requested
    requested, _rerun_requested = _rerun_requested, False
    return requested


async def async_run_solve(hass: HomeAssistant) -> bool:
    """Run one real Solver cycle in-process, right now. Returns True on a
    genuine, successful push to sensor.nimbus_solver_battery_forecast;
    False on any handled failure (Solver settings not configured yet, a
    previous cycle still genuinely in progress, a real solve error) --
    never raises. Called from a periodic timer (__init__.py), where one
    bad cycle must never take down the next one, and safe to call
    directly too (e.g. a future "solve now" button).

    Thin wrapper around _run_one_cycle() -- see that function's own
    docstring for why the actual body lives there, as a plain module-level
    function, rather than inline here. Also records the dispatched future
    in _in_flight_future (see its own comment above) so async_unload_
    entry() can wait for a genuinely-running cycle to finish before
    tearing down platforms, regardless of which caller started it.
    """
    global _in_flight_future

    # nimbus issue #937 stage 3: make sure the day-ahead snapshots are in
    # memory BEFORE dispatching the executor job. The scorer runs on that
    # worker thread and cannot await a Store read, so whatever it needs has
    # to already be resident by the time it looks.
    #
    # Cheap after the first call -- it reads the module-level cache #1295
    # introduced, so this is a dict lookup on all but one cycle per HA start.
    # Failure is swallowed inside the helper: an empty cache yields a
    # "no snapshot" reason on the report, never a broken solve.
    entry_id = _entry_id_for_snapshot(hass)
    if entry_id:
        from .forecast_snapshot_store import async_ensure_snapshots_loaded

        await async_ensure_snapshots_loaded(hass, entry_id)

    any_ok = False
    for follow_up in (False, True):
        started_before = _cycles_started
        future = hass.async_add_executor_job(_run_one_cycle, hass)
        # A tick that only finds the lock taken must leave the running
        # cycle's future in place, for wait_for_in_flight_solve().
        previous = _in_flight_future
        _in_flight_future = future
        try:
            ok = await future
        finally:
            if _in_flight_future is future:
                running = previous is not None and not previous.done()
                _in_flight_future = previous if running else None
        ran = _cycles_started > started_before
        any_ok = any_ok or ok
        if follow_up and ran:
            _answer_deferred_price_trigger(ok)
        if follow_up or not ran or not _take_rerun_request():
            break
        _LOGGER.debug(
            "Nimbus Solver: a tick or price change arrived during that cycle "
            "-- running one follow-up now instead of waiting for the next tick"
        )
    ok = any_ok

    # The "Nimbus cannot make a plan" Repair appears, or clears, as soon as
    # the failing state flips, not at the next 15-minute health refresh.
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is not None:
        from .setup_health import async_note_solve_outcome

        await async_note_solve_outcome(hass, entry)

    # nimbus issue #937: capture today's day-ahead forecast, once per local
    # day, on the first solve that succeeds. Here rather than inside
    # _run_one_cycle() because that body runs on a worker thread and a Store
    # write must be awaited on the event loop.
    #
    # Only after a genuine success: a failed cycle has published nothing, so
    # there is no forecast to capture and filing an empty one would record a
    # forecast the solver never made.
    #
    # Swallowed by the helper itself -- a diagnostic must never turn a
    # successful solve into a reported failure.
    if ok and entry_id:
        from .forecast_snapshot_store import async_capture_todays_snapshot

        await async_capture_todays_snapshot(hass, entry_id)

        # nimbus issue #1355: archive the published quality score whenever it
        # is new or has changed (the ~06:00 settled rescore replaces the
        # provisional midnight figure). A dict lookup and a tuple compare on
        # every cycle where nothing changed; swallowed by the helper itself.
        from .quality_history_store import async_capture_quality_day

        await async_capture_quality_day(hass, entry_id)

        # nimbus issue #1657 gate 2: keep what this solve decided on, so a
        # past decision can be replayed. Reads the plan just published (the
        # rows the LP returned) on the event loop; disk writes are batched in
        # the executor. Swallowed by the helper itself.
        from .decision_inputs_store import async_capture as _capture_decision_inputs

        await _capture_decision_inputs(hass, entry_id)

        # The nightly record (energy_ledger.py): the plan as the night begins,
        # and what the meters say when it is over. Read-only.
        if entry is not None:
            from .night_record import async_after_solve

            await async_after_solve(hass, entry)

            # What 1 % of the battery really gives (battery_curve.py), learned
            # once a day in the background. In shadow: no plan reads it.
            from .battery_learner import schedule as schedule_battery_learner

            schedule_battery_learner(hass, entry)
            await _async_price_learning(hass)
    return ok


_LEARNED_PRICES_NEWS = {
    "started": (
        "Nimbus: your plan now uses the learned prices",
        (
            "They have proved themselves on your own days. Nothing else changes: your "
            "P2P blocks, limits and settings are as they were. If they stop earning, "
            "Nimbus leaves them by itself. The Scorecard tab shows what they earn."
        ),
    ),
    "stopped": (
        "Nimbus: your plan no longer uses the learned prices",
        (
            "They have stopped earning, so your plan is back on the price forecast as "
            "it is. There is nothing for you to do: Nimbus keeps testing them, and uses "
            "them again once they are proved again. The Scorecard tab shows how it goes."
        ),
    ),
}


async def _async_price_learning(hass: HomeAssistant) -> None:
    """Show what the learned prices are worth, and say when the plan starts or
    stops using them. Never raises."""
    from .solver_inputs import price_learning

    try:
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        shown = price_learning.view()
        if shown is not _PRICE_LEARNING_SHOWN.get("view"):
            _PRICE_LEARNING_SHOWN["view"] = shown
            async_dispatcher_send(hass, price_learning.SIGNAL_UPDATED)
        news = _LEARNED_PRICES_NEWS.get(price_learning.take_news() or "")
        if news is None:
            return
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass, news[1], title=news[0], notification_id="nimbus_learned_prices"
        )
    except Exception:
        _LOGGER.debug("Nimbus: price learning not shown", exc_info=True)


_PRICE_LEARNING_SHOWN: dict = {}


def _entry_id_for_snapshot(hass: HomeAssistant) -> str | None:
    """The hub's own config entry id, for the snapshot Store's key.

    Returns None rather than guessing when there is no single loaded entry --
    the Store name is per-entry, and writing one install's forecast under
    another's key would be worse than not capturing it.
    """
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:  # noqa: BLE001 -- see async_run_solve's own comment
        return None
    loaded = [e for e in entries if getattr(e, "entry_id", None)]
    if len(loaded) != 1:
        return None
    return str(loaded[0].entry_id)


async def wait_for_in_flight_solve(timeout: float = _SLOW_CYCLE_THRESHOLD_S) -> None:
    """Called from async_unload_entry(), after every solve TRIGGER (timer,
    price-watcher, startup-retry task) has already been cancelled/unsubbed
    but BEFORE platforms are torn down -- so a cycle that was already
    genuinely running on its worker thread gets to finish (including its
    own ha_post_state() calls, which still succeed normally since nothing
    has been torn down yet) instead of racing teardown with an
    uninterruptible executor job. A no-op when nothing is in flight.

    Bounded by `timeout` (defaults to the same 120s _SLOW_CYCLE_THRESHOLD_S
    already used to flag a suspiciously slow cycle elsewhere in this file)
    rather than waiting indefinitely -- an unload/reload that never
    completes is a worse outcome than the rare late write this whole
    mechanism exists to prevent. Logs a warning and returns (does not
    raise) on timeout or any other failure of the in-flight solve itself;
    either way, reset_module_state() right after this call still gives a
    clean slate for whatever comes next.
    """
    future = _in_flight_future
    if future is None:
        return
    try:
        await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
    except TimeoutError:
        _LOGGER.warning(
            "Nimbus Solver: a solve cycle was still running %.0fs into unload -- "
            "proceeding with teardown anyway rather than blocking indefinitely",
            timeout,
        )
    except asyncio.CancelledError:
        # Real bug found live in CI (2026-09-05): async_unload_entry()
        # calls old_startup_task.cancel() on the startup-retry task
        # immediately before this function runs. If that task was
        # suspended awaiting THIS SAME shared `future` (e.g. the
        # executor job hadn't started running yet), asyncio's own Task
        # machinery propagates the cancel into `future` itself --
        # asyncio.shield() only protects against the OUTER wait being
        # cancelled, not the wrapped future being cancelled by some
        # other means, so that CancelledError legitimately propagates
        # out of asyncio.wait_for() here. CancelledError is not a
        # subclass of Exception (Python 3.8+), so the broader except
        # below never caught it -- it was escaping this function
        # entirely, aborting async_unload_entry() mid-teardown and
        # leaving platforms/timers uncancelled (confirmed live: a real
        # CI failure, "Lingering timer after job ..." +
        # asyncio.exceptions.CancelledError, in a reload-loop test).
        # A cancelled future never ran at all -- nothing to wait for,
        # safe to just proceed with teardown.
        _LOGGER.debug(
            "Nimbus Solver: in-flight solve future was cancelled before "
            "it started running -- nothing to wait for"
        )
    except Exception:
        # The in-flight cycle's own failure (if any) was already logged by
        # _run_one_cycle()'s own except clauses -- this is purely about
        # waiting for it to finish, not re-reporting its outcome. Debug
        # only (not warning) since this is expected to be unreachable in
        # practice: _run_one_cycle() never raises (see async_run_solve()'s
        # own "never raises" contract), this is defense in depth only.
        _LOGGER.debug(
            "Nimbus Solver: wait_for_in_flight_solve's own await raised", exc_info=True
        )
