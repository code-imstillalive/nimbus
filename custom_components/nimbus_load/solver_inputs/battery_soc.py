"""The battery's SoC envelope for one Solver cycle: configured percents
resolved to kWh, the live reading validated against them, and the
round-trip efficiency the LP charges.

nimbus issue #735, stage 5. Measured before moving, same as every stage
before it — and the measurement is the reason this block is here and its
neighbour is not.

The issue proposes a `solver_plan` module covering the LP setup. An AST
walk of that whole region (lines resolving the SoC bounds through the
`elements.*Config` construction) reports **26 inputs and 8 outputs** —
which would be a 26-parameter function, strictly worse to read than the
inline code it replaced. Split at the seam the measurement actually
shows, it is two very different halves:

| half | lines | inputs | outputs |
|---|---|---|---|
| **this one** — SoC envelope, validation, efficiency | 91 | 5 | 4 |
| element construction (`BatteryConfig`/`GridConfig`/…) | 82 | **27** | 6 |

Five in and four out is narrower than either seam already extracted
(solar: three out; load: four in, twelve out). The other half is a
*constructor call*, not logic — extracting it would move an argument
list into a second file and add a hop for nothing. **It is deliberately
left in `main()`**, and that is a finding about this issue's own proposed
module list, not an omission.

Two behaviours in here are load-bearing and were, until this extraction,
guarded by nothing at all — no test in the suite referenced either:

- **nimbus issue #328: the starting SoC is passed through honestly, never
  clamped to the configured floor/ceiling.** The 2026-08-23 clamp this
  replaced stopped a real crash loop, but by reporting a *fictional*
  in-range SoC to the LP — every downstream number (planned throughput,
  `total_cost`, the next cycle's own starting assumption, the quality
  report's EPR) was then quietly wrong by the clamped gap. A "tidy-up"
  that reinstates a clamp here re-breaks all of it silently.
- **nimbus issue #601: the excursion warning fires once, then DEBUG, then
  logs a recovery.** The 8 Sep day spent at 0% would otherwise have
  logged it ~800 times overnight.

A **physical** clamp to `[0, capacity_kwh]` does remain, and is a
different thing from the one #328 removed: it exists because a single
glitch sensor reading (negative, or over 100%) would otherwise fail
`elements.BatteryConfig`'s own invariant and kill the periodic solve —
the original 27-crashes-per-window incident. The two clamps are easy to
confuse and the tests beside this module pin both.

`_HOME_BATTERY_SOC_EXCURSION_WARNED` moves here with the code that uses
it. Every reference to it in the repo was inside this block, so the flag
had no business living three thousand lines away from its only reader.

See `solver_inputs/__init__.py` for why the `solver_writer` import is
deferred and by-module; the reasoning is identical and load-bearing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

try:
    from .. import solver_shared
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]

# nimbus issue #601: warn-once/debug/recovered state for the excursion
# log below — a plain module-level flag rather than a keyed set, since
# there is only ever one "home" battery (unlike battery participants,
# which `solver_writer._BATTERY_PARTICIPANT_WARNED` keys by name).
_HOME_BATTERY_SOC_EXCURSION_WARNED = False


def _solver_writer():
    """The `solver_writer` module, imported late and by MODULE (never by
    name) — see this package's `__init__.py` for the full reasoning, and
    #861 for the concrete failure that made it load-bearing."""
    try:
        from .. import solver_writer
    except ImportError:  # pragma: no cover - standalone/cron path
        import solver_writer
    return solver_writer


@dataclass(frozen=True)
class SocEnvelope:
    """The four values this slice produces.

    `min_soc_kwh`/`max_soc_kwh` are the *soft* preference the LP costs
    recovery toward, not hard bounds — `initial_soc_kwh` is allowed to
    sit outside them, and on a real excursion it does. Carrying all four
    together is what stops a caller reconstructing one of them from the
    percents and getting a subtly different number.
    """

    initial_soc_kwh: float
    min_soc_kwh: float
    max_soc_kwh: float
    charge_discharge_efficiency: float


def resolve_soc_envelope(
    cfg,
    *,
    capacity_kwh: float,
    min_pct: float,
    max_pct: float,
    initial_pct: float,
) -> SocEnvelope:
    """Resolve the configured percents to kWh and validate the live SoC.

    The three percents are keyword-only deliberately: they are three
    bare floats of the same unit, and a transposed `min`/`initial` pair
    would produce a plausible envelope and a wrong plan with nothing to
    catch it.
    """
    global _HOME_BATTERY_SOC_EXCURSION_WARNED

    sw = _solver_writer()

    max_soc_kwh_val = capacity_kwh * max_pct / 100.0
    min_soc_kwh_val = sw.resolve_min_soc_kwh(min_pct, capacity_kwh, max_soc_kwh_val)
    initial_soc_kwh_raw = capacity_kwh * initial_pct / 100.0

    # nimbus issue #328 (Mark Purcell) -- honest pass-through, no clamp.
    # The 2026-08-23 clamp this replaced stopped the real 27+-crashes-per-
    # window incident (a live SoC sensor reading below/above the
    # configured floor/ceiling used to crash elements.BatteryConfig's own
    # invariant, propagating a ValueError up through async_track_time_
    # interval every minute), but it did so by silently reporting a
    # FICTIONAL in-range starting SoC to the LP -- every downstream
    # number (planned throughput, total_cost, next cycle's own starting
    # assumption, and the quality-report scorer's EPR ratio) was then
    # quietly wrong by the clamped gap, with only a single WARN log
    # naming that it happened. elements.BatteryConfig.__post_init__ now
    # only requires initial_soc_kwh to sit inside the PHYSICAL range [0,
    # capacity_kwh] (never raises for a below-floor/above-ceiling value
    # on its own), and build_plan()'s own soc[t]/underfill[t]/overfill[t]
    # construction treats min_soc/max_soc as a SOFT, costed preference
    # the LP schedules real recovery toward -- so the raw, true value can
    # go straight to the LP honestly, with both sides of any downstream
    # comparison (this solve and the quality-report scorer) seeing the
    # same real state.
    initial_soc_kwh = initial_soc_kwh_raw
    # nimbus issue #601: same warn-once/debug/recovered treatment as
    # build_extra_batteries()'s own per-participant SoC-excursion warning
    # -- the 8 Sep day at 0% would otherwise have logged this ~800 times
    # overnight. See _HOME_BATTERY_SOC_EXCURSION_WARNED's own module-
    # level comment above for why this is a plain flag, not a set entry.
    if not (min_soc_kwh_val <= initial_soc_kwh_raw <= max_soc_kwh_val):
        _initial_pct_raw = (
            initial_soc_kwh_raw / capacity_kwh * 100.0 if capacity_kwh > 0 else 0.0
        )
        if not _HOME_BATTERY_SOC_EXCURSION_WARNED:
            _HOME_BATTERY_SOC_EXCURSION_WARNED = True
            solver_shared._LOGGER.warning(
                "Nimbus Solver: live battery SoC %.2f%% is outside the "
                "configured Solver floor/ceiling [%.2f%%, %.2f%%] -- the LP "
                "is scheduling real recovery this cycle rather than having "
                "this state clamped away. If this repeats every period the "
                "real battery is stuck outside its own configured range "
                "(fault, cold pack, sensor drift) -- investigate rather "
                "than lower the floor. (Logged once per excursion; further "
                "cycles are DEBUG until it recovers.)",
                _initial_pct_raw,
                min_pct,
                max_pct,
            )
        else:
            solver_shared._LOGGER.debug(
                "Nimbus Solver: live battery SoC %.2f%% still outside the "
                "configured Solver floor/ceiling [%.2f%%, %.2f%%] this "
                "cycle.",
                _initial_pct_raw,
                min_pct,
                max_pct,
            )
    elif _HOME_BATTERY_SOC_EXCURSION_WARNED:
        _HOME_BATTERY_SOC_EXCURSION_WARNED = False
        _initial_pct_raw = (
            initial_soc_kwh_raw / capacity_kwh * 100.0 if capacity_kwh > 0 else 0.0
        )
        solver_shared._LOGGER.info(
            "Nimbus Solver: live battery SoC %.2f%% has recovered back "
            "inside the configured Solver floor/ceiling [%.2f%%, %.2f%%].",
            _initial_pct_raw,
            min_pct,
            max_pct,
        )
    # A genuinely PHYSICAL clamp still has to stay, same reasoning as
    # _compute_report_for_window()'s own site (see that comment) --
    # elements.BatteryConfig still rejects a value outside the true
    # physical range [0, capacity_kwh], and this loop runs every solve
    # cycle against a live sensor, so a single glitch reading (>100% or
    # negative) must not crash the periodic solve the way the original
    # 27+-crashes-per-window incident did.
    if not (0.0 <= initial_soc_kwh_raw <= capacity_kwh):
        initial_soc_kwh = min(max(initial_soc_kwh_raw, 0.0), capacity_kwh)
        solver_shared._LOGGER.warning(
            "Nimbus Solver: live battery SoC reading is outside the "
            "battery's own PHYSICAL range [0, %.2f kWh] -- clamping to "
            "%.4f kWh to keep this solve alive. This is sensor nonsense "
            "(calibration drift, a template-averaging overshoot), not a "
            "real state -- investigate the sensor if this recurs.",
            capacity_kwh,
            initial_soc_kwh,
        )
    charge_discharge_efficiency = (
        min(sw._cfg_num(cfg, "solver_efficiency_percent", 95.0) / 100.0, 0.999) ** 0.5
    )
    return SocEnvelope(
        initial_soc_kwh=initial_soc_kwh,
        min_soc_kwh=min_soc_kwh_val,
        max_soc_kwh=max_soc_kwh_val,
        charge_discharge_efficiency=charge_discharge_efficiency,
    )


# nimbus issue #2651 (Mark Purcell): "the battery soc min should hold the
# remaining overnight load forecast". A period counts as dark when its solar
# forecast is at most this share of the horizon's own peak, so the test needs
# no clock, no sun position and no array size.
_DARK_SHARE_OF_PEAK_SOLAR = 0.01

# What resolve_overnight_need() last built, for the published plan. Empty
# while the setting is off, so an install that never turns it on publishes
# nothing new.
_OVERNIGHT_NEED_PUBLISHED: dict[str, object] = {}


def published_overnight_need() -> dict[str, object]:
    """`{"overnight_need": {...}}` for the plan's attributes, or `{}` while
    the overnight need is off. One fixed-shape dict of scalars."""
    if not _OVERNIGHT_NEED_PUBLISHED:
        return {}
    return {"overnight_need": dict(_OVERNIGHT_NEED_PUBLISHED)}


def _passive_soc_path(
    net_kw: Sequence[float],
    hours: Sequence[float],
    *,
    initial_soc_kwh: float,
    min_soc_kwh: float,
    max_soc_kwh: float,
    max_charge_kw: float,
    max_discharge_kw: float,
    charge_efficiency: float,
    discharge_efficiency: float,
) -> list[float]:
    """The SoC at the end of each period for a battery that only stores the
    solar the house does not use (`net_kw` > 0) and covers what solar does
    not (`net_kw` < 0), within its power limits and its floor and ceiling. A
    start outside the floor/ceiling is kept, not pulled in."""
    path: list[float] = []
    soc = float(initial_soc_kwh)
    for net, h in zip(net_kw, hours, strict=True):
        if net >= 0.0:
            gain = min(net, max_charge_kw) * h * charge_efficiency
            # Above the ceiling (a live excursion, #328) this holds the excursion
            # value rather than rising with more surplus: the night target is then
            # lower, never higher, which is the safe side (Mark Purcell, #2667).
            soc = min(soc + gain, max(max_soc_kwh, soc))
        else:
            draw = min(-net, max_discharge_kw) * h / discharge_efficiency
            soc = max(soc - draw, min(min_soc_kwh, soc))
        path.append(soc)
    return path


def overnight_need_targets(
    *,
    load_kw: Sequence[float],
    solar_kw: Sequence[float],
    period_hours: Sequence[float],
    initial_soc_kwh: float,
    min_soc_kwh: float,
    max_soc_kwh: float,
    max_charge_kw: float,
    max_discharge_kw: float,
    charge_efficiency: float,
    discharge_efficiency: float,
    contingency_kwh: float = 0.0,
) -> tuple[float, ...] | None:
    """The SoC (kWh) the battery should hold at the END of each period to
    carry the house through the night; 0.0 where there is no target.

    A night is a run of periods in which solar does not cover the house and
    at least one is dark. A cloudy dip in the day has no dark period, so it
    is left to prices. Through a night, and in the one period before it, the
    target is the floor (`min_soc_kwh`) plus the forecast house load solar
    does not cover from the next period to the end of the night, at the
    battery's discharge efficiency, plus the contingency. It therefore falls
    as the night goes on and ends at floor + contingency in the last period
    before solar covers the house again, after which nothing is held.

    The target is capped at the battery's max SoC and at the passive path:
    the SoC the battery reaches from where it is now by only storing solar
    the house does not use and covering what solar does not. So it never
    asks for energy that only the grid could supply. A battery already under
    the need (the house used more than forecast) is held on its own path
    down and is not made to buy the difference back, and a day too dull to
    fill the battery lowers the target to what that day can give.

    None when the forecast has no night to plan for: no solar at all in the
    horizon, or no dark period.
    """
    n = min(len(load_kw), len(solar_kw), len(period_hours))
    if n == 0:
        return None
    load = [max(float(load_kw[t]), 0.0) for t in range(n)]
    solar = [max(float(solar_kw[t]), 0.0) for t in range(n)]
    hours = [float(period_hours[t]) for t in range(n)]
    peak = max(solar)
    if peak <= 0.0:
        return None
    dark = [solar[t] <= _DARK_SHARE_OF_PEAK_SOLAR * peak for t in range(n)]
    if not any(dark):
        return None
    uncovered = [dark[t] or solar[t] < load[t] for t in range(n)]
    eff_out = discharge_efficiency if discharge_efficiency > 0 else 1.0
    passive = _passive_soc_path(
        [solar[t] - load[t] for t in range(n)],
        hours,
        initial_soc_kwh=initial_soc_kwh,
        min_soc_kwh=min_soc_kwh,
        max_soc_kwh=max_soc_kwh,
        max_charge_kw=max_charge_kw,
        max_discharge_kw=max_discharge_kw,
        charge_efficiency=charge_efficiency,
        discharge_efficiency=eff_out,
    )
    target = [0.0] * n
    t = 0
    while t < n:
        if not uncovered[t]:
            t += 1
            continue
        first = t
        while t < n and uncovered[t]:
            t += 1
        last = t - 1
        if not any(dark[first : last + 1]):
            continue
        remaining = 0.0
        for k in range(last, max(first - 1, 0) - 1, -1):
            wanted = min(min_soc_kwh + remaining + contingency_kwh, max_soc_kwh)
            target[k] = max(min(wanted, passive[k]), 0.0)
            if k >= first:
                remaining += max(load[k] - solar[k], 0.0) * hours[k] / eff_out
    return tuple(target)


def resolve_overnight_need(
    *,
    premium: float,
    contingency_percent: float,
    load_kw: Sequence[float],
    solar_kw: Sequence[float],
    period_hours: Sequence[float],
    capacity_kwh: float,
    soc_envelope: SocEnvelope,
    max_charge_kw: float,
    max_discharge_kw: float,
) -> tuple[tuple[float, ...] | None, float]:
    """The home battery's overnight-need curve and its premium, from the two
    Solver settings (Below-need premium, Morning contingency): `(None, 0.0)`
    while the premium is 0 (off, the default), and no curve when the forecast
    has no night.

    Nothing here names an entity, a retailer or a clock time: the curve comes
    from the load and solar forecasts this solve already uses.
    """
    _OVERNIGHT_NEED_PUBLISHED.clear()
    premium = max(float(premium), 0.0)
    if premium <= 0.0:
        return None, 0.0
    contingency_kwh = (
        capacity_kwh * min(max(float(contingency_percent), 0.0), 100.0) / 100.0
    )
    target = overnight_need_targets(
        load_kw=load_kw,
        solar_kw=solar_kw,
        period_hours=period_hours,
        initial_soc_kwh=soc_envelope.initial_soc_kwh,
        min_soc_kwh=soc_envelope.min_soc_kwh,
        max_soc_kwh=soc_envelope.max_soc_kwh,
        max_charge_kw=max_charge_kw,
        max_discharge_kw=max_discharge_kw,
        charge_efficiency=soc_envelope.charge_discharge_efficiency,
        discharge_efficiency=soc_envelope.charge_discharge_efficiency,
        contingency_kwh=contingency_kwh,
    )
    active = [i for i, v in enumerate(target or ()) if v > 0.0]
    first = active[0] if active else None
    last = first
    while last is not None and last + 1 in active:
        last += 1
    held = target[first] if target is not None and first is not None else None
    _OVERNIGHT_NEED_PUBLISHED.update(
        {
            "premium": round(premium, 4),
            "contingency_kwh": round(contingency_kwh, 3),
            # The first period with a target (0 = the night has begun), the
            # SoC to hold at its end, and the hours from now until solar
            # covers the house again. None with no night in the forecast.
            "first_period": first,
            "target_kwh": round(held, 3) if held is not None else None,
            "target_percent": round(held / capacity_kwh * 100.0, 2)
            if held is not None and capacity_kwh > 0
            else None,
            "hours_until_solar_covers": round(
                sum(float(period_hours[i]) for i in range(last + 1)), 2
            )
            if last is not None
            else None,
        }
    )
    if not active:
        return None, premium
    return target, premium
