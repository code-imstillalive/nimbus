"""Tracking fidelity: how faithfully a commanded kW was delivered (#283).

Until now `solver/tracking.py` was reached only through the daily reports,
and its empty-window answer by nothing (#1837's coverage-by-risk map).
These pin the formula in its own module docstring:

    TF = 1 - sum|commanded - actual| dt / sum|commanded| dt
"""

from __future__ import annotations

import numpy as np
from solver.tracking import compute_tracking_fidelity, find_delivery_limits


def _tf(hours, commanded, actual):
    return compute_tracking_fidelity(
        hours=np.asarray(hours, dtype=float),
        commanded_kw=np.asarray(commanded, dtype=float),
        actual_kw=np.asarray(actual, dtype=float),
    )


def test_an_empty_window_is_perfect_and_points_nowhere():
    r = _tf([], [], [])
    assert r.tracking_fidelity == 1.0
    assert r.n_samples == 0 and r.worst_gap_index == -1
    assert r.mean_absolute_error_kw == r.energy_shortfall_kwh == r.worst_gap_kw == 0.0

    # nimbus issue #2653 (Rule 5): a systematic discharge derate near empty is
    # found and named; a single miss, or a small one, is not. + = charge.
    cmd = np.array([-10.0, -10.0, -10.0, -10.0, 5.0, -10.0])
    act = np.array([-9.9, -6.0, -5.8, -9.8, 5.0, -4.0])
    soc = np.array([60.0, 12.0, 9.0, 50.0, 40.0, 45.0])
    (limit,) = find_delivery_limits(commanded_kw=cmd, actual_kw=act, soc_pct=soc)
    assert (limit["direction"], limit["soc_band"], limit["periods"]) == (
        "discharge",
        "0-15 %",
        2,
    )
    assert (limit["planned_max_kw"], limit["delivered_max_kw"]) == (10.0, 6.0)
    assert "6.0 kW" in limit["message"] and "10.0 kW" in limit["message"]
    assert (
        find_delivery_limits(commanded_kw=cmd[:1], actual_kw=act[:1], soc_pct=soc[:1])
        == []
    )
    assert find_delivery_limits(commanded_kw=cmd, actual_kw=act[:2], soc_pct=soc) == []
