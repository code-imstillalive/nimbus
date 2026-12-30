"""Setup health: the Repairs a household sees for a setup that cannot work
yet, each with the words the translation needs, raised and cleared as the
setup changes (#1837).

Covers what lived in #1360, #1466, #1562, #1587, #1643, #1825 and the
setup-health files.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[3]))
from _ha_stubs import install_ha_stubs

install_ha_stubs()

sh = importlib.import_module("custom_components.nimbus_load.setup_health")
const = importlib.import_module("custom_components.nimbus_load.const")

OPTIONS = {key: f"sensor.{key}" for key, _label in sh._REQUIRED_SOLVER_INPUTS}
UP = sh.TRAIN_GRACE
T0 = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)
ISSUES = json.loads(
    (Path(sh.__file__).parent / "strings.json").read_text(encoding="utf-8")
)["issues"]


def _kinds(issues):
    return [i.kind for i in issues]


def _health(**kw):
    kw.setdefault("options", OPTIONS)
    kw.setdefault("forecasts", ())
    kw.setdefault("hub_up_for", UP)
    return sh.evaluate_health(**kw)


def test_every_repair_has_a_translation_with_exactly_its_placeholders(
    repairs, monkeypatch
):
    # test_every_repair_has_a_translation_with_exactly_its_placeholders
    # test_every_repair_has_a_translation_with_exactly_its_placeholders
    every = _health(
        options={},
        forecasts=[("s1", "Pool", {})],
        energy_unit_inputs=[("Battery power", "sensor.e", "kWh")],
        non_power_unit_inputs=[("Grid power", "sensor.a", "A")],
        frozen_price_inputs=[("Import price", "sensor.p", "unchanged for 3 days")],
        fees_doubled=("sensor.flex_up", "network fees"),
        fees_on_tariff=("sensor.pd7", "fees"),
        regional_forecast_missing=("AEMO", "QLD1"),
        stuck_regional_spot=("sensor.regional_spot", 9, 864),
        settlement_stale=("sensor.settlement", "2026-09-16", 4),
        settings={
            const.CONF_SOLVER_BATTERY_CAPACITY_KWH: 0.0,
            const.CONF_SOLVER_BATTERY_MIN_SOC_PERCENT: 90,
            const.CONF_SOLVER_BATTERY_MAX_SOC_PERCENT: 80,
        },
        has_load_forecast=True,
        failed_streak={"count": 5, "since": "2026-09-20T06:00:00+00:00"},
        availability_mismatches=[("p1", "Car", "sensor.c", ("Charge",), "Charging")],
        tabs_card_missing=True,
        unavailable_entities=[("sensor.soc", "- Nimbus: Battery SoC", "09 Nov 06:00")],
        days_without_solar=["2026-12-03", "2026-12-04"],
    )
    infeasible = sh._plan_failing_issue({"count": 5, "status": "infeasible"})
    every.append(infeasible)
    assert len({i.kind for i in every}) == 19
    # a solar forecast that stops short of the plan names its days in words
    (short,) = [i for i in every if i.kind == sh.KIND_SOLAR_FORECAST_SHORT]
    assert short.placeholders == {"days": "Thu 3 Dec and Fri 4 Dec"}
    for issue in every:
        words = set(re.findall(r"\{(\w+)\}", json.dumps(ISSUES[issue.kind])))
        assert words == set(issue.placeholders), issue.kind

    # test_an_infeasible_plan_names_the_settings_that_free_it_in_its_repair
    # #2127: the Repair names the settings the solver's diagnosis found,
    # says when none alone frees the plan, and keeps the general advice
    # before a diagnosis has run.
    named = sh._plan_failing_issue(
        {"count": 5, "status": "infeasible", "causes": ("Grid Max Import",)}
    ).placeholders["causes"]
    assert "**Grid Max Import**" in named
    alone = sh._plan_failing_issue(
        {"count": 5, "status": "infeasible", "causes": ()}
    ).placeholders["causes"]
    assert "more than one setting conflicts" in alone
    assert infeasible.placeholders["causes"] == sh._CAUSES_UNKNOWN

    # test_a_dashboard_without_the_tabs_card_is_told_how_to_add_it
    # Household, 6 Nov 2026: tabs pasted before 0.94.507 have no "Check for
    # updates". Only a dashboard showing Nimbus cards counts, and the card on
    # any dashboard clears it.
    old = {"views": [{"cards": [{"type": "custom:nimbus-flow-card"}]}]}
    tabs = {"views": [{"cards": [{"type": "custom:nimbus-tabs-card"}]}]}
    other = {"views": [{"cards": [{"type": "entities"}]}]}
    assert sh.tabs_card_missing([old, other])
    assert not sh.tabs_card_missing([old, tabs])
    assert not sh.tabs_card_missing([other, None])
    # The self-updating dashboard has the card on its own Help tab.
    assert not sh.tabs_card_missing([old, {"strategy": {"type": "custom:nimbus"}}])

    # test_a_trained_or_rule_based_forecast_needs_nothing
    for data in [
        {"trained_at": "t"},
        {"forecast": [1]},
        {"forecast_readiness": "ready"},
    ]:
        assert _health(forecasts=[("s1", "Pool", data)]) == []

    # test_placeholder_and_contradictory_settings_are_named
    for settings, says in [
        (
            {const.CONF_SOLVER_MAX_CHARGE_KW: 0.1},
            "Max charge power (Battery card) is 0.1",
        ),
        ({const.CONF_SOLVER_MAX_CHARGE_KW: 0.11}, None),
        (
            {
                const.CONF_SOLVER_BATTERY_MIN_SOC_PERCENT: 50,
                const.CONF_SOLVER_BATTERY_MAX_SOC_PERCENT: 50,
            },
            "Min SoC (50%) is not below Max SoC (50%)",
        ),
        (
            {
                const.CONF_SOLVER_CHARGE_BY_PERCENT: 95,
                const.CONF_SOLVER_BATTERY_MAX_SOC_PERCENT: 90,
            },
            "Charge By's target (95%) is above Max SoC (90%)",
        ),
        (
            {
                const.CONF_SOLVER_CHARGE_BY_PERCENT: 95,
                const.CONF_SOLVER_BATTERY_MAX_SOC_PERCENT: 0,
            },
            None,
        ),
    ]:
        issues = _health(settings=settings)
        if says is None:
            assert issues == []
        else:
            (issue,) = issues
            assert says in issue.placeholders["settings"]

    # test_the_grace_period_runs_from_the_first_refresh
    hass, entry, raised, _ = repairs
    entry.runtime_data = {"s1": SimpleNamespace(data={})}
    entry.subentries = {
        "s1": SimpleNamespace(title="Pool", subentry_type=const.SUBENTRY_TYPE_LOAD)
    }
    entry.options[const.CONF_SOLVER_WHOLE_HOUSE_CROSS_CHECK_SENSOR] = "sensor.house"
    assert asyncio.run(sh.async_refresh_health(hass, entry, now=T0)) == []
    later = asyncio.run(sh.async_refresh_health(hass, entry, now=T0 + sh.TRAIN_GRACE))
    assert [i.key for i in later] == [f"{sh.KIND_NOT_TRAINED}_s1"]
    assert (
        raised[f"hub1_{sh.KIND_NOT_TRAINED}_s1"]["translation_placeholders"]["name"]
        == "Pool"
    )

    # test_a_failing_check_never_breaks_the_refresh
    with monkeypatch.context() as mp:
        hass, entry, _, _ = repairs

        def boom(*a):
            raise RuntimeError("registry down")

        mp.setattr(sh, "evaluate_health", boom)
        assert asyncio.run(sh.async_refresh_health(hass, entry, now=T0)) == []

    # test_solve_outcomes_refresh_health_only_when_failing_starts_or_stops
    with monkeypatch.context() as mp:
        refreshed = []

        async def refresh(hass, entry):
            refreshed.append(entry.entry_id)

        mp.setattr(sh, "async_refresh_health", refresh)
        streak = {"value": None}
        mp.setattr(sh, "_solver_failed_streak", lambda: streak["value"])
        hass, entry = SimpleNamespace(data={}), SimpleNamespace(entry_id="hub1")
        asyncio.run(sh.async_note_solve_outcome(hass, entry))
        streak["value"] = {"count": 5}
        asyncio.run(sh.async_note_solve_outcome(hass, entry))
        asyncio.run(sh.async_note_solve_outcome(hass, entry))
        streak["value"] = {"count": 0}
        asyncio.run(sh.async_note_solve_outcome(hass, entry))
        assert refreshed == ["hub1", "hub1"]


# --- raised and cleared in Home Assistant ------------------------------------------------


@pytest.fixture
def repairs(monkeypatch):
    raised, deleted = {}, []
    ir = types.ModuleType("homeassistant.helpers.issue_registry")
    ir.IssueSeverity = SimpleNamespace(WARNING="warning")
    ir.async_create_issue = lambda hass, domain, issue_id, **kw: raised.__setitem__(
        issue_id, kw
    )
    ir.async_delete_issue = lambda hass, domain, issue_id: deleted.append(issue_id)
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.issue_registry", ir)
    monkeypatch.setattr(
        sys.modules["homeassistant.helpers"], "issue_registry", ir, raising=False
    )
    for module, names in {
        "power_input_check": ("find_energy_unit_inputs", "find_non_power_unit_inputs"),
        "price_input_check": ("find_frozen_price_inputs",),
        "pricing_autodetect": (
            "detect_fees_doubled",
            "detect_fees_on_pd7day_tariff",
            "detect_missing_regional_forecast",
        ),
    }.items():
        mod = importlib.import_module(f"custom_components.nimbus_load.{module}")
        for name in names:
            result = [] if name.startswith("find") else None
            monkeypatch.setattr(mod, name, lambda *a, result=result: result)
    monkeypatch.setattr(sh, "_live_settings", lambda hass, entry: {})
    monkeypatch.setattr(sh, "_solver_failed_streak", lambda: None)
    entry = SimpleNamespace(
        entry_id="hub1", options=dict(OPTIONS), subentries={}, runtime_data={}
    )
    hass = SimpleNamespace(data={})
    return hass, entry, raised, deleted


def test_a_chosen_entity_silent_past_the_grace_is_reported_once_per_entity():
    """#2436 (Mark Purcell, on #2392): an entity chosen in the wizard that has
    read unavailable or unknown, or not existed, for an hour is a Repair,
    one per entity, naming every setting that uses it. A restart's race to
    first state never trips it, and an availability entity, whose
    `unavailable` can be a real answer, is left out."""
    avail = const.CONF_BATTERY_PARTICIPANT_AVAILABLE_ENTITY
    parts = [
        (
            "Nimbus",
            {
                "solver_battery_soc_sensor": "sensor.soc",
                "solver_price_comparison_sensors": ["sensor.buy", "sensor.gone"],
                "solver_charge_by_hour": "16.5",  # a number is never an entity
                "solver_window_start": "06:00",
                "solver_note": "weather.home",  # no such domain on this install
            },
        ),
        ("Car", {avail: "binary_sensor.car_home", "load_sensor": "sensor.soc"}),
    ]
    chosen = sh.configured_entities(parts, {"sensor", "binary_sensor"})
    assert chosen == {
        "sensor.soc": [
            ("Nimbus", "solver_battery_soc_sensor"),
            ("Car", "load_sensor"),
        ],
        "sensor.buy": [("Nimbus", "solver_price_comparison_sensors")],
        "sensor.gone": [("Nimbus", "solver_price_comparison_sensors")],
    }

    up = T0 - timedelta(hours=3)
    states = {
        "sensor.soc": ("unavailable", T0 - timedelta(hours=2)),
        "sensor.buy": ("0.31", T0 - timedelta(hours=2)),
    }
    out = sh.unavailable_too_long(
        chosen, states.get, T0, up, label=lambda _part, key: key.upper()
    )
    assert [(e, where) for e, where, _since in out] == [
        ("sensor.gone", "- Nimbus: SOLVER_PRICE_COMPARISON_SENSORS"),
        (
            "sensor.soc",
            "- Nimbus: SOLVER_BATTERY_SOC_SENSOR\n- Car: LOAD_SENSOR",
        ),
    ]
    # Silence counts from the later of its last change and the hub's start.
    assert (
        sh.unavailable_too_long(chosen, states.get, T0, T0 - timedelta(minutes=59))
        == []
    )
    states["sensor.soc"] = ("unknown", T0 - timedelta(minutes=30))
    assert [e for e, *_ in sh.unavailable_too_long(chosen, states.get, T0, up)] == [
        "sensor.gone"
    ]
    # `unknown` its integration is still reporting is an answer, not silence:
    # a spot rate on the unmatched share reads unknown while import is fully
    # matched, for hours, and is fine (household, 10 Nov 2026). A stale one
    # still counts.
    states["sensor.buy"] = (
        "unknown",
        T0 - timedelta(hours=2),
        T0 - timedelta(minutes=2),
    )
    states["sensor.soc"] = ("unknown", T0 - timedelta(hours=2), T0 - timedelta(hours=2))
    assert [e for e, *_ in sh.unavailable_too_long(chosen, states.get, T0, up)] == [
        "sensor.gone",
        "sensor.soc",
    ]

    # A setting is named as its own part's form words it (Mark Purcell, #2437
    # review): the same key reads differently on a Load and a Power Signal,
    # and the form's required-field marker is not part of the name.
    labels = sh._field_labels()
    assert labels[("load", "load_sensor")] == "Power sensor to learn from"
    assert labels[("power_signal", "load_sensor")] == "Sensor to forecast"

    issues = _health(unavailable_entities=out)
    assert [(i.key, i.placeholders["entity"]) for i in issues] == [
        ("configured_entity_unavailable_sensor.gone", "sensor.gone"),
        ("configured_entity_unavailable_sensor.soc", "sensor.soc"),
    ]
    # Sensors whose history Home Assistant is not keeping (nimbus-issues #63):
    # one notice that lists them, gone when the list is empty.
    kind = "sensor_history_not_recorded"
    listed = _health(not_recorded=["sensor.a", "sensor.b"])
    assert [(i.key, dict(i.placeholders)) for i in listed] == [
        (kind, {"sensors": "- `sensor.a`\n- `sensor.b`"})
    ]
    assert not _health(not_recorded=[])


def test_live_settings_are_read_from_the_number_entities(monkeypatch):
    er = sys.modules["homeassistant.helpers.entity_registry"]
    ids = {
        f"hub1_{const.CONF_SOLVER_BATTERY_CAPACITY_KWH}": "number.cap",
        f"hub1_{const.CONF_SOLVER_MAX_CHARGE_KW}": "number.charge",
    }
    monkeypatch.setattr(
        er,
        "async_get",
        lambda hass: SimpleNamespace(
            async_get_entity_id=lambda d, p, uid: ids.get(uid)
        ),
        raising=False,
    )
    states = {
        "number.cap": SimpleNamespace(state="13.5"),
        "number.charge": SimpleNamespace(state="unknown"),
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    assert sh._live_settings(hass, SimpleNamespace(entry_id="hub1")) == {
        const.CONF_SOLVER_BATTERY_CAPACITY_KWH: 13.5
    }
    monkeypatch.setattr(er, "async_get", lambda hass: 1 / 0, raising=False)
    assert sh._live_settings(hass, SimpleNamespace(entry_id="hub1")) == {}


def test_the_failed_streak_comes_from_the_solver_publisher_when_it_is_loaded(
    monkeypatch,
):
    pub = types.ModuleType("solver_publish")
    pub.failed_streak = lambda: {"count": 3}
    monkeypatch.setitem(sys.modules, "solver_publish", pub)
    monkeypatch.delitem(sys.modules, f"{sh.__package__}.solver_publish", raising=False)
    assert sh._solver_failed_streak() == {"count": 3}
    pub.failed_streak = lambda: 1 / 0
    assert sh._solver_failed_streak() is None
    monkeypatch.delitem(sys.modules, "solver_publish")
    assert sh._solver_failed_streak() is None
