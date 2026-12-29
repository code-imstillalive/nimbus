"""The daily reports published from yesterday's history (#1837).

The Nimbus-only SoC counterfactual, the efficiency backtest, and the daily
quality report: each scores a whole elapsed day once, re-pushes the same
result on every later cycle so its freshness stamp never lapses, and keeps
a history that only ever grows. Synthetic histories only.
"""

from __future__ import annotations

import logging
import sys
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

import pytest
import report_helper
import solver_shared
import solver_writer as sw
from _module_time import ModuleTime
from golden.fake_ha import FakeHA
from native_transport import use_native_fake
from solver_reports import backtest as backtest_reports
from solver_reports import counterfactual as counterfactual_reports
from solver_reports import flex as flex_reports
from solver_reports import quality as quality_reports
from solver_reports.quality import QUALITY_REPORT_SCHEMA

quality = sys.modules[sw.publish_daily_quality_report.__module__]
TZ = sw.LOCAL_TZ
NOW = datetime(2026, 8, 25, 10, 0, tzinfo=TZ)
DAY = datetime(2026, 8, 24, tzinfo=TZ)
END = DAY + timedelta(days=1)


def flat(value, step=15):
    def rows(start, end):
        out, t = [], start
        while t < end:
            out.append((t, value(t) if callable(value) else value))
            t += timedelta(minutes=step)
        return out

    return rows


def prices(cheap=0.05, expensive=0.35, hour=17):
    return flat(lambda t: expensive if t.hour >= hour else cheap)


def cfg(**kw):
    return {
        "solver_solar_power_sensor": "sensor.real_solar",
        "solver_battery_power_sensor": "sensor.real_battery",
        "solver_whole_house_cross_check_sensor": "sensor.real_load",
        "solver_battery_soc_sensor": "sensor.real_soc",
        "solver_import_price_sensor": "sensor.import_price",
        "solver_export_price_sensor": "sensor.export_price",
        "solver_battery_capacity_kwh": 50.0,
        "solver_battery_min_soc_percent": 5.0,
        "solver_battery_max_soc_percent": 100.0,
        "solver_max_charge_kw": 10.0,
        "solver_max_discharge_kw": 10.0,
        "solver_efficiency_percent": 95.0,
        "solver_charge_cost": 0.01,
        "solver_discharge_cost": 0.01,
        "solver_salvage_value": 0.1,
        "solver_grid_max_import_kw": 20.0,
        "solver_grid_max_export_kw": 20.0,
        **kw,
    }


@pytest.fixture
def ha(monkeypatch):
    """History from `series`, the published states in `states`, every post
    recorded; anything else Home Assistant would answer is refused at once."""
    site = {
        "series": {
            "sensor.real_solar": flat(0.0),
            "sensor.real_load": flat(2.0),
            "sensor.real_battery": flat(0.0),
            "sensor.real_soc": flat(50.0),
            "sensor.import_price": prices(),
            "sensor.export_price": prices(0.02, 0.10),
        },
        "states": {},
        "posts": [],
        "fetched": [],
    }

    def fetch(eid, start, end):
        site["fetched"].append(eid)
        rows = site["series"].get(eid)
        return rows(start, end) if rows else []

    def get(eid):
        if eid in site["states"]:
            return site["states"][eid]
        raise urllib.error.URLError("not found")

    monkeypatch.setattr(sw, "fetch_entity_history_range", fetch)
    monkeypatch.setattr(sw, "ha_get", get)
    monkeypatch.setattr(
        sw,
        "ha_post_state",
        lambda eid, state, attrs: site["posts"].append((eid, state, attrs)),
    )
    # Every other read finds nothing: an empty Home Assistant, in process.
    hass = use_native_fake(monkeypatch, sw, FakeHA(states={}))
    yield site
    hass.close()


# --- the Nimbus-only SoC counterfactual -------------------------------------------------------


def test_the_counterfactual_needs_its_inputs(ha):
    # test_the_counterfactual_needs_its_inputs
    for missing in [
        {"solver_solar_power_sensor": None},
        {"solver_whole_house_cross_check_sensor": None},
        {"solver_battery_soc_sensor": None},
        {"solver_battery_capacity_kwh": 0.0},
    ]:
        assert sw.compute_nimbus_only_soc_counterfactual(cfg(**missing), DAY) is None
        if "solver_solar_power_sensor" in missing:
            assert ha["fetched"] == []

    # test_the_counterfactual_needs_history_for_every_signal
    ha["series"]["sensor.real_solar"] = lambda s, e: []
    assert sw.compute_nimbus_only_soc_counterfactual(cfg(), DAY) is None


def test_a_p2p_block_sets_the_checkpoint_from_its_own_hours(ha):
    ha["series"]["sensor.real_load"] = flat(1.0)
    ha["series"]["sensor.real_soc"] = flat(80.0)
    block = cfg(
        solver_p2p_block_1_rate_kw=5.0,
        solver_p2p_block_1_start_hour=18,
        solver_p2p_block_1_end_hour=22,
        solver_p2p_bonus_price=0.3,
        solver_p2p_bonus_volume_kwh=10.0,
    )
    result = sw.compute_nimbus_only_soc_counterfactual(block, DAY)
    assert result["p2p_configured"] and result["checkpoint_hour"] == 18
    assert result["nimbus_only_soc_checkpoint_pct"] is not None
    assert result["real_soc_checkpoint_pct"] is not None
    assert result["viable_threshold_pct"] == pytest.approx(22.0, abs=0.1)


def test_the_counterfactual_splits_the_round_trip_efficiency(ha, monkeypatch):
    # test_the_counterfactual_splits_the_round_trip_efficiency
    with monkeypatch.context() as mp:
        built = []
        real = sw.elements.BatteryConfig
        mp.setattr(
            sw.elements, "BatteryConfig", lambda **kw: built.append(kw) or real(**kw)
        )
        sw.compute_nimbus_only_soc_counterfactual(
            cfg(solver_efficiency_percent=90.0), DAY
        )
        assert built and all(
            kw["charge_efficiency"]
            == kw["discharge_efficiency"]
            == pytest.approx(0.9**0.5)
            for kw in built
        )

    # --- the efficiency backtest ------------------------------------------------------------------
    # test_the_backtest_needs_its_sensors
    for missing in [
        {"solver_solar_power_sensor": None},
        {"solver_battery_power_sensor": None},
        {"solver_whole_house_cross_check_sensor": None},
    ]:
        assert sw.compute_efficiency_backtest_report(cfg(**missing), NOW) is None
        ha["series"]["sensor.real_solar"] = lambda s, e: []
        assert sw.compute_efficiency_backtest_report(cfg(), NOW) is None


# --- publishing once, re-pushing after (#289, #292) -------------------------------------------


@pytest.mark.parametrize(
    ("owner", "publish", "entity", "compute"),
    [
        (
            backtest_reports,
            backtest_reports.publish_efficiency_backtest_report,
            backtest_reports.BACKTEST_ENTITY_ID,
            "compute_efficiency_backtest_report",
        ),
        (
            counterfactual_reports,
            counterfactual_reports.publish_nimbus_only_soc_counterfactual,
            counterfactual_reports.COUNTERFACTUAL_ENTITY_ID,
            "compute_nimbus_only_soc_counterfactual",
        ),
        (
            flex_reports,
            flex_reports.publish_daily_flex_report,
            flex_reports.FLEX_REPORT_ENTITY_ID,
            "compute_daily_flex_report",
        ),
        (
            quality_reports,
            quality_reports.publish_daily_quality_report,
            sw.QUALITY_ENTITY_ID,
            "compute_daily_quality_report",
        ),
    ],
    ids=["backtest", "counterfactual", "flex", "quality"],
)
def test_a_day_already_scored_is_re_pushed_as_it_is_not_recomputed(
    ha, monkeypatch, owner, publish, entity, compute
):
    existing = {
        "state": "1.23",
        "attributes": {
            "latest_date": "2026-08-24",
            "report_schema": QUALITY_REPORT_SCHEMA,
            "history": {},
        },
    }
    ha["states"][entity] = existing
    monkeypatch.setattr(owner, compute, lambda *_a: pytest.fail("recomputed"))
    publish(cfg(), NOW)
    assert ha["posts"] == [(entity, existing["state"], existing["attributes"])]

    # #2891: a late plan let the sensor lapse, which empties it. The day is
    # still scored: what was last posted is pushed again.
    ha["posts"].clear()
    ha["states"][entity] = {"state": "unavailable", "attributes": {}}
    monkeypatch.setitem(
        solver_shared._LAST_POSTED, entity, (1.23, existing["attributes"])
    )
    publish(cfg(), NOW)
    assert ha["posts"] == [(entity, 1.23, existing["attributes"])]


def test_a_new_day_is_scored_and_published_with_its_date(ha, monkeypatch):
    # test_history_is_read_at_or_before_each_moment (#2891: found by bisection,
    # the same answer as walking the day): before, on, between, after, twice
    # the same moment, and no samples at all.
    at = [DAY + timedelta(minutes=m) for m in (10, 20, 20, 50)]
    grid = [DAY + timedelta(minutes=m) for m in (0, 10, 15, 20, 49, 50, 90, 5)]
    for pts in ([], list(zip(at, (1, 2, 3, 4), strict=True))):
        for first in (False, True):
            assert solver_shared.resample_history_nearest(
                pts, grid, default=9.0, backfill_first=first
            ) == _nearest_by_walking(pts, grid, 9.0, first)

    # test_a_new_day_is_scored_and_published_with_its_date
    ha["series"]["sensor.real_solar"] = flat(3.0)
    ha["series"]["sensor.real_load"] = flat(1.0)
    backtest_reports.publish_efficiency_backtest_report(cfg(), NOW)
    ((entity, _state, attrs),) = ha["posts"]
    assert entity == backtest_reports.BACKTEST_ENTITY_ID and "candidates" in attrs
    assert attrs["latest_date"] == "2026-08-24"

    # test_the_helper_process_scores_a_day_exactly_as_home_assistant_would
    # (#2891): every figure of every report, not only close.
    def all_three():
        return (
            backtest_reports.compute_efficiency_backtest_report(cfg(), NOW),
            quality_reports.compute_daily_quality_report(cfg(), NOW),
            counterfactual_reports.compute_nimbus_only_soc_counterfactual(cfg(), DAY),
        )

    with monkeypatch.context() as mp:
        mp.setattr(report_helper, "ENABLED", True)
        with report_helper.helper():
            mine = report_helper._SESSION.helper
            helped = all_three()
            assert mine._proc is not None and not mine._broken  # it did the work
            proc = mine._proc
            # An error of the maths itself comes back as it is.
            with pytest.raises(ValueError):
                report_helper.run(sw.elements.PeriodGrid, hours=[], start=NOW)
        assert proc.poll() is not None  # and it ended with the reports
    assert None not in helped and repr(helped) == repr(all_three())

    # test_without_a_helper_the_reports_still_come (said once), and a stop
    # leaves them unfinished rather than wrong.
    with monkeypatch.context() as mp:
        mp.setattr(report_helper, "ENABLED", True)
        mp.setattr(report_helper, "_SAID", set())
        mp.setattr(report_helper, "_CHILD", "no-such-file.py")
        with report_helper.helper():
            again = backtest_reports.compute_efficiency_backtest_report(cfg(), NOW)
        assert repr(again) == repr(helped[0])
        assert report_helper._SAID == {"unavailable"}
        with pytest.raises(report_helper.Stopped), report_helper.helper():
            report_helper.stop_all()
            all_three()

    # test_scoring_yesterday_never_holds_up_a_plan (#2891): the cycle goes on
    # at once, and while it lasts the sensors are kept up.
    with monkeypatch.context() as mp:
        busy, done, kept = threading.Event(), threading.Event(), []

        def slow(_cfg, _now):
            busy.set()
            done.wait(10)

        mp.setattr(sw, "DAILY_REPORTS_IN_BACKGROUND", True)
        mp.setattr(sw, "_publish_daily_reports", slow)
        mp.setattr(solver_shared, "repost", kept.append)
        sw._start_daily_reports(cfg(), NOW)
        assert busy.wait(10) and kept == []
        sw._start_daily_reports(cfg(), NOW)
        assert kept == list(sw.DAILY_REPORT_ENTITY_IDS) and len(set(kept)) == 4
        done.set()
        sw._daily_reports_thread.join(10)
        assert not sw._daily_reports_thread.is_alive()

    # test_an_oracle_that_cannot_solve_is_no_report_not_a_crash
    with monkeypatch.context() as mp:

        def fail(**_kw):
            raise RuntimeError("Oracle solve failed")

        mp.setattr(sw, "compute_quality_report", fail)
        assert _report(ha) is None


# --- yesterday's quality report ---------------------------------------------------------------


def _report(ha, **kw):
    ha["series"].pop("sensor.real_soc", None)
    return quality_reports.compute_daily_quality_report(
        cfg(solver_battery_soc_sensor=None, **kw), NOW
    )


@pytest.mark.parametrize(
    ("history", "dollars", "volume"),
    [
        ({"2026-08-24": {"export_cost": 12.5, "export_volume": 50.0}}, 12.5, 50.0),
        ({"2026-08-01": {}}, 0.0, 0.0),
    ],
    ids=["yesterday", "other_day_only"],
)
def test_the_p2p_settlement_is_yesterdays_own_or_nothing(ha, history, dollars, volume):
    ha["states"]["sensor.settled"] = {"attributes": {"history": history}}
    r = _report(ha, solver_p2p_settlement_history_sensor="sensor.settled")
    assert (r["real_p2p_dollars"], r["real_p2p_volume_kwh"]) == (dollars, volume)


# --- history resampling -----------------------------------------------------------------------


def _nearest_by_walking(pts, grid, default, backfill_first):
    out = []
    for gt in grid:
        val = pts[0][1] if (pts and backfill_first) else default
        for t, v in pts:
            if t > gt:
                break
            val = v
        out.append(float(val))
    return out


# --- publishing yesterday's report ------------------------------------------------------------


@pytest.fixture
def warned():
    saved = set(sw._QUALITY_REPORT_UNRELIABLE_WARNED)
    sw._QUALITY_REPORT_UNRELIABLE_WARNED.clear()
    yield
    sw._QUALITY_REPORT_UNRELIABLE_WARNED.clear()
    sw._QUALITY_REPORT_UNRELIABLE_WARNED.update(saved)


def _published_warnings(caplog):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sw._LOGGER.name):
        sw.publish_daily_quality_report(cfg(), END)
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize("shape", ["out_of_range", "disagreement"])
def test_an_unreliable_day_warns_once_naming_why(ha, warned, caplog, shape):
    if shape == "out_of_range":
        ha["series"]["sensor.real_battery"] = flat(20.0)
    else:
        ha["series"]["sensor.real_battery"] = flat(
            lambda t: 3.0 if t < DAY + timedelta(hours=3) else 0.0
        )
    first = _published_warnings(caplog)
    assert any(
        "soc_discrepancy_reliable=False" in m and f"reason={shape}" in m for m in first
    )
    assert not any(
        "soc_discrepancy_reliable=False" in m for m in _published_warnings(caplog)
    )


# --- rescoring days already in the table (#1120) ----------------------------------------------


RESCORE_NOW = datetime(2026, 9, 20, 6, 30, tzinfo=TZ)


def _entry(epr):
    return {
        "epr": epr,
        "epr_pct": round(epr * 100.0, 2),
        "j_ref": 6.0,
        "j_ach": -24.0,
        "j_star": -25.0,
        "regret_dollars": 1.0,
    }


@pytest.fixture
def rescore(ha, monkeypatch):
    seen = []
    scores = {"fn": lambda day: _entry(0.9)}

    def window(_cfg, start, end, allow_partial):
        seen.append((start, end, allow_partial))
        return scores["fn"](start.date().isoformat())

    monkeypatch.setattr(sw, "_compute_report_for_window", window)
    monkeypatch.setattr(sw, "_nimbus_version", lambda: "0.94.396")

    def run(days, existing=None, **kw):
        ha["states"][sw.QUALITY_ENTITY_ID] = (
            existing
            if existing is not None
            else {"state": "94.81", "attributes": {"latest_date": None, "history": {}}}
        )
        ha["posts"].clear()
        result = sw.rescore_quality_history({}, RESCORE_NOW, days)
        return result, (ha["posts"][-1] if ha["posts"] else None)

    run.seen, run.scores = seen, scores
    return run


def test_the_day_count_is_bounded(ha, rescore):
    # test_the_day_count_is_bounded
    for bad in [0, -1, sw._RESCORE_MAX_DAYS + 1]:
        with pytest.raises(ValueError):
            sw.rescore_quality_history({}, RESCORE_NOW, bad)

    # test_one_bad_day_is_skipped_with_its_reason_and_the_rest_still_publish
    def score(day):
        if day == "2026-09-18":
            raise RuntimeError("oracle infeasible")
        return None if day == "2026-09-17" else _entry(0.9)

    rescore.scores["fn"] = score
    result, (_e, _s, attrs) = rescore(3)
    assert (result["rescored_count"], result["skipped_count"]) == (1, 2)
    reasons = {s["date"]: s["reason"] for s in result["skipped"]}
    assert (
        "RuntimeError" in reasons["2026-09-18"]
        and "oracle infeasible" in reasons["2026-09-18"]
    )
    assert "no usable real history" in reasons["2026-09-17"]
    assert "2026-09-19" in attrs["history"]
    rescore.scores["fn"] = lambda day: None
    result, post = rescore(3)
    assert result["rescored_count"] == 0 and not result["published"] and post is None

    # test_rescoring_the_published_day_moves_the_headline_and_an_older_day_does_not
    rescore.scores["fn"] = lambda day: _entry(0.9481)
    _r, (_e, state, attrs) = rescore(
        1,
        {
            "state": "106.43",
            "attributes": {
                "latest_date": "2026-09-19",
                "history": {"2026-09-19": {"epr": 1.064}},
            },
        },
    )
    assert state == 94.81 and attrs["epr"] == pytest.approx(0.9481)
    assert (attrs["j_star"], attrs["regret_dollars"]) == (
        pytest.approx(-25.0),
        pytest.approx(1.0),
    )
    rescore.scores["fn"] = lambda day: _entry(0.5) if day == "2026-09-17" else None
    old = {
        "state": "106.43",
        "attributes": {
            "latest_date": "2026-09-19",
            "epr": 1.064,
            "history": {"2026-09-17": {"epr": 0.2}},
        },
    }
    _r, (_e, state, attrs) = rescore(3, old)
    assert (state, attrs["epr"], attrs["history"]["2026-09-17"]["epr"]) == (
        "106.43",
        1.064,
        0.5,
    )
    # ...and that older day is handed to the archive, whole (nimbus #2911).
    import custom_components.nimbus_load.quality_history_store as archive

    archive._RESCORED.clear()
    rescore(3, old)
    assert list(archive._RESCORED) == ["2026-09-17"]
    day, record = archive.build_quality_capture(
        archive._RESCORED.pop("2026-09-17"), captured_at="t"
    )
    assert (day, record["epr"], record["provisional"]) == ("2026-09-17", 0.5, False)


# --- the history never shrinks on a degraded read (#1248) -------------------------------------


def _row(epr):
    return {
        "epr": epr,
        "j_ref": 1.0,
        "j_ach": -1.0,
        "j_star": -2.0,
        "regret_dollars": 1.0,
    }


@pytest.fixture
def native(monkeypatch):
    monkeypatch.setattr(sw, "_LAST_KNOWN_QUALITY_HISTORY", {})
    monkeypatch.setattr(sw.NATIVE, "hass", object())
    yield
    sw._LAST_KNOWN_QUALITY_HISTORY = {}


def _carry(prior, day, epr, read="ok"):
    return sw._carry_forward_quality_history(
        prior_attrs={} if prior is None else {"history": prior},
        day_key=day,
        day_entry=_row(epr),
        prior_read=read,
    )


TEN = {f"2026-09-{d:02d}": _row(90.0 + d) for d in range(16, 26)}


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("read", "cached", "rows", "warning"),
    [
        ("absent", TEN, 1, None),  # a 404: a real first publish, whatever is cached
        ("unavailable", {}, 1, "rescore_history"),  # it existed and its rows are gone
        ("unreachable", {}, 1, None),  # says nothing about whether rows existed
        ("unavailable", {"2026-09-26": _row(55.0)}, 1, None),  # nothing to rescue
        (
            "unreachable",
            {"2026-09-24": _row(87.3), "2026-09-25": _row(68.9)},
            3,
            "recovering the 2 earlier row(s)",
        ),
        ("ok", {}, 1, None),
    ],
    ids=[
        "first_publish",
        "unavailable_uncached",
        "unreachable_uncached",
        "nothing_to_rescue",
        "unreachable_recovers",
        "fresh_install",
    ],
)
def test_how_an_empty_read_is_classified(native, caplog, read, cached, rows, warning):
    if cached:
        _carry(dict(cached), max(cached), 1.0)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sw._LOGGER.name):
        out = _carry(None if read != "ok" else {}, "2026-09-26", 55.0, read=read)
    assert len(out) == rows
    found = _warnings(caplog)
    if warning:
        assert any(warning in m for m in found)
        if warning == "rescore_history":
            assert any("not retrievable" in m for m in found)
    else:
        assert found == []


def test_the_ordinary_paths_grow_rewrite_and_skip_a_malformed_row_quietly(
    native, caplog, ha, held
):
    # test_the_ordinary_paths_grow_rewrite_and_skip_a_malformed_row_quietly
    caplog.clear()
    two = {"2026-09-24": _row(87.3), "2026-09-25": _row(21.11)}
    assert len(_carry(two, "2026-09-26", 55.0)) == 3
    rewritten = _carry(two, "2026-09-25", 68.9)
    assert len(rewritten) == 2 and rewritten["2026-09-25"]["epr"] == 68.9
    with caplog.at_level(logging.WARNING, logger=sw._LOGGER.name):
        out = _carry(
            {"2026-09-24": _row(87.3), "bad": "not a dict", 42: {"epr": 1}},
            "2026-09-25",
            68.9,
        )
    assert (
        {"2026-09-24", "2026-09-25"} <= set(out)
        and "bad" not in out
        and _warnings(caplog) == []
    )

    # test_a_day_the_table_lost_comes_back_from_the_archive (Forgejo
    # nimbus-issues #34: 3 rows on a site whose archive keeps 120 days)
    archive = {
        "2026-09-20": {
            "epr": 0.5,
            "j_ref": 1.0,
            "j_ach": -1.0,
            "j_star": -2.0,
            "regret_dollars": 1.0,
            "epr_reliable": False,
            "epr_reason": "grid_meter_disagrees",
            "nimbus_version": "0.1.0",
            "provisional": False,
        },
        "2026-09-24": {"epr": 0.1, "regret_dollars": 9.0},
        "2026-09-23": {"captured_at": "only metadata"},
    }
    sys.modules["quality_history_store"] = type(sys)("quality_history_store")
    sys.modules["quality_history_store"].cached_records = lambda: archive
    try:
        out = _carry(two, "2026-09-26", 55.0)
    finally:
        del sys.modules["quality_history_store"]
    assert set(out) == {"2026-09-20", "2026-09-24", "2026-09-25", "2026-09-26"}
    assert out["2026-09-24"] == two["2026-09-24"]  # a row already there stays
    assert out["2026-09-20"]["regret_dollars"] == 1.0
    assert out["2026-09-20"]["r"] == "m" and out["2026-09-20"]["v"] == "0.1.0"
    assert "p" not in out["2026-09-20"]
    assert len(_carry(two, "2026-09-26", 55.0)) == 3  # no archive, nothing added

    # test_the_cap_holds_after_recovery_and_the_cache_is_a_trimmed_copy
    cap = sw._QUALITY_HISTORY_MAX_DAYS
    full = {
        (date(2026, 1, 1) + timedelta(days=i)).isoformat(): _row(float(i))
        for i in range(cap)
    }
    out = _carry(full, "2026-12-31", 99.0)
    assert len(out) == cap and "2026-12-31" in out and "2026-01-01" not in out
    assert (
        len(sw._LAST_KNOWN_QUALITY_HISTORY) == cap
        and "2026-01-01" not in sw._LAST_KNOWN_QUALITY_HISTORY
    )
    assert len(_carry(None, "2027-01-01", 88.0, read="unavailable")) == cap
    out.clear()
    assert len(sw._LAST_KNOWN_QUALITY_HISTORY) == cap

    # test_nothing_is_held_without_a_genuine_dated_score
    caplog.clear()
    for existing in [
        {"state": "unavailable", "attributes": {"latest_date": "2026-09-28"}},
        {"state": 50.0, "attributes": {}},
    ]:
        caplog.clear()
        posts, _w = _hold(ha, caplog, existing)
        assert posts == []


# --- the last good score is held over an unscoreable new day (#1463) --------------------------


@pytest.fixture
def held(ha, monkeypatch):
    quality._QUALITY_HOLD_WARNED.clear()
    monkeypatch.setattr(
        quality_reports, "compute_daily_quality_report", lambda *_a: None
    )
    yield
    quality._QUALITY_HOLD_WARNED.clear()


def _hold(ha, caplog, existing):
    ha["states"][sw.QUALITY_ENTITY_ID] = existing
    ha["posts"].clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=sw._LOGGER.name):
        sw.publish_daily_quality_report({}, datetime(2026, 9, 30, 0, 5, tzinfo=TZ))
    return ha["posts"], _warnings(caplog)


# --- a day scored by an older release is rescored once (#1496) --------------------------------


@pytest.fixture
def schema(ha, monkeypatch):
    quality._SCHEMA_RESCORE_TRIED.clear()
    computed = []
    clock = {"t": 1000.0}
    monkeypatch.setattr(
        quality_reports, "compute_daily_quality_report", lambda *_a: computed.append(1)
    )
    monkeypatch.setattr(quality, "time", ModuleTime(lambda: clock["t"]))

    def run(**attrs):
        base = {
            "latest_date": "2026-09-30",
            "real_p2p_settlement_status": "no_sensor_configured",
            "generated_at": "x",
            **attrs,
        }
        ha["states"][sw.QUALITY_ENTITY_ID] = {"state": 76.78, "attributes": base}
        computed.clear()
        ha["posts"].clear()
        sw.publish_daily_quality_report({}, datetime(2026, 10, 1, 10, 0, tzinfo=TZ))
        return len(computed), len(ha["posts"])

    run.clock = clock
    yield run
    quality._SCHEMA_RESCORE_TRIED.clear()


@pytest.mark.parametrize(
    ("stamp", "rescored"),
    [(None, 1), ("garbage", 1), ("current", 0)],
    ids=["pre_stamp", "unreadable", "current"],
)
def test_an_older_or_unreadable_schema_is_rescored_a_current_one_is_not(
    schema, stamp, rescored
):
    attrs = (
        {}
        if stamp is None
        else {
            "report_schema": quality.QUALITY_REPORT_SCHEMA
            if stamp == "current"
            else stamp
        }
    )
    computed, posts = schema(**attrs)
    assert computed == rescored
    if not rescored:
        assert posts == 1


def test_a_failed_rescore_waits_out_its_backoff_before_trying_again(schema):
    schema()
    schema.clock["t"] += 17
    assert schema() == (0, 1)  # held, not re-solved every cycle
    schema.clock["t"] += quality._SCHEMA_RESCORE_RETRY_SECONDS
    assert schema()[0] == 1


# --- a provisional score is rescored once its settlement can land (#1082) ---------------------


PROV_NOW = datetime(2026, 9, 17, 21, 30, tzinfo=TZ)


def _prov(status, minutes_ago=180, **over):
    return {
        "latest_date": "2026-09-16",
        "real_p2p_settlement_status": status,
        "generated_at": (PROV_NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "report_schema": QUALITY_REPORT_SCHEMA,
        **over,
    }


@pytest.mark.parametrize(
    ("status", "minutes_ago", "recomputed"),
    [
        ("applied", 180, False),
        ("no_settlement_entry_for_this_date", 180, True),
        ("no_settlement_entry_for_this_date", 5, False),
    ],
    ids=["settled", "unsettled", "unsettled_recently"],
)
def test_the_publisher_falls_through_to_a_rescore_only_when_due(
    ha, monkeypatch, status, minutes_ago, recomputed
):
    calls = []
    ha["states"][sw.QUALITY_ENTITY_ID] = {
        "state": "90.6",
        "attributes": _prov(status, minutes_ago=minutes_ago),
    }
    monkeypatch.setattr(solver_shared, "resolve_real_entity_id", lambda e: e)
    monkeypatch.setattr(
        quality_reports, "compute_daily_quality_report", lambda *_a: calls.append(1)
    )
    sw.publish_daily_quality_report({}, PROV_NOW)
    assert bool(calls) is recomputed
    if not recomputed:
        assert len(ha["posts"]) == 1


# --- the report always publishes its unit and state class -------------------------------------


# --- the day-ahead verdict is kept in the history row (#937) ----------------------------------


def test_the_row_field_is_one_character_and_its_own(ha, monkeypatch):
    # test_the_row_field_is_one_character_and_its_own
    # test_the_row_field_is_one_character_and_its_own
    field = sw._QUALITY_HISTORY_FORECAST_VALUE_ADD_FIELD
    taken = {
        sw._QUALITY_HISTORY_VERSION_FIELD,
        sw._QUALITY_HISTORY_RELIABILITY_FIELD,
        sw._QUALITY_HISTORY_PROVISIONAL_FIELD,
        *sw._QUALITY_HISTORY_FIELDS,
    }
    assert len(field) == 1 and field not in taken

    # test_only_a_real_verdict_is_recorded_never_a_made_up_zero
    for entry, expected in [
        (
            {
                "forecast_regret_reason": None,
                "forecast_regret_nimbus_value_add_dollars": -0.71234567,
            },
            -0.7123,
        ),
        *[
            (
                {
                    "forecast_regret_reason": reason,
                    "forecast_regret_nimbus_value_add_dollars": -1.5,
                },
                None,
            )
            for reason in (
                "native_only",
                "no_forecast_snapshot_for_this_day",
                "snapshot_unusable_for_this_grid",
                "previous_day_history_unavailable",
                "no_persistence_baseline",
                "decomposition_solve_failed",
            )
        ],
        *[
            (
                {
                    "forecast_regret_reason": None,
                    "forecast_regret_nimbus_value_add_dollars": bad,
                },
                None,
            )
            for bad in (None, "sideways", float("nan"), float("inf"), True)
        ],
        ({"forecast_regret_reason": None}, None),
        ({"epr": 0.9}, None),  # an older release's entry
    ]:
        got = sw._day_ahead_value_add_for_history(entry)
        assert got == (pytest.approx(expected) if expected is not None else None)

    # test_the_trailing_record_is_read_from_this_installs_own_report
    with monkeypatch.context() as mp:
        seen = []
        mp.setattr(
            solver_shared,
            "resolve_real_entity_id",
            lambda e: seen.append(e) or "sensor.own_report",
        )
        ha["states"]["sensor.own_report"] = {
            "attributes": {
                "history": {
                    "2026-09-11": {"epr": 0.9, "f": -0.5224},
                    "2026-09-12": {"epr": 0.9, "f": 0.32},
                    "2026-09-13": {"epr": 0.9},
                    "2026-09-14": "not a row",
                    17: {"f": -9.9},
                    "2026-09-15": {"f": "sideways"},
                    "2026-09-16": {"f": True},
                }
            }
        }
        assert sw.read_day_ahead_value_add_history() == {
            "2026-09-11": -0.5224,
            "2026-09-12": 0.32,
        }
        assert seen == [sw.QUALITY_ENTITY_ID]

    # test_a_missing_history_is_no_record
    with monkeypatch.context() as mp:
        for attrs in [{}, {"history": None}, {"history": []}, {"history": "x"}]:
            with mp.context() as mp:
                mp.setattr(solver_shared, "resolve_real_entity_id", lambda e: e)
                ha["states"][sw.QUALITY_ENTITY_ID] = {"attributes": attrs}
                assert sw.read_day_ahead_value_add_history() == {}


@pytest.mark.parametrize(
    "exc", [urllib.error.URLError("down"), TimeoutError(), OSError("refused")]
)
def test_an_unreachable_home_assistant_is_no_record(monkeypatch, exc):
    def boom(_e):
        raise exc

    monkeypatch.setattr(solver_shared, "resolve_real_entity_id", lambda e: e)
    monkeypatch.setattr(sw, "ha_get", boom)
    assert sw.read_day_ahead_value_add_history() == {}


# --- the row being written says which release scored it (#1120) ------------------------------


@pytest.fixture
def version():
    real = sw._nimbus_version
    real.cache_clear()
    yield
    real.cache_clear()


def test_no_version_costs_the_row_nothing(version, monkeypatch):
    monkeypatch.setattr(sw, "_nimbus_version", lambda: None)
    out = sw._carry_forward_quality_history({}, "2026-09-18", _row(90.0))
    assert "v" not in out["2026-09-18"] and out["2026-09-18"]["epr"] == 90.0


@pytest.mark.parametrize(
    "manifest",
    [OSError("boom"), "{not json", '{"domain": "nimbus_load"}', '{"version": 94}'],
    ids=["unreadable", "malformed", "no_version", "not_a_string"],
)
def test_a_manifest_that_cannot_say_reads_as_no_version(version, monkeypatch, manifest):
    import builtins
    import io

    def fake_open(*_a, **_k):
        if isinstance(manifest, Exception):
            raise manifest
        return io.StringIO(manifest)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert sw._nimbus_version() is None


# --- a row scored before its settlement says it is waiting (#1200) ----------------------------


def _scored(status):
    entry = _row(90.0)
    if status is not None:
        entry["real_p2p_settlement_status"] = status
    return entry


SETTLED = {"solver_p2p_settlement_history_sensor": "sensor.settlement"}


def test_a_named_rescore_solves_only_the_day_named(monkeypatch, ha, caplog):
    # test_a_named_rescore_solves_only_the_day_named
    with monkeypatch.context() as mp:
        for only, scored in [
            ({"2026-09-21"}, ["2026-09-21"]),
            (None, ["2026-09-24", "2026-09-23", "2026-09-22"]),
        ]:
            with mp.context() as mp:
                seen = []

                def window(_cfg, start, _end, allow_partial):
                    seen.append(start.date().isoformat())  # noqa: B023
                    return _scored("applied")

                mp.setattr(sw, "ha_get", lambda _e: {"attributes": {}, "state": "90"})
                mp.setattr(sw, "_compute_report_for_window", window)
                mp.setattr(sw, "ha_post_state", lambda *_a, **_k: None)
                now = datetime(2026, 9, 25, 10, 0, tzinfo=TZ)
                if only is None:
                    sw.rescore_quality_history({}, now, 3)
                else:
                    sw.rescore_quality_history({}, now, 10, only_dates=only)
                assert seen == scored

    # --- a day whose EPR denominator is unusable warns once (#1089) ------------------------------
    # test_an_unusable_denominator_is_warned_about_once_for_the_day
    caplog.clear()
    with monkeypatch.context() as mp:
        mp.setattr(sw, "_QUALITY_REPORT_EPR_DENOMINATOR_WARNED", set())
        real = sw._compute_report_for_window

        def flagged(*a, **k):
            entry = real(*a, **k)
            return {**entry, "epr_denominator_reason": "oracle_not_better_than_idle"}

        mp.setattr(sw, "_compute_report_for_window", flagged)
        first = [m for m in _published_warnings(caplog) if "DENOMINATOR" in m]
        assert len(first) == 1 and "oracle_not_better_than_idle" in first[0]
        assert DAY.date().isoformat() in first[0]
        ha["states"].pop(sw.QUALITY_ENTITY_ID, None)
        assert not [m for m in _published_warnings(caplog) if "DENOMINATOR" in m]

    # test_a_re_scored_day_without_a_snapshot_keeps_its_earlier_verdict_and_only_that: #937: a day scored once with its snapshot and re-pushed by a cycle
    field = sw._QUALITY_HISTORY_FORECAST_VALUE_ADD_FIELD
    prior = {"history": {"2026-09-12": {**_row(90.0), field: -0.5224}}}
    entry = {
        **_row(91.0),
        "forecast_regret_reason": "no_forecast_snapshot_for_this_day",
        "forecast_regret_load_level_error_dollars": 1.0,
        "forecast_regret_load_shape_error_dollars": 1.0,
        "forecast_regret_solar_error_dollars": 1.0,
    }
    row = sw._carry_forward_quality_history(prior, "2026-09-12", entry)["2026-09-12"]
    assert row[field] == -0.5224
    assert not {k for k in row if k.startswith("forecast_regret_")}
