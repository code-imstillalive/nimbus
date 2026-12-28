"""`solver.lp` on its failure and edge paths (#1837's coverage comparison).

The old solver files reached these only from tests that also test another
module (#773 and #1179 diagnostics, #1797's stochastic joint solve, #1805),
so they stay until those modules' own cutover; these are the v2 checks of
the same promises, by behaviour rather than by reading the source.
"""

from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace
from unittest.mock import patch

import highspy
import numpy as np
import pytest
from solver import lp
from solver import lp as _solver_lp
from solver.lp import BlendedOptions, CalibratedOptions, LexOptions, LPProblem


@pytest.fixture(autouse=True)
def _fresh_cooldown(monkeypatch):
    monkeypatch.setattr(lp, "_lex_calibration_failed_until", 0.0)


# --- #1805: a time-limited MIP keeps its incumbent only when asked to ------------


def _hard_knapsack(accept: float | None) -> LPProblem:
    """60 binaries under 40 knapsack rows: HiGHS cannot prove it in 0.3 s."""
    rng = np.random.default_rng(0)
    p = LPProblem()
    n, m = 60, 40
    for i in range(n):
        p.add_variable(f"x{i}", binary=True, cost=-float(rng.integers(1, 100)))
        p.set_secondary_cost(f"x{i}", 0.001)
    for _ in range(m):
        a = rng.integers(1, 100, n).astype(float)
        p.add_ub_constraint(
            {f"x{i}": float(a[i]) for i in range(n)}, float(a.sum() / 2)
        )
    p.time_limit_seconds = 0.3
    p.quiet_diagnostics = True
    p.accept_time_limited_mip_gap = accept
    return p


def test_a_timed_out_mip_is_an_error_unless_it_opts_in(caplog, monkeypatch):
    # test_a_timed_out_mip_is_an_error_unless_it_opts_in: #1805: by default a MIP stopped on its time limit is an error, so the
    _solver_lp._lex_calibration_failed_until = 0.0
    default = _hard_knapsack(None).solve(options=BlendedOptions(blend_weight=1.0))
    assert (default.status, default.raw_status) == ("error", "Time limit reached")

    p = _hard_knapsack(1.0)
    kept = p.solve(options=BlendedOptions(blend_weight=1.0))
    assert kept.status == "optimal"
    xs = [p.value_of(kept, f"x{i}") for i in range(60)]
    assert all(abs(x - round(x)) < 1e-6 for x in xs) and sum(xs) > 0

    refused = _hard_knapsack(1e-12).solve(options=BlendedOptions(blend_weight=1.0))
    assert refused.status == "error"

    # test_a_failed_phase_two_pins_phase_one_and_solves_the_lp: #773 tier 2: rather than drop the secondary channel, phase 1's binary
    _solver_lp._lex_calibration_failed_until = 0.0
    p = _switch_and_tie()
    with _phase2_fails():
        r = p.solve(options=LexOptions())
    assert r.status == "optimal"
    assert p.primary_cost_of(r) == pytest.approx(12.0)
    assert sorted(round(p.value_of(r, f"g{i}")) for i in range(2)) == [0, 1]
    assert p.value_of(r, "x2") == pytest.approx(10.0, abs=1e-4)
    assert lp._lex_calibration_failed_until == 0.0

    # test_with_no_binaries_a_failed_phase_two_falls_back_to_the_plain_solve: No binaries, nothing to pin: the failure propagates and the solve
    _solver_lp._lex_calibration_failed_until = 0.0
    caplog.clear()
    p = LPProblem()
    p.add_variable("x1", ub=10.0, cost=1.0)
    p.add_variable("x2", ub=10.0, cost=1.0)
    p.set_secondary_cost("x2", -1.0)
    p.add_eq_constraint({"x1": 1.0, "x2": 1.0}, 10.0)
    with caplog.at_level(logging.WARNING, logger=lp._LOGGER.name), _phase2_fails():
        r = p.solve(options=LexOptions())
    assert r.status == "optimal"
    assert r.objective == pytest.approx(10.0)
    assert any("#773" in rec.getMessage() for rec in caplog.records)

    # test_a_highspy_that_refuses_a_mip_start_still_solves: #773: the phase-1 point offered as a MIP start is best effort; a build
    _solver_lp._lex_calibration_failed_until = 0.0
    p = _switch_and_tie()
    normal = p.solve(options=LexOptions())

    def refuse(_self, _seed):
        raise RuntimeError("setSolution not supported")

    with patch.object(highspy.Highs, "setSolution", refuse):
        seeded = _switch_and_tie().solve(options=LexOptions())
    assert seeded.status == normal.status == "optimal"
    assert seeded.objective == pytest.approx(normal.objective)

    # test_pinning_no_binaries_changes_nothing: #773: with no binary columns there is nothing to pin.
    _solver_lp._lex_calibration_failed_until = 0.0
    calls = []
    h = SimpleNamespace(
        changeColIntegrality=lambda *a: calls.append(a),
        changeColBounds=lambda *a: calls.append(a),
    )
    lp._pin_binaries_to_values(h, [], [0.4, 1.0])
    assert calls == []

    # test_calibration_finds_the_largest_weight_that_keeps_the_primary: #1179: the largest weight (1e-1) would buy x2 and lose 0.1c of
    _solver_lp._lex_calibration_failed_until = 0.0
    p = _near_tie(10.0)
    r = p.solve(options=CalibratedOptions())
    assert r.status == "optimal"
    # Kept within the calibration tolerance (1e-4 of the primary), not
    # moved to x2, which would cost 0.1c more.
    assert p.primary_cost_of(r) <= 1.0 + 1e-4 + 1e-9
    assert p.value_of(r, "x2") < 0.5
    assert not r.calibration_min_weight_fallback
    assert r.calibration_fallback_reason is None

    # test_when_only_the_largest_weight_fails_the_bisection_finds_one_that_holds: #1179: the largest weight rejected and the smallest accepted, the
    _solver_lp._lex_calibration_failed_until = 0.0
    p = _near_tie(10.0)
    with _probes_fail({0}):
        r = p.solve(options=CalibratedOptions())
    assert r.status == "optimal"
    assert p.primary_cost_of(r) <= 1.0 + 1e-4 + 1e-9
    assert not r.calibration_min_weight_fallback

    # test_a_probe_that_does_not_solve_is_named_a_symptom: #1179: when the calibration probes themselves do not reach optimal,
    _solver_lp._lex_calibration_failed_until = 0.0
    with _probes_fail(None):
        r = _near_tie(10.0).solve(options=CalibratedOptions())
    assert r.calibration_min_weight_fallback
    assert r.calibration_fallback_reason == "probe_not_optimal"

    # test_the_result_carries_the_weight_the_final_solve_ran_at: #1179: the weight was once unpacked into `_` and lost. It is the
    _solver_lp._lex_calibration_failed_until = 0.0
    with _calibration_spy() as seen:
        r = _near_tie(10.0).solve(options=CalibratedOptions())
    ((weight, _cost, fell_back, reason),) = seen
    assert 1e-12 <= weight <= 1e-1
    assert r.calibration_weight_used == weight
    assert (r.calibration_min_weight_fallback, r.calibration_fallback_reason) == (
        fell_back,
        reason,
    )

    # test_the_diagnostics_are_reported_and_never_steer_the_solve: #1179 is observability only: the same weight with the fallback flag and
    _solver_lp._lex_calibration_failed_until = 0.0
    plain = _near_tie(10.0).solve(options=CalibratedOptions())
    with _calibration_spy(lambda o: (o[0], o[1], not o[2], "cost_not_preserved")):
        flipped = _near_tie(10.0).solve(options=CalibratedOptions())
    np.testing.assert_allclose(flipped.x, plain.x)
    assert flipped.objective == pytest.approx(plain.objective)
    assert flipped.calibration_min_weight_fallback is (
        not plain.calibration_min_weight_fallback
    )
    assert flipped.calibration_fallback_reason == "cost_not_preserved"

    # test_a_probe_that_did_not_solve_outranks_a_cost_that_moved: #1179: when no weight in the bracket keeps the primary, the fallback is
    _solver_lp._lex_calibration_failed_until = 0.0
    for failing, reason in [
        (set(), "cost_not_preserved"),
        ({0}, "probe_not_optimal"),
        ({1}, "probe_not_optimal"),
    ]:
        _solver_lp._lex_calibration_failed_until = 0.0
        real = lp._calibrate_blend_weight

        def stricter(h, cols, primary, secondary, lex_cost, tol):
            return real(h, cols, primary, secondary, lex_cost - 1.0, tol)  # noqa: B023

        with (
            _probes_fail(failing),
            patch.object(lp, "_calibrate_blend_weight", stricter),
        ):
            r = _near_tie(10.0).solve(options=CalibratedOptions())
        assert r.status == "optimal"
        assert r.calibration_min_weight_fallback
        assert r.calibration_fallback_reason == reason
        assert r.calibration_weight_used == pytest.approx(1e-12)

    # test_a_failed_final_solve_still_carries_the_calibration: #1179: the failing cycle is the one that needs them most.
    _solver_lp._lex_calibration_failed_until = 0.0
    with monkeypatch.context() as mp:
        mp.setattr(lp, "_dump_failing_model", lambda *a, **k: "model.mps")
        state = {"final": False}
        with _probes_fail(None):
            probing_call = lp._timed_lp_call
            probing_status = highspy.Highs.getModelStatus

            @contextlib.contextmanager
            def timed(h, label, **kw):
                with probing_call(h, label, **kw):
                    yield
                state["final"] = state["final"] or label == "calibrate_blend_final"

            def status(self):
                if state["final"]:
                    return highspy.HighsModelStatus.kTimeLimit
                return probing_status(self)

            with (
                patch.object(lp, "_timed_lp_call", timed),
                patch.object(highspy.Highs, "getModelStatus", status),
            ):
                r = _near_tie(10.0).solve(options=CalibratedOptions())
        assert r.status == "error"
        assert r.calibration_min_weight_fallback
        assert r.calibration_fallback_reason == "probe_not_optimal"
        assert r.calibration_weight_used == pytest.approx(1e-12)
        assert r.failing_model_path == "model.mps"

    # --- #1179: the HiGHS snapshot never breaks a failing cycle ----------------------
    # test_the_highs_snapshot_survives_any_handle: #1179: no getInfo, or one that raises, is an empty snapshot; a field
    _solver_lp._lex_calibration_failed_until = 0.0

    def boom():
        raise RuntimeError("no info")

    assert lp._highs_info_snapshot(SimpleNamespace(getInfo=boom)) == {}
    assert lp._highs_info_snapshot(SimpleNamespace()) == {}
    info = SimpleNamespace(
        simplex_iteration_count=42, mip_gap=None, mip_node_count="many"
    )
    snap = lp._highs_info_snapshot(SimpleNamespace(getInfo=lambda: info))
    assert snap == {"simplex_iteration_count": 42.0}

    # test_a_quiet_problem_never_dumps_its_model: #1797: the stochastic joint solve is quiet; it writes no MPS file.
    _solver_lp._lex_calibration_failed_until = 0.0
    with monkeypatch.context() as mp:
        mp.setattr(lp, "_diagnostics_quiet", lambda: True)
        assert lp._dump_failing_model(object(), "any_phase") is None

    # --- #1797: absorbing one problem into another -----------------------------------
    # test_absorb_refuses_what_would_collide: #1797: an unprefixed absorb is only into an empty problem (it must
    _solver_lp._lex_calibration_failed_until = 0.0
    other = LPProblem()
    other.add_variable("x", ub=1.0, cost=1.0)
    target = LPProblem()
    target.add_variable("y", ub=1.0)
    with pytest.raises(ValueError, match="empty problem"):
        target.absorb(other, prefix="", cost_scale=1.0)
    target.add_variable("s_x", ub=1.0)
    with pytest.raises(ValueError, match="already registered"):
        target.absorb(other, prefix="s_", cost_scale=1.0)
    joint = LPProblem()
    joint.absorb(other, prefix="", cost_scale=1.0)
    assert joint.has_variable("x") and not joint.has_variable("y")

    # test_a_tie_break_without_switches_gets_a_second_try_too
    # A home with no on/off choice in its plan, 28 Dec 2026: HiGHS ended the
    # tie-break "Unknown" once, every tie-break was off for five minutes and
    # the status chip showed an error until the next restart.
    def tie(unknown_ends):
        q = LPProblem()
        q.add_variable("x1", ub=10.0, cost=1.0)
        q.add_variable("x2", ub=10.0, cost=1.0)
        q.set_secondary_cost("x2", -1.0)
        q.add_eq_constraint({"x1": 1.0, "x2": 1.0}, 10.0)
        monkeypatch.setattr(lp, "_lex_calibration_failed_until", 0.0)
        caplog.clear()
        phase = {"now": "", "ends": 0}
        real_call, real_status = lp._timed_lp_call, highspy.Highs.getModelStatus

        @contextlib.contextmanager
        def timed(h, label, **kw):
            phase["now"] = label
            phase["ends"] += label == "lex_phase:phase2_secondary"
            with real_call(h, label, **kw):
                yield

        def status(self):
            if "phase2_secondary" in phase["now"] and phase["ends"] <= unknown_ends:
                return highspy.HighsModelStatus.kUnknown
            return real_status(self)

        with (
            patch.object(lp, "_timed_lp_call", timed),
            patch.object(highspy.Highs, "getModelStatus", status),
            caplog.at_level(logging.DEBUG),
        ):
            result = q.solve(options=LexOptions())
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        x2 = q.value_of(result, "x2")
        return result, x2, errors, phase["ends"], lp._lex_calibration_failed_until

    before = dict(lp.UNKNOWN_RETRIES)
    for unknown_ends, tries in ((0, 1), (1, 2), (2, 2)):  # then interior-point
        result, x2, errors, ran, paused_until = tie(unknown_ends)
        assert result.status == "optimal" and result.objective == pytest.approx(10.0)
        assert x2 == pytest.approx(10.0, abs=1e-3), unknown_ends
        assert ran == tries and not errors and paused_until == 0.0
    assert lp.UNKNOWN_RETRIES["recovered"] == before["recovered"] + 1


# --- #773 tier 2: a failed phase 2 keeps the primary and the continuous tie-break --


def _switch_and_tie() -> LPProblem:
    """Exactly one of two equally priced switches, and a continuous tie the
    secondary breaks (x2 preferred)."""
    p = LPProblem()
    for i in range(2):
        p.add_variable(f"g{i}", binary=True, cost=2.0)
    p.add_eq_constraint({"g0": 1.0, "g1": 1.0}, 1.0)
    p.add_variable("x1", ub=10.0, cost=1.0)
    p.add_variable("x2", ub=10.0, cost=1.0)
    p.set_secondary_cost("x2", -1.0)
    p.add_eq_constraint({"x1": 1.0, "x2": 1.0}, 10.0)
    return p


@contextlib.contextmanager
def _phase2_fails():
    """Run phase 2 for real, then report it non-optimal, as a timeout does."""
    real = lp._ensure_optimal_value

    def wrapper(h, *, phase="", problem=None, binary_cols=None):
        value = real(h, phase=phase, problem=problem, binary_cols=binary_cols)
        if phase == "phase2_secondary":
            raise ValueError("phase2_secondary did not reach optimal")
        return value

    with patch.object(lp, "_ensure_optimal_value", wrapper):
        yield


# --- #1179: calibration's three outcomes, each named -----------------------------


def _near_tie(secondary_on_cheaper: float) -> LPProblem:
    """x1 is 0.1c cheaper on the primary; the secondary charges x1."""
    p = LPProblem()
    p.add_variable("x1", ub=1.0, cost=1.0)
    p.add_variable("x2", ub=1.0, cost=1.001)
    p.add_eq_constraint({"x1": 1.0, "x2": 1.0}, 1.0)
    p.set_secondary_cost("x1", secondary_on_cheaper)
    return p


@contextlib.contextmanager
def _probes_fail(which):
    """Report the calibration probes whose 0-based order is in `which` as not
    solved (the largest weight is probed first)."""
    state = {"probe": False, "n": -1}
    real_call = lp._timed_lp_call
    real_status = highspy.Highs.getModelStatus

    @contextlib.contextmanager
    def timed(h, label, **kw):
        state["probe"] = label == "primary_acceptable_probe"
        if state["probe"]:
            state["n"] += 1
        with real_call(h, label, **kw):
            yield

    def status(self):
        if state["probe"] and (which is None or state["n"] in which):
            return highspy.HighsModelStatus.kNotset
        return real_status(self)

    with (
        patch.object(lp, "_timed_lp_call", timed),
        patch.object(highspy.Highs, "getModelStatus", status),
    ):
        yield


@contextlib.contextmanager
def _calibration_spy(edit=None):
    """Record what `_calibrate_blend_weight` returned, optionally editing its
    diagnostics (never the weight) before the solve reads them."""
    seen = []
    real = lp._calibrate_blend_weight

    def spy(*a, **k):
        out = real(*a, **k)
        seen.append(out)
        return edit(out) if edit else out

    with patch.object(lp, "_calibrate_blend_weight", spy):
        yield seen


def test_the_model_builder_refuses_what_would_build_a_wrong_problem():
    """#2393: every refusal in `LPProblem`'s builder raises at the call that
    would go wrong, rather than overwriting a variable, widening a binary or
    pricing a name that does not exist."""
    p = LPProblem()
    p.add_variable("x", ub=5.0)
    with pytest.raises(ValueError, match="already registered"):
        p.add_variable("x")
    with pytest.raises(ValueError, match="binary=True fixes bounds"):
        p.add_variable("b", binary=True, ub=2.0)
    with pytest.raises(ValueError, match="lb=3.0 > ub=1.0"):
        p.add_variable("y", lb=3.0, ub=1.0)
    for call in (
        lambda: p.upper_bound("nope"),
        lambda: p.set_cost("nope", 1.0),
        lambda: p.set_secondary_cost("nope", 1.0),
        lambda: p.add_ub_constraint({"nope": 1.0}, 0.0),
        lambda: p.add_eq_constraint({"x": 1.0, "nope": 1.0}, 0.0),
    ):
        with pytest.raises(KeyError):
            call()

    # What was refused left nothing behind; what was accepted still works.
    assert p.n_variables == 1 and p.upper_bound("x") == 5.0
    p.set_cost("x", 1.0)
    p.set_cost("x", 0.5)  # additive, never replaced
    assert p._cost["x"] == 1.5

    # A result that is not optimal has nothing to read or cost: refused, never zero.
    stuck = LPProblem()
    stuck.add_variable("x", ub=1.0, cost=1.0)
    stuck.add_ub_constraint({"x": -1.0}, -2.0)  # x >= 2 against x <= 1
    infeasible = stuck.solve()
    assert infeasible.status == "infeasible" and infeasible.x is None
    for call in (
        lambda: stuck.value_of(infeasible, "x"),
        lambda: stuck.values_of(infeasible, ["x"]),
        lambda: stuck.primary_cost_of(infeasible),
    ):
        with pytest.raises(ValueError, match="non-optimal result"):
            call()
    # A warm variant needs the basis the first solve was asked to keep.
    with pytest.raises(ValueError, match="keep_basis=True"):
        p.solve().resolve_variant({}, ())
