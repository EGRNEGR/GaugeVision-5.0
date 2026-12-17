"""MATH-FIX-01 / M-04: обязательная позиция не пропадает из плана.

Пример аудита: `mandatory_ids={"missing"}` молча игнорировался; существующий обязательный A исчезал при фильтре
другой группы, и оптимизатор возвращал «оптимальный» план без обязательной позиции. Требование: неизвестный или
отфильтрованный обязательный ID, конфликт обязательности и нехватка бюджета дают диагностику и статус
invalid_input / infeasible; выданный план независимо сверяется с обязательными позициями.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import investment_planner as ip  # noqa: E402
from app.modernization_optimizer import optimize_modernization_budget  # noqa: E402

DISPATCH = {"instruments": [
    {"id": "A", "group": "A-group", "gauge_type": "pressure", "health_score": 50.0, "modernization_needed": True},
    {"id": "B", "group": "B-group", "gauge_type": "pressure", "health_score": 40.0, "modernization_needed": True},
]}


async def _multi(**extra):
    from app import main
    svc = SimpleNamespace(_flush_db=AsyncMock(), public_instruments=lambda: [], events=SimpleNamespace(list=lambda **k: []),
                          analytics_executor=None, dispatch=SimpleNamespace(overview=lambda *a: DISPATCH),
                          stream_telemetry_map=lambda: {}, compute_predictive_overview=AsyncMock(return_value={}),
                          get_merged_passports=AsyncMock(return_value={}))
    body = dict(budgets=[10_000_000], discount_rate=0.0, life_years=5)
    body.update(extra)
    req = main.MultiPeriodRequest(**body)
    with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()):
        return await main.api_optimizer_multiperiod(req, SimpleNamespace(client=None),
                                                    {"username": "t", "role": "engineer"})


def test_unknown_mandatory_id_is_invalid_input_not_ignored() -> None:
    res = asyncio.run(_multi(mandatory_ids=["missing"]))
    assert res["status"] == "invalid_input" and not res["has_feasible_solution"] and res["selected"] == []
    assert res["mandatory_scope"]["unknown"] == ["missing"] and res["infeasibility_reasons"]


def test_mandatory_filtered_by_group_is_infeasible_not_dropped() -> None:
    res = asyncio.run(_multi(mandatory_ids=["A"], group="B-group"))
    assert res["status"] == "infeasible" and res["selected"] == []
    assert res["mandatory_scope"]["out_of_scope"] == ["A"]
    ok = asyncio.run(_multi(mandatory_ids=["A"], group="A-group"))
    assert ok["status"] == "optimal" and [s["instrument_id"] for s in ok["selected"]] == ["A"]


def test_mandatory_and_excluded_conflict_and_budget_shortage_are_infeasible_with_reasons() -> None:
    conf = asyncio.run(_multi(mandatory_ids=["A"], excluded_ids=["A"]))
    assert conf["status"] == "infeasible" and conf["mandatory_scope"]["conflicts"] == ["A"]
    poor = asyncio.run(_multi(mandatory_ids=["A", "B"], budgets=[1.0]))
    assert poor["status"] == "infeasible" and poor["selected"] == []
    assert any("CAPEX обязательных" in r for r in poor["infeasibility_reasons"])


def test_core_mandatory_semantics_window_mutex_dependency() -> None:
    r0 = ip.Assumption(0.0, ip.STATUS_USER)
    cfg = ip.PlanConfig(2, [100.0, 100.0], r0)
    cases = {
        "empty_window": [ip.PlanItem("A", 10, 50, mandatory=True, earliest=3)],
        "mutex": [ip.PlanItem("A", 10, 50, mandatory=True, mutex_group="m"),
                  ip.PlanItem("B", 10, 50, mandatory=True, mutex_group="m")],
        "needs_excluded": [ip.PlanItem("A", 10, 50, mandatory=True, requires_ids=("B",)),
                           ip.PlanItem("B", 10, 50, excluded=True)],
    }
    for name, items in cases.items():
        res = ip.solve_plan(items, cfg)
        assert res["status"] == "infeasible" and res["infeasibility_reasons"], name
    # обязательная позиция с зависимостью: оба выполняются, предшественник не позже
    dep = [ip.PlanItem("A", 60, 1, mandatory=True, requires_ids=("B",)), ip.PlanItem("B", 60, -5)]
    res = ip.solve_plan(dep, cfg)
    per = {r["item_id"]: r["period"] for r in res["schedule"]}
    assert res["status"] == "optimal" and per["B"] <= per["A"]
    assert ip.verify_plan(dep, cfg, [per.get(i.item_id) for i in dep]) == []


def test_single_period_optimizer_reports_lost_mandatory() -> None:
    res = optimize_modernization_budget(dispatch_overview=DISPATCH, budget_rub=10_000_000, mandatory_ids=["missing"],
                                        include_frontier=False)
    assert res["status"] == "invalid_input" and res["selected"] == []
    res = optimize_modernization_budget(dispatch_overview=DISPATCH, budget_rub=10_000_000, mandatory_ids=["A"],
                                        group_filter="B-group", include_frontier=False)
    assert res["status"] == "infeasible" and res["solver"]["infeasibility_reason"]
    ok = optimize_modernization_budget(dispatch_overview=DISPATCH, budget_rub=10_000_000, mandatory_ids=["A"],
                                       group_filter="A-group", include_frontier=False)
    assert ok["status"] == "optimal" and [r["instrument_id"] for r in ok["selected"]] == ["A"]
