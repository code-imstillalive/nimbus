"""Solar forecast input gathering for the Solver cycle.

Moved verbatim out of `solver_writer.main()` (nimbus issue #735, stage 1)
-- a pure code-organization change, no behaviour change intended or made.
Every comment below is the original one; they carry real institutional
history (live household findings, reversed decisions, and the specific
regressions each guard exists to prevent) that would be lost by
paraphrasing them into a shorter module.

The three nested closures `main()` used to define (`fetch_solar_source_
safe`, `fetch_open_meteo_solar_raw`, `fetch_solcast_solar_raw`) are now
module-level privates taking `grid_times`/`n_periods` explicitly instead
of closing over `main()`'s own locals -- the only structural difference.

See this package's own `__init__.py` for why the `solver_writer` import
is deferred into each function body rather than done at module scope.
"""

from __future__ import annotations

import json
import urllib.error

# timedelta joined datetime here with nimbus issue #1259s rolling-window
# measurement, which moved into this module. Stdlib, never patched.
from datetime import datetime, timedelta

import numpy as np

try:
    from .. import solver_shared
except ImportError:  # pragma: no cover - standalone/cron path
    import solver_shared  # type: ignore[no-redef]

try:
    from . import solar_running_low
except ImportError:  # pragma: no cover - standalone/cron path
    from solver_inputs import solar_running_low  # type: ignore[no-redef]

try:
    from .. import device_forecasts
except ImportError:  # pragma: no cover - standalone/cron path
    import device_forecasts  # type: ignore[no-redef]


def _solver_writer():
    """The `solver_writer` module, imported late and by MODULE (never by
    name) -- see this package's `__init__.py` for the full reasoning on
    both counts. Dual-mode try/except is the same shape every other
    project-internal import in `solver_writer` itself already uses: this
    code is loaded both as part of the real package and as a bare top-
    level module by the test harness (tests/_solver_path.py) and the
    standalone/cron deployment."""
    try:
        from .. import solver_writer
    except ImportError:  # pragma: no cover - standalone/cron path
        import solver_writer
    return solver_writer


def _resampler(entries: list[dict]):
    """resample_instants() for a series of instantaneous readings
    (Open-Meteo's `watts`, #2004), resample_forecast() for anything else."""
    sw = _solver_writer()
    if entries and all(p.get("instant") for p in entries):
        return sw.resample_instants
    return sw.resample_forecast


def _fetch_solar_source_safe(
    entity_id: str,
    grid_times: list[datetime],
    n_periods: int,
) -> tuple[list[float], list[float], list[float]] | None:
    """(value, lower, upper) kW arrays for ONE solar source -- reads
    whichever shape _solar_entries_from_attributes() recognizes
    (generic forecast=[...], Solcast's own detailedForecast=[...],
    or Open-Meteo's own watts={...} -- nimbus issue #542), or None
    on any failure. See build_solar_arrays()'s own comment for why a
    missing source is DROPPED, never zero-filled.

    nimbus issue #543 (Mark Purcell): distinguishes an entity that's
    genuinely unreachable (HTTP/URL failure) from one that's healthy
    but publishes a shape none of the three readers above recognize
    (a real configuration fact, not a transient) -- the two used to
    share one generic "unavailable" message, which sent a household
    looking for a network/entity problem that didn't exist. Both
    reasons still drop the source from this cycle's blend either way.
    """
    sw = _solver_writer()
    try:
        attrs = sw.ha_get(entity_id)["attributes"]
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        json.JSONDecodeError,
    ) as e:
        _warn_solar_source_dropped_once(entity_id, "unavailable", str(e))
        return None
    fc = sw._solar_entries_from_attributes(attrs)
    if fc is None:
        _warn_solar_source_dropped_once(
            entity_id,
            "shape not recognized",
            "no forecast/detailedForecast/watts attribute",
        )
        return None
    try:
        # Real, honest clamp: a ML forecaster can produce a tiny
        # negative excursion near zero (physically impossible for
        # solar) -- found live on this script's very first real run.
        resample = _resampler(fc)
        value = [max(0.0, v) for v in resample(fc, "value", grid_times)]
        has_bounds = any(p.get("lower") is not None for p in fc)
        if has_bounds:
            lower = [max(0.0, v) for v in resample(fc, "lower", grid_times)]
            upper = [max(0.0, v) for v in resample(fc, "upper", grid_times)]
            lower = [min(lower[i], value[i]) for i in range(n_periods)]
            upper = [max(upper[i], value[i]) for i in range(n_periods)]
        else:
            lower = list(value)
            upper = list(value)
        _note_solar_source_recovered(entity_id)
        return value, lower, upper
    except (
        KeyError,
        # nimbus issue #363 (Mark Purcell): parse_iso() now normalizes
        # a naive timestamp to UTC rather than raising, but a source
        # publishing a genuinely unparseable (non-ISO) time string
        # still raises ValueError from datetime.fromisoformat() --
        # this except clause never caught that at all, so a bad
        # third-party source took down the ENTIRE solve cycle with a
        # traceback instead of just being dropped from the blend,
        # same as every other real failure mode here already is.
        TypeError,
        ValueError,
    ) as e:
        # nimbus issue #363: was print(..., file=sys.stderr) -- HA
        # does not route container stdout/stderr into its own log or
        # error_log, so this operationally-relevant warning (a real
        # solar source dropping out of the blend) was invisible to
        # anyone using the HA UI or `ha_get_logs`.
        _warn_solar_source_dropped_once(entity_id, "malformed", str(e))
        return None


def _fetch_open_meteo_solar_raw(
    grid_times: list[datetime],
    cfg: dict,
) -> tuple[list[float], list[float], list[float]] | None:
    """Real, DIRECT read of Open-Meteo Solar Forecast's own 8 native
    entities (today/tomorrow/d2..d7) -- reshaped from their native
    watts={timestamp: value} dict shape via the same
    _solar_entries_from_attributes() every solar reader in this file
    now shares (nimbus issue #542 item 1), no intermediate HA
    template sensor. Auto-detected via entity_exists() on the
    anchor entity -- a complete no-op, not an error, on any install
    without Open-Meteo Solar Forecast. No real per-point uncertainty
    data exists from this source -- lower/upper mirror value (a
    zero-width band), same honest default as every other
    no-uncertainty source.

    nimbus issue #546: no skip_entities parameter -- dedup against a
    configured solver_solar_forecast_sensor_1/2/3 pointed at one of
    THESE SAME 8 entities happens at the caller, by skipping that
    configured source's own standalone fetch entirely rather than
    excluding one entity from THIS multi-entity read (see
    _is_known_solar_integration_entity()'s own docstring for the
    real regression an entity-level skip caused).
    """
    sw = _solver_writer()
    # nimbus #1994: the integration's own entities as the entity registry
    # finds them; today's is the anchor, as its fixed entity_id was.
    known = known_open_meteo_entities(cfg)
    if not known or not sw.entity_exists(known[0]):
        return None
    entries: list[dict] = []
    for eid in known:
        if not sw.entity_exists(eid):
            continue
        fc = sw._solar_entries_from_attributes(sw.ha_get(eid)["attributes"])
        if fc:
            entries.extend(fc)
    if not entries:
        return None
    entries.sort(key=lambda e: e["time"])
    resample = _resampler(entries)
    value = [max(0.0, v) for v in resample(entries, "value", grid_times)]
    return value, list(value), list(value)


def _fetch_solcast_solar_raw(
    grid_times: list[datetime],
    n_periods: int,
    cfg: dict,
) -> tuple[list[float], list[float], list[float]] | None:
    """Real, DIRECT read of Solcast's own native entities
    (today, tomorrow and days 3-7, #2560) -- reshaped from their native detailedForecast
    list shape (30-min resolution, period_start/pv_estimate/
    pv_estimate10/pv_estimate90) via the same
    _solar_entries_from_attributes() every solar reader in this file
    now shares (nimbus issue #542 item 1), no intermediate HA
    template sensor. Auto-detected, a complete no-op on any install
    without Solcast. Carries Solcast's own REAL p10/p90 as genuine
    lower/upper confidence bounds -- a real bonus over Open-Meteo,
    which has none. pv_estimate is already kW average power for its
    30-min period, NOT the parent entity's own "kWh" unit tag
    (confirmed live, 2026-08-22: a real midday pv_estimate landed
    squarely between real measured solar and Open-Meteo's own kW
    value, not double that -- no unit conversion applied here.

    nimbus issue #546: no skip_entities parameter -- see
    _fetch_open_meteo_solar_raw()'s own docstring for why the dedup
    moved to the caller.
    """
    sw = _solver_writer()
    # nimbus #1994: as for Open-Meteo above, today's entity is the anchor.
    known = known_solcast_entities(cfg)
    if not known or not sw.entity_exists(known[0]):
        return None
    entries: list[dict] = []
    for eid in known:
        if not sw.entity_exists(eid):
            continue
        fc = sw._solar_entries_from_attributes(sw.ha_get(eid)["attributes"])
        if fc:
            entries.extend(fc)
    if not entries:
        return None
    entries.sort(key=lambda e: e["time"])
    value = [max(0.0, v) for v in sw.resample_forecast(entries, "value", grid_times)]
    lower = [max(0.0, v) for v in sw.resample_forecast(entries, "lower", grid_times)]
    upper = [max(0.0, v) for v in sw.resample_forecast(entries, "upper", grid_times)]
    lower = [min(lower[i], value[i]) for i in range(n_periods)]
    upper = [max(upper[i], value[i]) for i in range(n_periods)]
    return value, lower, upper


def _add_legacy_members(
    cfg: dict,
    grid_times: list[datetime],
    n_periods: int,
    _add_member,
) -> None:
    """Today's solar members, read from the Solver's settings: every install
    whose device setup is not `active`."""

    # nimbus issue #546 (Mark Purcell, real regression the same day
    # #542/#543 shipped): whether auto-include is on, computed once up
    # front -- a configured source that resolves to a known Open-Meteo/
    # Solcast entity is skipped as a STANDALONE member whenever the
    # matching auto-include fetch is going to run anyway, so that
    # integration is represented exactly once, by its own full-coverage
    # multi-entity read, never by a second, narrower read of one of its
    # own entities. See _is_known_solar_integration_entity()'s own
    # docstring for the real regression the previous (entity-level
    # skip_entities) dedup caused.
    auto_include_known_solar = bool(cfg.get("solver_auto_include_known_solar"))

    def _skip_as_standalone_source(entity_id: str) -> bool:
        return auto_include_known_solar and _is_known_solar_integration_entity(
            entity_id, cfg
        )

    # Source 1: whatever's configured via the Solver settings wizard
    # (this household: Nimbus's own self-trained model).
    configured_entity = cfg.get("solver_solar_forecast_sensor")
    # Mark Purcell, 2 Dec 2026: "Nimbus can see the solcast integration, so it
    # can configure itself." A configured entity of a known integration is read
    # as that whole integration (every day it publishes), once.
    read_whole: set[str] = set()

    def _add_configured(entity_id: str) -> None:
        fetch = _whole_integration_fetch(entity_id, cfg, grid_times, n_periods)
        if fetch is None:
            _add_member(
                _fetch_solar_source_safe(entity_id, grid_times, n_periods),
                entity_id in known_solcast_entities(cfg),
            )
            return
        family, fetcher, is_solcast = fetch
        if family not in read_whole:
            read_whole.add(family)
            _add_member(fetcher(), is_solcast)

    if configured_entity and not _skip_as_standalone_source(configured_entity):
        _add_configured(configured_entity)

    # Known real integrations (Open-Meteo, Solcast) -- ONLY included if
    # switch.nimbus_solver_auto_include_known_solar is explicitly ON
    # (2026-08-22, direct household correction: this used to run
    # unconditionally, dressed up as "auto-detect", entirely outside the
    # 3 solar_forecast_sensor_1/2/3 config fields -- "then what is the
    # purposed of having 3 inputs since it forces user ot autodetect...
    # that feels wrong". Default is False (see Nimbus's own const.py
    # comment on CONF_SOLVER_AUTO_INCLUDE_KNOWN_SOLAR) -- a fresh
    # install gets exactly what's configured in sources 1/2/3, nothing
    # more, unless this switch is explicitly turned on.
    if auto_include_known_solar:
        for fetcher, is_solcast in (
            (lambda: _fetch_open_meteo_solar_raw(grid_times, cfg), False),
            (lambda: _fetch_solcast_solar_raw(grid_times, n_periods, cfg), True),
        ):
            result = fetcher()
            _add_member(result, is_solcast)

    # Optional generic ADDITIONAL sources (solver_solar_forecast_
    # sensor_2/_3) -- for any OTHER solar forecast integration this
    # writer doesn't already know how to auto-detect (portability for
    # a different household's own install), or a second pointer at the
    # same known integration if wanted. Blank (the default) contributes
    # nothing, same guarantee as every other optional field.
    for entity_id in (
        cfg.get("solver_solar_forecast_sensor_2"),
        cfg.get("solver_solar_forecast_sensor_3"),
    ):
        if not entity_id or _skip_as_standalone_source(entity_id):
            continue
        _add_configured(entity_id)


def _whole_integration_fetch(entity_id: str, cfg: dict, grid_times, n_periods):
    """(family, fetcher, is_solcast) when `entity_id` is one of Solcast's or
    Open-Meteo's own entities: the fetcher reads all of that integration's
    days. None for any other sensor."""
    if entity_id in known_solcast_entities(cfg):
        return (
            "solcast",
            lambda: _fetch_solcast_solar_raw(grid_times, n_periods, cfg),
            True,
        )
    if entity_id in known_open_meteo_entities(cfg):
        return (
            "open_meteo",
            lambda: _fetch_open_meteo_solar_raw(grid_times, cfg),
            False,
        )
    return None


def _own_forecast_end(entity_id: str) -> datetime | None:
    """The end of the period the plan may take Nimbus's own solar forecast for: its rows' end, cut
    at its `plan_until` (days it shows but has not proved itself on, e.g. GFS alone 3-5 days out,
    are never planned on). None while it has no rows, or no day it may be planned on."""
    sw = _solver_writer()
    try:
        attrs = sw.ha_get(entity_id)["attributes"]
        rows = attrs.get("forecast") or []
        has_gate = "plan_until" in attrs
        gate = attrs.get("plan_until")
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
    ):
        return None
    if not rows:
        return None
    try:
        last = solver_shared.parse_iso(rows[-1]["time"])
        step = (
            solver_shared.parse_iso(rows[-1]["time"])
            - solver_shared.parse_iso(rows[-2]["time"])
            if len(rows) > 1
            else timedelta(hours=1)
        )
    except (KeyError, TypeError, ValueError):
        return None
    end = last + step
    if has_gate:
        if gate is None:
            return None  # nothing it may be planned on yet
        try:
            end = min(end, solver_shared.parse_iso(gate))
        except (TypeError, ValueError):
            return None
    return end


def _apply_own_solar_forecaster(
    cfg: dict,
    grid_times: list[datetime],
    n_periods: int,
    values: list,
    lowers: list,
    uppers: list,
    is_solcast: list,
) -> None:
    """Nimbus's own solar forecaster (solar_forecaster_ha.py), as the household chose under
    Configure -> Solar forecaster. `replace`: plan on it alone for every period it covers; `blend`:
    one more member for those periods. Past its end (it covers about four days), or while it has no
    forecast at all, the other sources carry the plan, so an outage or a long horizon never leaves
    the plan without solar. `forecast_only` (and switched off) changes nothing. In place."""
    use = cfg.get("solar_forecaster_use")
    entity = cfg.get("solar_forecaster_sensor")
    if not entity or use not in ("blend", "replace"):
        return
    end = _own_forecast_end(entity)
    if end is None:
        return
    own = _fetch_solar_source_safe(entity, grid_times, n_periods)
    if own is None:
        return
    covered = np.array([t < end for t in grid_times])
    ov, ol, ou = (np.array(x, dtype=float) for x in own)
    if values:
        others = (
            np.mean(values, axis=0),
            np.min(lowers, axis=0),
            np.max(uppers, axis=0),
        )
    else:
        others = (ov, ol, ou)
    # beyond its coverage the member stands in as the others' own blend (neutral there)
    fv, fl, fu = (
        np.where(covered, mine, theirs)
        for mine, theirs in zip((ov, ol, ou), others, strict=True)
    )
    if use == "replace":
        if values and not covered.all():
            keep = (np.array(values), np.array(lowers), np.array(uppers))
            values[:] = [np.where(covered, fv, row) for row in keep[0]]
            lowers[:] = [np.where(covered, fl, row) for row in keep[1]]
            uppers[:] = [np.where(covered, fu, row) for row in keep[2]]
        else:
            values[:], lowers[:], uppers[:] = [fv], [fl], [fu]
            is_solcast[:] = [False]
        return
    values.append(fv)
    lowers.append(fl)
    uppers.append(fu)
    is_solcast.append(False)


#: A member's contract reason as #543's warning names it.
_DROP_REASON = {"shape_not_recognized": "shape not recognized"}
_DROP_DETAIL = {
    "unavailable": "the entity could not be read",
    "shape_not_recognized": "no forecast/detailedForecast/watts attribute",
    "malformed": "a row could not be read",
    "adapter_unknown": "the binding names no known forecast adapter",
}


def _add_contract_members(
    binding: dict,
    cfg: dict,
    grid_times: list[datetime],
    _add_member,
) -> None:
    """Each member of the document's solar forecast binding, read through
    the device contract (`device_forecasts.resolve_member`). A configured
    sensor is warned about by name when it drops, as today (#543); Solcast
    or Open-Meteo read across all of its own entities is not."""
    sw = _solver_writer()
    known_solcast = known_solcast_entities(cfg)
    integrations = (known_solcast, known_open_meteo_entities(cfg))
    known = cfg.get("known_sources") or {}
    sources = [
        device_forecasts.whole_integration_source(s, known)
        for s in (binding.get("sources") or [binding["source"]])
    ]
    read = _attributes_reader()
    seen: list = []
    for source in sources:
        if source in seen:  # two bound days of one integration: read it once
            continue
        seen.append(source)
        member = device_forecasts.resolve_member(
            source,
            read,
            grid_times,
            sw.resample_forecast,
            resample_instants=sw.resample_instants,
        )
        ids = list(member.entity_ids)
        if ids and ids not in integrations:
            if member.state == "ok":
                _note_solar_source_recovered(ids[0])
            else:
                reason = member.reason or ""
                _warn_solar_source_dropped_once(
                    ids[0],
                    _DROP_REASON.get(reason, reason),
                    _DROP_DETAIL.get(reason, ""),
                )
        if member.state != "ok":
            continue
        assert (
            member.value is not None
            and member.lower is not None
            and member.upper is not None
        ), "an ok member carries value, lower and upper"
        _add_member(
            (list(member.value), list(member.lower), list(member.upper)),
            any(e in known_solcast for e in ids),
        )


def _attributes_reader():
    """An entity's attributes from Home Assistant, or None when it cannot be
    read (#543's "unavailable"). Each entity is fetched once per solve: a
    member may try several adapters on it."""
    sw = _solver_writer()
    seen: dict[str, dict | None] = {}

    def read(entity_id: str) -> dict | None:
        if entity_id not in seen:
            try:
                seen[entity_id] = sw.ha_get(entity_id)["attributes"]
            except (
                urllib.error.HTTPError,
                urllib.error.URLError,
                json.JSONDecodeError,
            ):
                seen[entity_id] = None
        return seen[entity_id]

    return read


def build_solar_arrays(
    cfg: dict,
    grid_times: list[datetime],
    n_periods: int,
    now: datetime | None = None,
    solcast_band_out: list | None = None,
) -> tuple[list[float], list[float], list[float]]:
    """Fetch, blend, and live-anchor every configured solar source into
    the three `(solar_kw, solar_lower_kw, solar_upper_kw)` arrays the LP
    element construction consumes.

    Solar forecast sources -- REAL raw sensors, read and blended
    directly in Python, no intermediate HA template sensor (2026-08-22,
    direct household ask: "why not input proper raw sensors they
    offer... i would much rather input proper raw sensors they offer
    and blend in solver" -- the earlier "combined" adapter template
    sensor approach genuinely worked but added an extra layer of
    indirection between the real integration and the solve; this
    reads each real integration's own native entities straight from
    the API and reshapes them here instead).

    Real household finding driving this, checked live: with only 2
    sources, BOTH were overpredicting real measured solar by 36-57%
    at the SAME moment [real 4.225kW vs source 1 6.639kW vs source 2
    5.73kW] -- proof two sources sharing the same directional bias
    don't cancel out when averaged, they just average the bias. A
    third, genuinely differently-modeled source (Solcast --
    satellite-imagery-anchored, architecturally distinct from both a
    self-trained ML model and a different NWP provider) gives the
    blend a real chance at partially-uncorrelated error.

    Source 1 (CONF_SOLVER_SOLAR_FORECAST_SENSOR) stays a generic,
    config-flow-pointed entity -- this is what keeps the Solver
    genuinely installable by anyone, not just this household (any
    source with a standard forecast:[{time,value,lower,upper}] shape
    works, including Nimbus's own self-trained model). Open-Meteo and
    Solcast are auto-detected directly by their own well-known real
    entity names (entity_exists() gated, a complete no-op on any
    install without them) -- no separate config field needed for
    these two specific, already-known integrations.

    EACH source is fetched independently and safely -- unlike the 18
    load forecasts (fetch_load_forecast_safe(), where "unavailable"
    safely defaults to 0.0 kW, a genuinely plausible real value for an
    idle circuit), a failed SOLAR source must NEVER be treated as 0kW:
    solar is essentially never legitimately zero during daylight hours,
    and silently blending in a false zero would drag the whole average
    WAY down -- actively corrupting an otherwise-healthy blend rather
    than degrading gracefully. On failure, that source is DROPPED from
    the average entirely; the blend runs across however many sources
    actually returned real data this cycle, never a phantom zero
    standing in for a missing one. (Direct household correction,
    2026-08-22: "make sure if one fails it returns 0 -- being wrapped?"
    -- the WRAPPING/never-crash instinct is right and applied here; the
    specific fallback VALUE had to be "drop", not "0", since 0kW solar
    mid-morning is never a safe assumption the way 0kW on one idle
    circuit out of 18 genuinely can be.)

    EQUAL weight across whichever sources succeed, deliberately --
    ml/blend.py's own weights_from_mae() already supports real
    accuracy-derived weighting, but there is no matured per-source
    accuracy data yet (Solver audit item #9's own capture-and-compare
    mechanism has only a handful of real snapshots so far). Averaging
    a known-bad source against a known-good one would make things
    WORSE -- but with genuinely UNKNOWN relative accuracy (the honest
    state right now), equal weight is the correct, defensible
    default, not a shortcut. Same, uniform treatment for EVERY
    period, including "now" -- no special-cased override anywhere.

    nimbus issue #1784: before blending, the solar "running low" gate
    (solar_running_low.py) is judged, and while it is on every member is
    lowered for the remaining periods of TODAY (Solcast to its p10, others
    to their lower bound or by the measured ratio). `now` is main()'s local
    clock; omitted, grid_times[0] stands in.

    nimbus issue #1807: when `solcast_band_out` is a list, the first Solcast
    member's own (p50, p10, p90) arrays are appended to it as fetched --
    before the running-low gate lowers them -- for solar_quantiles.py's
    fallback band. The return value is unchanged.
    """
    sw = _solver_writer()

    solar_values, solar_lowers, solar_uppers = [], [], []
    # nimbus issue #1784: which members are Solcast's, by position, so the
    # running-low gate can switch those to their p10 below.
    solar_is_solcast: list[bool] = []

    def _add_member(
        result: tuple[list[float], list[float], list[float]] | None,
        is_solcast: bool,
    ) -> None:
        # One blend member: its (value, lower, upper) arrays, and whether
        # it is Solcast's (#1784). A failed fetch (None) adds nothing --
        # see the "DROPPED, never zero-filled" rule in the docstring.
        if result is None:
            return
        v, lo, up = result
        if is_solcast and solcast_band_out is not None and not solcast_band_out:
            solcast_band_out.append(([*v], [*lo], [*up]))
        solar_values.append(np.array(v))
        solar_lowers.append(np.array(lo))
        solar_uppers.append(np.array(up))
        solar_is_solcast.append(is_solcast)

    binding = cfg.get("device_contract_solar_forecast")
    if binding is not None and device_forecasts.readable(binding):
        # DC-006 slice 3 (#1574): the device setup is `active`, so every
        # member is read through the committed document's binding. A member
        # that does not resolve is dropped, never zero-filled (above).
        _add_contract_members(binding, cfg, grid_times, _add_member)
    else:
        _add_legacy_members(cfg, grid_times, n_periods, _add_member)

    _apply_own_solar_forecaster(
        cfg,
        grid_times,
        n_periods,
        solar_values,
        solar_lowers,
        solar_uppers,
        solar_is_solcast,
    )

    _apply_running_low_gate(
        cfg,
        grid_times,
        now if now is not None else grid_times[0],
        solar_values,
        solar_lowers,
        solar_is_solcast,
    )

    if not solar_values:
        # Real bug found live (nimbus repo issue #115, Mark Purcell, a
        # real independent installer's own live health-check,
        # 2026-08-24): this used to `raise RuntimeError`, refusing to
        # solve AT ALL, ~470 times over an 8-hour overnight window on a
        # real install -- every single one of his configured solar
        # sources genuinely producing no data during the exact hours
        # solar is expected to be zero anyway (sunset to sunrise). This
        # is the WRONG failure mode for a condition that recurs every
        # single night on every solar install: the solver going
        # completely blind for hours (no re-optimisation against
        # changing overnight prices, no recovery from an unrelated
        # entity going unavailable until the next daylight cycle) is a
        # much worse outcome than solving with a real, honest 0.0 kW
        # solar placeholder -- exactly matching the flat-0.0-on-failure
        # convention already established for load
        # (read_load_forecast_sensor()'s own error path) and every
        # other genuinely-optional input in this file. A loud WARNING
        # (not a silent fallback) still fires so this is visible in the
        # log, same as the load-forecast equivalent.
        solver_shared._LOGGER.warning(
            "Nimbus Solver: no solar forecast source produced any real "
            "data this cycle (all configured sources unavailable, or none "
            "configured) -- solving with a flat 0.0 kW solar placeholder "
            "instead of refusing to solve. This is expected and harmless "
            "overnight (0.0 kW solar overnight is the correct real value "
            "regardless); if this fires during genuine daylight hours, "
            "check that at least one solver_solar_forecast_sensor_*/"
            "auto-include-known-solar source is configured and reachable."
        )
        solar_values = [np.zeros(n_periods)]
        solar_lowers = [np.zeros(n_periods)]
        solar_uppers = [np.zeros(n_periods)]

    if len(solar_values) == 1:
        solar_kw = [float(v) for v in solar_values[0]]
        # elements.py's own _validate_confidence_band() requires
        # lower_kw <= forecast_kw <= upper_kw exactly -- see the same
        # defensive clamp already applied per-source above.
        solar_lower_kw = [float(v) for v in solar_lowers[0]]
        solar_upper_kw = [float(v) for v in solar_uppers[0]]
    else:
        blended = sw.blend_forecast_array(solar_values)
        # cross_source_spread() widens the confidence band by the real
        # DISAGREEMENT between the sources that actually succeeded this
        # cycle -- sources that agree closely add little; sources that
        # disagree sharply (exactly what was found live) genuinely
        # should make the Solver less confident at that specific
        # period, feeding the already-proven risk_aversion mechanism a
        # real, earned signal instead of just one source's own
        # (possibly overconfident) band.
        spread = sw.cross_source_spread(solar_values)
        solar_kw = [max(0.0, v) for v in blended]
        combined_lower = np.min(np.stack(solar_lowers, axis=0), axis=0)
        combined_upper = np.max(np.stack(solar_uppers, axis=0), axis=0)
        solar_lower_kw = [
            max(0.0, min(combined_lower[i], solar_kw[i]) - spread[i] / 2)
            for i in range(n_periods)
        ]
        solar_upper_kw = [
            max(combined_upper[i], solar_kw[i]) + spread[i] / 2
            for i in range(n_periods)
        ]

    # Real, live anchor for the CURRENT period ONLY (2026-08-22, direct
    # household decision, after Mark Purcell's own question: "Why
    # doesn't NIMBUS use actuals for the current solar interval?").
    # Earlier the SAME day, an equivalent mechanism was explicitly
    # declined ("i do not want tricks") when it looked like it would
    # just make the forecast LOOK more accurate without the underlying
    # model improving. Reconsidered and reversed, deliberately, on a
    # different justification: the current interval is the one period
    # where the real answer is already known via direct measurement,
    # not something that needs predicting at all -- using it isn't a
    # trick, it's just not discarding information already in hand. HAEO
    # does exactly this already (confirmed earlier the same day: this
    # is why its own solar figure looks "spot on" for right now, not
    # because its underlying forecasting is better).
    #
    # CONF_SOLVER_SOLAR_POWER_SENSOR (was hardcoded to this household's
    # own sensor.combined_total_dc_power until the 2026-09-02 audit --
    # the SAME real, physical Sungrow DC-power measurement (W) already
    # wizard-configured for compute_daily_quality_report()'s own oracle
    # scoring; confirmed live 2026-09-02 to already hold the identical
    # entity, so this is a pure hardcode-removal, zero behaviour change
    # for this household). Confirmed live, same day this cross-check was
    # first built: 3.80kW measured vs 5.57kW forecast at the same
    # instant, a real, meaningful divergence this closes. Deliberately
    # scoped to index 0 ONLY -- every other period stays a genuine
    # forecast, nothing propagates beyond "right now". Zero-width
    # confidence band at this point -- a known, measured value has no
    # forecast uncertainty to represent. Any read failure (blank field,
    # missing/unavailable entity, bad value) leaves solar_kw[0] as the
    # forecast value, same graceful-degradation convention as every
    # other optional source in this file.
    # Kept for the curtailment record (solver_inputs/curtailment.py): what
    # the forecast said for now, and the live reading that replaces it.
    NOW_KW["forecast_kw"] = float(solar_kw[0]) if len(solar_kw) else None
    NOW_KW["live_kw"] = None
    solar_power_sensor = cfg.get("solver_solar_power_sensor")
    if solar_power_sensor and sw.entity_exists(solar_power_sensor):
        try:
            # nimbus issue #453 (Mark Purcell): this used to divide by
            # 1000.0 unconditionally, the same undocumented "must be
            # Watts" assumption _kw_scale_factor()'s own docstring
            # already documents as a real, confirmed-live bug elsewhere
            # in this file (compute_daily_quality_report()/compute_
            # efficiency_backtest_report(), 2026-08-28) -- correct for
            # THIS household (sensor.combined_total_dc_power's own
            # unit_of_measurement is genuinely "W", confirmed live), but
            # silently corrupts solar_kw[0] toward ~0 for any other
            # install whose configured sensor already reports kW. Reuses
            # the same helper instead of a second hardcoded assumption
            # of the identical shape -- zero behaviour change for this
            # household (0.001 either way), real fix for a kW-native one.
            live_solar_kw = float(
                sw.ha_get(solar_power_sensor)["state"]
            ) * sw._kw_scale_factor(solar_power_sensor)
            solar_kw[0] = max(0.0, live_solar_kw)
            solar_lower_kw[0] = solar_kw[0]
            solar_upper_kw[0] = solar_kw[0]
            NOW_KW["live_kw"] = float(solar_kw[0])
        except (ValueError, KeyError, TypeError):
            pass

    try:  # a health note: never a reason for the solve to fail
        note_solar_days(grid_times, solar_kw)
    except Exception:  # noqa: BLE001
        solver_shared._LOGGER.debug("solar days not judged", exc_info=True)

    return solar_kw, solar_lower_kw, solar_upper_kw


#: The last solve's solar for the present period, kW: what the forecast said,
#: and the live reading that replaced it (None with no reading).
NOW_KW: dict[str, float | None] = {"forecast_kw": None, "live_kw": None}

# --- a solar forecast that stops short of the plan (#2731) -----------------

#: A full day with less than this share of the plan's best day has no solar
#: forecast: a dull day is a forecast, a day at next to nothing is not.
_SHORT_DAY_SHARE = 0.02
#: The best day must reach this before anything can be told (kWh).
_SOME_SOLAR_KWH = 1.0
#: The days of the last plan that could be judged, ISO dates.
_DAYS_WITHOUT_SOLAR: list[str] = []


def judge_solar_days(
    grid_times: list[datetime], solar_kw: list[float]
) -> list[str] | None:
    """The plan's full days with next to no solar while another day of the plan
    has real solar: a forecast that stops short of the plan. A tester's plan
    (2 Dec 2026) read Solcast's "today" entity alone, and the three days after
    it held 0 kWh. Days are the grid's own (its local dates); a part day (today,
    the last) never counts. None when no day has solar, so nothing can be told
    (at night, with a today-only source)."""
    if len(grid_times) < 2:
        return None
    energy: dict = {}
    hours: dict = {}
    for i, t in enumerate(grid_times):
        nxt = grid_times[i + 1] if i + 1 < len(grid_times) else None
        step = ((nxt - t) if nxt else (t - grid_times[i - 1])).total_seconds() / 3600
        day = t.date()
        energy[day] = energy.get(day, 0.0) + max(0.0, float(solar_kw[i])) * step
        hours[day] = hours.get(day, 0.0) + step
    best = max(energy.values())
    if best < _SOME_SOLAR_KWH:
        return None
    return [
        day.isoformat()
        for day in energy
        if hours[day] >= 23.5 and energy[day] < _SHORT_DAY_SHARE * best
    ]


def note_solar_days(grid_times: list[datetime], solar_kw: list[float]) -> None:
    """Keep this solve's finding for setup health; a solve that cannot tell
    keeps the last one, so its Repair does not come and go overnight."""
    found = judge_solar_days(grid_times, solar_kw)
    if found is not None:
        _DAYS_WITHOUT_SOLAR[:] = found


def days_without_solar() -> list[str]:
    """The days the last judged plan had no solar forecast for (ISO dates)."""
    return list(_DAYS_WITHOUT_SOLAR)


def _apply_running_low_gate(
    cfg: dict,
    grid_times: list[datetime],
    now: datetime,
    solar_values: list,
    solar_lowers: list,
    solar_is_solcast: list[bool],
) -> None:
    """nimbus issue #1784: judge the solar running-low gate and, while it
    is on, lower every blend member for the remaining periods of today --
    in place, before blending, so everything downstream (blend, band, live
    anchor, #1259, #128) sees the lowered forecast:

    - Solcast with p10 -> its own p10 (Mark's path);
    - a member with a genuine lower bound -> that lower bound;
    - a member with none -> option (b), p50 x the measured ratio, clamped
      to [0.3, 1.0] (solar_running_low.ratio_scale()).

    Each member's lower bound is kept <= its new value, so the band stays
    valid. See solar_running_low.py for the reasoning behind each choice.

    Never raises: a failure records an "error" result and leaves every
    array exactly as fetched.
    """
    srl = solar_running_low
    blend_now = (
        sum(float(v[0]) for v in solar_values) / len(solar_values)
        if solar_values and len(solar_values[0])
        else None
    )
    try:
        result, solcast_p10 = srl.evaluate_gate(_solver_writer(), cfg, now, blend_now)
    except Exception as e:  # noqa: BLE001 -- the gate must never break the real solve
        solver_shared._LOGGER.warning("Nimbus #1784: running-low gate failed: %s", e)
        srl.record_result(srl._gate_result("error"))
        return
    if result["active"] and solar_values:
        mask = srl.remaining_today_mask(grid_times, now)
        idx = [i for i, m in enumerate(mask) if m and i < len(solar_values[0])]
        scale = srl.ratio_scale(result["ratio"] if result["ratio"] is not None else 1.0)
        counts = {srl.METHOD_P10: 0, srl.METHOD_LOWER_BOUND: 0, srl.METHOD_RATIO: 0}
        for k, is_solcast in enumerate(solar_is_solcast):
            value, lower = solar_values[k], solar_lowers[k]
            method = srl.member_method(
                is_solcast=is_solcast,
                solcast_p10=solcast_p10,
                value=value,
                lower=lower,
                idx=idx,
            )
            counts[method] += 1
            for i in idx:
                if method == srl.METHOD_RATIO:
                    value[i] = value[i] * scale
                else:
                    value[i] = max(0.0, lower[i])
                lower[i] = min(lower[i], value[i])
        result["periods_lowered"] = len(idx)
        result["members_p10"] = counts[srl.METHOD_P10]
        result["members_lower_bound"] = counts[srl.METHOD_LOWER_BOUND]
        result["members_ratio_scaled"] = counts[srl.METHOD_RATIO]
        if counts[srl.METHOD_RATIO]:
            result["ratio_scale_used"] = round(scale, 4)
    srl.record_result(result)


# nimbus issue #1259, placed here rather than in solver_writer.py. The size
# ratchet correctly objected: at 248 lines this would have pushed the
# god-module's over-60 count 61 -> 62, which is exactly what that gate exists
# to stop, and splitting a coherent 248-line measurement to duck under a
# 60-line threshold would be gaming the metric rather than improving anything.
#
# This module is the right home on its own merits: the function is solar-input
# work that reuses #128's delivery-ratio plumbing (same state file, same
# history reader, same rolling-window prune, same never-raise contract), and
# that plumbing's own callers already live alongside it here.
#
# Moved verbatim: every name that resolved in solver_writer's namespace is
# reached as `sw.<name>`, and stripping those prefixes back off reproduces the
# original bytes exactly. Re-exported from solver_writer so existing call
# sites and any patch.object(solver_writer, ...) resolve the identical object.


def update_solar_nowcast_disagreement(
    cfg: dict,
    now: datetime,
    grid_times: list[datetime],
    solar_kw: list[float],
) -> dict | None:
    """Measure, never correct: how often does solar_kw[1] (the first
    genuine forecast period) disagree sharply with solar_kw[0] (the live-
    measured anchor build_solar_arrays() writes over index 0 only), and
    when it does, WHICH OF THE TWO is closer to what the real PV sensor
    then actually did at index 1's own timestamp?

    ## Why this exists, and why it is not the mechanism #1259 proposed

    nimbus issue #1259 proposed blending the live anchor forward into the
    first 3-6 periods with a decaying weight, to soften the hard cliff
    between index 0 and index 1. That proposal was checked against the
    one real event on record -- the event that motivated it -- before
    being built, and the arithmetic rejected it:

        live anchor @12:30 (solar_kw[0])   1.78 kW
        forecast    @12:35 (solar_kw[1])  15.89 kW
        ACTUAL      @12:35 (live sensor)  17.88 kW

    Today's pure forecast at index 1 was off by 1.98 kW. Every decay
    shape considered would have been off by MORE: linear over 3 periods
    9.04 kW (4.6x worse), linear over 6 periods 13.74 kW (6.9x), an
    exponential half-life of 2 periods 11.96 kW (6.0x), even a gentle
    w=0.25 blend 5.51 kW (2.8x). The reason is structural rather than a
    matter of tuning: the forecast was RIGHT (a real cloud-clearing ramp
    was already underway), so the anchor was the stale number, and
    blending a stale level forward can only drag a correct forecast
    toward it. The live sensor's useful content that minute was its
    DIRECTION (2.65 -> 4.93 -> 17.71 kW over 90 seconds), which a blend
    of levels discards.

    Mark Purcell's own decision on the issue, verbatim: *"don't build
    mechanism 1... Leaving open as a measurement task rather than an
    implementation one, unless a second real event shows a different
    shape."* This function is that measurement task. It exists so the
    question is settled by many events instead of by the one screenshot
    that opened the issue -- and it deliberately publishes the evidence
    for BOTH answers, including the one that would justify building a
    nowcast blend after all.

    ## Mechanism -- the #128 plumbing, one horizon shorter

    Identical "queue a prediction now, grade it once reality catches up"
    shape as update_solar_delivery_ratio() above, sharing the same state
    file, the same history reader, the same rolling-window prune and the
    same never-raise contract. Two deliberate differences:

    - **Horizon.** #128 queues ~60 minutes ahead to test a forecast
      against a genuinely later reality. This queues grid_times[1] --
      the very next period, typically 1-5 minutes -- because index 1 is
      the entire subject.
    - **What is queued.** #128 stores one forecast value. This stores
      BOTH candidates, so resolution grades them against the same
      actual and neither gets a different reference point.

    Only cycles where the two candidates are genuinely far apart are
    queued (SOLAR_NOWCAST_DISAGREEMENT_KW), so the history fetches this
    adds are bounded by how often the phenomenon actually happens rather
    than by the solve cadence. Cycles that were CONSIDERED are counted
    regardless, at zero cost, which is what makes a rate publishable and
    not just a raw event count.

    Both candidates are read off the array this solve is already using,
    so nothing new is fetched to queue an event: build_solar_arrays()
    has already written the live measurement into index 0 by the time
    _publish_side_reports() runs.

    Returns None -- a complete no-op, not even a state-file read -- when
    switch.nimbus_solver_nowcast_measurement_enabled is off (the
    default) or
    solver_solar_power_sensor is unconfigured. Never raises, and never
    touches solar_kw: this cannot change a plan, by construction.

    Prior art (per this repo's own CHECK PRIOR ART directive): EMHASS's
    `src/emhass/pv_bias_calibration.py` is the closest analogue and is a
    DAY-scale bias tracker with explicitly "no side effects" -- same
    measure-don't-correct posture, different timescale, and it has no
    intraday nowcast blend to copy. HAEO has no equivalent of either.
    Nimbus's own closest prior art is the #128 ratio this reuses.
    """
    sw = _solver_writer()
    if not cfg.get("solver_nowcast_measurement_enabled"):
        return None
    solar_sensor = cfg.get("solver_solar_power_sensor")
    if not solar_sensor:
        return None

    state = _load_solar_delivery_state()
    pending = state.get("nowcast_pending", [])
    events = state.get("nowcast_events", [])

    still_pending = []
    for entry in pending:
        try:
            target_time = datetime.fromisoformat(entry["target_time"])
            anchor_kw = float(entry["anchor_kw"])
            forecast_kw = float(entry["forecast_kw"])
        except (KeyError, TypeError, ValueError):
            continue
        if target_time > now:
            still_pending.append(entry)
            continue
        hist = sw.fetch_entity_history_range(
            solar_sensor,
            target_time - timedelta(minutes=10),
            target_time + timedelta(minutes=10),
        )
        if not hist:
            # Genuinely unresolvable (no recorder rows around that
            # instant) -- dropped, never re-queued, same as #128's own
            # unresolvable path. Recording it as a tie would invent a
            # measurement that was never taken.
            continue
        # backfill_first=True for the same reason #128 documents: this is
        # a tight +/-10min window around one instant, so its first sample
        # is genuinely representative, and falling through to 0.0 would
        # fabricate "solar delivered nothing".
        # In kW like the anchor it is graded against: the anchor is the PV
        # sensor's state times _kw_scale_factor() (build_solar_arrays()), so
        # a sensor in W graded raw read errors of thousands of "kW".
        actual_kw = sw.resample_history_nearest(
            hist, [target_time], backfill_first=True
        )[0] * sw._kw_scale_factor(solar_sensor)
        events.append(
            {
                "time": now.isoformat(),
                "target_time": entry["target_time"],
                "anchor_kw": round(anchor_kw, 3),
                "forecast_kw": round(forecast_kw, 3),
                "actual_kw": round(float(actual_kw), 3),
                "anchor_abs_error_kw": round(abs(anchor_kw - actual_kw), 3),
                "forecast_abs_error_kw": round(abs(forecast_kw - actual_kw), 3),
            }
        )

    cutoff = now - timedelta(hours=SOLAR_NOWCAST_ROLLING_WINDOW_HOURS)

    def _in_window(stamp: object) -> bool:
        # Parses ONCE and binds the result, rather than calling
        # _safe_fromisoformat() twice per element the way the #128 ratio
        # filter above does -- same behaviour, but the None case is
        # narrowed for a reader (and for mypy) instead of being
        # re-derived in the comparison.
        if not isinstance(stamp, str):
            return False
        parsed = sw._safe_fromisoformat(stamp)
        return parsed is not None and parsed >= cutoff

    events = [e for e in events if _in_window(e.get("time"))]
    considered = [t for t in state.get("nowcast_considered", []) if _in_window(t)]
    # Observation timestamps of the cycles that DID disagree, kept
    # separately from `events` on purpose: an event's own "time" is when
    # it was RESOLVED, and a rate whose numerator and denominator are
    # stamped at different moments is not a rate. These two lists are
    # both stamped at observation time, so their ratio is exact.
    disagreements = [t for t in state.get("nowcast_disagreements", []) if _in_window(t)]

    disagreement_kw = None
    if len(grid_times) >= 2 and len(solar_kw) >= 2:
        anchor_now = float(solar_kw[0])
        forecast_next = float(solar_kw[1])
        # Same dawn/dusk noise floor as #128's own SOLAR_DELIVERY_MIN_
        # FORECAST_KW, reused rather than re-invented: a 0.3 vs 0.1 kW
        # "disagreement" at first light is real arithmetic about nothing.
        if max(anchor_now, forecast_next) >= SOLAR_DELIVERY_MIN_FORECAST_KW:
            considered.append(now.isoformat())
            disagreement_kw = abs(forecast_next - anchor_now)
            if disagreement_kw >= SOLAR_NOWCAST_DISAGREEMENT_KW:
                disagreements.append(now.isoformat())
                still_pending.append(
                    {
                        "target_time": grid_times[1].isoformat(),
                        "anchor_kw": anchor_now,
                        "forecast_kw": forecast_next,
                    }
                )

    state["nowcast_pending"] = still_pending
    state["nowcast_events"] = events
    state["nowcast_considered"] = considered
    state["nowcast_disagreements"] = disagreements
    _save_solar_delivery_state(state)

    # .get() with a default rather than [] indexing, so a hand-edited or
    # half-written state file degrades to "this event says nothing"
    # instead of raising -- this function's docstring promises it never
    # raises, and a KeyError here would cost the caller the whole
    # measurement over a single malformed row.
    def _err(event: dict, key: str) -> float:
        try:
            return float(event.get(key, 0.0))
        except (TypeError, ValueError):
            return 0.0

    resolved = len(events)
    forecast_closer = sum(
        1
        for e in events
        if _err(e, "forecast_abs_error_kw") < _err(e, "anchor_abs_error_kw")
    )
    anchor_closer = sum(
        1
        for e in events
        if _err(e, "anchor_abs_error_kw") < _err(e, "forecast_abs_error_kw")
    )
    return {
        "window_hours": SOLAR_NOWCAST_ROLLING_WINDOW_HOURS,
        "disagreement_threshold_kw": SOLAR_NOWCAST_DISAGREEMENT_KW,
        # This cycle's own reading, so a household can see the mechanism
        # working without waiting for a resolution. None whenever both
        # candidates sat under the dawn/dusk floor.
        "disagreement_now_kw": (
            round(disagreement_kw, 3) if disagreement_kw is not None else None
        ),
        "considered_count": len(considered),
        "disagreement_count": len(disagreements),
        "queued_count": len(still_pending),
        "resolved_count": resolved,
        # How often index 1 disagrees sharply with index 0 at all -- the
        # first half of the open question. Counted over cycles that
        # cleared the dawn/dusk floor, so it is a rate over real
        # daylight cycles rather than over the whole 24 h.
        "disagreement_rate": (
            round(len(disagreements) / len(considered), 4) if considered else None
        ),
        # The second half, and the decisive one: of the disagreements
        # graded against reality, how often was the PURE FORECAST closer
        # than the live anchor? A value near 1.0 says today's hard cliff
        # is right and #1259's mechanism 1 stays unbuilt. A value near
        # 0.0 is the "second real event shows a different shape" Mark's
        # own decision left the door open for.
        "forecast_closer_count": forecast_closer,
        "anchor_closer_count": anchor_closer,
        "forecast_closer_fraction": (
            round(forecast_closer / resolved, 4) if resolved else None
        ),
        "mean_forecast_abs_error_kw": (
            round(sum(_err(e, "forecast_abs_error_kw") for e in events) / resolved, 3)
            if resolved
            else None
        ),
        "mean_anchor_abs_error_kw": (
            round(sum(_err(e, "anchor_abs_error_kw") for e in events) / resolved, 3)
            if resolved
            else None
        ),
    }


# --- moved from solver_writer.py (#2289 item 6, step 1) ---------------------


# nimbus #1994: Solcast's and Open-Meteo Solar Forecast's own entities, as
# the entity registry finds them (integration + unique_id), published by
# sensor.nimbus_solver_config as `known_sources` (known_sources.py). Never an
# entity_id literal: a renamed or localised entity is still found. One
# accessor each, so the auto-include fetch, the #546 dedup and the #1784
# running-low gate can never read two different lists.
def known_solcast_entities(cfg: dict) -> list[str]:
    """Solcast's forecast entities for today .. day 7, today first (#2560)."""
    known = (cfg or {}).get("known_sources") or {}
    return [e for e in (known.get("solcast") or []) if isinstance(e, str)]


def known_open_meteo_entities(cfg: dict) -> list[str]:
    """Open-Meteo Solar Forecast's today .. d7 production entities."""
    known = (cfg or {}).get("known_sources") or {}
    return [e for e in (known.get("open_meteo") or []) if isinstance(e, str)]


def _is_known_solar_integration_entity(entity_id: str, cfg: dict) -> bool:
    """True when `entity_id` is one of Open-Meteo Solar Forecast's or
    Solcast's own native entities -- i.e. one the auto-include path
    (fetch_open_meteo_solar_raw()/fetch_solcast_solar_raw()) already
    reads together with the REST of that integration's own entities.

    nimbus issue #546 (Mark Purcell, real regression, same day #542
    shipped): #542's own first fix taught a *configured*
    solver_solar_forecast_sensor_1/2/3 to read Solcast's/Open-Meteo's
    real shapes -- but its own dedup (an entity-level skip_entities set
    threaded into the auto-include fetchers) turned one coverage gap
    into three. Solcast's native detailedForecast entity only ever
    covers ONE day (today, or tomorrow) -- skipping just the ONE
    entity that's also configured left the auto-include fetch reading
    only the OTHER day, and resample_forecast() holds the nearest real
    point for every grid time outside a series' own native coverage
    (its own first point for times before it, its own last point for
    times after) -- so BOTH the standalone configured member (covering
    only its one native day) and the now-fragmented auto-include member
    (covering only the OTHER day) held a near-zero value (a series'
    own dawn/dusk edge point) across most of the 96h grid, and the
    unweighted blend mean dragged every day's own solar down by a
    third on Mark's real 8 Sep plan (252.8 kWh -> 172.4 kWh, same real
    forecasts). The real fix is dedup at the INTEGRATION level, not the
    entity level: when a configured source is one of a KNOWN
    integration's own entities and that integration's auto-include
    path is going to run anyway, skip the configured source as a
    standalone member entirely -- the auto-include fetch already reads
    ALL of that integration's own entities together (Solcast's real
    2-day coverage, Open-Meteo's real 8-day coverage), so it's the
    sole, correctly-covered representative for that integration,
    exactly restoring the same two-member blend structure v0.94.168
    already had (Solcast 2-day + Open-Meteo 8-day), just with Solcast's
    own shape now correctly read instead of silently dropped.
    """
    return entity_id in known_open_meteo_entities(
        cfg
    ) or entity_id in known_solcast_entities(cfg)


# A solar source dropped from the blend is warned about once per
# (entity_id, reason), not every solve (nimbus #543), and its recovery is
# logged once at INFO: entries clear when that entity next succeeds.
_SOLAR_SOURCE_WARNED: set[tuple[str, str]] = set()


def _warn_solar_source_dropped_once(entity_id: str, reason: str, detail: str) -> None:
    key = (entity_id, reason)
    if key in _SOLAR_SOURCE_WARNED:
        solver_shared._LOGGER.debug(
            "Nimbus: solar source %s still %s (%s) -- dropped from this "
            "solve's blend (logged once per condition, not every solve)",
            entity_id,
            reason,
            detail,
        )
        return
    _SOLAR_SOURCE_WARNED.add(key)
    solver_shared._LOGGER.warning(
        "Nimbus: solar source %s %s (%s) -- dropped from this solve's "
        "blend (logged once per condition, not every solve)",
        entity_id,
        reason,
        detail,
    )


def _note_solar_source_recovered(entity_id: str) -> None:
    had_any = any(eid == entity_id for eid, _reason in _SOLAR_SOURCE_WARNED)
    if not had_any:
        return
    _SOLAR_SOURCE_WARNED.difference_update(
        {key for key in _SOLAR_SOURCE_WARNED if key[0] == entity_id}
    )
    solver_shared._LOGGER.info(
        "Nimbus: solar source %s is contributing to the blend again "
        "(previously dropped)",
        entity_id,
    )


# How the #128 ratio and the #1259 nowcast check read their state file:
# Mark's own spec, verbatim -- avoids near-zero-solar noise (a forecast
# of 0.3kW vs an actual of 0.1kW is a real 3x "miss" that means nothing
# at dawn/dusk).
SOLAR_DELIVERY_MIN_FORECAST_KW = 5.0
# How far ahead each solve's own forecast[] value is queued for later
# resolution against reality -- long enough that solar genuinely could
# have moved (cloud cover, curtailment), short enough that the forecast
# being tested is still today's, not a much-later horizon point.
SOLAR_DELIVERY_LOOKAHEAD_MINUTES = 60
SOLAR_DELIVERY_ROLLING_WINDOW_HOURS = 6.0
# Mark's own suggested reading: "if this ratio persistently sits below
# (e.g.) 0.80 during high-PV hours, that's implicit AC-side clipping."
SOLAR_DELIVERY_UNDERPERFORMING_THRESHOLD = 0.80

# nimbus issue #1259. How far apart solar_kw[0] (the live-measured
# anchor) and solar_kw[1] (the first genuine forecast period) have to sit
# before this cycle counts as a real DISAGREEMENT worth grading against
# reality. 3.0 kW is derived from the one event on record, not picked: it
# stepped 1.78 -> 15.89 kW, so any threshold below ~14 kW captures it,
# and the reason to sit well below that is to capture the ORDINARY cases
# too -- the open question is how often a sharp disagreement happens at
# all, which a threshold tuned to the single known event could never
# answer. Above the measurement noise of a real PV sensor, below any
# step a household would notice on a chart.
SOLAR_NOWCAST_DISAGREEMENT_KW = 3.0
# Rolling window the published counts cover. Wider than the delivery
# ratio's own 6 h because these events are RARE by construction (only
# disagreements above the threshold are recorded), so a 6 h window would
# usually publish zero and answer nothing. A full day also spans both a
# morning and an afternoon cloud regime.
SOLAR_NOWCAST_ROLLING_WINDOW_HOURS = 24.0


def _load_solar_delivery_state() -> dict:
    # nimbus issue #1259: two independent measurements now share this one
    # state file (the #128 delivery ratio and the index-0-vs-index-1
    # nowcast disagreement check). The nowcast keys are defaulted rather
    # than required, so a state file written by any earlier version loads
    # cleanly and simply starts with an empty nowcast buffer -- and both
    # writers preserve keys they do not own (see each function's own save
    # call), so neither can silently wipe the other's buffer.
    state: dict = {
        "pending": [],
        "ratios": [],
        "nowcast_pending": [],
        "nowcast_events": [],
        "nowcast_considered": [],
        "nowcast_disagreements": [],
    }
    try:
        with open(_solver_writer().SOLAR_DELIVERY_RATIO_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "pending" in data and "ratios" in data:
            state.update(data)
            return state
    except (OSError, ValueError):
        pass
    return state


def _save_solar_delivery_state(state: dict) -> None:
    try:
        with open(
            _solver_writer().SOLAR_DELIVERY_RATIO_PATH, "w", encoding="utf-8"
        ) as f:
            json.dump(state, f)
    except OSError:
        pass


# A ratio above this is a unit mix-up, not a plant (12 Oct 2026).
SOLAR_DELIVERY_MAX_PLAUSIBLE_RATIO = 20.0


def update_solar_delivery_ratio(
    cfg: dict,
    now: datetime,
    grid_times: list[datetime],
    solar_kw: list[float],
) -> dict | None:
    """Real forecast-vs-actual solar tracking (nimbus issue #128): each
    call queues one NEW prediction (~SOLAR_DELIVERY_LOOKAHEAD_MINUTES
    ahead, from THIS solve's own forecast -- the exact value the LP is
    using right now, before any live-measurement override touches only
    index 0), and resolves any previously-queued predictions whose
    target time has now arrived by fetching the real measured reading at
    that moment. Same "record a prediction now, grade it once reality
    catches up" shape already proven in coordinator.py's own
    `_last_step_prediction` residual tracking -- this is the Solver's
    own equivalent, since solver_writer.py has no persistent Python
    object across solves to hold that state in memory (a fresh process
    on the standalone-script path; a stateless helper function on the
    native path) -- hence the small on-disk JSON buffer, same pattern as
    PLAN_STATE_PATH.

    Returns None (a complete no-op) if solver_solar_power_sensor isn't
    configured. Never raises -- every failure mode (missing history,
    corrupt state file, disk write failure) degrades to "this cycle
    contributes nothing new," never crashes the real solve.
    """
    solar_sensor = cfg.get("solver_solar_power_sensor")
    if not solar_sensor:
        return None

    state = _load_solar_delivery_state()
    pending = state.get("pending", [])
    # Household, 12 Oct 2026: the measured reading is in the sensor's own
    # unit (the reference household's is W) and the forecast is kW, so the
    # ratio read 1121 instead of ~1.12 and "underperforming" could never
    # fire. Measured readings are now converted to kW, and ratios a W/kW
    # mix-up left in the rolling window (no real plant delivers 20x its
    # forecast) are dropped.
    kw_scale = solver_shared._kw_scale_factor(solar_sensor)
    ratios = [
        r
        for r in state.get("ratios", [])
        if isinstance(r, dict)
        and isinstance(r.get("ratio"), (int, float))
        and 0.0 <= float(r["ratio"]) <= SOLAR_DELIVERY_MAX_PLAUSIBLE_RATIO
    ]

    still_pending = []
    for entry in pending:
        try:
            target_time = datetime.fromisoformat(entry["target_time"])
            forecast_kw = float(entry["forecast_kw"])
        except (KeyError, TypeError, ValueError):
            continue
        if target_time > now:
            still_pending.append(entry)
            continue
        if forecast_kw >= SOLAR_DELIVERY_MIN_FORECAST_KW:
            hist = solver_shared.fetch_entity_history_range(
                solar_sensor,
                target_time - timedelta(minutes=10),
                target_time + timedelta(minutes=10),
            )
            if hist:
                # nimbus issue #843: deliberately keeps the pre-#843
                # backfill here. `hist` is a tight +/-10min window
                # fetched around this exact instant, so its first sample
                # is genuinely representative; falling through to 0.0
                # would record a misleading "solar delivered nothing"
                # ratio whenever the only rows land just after the mark.
                actual_kw = (
                    solver_shared.resample_history_nearest(
                        hist, [target_time], backfill_first=True
                    )[0]
                    * kw_scale
                )
                ratios.append(
                    {"time": now.isoformat(), "ratio": actual_kw / forecast_kw}
                )
        # Resolved (or genuinely unresolvable -- no history, or the
        # forecast was too small to be meaningful) either way -- never
        # re-queued.

    cutoff = now - timedelta(hours=SOLAR_DELIVERY_ROLLING_WINDOW_HOURS)
    ratios = [
        r
        for r in ratios
        if "time" in r
        and _solver_writer()._safe_fromisoformat(r["time"]) is not None
        and _solver_writer()._safe_fromisoformat(r["time"]) >= cutoff
    ]

    if grid_times:
        target = now + timedelta(minutes=SOLAR_DELIVERY_LOOKAHEAD_MINUTES)
        closest_idx = min(
            range(len(grid_times)),
            key=lambda i: abs((grid_times[i] - target).total_seconds()),
        )
        still_pending.append(
            {
                "target_time": grid_times[closest_idx].isoformat(),
                "forecast_kw": float(solar_kw[closest_idx]),
            }
        )

    # nimbus issue #1259: write back the state dict this function LOADED,
    # with only the two keys it owns replaced -- not a freshly-built
    # two-key dict, which would silently drop the nowcast buffer the
    # sibling measurement keeps in this same file.
    state["pending"] = still_pending
    state["ratios"] = ratios
    _save_solar_delivery_state(state)

    if not ratios:
        return {
            "solar_delivery_ratio": None,
            "solar_delivery_sample_count": 0,
            "solar_delivery_underperforming": False,
        }
    avg_ratio = sum(r["ratio"] for r in ratios) / len(ratios)
    return {
        "solar_delivery_ratio": round(avg_ratio, 3),
        "solar_delivery_sample_count": len(ratios),
        "solar_delivery_underperforming": avg_ratio
        < SOLAR_DELIVERY_UNDERPERFORMING_THRESHOLD,
    }
