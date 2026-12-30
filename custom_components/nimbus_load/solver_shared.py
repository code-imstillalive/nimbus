"""The HA-I/O and config-resolution core shared by every reporting
function `solver_writer.py`'s own god-module still carries.

nimbus issue #1301 (Phase 2), prerequisite step "2a" -- spec 001
(`docs/specs/001-solver-shared-ha-io-core.md`, #1347). Phase 2 needs to
move eight reporting functions out of `solver_writer.py` into
`solver_reports/{quality,backtest,counterfactual,flex}.py`. Measured by
`tests/analyse_module_dependencies.py --phase 2`: all eight depend on a
shared set of module-level names still living in `solver_writer.py` --
none of which are reporting logic. They are recorder access (`ha_get`,
`ha_post_state`, `fetch_entity_history_range`,
`fetch_entity_attribute_history_range`, `resample_history_nearest`,
`resample_history_mean`), config resolution (`_cfg_num`, `_cfg_int`,
`resolve_effective_capacity_kwh`, `import_fee_rate`,
`fetch_p2p_fixed_export_kw`, `p2p_bonus_price_by_period`), and small
utilities (`_LOGGER`, `LOCAL_TZ`, `_local`, `_kw_scale_factor`,
`_version_stamp`, `TIER1_PERIOD_HOURS`, `TIER2_PERIOD_HOURS`,
`MAX_TIER1_HOURS`). This module gives them a home below
`solver_reports/` in the tech-debt plan's own layer map, so Phase 2's
own extraction has something to import from instead of reaching back
into `solver_writer.py`.

This module does NOT move the eight reporting functions themselves --
that is Phase 2 proper (2b-2e), against this module once it exists.

**Bodies moved verbatim, signatures unchanged** -- this is a pure
relocation, not a redesign. Every name here keeps a re-export in
`solver_writer.py` (the façade decision spec 001 records at length: 48
`ha_get` monkeypatch sites and 29+ `ha_post_state` ones make retargeting
every call site in the same PR a large, error-prone diff for zero
behavioural gain).

**`_LOGGER` is a genuine alias, not a separately-created logger.** This
module creates the one real `_LOGGER = logging.getLogger(__name__)`
(`nimbus_load.solver_shared`), and `solver_writer.py` imports it rather
than creating its own -- `solver_writer._LOGGER is solver_shared._LOGGER`,
confirmed by a real identity test, not two independent loggers under
different names. An earlier draft of spec 001 had this backwards
(`solver_writer.py` keeping its own independently-created `_LOGGER`, on
the theory that some test asserts on a logger's own name); peer review
(PR #1347) actually ran that check rather than assuming it and found the
opposite: zero tests assert a logger by name string, while four existing
suites (the solar-input suite, the battery-participant suite, the
solar source-shape suite and the achieved-energy suite, all since
retired, #1837) capture log
lines via `assertLogs(solver_writer._LOGGER, ...)` on modules that log
through the six `solver_inputs/*.py` files this same spec repoints onto
`solver_shared`'s own logger. Since `assertLogs` on a Logger *object*
only captures records logged through that exact object (Python's
logging hierarchy is name-based, and `nimbus_load.solver_writer`/
`nimbus_load.solver_shared` are siblings, not ancestor/descendant),
keeping them as two separate loggers would have broken those four
suites the moment the six modules repoint -- aliasing is what keeps
them passing.

**The alias does NOT make `patch.object(solver_writer, "_LOGGER", ...)`
equivalent to `patch.object(solver_shared, "_LOGGER", ...)`, though.**
`patch.object` replaces a NAMESPACE BINDING on whichever module you name,
not the underlying object everywhere it's referenced -- a function
defined here (e.g. `resolve_effective_capacity_kwh`) resolves `_LOGGER`
from THIS module's own globals at call time, so a test that needs to
intercept its logging has to patch `solver_shared._LOGGER` specifically
(nimbus issue #861's exact failure mode, same as any other name in this
file). `assertLogs` has no such gap because it takes a live object
reference rather than a namespace+name pair.

**The injected `hass` lives HERE, on `NATIVE`, not on `solver_writer`**
(nimbus issue #1437). It used to be `solver_writer._NATIVE_HASS`, a module
name REBOUND by `set_native_hass()` -- spec 001's own named exception, since
a rebound name cannot be imported (an import freezes it at `None`), so every
reader went through the deferred `_solver_writer()` seam. `NATIVE` is a
holder whose identity never changes and whose `hass` attribute is mutated,
so any module can import it at module scope and read `NATIVE.hass` at call
time. `solver_writer` re-exports it, so `solver_writer.NATIVE is NATIVE`.

**Native only** (#2289 item 5): every read and write goes through
`NATIVE.hass`. The REST transport, `HA_BASE` and `_load_token()` are gone;
with no `hass` attached, a read fails or comes back empty and a post is
dropped.

**Two private companions moved alongside their one real caller**, neither
literally named in spec 001's own 19-name interface list because neither
is itself a Phase-2 blocker -- but both are genuine, load-bearing
dependencies of a name that IS, confirmed via
`tests/analyse_module_dependencies.py --functions <name>` before moving
anything: `_native_http_error` (ha_get's own native-mode 404 shape) and
`_warn_if_attrs_exceed_recorder_cap` (+ its own `_MAX_STATE_ATTRS_BYTES`/
`_OVERSIZE_ATTRS_WARNED` state, `ha_post_state`'s own #944 recorder-cap
diagnostic). Also moved for the identical reason: `NETWORK_FEE_BLOCK_KEYS`
(`import_fee_rate`'s own private table), `P2P_BLOCK_KEYS` (`fetch_p2p_
fixed_export_kw`'s own), `_SOH_RANGE_WARNED` (`resolve_effective_capacity_
kwh`'s own dedup state -- still reached as `solver_writer._SOH_RANGE_
WARNED` by an existing test, which the re-export keeps working since it's
the identical mutable `set` object either way), `_nimbus_version` (`_version_
stamp`'s own `@functools.cache`d manifest reader -- also has a second,
staying caller inside `_carry_forward_quality_history`, which keeps
resolving it correctly via the re-exported binding in `solver_writer`'s own
namespace), `parse_iso` (a genuinely shared helper with many staying
callers too, moved wholesale since it is a pure function with no test
depending on its literal definition site), and `_ENTITY_UPDATE_HANDLERS`/
`_NATIVE_MANAGED_ENTITY_IDS` (`ha_post_state`'s own native dispatch-table
state -- also read by `register_entity_handler()`/`unregister_entity_
handler()`, which stay in `solver_writer.py` and keep working against the
identical re-exported dict/frozenset objects).
"""

from __future__ import annotations

import bisect
import functools
import io
import json
import logging
import math
import os
import threading
import time
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

try:
    from . import recording
    from .power_input_check import (
        is_energy_unit,
        is_non_power_unit,
        warn_non_power_once,
        warn_refused_input_once,
    )
    from .power_units import power_scale_to_kw
except ImportError:  # pragma: no cover - standalone/cron path
    import recording  # type: ignore[no-redef]
    from power_input_check import (  # type: ignore[no-redef]
        is_energy_unit,
        is_non_power_unit,
        warn_non_power_once,
        warn_refused_input_once,
    )
    from power_units import power_scale_to_kw  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)


class _NativeContext:
    """Where the in-process `hass` lives (nimbus issue #1437).

    `hass` is None in the standalone/cron/REST deployment and a real
    `HomeAssistant` once `solver_writer.set_native_hass()` has run inside the
    integration. The point is the STABLE IDENTITY: `NATIVE` is created once
    and never rebound, only its `hass` attribute is mutated -- so
    `from .solver_shared import NATIVE` is safe at module scope, where
    importing the old rebound `_NATIVE_HASS` name froze it at `None`.

    `__slots__` is deliberate: a misspelt write (`NATIVE.has = stub`) raises
    AttributeError instead of silently creating an attribute nothing reads --
    the silent-no-op class #1434 is about, closed for this object by
    construction.

    Tests set it with `patch.object(solver_writer.NATIVE, "hass", stub)` or
    plain assignment; both write the one object every reader reads.
    """

    __slots__ = ("hass",)

    def __init__(self) -> None:
        self.hass = None


NATIVE = _NativeContext()


# ---------------------------------------------------------------------------
# Local-timezone conversion + the tiered-horizon period constants.
# ---------------------------------------------------------------------------

LOCAL_TZ = ZoneInfo(os.environ.get("NIMBUS_SOLVER_TIMEZONE", "Australia/Brisbane"))


def _local(ts):
    """The same instant, expressed in the household's OWN timezone.

    Every hour-of-day decision in this file -- the P2P window, network
    fee tiers, scheduled discharge cost, salvage value, the self-consume
    block, EV departure -- is a statement about LOCAL wall-clock time. A
    household's 17:00 P2P block is 17:00 where they live, not 17:00 UTC.

    Reading `.hour` straight off a datetime silently makes that decision
    depend on whatever timezone the CALLER attached, which is not a
    property this file controls: the same functions are reached from the
    native integration, from the cron writer, and from a service call
    whose `start` a user types. On the daily path `grid_times` carry
    UTC -- visible in the report's own j_ref_hourly keys, which are
    stamped +00:00 -- so a bare `gt.hour` gated the reference
    household's real 17:00-24:00 P2P block against 17:00-24:00 UTC,
    i.e. 03:00-10:00 Brisbane. That is their solar CHARGING window,
    where grid export is genuinely ~0, so the scorer recorded a 12 kW x
    7 h commitment as entirely undelivered: p2p_commitment_shortfall_kwh
    76.9 against a real value near zero, which then lands straight on
    j_ach and depresses EPR.

    This file's own line 249 records the same fault being found and
    fixed at ONE site; the pattern that allowed it was left everywhere
    else.

    So: convert explicitly, never trust the input. On a datetime already
    in LOCAL_TZ this is an exact no-op.

    A NAIVE datetime is returned unchanged rather than guessed at.
    `.astimezone()` on a naive value silently assumes the machine's own
    timezone -- a second, different wrong answer. Unchanged is exactly
    the previous behaviour, so this can never make a naive caller worse.
    """
    return ts.astimezone(LOCAL_TZ) if getattr(ts, "tzinfo", None) is not None else ts


# Tiered horizon (2026-08-16, real ask: "how about 5 days forecast?" /
# "how about 96hrs?"), same real architecture HAEO's own horizon already
# uses ("minute-resolution tiers for the first 5 minutes, then 5-min
# tiers, then hourly" -- this project's own documented HAEO design).
#
# Tiered horizon: 1-minute periods for the first TIER0_MINUTES, 5-minute
# periods to 24 h, then coarser, so a 96 h horizon stays a few hundred
# periods; the LP's solve time grows roughly cubically with period count.
# Far periods are coarse where the price forecasts have already run out. A
# solve slower than the tick skips a tick (the overlap guard), never runs
# twice.
TIER0_MINUTES = 5.0  # ultra-fine tier: how far out 1-min resolution runs
TIER0_PERIOD_MINUTES = 1.0
# nimbus issue #451 (Mark Purcell): TIER1_HOURS used to be a fixed 24.0 --
# tier1's own 5-min resolution ran for a full real day regardless of what
# the upstream price data could actually support at that resolution.
# Real finding: Nimbus does not have a genuine 5-minute-resolution
# forward price for 24h. LocalVolts costsFlexUp/earningsFlexUp is a
# genuine 5-min number, but only for the CURRENT settlement interval;
# AEMO's own PD7DAY predispatch report (the longer-horizon price source)
# is natively 30-min. Every "5-min" period beyond the current+next real
# NEM trading interval was really just one of those 30-min numbers
# stamped six times with compute_5min_offset()'s own historical bump on
# top -- fake precision, paid for in real solver load (365 periods at
# the old shape vs ~200 now). Tier1 is now boundary-snapped to the real
# current + next NEM trading interval (:00/:30) instead of a fixed
# duration -- see build_tiered_grid()'s own docstring for the exact
# mechanism.
TIER1_PERIOD_HOURS = 5.0 / 60.0
TIER2_PERIOD_HOURS = 0.5  # was 1.0 -- matches AEMO PD7DAY's own real 30-min cadence
# The real NEM settlement cadence tier1's snapping and tier2's resolution key off.
TRADING_INTERVAL_MINUTES = 30
TOTAL_HORIZON_HOURS = 96.0  # tier0 + tier1 + tier2 combined span from tier1_start

# The real, ceiling-not-typical max span tier1 can ever be now that it's
# boundary-snapped rather than fixed-duration -- "current + next 30-min
# trading interval" tops out at 60 real minutes (tier1_start landing
# exactly on a :00/:30 mark), never more. Used by the two report-scoring
# functions (compute_daily_quality_report/compute_efficiency_backtest_
# report) to decide whether a scored window fits entirely inside tier1's
# own real span -- see nimbus issues #438/#441 for why this matching
# matters (a report scored at the wrong resolution silently disagrees
# with what the live dispatch it's grading actually did).
MAX_TIER1_HOURS = 1.0


def build_tiered_grid(now: datetime) -> tuple[list[datetime], list[float]]:
    """Real wall-clock period boundaries for the tiered horizon (see the
    TIER1_*/TIER2_* constants' own comment for why this exists).

    Tier 0 (1-min, first 5 real minutes) needs no bridge into tier 1
    (5-min): both are far finer than any real TOU rate boundary (which
    only ever changes on the hour) or NEM trading-interval boundary
    (:00/:30), so there's no alignment concern the way tier1->tier2 has
    -- 5-min periods stack cleanly against 5-min periods regardless of
    exactly where tier0's own 5 minutes happened to end.

    REAL BUG FOUND AND FIXED (2026-08-17, live report with an annotated
    screenshot: "why start on odd number that is weird!!! ... why not
    start with 00, 01, 02, 03, 04, 05, 10, 15, 20"). This function used to
    start tier 0 from raw `now` -- the real wall-clock moment the writer
    happened to run, seconds/microseconds included, no rounding at all.
    Since tier 1 then continued directly from wherever tier 0's own 5
    real minutes happened to land, EVERY period in the whole table
    inherited that same arbitrary offset -- confirmed live via the
    deployed forecast's own raw timestamps landing on :13/:28/:43/:58
    instead of any clean clock mark. (Separately, confirmed live the SAME
    session that this fix's own PREVIOUS version -- 5-min tier1 periods
    at all -- had never actually made it onto the live NUC despite an
    earlier turn's deploy claiming success: the live sensor's own
    `hours` field read a flat 0.25 for every period, the OLD 15-min-only
    build. Both a real code bug and a real deploy failure, found and
    fixed together.)

    Fix: round `now` UP to the next whole real MINUTE (tier 0's own
    start) -- then run 1-min tier-0 periods only as far as the next clean
    5-MINUTE mark (0-4 periods, whatever it actually takes to reach one;
    zero if `now` already rounds onto a clean 5-min mark), so tier 1
    always starts on a genuine :00/:05/:10/... boundary. This is the same
    real "snap to clock, don't drift with whatever `now` happens to be"
    principle already applied to tier 1's own end boundary below.

    nimbus issue #451 (Mark Purcell): tier 1's own END used to be a
    fixed 24h after tier1_start, then tier 2 snapped to the next real
    HOUR boundary. Both replaced: tier1_end now snaps to the end of the
    real NEXT NEM trading interval (:00/:30) after the one containing
    tier1_start -- i.e. tier 1 covers exactly the CURRENT + NEXT real
    30-min trading interval, never more, since that's the genuine limit
    of what LocalVolts/AEMO's own 5-min-resolution price data actually
    covers (see the TRADING_INTERVAL_MINUTES/MAX_TIER1_HOURS constants'
    own comment). Because tier1_end is now itself always a clean :00/:30
    mark (TIER1_PERIOD_HOURS=5min divides evenly into it), tier 2 starts
    exactly on a real trading-interval boundary by construction -- no
    separate bridging period is needed the way the old hour-snapped
    tier1->tier2 boundary required one. TOU rate boundaries (real Peak/
    Off-peak/Shoulder switches, which only ever change on the hour) stay
    correctly aligned too, since every real hour mark is also a :00
    trading-interval mark.
    """
    times: list[datetime] = []
    hours: list[float] = []
    # Real time, not the clock on the wall: stepped in a time zone, a plan that
    # reaches over the night the clocks change had an hour too many or too few,
    # and every price, block and forecast after it sat an hour out.
    zone = now.tzinfo
    if zone is not None:
        now = now.astimezone(UTC)
    minute_start = now.replace(second=0, microsecond=0)
    if minute_start < now:
        minute_start += timedelta(minutes=1)
    tier1_start = minute_start
    while _local(tier1_start).minute % 5 != 0:
        tier1_start += timedelta(minutes=1)
    t = minute_start
    while t < tier1_start:
        times.append(t)
        hours.append(TIER0_PERIOD_MINUTES / 60.0)
        t += timedelta(minutes=TIER0_PERIOD_MINUTES)
    # End of the trading interval CONTAINING tier1_start, then extended
    # by one more full interval to cover "current + next" -- the `<=`
    # (not `<`) on the first loop guard means a tier1_start that already
    # sits exactly on a :00/:30 mark still advances to the FOLLOWING
    # boundary first (it's the start of its own interval, not the end),
    # before the same one-interval extension applies uniformly either way.
    tier1_end = tier1_start.replace(second=0, microsecond=0)
    while tier1_end <= tier1_start or (
        _local(tier1_end).minute % TRADING_INTERVAL_MINUTES != 0
    ):
        tier1_end += timedelta(minutes=1)
    tier1_end += timedelta(minutes=TRADING_INTERVAL_MINUTES)
    t = tier1_start
    while t < tier1_end:
        times.append(t)
        hours.append(TIER1_PERIOD_HOURS)
        t += timedelta(hours=TIER1_PERIOD_HOURS)
    t = tier1_end
    horizon_end = tier1_start + timedelta(hours=TOTAL_HORIZON_HOURS)
    while t < horizon_end:
        times.append(t)
        hours.append(TIER2_PERIOD_HOURS)
        t += timedelta(hours=TIER2_PERIOD_HOURS)
    if zone is not None:
        times = [t.astimezone(zone) for t in times]
    return times, hours


# ---------------------------------------------------------------------------
# Config resolution.
# ---------------------------------------------------------------------------


def _cfg_num(cfg: dict, key: str, default: float) -> float:
    """Return ``float(cfg[key])`` unless the value is missing/None, in
    which case return ``default``.

    REPLACES the pervasive ``float(cfg.get(key) or default)`` pattern
    that used to appear throughout this file. That pattern silently
    treats an intentional ``0.0`` as "unset" (0.0 is falsy in Python)
    and swaps in the hardcoded default -- a real, live footgun for any
    field where 0 is a legitimate user setting (min_soc_percent set to
    0% by an installer as a temporary bypass being the specific case
    that surfaced this: setting the dashboard number entity to 0.0 was
    byte-identical to leaving it unset, and the solver silently reverted
    to the 5.0% default and kept crashing).

    Using ``is None`` distinguishes "user set 0" from "never configured,"
    which is what a genuine numeric default should do. For fields where
    the hardcoded default IS ``0.0``, this helper is functionally
    identical to the old pattern -- swapped anyway for consistency and
    defensiveness against a future default change.
    """
    val = cfg.get(key)
    if val is None:
        return default
    return float(val)


def _cfg_int(cfg: dict, key: str, default: int) -> int:
    """Same as ``_cfg_num`` but returns ``int``. Used for hour-of-day
    block boundaries where ``0`` is a legitimate value (midnight).
    """
    val = cfg.get(key)
    if val is None:
        return default
    return int(val)


_SOH_RANGE_WARNED: set[float] = set()


def resolve_effective_capacity_kwh(cfg: dict) -> float:
    """Nameplate battery capacity derated by configured State of Health.

    nimbus issue #1013. `number.nimbus_solver_battery_soh_percent` has
    existed as a dashboard dial, been mirrored onto
    `sensor.nimbus_solver_config`, and been read by **nothing** -- no
    solve path, native or cron. A household setting State of Health
    changed nothing about dispatch or scoring, silently. The reference
    household had it at 98%, in the reasonable belief it derated a 122.2
    kWh pack to ~119.8, while every solve planned against the full
    122.2.

    The semantics implemented here are not invented: const.py's own
    comment beside CONF_SOLVER_BATTERY_SOH_PERCENT has documented
    `effective_capacity = capacity_kwh * soh_percent / 100` since the
    field was added. Only the code was missing.

    **Why this derates both rails rather than only the ceiling** -- the
    one real modelling choice here, and it was measured rather than
    argued. Fourteen consecutive days of the reference household's own
    daily statistics, two sensors describing one pack:

        sensor.combined_battery_charge   max 119.72 kWh  min 2.39 kWh
        sensor.logger_battery_level_soc  max 100.0 %     min 2.0 %
        sensor.combined_battery_capacity     122.16 kWh, constant

    The BMS reports 100% at **119.72 kWh, not at the 122.16 nameplate**
    -- so SoC is a percentage of the pack's CURRENT usable capacity, and
    the nameplate is not the scale the household's own SoC sensor speaks
    in. The floor agrees independently: Min SoC is configured at 2.0%
    and the daily minimum lands at 2.39 kWh, which is 2.0% of 119.72
    (2.394) rather than of 122.16 (2.443).

    So both bounds must come off the derated number, or the solver's kWh
    and the SoC sensor are describing different batteries. Derating only
    the ceiling would silently reserve MORE real energy at the floor
    than the household asked for.

    The configured value is also vindicated by the same reading: 122.2 x
    0.98 = 119.756 against a measured 119.72, a difference of 0.03%. The
    dial was right the whole time. Nothing read it. The measurements are
    in nimbus #1013.

    **Deliberately still one static number, not a live sensor.** The
    inverters do publish per-pack SoH and it drifts over years, and
    CONF_BATTERY_TOWER_SOH_SENSOR already exists in the topology
    subentry -- but const.py's own comment is explicit that this field
    is "one number the owner updates occasionally... NOT an automated
    fade-tracking model." Wiring the live sensor is a real follow-up,
    not something to smuggle in under a bug fix.

    No-op by default: DEFAULT_SOLVER_SOH_PERCENT is 100.0, so any
    install that has never touched the dial gets a byte-identical
    number back.

    A reading outside (0, 100] returns nameplate UNCHANGED rather than
    scaling by it. number.py clamps the entity to [1, 100], so this is
    only reachable from hand-edited config or the cron copy's own YAML
    -- and a nonsense value must not silently shrink a real pack, nor
    inflate one beyond its nameplate.
    """
    nominal = _cfg_num(cfg, "solver_battery_capacity_kwh", 0.0)
    soh_pct = _cfg_num(cfg, "solver_battery_soh_percent", 100.0)
    if not 0.0 < soh_pct <= 100.0:
        if soh_pct not in _SOH_RANGE_WARNED:
            _SOH_RANGE_WARNED.add(soh_pct)
            _LOGGER.warning(
                "Nimbus Solver: configured Battery State of Health is "
                "%.2f%%, outside the valid (0, 100] range -- ignoring it "
                "and planning against the full %.2f kWh nameplate "
                "capacity for this solve. Set it between 1 and 100 on the "
                "dashboard if you meant to derate an aged pack.",
                soh_pct,
                nominal,
            )
        return nominal
    return nominal * soh_pct / 100.0


# Same real, live config-flow keys as P2P_BLOCK_KEYS below, mirrored
# exactly for network TOU fees (2026-08-22 -- see import_fee_rate()'s
# own docstring for the full "no hardcoded tariff" story).
NETWORK_FEE_BLOCK_KEYS = (
    (
        "solver_network_fee_1_rate",
        "solver_network_fee_1_start_hour",
        "solver_network_fee_1_end_hour",
    ),
    (
        "solver_network_fee_2_rate",
        "solver_network_fee_2_start_hour",
        "solver_network_fee_2_end_hour",
    ),
    (
        "solver_network_fee_3_rate",
        "solver_network_fee_3_start_hour",
        "solver_network_fee_3_end_hour",
    ),
)


def import_fee_rate(cfg: dict, hour: int) -> float:
    """Real, live, dashboard-configurable network TOU fee for a given
    hour -- REPLACES the old hardcoded network_energy_rate()
    (2026-08-22, direct household demand after the Buy¢/Fees¢ split:
    "how do they configure fees column... I TOLD U NO HARDCODED INPUTS
    - this has to work as user setting"). Every household's own real
    tariff is completely different (retailer, network, region, TOU
    structure) -- there is no universal default, so this reads live
    number.nimbus_solver_network_fee_* entities instead of a Python
    constant.

    Same shape as fetch_p2p_fixed_export_kw()'s own P2P blocks: a
    DEFAULT rate (the baseline/"shoulder" rate applied to any hour not
    covered by an override block) plus up to 3 optional override
    blocks (rate<=0 = "not configured", same convention as the P2P
    blocks). A flat single-rate tariff sets only the default and
    leaves all 3 blocks off; a 2-tier peak/offpeak retailer sets
    default=offpeak + one block=peak; a 3-tier retailer (this
    household's own real Energex NTC 6900 structure) sets
    default=shoulder + block1=peak + block2=offpeak. Leaving
    everything at its 0.0 default (a fresh install, or anyone who
    hasn't configured this) correctly makes this a complete no-op --
    Fees¢ shows 0, same honest "no data assumed" default as every
    other optional Solver field.
    """
    default_rate = _cfg_num(cfg, "solver_network_fee_default_rate", 0.0)
    for rate_key, start_key, end_key in NETWORK_FEE_BLOCK_KEYS:
        rate = _cfg_num(cfg, rate_key, 0.0)
        start_hour = _cfg_int(cfg, start_key, 0)
        end_hour = _cfg_int(cfg, end_key, 0)
        if rate <= 0 or end_hour <= start_hour:
            continue
        if start_hour <= hour < end_hour:
            return rate
    return default_rate


# ---------------------------------------------------------------------------
# Recorder / real-time HA I/O.
# ---------------------------------------------------------------------------


def parse_iso(s) -> datetime:
    # Real bug, confirmed live 2026-08-22 (first-ever native-mode run):
    # every call site here was written and only ever tested against
    # REST-sourced data, where a timestamp is ALWAYS a plain string --
    # HA's own JSON serialization stringifies every datetime on the way
    # out over HTTP, so REST mode's ha_get() never sees anything else.
    # Native mode's ha_get() (solver_runtime.py / set_native_hass())
    # reads state.attributes directly, the RAW unserialized Python
    # object -- and at least one real integration (Solcast, confirmed
    # via the live traceback) stores its own forecast[]'s own "time"
    # field as a genuine datetime object internally, not a string.
    # `s.replace("Z", "+00:00")` on a real datetime silently resolves to
    # datetime.replace() instead of str.replace() -- a completely
    # different method (year/month/day/... as integers), so Python
    # raises the confusing "'str' object cannot be interpreted as an
    # integer" rather than any hint this was ever a type mismatch.
    if isinstance(s, datetime):
        # Already a real datetime -- nothing to parse. HA's own internal
        # convention is that stored datetimes are timezone-aware; a naive
        # one is read in the install's own zone, as a naive string is below.
        return s if s.tzinfo is not None else s.replace(tzinfo=LOCAL_TZ)
    # nimbus issue #363 (Mark Purcell): a third-party source can genuinely
    # publish an offset-less ISO string (e.g. "2026-09-04T12:00:00", no
    # "Z"/"+00:00" suffix) -- datetime.fromisoformat() on that produces a
    # NAIVE datetime, which every real caller of this function (sorting
    # against other tz-aware timestamps in resample_forecast(),
    # .astimezone() calls, PeriodGrid arithmetic) assumes never happens.
    # Comparing a naive result against grid_times raises TypeError deep
    # inside resample_forecast() -- and fetch_solar_source_safe()'s own
    # except clause only catches HTTPError/URLError/KeyError/
    # JSONDecodeError, so this took down the ENTIRE solve cycle with a
    # traceback instead of the one source being safely dropped.
    #
    # nimbus #2008 (Mark Purcell, 23 Oct 2026): a naive value is read in the
    # install's own zone (LOCAL_TZ, Home Assistant's zone since #2007), not
    # UTC. #363 chose UTC only to stop the crash; an offset-less timestamp
    # from a feed is almost always wall-clock time, and UTC was silently
    # wrong everywhere but UTC+0 (10 h in Brisbane). Every source measured
    # on 22 Oct carries an offset, so this changes nothing today. A new
    # source that publishes naive timestamps must have its own convention
    # confirmed before relying on this (DC-002, "Source variants").
    parsed = datetime.fromisoformat(s)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=LOCAL_TZ)


def _native_http_error(entity_id: str, code: int, msg: str) -> urllib.error.HTTPError:
    # A real, well-formed HTTPError -- not a synthetic ad-hoc exception --
    # specifically so every one of this file's own existing
    # `except urllib.error.HTTPError as e: if e.code == 404` sites
    # (entity_exists, fetch_load_forecast_safe, fetch_solar_source_safe,
    # and several more scattered through main()) keeps working completely
    # unchanged in native mode too. fp=a real BytesIO (not None) matters:
    # the top-level __main__ guard's own `except ... e.read()` would
    # crash on a bare HTTPError(fp=None) if this were ever reached that
    # way instead -- confirmed by reading urllib.error.HTTPError's own
    # real implementation (it's a thin wrapper over its own `fp`).
    return urllib.error.HTTPError(
        url=f"native://{entity_id}",
        code=code,
        msg=msg,
        hdrs=None,  # type: ignore[arg-type]  # accepted at runtime; typeshed says Message
        fp=io.BytesIO(msg.encode("utf-8")),
    )


def ha_get(entity_id: str) -> dict:
    if NATIVE.hass is not None:
        # hass.states.get() is a plain, synchronous, in-memory dict
        # lookup (HA's own state machine) -- real, established practice
        # to call it from a worker thread (see solver_runtime.py's own
        # module docstring for the full "why this is safe" reasoning),
        # not textbook-perfect event-loop-only HA threading but the
        # pragmatic, low-risk choice given the alternative is restructuring
        # ~2400 lines of already-correct, already-live-tested logic.
        state = NATIVE.hass.states.get(entity_id)
        if state is None:
            raise _native_http_error(entity_id, 404, f"Entity {entity_id} not found")
        out = {
            "entity_id": state.entity_id,
            "state": state.state,
            "attributes": dict(state.attributes),
        }
        # nimbus #1537: the REST path already returns last_updated; the
        # P2P matched-rate merge compares two sources' freshness by it.
        updated = getattr(state, "last_updated", None)
        if isinstance(updated, datetime):
            out["last_updated"] = updated.isoformat()
        # nimbus #1784 (20 Oct): the running-low gate compares it with the
        # recorder's newest change; the REST path returns it too.
        changed = getattr(state, "last_changed", None)
        if isinstance(changed, datetime):
            out["last_changed"] = changed.isoformat()
        return out
    # Native only (#2289 item 5): no hass means Home Assistant is not
    # attached yet. The same error type a missing entity raises, so every
    # caller's existing handling applies.
    raise _native_http_error(entity_id, 503, "Home Assistant is not attached")


# nimbus issue #944: the recorder's own per-state attribute cap
# (homeassistant/components/recorder/db_schema.py::MAX_STATE_ATTRS_BYTES).
# Mirrored here rather than imported because this module must keep
# working on the standalone/cron deployment, which has no homeassistant
# package at all.
_MAX_STATE_ATTRS_BYTES = 16384

# Warn once per entity_id per process. The condition is structural -- if
# a payload is over the cap this cycle it will be over it every cycle --
# so repeating it once a minute would be exactly the noise v0.94.297 had
# to clean up for #757.
_OVERSIZE_ATTRS_WARNED: set[str] = set()


def _warn_if_attrs_exceed_recorder_cap(entity_id: str, attributes: dict) -> None:
    """Say plainly when a published payload will lose ALL of its
    attribute history (nimbus issue #944).

    `_unrecorded_attributes` is what normally keeps the big per-period
    series out of the recorder, and it CANNOT apply here. HA reads it
    from `state.state_info`, which only the entity path populates;
    `states.async_set()` and the REST API both leave it `None`. So on
    these two publish paths the whole payload is measured, and once it
    exceeds the cap the recorder drops **every attribute on the row**
    (`return b"{}"`), not merely the oversized one.

    The knock-on is what makes this worth a warning rather than a
    comment: `unit_of_measurement` goes with the rest, the statistics
    compiler then sees no unit where it previously compiled one, and
    long-term statistics for that entity are suppressed. The only thing
    in the log today is a recorder line that reads like a database
    performance note and names neither Nimbus nor the consequence.

    Best-effort throughout: a diagnostic must never be the reason a real
    publish fails.
    """
    try:
        if entity_id in _OVERSIZE_ATTRS_WARNED or not attributes:
            return
        encoded = json.dumps(attributes).encode("utf-8")
        if len(encoded) <= _MAX_STATE_ATTRS_BYTES:
            return
        _OVERSIZE_ATTRS_WARNED.add(entity_id)
        biggest = sorted(
            ((len(json.dumps(v).encode("utf-8")), k) for k, v in attributes.items()),
            reverse=True,
        )[:3]
        _LOGGER.warning(
            "Nimbus #944: %s is publishing %d bytes of attributes, over the "
            "recorder's %d byte cap, on a publish path that cannot apply "
            "_unrecorded_attributes (no state_info: REST, or the raw "
            "states.async_set fallback). The recorder will therefore drop "
            "ALL attributes for this entity -- including unit_of_measurement, "
            "which then suppresses its long-term statistics. Largest "
            "contributors: %s. The live state is unaffected; what is lost is "
            "history. Logged once per entity per run.",
            entity_id,
            len(encoded),
            _MAX_STATE_ATTRS_BYTES,
            ", ".join(f"{name}={size}B" for size, name in biggest),
        )
    except Exception:
        _LOGGER.debug(
            "Nimbus #944: could not measure the attribute payload for %s "
            "(unserialisable value). Skipping the size check for this "
            "publish -- the publish itself is unaffected.",
            entity_id,
            exc_info=True,
        )


# PURE INTEGRATION dispatch seam (2026-08-23, issue #55) -- lets
# sensor.py's real SensorEntity classes register themselves as the
# native-mode handler for a specific entity_id, so ha_post_state() below
# routes state updates for that entity_id through the entity's own
# async_write_ha_state() path (proper unique_id, device_info, device_
# class, unrecorded_attributes, etc.) instead of writing a raw dict
# straight into the state machine via states.async_set(). Empty by
# default -- an unregistered entity_id still falls through to the
# original states.async_set() fallback (preserving behaviour for anyone
# still on a version that hasn't migrated its SensorEntities yet), and
# the REST path below is completely unaffected.
#
# Also read/written by register_entity_handler()/unregister_entity_
# handler(), which stay in solver_writer.py -- same object either side of
# the re-export, since this is a plain mutable dict, mutated in place
# (never reassigned).
_ENTITY_UPDATE_HANDLERS: dict[str, object] = {}

# Every entity_id sensor.py's own async_setup_entry() DOES eventually call
# register_entity_handler() for, in native mode (2026-09-01, real root
# cause of issue #312's residual -- see __init__.py's own async_unload_
# entry() comment for the full incident). A handler missing for one of
# THESE specific entity_ids means "the real SensorEntity hasn't (re-)
# registered yet" -- a genuinely transient condition during setup/unload,
# never "this entity_id will never have one" -- so ha_post_state() below
# skips its raw states.async_set() fallback for these rather than writing
# a non-restored ghost state that then collides with the real entity's
# own registration a moment later. Any OTHER entity_id (the standalone/
# cron/addon deployment, or a genuinely not-yet-migrated one) keeps
# today's exact fallback behaviour, unchanged.
_NATIVE_MANAGED_ENTITY_IDS: frozenset[str] = frozenset(
    {
        "sensor.nimbus_solver_battery_forecast",
        "sensor.nimbus_household_load_total_forecast",
        "sensor.nimbus_solver_dispatch_dry_run",
        "sensor.nimbus_mirror_temperature_forecast",
        "sensor.nimbus_mirror_humidity_forecast",
        "sensor.nimbus_solver_quality_report",
        "sensor.nimbus_efficiency_backtest",
        "sensor.nimbus_counterfactual_soc",
        # nimbus issue #1192: these three were MISSING, and the set being
        # incomplete is unambiguously a bug rather than a choice -- this
        # set's own contract, stated above, is "every entity_id this
        # integration calls register_entity_handler() for in native mode",
        # and sensor.py calls it for eleven.
        #
        # The consequence is exactly the ghost this guard exists to
        # prevent: during a reload window the real SensorEntity has not
        # re-registered, so ha_post_state() fell through to a raw
        # states.async_set() for these three, writing a NON-RESTORED state
        # that then reads as a live conflict when the real entity is added
        # a moment later. #1192's own reproduction is the flex family and
        # nothing else, which is the shape this predicts.
        #
        # `tests/v2/orchestration/test_native_managed_set.py` now
        # derives the required set from sensor.py's own
        # register_entity_handler() call sites and fails if this one falls
        # behind again, so the next entity to get a handler cannot be
        # forgotten here the way these three were.
        "sensor.nimbus_flex_signals",
        "sensor.nimbus_flex_report",
        "sensor.nimbus_offer_curve",
        # nimbus issue #495 (Signals 6/7 of #489): the nem-flex-telemetry
        # record. Added in the same change that registers its handler, for
        # the reason #1192 exists -- and it matters more here than for most
        # of this set: this entity's state is a timestamp STRING and its one
        # large attribute is `_unrecorded_attributes`-excluded on the entity
        # class, so the raw states.async_set() fallback would write a state
        # HA's numeric contracts reject and record a payload the entity path
        # deliberately does not.
        "sensor.nimbus_flex_telemetry",
    }
)

# nimbus issue #1396: the managed-entity skip in ha_post_state() below is
# written for a TRANSIENT window -- setup, a reload's unload -- and its own
# comment says a missing handler is "never 'this will never exist.'" That
# assumption can be false permanently: measured on devhub, a
# remote_homeassistant mirror of another install squats the managed
# entity_id, this install's own entity is bumped to a suffixed id, no
# handler ever registers under the managed name, and the skip fires every
# cycle forever. The only trace was a DEBUG line, which is why finding it
# took a dedicated investigation.
#
# A setup/unload window lasts a cycle or two. A streak of consecutive skips
# for the same entity_id well past that is not a window, so it is said once
# at WARNING, and an INFO line marks recovery if a handler later appears.
# Per entity_id, not per process: one squatted id says nothing about the
# others.
_MANAGED_SKIP_WARN_AFTER = 10
_MANAGED_SKIP_STREAK: dict[str, int] = {}
_MANAGED_SKIP_WARNED: set[str] = set()


def _note_managed_publish_skipped(entity_id: str) -> None:
    """Count one skipped publish; warn once when the streak stops looking
    transient. Best-effort: a diagnostic never blocks a publish path."""
    try:
        streak = _MANAGED_SKIP_STREAK.get(entity_id, 0) + 1
        _MANAGED_SKIP_STREAK[entity_id] = streak
        if streak >= _MANAGED_SKIP_WARN_AFTER and entity_id not in _MANAGED_SKIP_WARNED:
            _MANAGED_SKIP_WARNED.add(entity_id)
            _LOGGER.warning(
                "Nimbus #1396: %s has had no registered entity for %d "
                "consecutive solve cycles, so none of them published -- "
                "longer than any setup or reload window. It will keep being "
                "skipped until an entity registers under this exact "
                "entity_id. Check whether another integration occupies the "
                "id (for example a remote_homeassistant mirror, which bumps "
                "this install's own entity to a suffixed id) or whether the "
                "entity has been disabled. Logged once per entity_id.",
                entity_id,
                streak,
            )
    except Exception:  # noqa: BLE001 -- a diagnostic must never break a publish
        _LOGGER.debug("Nimbus #1396: skip-streak bookkeeping failed for %s", entity_id)


def _note_managed_publish_delivered(entity_id: str) -> None:
    """Reset the streak once a handler exists; mark recovery if it had
    been warned about."""
    try:
        _MANAGED_SKIP_STREAK.pop(entity_id, None)
        if entity_id in _MANAGED_SKIP_WARNED:
            _MANAGED_SKIP_WARNED.discard(entity_id)
            _LOGGER.info(
                "Nimbus #1396: %s has a registered entity again and is publishing.",
                entity_id,
            )
    except Exception:  # noqa: BLE001 -- a diagnostic must never break a publish
        _LOGGER.debug("Nimbus #1396: recovery bookkeeping failed for %s", entity_id)


# nimbus #1658: what this process last published per entity_id, recorded
# before any delivery path. In native mode the post reaches the state machine
# asynchronously (hass.add_job), so a reader on the solve's own thread that
# goes through hass.states sees the PREVIOUS publish. Measured on the
# reference household, 9 Oct 04:25:31: the dry-run line logged 1.10 kW while
# the plan just published, and dispatched, was 36.0 kW.
_LAST_POSTED: dict[str, tuple[object, dict]] = {}
# nimbus #1797: when each of those was posted. A reader that needs THIS
# install's own plan (the decision-input capture, the diagnostics download)
# cannot take it from hass.states where a mirrored entity overwrites the id
# (devhub), and needs a timestamp in place of the state's last_updated.
_LAST_POSTED_AT: dict[str, datetime] = {}


def last_posted(entity_id: str) -> tuple[object, dict] | None:
    """`(state, attributes)` this process last passed to ha_post_state()
    for `entity_id`, or None if it has not published it yet."""
    return _LAST_POSTED.get(entity_id)


def held_report(entity_id: str, existing: dict) -> dict:
    """`existing`, or the daily report this process last posted when the
    sensor read back empty (nimbus #2891).

    An unavailable sensor carries no attributes, so its `latest_date` is
    gone and the day looks unscored. Scoring it again is what makes the next
    cycle late, and a late cycle is what lets the sensor lapse: on a slow
    machine that repeats without end. The report itself has not changed.
    """
    if str(existing.get("state")) not in ("unavailable", "unknown"):
        return existing
    held = _LAST_POSTED.get(entity_id)
    if held is None or not (held[1] or {}).get("latest_date"):
        return existing
    return {**existing, "state": held[0], "attributes": dict(held[1])}


def last_posted_at(entity_id: str) -> datetime | None:
    """When this process last passed `entity_id` to ha_post_state()."""
    return _LAST_POSTED_AT.get(entity_id)


# nimbus #2684: what a publish adds BESIDE the payload it posts, per
# entity_id. `live` joins the entity's own state attributes when the entity
# writes them (sensor.py, the way `nimbus_version` does); `diagnostics` joins
# the diagnostics download only, for series too large for any attribute.
#
# Beside it, not in it, so the posted payload stays exactly what it was: the
# golden master compares that payload whole, and it passing unchanged is the
# proof that the per-constraint shadow prices altered no existing field.
_PUBLISH_EXTRAS: dict[str, dict[str, dict]] = {}


def set_publish_extras(
    entity_id: str, *, live: dict | None = None, diagnostics: dict | None = None
) -> None:
    """Replace what `entity_id`'s next publish carries beside its payload.
    Called before ha_post_state(), so the entity reads this solve's own."""
    _PUBLISH_EXTRAS[entity_id] = {
        "live": dict(live or {}),
        "diagnostics": dict(diagnostics or {}),
    }


def live_extras(entity_id: str) -> dict:
    """The attributes `entity_id`'s last publish added to its live state."""
    return _PUBLISH_EXTRAS.get(entity_id, {}).get("live", {})


def diagnostics_extras(entity_id: str) -> dict:
    """What `entity_id`'s last publish added for the diagnostics download:
    its live extras, then the series kept out of every attribute."""
    extras = _PUBLISH_EXTRAS.get(entity_id, {})
    return {**extras.get("live", {}), **extras.get("diagnostics", {})}


# --- moved from solver_writer.py (#2289 item 6, step 7b): the entity-handler registry ---


# register_entity_handler() can also record an entity's real, HA-resolved
# entity_id. Self-reads (the "already scored this day" checks in the
# publish_* reports) go through resolve_real_entity_id(), because the literal
# id can resolve to another entity once HA has suffixed this install's own
# (seen on the test box, 2026-08-31).
_ENTITY_REAL_IDS: dict[str, str] = {}


def register_entity_handler(
    entity_id: str, handler, real_entity_id: str | None = None
) -> None:
    """Called once per migrated entity from sensor.py's async_setup_entry.

    `handler(state, attributes)` will be scheduled on the event loop
    (via hass.add_job) whenever ha_post_state() below is asked to update
    this entity_id in native mode. In practice the handler is the
    entity's own update_from_solver() method, which stores the values
    and calls async_write_ha_state() so HA sees a real entity update
    with all the SensorEntity class metadata attached.

    Registration is idempotent (a re-registration cleanly replaces the
    previous handler) so a config-entry reload doesn't leave a stale
    handler pointing at a torn-down entity -- see issue #55's own
    conversation about the module-level import-caching gotcha with
    _ensure_ready() in solver_runtime.py.

    `real_entity_id` (2026-08-31): the entity's OWN actual, HA-resolved
    entity_id (self.entity_id), captured by the caller after async_add_
    entities has run. `entity_id` above stays the literal dispatch key
    ha_post_state() below is always called with -- that part was never
    broken, since every call site uses the same literal string both to
    register and to look up. What real_entity_id fixes is the SEPARATE
    self-read some publish functions do (ha_get(entity_id), as a cheap
    "did I already publish this" idempotency check) -- see
    resolve_real_entity_id()'s own docstring for the full story. Optional
    and additive: omitting it (every pre-2026-08-31 call site, until
    sensor.py is updated) leaves resolve_real_entity_id() falling back to
    the literal string unchanged, i.e. today's exact behaviour.
    """
    _ENTITY_UPDATE_HANDLERS[entity_id] = handler
    if real_entity_id is not None:
        _ENTITY_REAL_IDS[entity_id] = real_entity_id


def unregister_entity_handler(entity_id: str) -> None:
    """Symmetric partner to register_entity_handler(); safe to call for
    an entity_id that was never registered. Called on config-entry
    unload so a torn-down entity's handler doesn't linger."""
    _ENTITY_UPDATE_HANDLERS.pop(entity_id, None)
    _ENTITY_REAL_IDS.pop(entity_id, None)


def resolve_real_entity_id(entity_id: str) -> str:
    """Resolves a literal dispatch-key entity_id (e.g.
    "sensor.nimbus_solver_quality_report") to the entity's own real,
    HA-assigned entity_id, when register_entity_handler() recorded one --
    otherwise returns entity_id unchanged (REST mode, or a caller that
    hasn't passed real_entity_id).

    Use this before any ha_get()/ha_post_state() call whose job is to
    read back THIS install's own prior output (an idempotency check) --
    never for the plain forward publish, which is correctly keyed by the
    literal dispatch string regardless of collisions (see
    register_entity_handler's own docstring).

    Why this matters (2026-08-31, devhub quality-report flicker): the
    literal string is only guaranteed to resolve to THIS entity when
    nothing else in the same HA instance has already claimed it. Confirmed
    live on devhub: a remote_homeassistant mirror of another Nimbus
    install's identically-named sensor.nimbus_solver_quality_report wins
    the plain entity_id first, so HA's own dedup bumps the local platform
    entity to sensor.nimbus_solver_quality_report_2. A self-read via the
    literal string then silently reads the UNRELATED mirror's state
    instead of this install's own -- compute_daily_quality_report()'s
    idempotency check believed "already scored today" every cycle
    (because the mirror, a different working install, genuinely had
    scored today), so this install's own quality-report entity only ever
    got a fresh publish on the rare cycle the fast path happened to
    re-push something valid through it, explaining the multi-hour stale/
    unavailable stretches observed.
    """
    return _ENTITY_REAL_IDS.get(entity_id, entity_id)


#: Held for one whole post: the reports post from a thread of their own, and
#: `repost()` must never put an older report over the one just posted.
_POST_LOCK = threading.RLock()


def repost(entity_id: str) -> None:
    """Post again what was last posted, so the sensor stays available."""
    with _POST_LOCK:
        held = _LAST_POSTED.get(entity_id)
        if held is not None:
            ha_post_state(entity_id, held[0], held[1])


def ha_post_state(entity_id: str, state, attributes: dict) -> bool:
    with _POST_LOCK:
        return _post_state(entity_id, state, attributes)


def _post_state(entity_id: str, state, attributes: dict) -> bool:
    """False only when native mode deliberately drops the post (the real
    entity is mid-setup/unload, see below); True otherwise. A caller that
    remembers "already published" must not remember a dropped post
    (#1634: the no-record reason was dropped at startup and never re-sent)."""
    _LAST_POSTED[entity_id] = (state, attributes)
    _LAST_POSTED_AT[entity_id] = datetime.now(UTC)
    if NATIVE.hass is not None:
        # Dispatch-table shortcut (2026-08-23, issue #55): if a real
        # SensorEntity has registered itself as the handler for this
        # entity_id, route through its own update_from_solver() so HA
        # sees a proper entity update (unique_id, device_info, device_
        # class, unrecorded_attributes) instead of a raw state-machine
        # write. Unregistered entity_ids still fall through to
        # states.async_set() below -- same behaviour as before this
        # seam existed, so any entity that hasn't been migrated yet
        # keeps working exactly as it always has.
        handler = _ENTITY_UPDATE_HANDLERS.get(entity_id)
        # nimbus issue #85 diagnostic (2026-08-23, not yet root-caused):
        # proves/disproves two real candidates in one line -- whether
        # ha_post_state() is being called MORE THAN ONCE per entity per
        # solve cycle at all (which this file's own two known call
        # sites, one each for these entity_ids, shouldn't produce), and
        # whether a call ever falls through to the raw states.async_set
        # fallback for an entity_id that SHOULD have a registered
        # handler (which would mean the handler was unregistered
        # between two calls -- a real, different bug class from #83).
        # nimbus issue #363 (Mark Purcell, codebase review): this used to
        # ALSO print() unconditionally here, on top of the _LOGGER.debug()
        # call below -- but this whole branch only ever executes when
        # _NATIVE_HASS is not None, i.e. ONLY in native (in-process HA
        # integration) mode, never the standalone/cron/addon deployment
        # the removed comment claimed to be keeping it for (that path
        # never sets _NATIVE_HASS at all). A native-mode user reads HA's
        # own logs, not this container's raw stdout, so the print() was
        # pure unconditional noise (8+ lines per cycle) with zero real
        # audience -- _LOGGER.debug() alone already gives the identical
        # trace, correctly gated by log level and visible via HA's own
        # error_log/`logger: default: debug` exactly as issue #85's own
        # original ask wanted ("_LOGGER (not print) for ha_post_state, so
        # it lands in error_log").
        _trace_msg = (
            f"#85 trace: ha_post_state entity_id={entity_id} state={state!r} "
            f"attrs_keys={sorted(attributes.keys()) if attributes else attributes} "
            f"via_handler={handler is not None}"
        )
        _LOGGER.debug(_trace_msg)
        if handler is not None:
            _note_managed_publish_delivered(entity_id)
            NATIVE.hass.add_job(functools.partial(handler, state, attributes))
            return True
        # Real root cause of issue #312's residual (2026-09-01, see
        # _NATIVE_MANAGED_ENTITY_IDS' own comment and __init__.py's
        # async_unload_entry() for the full incident): for an entity_id
        # that DOES eventually get a native handler, a missing handler
        # right now means "not (re-)registered yet" -- during setup,
        # during a reload's unload window, or an old trigger that fired
        # in the narrow gap before its own cancellation ran -- never
        # "this will never exist." Writing a raw, non-restored state here
        # would occupy that entity_id in the state machine and make the
        # real entity's OWN registration a moment later collide with it
        # ("does not generate unique IDs... ignoring <entity_id>").
        # Skipping is safe: the real entity, once it registers, publishes
        # fresh data on its own very next solve cycle -- losing one push
        # during a setup/unload transition is a complete non-issue next
        # to a poisoned, permanently-colliding entity_id.
        if entity_id in _NATIVE_MANAGED_ENTITY_IDS:
            _LOGGER.debug(
                "Nimbus: skipping raw states.async_set fallback for %s -- "
                "no native handler registered yet (real entity is mid-"
                "setup/unload, not missing) -- this cycle's update for "
                "this entity is dropped, the next cycle will publish once "
                "the real entity has (re-)registered",
                entity_id,
            )
            _note_managed_publish_skipped(entity_id)
            return False
        # states.async_set() mutates HA's own state machine and fires a
        # real event -- unlike the plain dict-read in ha_get() above,
        # this genuinely must happen ON the event loop, never directly
        # from a worker thread. hass.add_job() is HA's own documented
        # thread-safe scheduling primitive for exactly this: safe to call
        # from any thread, correctly hops onto the event loop itself.
        # Also #85 diagnostic: purcell-lab's own follow-up ask on that
        # issue was "a single trace line at every entry to the
        # states.async_set() fallback ... whether or not the dispatch
        # table routes elsewhere" -- via_handler=False above already
        # covers "did we reach the fallback", this WARNING-level line
        # additionally covers "did the fallback actually get scheduled",
        # visible without opting into DEBUG logging first.
        _LOGGER.warning(
            "Nimbus #85 trace: raw states.async_set fallback used for %s "
            "(no registered SensorEntity handler) state=%r attrs_keys=%s",
            entity_id,
            state,
            sorted(attributes.keys()) if attributes else attributes,
        )
        _warn_if_attrs_exceed_recorder_cap(entity_id, attributes)
        NATIVE.hass.add_job(
            functools.partial(
                NATIVE.hass.states.async_set, entity_id, state, attributes
            )
        )
        return True
    # Native only (#2289 item 5): with Home Assistant not attached there
    # is nowhere to post; the post is dropped, as a skipped one is.
    return False


# --- moved from solver_writer.py (#2289 item 6, step 3): service calls and the settings read ---


def fetch_solver_config() -> dict:
    """The real Solver settings a household fills in through Nimbus's own
    Configure -> "Solver settings" wizard (nimbus repo,
    flows/hub_options.py), bridged out via sensor.nimbus_solver_config
    (nimbus repo, sensor.py's own NimbusSolverConfigSensor) since
    config_entries.options isn't exposed over HA's plain REST API
    (confirmed live 2026-08-20 -- /api/config/config_entries/entry only
    returns entry metadata, never the entry's own options dict).

    2026-08-20, direct household ask, following a genuinely honest self-
    assessment of how installable this Solver actually is for someone
    else (Mark Purcell, or anyone): "close this gap... or get rid of it
    totally - need its own installer and inputs period." Before this
    function existed, main() read battery/grid config from a set of ad-
    hoc input_number.nimbus_solver_* helpers that had to be hand-created
    via a separate YAML package file -- undocumented, NUC-specific,
    genuinely not something a fresh installer could discover on their
    own. This function (and the config-flow/bridge-sensor behind it) is
    what actually closes that gap: a real install now needs nothing more
    than filling in Nimbus's own hub "Configure" form.

    Raises a clear, actionable RuntimeError -- not a confusing KeyError
    deep inside network.py -- if the Solver hasn't been configured yet.

    nimbus issue #831: also raises that same clear RuntimeError (not a
    raw urllib.error.HTTPError leaking straight through) if the bridge
    entity itself doesn't exist yet -- confirmed live on devhub, a
    scheduled `nimbus_load.compute_quality_report` call landed during a
    window where `sensor.nimbus_solver_config` wasn't registered yet
    (the entity genuinely not existing yet during startup/reload is a
    different failure mode than "registered but not configured", and
    deserves the same actionable message, not "HTTP Error 404: Entity
    sensor.nimbus_solver_config not found" with no guidance at all).
    """
    try:
        state = ha_get("sensor.nimbus_solver_config")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        raise RuntimeError(
            "Nimbus Solver's own sensor.nimbus_solver_config entity does not "
            "exist yet (the hub may still be starting up, reloading, or "
            "hasn't been set up at all). Wait for Home Assistant to finish "
            "loading, or if this is a fresh install, add the Nimbus "
            "integration first (Settings -> Devices & Services -> Add "
            "Integration -> Nimbus)."
        ) from e
    if state["state"] != "configured":
        msg = (
            "Nimbus Solver is not configured yet. Open the Nimbus hub's own "
            '"Configure" button in Home Assistant, choose "Solver settings", '
            "and fill in every required field (battery capacity/SoC sensor, "
            "max charge/discharge power, grid import/export limits, live "
            "import/export price sensors, solar/load forecast sensors) "
            "before running this writer."
        )
        raise RuntimeError(msg)
    return _refuse_non_power_inputs(dict(state["attributes"]))


# nimbus #1643: optional power inputs whose sensor reports a unit that is not
# power are treated as not configured, rather than read as kW. The load
# forecast is required, so it is refused where it is parsed instead
# (`_validate_and_parse_load_forecast_attrs`), which takes the existing
# missing-forecast path.
_OPTIONAL_POWER_INPUTS = (
    "solver_solar_power_sensor",
    "solver_battery_power_sensor",
    "solver_whole_house_cross_check_sensor",
    "switchboard_grid_meter_sensor",
    "switchboard_battery_power_sensor",
    "grid_sensor",
)


def _refuse_non_power_inputs(cfg: dict) -> dict:
    """`cfg` with each optional power input blanked whose sensor reports a
    stated non-power unit (A, kVA, kWh, unknown). The Repair names it
    (setup_health, #1643); this logs it once per sensor."""
    for key in _OPTIONAL_POWER_INPUTS:
        entity_id = cfg.get(key)
        if not entity_id:
            continue
        try:
            unit = ha_get(entity_id).get("attributes", {}).get("unit_of_measurement")
        except Exception:
            _LOGGER.debug("Nimbus: unit of %s unreadable", entity_id, exc_info=True)
            continue
        if power_scale_or_none(unit) is None:
            warn_refused_input_once(entity_id, unit)
            cfg[key] = None
    return cfg


def ha_call_service(domain: str, service: str, data: dict) -> None:
    """Fire-and-forget HA service call -- same native/REST dual-mode
    split as ha_get()/ha_post_state() above. Currently used only for
    the one-time load-forecast-shape persistent notification (see
    _notify_load_forecast_error_once()) -- any failure here is
    deliberately swallowed by the caller, since a failed notification
    must never be allowed to break the actual solve."""
    if NATIVE.hass is not None:
        NATIVE.hass.add_job(
            functools.partial(NATIVE.hass.services.async_call, domain, service, data)
        )
        return


def ha_call_service_with_response(domain: str, service: str, data: dict) -> dict | None:
    """Same REST call as ha_call_service() above, but for a service that
    returns response data (return_response) -- e.g. weather.get_forecasts,
    whose whole forecast array is ONLY available via this response
    payload on any modern (2023+) HA weather entity, never a plain state
    attribute the way every other forecast source in this file publishes.
    Used by publish_weather_forecast_mirrors() (2026-08-25, nimbus repo
    dashboard follow-up) -- see that function's own docstring.

    Returns the service's own service_response dict (keyed by the
    entity_id(s) targeted), or None on any failure. Deliberately
    swallows every failure rather than raising -- every caller here
    already treats a missing/unavailable forecast source as a graceful
    no-op (see every other optional external source in this file), not
    a reason to break the actual solve.

    Native mode (2026-08-25, real bug found live on devhub -- this
    function's own first version returned None unconditionally here,
    silently no-op'ing publish_weather_forecast_mirrors() on any native
    install without ever surfacing why): same
    asyncio.run_coroutine_threadsafe() bridge fetch_price_history()'s
    own native branch already uses to call async, event-loop-owned HA
    APIs from this file's own sync executor-thread context -- a plain
    hass.services.async_call(..., blocking=True, return_response=True)
    is itself a coroutine, and there's no public sync-callable variant,
    same reasoning as that function's own comment.
    """
    if NATIVE.hass is not None:
        try:
            import asyncio

            async def _call() -> dict:
                return await NATIVE.hass.services.async_call(
                    domain,
                    service,
                    data,
                    blocking=True,
                    return_response=True,
                )

            future = asyncio.run_coroutine_threadsafe(_call(), NATIVE.hass.loop)
            return future.result(timeout=15)
        except Exception:
            # nimbus issue #363 (Mark Purcell, codebase review): the swallow
            # itself is the correct, deliberate contract (see docstring) --
            # what was missing is any breadcrumb AT ALL when it fires.
            # DEBUG, not WARNING: a missing/unavailable weather-forecast
            # service call is already an accepted, routine no-op for every
            # caller here, not an operator-actionable condition on its own.
            _LOGGER.debug(
                "Nimbus Solver: ha_call_service_with_response(%s.%s) failed",
                domain,
                service,
                exc_info=True,
            )
            return None
    # Native only (#2289 item 5): no hass, no response.
    return None


# Real, live household automation design (config/automations.yaml):
# p2p_battery_sell_end_midnight switches the battery to Self-Consume the
# INSTANT the P2P window closes (00:00:00 sharp, no ramp), and
# p2p_haeo_resume_at_4am hands control back at 04:00:00. This is a
# deterministic SWITCH, not something reasoning about marginal profit --
# real, direct household finding (2026-08-22): Nimbus's own shadow plan
# kept discharging for ~30-40 minutes PAST that real cutoff, because the
# existing terminal_value_period_indices mechanism (solver/network.py,
# nimbus repo) is a SOFT economic nudge, and a soft nudge can always be
# outbid if the real export price is still positive enough to look
# marginally profitable. A hard, deterministic real-world rule needs a
# hard LP constraint to match it, not a stronger nudge.
#
# nimbus issue #348 (Mark Purcell, fixed 2026-09-04): the real hour
# count itself is now a wizard field (number.nimbus_solver_post_window_
# self_consume_hours, const.py's CONF_SOLVER_POST_WINDOW_SELF_CONSUME_
# HOURS) -- read via cfg inside fetch_p2p_fixed_export_kw() below, not a
# module constant, so another install's own real self-consume-switch
# timing can be genuinely different from this household's 4h. The
# literal default below is 0, no pin, matching const.py's own
# DEFAULT_SOLVER_POST_WINDOW_SELF_CONSUME_HOURS (household 19 Oct 2026,
# promised on #1700): after midnight the plan may charge or discharge,
# and the battery reserve stops it selling cheaply.
P2P_BLOCK_KEYS = (
    (
        "solver_p2p_block_1_rate_kw",
        "solver_p2p_block_1_start_hour",
        "solver_p2p_block_1_end_hour",
    ),
    (
        "solver_p2p_block_2_rate_kw",
        "solver_p2p_block_2_start_hour",
        "solver_p2p_block_2_end_hour",
    ),
    (
        "solver_p2p_block_3_rate_kw",
        "solver_p2p_block_3_start_hour",
        "solver_p2p_block_3_end_hour",
    ),
)


def _block_minutes(cfg: dict, start_key: str, end_key: str) -> tuple[int, int]:
    """A P2P block's (start, end) in local minutes of the day.

    Household, 12 Oct 2026: block times are picked as a clock time (20:30),
    not whole hours, so the hours are read as a float (20.5 -> 1230). The
    end of the day is 24 (1440); a time picker cannot show 24:00 and shows
    a block ending at midnight as 00:00, so an end of 0 after a later start
    is read as 1440. 00:00 to 00:00 stays "not configured", as before.

    A block that ends the next morning (22:00 to 02:00) ends past 1440 (1560);
    `in_block` places a minute of the day in it. Until 26 Dec 2026 it was
    dropped without a word. Longer than MAX_OVERNIGHT_BLOCK_MINUTES it is a
    slip (20:00 to 17:00), not a block, and stays "not configured".
    """
    start = round(_cfg_num(cfg, start_key, 0.0) * 60)
    end = round(_cfg_num(cfg, end_key, 0.0) * 60)
    if end < start and end + 24 * 60 - start <= MAX_OVERNIGHT_BLOCK_MINUTES:
        end += 24 * 60
    elif end == 0 and start > 0:
        end = 24 * 60
    return start, end


def live_entity_id(hass, domain: str, unique_id: str, fallback: str) -> str:
    """The entity id Home Assistant has registered for one of Nimbus's own
    entities, or `fallback`. A name taken from a load's or car's title is only
    right until either is renamed."""
    try:
        try:
            from .const import DOMAIN
        except ImportError:  # the standalone writer
            from const import DOMAIN  # type: ignore[no-redef]
        from homeassistant.helpers import entity_registry

        real = entity_registry.async_get(hass).async_get_entity_id(
            domain, DOMAIN, unique_id
        )
    except Exception:  # no registry (tests, the standalone writer)
        _LOGGER.debug("No entity registry for %s", unique_id, exc_info=True)
        return fallback
    return real if isinstance(real, str) else fallback


def live_state(hass, domain: str, unique_id: str, fallback: str):
    return hass.states.get(live_entity_id(hass, domain, unique_id, fallback))


class SubentryStates:
    """`hass.states` for one car: a lookup by the id made from its title finds
    the entity under the id it really has (participant_live.py asks by title
    and has no Home Assistant import)."""

    def __init__(self, hass, ids: dict[str, tuple[str, str]]) -> None:
        self._hass = hass
        self._ids = ids  # id made from the title -> (domain, unique id)

    def get(self, entity_id: str):
        known = self._ids.get(entity_id)
        if known is None:
            return self._hass.states.get(entity_id)
        return live_state(self._hass, *known, entity_id)


#: The longest a block that crosses midnight can be. The dispatch blueprint has
#: the same limit.
MAX_OVERNIGHT_BLOCK_MINUTES = 12 * 60


def in_block(minute: float, start: int, end: int) -> bool:
    """Whether a local minute of the day is inside a block (`_block_minutes`)."""
    return start <= minute < end or minute + 24 * 60 < end


def _block_share(minute: float, length: float, start: int, end: int) -> float:
    """The part (0 to 1) of a period of `length` minutes from local minute
    `minute` that lies in the block, on the evening it starts, the morning it
    ends, or the evening after (a period that runs over midnight)."""
    inside = sum(
        max(0.0, min(minute + length, end + day) - max(minute, start + day))
        for day in (-24 * 60, 0, 24 * 60)
    )
    return min(1.0, inside / length)


def _configured_p2p_blocks(cfg: dict) -> list[tuple[float, int, int]]:
    """Every configured P2P block as (rate_kw, start_minute, end_minute),
    in local minutes of the day, with the lead time already taken off the
    start (see fetch_p2p_fixed_export_kw() for the lead-time and
    "rate 0 means not configured" rules). One parser, so the plan's block
    window and the block-start solve trigger (p2p_block_start_minutes())
    can never disagree about when a block begins."""
    lead_time_minutes = _cfg_int(cfg, "solver_p2p_block_lead_time_minutes", 0)

    blocks: list[tuple[float, int, int]] = []
    for rate_key, start_key, end_key in P2P_BLOCK_KEYS:
        try:
            rate_kw = _cfg_num(cfg, rate_key, 0.0)
            start, end = _block_minutes(cfg, start_key, end_key)
        except (TypeError, ValueError):
            continue
        if rate_kw <= 0 or end <= start:
            continue
        blocks.append((rate_kw, max(0, start - lead_time_minutes), end))
    return blocks


def p2p_block_start_minutes(cfg: dict) -> frozenset[int]:
    """Local minute of the day at which each configured P2P block starts,
    lead time included, e.g. {1019} for a 17:00 block with a 1-minute lead.

    The block-start solve trigger in __init__.py fires a solve in exactly
    these minutes. Without it a block's first minute is only ever planned
    if some other trigger happens to land inside it: the phase-locked
    cron runs at :00:30, :05:30, ..., and the price watcher fires only
    when a price sensor's state actually changes. On the reference
    household that cadence was ~15 s until 3 Oct 2026, when its LocalVolts
    writer moved to the v2 API and stopped republishing an unchanged
    price, and from then the 16:59 lead-time minute was never planned.
    """
    return frozenset(start for _rate, start, _end in _configured_p2p_blocks(cfg))


# Household, 15 Oct 2026: "I want it to meet its expected outcomes... not me
# to intervene". With the target only at the deadline, the plan spent every
# minute of slack (the near-term forecast runs below what settles, #1749), so
# a Charge By of 14:00 / 100 % left the battery at ~95 % at 14:00 on the
# taper. The plan therefore also holds the target this many hours earlier.
CHARGE_BY_MARGIN_HOURS = 1.0

# The mode a period of the plan means for the site (Mark Purcell, 6 Dec 2026:
# "Don't make it an edge case, make it a core default. Self consumption if
# you are not exporting in peak and charging in off peak"). Named by the
# planned grid flow, not by the battery, and found by comparing that flow with
# what the two passive modes would give at the same solar and house load.
DISPATCH_MODE_SELF_CONSUME = "self_consume"
DISPATCH_MODE_EXPORT = "export"
DISPATCH_MODE_IMPORT = "import"
DISPATCH_MODE_HOLD = "hold"
# "Within the deadband counts as a match, so small forecast differences fall
# to self_consume, not a forced mode."
DISPATCH_MODE_DEADBAND_KW = 0.05
# Two testers' cases, 26 Nov 2026, kept: an export that is almost all solar
# with a sliver from the battery, and a solar charge with a sliver of grid in
# it, are still self-consumption. A difference up to this share of the
# period's larger flow counts as a match.
DISPATCH_MODE_MATCH_SHARE = 0.10
#: ...and never more than this (Mark Purcell's review, 6 Dec 2026): a share of
#: the flow grows with it, 4 kW on a 40 kW grid charge. The largest sliver the
#: two testers reported was about 1 kW (of a 17 kW charge, #2631), so the cap
#: sits just above that.
DISPATCH_MODE_MATCH_MAX_KW = 1.5


def battery_caps_kw(
    *,
    soc_start_kwh: float,
    hours: float,
    min_soc_kwh: float,
    max_soc_kwh: float,
    max_charge_kw: float,
    max_discharge_kw: float,
    charge_efficiency: float,
    discharge_efficiency: float,
) -> tuple[float, float]:
    """`(charge, discharge)` kW the battery can take and give through one
    period by itself: its power limits, and the room and the energy it has at
    the period's start. A full battery charges 0; an empty one discharges 0."""
    h = max(float(hours), 1e-9)
    room = max(0.0, float(max_soc_kwh) - float(soc_start_kwh))
    have = max(0.0, float(soc_start_kwh) - float(min_soc_kwh))
    charge = min(float(max_charge_kw), room / (max(charge_efficiency, 1e-9) * h))
    discharge = min(float(max_discharge_kw), have * float(discharge_efficiency) / h)
    return max(0.0, charge), max(0.0, discharge)


def dispatch_mode(
    *,
    battery_kw: float,
    grid_net_kw: float,
    charge_cap_kw: float = float("inf"),
    discharge_cap_kw: float = float("inf"),
) -> str:
    """The mode one period of the plan means for the site.

    `battery_kw` is the home battery's planned power (+ discharge, - charge)
    and `grid_net_kw` the planned grid flow (+ import, - export). Their sum
    is the house less the solar: what an idle battery would leave the grid.
    The planned flow is compared with what the two passive modes would give,
    and the first that matches is the mode (Mark Purcell, 6 Dec 2026):

    1. `self_consume`: what self-consumption gives on its own. The battery
       balances the house and the solar as far as its power, its room and
       its energy allow (`charge_cap_kw`, `discharge_cap_kw`), and only what
       it cannot absorb or supply crosses the meter. So a full battery
       exporting surplus solar, and an empty one importing for the house,
       are self-consumption. The default: it wins any tie.
    2. `hold`: what an idle battery gives. Solar less the house goes to or
       from the grid: spare solar exported instead of charged to keep
       headroom, the house imported to keep the battery for later.
    3. `export`: the battery discharges beyond what self-consumption would
       (more than the house needs, or while there is spare solar to charge
       from): it sells into a price spike or a P2P block.
    4. `import`: the battery charges beyond what self-consumption would
       (more than the spare solar, or while the house needs it): it charges
       from the grid.

    A plan between idle and self-consumption is `self_consume` too (Mark
    Purcell's review, 6 Dec 2026: "force only an export in peak or a charge
    off peak"): the battery covering part of the house, or charging from
    spare solar at a slower rate, is neither an export nor a grid charge. So
    `export` always means the battery discharges and `import` that it
    charges, and those two are the only forced commands.

    Reference household, 6 Dec 2026: the plan's next minute, on a solar
    forecast of 0.35 kW, covered the house from the battery. That is
    self-consumption; sent as a forced discharge while the real sun was 3 to
    9 kW, the battery discharged at 2.7 % and the surplus went to the grid."""
    db = DISPATCH_MODE_DEADBAND_KW
    net_demand = grid_net_kw + battery_kw
    passive = min(max(net_demand, -max(0.0, charge_cap_kw)), max(0.0, discharge_cap_kw))
    match = min(
        DISPATCH_MODE_MATCH_MAX_KW,
        max(db, DISPATCH_MODE_MATCH_SHARE * max(abs(battery_kw), abs(grid_net_kw))),
    )
    if abs(battery_kw - passive) <= match:
        return DISPATCH_MODE_SELF_CONSUME
    if abs(battery_kw) <= db:
        return DISPATCH_MODE_HOLD
    if 0.0 < battery_kw < passive or passive < battery_kw < 0.0:
        return DISPATCH_MODE_SELF_CONSUME
    return DISPATCH_MODE_EXPORT if battery_kw > passive else DISPATCH_MODE_IMPORT


def charge_by_period_indices(
    grid_times: list[datetime], period_hours: list[float], deadline_hour: float
) -> frozenset[int]:
    """Household, 14 Oct 2026, "charge by": for each local day whose deadline
    the plan reaches, the last period that ENDS at or before that deadline
    (the LP's soc[t] is the state at the end of period t). A deadline already
    past at the end of period 0 has no such period and is skipped, as is one
    beyond the plan's last period."""
    if not grid_times:
        return frozenset()
    ends = [
        _local(t) + timedelta(hours=float(h))
        for t, h in zip(grid_times, period_hours, strict=False)
    ]
    last: dict[object, int] = {}
    for i, end in enumerate(ends):
        midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
        if end <= midnight + timedelta(hours=float(deadline_hour)):
            last[end.date()] = i
    out = set()
    for i in last.values():
        midnight = ends[i].replace(hour=0, minute=0, second=0, microsecond=0)
        if ends[-1] >= midnight + timedelta(hours=float(deadline_hour)):
            out.add(i)
    return frozenset(out)


def charge_by_target_indices(
    grid_times: list[datetime], period_hours: list[float], deadline_hour: float
) -> frozenset[int]:
    """The periods the Charge By target binds at: every period that ends
    within the CHARGE_BY_MARGIN_HOURS before each day's deadline (clamped at
    midnight), plus the deadline period and the one ending at the window's
    start. The target therefore has to be met an hour early AND held until
    the deadline.

    Binding only the two instants (15 Oct) let the plan sell off the top and
    refill once "now" passed the earlier one: on 16 Oct, with a 15:30 / 100%
    target, the 14:34 plan sold 40 kW for a minute into an 8.9c interval to
    buy back at a forecast 0.7c, the battery hovered at 97-99% instead of
    sitting at 100%, and the taper made the last percent slow to recover
    (household: "no matter what I do it just defers"). When the target is
    out of reach, the window's shortfall is already priced, so the plan
    charges at once."""
    early = max(0.0, float(deadline_hour) - CHARGE_BY_MARGIN_HOURS)
    out = set(charge_by_period_indices(grid_times, period_hours, deadline_hour))
    out |= charge_by_period_indices(grid_times, period_hours, early)
    if not grid_times:
        return frozenset(out)
    ends = [
        _local(t) + timedelta(hours=float(h))
        for t, h in zip(grid_times, period_hours, strict=False)
    ]
    for i, end in enumerate(ends):
        midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
        start = midnight + timedelta(hours=early)
        deadline = midnight + timedelta(hours=float(deadline_hour))
        # Inside the window, and the plan reaches that day's deadline.
        if start < end <= deadline and ends[-1] >= deadline:
            out.add(i)
    return frozenset(out)


def charge_before_block_summary(
    fixed_export_kw,
    charge_kw,
    hours,
    times,
    capacity_kwh: float,
    efficiency: float = 1.0,
) -> dict:
    """Household, 14 Oct 2026: how much charging this plan intends before the
    next P2P block. The Solver tab's plan line only ever records period 0
    ("what to do now"), so a plan that keeps postponing its charge drew 0 all
    morning while every plan held a charge for later. Recorded every solve,
    its history shows that at a glance: a value that stays high and is never
    worked off is a plan that keeps deferring. A block already running is
    skipped to the one after it. Every key is always present (#589)."""
    out: dict = {
        "charge_before_block_kwh": None,
        "charge_before_block_pct": None,
        "next_block_start": None,
    }
    if fixed_export_kw is None:
        return out
    pinned = np.nan_to_num(np.asarray(fixed_export_kw, dtype=float), nan=0.0) > 0.0
    n = min(len(pinned), len(charge_kw), len(hours), len(times))
    i = 0
    while i < n and pinned[i]:
        i += 1
    block = next((j for j in range(i, n) if pinned[j]), None)
    if block is None:
        return out
    kwh = float(
        np.sum(
            np.asarray(charge_kw[:block], dtype=float)
            * np.asarray(hours[:block], dtype=float)
        )
    )
    out["charge_before_block_kwh"] = round(kwh, 2)
    if capacity_kwh > 0:
        # The share of the battery it fills: the energy that lands in the
        # battery after charging losses, never above a full battery. Before
        # losses it read 103 % on 18 Dec 2026 (household: "100% is maximum").
        stored = kwh * min(max(float(efficiency), 0.0), 1.0)
        out["charge_before_block_pct"] = round(
            min(stored / capacity_kwh * 100.0, 100.0), 1
        )
    try:
        out["next_block_start"] = _local(
            datetime.fromisoformat(str(times[block]))
        ).isoformat()
    except (TypeError, ValueError):
        pass
    return out


def _home_rows(batteries: list[dict] | None) -> list[dict] | None:
    """The home battery's plan rows when the plan has more than one battery,
    else None (the fleet figure IS the home battery's)."""
    if not isinstance(batteries, list) or len(batteries) < 2:
        return None
    for b in batteries:
        if isinstance(b, dict) and b.get("name") == "home":
            rows = b.get("forecast")
            return rows if isinstance(rows, list) else None
    return None


def charge_by_summary(
    cfg: dict, forecast: list[dict], batteries: list[dict] | None = None
) -> dict:
    """Household, 14 Oct 2026: what the published plan does about "charge
    by", from its own rows (soc_pct is the SoC at the end of each row). Every
    key is always present, None when the setting is off (#589).

    Charge By binds the HOME battery (solver_plan: charge_by_kwh is the home
    capacity times the %). `forecast[].soc_pct` is the fleet's, so on a site
    with a battery participant it is read from the home battery's own rows
    in `batteries` (16 Oct 2026: Chris's read 88.6 % "short" of 98 % from a
    blend of home and EV)."""
    pct = float(_cfg_num(cfg, "solver_charge_by_percent", 0.0))
    hour = float(_cfg_num(cfg, "solver_charge_by_hour", 16.0))
    out: dict = {
        "charge_by_time": None,
        "charge_by_target_pct": None,
        "charge_by_next": None,
        "charge_by_next_soc_pct": None,
        "charge_by_next_short_pct": None,
    }
    if pct <= 0.0:
        return out
    minutes = round(hour * 60) % (24 * 60)
    out["charge_by_time"] = f"{minutes // 60:02d}:{minutes % 60:02d}"
    out["charge_by_target_pct"] = round(pct, 1)
    times, hours = [], []
    for row in forecast:
        try:
            times.append(datetime.fromisoformat(str(row["time"])))
            hours.append(float(row.get("hours") or 0.0))
        except (KeyError, TypeError, ValueError):
            return out
    indices = charge_by_period_indices(times, hours, hour)
    if not indices:
        return out
    i = min(indices)
    soc = forecast[i].get("soc_pct")
    home = _home_rows(batteries)
    if home is not None:
        soc = home[i].get("soc_pct") if i < len(home) else None
    out["charge_by_next"] = _local(times[i] + timedelta(hours=hours[i])).isoformat()
    if soc is not None:
        out["charge_by_next_soc_pct"] = round(float(soc), 1)
        out["charge_by_next_short_pct"] = round(max(0.0, pct - float(soc)), 1)
    return out


def p2p_block_active(cfg: dict, local_minute: int) -> bool:
    """True when `local_minute` (local minute of the day) is inside a
    configured P2P block, lead time included: the same windows the plan pins
    to the block rate (nimbus #1678)."""
    return any(
        in_block(local_minute, start, end)
        for _rate, start, end in _configured_p2p_blocks(cfg)
    )


def fetch_p2p_fixed_export_kw(
    cfg: dict, grid_times: list[datetime]
) -> list[float] | None:
    """Builds the per-period fixed-export-rate array from however many of
    the 3 P2P blocks are actually configured (rate_kw > 0 -- see
    const.py's own comment on CONF_SOLVER_P2P_BLOCK_1_RATE_KW for why 0
    is the "not configured" signal, no separate enable flag needed).
    Returns None (a complete no-op, identical to no P2P scheme at all)
    if every block is unconfigured -- a fresh install with nothing set
    up sees grid_export stay fully LP-optimized against real spot
    prices, exactly as it already does with zero blocks filled in.

    Each grid_time is checked against every configured block's own
    [start_hour, end_hour) range; the first match wins (blocks are
    assumed non-overlapping -- a real household wouldn't configure two
    blocks covering the same hour, not worth defensive-coding against
    on day one, same call already made for the original single-window
    version). end_hour=24 correctly reaches through midnight, since
    Python's own datetime.hour never returns 24 -- any real hour (0-23)
    satisfies `< 24`.

    nimbus issue #565 (real live household observation, 8 Sep ~17:00
    P2P boundary): a P2P block's own rate is a fixed, pre-configured
    $/kWh value with no live-price dependency -- there's no real reason
    the block's own START needs to wait for the literal hour boundary
    the way a spot-price-dependent decision genuinely does. `number.
    nimbus_solver_p2p_block_lead_time_minutes` (shared across all 3
    blocks, 0 default = complete no-op) shifts each block's own
    effective START minute earlier by that many minutes, so the fixed-
    rate window can begin a minute or so before the configured hour,
    absorbing real dispatch-side lag structurally instead of relying on
    tight solve/automation timing. Only the START shifts -- the END
    stays exactly at end_hour*60, unchanged, matching the issue's own
    scope ("begin a minute or so before"). Clamped to not go below
    0 minutes into the calendar day (`max(0, ...)`) -- a block
    configured to start at hour 0 with a nonzero lead time stays a
    same-day-only comparison, same as every other block, rather than
    reaching back into the previous day's own final periods (a real but
    rare edge case, not worth the added wrap-around complexity for a
    "begin a minute early" feature).

    Real, direct fix (2026-08-22, see SELF_CONSUME_HOURS_AFTER_MIDNIGHT_
    CLOSE's own comment above for the full "why a soft nudge alone
    wasn't enough" story): for any block that runs THROUGH midnight
    (end_hour==24), export is ALSO hard-pinned to exactly 0.0kW for the
    following SELF_CONSUME_HOURS_AFTER_MIDNIGHT_CLOSE hours -- matching
    the real automation's own deterministic self-consume window, every
    real calendar day this multi-day horizon spans, not just the
    nearest one. 0.0kW export, not "no constraint" -- the real automation
    genuinely stops exporting to the grid at that boundary (self-consume
    still lets the battery cover house load, which is a completely
    separate, still-LP-free decision; only the GRID-EXPORT variable
    itself is pinned here).
    """
    blocks = _configured_p2p_blocks(cfg)

    if not blocks:
        return None

    runs_through_midnight = any(
        end_minute == 24 * 60 for _rate_kw, _start_minute, end_minute in blocks
    )
    self_consume_hours = _cfg_int(cfg, "solver_post_window_self_consume_hours", 0)

    # Half-hour periods, far ahead, can hold only part of a block that starts or
    # ends off the half hour (17:45, 20:10). They were in or out by their first
    # minute, up to 30 minutes of the block's energy too much or too little; the
    # block's own time (without the lead) is what they carry now. The fine
    # periods near now stay in or out: those are commands.
    lead = _cfg_int(cfg, "solver_p2p_block_lead_time_minutes", 0)
    result: list[float] = []
    for i, gt in enumerate(grid_times):
        gt_minute = _local(gt).hour * 60 + _local(gt).minute
        j = min(i, max(len(grid_times) - 2, 0))  # the last lasts as the one before
        length = (
            (grid_times[j + 1] - grid_times[j]).total_seconds() / 60
            if len(grid_times) > 1
            else 0.0
        )
        matched_rate = float("nan")
        for rate_kw, start_minute, end_minute in blocks:
            if length >= TIER2_PERIOD_HOURS * 60:
                opens = start_minute + (lead if start_minute else 0)
                share = _block_share(gt_minute, length, opens, end_minute)
            else:
                share = float(in_block(gt_minute, start_minute, end_minute))
            if share > 0.0:
                before = 0.0 if np.isnan(matched_rate) else matched_rate
                matched_rate = (
                    max(before, rate_kw) if share == 1.0 else before + (rate_kw * share)
                )
                if share == 1.0:
                    break
        if (
            runs_through_midnight
            and np.isnan(matched_rate)
            and _local(gt).hour < self_consume_hours
        ):
            matched_rate = 0.0
        result.append(matched_rate)
    return result


def p2p_blocks_daily_energy_kwh(cfg: dict) -> float:
    """kWh the household's configured P2P blocks commit to per day, the sum
    of rate_kw x (end_hour - start_hour) over every configured block, and
    0.0 when none is.

    The P2P volume cap's default when no settlement history says otherwise
    (nimbus #1537). A block is a fixed commitment, a locked window at a
    locked kW delivered every day, so its own energy is the volume the
    household sells as P2P. Before this, an install with blocks but no
    settlement sensor got this repository's reference household's 60 kWh
    (`P2P_RECENT_AVG_VOLUME_FALLBACK_KWH`), and a generic-branch install
    left at the wizard's 0 got no P2P volume at all. The lead time is left
    out: it moves a block's start by minutes, not its committed energy.
    """
    total = 0.0
    for rate_key, start_key, end_key in P2P_BLOCK_KEYS:
        try:
            rate_kw = _cfg_num(cfg, rate_key, 0.0)
            start, end = _block_minutes(cfg, start_key, end_key)
        except (TypeError, ValueError):
            continue
        if rate_kw <= 0 or end <= start:
            continue
        total += rate_kw * (end - start) / 60
    return total


def p2p_bonus_price_by_period(
    bonus_rate: float, fixed_export_kw: list[float] | None, n_periods: int
) -> np.ndarray:
    """The settled P2P rate, offered ONLY in the periods where the
    household actually has a P2P commitment -- and zero everywhere else.

    A P2P premium is not a property of the day, it is a property of the
    BLOCK. The household's scheme settles inside their committed window
    (17:00-24:00 local here); an hour outside it earns plain spot and
    nothing more. Spreading the day's settled $/kWh flat across all 24
    hours hands the oracle money it could not have earned, and the
    oracle -- being an oracle -- spends the day arranging to collect it.

    Confirmed on real devhub data, 2026-09-17, scoring 15 Sep: with a
    flat bonus of $0.2183/kWh (the day's real $10.4032 / 47.668 kWh)
    `j_star` charged the battery at 01:00-02:00 local paying $0.215/kWh
    and dumped 20 kW to grid at 05:00 local into a spot price of
    $0.088/kWh. That is a 13c/kWh loss on its face and no optimiser
    takes it voluntarily -- it only clears because the phantom premium
    turns $0.088 into $0.306. Every dollar of that trade inflates
    `j_star`, and regret is measured against `j_star`.

    The same `grid_oracle` is reused for `j_ref` pricing (#1026), so the
    reference plane was being credited the premium too -- on 15 Sep for
    ~41 kWh of MIDDAY SOLAR export, none of it inside the window. That
    lifts `j_ref` toward `j_ach` and shrinks the numerator. Both ends of
    the EPR fraction moved, both in the direction that depresses it.

    `fixed_export_kw` is the honest window signal and it is already
    built from the household's own configured blocks by
    fetch_p2p_fixed_export_kw() -- non-zero exactly where a commitment
    exists, and explicitly 0.0 through the post-midnight self-consume
    hours where export is pinned off entirely. Reusing it means this
    gate cannot drift away from the window the LP is actually pinned to,
    which a second reading of the block hours here certainly would.

    `fixed_export_kw is None` means no block is configured at all. There
    is then no window information to gate on, so the flat rate is kept:
    that is the pre-existing behaviour and this must not make an install
    with no configured P2P block worse on the strength of a guess.
    """
    if fixed_export_kw is None:
        return np.full(n_periods, bonus_rate)
    return np.where(
        np.asarray(fixed_export_kw, dtype=np.float64) > 0.0, bonus_rate, 0.0
    )


def native_state_changes(
    entity_id: str, start: datetime, end: datetime, *, no_attributes: bool
) -> list[Any]:
    """One entity's recorder state changes over [start, end], native mode only.

    Called from the solve's worker thread: the read runs on HA's loop through
    the recorder's executor, and this blocks up to 30 s for it. The one place
    the solve path reads the recorder (#2289 item 5, B.2b), so a test can
    replace it without installing a fake `homeassistant` package. Raises on
    any failure; every caller degrades on its own.
    """
    import asyncio

    from homeassistant.components.recorder import get_instance, history

    hass = NATIVE.hass
    if hass is None:  # every caller catches and degrades, as it did on hass.loop
        raise RuntimeError("the recorder is read only inside Home Assistant")
    recording.note_read(hass, entity_id)

    async def _fetch() -> dict:
        return await get_instance(hass).async_add_executor_job(
            history.state_changes_during_period,
            hass,
            start,
            end,
            entity_id,
            no_attributes,
        )

    coro = _fetch()
    try:
        future = asyncio.run_coroutine_threadsafe(coro, hass.loop)
    except Exception:
        # nimbus #1825: never scheduled, so close it rather than leave a
        # never-awaited coroutine behind.
        coro.close()
        raise
    return future.result(timeout=30).get(entity_id, [])


def fetch_entity_went_unavailable(
    entity_id: str, after: datetime, end: datetime
) -> bool | None:
    """Did this entity pass through a NON-numeric state (`unavailable`,
    `unknown`, ...) in `(after, end]`? True/False, or None when the recorder
    could not be read (nimbus issue #1477).

    `fetch_entity_history_range()` drops non-numeric rows, which is right for
    its callers but leaves the coverage gate unable to tell two opposite
    things apart once a series stops early:

    * **a held value** -- HA's recorder writes a row only when a state
      CHANGES, so a PV sensor sitting at 0.0 from dusk to midnight writes
      nothing after its last change. Measured on a real install: last row
      `0.0` at 17:39:23, nothing more that day, while sibling sensors kept
      changing. The sensor was fine; it was night.
    * **a real outage** -- the integration drops out and HA records the
      entity as `unavailable`.

    Only the raw states can separate them, so this reads them unfiltered.
    """
    raw: list[str] = []
    if NATIVE.hass is not None:
        try:
            states = native_state_changes(entity_id, after, end, no_attributes=True)
            raw = [s.state for s in states if s.last_changed > after]
        except Exception:
            _LOGGER.debug(
                "Nimbus Solver: fetch_entity_went_unavailable(%s) recorder read failed",
                entity_id,
                exc_info=True,
            )
            return None
    else:
        # Native only (#2289 item 5): no hass, nothing known.
        return None
    for state in raw:
        try:
            float(state)
        except (TypeError, ValueError):
            return True
    return False


def fetch_entity_history_range(
    entity_id: str, start: datetime, end: datetime
) -> list[tuple[datetime, float]]:
    """Real recorded numeric history for one entity over an EXPLICIT
    [start, end) window -- generalizes fetch_price_history()'s own
    "last N days up to right now" shape (this file's other history
    fetch) into an explicit day-window fetch, needed by
    compute_daily_quality_report() to score one specific, already-
    elapsed calendar day rather than a rolling recent window. Same
    REST/native dual-mode split, same "degrade to [] on any failure,
    never crash" discipline as every other real-data fetch in this
    file.
    """
    if NATIVE.hass is not None:
        try:
            states = native_state_changes(entity_id, start, end, no_attributes=True)
        except Exception:
            # nimbus issue #363 (Mark Purcell, codebase review): degrade
            # stays, breadcrumb added -- same reasoning as fetch_price_
            # history()'s own identical recorder-bridge except above.
            _LOGGER.debug(
                "Nimbus Solver: fetch_entity_history_range(%s) recorder read failed",
                entity_id,
                exc_info=True,
            )
            return []
        out: list[tuple[datetime, float]] = []
        for s in states:
            try:
                v = float(s.state)
            except (TypeError, ValueError):
                continue
            out.append((s.last_changed.astimezone(LOCAL_TZ), v))
        return sorted(out, key=lambda x: x[0])
    # Native only (#2289 item 5): no hass means Home Assistant is not
    # attached, so there is no history to read.
    return []


def fetch_entity_attribute_history_range(
    entity_id: str,
    attribute: str,
    start: datetime,
    end: datetime,
    convert: Callable[[Any], Any] = float,
) -> list[tuple[datetime, Any]]:
    """nimbus issue #592: same shape as fetch_entity_history_range()
    just above, for the real case that function can't cover -- a
    water_heater/climate done_entity's own STATE is a mode string
    ("eco"/"performance"), never a number; the value that matters
    (current_temperature) lives on the ATTRIBUTE instead (see
    done_condition.py's own read_current_temperature() for the live-
    read equivalent of this same fact). Fetches WITH attributes (unlike
    fetch_entity_history_range()'s own no_attributes=True), reads
    `attribute` off each historical state instead of the state itself.
    Same dual native/REST mode, same degrade-to-[]-on-any-failure
    discipline as every other real-data fetch in this file.

    nimbus #1825: `convert` turns each raw value into what is returned
    (`float` by default); a value it rejects -- raising TypeError or
    ValueError, or returning None -- is skipped. The scorer passes a
    timestamp parser to read a price source's refresh stamps.
    """
    if NATIVE.hass is not None:
        try:
            states = native_state_changes(entity_id, start, end, no_attributes=False)
        except Exception:
            _LOGGER.debug(
                "Nimbus Solver: fetch_entity_attribute_history_range(%s, %s) "
                "recorder read failed",
                entity_id,
                attribute,
                exc_info=True,
            )
            return []
        out: list[tuple[datetime, Any]] = []
        for s in states:
            raw = s.attributes.get(attribute)
            if raw is None:
                continue
            try:
                v = convert(raw)
            except (TypeError, ValueError):
                continue
            if v is None:
                continue
            out.append((s.last_changed.astimezone(LOCAL_TZ), v))
        return sorted(out, key=lambda x: x[0])
    # Native only (#2289 item 5): no hass means Home Assistant is not
    # attached, so there is no history to read.
    return []


# --- moved from solver_writer.py (#2289 item 6, step 4): the other two history readers ---


def fetch_entity_power_history_kw(
    entity_id: str, start: datetime, end: datetime
) -> list[tuple[datetime, float]]:
    """Real recorded power history normalised to kW **per row**, using
    each sample's OWN recorded `unit_of_measurement`.

    nimbus issue #843 (option A of Mark Purcell's own A/B/C steer,
    2026-09-13). `fetch_entity_history_range()` above deliberately strips
    attributes on BOTH paths -- `no_attributes=True` natively and
    `&minimal_response` over REST -- so per-row units are not merely
    ignored there, they are never fetched. Every caller therefore has to
    lean on `_kw_scale_factor()`, which reads the sensor's CURRENT LIVE
    unit exactly once and applies that single scale across the whole
    window.

    That is structurally unable to see a sensor whose unit changes
    mid-window, which is a real, confirmed thing rather than a
    hypothetical: Mark's own EV pack sensor reports `W` for ~80 seconds
    as the car wakes from sleep, then switches to `kW` --

        08:51:04.410  state=1514.417   unit="W"     <- really 1.514417 kW
        08:51:30.004  state=-774.818   (still W)
        08:52:27.078  state=-0.774994  <- kW from here on

    -- so a live check returning `kW` scaled that 1514.417 by 1.0 and
    the quality report published ~1,500 kW of achieved battery power
    against a real ~80 kW fleet ceiling.

    Deliberately a SEPARATE function rather than a flag on
    fetch_entity_history_range(), and deliberately used by only ONE
    caller (`_resolve_battery_participant_history()`'s participant power
    fetch). Preserving attributes makes a recorder read materially
    heavier -- they are a separate join, and the quality report fetches a
    full day per sensor per participant -- so every other history read in
    this file keeps the cheap attribute-stripped path. That scoping is
    the whole reason option A was viable at all; a blanket change would
    have imposed the cost on every install to fix a wake transient on one
    sensor family.

    Per-row conversion goes through `solver_shared.power_scale_or_none()`, the
    one converter every Nimbus power reading shares (nimbus #1570), rather
    than a convention of its own. A row with no unit at all is taken as
    already-kW, matching `_kw_scale_factor()`'s own documented default for
    the same case.

    Same "degrade to [] on any failure, never crash" discipline as every
    other real-data fetch here.
    """
    if NATIVE.hass is not None:
        try:
            states = native_state_changes(entity_id, start, end, no_attributes=False)
        except Exception:
            _LOGGER.debug(
                "Nimbus Solver: fetch_entity_power_history_kw(%s) recorder read failed",
                entity_id,
                exc_info=True,
            )
            return []
        out: list[tuple[datetime, float]] = []
        for s in states:
            try:
                v = float(s.state)
            except (TypeError, ValueError):
                continue
            scale = power_scale_or_none(  # nimbus #1570, #1643
                s.attributes.get("unit_of_measurement")
            )
            if scale is None:
                continue  # not a power unit: no reading, not kW
            v *= scale
            out.append((s.last_changed.astimezone(LOCAL_TZ), v))
        return sorted(out, key=lambda x: x[0])
    # Native only (#2289 item 5): no hass means Home Assistant is not
    # attached, so there is no history to read.
    return []


def fetch_entity_state_history_range(
    entity_id: str, start: datetime, end: datetime
) -> list[tuple[datetime, str]]:
    """Real recorded STATE-STRING history for one entity over an
    explicit [start, end) window -- same shape and same dual native/
    REST mode as fetch_entity_history_range() just above, but keeps
    each state as its raw string instead of casting to float.

    nimbus issue #768 (Mark Purcell, 2026-09-13): needed for a
    genuinely non-numeric state -- a battery_participant's own
    `battery_participant_available_entity` (a `binary_sensor`,
    "on"/"off", not a number). fetch_entity_history_range() itself
    would silently drop EVERY point for an entity like this (its own
    `float(s.state)` cast fails and skips it), returning an empty
    history regardless of how much real data actually exists -- exactly
    the kind of silent, misleading "history missing" this project's own
    established discipline never wants (see that function's own several
    real-bug-history comments).

    Skips only a genuinely missing/unusable state (None, "unknown",
    "unavailable") -- every other real string state is kept as-is,
    unlike fetch_entity_history_range()'s own numeric-cast filter.
    """
    if NATIVE.hass is not None:
        try:
            states = native_state_changes(entity_id, start, end, no_attributes=True)
        except Exception:
            _LOGGER.debug(
                "Nimbus Solver: fetch_entity_state_history_range(%s) recorder read failed",
                entity_id,
                exc_info=True,
            )
            return []
        out: list[tuple[datetime, str]] = []
        for s in states:
            if s.state in (None, "unknown", "unavailable"):
                continue
            out.append((s.last_changed.astimezone(LOCAL_TZ), s.state))
        return sorted(out, key=lambda x: x[0])
    # Native only (#2289 item 5): no hass means Home Assistant is not
    # attached, so there is no history to read.
    return []


def resample_history_nearest(
    pts: list[tuple[datetime, float]],
    grid_times: list[datetime],
    default: float = 0.0,
    *,
    backfill_first: bool = False,
) -> list[float]:
    """Nearest-at-or-before lookup against real recorded history points
    -- same convention as resample_forecast() elsewhere in this file,
    just against (datetime, value) tuples from fetch_entity_history_
    range() instead of a forecast's own {time, value} dicts.

    What happens when NOTHING in `pts` precedes a given `gt` is an
    explicit, per-caller choice, because the physically correct answer
    genuinely differs by signal type (the same FLOW-vs-STATE split
    resample_history_mean() below already documents):

    - `backfill_first=False` (default): return `default`. Correct for
      power-FLOW signals (solar/load/battery/EV pack power) and for
      boolean availability masks -- absence of data does NOT mean
      "whatever this sensor read the next time it woke up."
    - `backfill_first=True`: return the earliest real sample instead
      (`pts[0][1]`), falling back to `default` only when `pts` is
      genuinely empty. Correct for STATE signals (SoC %, prices), where
      the first real reading of the window is a far better estimate of
      the unobserved earlier state than a hardcoded constant -- an EV
      parked overnight really did sit at its wake-up SoC the whole time.

    nimbus issue #843 (Mark Purcell, root-caused against real household
    recorder data): this function previously ALWAYS initialised `val` to
    `pts[0][1]`, i.e. it silently behaved as `backfill_first=True` for
    every caller, and could therefore return a value recorded AFTER `gt`
    from a function whose whole contract is "at or before" -- never once
    falling through to the `default` its callers explicitly passed.

    Confirmed live impact: an EV whose telemetry genuinely sleeps
    overnight (zero recorder rows 00:00 -> 08:51, real Tesla sleep
    behaviour) had every hour from 00:00-07:00 inherit its first
    post-wake reading. That reading also happened to be a ~1000x-wrong
    W-vs-kW boot transient (a separate, still-open half of #843), so the
    quality report published a ~1,500 kW achieved battery power -- about
    19x the household's real physical fleet ceiling -- for eight
    straight hours, making EPR/regret unusable for that day. The unit
    bug corrupted one sample; THIS bug is what smeared it across a third
    of the day.
    """
    # `pts` is in time order, so the last sample at or before `gt` is found by
    # bisection: a day of history is read hundreds of times by the daily
    # reports (nimbus #2891).
    before_all = pts[0][1] if (pts and backfill_first) else default
    out = []
    for gt in grid_times:
        i = bisect.bisect_right(pts, gt, key=lambda p: p[0])
        out.append(float(pts[i - 1][1] if i else before_all))
    return out


def resample_history_mean(
    pts: list[tuple[datetime, float]],
    grid_times: list[datetime],
    period_hours: float,
    default: float = 0.0,
) -> list[float]:
    """Period-mean lookup against real recorded history points -- averages
    every real sample falling within [grid_time, grid_time + period_hours)
    for each grid point, instead of resample_history_nearest()'s single
    nearest-at-or-before instant.

    nimbus issue #428 (Mark Purcell): confirmed live that a brief, real,
    isolated telemetry spike right at a period boundary (a genuine
    +20.9kW battery sample, seconds wide, against that hour's real mean
    of -2.66kW) gets picked up WHOLE by resample_history_nearest() --
    treated as representative of the entire 15-minute period, flipping
    that period's reconstructed grid direction relative to what a real
    energy-weighted average of the period would show (traced end to end
    against Mark's own real recorder data: the spike alone reconstructs
    to a large positive/importing grid figure, while the real hourly
    mean reconstructs to negative/exporting -- matching the real meter).
    compute_daily_quality_report()'s achieved (J_ach) trajectory
    reconstructs real energy flow (solar/load/battery power) from
    history -- an energy-weighted mean over the period is the physically
    correct way to do that (matches how a real meter integrates power
    into energy over that quarter-hour), not an instantaneous point
    sample of whatever the sensor happened to read at the exact grid
    instant.

    Falls back to resample_history_nearest()'s own nearest-at-or-before
    pick when a period genuinely has zero real samples inside its own
    window (sparse/low-frequency history) -- never fabricates a gap.

    Deliberately scoped to the three power-FLOW signals (solar/load/
    battery) feeding compute_daily_quality_report()'s achieved
    reconstruction -- SoC and price are real STATE values (sample-and-
    hold is the physically correct model for those, not an average),
    and every other caller of resample_history_nearest() is unchanged.
    """
    out = []
    for gt in grid_times:
        window_end = gt + timedelta(hours=period_hours)
        rows = [(ts, v) for ts, v in pts if gt <= ts < window_end]
        if rows:
            # nimbus issue #1008: TIME-WEIGHTED, not a plain average of
            # samples.
            #
            # HA's recorder stores state CHANGES, so samples are
            # irregularly spaced -- dense while a value is moving, sparse
            # while it holds. `sum(vals) / len(vals)` therefore weights a
            # 2-second spike exactly as heavily as a 40-minute plateau,
            # and a battery that jumps to +-40 kW and then sits flat
            # writes a row for every step of the spike and almost none
            # for the plateau.
            #
            # Measured on the reference household, 2026-09-15:
            #
            #   scorer, sample mean   ->  99.675 kWh in / 107.428 out
            #                             = -7.75 kWh net (net DISCHARGE)
            #   inverter counters     -> 106.6   kWh in / 100.9   out
            #                             = +5.70 kWh net (net CHARGE)
            #   HA's own statistics   -> mean -0.2229 kW x 24 h
            #                             = -5.35 kWh  (net CHARGE)
            #
            # HA's statistics mean IS time-weighted, which is why it
            # agrees with the counters to 0.35 kWh while this function
            # disagreed by 13.5 kWh and inverted the day's direction --
            # the reconstructed SoC ran 16.07% -> 0.44% on a day the pack
            # really went 17.4% -> ~20%.
            #
            # Each sample is weighted by how long it HELD: until the next
            # sample, or the end of the window for the last one. The
            # first sample's weight starts at the window boundary rather
            # than at its own timestamp, because whatever value preceded
            # it is carried in by the `else` branch's semantics below --
            # a recorded state holds until the next one replaces it.
            total = 0.0
            weighted = 0.0
            for i, (ts, v) in enumerate(rows):
                next_ts = rows[i + 1][0] if i + 1 < len(rows) else window_end
                span = (next_ts - ts).total_seconds()
                if span <= 0:
                    continue
                weighted += v * span
                total += span
            # Time between the window start and the first recorded sample
            # is held by the last REAL value before the window -- the same
            # last-known-value model resample_history_nearest() applies.
            #
            # Only when such a sample genuinely exists. If nothing
            # precedes the window there is no observation to carry in,
            # and weighting the gap at `default` would INVENT data inside
            # a period that has real samples -- biasing every scored
            # day's first period, since the history fetch starts at the
            # window boundary. A period with no samples at all still
            # falls through to the `else` branch below, which is where
            # the flow-signal "absent power reads as 0" convention
            # belongs.
            prior_rows = [v for ts, v in pts if ts < gt]
            lead_span = (rows[0][0] - gt).total_seconds()
            if lead_span > 0 and prior_rows:
                weighted += prior_rows[-1] * lead_span
                total += lead_span
            out.append(weighted / total if total > 0 else rows[0][1])
        else:
            out.append(resample_history_nearest(pts, [gt], default=default)[0])
    return out


def _kw_scale_factor(entity_id: str) -> float:
    """Real bug found live on devhub 2026-08-28: compute_daily_quality_
    report() and compute_efficiency_backtest_report() both take a
    configured *_power_sensor entity_id and treat its raw historical
    values as already being kW, with no check against what the entity
    itself actually declares. A household pointing solver_solar_power_
    sensor at a native Watts sensor (very common for raw inverter/logger
    telemetry -- confirmed live: sensor.combined_total_dc_power's own
    unit_of_measurement is "W") silently fed solar values ~1000x too
    large into both reports, producing nonsense economics (confirmed
    live: theoretical_maximum_yield/regret_dollars around -$1280/-$1289
    for one real household-day, an impossible magnitude).

    Returns the multiplier to bring a history value into kW: 0.001 for a
    "W" sensor, 1.0 for "kW" or anything else (including no unit at all,
    or a lookup failure) -- 1.0 is the correct default since "kW" was
    always the original, undocumented assumption these two functions
    made; this only corrects the one real, confirmed-live mismatch
    (Watts), not a guess at every possible unit HA's power device class
    could report.
    """
    try:
        unit = ha_get(entity_id).get("attributes", {}).get("unit_of_measurement")
    except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
        return 1.0
    # nimbus #1643: a stated unit that is not power (A, kVA, ...) is still
    # read as kW here, but no longer silently; setup_health raises a Repair.
    if is_non_power_unit(unit):
        warn_non_power_once(entity_id, unit)
    # nimbus #1570: the shared converter (W/kW/MW/GW, any case).
    return power_scale_to_kw(unit)


def power_scale_or_none(unit: object) -> float | None:
    """The multiplier to kW, or None when `unit` is stated but is not a
    power unit -- current (A), apparent power (kVA), energy (kWh) or
    unknown (nimbus #1643). The caller treats None as no reading, never as
    kW. No unit at all is still kW, by design."""
    if is_non_power_unit(unit) or is_energy_unit(unit):
        return None
    return power_scale_to_kw(unit)


@functools.cache
def _nimbus_version() -> str | None:
    """This package's own `manifest.json` version, or None.

    Read from disk rather than taken from the config entry, because this
    module runs in BOTH deployment shapes: natively inside HA, where the
    entity layer supplies `sw_version`, and in the standalone/cron writer,
    where there is no entity layer and no `hass` at all (see this module's
    own header for the dual-import boundary). `manifest.json` sits beside
    this file in both, so it is the one source available to each.

    Returns None rather than raising on any failure -- a missing or
    malformed manifest must never cost a day's score. An unstamped row
    then reads exactly as every row written before this change did, which
    is the correct fallback: "scored by something that did not say".
    """
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest.json")
        with open(path, encoding="utf-8") as handle:
            version = json.load(handle).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    return version if isinstance(version, str) and version else None


def _version_stamp() -> dict[str, str]:
    """`{"nimbus_version": <this release>}`, or `{}` when unknown.

    **Why a dict to splat rather than a plain value** (nimbus issue #1256).
    `_nimbus_version()` can return None, and an explicit
    `"nimbus_version": None` is worse than an absent key: the entity layer's
    own #972 fallback declines to overwrite a key that is already present, so
    a None would publish through as None and suppress the fallback that would
    otherwise have said something true. An absent key reads exactly as every
    row written before #1120 did -- "produced by something that did not say" --
    which is this module's own established convention for an unknown version.

    **Why the publishers stamp at all, when #972 already adds one.** They are
    answering different questions with the same attribute name, and #1256 is
    what happens when the difference is not noticed:

    * #972's entity-level stamp describes the RUNNING install. That is right
      for its own purpose, which is mirror detection -- a `nimbus_version`
      disagreeing with the version just deployed proves the entity_id
      resolved to another install's sensor.
    * #1120/#1219's row-level stamp describes the release that COMPUTED the
      figures. That is what a reader of a once-a-day report needs.

    The four daily publishers restore their previous attributes across a
    restart (`_RESTORE_ACROSS_RESTART = True`), so for them the two answers
    diverge the moment a release is deployed: the figures are yesterday's, the
    running install is today's. Measured on production 2026-09-26 -- a deploy
    at 10:38 AEST left all four sensors reading `nimbus_version: 0.94.420`
    against `generated_at` values of 00:00, 00:00, 00:00:13 and 06:06, every
    one of them computed by v0.94.417. The same quality report had read
    `0.94.417` correctly a few hours earlier, so the stamp moved without the
    figures being recomputed.

    That is not cosmetic. It read as "the #1233 fix shipped in .420 and did
    not work" when the truth was "these are .417's numbers wearing .420's
    label" -- and this project's own standing lesson is that *a version
    difference is not an explanation for a wrong number until the diff is
    actually read*. A stamp that lies makes that check harder, not easier.

    Stamping here makes the claim travel with the computation, so a restore
    reproduces it unchanged alongside `generated_at`.
    """
    version = _nimbus_version()
    return {"nimbus_version": version} if version is not None else {}


# nimbus issue #1302 (spec 003 step 2): moved here verbatim from
# solver_writer.py. Fully self-contained apart from _LOGGER, which this
# module owns -- so no qualification was needed and the body is byte-for-
# byte what it was.
def finite_float(value: object) -> float:
    """`float(value)`, refusing NaN and infinity with ValueError.

    Python's float() accepts "nan" and "inf", so a sensor reporting either
    passed every reader's `except ValueError` and reached the plan. Raised
    as ValueError so each caller's existing fallback and warning apply."""
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number):
        msg = f"non-finite value {value!r}"
        raise ValueError(msg)
    return number


class MissingInput(RuntimeError):
    """A reading no plan can be made without is missing (`needed_num`)."""


#: How long the last good value of a needed reading stands in for a missing
#: one: long enough for an integration that reloads, short enough that a
#: battery at full power has moved little.
NEEDED_HOLD_SECONDS = 180.0
_LAST_GOOD_NEEDED: dict[str, tuple[float, float]] = {}


def needed_num(
    entity_id: str,
    what: str,
    read: Callable[[], float],
    now: float | None = None,
) -> float:
    """A reading no plan can be made without: the home battery's level, the
    buy price, the sell price. Never a stand-in zero.

    A tester, 27 Dec 2026: after a Home Assistant restart his battery's level
    was unavailable, it was planned as 0 % and the plan charged it from the
    grid at full power. A missing buy price was the same fault: 0, so free
    power for the whole plan. `read` gives the value, or NaN when there is
    none. The last good one is held for `NEEDED_HOLD_SECONDS`; past that, or
    when there never was one, `MissingInput` is raised and there is no plan,
    so whatever follows the plan falls back to its safe mode by itself."""
    now = time.monotonic() if now is None else now
    value = read()
    if math.isfinite(value):
        _LAST_GOOD_NEEDED[entity_id] = (value, now)
        return value
    held = _LAST_GOOD_NEEDED.get(entity_id)
    if held is not None and 0.0 <= now - held[1] <= NEEDED_HOLD_SECONDS:
        _LOGGER.debug(
            "Nimbus Solver: %s (%s) has no reading; holding %s from %.0f s ago",
            what,
            entity_id,
            held[0],
            now - held[1],
        )
        return held[0]
    raise MissingInput(f"{what} ({entity_id}) has no reading")


def safe_num(entity_id: str, fallback: float = 0.0, *, quiet: bool = False) -> float:
    """Read entity_id's current state as a float, degrading gracefully
    (WARN + fallback) instead of crashing the whole solve cycle when the
    entity's real state can't be parsed as a number.

    Real, live crash this fixes (Mark Purcell, 2026-08-24, direct
    follow-up to #58's own "it should catch errors and manage them"
    complaint -- see resolve_min_soc_kwh() above for the other half of
    that same conversation): a configured solver_export_price_sensor
    entity's real state came back as '2026-08-24T13:00:00+10:00' (a
    timestamp, not a price) -- the bare, unprotected
    ``float(ha_get(entity_id)["state"])`` this replaces (previously a
    small closure named ``num()``, local to main() and therefore
    untestable in isolation -- extracted here for the same reason as
    resolve_max_discharge_kw()/resolve_min_soc_kwh() above) had no
    defence at all against that shape, and crashed every single solve
    cycle it was reached on. Same class of external-read that "might
    not be shaped as expected" already handled this way elsewhere in
    this file (resolve_max_discharge_kw()'s own malformed-'max'-
    attribute handling).

    0.0 (the default fallback) matches this file's own established "no
    better default exists" convention for a portable/generic install
    with genuinely missing data (the P2P bonus fields, flat fee rate,
    etc. all default the same way). Never for a reading the plan can't do
    without (the battery's level, the buy and sell price): a zero there is a
    wrong plan, not a missing one, so those go through `needed_num()`.
    """
    try:
        return finite_float(ha_get(entity_id)["state"])
    except OSError as e:
        # nimbus #2182 (Mark Purcell): an entity that no longer exists --
        # ha_get()'s 404, an OSError -- is the same "no reading" as an
        # unreadable state, not a reason to fail the whole solve cycle.
        (_LOGGER.debug if quiet else _LOGGER.warning)(
            "Nimbus Solver: entity '%s' could not be read (%s). Falling back "
            "to %s for this solve. Check that the entity still exists.",
            entity_id,
            e,
            fallback,
        )
        return fallback
    except (KeyError, TypeError, ValueError) as e:
        # quiet: the caller treats no reading as normal and carries on
        # without it (the regional spot price goes unavailable for a few
        # seconds at each 5-minute rollover), so the advice below would be
        # wrong for it.
        (_LOGGER.debug if quiet else _LOGGER.warning)(
            "Nimbus Solver: entity '%s' has a non-numeric state -- could "
            "not parse it as a price/SoC value (%s). Falling back to %s "
            "for this solve. Check that this entity is genuinely "
            "configured correctly (a real price/SoC sensor, not "
            "something else that happens to share the name).",
            entity_id,
            e,
            fallback,
        )
        return fallback
