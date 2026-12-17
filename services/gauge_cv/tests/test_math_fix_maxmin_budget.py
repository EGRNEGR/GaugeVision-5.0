"""MATH-FIX-01 / M-02: maxmin и бюджет при сценариях CAPEX.

Пример аудита: CAPEX 100, бюджет 100, сценарии ×1 и ×2, чистый эффект 290. `maxmin` выбирал мероприятие (NPV
сценариев 190 и 90), хотя во втором сценарии CAPEX 200 — дефицит 100: робастность применялась только к цели.
Принятая постановка (документирована в solve_plan): budget_policy="robust" — бюджеты выполняются для номинала и
CAPEX каждого сценария; по умолчанию для maxmin; "nominal" — явный номинальный режим с выводом сценарных затрат.
Цель maxmin (максимум худшего NPV) не меняется.
"""
from __future__ import annotations

import asyncio
import math
import random
import sys
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import investment_planner as ip  # noqa: E402

R0 = ip.Assumption(0.0, ip.STATUS_USER)
SCEN = [dict(capex_mult=1.0), dict(capex_mult=2.0)]


def test_audit_example_maxmin_respects_budget_in_every_scenario() -> None:
    one = ip.PlanConfig(1, [100.0], R0, horizon_years=1)
    a = ip.PlanItem("A", 100, 300, 10)
    rob = ip.solve_plan([a], one, scenarios=SCEN, robust="maxmin")
    assert rob["status"] == "optimal" and rob["schedule"] == [] and rob["objective_value"] == 0.0
    assert rob["budget_policy"] == "robust" and rob["budget_capex_mults"] == [1.0, 2.0]
    assert rob["budget_ok_by_scenario"] == [True, True]
    mand = ip.solve_plan([ip.PlanItem("A", 100, 300, 10, mandatory=True)], one, scenarios=SCEN, robust="maxmin")
    assert mand["status"] == "infeasible" and any("множитель 2" in r for r in mand["infeasibility_reasons"])
    # явный номинальный режим: прежний выбор, но перерасход по сценарию ×2 показан, а не скрыт
    nom = ip.solve_plan([a], one, scenarios=SCEN, robust="maxmin", budget_policy="nominal")
    assert nom["budget_policy"] == "nominal" and [r["item_id"] for r in nom["schedule"]] == ["A"]
    assert nom["npv_by_scenario"] == [190.0, 90.0] and nom["objective_value"] == 90.0
    assert nom["spend_by_scenario"] == [[100.0], [200.0]] and nom["budget_ok_by_scenario"] == [True, False]
    # expected по умолчанию номинальный; робастный включается явно
    exp = ip.solve_plan([a], one, scenarios=SCEN)
    assert exp["budget_policy"] == "nominal" and exp["schedule"]
    assert ip.solve_plan([a], one, scenarios=SCEN, budget_policy="robust")["schedule"] == []


def _npv(it, t, cfg, s):
    if t is None:
        return 0.0
    r, e, H = cfg.discount_rate.value, cfg.escalation.value, cfg.horizon
    v = -it.capex * s.get("capex_mult", 1.0) * (1 + e) ** t / (1 + r) ** t
    for y in range(t + 1, H + 1):
        if y - t <= it.life_years:
            v += (it.annual_benefit * s.get("benefit_mult", 1.0) - it.annual_opex) / (1 + r) ** y
    return v


def _feasible_all(items, sched, cfg, mults):
    return not ip.verify_plan(items, cfg, list(sched), capex_mults=mults) and all(
        _budget_ok(items, sched, cfg, m) for m in mults)


def _budget_ok(items, sched, cfg, m):
    """Вторая, отдельная от verify_plan проверка бюджета (по определению)."""
    e = cfg.escalation.value
    spend = [sum(it.capex * m * (1 + e) ** t for it, t in zip(items, sched) if t == p) for p in range(cfg.periods)]
    if cfg.carry_over:
        return all(sum(spend[:k]) <= sum(cfg.budgets[:k]) + 1e-8 for k in range(1, cfg.periods + 1))
    return all(x <= b + 1e-8 for x, b in zip(spend, cfg.budgets))


def test_bruteforce_maxmin_robust_budget_random_instances() -> None:
    rng = random.Random(20261201)
    checked = feasible = 0
    wrong: list[int] = []
    for k in range(240):
        T, N = rng.randint(1, 3), rng.randint(1, 4)
        items = [ip.PlanItem(str(j), rng.randint(0, 45), rng.randint(-4, 30), rng.randint(0, 8),
                             life_years=rng.randint(1, 6), group="A" if j % 2 else "B",
                             mandatory=rng.random() < 0.15, mutex_group="m" if rng.random() < 0.2 else None,
                             earliest=rng.randrange(T), requires_ids=(str(j - 1),) if j and rng.random() < 0.3 else ())
                 for j in range(N)]
        budgets = [rng.choice([0, 0, 20, 40, 75]) if rng.random() < 0.3 else rng.randint(0, 75) for _ in range(T)]
        cfg = ip.PlanConfig(T, budgets, ip.Assumption(rng.choice([0.0, 0.1]), ip.STATUS_USER),
                            horizon_years=rng.randint(T, 8), escalation=ip.Assumption(rng.choice([0.0, 0.2]), ip.STATUS_USER),
                            carry_over=bool(k % 2))
        scen = rng.choice([[dict(capex_mult=0.9, benefit_mult=0.7), dict(capex_mult=1.4, benefit_mult=1.2)],
                           [dict(capex_mult=1.0), dict(capex_mult=2.0), dict(capex_mult=1.3, benefit_mult=0.5)],
                           [dict(capex_mult=0.5)]])
        mults = tuple(dict.fromkeys([1.0] + [s.get("capex_mult", 1.0) for s in scen]))
        value = lambda sch: min(math.fsum(_npv(i, t, cfg, s) for i, t in zip(items, sch)) for s in scen)  # noqa: E731
        ref = max((value(s) for s in product((None, *range(T)), repeat=N) if _feasible_all(items, s, cfg, mults)),
                  default=None)
        res = ip.solve_plan(items, cfg, scenarios=scen, robust="maxmin")
        checked += 1
        if ref is None:
            assert res["status"] == "infeasible", k
            continue
        feasible += 1
        got = {r["item_id"]: r["period"] for r in res["schedule"]}
        sched = tuple(got.get(i.item_id) for i in items)
        ok = (res["status"] == "optimal" and _feasible_all(items, sched, cfg, mults)
              and abs(value(sched) - ref) <= 1e-6 and abs(res["objective_value"] - ref) <= 1e-6)  # равнооптимальные
        if not ok:
            wrong.append(k)  # неверный план/значение по робастной постановке (поведенческая ошибка)
        elif not all(res.get("budget_ok_by_scenario") or [False]):
            wrong.append(-k - 1)  # отчёт о сценарных затратах отсутствует или противоречит плану
    assert [k for k in wrong if k >= 0] == [], "поведенческие расхождения с перебором"
    assert wrong == [] and checked == 240 and 0 < feasible < 240


def test_api_passes_budget_policy_and_reports_it() -> None:
    from app import main
    cand = dict(instrument_id="A", capex_rub=100, risk_avoided_rub_yr=280, rounds_savings_rub_yr=10,
                opex_rub_yr=0, risk_reduction_points=1)
    svc = SimpleNamespace(_flush_db=AsyncMock(), public_instruments=lambda: [], events=SimpleNamespace(list=lambda **k: []),
                          analytics_executor=None, dispatch=SimpleNamespace(overview=lambda *a: {}),
                          stream_telemetry_map=lambda: {}, compute_predictive_overview=AsyncMock(return_value={}),
                          get_merged_passports=AsyncMock(return_value={}))

    async def call(**extra):
        req = main.MultiPeriodRequest(budgets=[100], discount_rate=0.0, life_years=1, horizon_years=1, robust="maxmin",
                                      scenarios=[{"capex_mult": 1.0}, {"capex_mult": 2.0}], **extra)
        with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()), \
                patch.object(main, "build_modernization_candidates", return_value=[cand]):
            return await main.api_optimizer_multiperiod(req, SimpleNamespace(client=None),
                                                        {"username": "t", "role": "engineer"})
    rob = asyncio.run(call())
    assert rob["selected"] == [] and rob["budget_policy"] == "robust"
    nom = asyncio.run(call(budget_policy="nominal"))
    assert nom["budget_policy"] == "nominal" and nom["budget_ok_by_scenario"] == [True, False]
    assert [s["instrument_id"] for s in nom["selected"]] == ["A"]
