"""solver_writer's checks on what it reads and what it scores (#1837).

The load-forecast attribute parser (every shape a household's sensor can
take), the once-only misconfiguration notification, the EPR reliability
verdicts and codes, and the provisional-day repair. Covers what lived in
#1200, #1465, #1570, #1643, #1825 and the load-forecast validation files.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import solver_shared
import solver_writer as sw
from golden.fake_ha import FakeHA
from native_transport import use_native_fake
from solver_inputs import load as load_inputs
from solver_reports import quality as quality_reports

T0 = datetime(2026, 9, 20, 6, 0, tzinfo=UTC)


@pytest.fixture
def ha(monkeypatch):
    fake = FakeHA(states={})
    hass = use_native_fake(monkeypatch, sw, fake)
    yield fake
    hass.close()


# --- the load forecast's attributes -------------------------------------------


def _pt(i, value, **extra):
    return {
        "time": (T0 + timedelta(minutes=30 * i)).isoformat(),
        "value": value,
        **extra,
    }


def test_a_canonical_forecast_is_read_in_kw_with_its_bands(ha, monkeypatch, tmp_path):
    # test_a_canonical_forecast_is_read_in_kw_with_its_bands
    # test_a_canonical_forecast_is_read_in_kw_with_its_bands
    attrs = {
        "unit_of_measurement": "W",
        "forecast": [
            _pt(0, 1500, lower=1000, upper=2000),
            _pt(1, "2500"),
            {"time": "nope", "value": 1},
            {"time": _pt(2, 1)["time"]},
            "junk",
        ],
    }
    points, bands, error = load_inputs._validate_and_parse_load_forecast_attrs(
        "sensor.load", attrs
    )
    assert error is None and bands is True
    assert points == [
        {
            "time": attrs["forecast"][0]["time"],
            "value": 1.5,
            "lower": 1000,
            "upper": 2000,
        },
        {"time": attrs["forecast"][1]["time"], "value": 2.5},
    ]

    # test_an_unusable_forecast_is_refused_with_a_reason_a_household_can_act_on
    for attrs, says in [
        (
            {"forecast": [], "model_trained_at": None},
            "never completed a training cycle",
        ),
        (
            {"forecast": [], "model_trained_at": "x", "training_points": 0},
            "never completed",
        ),
        (
            {"forecast": [], "model_trained_at": "x", "training_points": 9},
            "first few days",
        ),
        ({"forecast": []}, "first few days"),
        ({"other": [1], "forecast": "x"}, "list-valued attributes present: ['other']"),
        ({}, "present: none"),
        (
            {"scheduled_forecast": [{"date": "x", "elsewhere": 1}]},
            "no usable 'forecast'",
        ),
        (
            {"forecast": [{"time": "x", "value": 1}]},
            "none parsed cleanly under keys 'time'/'value'",
        ),
        (
            {"unit_of_measurement": "kWh", "forecast": [_pt(0, 1)]},
            "'kWh', which is not a power unit",
        ),
        ({"unit_of_measurement": "A", "forecast": [_pt(0, 1)]}, "not a power unit"),
    ]:
        points, bands, error = load_inputs._validate_and_parse_load_forecast_attrs(
            "sensor.load", attrs
        )
        assert points is None and bands is False
        assert says in error

    # --- the misconfiguration notification -----------------------------------------
    # test_the_load_forecast_error_notifies_once_per_error_then_clears
    tmp_1 = (
        tmp_path / "test_the_load_forecast_error_notifies_once_per_error_then_clears"
    )
    tmp_1.mkdir()
    with monkeypatch.context() as mp:
        marker = tmp_1 / "notified.txt"
        mp.setattr(sw, "LOAD_FORECAST_ERROR_NOTIFIED_PATH", str(marker))
        load_inputs._notify_load_forecast_error_once("first problem")
        load_inputs._notify_load_forecast_error_once("first problem")
        load_inputs._notify_load_forecast_error_once(
            "same problem, new words", error_key="first problem"
        )
        assert len(ha.service_calls) == 1
        call = ha.service_calls[0]
        assert (call["domain"], call["service"]) == (
            "persistent_notification",
            "create",
        )
        assert call["data"]["notification_id"] == "nimbus_solver_load_forecast_error"
        assert call["data"]["message"].startswith("first problem\n\n")
        load_inputs._notify_load_forecast_error_once("second problem")
        assert len(ha.service_calls) == 2 and marker.read_text() == "second problem"
        load_inputs._clear_load_forecast_error_notification_if_needed()
        assert ha.service_calls[-1]["service"] == "dismiss" and not marker.exists()
        load_inputs._clear_load_forecast_error_notification_if_needed()
        assert len(ha.service_calls) == 3  # nothing left to dismiss

    # test_a_failing_notification_never_fails_the_solve
    tmp_2 = tmp_path / "test_a_failing_notification_never_fails_the_solve"
    tmp_2.mkdir()
    with monkeypatch.context() as mp:
        mp.setattr(sw, "LOAD_FORECAST_ERROR_NOTIFIED_PATH", str(tmp_2 / "no" / "dir"))

        def boom(*_a):
            raise OSError("down")

        mp.setattr(solver_shared, "ha_call_service", boom)
        load_inputs._notify_load_forecast_error_once("x")
        (tmp_2 / "no").mkdir()
        (tmp_2 / "no" / "dir").write_text("old")
        load_inputs._clear_load_forecast_error_notification_if_needed()
        assert (tmp_2 / "no" / "dir").exists()

    # test_a_score_is_reliable_only_when_every_part_is
    # test_a_score_is_reliable_only_when_every_part_is
    for kwargs, out in [
        ({"soc": True, "regret": True}, True),
        ({"soc": False, "regret": True}, False),
        ({"soc": None, "regret": True}, None),
        ({"soc": True, "regret": False}, False),
        ({"soc": None, "regret": False}, False),
        ({"soc": True, "regret": True, "denominator": "zero"}, False),
        ({"soc": True, "regret": True, "stale": True}, False),
        ({"soc": True, "regret": True, "stale": "yes"}, True),
        ({"soc": True, "regret": True, "meter": "disagrees"}, False),
        ({"soc": True, "regret": True, "meter": "agrees"}, True),
    ]:
        got = quality_reports._epr_reliability(
            kwargs["soc"],
            kwargs["regret"],
            kwargs.get("denominator"),
            kwargs.get("meter"),
            kwargs.get("stale", False),
        )
        assert got is out

    # test_regret_names_why_its_dollars_cannot_be_read (Forgejo nimbus-issues
    # #34: regret_reliable stayed true on a day the meter disagreed by 30 kWh)
    ok = {"regret_reliable": True}
    for args, want in [
        ((ok, True, None, "agrees", False), None),
        ((ok, None, None, "not_checked", False), None),
        ((ok, True, None, "disagrees", False), "grid_meter_disagrees"),
        ((ok, False, "achieved_soc_low", "agrees", False), "achieved_soc_low"),
        ((ok, False, None, "agrees", False), "achieved_soc_disagrees"),
        ((ok, False, None, "disagrees", False), "achieved_soc_disagrees"),
        ((ok, True, None, "disagrees", True), "price_source_stale"),
        (
            (
                {"regret_reliable": False, "epr_reason": "oracle_beaten"},
                True,
                None,
                "agrees",
                False,
            ),
            "oracle_beaten",
        ),
        (({"regret_reliable": False}, True, None, "agrees", False), "oracle_beaten"),
    ]:
        assert quality_reports._regret_reason(*args) == want, args

    # test_each_stored_day_carries_the_first_reason_it_cannot_be_trusted
    for entry, code in [
        ({}, None),
        ({"epr_reliable": True}, "y"),
        ({"epr_reliable": None}, "u"),
        (
            {
                "epr_reliable": False,
                "price_stale_unusable": True,
                "regret_reliable": False,
            },
            "f",
        ),
        (
            {
                "epr_reliable": False,
                "regret_reliable": False,
                "epr_denominator_reason": "z",
            },
            "o",
        ),
        (
            {
                "epr_reliable": False,
                "epr_denominator_reason": "z",
                "epr_reason": "achieved_soc_x",
            },
            "d",
        ),
        ({"epr_reliable": False, "epr_reason": "achieved_soc_unverifiable"}, "s"),
        ({"epr_reliable": False, "soc_discrepancy_reliable": False}, "s"),
        ({"epr_reliable": False, "epr_reason": "grid_meter_disagrees"}, "m"),
        ({"epr_reliable": False, "meter_reconciliation": {"status": "disagrees"}}, "m"),
        ({"epr_reliable": False, "meter_reconciliation": {"status": "agrees"}}, "?"),
        ({"epr_reliable": False}, "?"),
    ]:
        assert quality_reports._epr_reliability_code(entry) == code

    # test_the_oldest_provisional_day_whose_settlement_has_landed_is_rescored
    with monkeypatch.context() as mp:
        rescored = []
        mp.setattr(
            sw,
            "rescore_quality_history",
            lambda cfg, now, back, only_dates: (
                rescored.append((back, only_dates)) or {"ok": 1}
            ),
        )
        ha.states[sw.QUALITY_ENTITY_ID] = _quality(
            {
                "2026-09-24": {"p": 1},  # the latest day: still being scored
                "2026-09-23": {"p": 1},
                "2026-09-22": {"p": 1},
                "2026-09-21": {"x": 1},  # final
                "2026-08-01": {"p": 1},  # too old to re-score
                "garbage": {"p": 1},
                "2026-09-20": "not a row",
            }
        )
        ha.states["sensor.settled"] = {
            "state": "1",
            "attributes": {
                "history": {"2026-09-22": {}, "2026-09-23": {}, "2026-08-01": {}}
            },
        }
        out = sw.repair_provisional_quality_history(CFG, NOW)
        # One per cycle, oldest first.
        assert out == {"repaired": [{"date": "2026-09-22", "summary": {"ok": 1}}]}
        assert rescored == [(3, {"2026-09-22"})]

    # test_delivery_limits_compare_the_home_battery_with_its_own_plan
    # (Forgejo nimbus-issues #34): on a site with battery participants the plan
    # sensor's current_battery_kw is the fleet's, so the check reads the home
    # battery's own planned-power sensor; a home-battery-only site has none.
    assert (
        quality_reports._home_planned_power_entity()
        == quality_reports.FLEET_PLANNED_POWER_ENTITY
    )
    ha.states[quality_reports.HOME_PLANNED_POWER_ENTITY] = {
        "state": "-4.2",
        "attributes": {"battery_name": "home"},
    }
    assert (
        quality_reports._home_planned_power_entity()
        == quality_reports.HOME_PLANNED_POWER_ENTITY
    )


# --- how far a day's score can be trusted -----------------------------------------


# --- re-scoring a day scored before its settlement landed -------------------------

NOW = datetime(2026, 9, 25, 2, 0, tzinfo=UTC)
CFG = {"solver_p2p_settlement_history_sensor": "sensor.settled"}


def _quality(history, latest="2026-09-24"):
    return {"state": "1", "attributes": {"history": history, "latest_date": latest}}


@pytest.mark.parametrize(
    ("quality", "settled", "cfg"),
    [
        (None, None, CFG),
        ({"state": "1", "attributes": {"history": []}}, None, CFG),
        (_quality({"2026-09-23": {"p": 1}}), None, CFG),
        (_quality({"2026-09-23": {"p": 1}}), {"state": "1", "attributes": {}}, CFG),
        (
            _quality({"2026-09-23": {"p": 1}}),
            {"state": "1", "attributes": {"history": {}}},
            CFG,
        ),
        (
            _quality({"2026-09-23": {"p": 1}}),
            {"state": "1", "attributes": {"history": {"2026-09-23": 1}}},
            {},
        ),
        (
            _quality({"2026-09-25": {"p": 1}}),
            {"state": "1", "attributes": {"history": {"2026-09-25": 1}}},
            CFG,
        ),
    ],
    ids=[
        "no_report",
        "no_history",
        "no_settlement",
        "settlement_without_history",
        "not_settled",
        "no_sensor",
        "today",
    ],
)
def test_nothing_is_rescored_without_a_landed_settlement_for_a_past_day(
    ha, monkeypatch, quality, settled, cfg
):
    monkeypatch.setattr(
        sw, "rescore_quality_history", lambda *a, **k: pytest.fail("rescored")
    )
    if quality is not None:
        ha.states[sw.QUALITY_ENTITY_ID] = quality
    if settled is not None:
        ha.states["sensor.settled"] = settled
    assert sw.repair_provisional_quality_history(cfg, NOW) is None
