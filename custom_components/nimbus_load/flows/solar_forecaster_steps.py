"""Configure -> Solar forecaster: switch Nimbus's own solar forecaster on, choose what the plan does
with it, and find the panels (PV Strings) it learns and forecasts.

A mixin for the hub's options flow (like DeviceSetupSteps): two steps.

- `solar_forecaster`: on/off, how the Solver uses it (forecast only / blend / replace), days of
  weather history to start from; the PV Strings it will use are listed, with their tilt and
  direction or "learned".
- `solar_forecaster_find`: per-string, per-MPPT and site-total power sensors from every
  inverter integration on this Home Assistant (template copies only when nothing else), pre-ticked
  so that no panels count twice (#2678); the ticked ones become PV Strings, and one that reads the
  same panels as an existing PV String through a weaker source replaces it. Nothing is created
  or removed without the household's tick.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..const import (
    CONF_PV_STRING_AZIMUTH,
    CONF_PV_STRING_ENTITY,
    CONF_PV_STRING_LABEL,
    CONF_PV_STRING_TILT,
    CONF_SOLAR_FORECASTER_ENABLED,
    CONF_SOLAR_FORECASTER_ENERGY_SOURCE,
    CONF_SOLAR_FORECASTER_HISTORY_DAYS,
    CONF_SOLAR_FORECASTER_USE,
    DEFAULT_SOLAR_FORECASTER_ENABLED,
    DEFAULT_SOLAR_FORECASTER_HISTORY_DAYS,
    DEFAULT_SOLAR_FORECASTER_USE,
    SOLAR_FORECASTER_ENERGY_NONE,
    SOLAR_FORECASTER_USES,
    SUBENTRY_TYPE_PV_STRING,
)

# Names that mark a per-array power sensor, and names that mark everything else that is in kW.
_LOGGER = logging.getLogger(__name__)

_ARRAY_WORDS = re.compile(
    r"mppt|string|(?<![a-z])pv\d*(?![a-z])|solar|array|panel|dc_power|dc power",
    re.IGNORECASE,
)
_NOT_ARRAY = re.compile(
    r"forecast|nimbus|battery|grid|load|house|export|import|consumption|temp|voltage|current|energy|daily|"
    r"total|limit|setpoint|reactive|apparent|meter|backup|charger|ev_|rated|nominal|max|min",
    re.IGNORECASE,
)


#: Helpers that turn another sensor into energy for the Energy dashboard (a Riemann sum, a
#: utility meter, a template): the solar source's integration is that of the sensor they read.
_ENERGY_HELPERS = frozenset({"integration", "utility_meter", "template", "statistics"})


_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")

#: How many hops a solar source is followed through helpers and other integrations.
_MAX_HOPS = 4


def _entity_refs(hass, reg, eid: str) -> list[str]:
    """The entities `eid` is made from, as far as Home Assistant says: an entity id in its
    config entry (a Riemann sum's `source`, a flow splitter's `generation_entity`), its
    `source_entity` / `source` attribute, or the state of another entity of the same config
    entry that names one (#2712). Only entities that exist."""
    found: list[str] = []

    def add(v) -> None:
        if isinstance(v, str):
            if (
                v != eid
                and _ENTITY_ID.match(v)
                and (hass.states.get(v) is not None or reg.async_get(v) is not None)
            ):
                found.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                add(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                add(x)

    st = hass.states.get(eid)
    if st is not None:
        for key in ("source_entity", "source", "entity_id"):
            add(st.attributes.get(key))
    entry = reg.async_get(eid)
    if entry is not None and entry.config_entry_id:
        cfg = hass.config_entries.async_get_entry(entry.config_entry_id)
        if cfg is not None:
            add(dict(cfg.options))
            add(dict(cfg.data))
        if entry.platform not in _ENERGY_HELPERS:
            for other in er.async_entries_for_config_entry(reg, entry.config_entry_id):
                if other.entity_id == eid:
                    continue
                ost = hass.states.get(other.entity_id)
                if ost is not None:
                    add(ost.state)
    return list(dict.fromkeys(found))


async def solar_platforms(hass) -> set[str]:
    """The integrations that are the site's solar inverters, as the user declared them: the
    Energy dashboard's solar production sources (#2678, Mark Purcell: only real solar
    inverters are primary PV sources). A source is followed through whatever it is made from
    (#2712): a helper (a Riemann sum of the inverter's power), or another integration between
    the inverter and the dashboard (a flow splitter) whose config or own entities name the
    sensor it reads. Every integration along the way that has per-array power sensors counts.
    Empty when there is no Energy dashboard, no solar source in it, or none of its sources
    leads to a per-array sensor; then nothing is filtered."""
    from ..device_resolver import parse_energy_sources

    try:
        from homeassistant.components.energy.data import async_get_manager

        prefs = (await async_get_manager(hass)).data
    except Exception as err:  # noqa: BLE001 -- no Energy dashboard: nothing to filter by
        _LOGGER.debug("Find my panels: no Energy dashboard (%s)", err)
        return set()
    reg = er.async_get(hass)
    arrays = set(_array_families(hass)) - {"template"}
    out: set[str] = set()
    for src in parse_energy_sources(prefs):
        if src.kind != "solar":
            continue
        seen: set[str] = set()
        todo = [(eid, 0) for eid in (*src.energy_from, *src.rate)]
        while todo:
            eid, hops = todo.pop(0)
            if eid in seen:
                continue
            seen.add(eid)
            entry = reg.async_get(eid)
            if entry is not None and entry.platform in arrays:
                out.add(entry.platform)
                continue
            if hops < _MAX_HOPS:
                todo.extend((r, hops + 1) for r in _entity_refs(hass, reg, eid))
    return out


async def panel_candidates(
    hass, taken: set[str], notes: list[str] | None = None
) -> tuple[list[dict[str, str]], set[str]]:
    """What Find my panels offers, and the solar inverter integrations it was limited to.
    When the Energy dashboard's solar sources lead to integrations that offer nothing (every
    array already a PV String, say), nothing is filtered rather than nothing offered (#2712)."""
    solar = await solar_platforms(hass)
    found = find_array_sensors(hass, taken, solar)
    if solar and not found:
        if notes is not None:
            notes.append(
                " Your Energy dashboard's solar sources lead to "
                + ", ".join(sorted(solar))
                + " with no sensor left to offer, so every integration's are offered."
            )
        solar = set()
        found = find_array_sensors(hass, taken, None)
    return found, solar


def find_array_sensors(
    hass, taken: set[str], solar: set[str] | None = None
) -> list[dict[str, str]]:
    """Per-array power sensors from every integration that has them (#2678: a site with two
    inverter brands needs both). Within one integration, per-MPPT sensors are offered if it has
    any, else per-string, else all its candidates. Template copies are offered only when no
    device integration has a candidate. The integration with the most per-MPPT, then per-string,
    then candidates comes first, so a later copy of the same panels is the one left unticked.
    `taken` = entities already PV Strings. `solar` = the site's solar inverter integrations
    (`solar_platforms`): when given, only their sensors are offered."""
    fam = {
        p: ids for p, ids in _array_families(hass).items() if not solar or p in solar
    }
    if len(fam) > 1:
        fam.pop("template", None)
    return _order(hass, fam, taken)


def _array_families(hass) -> dict[str, list[str]]:
    """Every per-array power sensor on this Home Assistant, by integration (a sensor with no
    integration counts as `template`)."""
    reg = er.async_get(hass)
    fam: dict[str, list[str]] = {}
    for st in hass.states.async_all("sensor"):
        a = st.attributes
        if not (
            a.get("device_class") == "power"
            or a.get("unit_of_measurement") in ("W", "kW", "MW")
        ):
            continue
        name = f"{st.entity_id} {a.get('friendly_name', '')}"
        if not _ARRAY_WORDS.search(name) or _NOT_ARRAY.search(name):
            continue
        entry = reg.async_get(st.entity_id)
        if entry is not None and (entry.disabled_by or not _loaded(hass, entry)):
            continue  # a retired or switched-off integration's leftovers (#2712)
        fam.setdefault(entry.platform if entry else "template", []).append(st.entity_id)
    return fam


def _loaded(hass, entry) -> bool:
    """Whether the config entry behind a registry entry is set up (no config entry: yes)."""
    from homeassistant.config_entries import ConfigEntryState

    if not entry.config_entry_id:
        return True
    cfg = hass.config_entries.async_get_entry(entry.config_entry_id)
    return cfg is not None and cfg.state is ConfigEntryState.LOADED


#: Per-array sensors by what they report: an MPPT, a string, a numbered PV input, or a DC
#: power (an inverter's whole DC side). Anything else is a total or an AC reading.
_PER_ARRAY = (
    re.compile(r"mppt", re.IGNORECASE),
    re.compile(r"string", re.IGNORECASE),
    re.compile(r"(?<![a-z])pv\d+(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z])dc(?![a-z])", re.IGNORECASE),
)


def _per_array(ids: list[str]) -> list[str]:
    """An integration's sensors that each read one array: its per-MPPT ones if it has any,
    else per-string, else numbered PV inputs, else DC power (an inverter's DC side ahead of
    its AC side, which reads the same panels again); [] when it has only totals."""
    for rx in _PER_ARRAY:
        hit = [i for i in ids if rx.search(i)]
        if hit:
            return hit
    return []


_DC = re.compile(r"(?<![a-z])dc(?![a-z])", re.IGNORECASE)
_AC = re.compile(r"(?<![a-z])ac(?![a-z])", re.IGNORECASE)


def _dc_over_ac(ids: list[str]) -> list[str]:
    """An integration's candidates without its AC power readings when it also has DC ones:
    an inverter's AC side reads the same panels as its DC side, so offering both counts them
    twice (#2715: two SolarEdge inverters came out as four arrays). DC is kept because PV
    Strings train the solar forecaster on the panels' own output: AC is lower by the
    inverter's conversion loss (load-dependent, 1.5 % on the reporter's SolarEdges) and by
    any export curtailment, which bites when it is sunniest, so AC would teach the
    forecaster the inverter's limits, not the panels (Mark Purcell, #2716 review). The
    Solver's own live solar input, a separate setting, stays AC: what reaches the
    switchboard."""
    if any(_DC.search(i) for i in ids):
        return [i for i in ids if not _AC.search(i)]
    return ids


def inverters_found(
    hass, traced: set[str] | frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """The solar inverters on this Home Assistant, by what each integration reports (#2712,
    Mark Purcell: "you have these solar inverters installed, use them?"), never a list of
    brands: an integration with per-array sensors (per MPPT, per string, numbered PV inputs or
    DC power). One with only a single "solar power" reading (`total`) is listed only when the
    Energy dashboard's solar production leads to it (`traced`), or when no integration has
    per-array sensors at all (a basic inverter that reports one figure); otherwise it is
    another integration's derived figure and left out (Mark Purcell, #2716 review: rank by
    structure, never block by name). Only loaded, enabled integrations. Each: platform,
    title, kind, arrays."""
    out = []
    totals = []
    for platform, ids in _array_families(hass).items():
        if platform == "template":
            continue
        per = _per_array(ids)
        item = {
            "platform": platform,
            "title": _platform_title(hass, platform),
            "kind": "inverter" if per else "total",
            "arrays": len(per) if per else len(ids),
        }
        (out if per else totals).append(item)
    # a single-reading integration: only when it is what the Energy dashboard leads to, or
    # when nothing better structured exists
    out += [t for t in totals if t["platform"] in traced or not out]
    out.sort(key=lambda i: (i["kind"] != "inverter", -i["arrays"], i["platform"]))
    return out


def _platform_title(hass, platform: str) -> str:
    """The name the household sees for an integration: its loaded config entry's title."""
    for cfg in hass.config_entries.async_entries(platform):
        if cfg.title:
            return cfg.title
    return platform


def _order(hass, fam: dict[str, list[str]], taken: set[str]) -> list[dict[str, str]]:
    def score(item):
        platform, ids = item
        return (
            sum("mppt" in i for i in ids),
            sum("string" in i for i in ids),
            len(ids),
            platform,
        )

    out = []
    for platform, ids in sorted(fam.items(), key=score, reverse=True):
        per = (
            [i for i in ids if "mppt" in i]
            or [i for i in ids if "string" in i]
            or _dc_over_ac(ids)
        )
        for eid in sorted(per):
            if eid in taken:
                continue
            st = hass.states.get(eid)
            out.append(
                {
                    "value": eid,
                    "label": f"{st.attributes.get('friendly_name', eid)} ({eid}, {platform})",
                    "platform": platform,
                }
            )
    return out


#: An array input counts as producing when its hourly mean reached this (kW) in the lookback.
PRODUCING_KW = 0.05
PRODUCING_LOOKBACK_DAYS = 14


#: Below this sun height (degrees) a reading of 0 kW says nothing about the panels.
PRODUCING_SUN_MIN_DEG = 10.0


def sun_elevation(hass) -> float:
    """The sun's height above the horizon at the home location now, in degrees."""
    import time

    from ..solar_forecaster import physics as ph

    zen, _ = ph.sun_position(
        [time.time()], float(hass.config.latitude), float(hass.config.longitude)
    )
    return 90.0 - float(zen[0])


async def producing(hass, ids: list[str]) -> set[str]:
    """The inputs that actually made power: an hourly mean of at least PRODUCING_KW in the last
    PRODUCING_LOOKBACK_DAYS of long-term statistics; without statistics, the reading now, but only
    while the sun is up (at night on a brand-new install every input reads 0, so each is given the
    benefit of the doubt). An MPPT input with no panels on it never gets there, so Find my panels
    leaves it unticked."""
    import datetime as dt

    from homeassistant.util import dt as dt_util

    from ..power_units import is_power_unit, power_to_kw

    def kw(eid: str, v: float) -> float:
        st = hass.states.get(eid)
        unit = st.attributes.get("unit_of_measurement") if st else None
        return power_to_kw(v, unit) if unit and is_power_unit(unit) else v

    peak: dict[str, float] = {}
    try:  # recorder imports here: the options flow stays importable without the recorder
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        end = dt_util.utcnow()
        start = end - dt.timedelta(days=PRODUCING_LOOKBACK_DAYS)
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, start, end, set(ids), "hour", None, {"mean"}
        )
        for eid, rs in rows.items():
            vals = [r.get("mean") for r in rs if r.get("mean") is not None]
            if vals:
                peak[eid] = kw(eid, max(vals))
    except Exception as err:  # noqa: BLE001 -- no recorder or no statistics: the reading now
        _LOGGER.debug("Find my panels: no statistics (%s); using the readings now", err)
    out = set()
    dark = None  # worked out only if an input has no statistics
    for eid in ids:
        if eid in peak:
            if peak[eid] >= PRODUCING_KW:
                out.add(eid)
            continue
        if dark is None:
            dark = sun_elevation(hass) < PRODUCING_SUN_MIN_DEG
        if dark:  # no history and no sun: cannot tell, so ticked
            out.add(eid)
            continue
        st = hass.states.get(eid)
        try:
            if st and kw(eid, float(st.state)) >= PRODUCING_KW:
                out.add(eid)
        except (TypeError, ValueError):
            pass
    return out


#: Two power sensors read the same panels (a device's sensor and another integration's copy of
#: it) when their hourly means are the same number, hour by hour: the difference between them,
#: summed over the daylight hours and divided by what they read, is at most COPY_RESIDUAL.
#: Only hours where either reads above COPY_PEAK_SHARE of the pair's largest hourly mean are
#: compared (in low light one sensor often reads 0 a while before the other), and there
#: must be at least DUPLICATE_MIN_HOURS of them.
#:
#: Measured on a test install with two integrations reading the same inverter, over every
#: 3- to 10-day window of 10 recorded days: each true copy differs by 0.1-0.5%, while two
#: different strings on the same roof differ by 1.3-3.2% -- although those two strings track
#: each other at a correlation of 0.998 and a size ratio of about 0.99, which is why neither
#: correlation nor size can tell a copy from a similar array (#2678).
COPY_RESIDUAL = 0.01
COPY_PEAK_SHARE = 0.2
DUPLICATE_MIN_HOURS = 24
#: A copy must also be the only good fit: every other candidate (that is not itself a copy of
#: the best one) must differ by at least COPY_MARGIN times as much as the best, and by more
#: than COPY_RESIDUAL. Otherwise it cannot be told which panels the sensor reads, and it is
#: not called a copy. Measured: the best fit 0.5% at most, the next 1.3% at the least.
COPY_MARGIN = 2.0


def copy_residual(a: dict[float, float], b: dict[float, float]) -> float | None:
    """How far apart two sensors' hourly means {hour start: kW} are, as a share of what they
    read, over the daylight hours both report; None when there is too little to judge (too
    few hours, or a reading that hardly moves)."""
    import numpy as np

    hours = sorted(set(a) & set(b))
    if not hours:
        return None
    x = np.array([a[h] for h in hours], dtype=float)
    y = np.array([b[h] for h in hours], dtype=float)
    top = np.maximum(x, y)
    peak = float(top.max())
    day = top > max(COPY_PEAK_SHARE * peak, PRODUCING_KW)
    if day.sum() < DUPLICATE_MIN_HOURS:
        return None
    if min(np.ptp(x[day]), np.ptp(y[day])) <= COPY_PEAK_SHARE * peak:
        return None  # a reading that hardly moves (a stuck value) proves nothing
    return float(np.abs(x - y)[day].sum() / top[day].sum())


def panels_match(a: dict[float, float], b: dict[float, float]) -> float | None:
    """The difference between two sensors' hourly means (`copy_residual`) when they read the
    same panels; None when they do not, or it cannot be judged. 0.0 is a perfect copy, so
    test the result with `is not None`."""
    residual = copy_residual(a, b)
    return residual if residual is not None and residual <= COPY_RESIDUAL else None


def like_for_like(
    a: str,
    b: str,
    stats: dict[str, dict[float, float]],
    history: dict[str, dict[float, float]],
) -> tuple[dict[float, float], dict[float, float]]:
    """The two sensors' hourly means from the same source: long-term statistics for both
    when both have them, otherwise the recorder's history for both (averaged over time, as
    statistics are). ({}, {}) when they share neither, and then nothing is concluded."""
    for source in (stats, history):
        if source.get(a) and source.get(b):
            return source[a], source[b]
    return {}, {}


def best_copy(eid: str, others: list[str], series) -> str | None:
    """Which of `others` reads the same panels as `eid`, or None. `series(a, b)` gives the
    two sensors' hourly means, like for like. It is the closest fit, not the first one
    found, and only when it is the one clear fit (COPY_MARGIN)."""
    scores = {}
    for other in others:
        residual = copy_residual(*series(eid, other))
        if residual is not None:
            scores[other] = residual
    if not scores:
        return None
    best = min(scores, key=lambda k: scores[k])
    if scores[best] > COPY_RESIDUAL:
        return None
    bar = max(COPY_MARGIN * scores[best], COPY_RESIDUAL)
    for other, residual in scores.items():
        if (
            other != best
            and residual <= bar
            and panels_match(*series(best, other)) is None
        ):
            return None  # another sensor fits about as well: it cannot be told which
    return best


#: A site total (the plant meter at the point of common coupling) reads the sum of other
#: candidates within this share; it is the input and they are its parts (#2678).
TOTAL_TOLERANCE = 0.03
TOTAL_MAX_PARTS = 4
#: Read now, a total must be at least this (kW) to be judged; each part more than PRODUCING_KW.
TOTAL_MIN_KW = 0.5


def _sums_match(total: dict[float, float], parts: list[dict[float, float]]) -> bool:
    """Whether a total's hourly means equal the parts' summed hourly means, over the daylight
    hours all of them report. Each part must be more than TOTAL_TOLERANCE of the total: a
    dead input beside a copy of the "total" is not a total and its parts."""
    import numpy as np

    hours = sorted(set(total).intersection(*parts))
    x = np.array([total[h] for h in hours], dtype=float)
    y = np.array([sum(p[h] for p in parts) for h in hours], dtype=float)
    sun = x > PRODUCING_KW
    if sun.sum() < DUPLICATE_MIN_HOURS or x[sun].std() == 0 or y[sun].std() == 0:
        return False
    whole = float(x[sun].sum())
    for p in parts:  # a part too small to show in the total cannot be shown to be in it
        if sum(p[h] for h, lit in zip(hours, sun, strict=True) if lit) <= (
            TOTAL_TOLERANCE * whole
        ):
            return False
    corr = float(np.corrcoef(x[sun], y[sun])[0, 1])
    ratio = float(y[sun].sum() / max(whole, 1e-9))
    return corr >= 0.99 and abs(ratio - 1.0) <= TOTAL_TOLERANCE


def parts_of_totals(
    ids: list[str],
    means: dict[str, dict[float, float]],
    now: dict[str, float],
    history: dict[str, dict[float, float]] | None = None,
) -> dict[str, str]:
    """{part: its total} where a candidate reads the sum of two or more others (a plant meter
    that already counts other inverters, #2678). Judged on hourly means from one source for
    all of them: long-term statistics (`means`) where all have them, else the recorder's
    history (`history`) where all have that, else the readings now. The total stays the
    input: the figure comes from the authority source, and its parts only check it."""
    from itertools import combinations

    out: dict[str, str] = {}
    for total in sorted(ids, key=lambda i: -now.get(i, 0.0)):
        if total in out:
            continue
        others = [i for i in ids if i != total and i not in out]
        best = None
        for k in range(2, min(TOTAL_MAX_PARTS, len(others)) + 1):
            for parts in combinations(others, k):
                source = next(
                    (
                        m
                        for m in (means, history or {})
                        if all(m.get(i) for i in (total, *parts))
                    ),
                    None,
                )
                if source is not None:
                    if best is None and _sums_match(
                        source[total], [source[i] for i in parts]
                    ):
                        best = (0.0, parts)
                    continue
                t = now.get(total, 0.0)
                vals = [now.get(i, 0.0) for i in parts]
                if t < TOTAL_MIN_KW or min(vals) <= PRODUCING_KW:
                    continue
                err = abs(t - sum(vals)) / t
                if err <= TOTAL_TOLERANCE and (best is None or err < best[0]):
                    best = (err, parts)
        if best:
            for i in best[1]:
                out[i] = total
    return out


def double_counts(
    found: dict[str, str],
    strings: dict[str, str],
    means: dict[str, dict[float, float]],
    now: dict[str, float],
    history: dict[str, dict[float, float]] | None = None,
) -> dict[str, str]:
    """{found sensor: what already counts it} for every found sensor that would count
    panels twice (#2678), judged with the PV Strings already set up (`strings`, entity:
    name) as well as the found ones (`found`, entity: name):

    - a found site total whose parts are already PV Strings: the total ("A + B");
    - a found sensor that is a part of a PV String's total: that PV String;
    - a found total over found parts: the parts (the total is the input)."""
    ids = list(found) + [e for e in strings if e not in found]
    groups: dict[str, list[str]] = {}
    for part, total in parts_of_totals(ids, means, now, history).items():
        groups.setdefault(total, []).append(part)
    out: dict[str, str] = {}
    for total, parts in groups.items():
        if total in strings:
            out.update({q: strings[total] for q in parts if q in found})
            continue
        existing = [q for q in ids if q in parts and q in strings]
        if existing:
            out[total] = " + ".join(strings[q] for q in existing)
        else:
            out.update({q: found[total] for q in parts})
    return out


async def hourly_means(hass, ids: list[str]) -> dict[str, dict[float, float]]:
    """{entity: {hour start (UTC seconds): mean kW}} over the last PRODUCING_LOOKBACK_DAYS of
    long-term statistics. A sensor with none (no state class, as a template copy of another
    integration's reading often is) is left out: `history_hourly_means` reads those, and
    `like_for_like` keeps the two sources apart (#2678)."""
    import datetime as dt

    from homeassistant.util import dt as dt_util

    from ..power_units import is_power_unit, power_to_kw

    out: dict[str, dict[float, float]] = {}
    try:  # recorder imports here: the options flow stays importable without the recorder
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        end = dt_util.utcnow()
        start = end - dt.timedelta(days=PRODUCING_LOOKBACK_DAYS)
        rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, start, end, set(ids), "hour", None, {"mean"}
        )
    except Exception as err:  # noqa: BLE001 -- no recorder or no statistics
        _LOGGER.debug("Find my panels: no statistics (%s)", err)
        return out
    for eid, rs in rows.items():
        st = hass.states.get(eid)
        unit = st.attributes.get("unit_of_measurement") if st else None
        series = {}
        for r in rs:
            m, start_ = r.get("mean"), r.get("start")
            if m is None or start_ is None:
                continue
            ts = start_ if isinstance(start_, int | float) else start_.timestamp()
            series[float(ts)] = (
                power_to_kw(float(m), unit)
                if unit and is_power_unit(unit)
                else float(m)
            )
        out[eid] = series
    return out


#: How far back the recorder's own history is read when a sensor has no statistics.
HISTORY_LOOKBACK_DAYS = 5
#: An hour counts when the sensor had a reading for at least this much of it (seconds).
HISTORY_MIN_COVER_S = 1800.0


def time_weighted_hourly(
    points: list[tuple[float, float | None]], end: float
) -> dict[float, float]:
    """{hour start (UTC seconds): mean} of readings [(time, value or None)] in time order,
    each weighted by how long it stood (until the next one, or `end`), which is how
    long-term statistics average. None (unavailable) stands for no reading. A plain mean of
    the samples is not the same number: a sensor that reports more often while it changes
    is pulled towards those moments."""
    acc: dict[float, list[float]] = {}
    for (t, value), (until, _) in zip(points, [*points[1:], (end, None)], strict=True):
        if value is None:
            continue
        while t < until:
            hour = float(int(t) // 3600 * 3600)
            stop = min(until, hour + 3600.0)
            cell = acc.setdefault(hour, [0.0, 0.0])
            cell[0] += value * (stop - t)
            cell[1] += stop - t
            t = stop
    return {
        hour: total / cover
        for hour, (total, cover) in acc.items()
        if cover >= HISTORY_MIN_COVER_S
    }


async def history_hourly_means(hass, ids: list[str]) -> dict[str, dict[float, float]]:
    """{entity: {hour start (UTC seconds): mean kW}} from the recorder's state history over
    the last HISTORY_LOOKBACK_DAYS, time-weighted. {} where the recorder has none."""
    import datetime as dt

    from homeassistant.util import dt as dt_util

    from ..power_units import is_power_unit, power_to_kw

    units = {}
    for eid in ids:
        st = hass.states.get(eid)
        units[eid] = st.attributes.get("unit_of_measurement") if st else None
    end = dt_util.utcnow()
    start = end - dt.timedelta(days=HISTORY_LOOKBACK_DAYS)

    def read() -> dict[str, dict[float, float]]:
        from homeassistant.components.recorder.history import get_significant_states

        rows = get_significant_states(
            hass,
            start,
            end,
            list(ids),
            significant_changes_only=False,
            no_attributes=True,
        )
        out: dict[str, dict[float, float]] = {}
        for eid, states in rows.items():
            unit = units.get(eid)
            points: list[tuple[float, float | None]] = []
            for h in states:
                try:
                    value: float | None = float(h.state)
                except (AttributeError, TypeError, ValueError):
                    value = None  # unavailable / unknown: no reading from here on
                if value is not None and unit and is_power_unit(unit):
                    value = power_to_kw(value, unit)
                # the reading in force at the start may be older than the window
                at = max(h.last_updated.timestamp(), start.timestamp())
                points.append((at, value))
            out[eid] = time_weighted_hourly(points, end.timestamp())
        return out

    try:  # recorder imports here: the options flow stays importable without the recorder
        from homeassistant.components.recorder import get_instance

        return await get_instance(hass).async_add_executor_job(read)
    except Exception as err:  # noqa: BLE001 -- no recorder or no history
        _LOGGER.debug("Find my panels: no history (%s)", err)
        return {}


class SolarForecasterSteps:
    """Options-flow steps; mixed into the hub's options flow handler."""

    def _pv_strings(self) -> list[Any]:
        return [
            s
            for s in self.config_entry.subentries.values()
            if s.subentry_type == SUBENTRY_TYPE_PV_STRING
        ]

    def _strings_summary(self) -> str:
        rows = []
        for s in self._pv_strings():
            tilt, az = (
                s.data.get(CONF_PV_STRING_TILT),
                s.data.get(CONF_PV_STRING_AZIMUTH),
            )
            where = (
                f"{tilt:g}° tilt, facing {az:g}°"
                if tilt is not None and az is not None
                else "direction learned"
            )
            rows.append(f"- {s.title}: {where}")
        return "\n".join(rows) if rows else "- none yet"

    async def _energy_solar_sources(self) -> list[dict[str, str]]:
        """The Energy dashboard's solar sources, as choices (value: their energy sensor)."""
        out = [
            {
                "value": SOLAR_FORECASTER_ENERGY_NONE,
                "label": "Not in the Energy dashboard",
            }
        ]
        try:
            from homeassistant.components.energy.data import async_get_manager

            manager = await async_get_manager(self.hass)
        except Exception:  # noqa: BLE001 -- no Energy integration: only "not in it"
            return out
        for s in (manager.data or {}).get("energy_sources", []):
            if s.get("type") != "solar" or not s.get("stat_energy_from"):
                continue
            eid = s["stat_energy_from"]
            st = self.hass.states.get(eid)
            name = st.attributes.get("friendly_name", eid) if st else eid
            out.append({"value": eid, "label": f"{name} ({eid})"})
        return out

    def _solar_forecaster_schema(
        self, o: dict[str, Any], energy: list[dict[str, str]] | None = None
    ) -> vol.Schema:
        energy = energy or [
            {
                "value": SOLAR_FORECASTER_ENERGY_NONE,
                "label": "Not in the Energy dashboard",
            }
        ]
        current = o.get(
            CONF_SOLAR_FORECASTER_ENERGY_SOURCE, SOLAR_FORECASTER_ENERGY_NONE
        )
        if current not in {e["value"] for e in energy}:
            current = SOLAR_FORECASTER_ENERGY_NONE
        return vol.Schema(
            {
                vol.Required(
                    CONF_SOLAR_FORECASTER_ENABLED,
                    default=bool(
                        o.get(
                            CONF_SOLAR_FORECASTER_ENABLED,
                            DEFAULT_SOLAR_FORECASTER_ENABLED,
                        )
                    ),
                ): selector.BooleanSelector(),
                vol.Required(
                    CONF_SOLAR_FORECASTER_USE,
                    default=o.get(
                        CONF_SOLAR_FORECASTER_USE, DEFAULT_SOLAR_FORECASTER_USE
                    ),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(SOLAR_FORECASTER_USES),
                        translation_key="solar_forecaster_use",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(
                    CONF_SOLAR_FORECASTER_HISTORY_DAYS,
                    default=int(
                        o.get(
                            CONF_SOLAR_FORECASTER_HISTORY_DAYS,
                            DEFAULT_SOLAR_FORECASTER_HISTORY_DAYS,
                        )
                    ),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=7,
                        max=60,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="days",
                    )
                ),
                vol.Required(
                    CONF_SOLAR_FORECASTER_ENERGY_SOURCE, default=current
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=energy, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Optional(
                    "find_panels", default=not self._pv_strings()
                ): selector.BooleanSelector(),
            }
        )

    async def async_step_solar_forecaster(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        if user_input is not None:
            find = bool(user_input.pop("find_panels", False))
            self._solar_pending = dict(user_input)
            self._solar_pending[CONF_SOLAR_FORECASTER_HISTORY_DAYS] = int(
                user_input[CONF_SOLAR_FORECASTER_HISTORY_DAYS]
            )
            if find:
                self._solar_inverters = None
                return await self.async_step_solar_forecaster_inverters()
            return self._solar_save()
        return self.async_show_form(
            step_id="solar_forecaster",
            data_schema=self._solar_forecaster_schema(
                dict(self.config_entry.options), await self._energy_solar_sources()
            ),
            description_placeholders={"strings": self._strings_summary()},
        )

    async def async_step_solar_forecaster_inverters(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """The solar inverters found on this Home Assistant, ticked to use (#2712, Mark
        Purcell: "you have these solar inverters installed, do you want me to use them?").
        Pre-ticked: those the Energy dashboard's solar production leads to, else every one
        that reports per-array power. A derived reading of the site's solar is not listed."""
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = set(user_input.get("inverters", []))
            if chosen:
                self._solar_inverters = chosen
                return await self.async_step_solar_forecaster_find()
            errors["base"] = (
                "no_inverters_chosen"  # the household's choice, not a failed search
            )
        traced = await solar_platforms(self.hass)
        found = inverters_found(self.hass, traced)
        if not found:
            self._solar_inverters = None
            return await self.async_step_solar_forecaster_find()
        default = [i["platform"] for i in found if i["platform"] in traced]
        why = "the ones your Energy dashboard's solar production comes from"
        if not default:
            default = [i["platform"] for i in found if i["kind"] == "inverter"]
            why = (
                "every inverter found, as your Energy dashboard's solar production "
                "doesn't lead to one"
            )

        def label(i: dict[str, Any]) -> str:
            name = f"{i['title']} ({i['platform']})"
            if i["kind"] == "inverter":
                return f"{name} — {i['arrays']} array input(s)"
            return f"{name} — one solar power reading, no per-array sensors"

        return self.async_show_form(
            step_id="solar_forecaster_inverters",
            data_schema=vol.Schema(
                {
                    vol.Optional("inverters", default=default): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {"value": i["platform"], "label": label(i)}
                                for i in found
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={"count": str(len(found)), "why": why},
        )

    async def async_step_solar_forecaster_find(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        taken = {s.data.get(CONF_PV_STRING_ENTITY) for s in self._pv_strings()}
        notes: list[str] = []
        chosen = getattr(self, "_solar_inverters", None)
        if chosen is not None:  # the household's own choice of inverters
            solar = set(chosen)
            found = find_array_sensors(self.hass, taken, solar) if solar else []
        else:
            found, solar = await panel_candidates(self.hass, taken, notes)
        # PV Strings on a sensor that is not from one of the site's declared solar inverters
        # (another integration's "solar power", #2678, or an older inverter the Energy
        # dashboard doesn't list, #2712) are offered for removal, unticked: nothing is
        # removed without the household's tick
        reg = er.async_get(self.hass)
        not_solar = {}
        if solar and found:
            for sub in self._pv_strings():
                eid = sub.data.get(CONF_PV_STRING_ENTITY)
                entry = reg.async_get(eid) if eid else None
                if entry is not None and entry.platform not in solar:
                    not_solar[sub.subentry_id] = sub.title
        if user_input is not None:
            offered_removal = getattr(self, "_solar_not_solar", {}) or {}
            for sid in user_input.get("remove", []):
                if sid in offered_removal and sid in self.config_entry.subentries:
                    self.hass.config_entries.async_remove_subentry(
                        self.config_entry, sid
                    )
            replaces = getattr(self, "_solar_replaces", {}) or {}
            for eid in user_input.get("arrays", []):
                if eid in replaces and replaces[eid] in self.config_entry.subentries:
                    self.hass.config_entries.async_remove_subentry(
                        self.config_entry, replaces[eid]
                    )
                st = self.hass.states.get(eid)
                title = st.attributes.get("friendly_name", eid) if st else eid
                self.hass.config_entries.async_add_subentry(
                    self.config_entry,
                    ConfigSubentry(
                        data={CONF_PV_STRING_ENTITY: eid, CONF_PV_STRING_LABEL: ""},
                        subentry_type=SUBENTRY_TYPE_PV_STRING,
                        title=title,
                        unique_id=None,
                    ),
                )
            return self._solar_save()
        if not found:
            return self.async_show_form(
                step_id="solar_forecaster_find",
                data_schema=vol.Schema({}),
                errors={"base": "no_arrays_found"},
                description_placeholders={"count": "0", "replaced": ""},
            )
        made = await producing(self.hass, [f["value"] for f in found])
        # a sensor that reads the same panels as an existing PV String (another integration's
        # copy, or per-MPPT next to per-string) is offered but never ticked: adding it would
        # count those panels twice
        strings = {
            s.data.get(CONF_PV_STRING_ENTITY): s.title
            for s in self._pv_strings()
            if s.data.get(CONF_PV_STRING_ENTITY)
        }
        string_ids = {
            s.data.get(CONF_PV_STRING_ENTITY): s.subentry_id
            for s in self._pv_strings()
            if s.data.get(CONF_PV_STRING_ENTITY)
        }
        # how strong each integration's claim is: the order find_array_sensors offers
        # them in (most per-MPPT, per-string, then candidates first); an integration with
        # no candidate left to offer ranks last
        rank: dict[str, int] = {}
        for f in found:
            rank.setdefault(f.get("platform"), len(rank))
        reg = er.async_get(self.hass)

        def rank_of(eid: str) -> int:
            entry = reg.async_get(eid)
            return rank.get(entry.platform if entry else "template", len(rank))

        replaces: dict[str, str] = {}
        ids = [f["value"] for f in found] + list(strings)
        means = await hourly_means(self.hass, ids)
        # a sensor with no long-term statistics is judged on the recorder's history, and
        # then so is the one it is compared with: like with like
        history = (
            await history_hourly_means(self.hass, ids)
            if any(not means.get(i) for i in ids)
            else {}
        )

        def series(a: str, b: str):
            return like_for_like(a, b, means, history)

        twin = {}
        for f in found:  # the PV String that reads the same panels, if one clearly does
            eid = best_copy(f["value"], list(strings), series)
            if eid is None:
                continue
            if rank.get(f.get("platform"), len(rank)) < rank_of(eid):
                # the inverter's own reading of panels a PV String already reads
                # through a weaker source (#2678: another integration's copy): it
                # replaces that PV String, rather than being left out
                replaces[f["value"]] = string_ids[eid]
                f["label"] += f" — replaces PV String {strings[eid]}"
            else:
                twin[f["value"]] = strings[eid]
        from ..power_units import is_power_unit, power_to_kw

        now = {}
        for eid in [f["value"] for f in found] + list(strings):
            st = self.hass.states.get(eid)
            try:
                unit = st.attributes.get("unit_of_measurement")
                value = float(st.state)
            except (AttributeError, TypeError, ValueError):
                continue
            now[eid] = (
                power_to_kw(value, unit) if unit and is_power_unit(unit) else value
            )

        def name(eid: str) -> str:
            st = self.hass.states.get(eid)
            return st.attributes.get("friendly_name", eid) if st else eid

        kept = {  # PV Strings that stay (a replaced one no longer counts anything)
            e: t for e, t in strings.items() if string_ids[e] not in replaces.values()
        }
        for eid, by in double_counts(
            {f["value"]: name(f["value"]) for f in found if f["value"] not in twin},
            kept,
            means,
            now,
            history,
        ).items():  # it would count panels twice: offered, unticked
            twin[eid] = by
        offered: dict[str, str] = {}  # earlier candidates, by entity: their name
        # or an earlier candidate it copies (another integration's reading); never on the
        # readings now: two arrays can read the same at any one moment
        for f in found:
            if f["value"] not in twin and f["value"] in made:
                eid = best_copy(f["value"], list(offered), series)
                if eid is not None:
                    twin[f["value"]] = offered[eid]
            if f["value"] not in twin:
                st = self.hass.states.get(f["value"])
                offered[f["value"]] = (
                    st.attributes.get("friendly_name", f["value"]) if st else f["value"]
                )
        for f in found:  # an input that never made power is offered, but not ticked
            if f["value"] in twin:
                f["label"] += f" — already counted in {twin[f['value']]}?"
            elif f["value"] not in made:
                f["label"] += f" — no output in the last {PRODUCING_LOOKBACK_DAYS} days"
        made -= set(twin)
        self._solar_replaces = replaces
        self._solar_not_solar = not_solar
        replaced = (
            " PV Strings not from a solar inverter in your Energy dashboard: "
            + ", ".join(not_solar.values())
            + ". Each is kept unless you tick it under PV Strings to remove."
            if not_solar
            else ""
        ) + "".join(notes)
        removal = (
            {
                vol.Optional("remove", default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            {"value": sid, "label": title}
                            for sid, title in not_solar.items()
                        ],
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
            if not_solar
            else {}
        )
        return self.async_show_form(
            step_id="solar_forecaster_find",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "arrays",
                        default=[f["value"] for f in found if f["value"] in made],
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {"value": f["value"], "label": f["label"]}
                                for f in found
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                    **removal,
                }
            ),
            description_placeholders={"count": str(len(found)), "replaced": replaced},
        )

    def _solar_save(self) -> Any:
        merged = dict(self.config_entry.options)
        merged.update(getattr(self, "_solar_pending", {}) or {})
        return self.async_create_entry(title="", data=merged)
