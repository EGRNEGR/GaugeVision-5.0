"""Regression tests for pilot math, optimizer, predictive, dispatch, spec, and DB fixes.

Covers M-09, M-01-SP, M-10, M-03, M-06, M-08, P-01a, M-05a, M-07, and P-04.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import math
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, ilp_solver as ilp, investment_planner as ip, main, modernization_optimizer as mo  # noqa: E402
from app.dispatch_analyzer import DispatchAnalyzer  # noqa: E402
from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402
from app.spec_generator import generate_spec_bundle  # noqa: E402

R0 = ip.Assumption(0.0, ip.STATUS_USER)


def _mock_service(dispatch_overview: dict) -> SimpleNamespace:
    return SimpleNamespace(
        _flush_db=AsyncMock(),
        public_instruments=lambda: list(dispatch_overview.get("instruments") or []),
        events=SimpleNamespace(list=lambda **kw: []),
        analytics_executor=None,
        dispatch=SimpleNamespace(overview=lambda *a: dispatch_overview),
        stream_telemetry_map=lambda: {},
        compute_predictive_overview=AsyncMock(return_value={}),
        get_merged_passports=AsyncMock(return_value={}),
    )


def test_m09_utility_score_populated_and_multiperiod_differs_from_risk_years() -> None:
    disp = {
        "instruments": [
            {
                "id": "A",
                "group": "G",
                "gauge_type": "pressure",
                "health_score": 40.0,
                "modernization_needed": True,
            },
            {
                "id": "B",
                "group": "G",
                "gauge_type": "pressure",
                "health_score": 45.0,
                "modernization_needed": True,
            },
        ]
    }
    passports = {
        "A": {"custom_capex_rub": 100_000, "custom_downtime_risk_rub_yr": 100_000},
        "B": {"custom_capex_rub": 100_000, "custom_downtime_risk_rub_yr": 5_000_000},
    }
    cands = {c["instrument_id"]: c for c in mo.build_modernization_candidates(dispatch_overview=disp, passports_by_id=passports)}
    assert set(cands) == {"A", "B"}
    assert cands["A"]["risk_reduction_points"] > cands["B"]["risk_reduction_points"]
    assert math.isfinite(cands["A"]["utility_score"]) and math.isfinite(cands["B"]["utility_score"])
    assert cands["B"]["utility_score"] > cands["A"]["utility_score"]

    sp = mo.optimize_modernization_budget(
        dispatch_overview=disp, passports_by_id=passports, budget_rub=100_000,
        objective="weighted_utility", include_frontier=False,
    )
    assert [s["instrument_id"] for s in sp["selected"]] == ["B"]

    svc = _mock_service(disp)
    svc.get_merged_passports = AsyncMock(return_value=passports)

    async def _call(objective: str) -> dict:
        req = main.MultiPeriodRequest(budgets=[100_000], discount_rate=0.0, life_years=5, objective=objective)
        with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()):
            return await main.api_optimizer_multiperiod(req, SimpleNamespace(client=None), {"username": "t", "role": "engineer"})

    res_util = asyncio.run(_call("utility"))
    res_risk = asyncio.run(_call("risk_years"))
    assert [s["instrument_id"] for s in res_util["selected"]] == ["B"]
    assert [s["instrument_id"] for s in res_risk["selected"]] == ["A"]


def test_m01sp_highs_status_mapping_post_verify_and_api_422() -> None:
    items = [ilp.IlpItem("A", cost=10.0, utility=50.0)]
    cases = [
        (SimpleNamespace(status=2, x=None, message="Model error"), "numerical_error"),
        (SimpleNamespace(status=3, x=None, message="Unbounded"), "unbounded"),
        (SimpleNamespace(status=4, x=None, message="Unknown solver error"), "numerical_error"),
        (SimpleNamespace(status=0, x=None, message="Ok without x"), "numerical_error"),
        (SimpleNamespace(status=1, x=None, message="Time limit"), "time_limit"),
    ]
    for fake_res, expected_status in cases:
        with patch.object(ilp, "_scipy_milp", return_value=fake_res):
            sol = ilp.solve_binary_ilp(items, budget=100.0, solver_backend="highs")
        assert sol.status == expected_status
        assert sol.has_feasible_solution is False
        assert sol.selected_ids == []

    # Post-solve check rejects an over-budget solution returned by HiGHS
    over_item = [ilp.IlpItem("eps", cost=1.0000005, utility=10.0)]
    bad_sol = SimpleNamespace(status=0, x=np.array([1.0]), message="Optimal", mip_dual_bound=-10.0, mip_node_count=1)
    with patch.object(ilp, "_scipy_milp", return_value=bad_sol):
        rejected = ilp.solve_binary_ilp(over_item, budget=1.0, solver_backend="highs")
    assert rejected.status == "numerical_error"
    assert rejected.has_feasible_solution is False

    # Real HiGHS with 1e-9 tolerances does not pick 1.0000005 within budget 1.0
    real_eps = ilp.solve_binary_ilp(over_item, budget=1.0, solver_backend="highs")
    assert real_eps.status == "optimal"
    assert real_eps.selected_ids == [] and real_eps.total_cost == 0.0

    # Mandatory item exceeding budget by 5e-7 reports infeasible with exact deficit
    mand_eps = ilp.solve_binary_ilp([ilp.IlpItem("eps", cost=1.0000005, utility=10.0, mandatory=True)], budget=1.0, solver_backend="highs")
    assert mand_eps.status == "infeasible"
    assert mand_eps.budget_deficit == pytest.approx(5e-7, rel=1e-3)

    # API /api/optimizer/plans and _resolve_spec_optimization reject time_limit without incumbent
    no_incumbent_res = {
        "status": "time_limit",
        "solver": {"status": "time_limit", "has_feasible_solution": False, "infeasibility_reason": "timeout"},
        "selected": [],
        "summary": {"total_capex_rub": 0, "selected_count": 0},
    }
    save_mock = AsyncMock(return_value={"id": 99})
    with patch.object(main, "api_optimizer_solve", AsyncMock(return_value=no_incumbent_res)), \
         patch.object(main.db, "save_modernization_plan", save_mock):
        req = main.OptimizerPlanSaveRequest(name="empty-plan", budget_rub=100_000)
        with pytest.raises(HTTPException) as err_save:
            asyncio.run(main.api_optimizer_plan_save(req, SimpleNamespace(client=None), {"username": "t", "role": "engineer"}))
    assert err_save.value.status_code == 422
    assert not save_mock.called

    svc = _mock_service({"instruments": [{"id": "X", "group": "G", "gauge_type": "pressure"}]})
    svc.run_optimizer_nonblocking = AsyncMock(return_value=no_incumbent_res)
    with patch.object(main, "service", svc):
        spec_req = main.SpecGenerateRequest(period="12h", optimization_budget_rub=100_000)
        with pytest.raises(HTTPException) as err_spec:
            asyncio.run(main._resolve_spec_optimization(spec_req, [], {"instruments": []}, {}))
    assert err_spec.value.status_code == 422


def test_m10_budget_frontier_cancelled_mid_grid_marks_not_computed() -> None:
    disp = {
        "instruments": [
            {"id": f"P{i}", "group": "G", "gauge_type": "pressure", "health_score": 35.0 + 4 * i, "modernization_needed": True}
            for i in range(6)
        ]
    }
    ev = threading.Event()
    real_solve = mo.solve_binary_ilp
    calls = {"n": 0}

    def wrapped(items, **kw):
        calls["n"] += 1
        out = real_solve(items, **kw)
        if calls["n"] == 3:  # 1 main solve + 2 frontier points
            ev.set()
        return out

    with patch.object(mo, "solve_binary_ilp", side_effect=wrapped):
        res = mo.optimize_modernization_budget(
            dispatch_overview=disp,
            budget_rub=250_000,
            objective="max_risk_reduction",
            include_frontier=True,
            time_limit_s=5.0,
            cancel_event=ev,
            solver_backend="bnb",
        )
    fr = res["budget_frontier"]
    assert res["frontier_complete"] is False
    assert len(fr) == res["frontier_meta"]["grid_size"] and len(fr) > 2
    cancelled_pts = [p for p in fr if p.get("status") == "not_computed"]
    assert cancelled_pts and all(p.get("reason") == "cancelled" for p in cancelled_pts)
    assert all("objective_value" not in p for p in cancelled_pts)


def test_m03_scale_overflow_guard_and_tolerance_alignment() -> None:
    res = ip.solve_plan(
        [ip.PlanItem("big", 1000.0, risk=1.0)],
        ip.PlanConfig(40, [5e9] * 40, R0, escalation=ip.Assumption(5.0, ip.STATUS_USER)),
        objective="risk_years",
    )
    assert res["status"] == "optimal" and res["has_feasible_solution"] is True

    with pytest.raises(ValidationError):
        main.MultiPeriodRequest(budgets=[100.0] * 40, discount_rate=0.0, life_years=40, escalation=5.0)

    with pytest.raises(ValidationError):
        main.MultiPeriodRequest(budgets=[1e9] * 40, discount_rate=-0.5, life_years=50)

    cfg = ip.PlanConfig(1, [1.0], R0, horizon_years=1)
    over = ip.solve_plan([ip.PlanItem("eps", 1.0 + 5e-7, annual_benefit=10.0, life_years=1)], cfg)
    under = ip.solve_plan([ip.PlanItem("eps", 1.0 - 5e-7, annual_benefit=10.0, life_years=1)], cfg)
    assert over["status"] == "optimal" and over["schedule"] == []
    assert under["status"] == "optimal" and [s["item_id"] for s in under["schedule"]] == ["eps"]


def test_m06_horizon_ge_periods_and_risk_years_bounded_by_life_years() -> None:
    with pytest.raises(ValueError):
        ip.PlanConfig(periods=3, budgets=[10.0, 10.0, 10.0], discount_rate=R0, horizon_years=2).validate([])
    with pytest.raises(ValidationError):
        main.MultiPeriodRequest(budgets=[10.0, 10.0, 10.0], discount_rate=0.0, life_years=3, horizon_years=2)

    cfg = ip.PlanConfig(3, [100.0, 100.0, 100.0], R0, horizon_years=20)
    it = ip.PlanItem("short_life", capex=10.0, risk=10.0, life_years=1)
    rk = ip.risk_coefficients([it], cfg)
    assert rk.tolist() == [[10.0, 10.0, 10.0]]
    sol = ip.solve_plan([it], cfg, objective="risk_years")
    assert sol["status"] == "optimal" and sol["risk_years"] == 10.0

    it_zero = ip.PlanItem("zero_life", capex=10.0, risk=10.0, life_years=0)
    assert ip.risk_coefficients([it_zero], cfg).tolist() == [[0.0, 0.0, 0.0]]


def test_m08_multiscenario_risk_utility_nan_probs_and_nonpositive_weighted() -> None:
    scen = [{"capex_mult": 1.0}, {"capex_mult": 1.5}]
    probs = [0.4, 0.6]
    cfg = ip.PlanConfig(1, [100.0], R0, horizon_years=2)
    items = [ip.PlanItem("A", capex=80.0, annual_benefit=20.0, life_years=2, risk=5.0, utility=5.0)]
    for obj in ("utility", "risk_years"):
        res = ip.solve_plan(items, cfg, objective=obj, scenarios=scen, scenario_probs=probs)
        assert res["status"] == "optimal"
        assert len(res["scenarios"]) == 2 and res["scenario_probs"] == probs
        assert [s["item_id"] for s in res["schedule"]] == ["A"]
        rob_res = ip.solve_plan(items, cfg, objective=obj, scenarios=scen, scenario_probs=probs, robust="maxmin")
        assert rob_res["status"] == "optimal" and rob_res["schedule"] == []

    for bad_probs in ([1.0, float("nan")], [-0.1, 1.1], [0.5, 0.4], []):
        with pytest.raises(ValueError):
            ip.solve_plan(items, cfg, scenarios=scen, scenario_probs=bad_probs)
    with pytest.raises(ValidationError):
        main.MultiPeriodRequest(budgets=[100.0], discount_rate=0.0, life_years=2, scenarios=scen, scenario_probs=[1.0, float("nan")])

    neg_item = [ip.PlanItem("A", capex=100.0, annual_benefit=50.0, life_years=1, risk=100.0)]
    w_res = ip.solve_plan(neg_item, ip.PlanConfig(1, [100.0], R0, horizon_years=1), objective="weighted", weights=(0.5, 0.5))
    assert w_res["status"] == "optimal"
    assert [s["item_id"] for s in w_res["schedule"]] == ["A"]
    assert w_res["objective_value"] == pytest.approx(25.0, abs=1e-6)


def test_p01a_db_series_mixed_iso_and_no_60s_future_event_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "p01a.db"))

    async def _run_db_probe() -> dict[str, list[tuple[float, float]]]:
        await db.close_db()
        try:
            await db.init_db()
            conn = await db._get_conn()
            rows = [
                ("g1", "2026-12-02T04:30:00+00:00", 10.0),
                ("g1", "2026-12-02T05:00:00Z", 20.0),
                ("g1", "2026-12-02T07:59:00+03:00", 30.0),
                ("g1", "2026-12-02T04:59:00-02:00", 40.0),  # 06:59 UTC (future relative to 05:00 UTC)
            ]
            await conn.executemany(
                "INSERT INTO instrument_readings (instrument_id, timestamp, value) VALUES (?, ?, ?)",
                rows,
            )
            await conn.commit()
            return await db.get_instrument_series(
                ["g1"],
                since_iso="2026-12-02T04:00:00.000+00:00",
                until_iso="2026-12-02T05:00:00.000+00:00",
            )
        finally:
            await db.close_db()

    series = asyncio.run(_run_db_probe())
    assert [v for _, v in series["g1"]] == [10.0, 30.0, 20.0]

    now = 1_700_000_000.0
    now_dt = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
    future_iso = (now_dt + dt.timedelta(seconds=1.0)).isoformat()
    exact_iso = now_dt.isoformat()
    inst = {"id": "g1", "gauge_type": "pressure", "calibration": {"v_min": 0.0, "v_max": 10.0}, "thresholds": {}}
    future_ev = [{"id": 1, "cam_id": "g1", "kind": "alarm", "level": "alert", "ts": future_iso}]
    exact_ev = [{"id": 2, "cam_id": "g1", "kind": "alarm", "level": "alert", "ts": exact_iso}]

    with patch("app.dispatch_analyzer.time.time", return_value=now):
        da = DispatchAnalyzer()
        assert da.analyze_instrument(inst, future_ev)["trips_24h"] == 0
        assert da.analyze_instrument(inst, exact_ev)["trips_24h"] == 1
        disp_ov = {"instruments": [da.analyze_instrument(inst, [])]}

    b_fut = asyncio.run(generate_spec_bundle(dispatch_overview=disp_ov, events=future_ev, snapshot_lookup={}, now_utc=now_dt))
    b_now = asyncio.run(generate_spec_bundle(dispatch_overview=disp_ov, events=exact_ev, snapshot_lookup={}, now_utc=now_dt))
    assert b_fut["period_events_count"] == 0 and b_fut["scoped_items"][0]["period_trips"] == 0
    assert b_now["period_events_count"] == 1 and b_now["scoped_items"][0]["period_trips"] == 1


def test_m05a_traceability_and_m07_pareto_unrounded_and_errors() -> None:
    cfg = ip.PlanConfig(1, [100.0], R0, horizon_years=1)
    a = ip.PlanItem("A", capex=100.0, annual_benefit=101.004, life_years=1, risk=2.0)
    b = ip.PlanItem("B", capex=100.0, annual_benefit=101.003, life_years=1, risk=3.0)
    pf = ip.pareto_front([a, b], cfg, n_points=8)
    assert pf.status == "optimal" and len(pf) == 2
    assert [(p["risk_years"], p["npv"]) for p in pf] == [(2.0, 1.004), (3.0, 1.003)]

    # Pareto respects scenarios, robust="maxmin", and budget_policy="robust"
    scen = [{"capex_mult": 1.0}, {"capex_mult": 2.0}]
    item_over = ip.PlanItem("X", capex=80.0, annual_benefit=200.0, life_years=1, risk=5.0)
    pf_rob = ip.pareto_front([item_over], cfg, n_points=4, scenarios=scen, robust="maxmin", budget_policy="robust")
    assert all(p["schedule"] == [] for p in pf_rob)

    # Endpoint timeout propagates status in ParetoFrontResult.meta
    timeout_res = SimpleNamespace(status=1, x=None, message="Time limit reached")
    with patch.object(ip, "milp", return_value=timeout_res):
        pf_to, pf_meta = ip.pareto_front([a, b], cfg, n_points=4, return_meta=True)
    assert pf_to == [] and pf_meta["status"] == "time_limit"

    # M-05a traceability in solve_plan and API
    sol = ip.solve_plan([a], cfg, scenarios=scen, scenario_probs=[0.3, 0.7])
    assert sol["scenarios"] == [{"benefit_mult": 1.0, "capex_mult": 1.0}, {"benefit_mult": 1.0, "capex_mult": 2.0}]
    assert sol["scenario_probs"] == [0.3, 0.7]
    assert "items" in sol["economics_origin"]
    assert sol["assumptions"]["scenarios"] == sol["scenarios"]
    assert sol["assumptions"]["scenario_probs"] == [0.3, 0.7]

    disp = {"instruments": [{"id": "A", "group": "G", "gauge_type": "pressure", "health_score": 40.0, "modernization_needed": True}]}
    svc = _mock_service(disp)
    req = main.MultiPeriodRequest(
        budgets=[500_000], discount_rate=0.0, life_years=5,
        scenarios=[main.MultiPeriodScenario(benefit_mult=0.9, capex_mult=1.1), main.MultiPeriodScenario(benefit_mult=1.1, capex_mult=1.0)],
        scenario_probs=[0.4, 0.6], pareto_points=3,
    )
    with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()):
        api_res = asyncio.run(main.api_optimizer_multiperiod(req, SimpleNamespace(client=None), {"username": "t", "role": "engineer"}))
    assert len(api_res["scenarios"]) == 2 and api_res["scenario_probs"] == [0.4, 0.6]
    assert "items" in api_res["economics_origin"] and "A" in api_res["economics_origin"]["items"]
    assert api_res["assumptions"]["economics_origin"] == api_res["economics_origin"]
    assert "endpoint_statuses" in api_res["pareto_front_meta"]


def test_p04_rounded_eta_never_exceeds_eta_cap() -> None:
    t0 = 1_700_000_000.0
    pts = [(t0 + i * (20.04 / 5.0), 10.0 + i * (20.04 / 5.0) / 60.0) for i in range(6)]
    eta_cap_raw = min(PredictiveAnalyzer.MAX_ETA_MIN, max(1.0, PredictiveAnalyzer.ETA_MAX_SPAN_RATIO * 20.04 / 60.0))
    eta_cap_floored = math.floor(eta_cap_raw * 100.0) / 100.0
    assert eta_cap_raw == pytest.approx(1.336, abs=1e-9)
    assert eta_cap_floored == 1.33

    for target_eta in (1.335999, 1.329, 1.324):
        inst = {
            "id": "p04",
            "calibration": {"v_min": 0.0, "v_max": 100.0},
            "thresholds": {"h_warn": pts[-1][1] + target_eta},
            "reading": {"value": pts[-1][1], "valid": True},
        }
        res = PredictiveAnalyzer().analyze_series(inst, pts, window_min=60.0, horizon_min=60.0, now_unix=pts[-1][0])
        h_eta = res["thresholds_eta"]["H"]
        for field in ("eta_median_min", "eta_early_min", "eta_late_min"):
            val = h_eta[field]
            if val is not None:
                assert val <= eta_cap_floored
                assert val <= eta_cap_raw
