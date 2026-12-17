"""MATH-FIX-01 / M-01: статусы многопериодного MILP и API без необработанных исключений.

Пример аудита: пустой набор, обязательный CAPEX 100 при бюджете 0 и тайм-аут без incumbent возвращали из ядра
результат без `assumptions`, и `/api/optimizer/multiperiod` падал `KeyError` во всех трёх случаях; «Model error»
HiGHS классифицировался как `infeasible`.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import investment_planner as ip  # noqa: E402

R0 = ip.Assumption(0.0, ip.STATUS_USER)
KEYS = {"status", "has_feasible_solution", "objective", "robust", "objective_value", "dual_bound", "optimality_gap",
        "gap_tolerance", "schedule", "x", "spend_by_period", "budgets", "npv_by_scenario", "risk_years",
        "verification", "assumptions", "message", "solve_time_ms"}


def _check_schema(res: dict) -> None:
    assert KEYS <= set(res), KEYS - set(res)
    if not res["has_feasible_solution"]:
        assert res["schedule"] == [] and res["objective_value"] is None and res["status"] != "optimal"


def test_empty_infeasible_and_timeout_share_one_schema() -> None:
    cfg = ip.PlanConfig(1, [100.0], R0)
    empty = ip.solve_plan([], cfg)
    _check_schema(empty)
    assert empty["status"] == "empty" and empty["has_feasible_solution"] and empty["objective_value"] == 0.0
    quota = ip.solve_plan([], ip.PlanConfig(1, [100.0], R0, min_per_group={"A": 1}))
    _check_schema(quota)
    assert quota["status"] == "infeasible"  # квота min(A)=1 при пустом наборе невыполнима (было «empty»)
    mand = ip.solve_plan([ip.PlanItem("A", 100, 500, mandatory=True)], ip.PlanConfig(1, [0.0], R0))
    _check_schema(mand)
    assert mand["status"] == "infeasible"
    timeout = ip.solve_plan([ip.PlanItem(str(j), j + 1, 200 - j) for j in range(24)],
                            ip.PlanConfig(3, [73, 56, 89], R0), time_limit_s=0.0)
    _check_schema(timeout)
    assert timeout["status"] == "time_limit" and not timeout["has_feasible_solution"]


def test_time_limit_with_incumbent_is_feasible_not_optimal_and_verified() -> None:
    items = [ip.PlanItem(str(j), 7 + j % 5, 50 + (j * 37) % 41, 3) for j in range(60)]
    cfg = ip.PlanConfig(5, [40.0] * 5, R0)
    res = ip.solve_plan(items, cfg, time_limit_s=0.05)
    _check_schema(res)
    if res["has_feasible_solution"] and res["status"] == "time_limit":
        assert res["schedule"] and res["verification"] == {"checked": True, "violations": []}
        assert res["optimality_gap"] is None or res["optimality_gap"] >= 0
        periods = {r["item_id"]: r["period"] for r in res["schedule"]}
        assert ip.verify_plan(items, cfg, [periods.get(i.item_id) for i in items]) == []
    else:  # быстрый CPU успел доказать оптимум — тогда статус обязан быть optimal с gap 0
        assert res["status"] == "optimal" and res["optimality_gap"] == 0.0


def test_model_error_is_numerical_error_not_infeasible() -> None:
    res = ip.solve_plan([ip.PlanItem("long_escalation", 1000, risk=1)],
                        ip.PlanConfig(40, [5e9] * 40, R0, escalation=ip.Assumption(5.0, ip.STATUS_USER)),
                        objective="risk_years")
    _check_schema(res)
    assert res["status"] in ("numerical_error", "optimal")
    if res["status"] == "numerical_error":
        assert "Model error" in (res["message"] or "")


def test_solver_answers_without_solution_or_with_invalid_plan_are_not_returned_as_plan() -> None:
    items = [ip.PlanItem("A", 100, 300), ip.PlanItem("B", 100, 300)]
    cfg = ip.PlanConfig(1, [100.0], R0)
    for fake in (SimpleNamespace(status=0, x=None, message="ok without x"),
                 SimpleNamespace(status=1, x=None, message="Time limit reached")):
        with patch.object(ip, "milp", return_value=fake):
            res = ip.solve_plan(items, cfg)
        _check_schema(res)
        assert res["status"] in ("error", "time_limit") and not res["has_feasible_solution"]
    # «оптимальный» ответ решателя, нарушающий бюджет (оба по 100 при бюджете 100), отклоняется проверкой
    bad = SimpleNamespace(status=0, x=np.array([1.0, 1.0]), fun=-400.0, message="Optimal", mip_gap=0.0,
                          mip_dual_bound=-400.0)
    with patch.object(ip, "milp", return_value=bad):
        res = ip.solve_plan(items, cfg)
    _check_schema(res)
    assert res["status"] == "numerical_error" and res["verification"]["violations"]


async def _api(cands, budgets, **extra):
    from app import main
    svc = SimpleNamespace(_flush_db=AsyncMock(), public_instruments=lambda: [], events=SimpleNamespace(list=lambda **k: []),
                          analytics_executor=None, dispatch=SimpleNamespace(overview=lambda *a: {}),
                          stream_telemetry_map=lambda: {}, compute_predictive_overview=AsyncMock(return_value={}),
                          get_merged_passports=AsyncMock(return_value={}))
    req = main.MultiPeriodRequest(budgets=budgets, discount_rate=0.0, life_years=1, **extra)
    with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()), \
            patch.object(main, "build_modernization_candidates", return_value=cands):
        return await main.api_optimizer_multiperiod(req, SimpleNamespace(client=None),
                                                    {"username": "t", "role": "engineer"})


CAND = dict(instrument_id="A", capex_rub=100, risk_avoided_rub_yr=500, rounds_savings_rub_yr=50,
            opex_rub_yr=30, risk_reduction_points=1, mandatory=True)


def test_api_returns_documented_statuses_instead_of_key_error() -> None:
    empty = asyncio.run(_api([], [100]))
    assert empty["status"] == "empty" and empty["selected"] == [] and "life_years" in empty["assumptions"]
    inf = asyncio.run(_api([CAND], [0]))
    assert inf["status"] == "infeasible" and inf["selected"] == [] and not inf["has_feasible_solution"]
    assert inf["summary"]["total_capex_rub"] == 0 and inf["kind"] == "multiperiod"
    pos = asyncio.run(_api([CAND], [100]))
    assert pos["status"] == "optimal" and pos["objective_value"] == 420.0
    assert [s["instrument_id"] for s in pos["selected"]] == ["A"] and pos["summary"]["total_capex_rub"] == 100


def test_api_timeout_without_incumbent_is_not_saved() -> None:
    from app import main
    from fastapi import HTTPException
    save = AsyncMock(return_value={"id": 1})
    no_inc = SimpleNamespace(status=1, x=None, message="Time limit reached")
    with patch.object(ip, "milp", return_value=no_inc), patch.object(main.db, "save_modernization_plan", save):
        res = asyncio.run(_api([CAND], [100]))
        assert res["status"] == "time_limit" and res["selected"] == [] and not res["has_feasible_solution"]
        with pytest.raises(HTTPException) as err:
            asyncio.run(_api([CAND], [100], save_as="план"))
    assert err.value.status_code == 422 and not save.called
