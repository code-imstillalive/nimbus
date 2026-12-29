"""A forecast priced past the configured source's own rows counts for more the
closer it gets (#2534, household decision 13 Nov 2026). Synthetic values only.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from solver import price_whatif as whatif
from solver.elements import (
    BatteryConfig,
    GridConfig,
    LoadConfig,
    PeriodGrid,
    SolarConfig,
)
from solver_inputs import price_error_history as peh
from solver_inputs import price_learning as learning
from solver_inputs import price_trust as pt
from solver_inputs.price_lessons import PriceLessons

NOW = datetime(2026, 11, 13, 7, 0, tzinfo=UTC)


def _slot(t: datetime) -> int:
    return t.hour * 12 + t.minute // 5


def test_a_forecast_counts_for_more_the_closer_it_gets(tmp_path, monkeypatch):
    typical = {s: 0.30 for s in range(288)}
    spread = {s: 0.05 for s in range(288)}
    times = [
        NOW + timedelta(minutes=30),
        NOW + timedelta(hours=6),
        NOW + timedelta(hours=27),
    ]
    spike = [1.28] * 3
    kw = {
        "typical": typical,
        "spread": spread,
        "threshold": 0.85,
        "buckets": peh.LEAD_BUCKETS,
        "bucket_5min": _slot,
    }

    # No graded spikes yet: the lead prior alone. Close, nearly the whole
    # spike; six hours, half of it; a day out, under a fifth.
    out, w = pt.apply(spike, ["secondary"] * 3, times, NOW, side_summary={}, **kw)
    assert w[0] > 0.9 and abs(w[1] - 0.5) < 1e-9 and w[2] < 0.2
    assert out[0] > out[1] > out[2] > 0.30
    assert abs(out[1] - (0.30 + 0.5 * (1.28 - 0.30))) < 1e-9
    # The same for a stale primary priced from AEMO, and for the extension.
    assert (
        pt.apply(spike, ["aemo_fallback"] * 3, times, NOW, side_summary={}, **kw)[1]
        == w
    )
    assert pt.apply(spike, ["fallback"] * 3, times, NOW, side_summary={}, **kw)[1] == w

    # The source's own rows, the settled block and live consolidation are
    # never touched.
    for label in ("primary", "consolidated"):
        same, none = pt.apply(spike, [label] * 3, times, NOW, side_summary={}, **kw)
        assert same == spike and none == [None] * 3

    # Measured: forecast spikes at a day out that all missed pull the weight
    # down; ones that all settled as spikes push it up.
    missed = {"secondary_3": {">24 h": {"spike": [0, 20, 0, 0.05]}}}
    hit = {"secondary_3": {">24 h": {"spike": [20, 0, 0, 0.95]}}}
    assert (
        pt.apply(spike, ["secondary"] * 3, times, NOW, side_summary=missed, **kw)[1][2]
        < w[2]
    )
    assert (
        pt.apply(spike, ["secondary"] * 3, times, NOW, side_summary=hit, **kw)[1][2]
        > 0.9
    )

    # Below the threshold: unchanged until the source's error has been
    # measured; a wide measured miss moves it towards the usual price.
    normal = [0.60] * 3
    assert (
        pt.apply(normal, ["secondary"] * 3, times, NOW, side_summary={}, **kw)[0]
        == normal
    )
    wide = {
        "secondary_3": {
            b[0]: {"below": [100, 5, -0.30, 0.0, 0.30]} for b in peh.LEAD_BUCKETS
        }
    }
    moved, wn = pt.apply(normal, ["secondary"] * 3, times, NOW, side_summary=wide, **kw)
    assert all(0.30 < v < 0.60 for v in moved) and all(
        x is not None and x < 1 for x in wn
    )

    # No usual price for that time of day: left as it is.
    kw_none = {**kw, "typical": {}}
    assert (
        pt.apply(spike, ["secondary"] * 3, times, NOW, side_summary={}, **kw_none)[0]
        == spike
    )

    # The usual price is the median at each 5-minute of day.
    hist = [
        (NOW + timedelta(days=d), v) for d, v in enumerate([0.2, 0.4, 0.3, 9.0, 0.25])
    ]
    typ, spr = pt.typical_and_spread(hist, _slot)
    assert typ[_slot(NOW)] == 0.3 and spr[_slot(NOW)] > 0

    # test_what_the_homes_own_forecasts_teach (household, 27 Dec 2026)
    zone = timezone(timedelta(hours=2))
    start = datetime(2026, 11, 2, 0, 0, tzinfo=zone)

    def real(t: datetime) -> float:
        return 0.10 if 9 <= t.hour < 15 else 0.30

    def said(now: datetime) -> tuple[list[datetime], list[float]]:
        """Twelve hours or more ahead the evening is always called at $2, and it
        never comes; nearer by, every price is called 4c too low."""
        ahead = [now + timedelta(minutes=30 * k) for k in range(72)]
        return ahead, [
            2.0 if k >= 24 and t.hour == 18 else real(t) - 0.04
            for k, t in enumerate(ahead)
        ]

    lessons = PriceLessons()
    for h in range(24 * 9):
        now = start + timedelta(hours=h)
        ahead, prices = said(now)
        if h == 71:
            assert not lessons.ready()  # three days first
            assert lessons.corrected("buy", now, ahead, prices) == prices
        assert lessons.heard(now, ahead, [0.5] * 72, prices, prices)
        assert not lessons.heard(now, ahead, [0.5] * 72, prices, prices)
        for half in (15, 45):
            t = now + timedelta(minutes=half)
            lessons.saw(t, 1800, real(t), real(t))
    now = start + timedelta(hours=24 * 9)
    ahead, prices = said(now)
    fixed = lessons.corrected("buy", now, ahead, prices)
    assert fixed[:2] == prices[:2]  # the next hour is left alone
    day_ahead = next(k for k, t in enumerate(ahead) if k >= 24 and t.hour == 18)
    # The false spike counts for about half, the lean aside.
    assert prices[day_ahead] == 2.0 and fixed[day_ahead] < 1.2
    near = [abs(f - real(t)) for f, t in zip(fixed[2:20], ahead[2:20])]
    assert max(near) < 0.02  # it was 4c out
    told = lessons.summary()["buy"]
    assert told["believe_percent"][4] < 20 and told["lean_cents"][5] > 2
    assert told["miss_cents"][1] < told["miss_cents"][0]
    # Finer rows get the same correction, and the file gives it all back.
    assert lessons.corrected("sell", now, [ahead[day_ahead]], [2.0]) == [
        pytest.approx(fixed[day_ahead])
    ]
    back = PriceLessons.from_dict(json.loads(json.dumps(lessons.to_dict())))
    assert back.corrected("buy", now, ahead, prices) == pytest.approx(fixed, abs=2e-3)
    for broken in (None, {"offset": 0}, {"offset": 1, "said": {"x": 1}, "was": {}}):
        assert not PriceLessons.from_dict(broken).ready()

    # test_the_hour_as_it_would_have_gone
    box = {
        "min_kwh": 1.0,
        "max_kwh": 10.0,
        "charge_kw": 5.0,
        "discharge_kw": 5.0,
        "import_kw": 6.0,
        "eff_in": 0.9,
        "eff_out": 0.9,
    }
    quiet = [whatif.Half(1.0, 0.0, 0.0, 0.30, 0.05)] * 2
    # Told to charge at 4 kW: 5 kW from the grid with the house, 3.6 kWh stored.
    kwh, cost, bought, sold = whatif.play([[-4.0, 5.0, 0, 0]] * 2, quiet, box, 2.0)
    assert (kwh, cost, bought, sold) == pytest.approx((5.6, 1.5, 5.0, 0.0))
    # Covering the house: nothing bought until it is empty, then all of it.
    kwh, cost, bought, _ = whatif.play([[1.0, 0, 0, 0]] * 2, quiet, box, 1.5)
    assert (kwh, bought) == pytest.approx((1.0, 1.0 - 0.45))
    # Selling 3 kW over the house, at the price with its bonus.
    kwh, cost, _, sold = whatif.play([[4.0, 0, 3.0, 0.1]] * 2, quiet, box, 9.0)
    assert (kwh, cost, sold) == pytest.approx((9 - 4 / 0.9, -0.45, 3.0))
    # The site's import limit holds: 5 kW wanted, 3 left beside a 3 kW house.
    busy = [whatif.Half(3.0, 0.0, 0.0, 0.30, 0.05)] * 2
    kwh, _, bought, _ = whatif.play([[-5.0, 8.0, 0, 0]] * 2, busy, box, 2.0)
    assert bought == pytest.approx(6.0) and kwh == pytest.approx(2 + 3 * 0.9)
    # A planned load is drawn beside the house, and what a car gives comes off
    # it, down to nothing; the sun, with whatever range it has, is left alone.
    car = SimpleNamespace(
        name="car", charge_kw=np.array([0, 3.0]), discharge_kw=np.array([2.0, 0])
    )
    heater = SimpleNamespace(power_kw=np.array([0.5, 0.5]))
    others = whatif.other_kw(
        SimpleNamespace(
            batteries=[car],
            sheddable_loads=[],
            adequacy_loads=[heater],
            thermal_loads=[],
        ),
        "home",
        2,
    )
    assert others.tolist() == [-1.5, 3.5]
    house = whatif._house(
        [
            LoadConfig(
                name="a",
                forecast_kw=np.ones(2),
                lower_kw=np.full(2, 0.5),
                upper_kw=np.full(2, 2.0),
            )
        ],
        others,
    )
    assert house.forecast_kw.tolist() == [0.0, 4.5]
    assert house.lower_kw.tolist() == [0.0, 4.0]
    assert house.upper_kw.tolist() == [0.5, 5.5]
    # What one holds over the other counts at the cheap price.
    day = whatif.new_day("2026-12-01", 5.0)
    day["arms"]["learned"]["kwh"] = 6.8
    whatif.level_off(day, 0.10, box)
    assert day["arms"]["learned"] == {
        "kwh": 5.0,
        "cost": pytest.approx(-0.2),
        "bought": 0.0,
        "sold": 0.0,
    }

    # test_the_verdict_needs_fourteen_days_and_more_good_ones_than_bad
    def judged(saved: list[float]) -> str:
        return whatif.verdict([{"saved": s} for s in saved])["status"]

    assert judged([1.0] * 13) == "watching"
    assert judged([1.0] * 14) == "proven"
    assert judged([20.0] + [-0.5] * 7 + [0.0] * 6) == "no_gain"  # one lucky day
    assert judged([9.0, 9.0] + [-0.1] * 2 + [0.0] * 10) == "unproven"  # or two
    assert judged([0.5] * 7 + [-0.1] * 4 + [0.5] * 3) == "proven"
    assert judged([0.5] * 7 + [-0.1] * 5 + [0.5] * 2) == "unproven"
    assert judged([-1.0] * 14 + [0.5] * 14) == "proven"  # only the last fourteen
    assert judged([3.0] * 9 + [-0.1] * 5) == "no_gain"  # five bad days running

    # test_learned_prices_are_used_only_once_proved
    _learned_prices_are_used_only_once_proved(tmp_path, monkeypatch)


def _learned_prices_are_used_only_once_proved(tmp_path, monkeypatch):
    """The whole of it, hour by hour, with the real solver."""
    path = tmp_path / "learning.json"
    monkeypatch.setenv("NIMBUS_SOLVER_PRICE_LEARNING_PATH", str(path))
    monkeypatch.setattr(learning, "IN_BACKGROUND", False)
    learning.reset()
    zone = timezone(timedelta(hours=10))
    cfg = {"solver_import_price_sensor": "sensor.buy", learning.SWITCH: True}
    start = datetime(2026, 11, 2, 0, 0, tzinfo=zone)

    def real(t: datetime) -> float:
        return 0.08 if 10 <= t.hour < 14 else 0.35

    def solve(now: datetime, minutes: int = 30) -> tuple[list[float], list[float]]:
        ahead = [now + timedelta(minutes=30 * k) for k in range(72)]
        # A day ahead, noon is called dear; it never is.
        buy = [
            0.60 if k >= 8 and 10 <= t.hour < 14 else real(t)
            for k, t in enumerate(ahead)
        ]
        sell = [p / 4 for p in buy]
        plain = list(buy)
        learning.apply(cfg, now, ahead, [0.5] * 72, buy, sell)
        kwargs = {
            "periods": PeriodGrid(hours=np.full(72, 0.5), start=now),
            "grid": GridConfig(
                import_price=np.array(buy),
                export_price=np.array(sell),
                import_limit_kw=10.0,
                export_limit_kw=5.0,
            ),
            "batteries": [
                BatteryConfig(
                    name="home",
                    capacity_kwh=10.0,
                    initial_soc_kwh=3.0,
                    min_soc_kwh=1.0,
                    max_soc_kwh=10.0,
                    max_charge_kw=5.0,
                    max_discharge_kw=5.0,
                    charge_efficiency=0.95,
                    discharge_efficiency=0.95,
                    charge_cost=0.0,
                    discharge_cost=0.01,
                    salvage_value=0.10,
                )
            ],
            "solar": SolarConfig(forecast_kw=np.zeros(72)),
            "loads": [LoadConfig(name="house", forecast_kw=np.ones(72))],
        }
        plan = SimpleNamespace(
            status="optimal",
            batteries=[],
            sheddable_loads=[],
            adequacy_loads=[],
            thermal_loads=[],
        )
        learning.after_solve(now, plan, kwargs, 1.0)
        return plain, buy

    # Outside Home Assistant nothing runs and nothing is written.
    solve(start)
    assert learning.view() == {} and not path.exists()

    monkeypatch.setattr(learning, "ENABLED", True)
    for step in range(6 * 24 * 5):
        now = start + timedelta(minutes=10 * step)
        if step >= 6 * 72 or step % 6 == 0:  # hourly until there is something to say
            plain, used = solve(now)
        else:
            t = [now + timedelta(minutes=30 * k) for k in range(72)]
            learning.apply(cfg, now, t, [0.5] * 72, [real(now)] * 72, [0.02] * 72)
        assert not learning.view().get("using")
    shown = learning.view()
    assert shown["status"] == "watching" and shown["days"] == 1, shown
    assert shown["per_day"] >= 0 and plain == used  # switched on, not proved: unused
    assert learning.take_news() is None

    # A restart keeps the lessons and the days.
    learning.reset()
    solve(now + timedelta(minutes=10))
    assert learning.view()["days"] == 1

    def with_days(saved: list[float], in_use: bool = False) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["days"] = [
            {"date": f"2026-11-{i + 1:02d}", "saved": s} for i, s in enumerate(saved)
        ]
        data["in_use"] = in_use
        path.write_text(json.dumps(data), encoding="utf-8")
        learning.reset()

    # Proved: the plan gets the corrected prices, the next hour as it was.
    with_days([0.5] * 14)
    plain, used = solve(now + timedelta(minutes=20))
    assert learning.view()["using"] and used != plain and used[:2] == plain[:2]
    assert learning.take_news() == "started" and learning.take_news() is None
    # The switch off: proved, and not used.
    cfg[learning.SWITCH] = False
    plain, used = solve(now + timedelta(minutes=30))
    assert plain == used and learning.view()["status"] == "proven"
    # In use, a weaker proof doesn't end it, nor does a restart; before use, it
    # isn't enough to begin.
    weaker = [0.5] * 9 + [-0.1] * 5
    weaker[-1] = 0.5
    weaker[0] = -0.1
    cfg[learning.SWITCH] = True
    with_days(weaker)
    solve(now + timedelta(minutes=32))
    assert learning.view()["status"] == "unproven" and not learning.view()["using"]
    with_days(weaker, in_use=True)
    solve(now + timedelta(minutes=34))
    assert learning.view()["using"]
    # It stops earning: left at once and said once, still automatic; proved
    # again, it is taken up again.
    with_days([0.5] * 4 + [-0.5] * 10, in_use=True)
    plain, used = solve(now + timedelta(minutes=40))
    shown = learning.view()
    assert plain == used and shown["status"] == "no_gain" and shown["automatic"]
    assert learning.take_news() == "stopped" and shown["stopped"]["why"] == "no_gain"
    with_days([0.5] * 14)
    plain, used = solve(now + timedelta(minutes=42))
    assert plain != used and learning.take_news() == "started"
    assert "stopped" not in learning.view()
    # More days asked for: not enough yet. A nonsense figure is 14.
    cfg[learning.DAYS_KEY] = 20
    with_days([0.5] * 14)
    solve(now + timedelta(minutes=44))
    shown = learning.view()
    assert (shown["status"], shown["days_needed"]) == ("watching", 20)
    assert [learning._days({learning.DAYS_KEY: v}) for v in (3, 99, "x", None)] == [
        10,
        30,
        14,
        14,
    ]
    cfg.pop(learning.DAYS_KEY)
    # Switched off: nothing is used or learned, and what it knew is kept.
    cfg[learning.ENABLED_KEY] = False
    hours = shown["lessons"]["hours"]
    plain, used = solve(now + timedelta(minutes=46))
    assert plain == used and learning.view()["status"] == "off"
    cfg[learning.ENABLED_KEY] = True
    solve(now + timedelta(minutes=48))
    assert learning.view()["status"] == "proven"
    assert learning.view()["lessons"]["hours"] == hours

    # A file that can't be read for a moment is left alone.
    before = path.read_text(encoding="utf-8")
    learning.reset()
    with monkeypatch.context() as m:
        m.setattr("builtins.open", MagicMock(side_effect=PermissionError))
        solve(now + timedelta(minutes=50))
    assert path.read_text(encoding="utf-8") == before
    # When the hour's work fails, the sensor says so until it works again.
    with monkeypatch.context() as m:
        m.setattr(whatif, "next_hour", MagicMock(side_effect=ValueError("no plan")))
        solve(now + timedelta(minutes=60))
    assert "no plan" in learning.view()["problem"]
    solve(now + timedelta(minutes=120))
    assert "problem" not in learning.view()
    # Another price sensor is another forecast.
    cfg["solver_import_price_sensor"] = "sensor.other"
    solve(now + timedelta(minutes=130))
    assert learning.view()["status"] == "learning"
    learning.reset()
