"""Shadow prices per constraint and per participant (nimbus #2684).

The plan already publishes four system-level figures for "now": the energy
price, the reserve's, the P2P volume cap's and the single most binding of
four variable bounds. This module reads the same solve's duals and reduced
costs once more and says WHICH constraint each belongs to:

- `binding_now()`: every constraint of period 0 that carries a price, with
  the battery (or other resource) it belongs to, most valuable first.
- `stored_energy_value()`: each battery's own value of one more stored kWh,
  per period, from the dual of that battery's own SoC balance row.

Nothing here changes the model. It names nothing and solves nothing; the
three row-name functions below are the only thing `network.py` uses while
building, so both sides agree on the names.

Every price is $/kWh. For a limit it is zero or above: what one more kWh of
room in that limit is worth to the plan. The two balances carry a sign, the
same one `energy_shadow_price_now` has: the site's energy price, and a
battery's value of stored energy, which reads below zero when energy is
worth less than nothing (paid to import with nowhere to put it). A row or
bound written in kW has its dual divided by the period's hours (the #662
correction); one written in kWh of stored energy does not.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Protocol

_LOGGER = logging.getLogger(__name__)

#: Set once for_plan() has warned in this process.
_WARNED: set[str] = set()

#: Below this, $/kWh, a constraint is not counted as binding.
BINDING_TOLERANCE = 1e-6

#: Two bounds this close are one (a pinned variable), and a bound this
#: close to zero is zero; kW or kWh.
_AT_BOUND = 1e-6

#: A battery moving less than this, kW, is idle.
_RUNNING_KW = 1e-4

#: The published attribute carries this many rows at most; the plan and the
#: diagnostics download carry them all. See `published()`.
PUBLISHED_LIMIT = 12

#: A name longer than this is cut in the published attribute.
_PUBLISHED_NAME_CHARS = 40


class _Problem(Protocol):
    def has_variable(self, name: str) -> bool: ...

    def value_of(self, result: Any, name: str) -> float: ...

    def lower_bound(self, name: str) -> float: ...

    def upper_bound(self, name: str) -> float: ...


def soc_balance_row(battery: str, t: int) -> str:
    """The row tying this battery's SoC at the end of period `t` to the one
    before it. Its dual is the value of this battery's stored energy."""
    return f"battery_soc_balance_{battery}_t{t}"


def soc_min_row(battery: str, t: int) -> str:
    """The row holding this battery at or above its Min SoC in period `t`."""
    return f"battery_soc_min_{battery}_t{t}"


def soc_max_row(battery: str, t: int) -> str:
    """The row holding this battery at or below its Max SoC in period `t`."""
    return f"battery_soc_max_{battery}_t{t}"


def power_cap_row(battery: str, t: int) -> str:
    """The row capping this battery's charge plus discharge in period `t`
    at the larger of its two rates."""
    return f"battery_power_cap_{battery}_t{t}"


def stored_energy_value(
    duals: dict[str, float], batteries: Sequence[str], n: int
) -> dict[str, list[float]]:
    """Each battery's own value of one more stored kWh, $/kWh, per period.

    The dual of the battery's SoC balance row, sign turned so that energy
    worth having reads positive. A battery with no such row in `duals` (a
    plan that was not solved) is left out."""
    out: dict[str, list[float]] = {}
    for name in batteries:
        if soc_balance_row(name, 0) not in duals:
            continue
        out[name] = [
            round(-float(duals.get(soc_balance_row(name, t), 0.0)), 4) + 0.0
            for t in range(n)
        ]
    return out


def _entry(
    constraint: str,
    resource: str,
    participant: str | None,
    price: float,
    *,
    signed: bool = False,
) -> dict[str, Any]:
    return {
        "constraint": constraint,
        "resource": resource,
        "participant": participant,
        # `+ 0.0`: never a negative zero.
        "shadow_price": round(price if signed else abs(price), 4) + 0.0,
    }


_NOT_ECONOMICAL = "at zero (not economical right now)"
_DEPARTURE = "Departure charge target"


def _bound_label(
    what: str, reduced_cost: float, lb: float, ub: float, limit: str, zero: str
) -> str:
    """Which of a variable's bounds a nonzero reduced cost belongs to.

    A reduced cost is nonzero only on a bound, the lower as well as the
    upper (#125/#133). Its SIGN says which: in a cost-minimising solve it is
    below zero on the upper bound (more room would cut the cost) and above
    zero on the lower. Read from the sign, not from how close the solved
    value sits to the bound: on a large solve a pinned variable has been
    seen 0.01 kW off its bound (#921)."""
    if ub <= _AT_BOUND:
        return f"{what} not available"
    if ub - lb <= _AT_BOUND:
        return f"{what} pinned"
    if reduced_cost < 0.0:
        return limit
    if lb > _AT_BOUND:
        return f"{what} minimum"
    return zero


def _p2p_label(var: str, reduced_cost: float, lb: float, ub: float) -> str | None:
    """Inside a P2P export commitment the grid's bounds are the
    commitment's own (#921, #951): export is held at the committed rate (its
    upper bound, or both bounds at once) and import at zero."""
    if var == "grid_export_0" and (reduced_cost < 0.0 or ub - lb <= _AT_BOUND):
        return "Grid export pinned by P2P export commitment"
    if var == "grid_import_0" and ub <= _AT_BOUND:
        return "Grid import held at zero by P2P export commitment"
    return None


def _variable_specs(
    batteries: Sequence[str], hours0: float
) -> list[tuple[str, str, str | None, str, str, str, float]]:
    """(variable, resource, participant, what, label at its limit, label at
    zero, hours to divide by) for every period-0 variable read."""
    specs: list[tuple[str, str, str | None, str, str, str, float]] = [
        ("grid_export_0", "grid", None, "Grid export", "Grid export limit", f"Grid export {_NOT_ECONOMICAL}", hours0),
        ("grid_import_0", "grid", None, "Grid import", "Grid import limit", f"Grid import {_NOT_ECONOMICAL}", hours0),
    ]  # fmt: skip
    specs += [
        (f"battery_soc_{b}_0", "battery", b, "Stored energy", "Battery full", "Battery empty", 1.0)
        for b in batteries
    ]  # fmt: skip
    return specs


def _battery_power_rows(
    p: _Problem, result: Any, hours0: float, batteries: Sequence[str]
) -> list[dict[str, Any]]:
    """Each battery's own charge and discharge bounds in period 0.

    The side a battery runs on can be held by that variable's own bound, by
    the row capping charge plus discharge, or by both at once: it is one
    limit to the household, so it is one row with the two prices added
    (raising the limit relaxes both). The idle side of a running battery is
    left out: its reduced cost is the price of running both ways at once,
    not a limit anyone set. A battery doing nothing lists both sides."""
    rows: list[dict[str, Any]] = []
    for b in batteries:
        sides = (
            (f"battery_charge_{b}_0", "Charge", "Max charge power"),
            (f"battery_discharge_{b}_0", "Discharge", "Max discharge power"),
        )
        if not all(p.has_variable(var) for var, _, _ in sides):
            continue
        values = {var: p.value_of(result, var) for var, _, _ in sides}
        running = max(values, key=lambda var: values[var])
        idle = values[running] <= _RUNNING_KW
        cap = abs(float(result.duals.get(power_cap_row(b, 0), 0.0))) / hours0
        for var, what, limit in sides:
            if not idle and var != running:
                continue
            reduced_cost = float(result.reduced_costs.get(var, 0.0)) / hours0
            price = abs(reduced_cost)
            if not idle and cap > BINDING_TOLERANCE:
                # The cap row holds the running side at the top: its upper
                # bound, whatever share of the price the variable carries.
                price, reduced_cost = price + cap, -1.0
            label = _bound_label(
                what,
                reduced_cost,
                p.lower_bound(var),
                p.upper_bound(var),
                limit,
                f"{what} {_NOT_ECONOMICAL}",
            )
            if price > BINDING_TOLERANCE:
                rows.append(_entry(label, "battery", b, price))
    return rows


def _variable_rows(
    p: _Problem,
    result: Any,
    hours0: float,
    batteries: Sequence[str],
    p2p_pinned: bool,
) -> list[dict[str, Any]]:
    """The grid's and each battery's stored energy's own bounds in period 0."""
    rows: list[dict[str, Any]] = []
    for var, resource, participant, what, limit, zero, scale in _variable_specs(
        batteries, hours0
    ):
        price = float(result.reduced_costs.get(var, 0.0)) / scale
        if abs(price) <= BINDING_TOLERANCE or not p.has_variable(var):
            continue
        lb, ub = p.lower_bound(var), p.upper_bound(var)
        p2p = _p2p_label(var, price, lb, ub) if p2p_pinned else None
        label = p2p or _bound_label(what, price, lb, ub, limit, zero)
        rows.append(_entry(label, "p2p" if p2p else resource, participant, price))
    return rows


_RowSpec = tuple[str, str, str | None, str, float]


def _battery_row_specs(b: str) -> list[_RowSpec]:
    """(row, resource, participant, label, scale) for one battery's own
    named rows, each already in $/kWh of stored energy."""
    return [
        (soc_min_row(b, 0), "battery", b, "Min SoC", 1.0),
        (soc_max_row(b, 0), "battery", b, "Max SoC", 1.0),
        # Its departure target (#563): a row of the deadline period, but
        # what it costs is paid from now. Soft when out of reach (#1818).
        (f"battery_departure_deadline_{b}", "battery", b, _DEPARTURE, 1.0),
        (
            f"battery_departure_deadline_soft_{b}",
            "battery",
            b,
            f"{_DEPARTURE} (out of reach)",
            1.0,
        ),
        # As `reserve_shadow_price_now` reads it (#1654 option C), and the
        # overnight need's floor beside it (#2651).
        (f"battery_reserve_floor_{b}_0", "reserve", b, "Reserve floor", 1.0),
        (f"battery_need_floor_{b}_0", "reserve", b, "Overnight need floor", 1.0),
    ]


def _row_rows(
    duals: dict[str, float],
    hours0: float,
    batteries: Sequence[str],
    charger_groups: Sequence[str],
) -> list[dict[str, Any]]:
    """Period 0's named constraint rows that carry a price. The two
    balances come first and keep their sign (divided by a signed scale)."""
    rows: list[dict[str, Any]] = []
    balances: list[_RowSpec] = [
        ("power_balance_t0", "site", None, "Energy balance", hours0)
    ]
    balances += [
        (soc_balance_row(b, 0), "battery", b, "Stored energy value", -1.0)
        for b in batteries
    ]
    for key, resource, participant, label, scale in balances:
        price = float(duals.get(key, 0.0)) / scale
        if abs(price) > BINDING_TOLERANCE:
            rows.append(_entry(label, resource, participant, price, signed=True))
    specs: list[_RowSpec] = [
        ("p2p_block_floor_t0", "p2p", None, "P2P block delivery", hours0),
        ("min_export_commitment", "grid", None, "Minimum export commitment", 1.0),
    ]
    for b in batteries:
        specs += _battery_row_specs(b)
    specs += [
        (f"shared_charger_{g}_t0", "charger", g, "Shared charger limit", hours0)
        for g in charger_groups
    ]
    caps = sorted(
        k
        for k in duals
        if k.startswith("export_bonus_cap_") and k != "export_bonus_cap_global"
    )
    specs += [(k, "p2p", None, "P2P volume cap", 1.0) for k in caps[:1]]
    specs.append(("export_bonus_cap_global", "p2p", None, "P2P volume cap", 1.0))
    for key, resource, participant, label, scale in specs:
        price = float(duals.get(key, 0.0)) / scale
        if abs(price) > BINDING_TOLERANCE:
            rows.append(_entry(label, resource, participant, price))
    return rows


def _budget_rows(
    duals: dict[str, float], batteries: Sequence[str]
) -> list[dict[str, Any]]:
    """A vehicle's discharge budgets (#2652: so many kWh per plug-in). They
    span periods of the plan, not only this one, but a budget that binds
    later is what makes the vehicle hold its energy now. One row a battery:
    the dearest of its budgets."""
    rows: list[dict[str, Any]] = []
    for b in batteries:
        prefix = f"discharge_budget_{b}_"
        prices = [
            abs(float(v))
            for k, v in duals.items()
            if k.startswith(prefix) and k[len(prefix) :].isdigit()
        ]
        if prices and max(prices) > BINDING_TOLERANCE:
            rows.append(_entry("Discharge budget", "battery", b, max(prices)))
    return rows


#: (the variable that is above zero while it is drawn, the row whose dual is
#: then the price paid, the label) for the reserve (#1654) and the overnight
#: need (#2651).
_DRAWN = (
    (
        "battery_reserve_drawn_{b}_0",
        "battery_reserve_draw_{b}_0",
        "Reserve drawn (release price)",
    ),
    (
        "battery_need_deeper_{b}_0",
        "battery_need_draw_{b}_0",
        "Overnight need drawn (premium)",
    ),
)


def _reserve_drawn_rows(
    p: _Problem, result: Any, batteries: Sequence[str]
) -> list[dict[str, Any]]:
    """A reserve, or the overnight need, being drawn in period 0, at the
    price it pays for that.

    Only while it is drawn. The same row is tight whenever the reserve is
    simply held, and its dual then sits anywhere up to the release price:
    not the price of anything, so it is not listed."""
    rows: list[dict[str, Any]] = []
    for b in batteries:
        for drawn, row, label in _DRAWN:
            var = drawn.format(b=b)
            price = float(result.duals.get(row.format(b=b), 0.0))
            if (
                abs(price) > BINDING_TOLERANCE
                and p.has_variable(var)
                and p.value_of(result, var) > _AT_BOUND
            ):
                rows.append(_entry(label, "reserve", b, price))
    return rows


def binding_now(
    p: _Problem,
    result: Any,
    hours0: float,
    batteries: Sequence[str],
    *,
    charger_groups: Sequence[str] = (),
    p2p_pinned: bool = False,
) -> list[dict[str, Any]]:
    """Every constraint of period 0 that carries a price, dearest first.

    One row each: `constraint` (what it is), `resource` ("site", "grid",
    "battery", "reserve", "charger" or "p2p"), `participant` (the battery or
    charger group it belongs to, None for the site's own) and `shadow_price`
    ($/kWh; see the module docstring for its sign). `p` and `result` are the
    problem and its solved result; `batteries` the battery names, home
    battery first. Ranked by size whatever the sign; rows of equal size keep
    the order they are read in, so the list is the same for the same solve."""
    if hours0 <= 0.0 or not result.duals:
        return []
    rows = (
        _row_rows(result.duals, hours0, batteries, charger_groups)
        + _budget_rows(result.duals, batteries)
        + _reserve_drawn_rows(p, result, batteries)
        + _battery_power_rows(p, result, hours0, batteries)
        + _variable_rows(p, result, hours0, batteries, p2p_pinned)
    )
    rows = [r for r in rows if abs(r["shadow_price"]) > BINDING_TOLERANCE]
    return sorted(rows, key=lambda r: -abs(r["shadow_price"]))


def for_plan(
    p: _Problem,
    result: Any,
    hours: Any,
    batteries: Sequence[str],
    *,
    charger_groups: Sequence[str] = (),
    p2p_pinned: bool = False,
) -> dict[str, Any]:
    """The two Plan fields, `binding_constraints_now` and
    `battery_stored_energy_value`, for a solved result.

    This only reads a solve that has already succeeded, so a fault here
    yields both empty and a warning: it must never cost the household the
    plan itself."""
    try:
        n = len(hours)
        return {
            "binding_constraints_now": binding_now(
                p,
                result,
                float(hours[0]) if n else 0.0,
                batteries,
                charger_groups=charger_groups,
                p2p_pinned=p2p_pinned,
            ),
            "battery_stored_energy_value": stored_energy_value(
                result.duals, batteries, n
            ),
        }
    except Exception:  # a readout must never break the plan
        # Once at WARNING: a fault here is in the code, so it would repeat
        # on every solve.
        _LOGGER.log(
            logging.DEBUG if _WARNED else logging.WARNING,
            "Nimbus #2684: could not read the shadow prices per constraint "
            "for this plan. The plan itself is unaffected; the "
            "binding_constraints_now list is empty for this solve.",
            exc_info=True,
        )
        _WARNED.add("for_plan")
        return {"binding_constraints_now": [], "battery_stored_energy_value": {}}


def published(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows as the entity attribute carries them: the dearest
    `PUBLISHED_LIMIT`, names cut to `_PUBLISHED_NAME_CHARS`.

    A fixed ceiling on its size, whatever the number of batteries or the
    length of their names, because a state's attributes over 16,384 bytes
    are dropped whole by the recorder (#944)."""
    return [
        {
            **row,
            "participant": (
                row["participant"][:_PUBLISHED_NAME_CHARS]
                if isinstance(row.get("participant"), str)
                else None
            ),
        }
        for row in list(rows)[:PUBLISHED_LIMIT]
    ]
