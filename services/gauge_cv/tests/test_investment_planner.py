"""Property-based тесты многопериодного планировщика (app/investment_planner.py).

Оракулы: полный перебор назначений {не выполнять, период 0..T−1}^N (независимая реализация)
и однопериодный решатель app/ilp_solver.solve_binary_ilp (при T = 1, цель utility).
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ilp_solver import IlpItem, solve_binary_ilp  # noqa: E402
from app.investment_planner import (STATUS_SOURCE, STATUS_USER, Assumption, PlanConfig, PlanItem,  # noqa: E402
                                    capex_matrix, npv_coefficients, pareto_front, risk_coefficients, solve_plan,
                                    utility_coefficients)

R = Assumption(0.12, STATUS_USER, "тест")
SET = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@st.composite
def instance(draw, max_n=6, max_t=3):
    n = draw(st.integers(1, max_n))
    T = draw(st.integers(1, max_t))
    ids = [f"i{k}" for k in range(n)]
    items = []
    for k in range(n):
        req = tuple(sorted(set(draw(st.lists(st.sampled_from(ids), max_size=1))) - {ids[k]})) if draw(st.booleans()) else ()
        latest = draw(st.one_of(st.none(), st.integers(0, T - 1)))
        earliest = draw(st.integers(0, T - 1))
        items.append(PlanItem(
            item_id=ids[k], capex=float(draw(st.integers(0, 50))), annual_benefit=float(draw(st.integers(0, 30))),
            annual_opex=float(draw(st.integers(0, 5))), life_years=draw(st.integers(1, 8)),
            risk=float(draw(st.integers(0, 20))), utility=float(draw(st.integers(-10, 40))),
            group=draw(st.sampled_from(["A", "B"])), mandatory=draw(st.integers(0, 9)) == 0,
            excluded=draw(st.integers(0, 9)) == 0, mutex_group=draw(st.sampled_from([None, None, "m"])),
            requires_ids=req, earliest=min(earliest, latest) if latest is not None else earliest, latest=latest))
    budgets = [float(draw(st.integers(0, 80))) for _ in range(T)]
    cfg = PlanConfig(periods=T, budgets=budgets, discount_rate=R, horizon_years=draw(st.integers(T, T + 6)),
                     carry_over=draw(st.booleans()),
                     capacity=[draw(st.integers(0, 3)) for _ in range(T)] if draw(st.booleans()) else None,
                     max_items=draw(st.one_of(st.none(), st.integers(0, n))),
                     min_per_group={"A": draw(st.integers(0, 2))} if draw(st.booleans()) else None)
    return items, cfg


def brute(items, cfg, coef):
    N, T = len(items), cfg.periods
    cap = capex_matrix(items, cfg)
    idx = {it.item_id: i for i, it in enumerate(items)}
    best = None
    for assign in itertools.product(range(-1, T), repeat=N):
        ok = True
        for i, (it, a) in enumerate(zip(items, assign)):
            lat = T - 1 if it.latest is None else min(T - 1, it.latest)
            if a >= 0 and (it.excluded or a < it.earliest or a > lat):
                ok = False
            if it.mandatory and a < 0:
                ok = False
            if a >= 0:
                for r in it.requires_ids:
                    ab = assign[idx[r]]
                    if ab < 0 or ab > a:
                        ok = False
        if not ok:
            continue
        spend = [sum(cap[i, t] for i, a in enumerate(assign) if a == t) for t in range(T)]
        if cfg.carry_over:
            if any(sum(spend[: t + 1]) > sum(cfg.budgets[: t + 1]) + 1e-7 for t in range(T)):
                continue
        elif any(spend[t] > cfg.budgets[t] + 1e-7 for t in range(T)):
            continue
        if cfg.capacity is not None and any(sum(1 for a in assign if a == t) > cfg.capacity[t] for t in range(T)):
            continue
        sel = [i for i, a in enumerate(assign) if a >= 0]
        if sum(1 for i in sel if items[i].mutex_group == "m") > 1:
            continue
        if cfg.max_items is not None and len(sel) > cfg.max_items:
            continue
        if cfg.min_per_group and sum(1 for i in sel if items[i].group == "A") < cfg.min_per_group["A"]:
            continue
        v = sum(coef[i, a] for i, a in enumerate(assign) if a >= 0)
        if best is None or v > best:
            best = v
    return best


@SET
@given(instance())
def test_matches_bruteforce_npv(inst) -> None:
    items, cfg = inst
    opt = brute(items, cfg, npv_coefficients(items, cfg))
    sol = solve_plan(items, cfg, objective="npv")
    if opt is None:
        assert sol["status"] == "infeasible"
    else:
        assert sol["status"] == "optimal"
        assert sol["objective_value"] == pytest.approx(opt, abs=1e-5)
        assert sol["optimality_gap"] == pytest.approx(0.0, abs=1e-9)
        # спланированный бюджет не превышен
        if not cfg.carry_over:
            assert all(s <= b + 1e-6 for s, b in zip(sol["spend_by_period"], cfg.budgets))


@SET
@given(instance(max_n=5))
def test_matches_bruteforce_risk_and_utility(inst) -> None:
    items, cfg = inst
    for obj, coef in (("risk_years", risk_coefficients(items, cfg)), ("utility", utility_coefficients(items, cfg))):
        opt = brute(items, cfg, coef)
        sol = solve_plan(items, cfg, objective=obj)
        if opt is None:
            assert sol["status"] == "infeasible"
        else:
            assert sol["objective_value"] == pytest.approx(opt, abs=1e-5)


@SET
@given(instance(max_n=8, max_t=1))
def test_single_period_equals_existing_ilp(inst) -> None:
    items, cfg = inst
    cfg.carry_over = False
    cfg.capacity = None
    ilp_items = [IlpItem(item_id=it.item_id, cost=it.capex, utility=it.utility, group=it.group,
                         mandatory=it.mandatory, excluded=it.excluded or it.earliest > 0 or (it.latest is not None and it.latest < 0),
                         mutex_group=it.mutex_group, requires_ids=it.requires_ids) for it in items]
    ref = solve_binary_ilp(ilp_items, budget=cfg.budgets[0], max_items=cfg.max_items,
                           min_per_group=cfg.min_per_group, solver_backend="bnb")
    sol = solve_plan(items, cfg, objective="utility")
    if ref.status == "infeasible":
        assert sol["status"] == "infeasible"
    else:
        assert sol["status"] == "optimal"
        assert sol["objective_value"] == pytest.approx(ref.objective_value, abs=1e-6)


@SET
@given(instance(max_n=6))
def test_budget_monotonic_and_carry_over_dominates(inst) -> None:
    items, cfg = inst
    base = solve_plan(items, cfg, objective="npv")
    cfg2 = PlanConfig(**{**vars(cfg), "budgets": [b * 1.5 + 10 for b in cfg.budgets]})
    more = solve_plan(items, cfg2, objective="npv")
    if base["status"] == "optimal":
        assert more["status"] == "optimal" and more["objective_value"] >= base["objective_value"] - 1e-6
    cfg3 = PlanConfig(**{**vars(cfg), "carry_over": True})
    carry = solve_plan(items, cfg3, objective="npv")
    if base["status"] == "optimal":
        assert carry["objective_value"] >= base["objective_value"] - 1e-6


def _demo():
    items = [PlanItem(f"p{k}", capex=100.0 + 20 * k, annual_benefit=30.0 + 7 * (k % 3), annual_opex=4.0,
                      life_years=8, risk=10.0 + 5 * (k % 4)) for k in range(8)]
    items[3] = PlanItem("p3", capex=160.0, annual_benefit=10.0, annual_opex=2.0, life_years=8, risk=60.0)
    cfg = PlanConfig(periods=3, budgets=[250.0, 250.0, 250.0], discount_rate=R, horizon_years=10)
    return items, cfg


def test_robust_maxmin_properties() -> None:
    items, cfg = _demo()
    scen = [{"benefit_mult": 0.6, "capex_mult": 1.2}, {"benefit_mult": 1.0, "capex_mult": 1.0},
            {"benefit_mult": 1.3, "capex_mult": 1.0}]
    rob = solve_plan(items, cfg, objective="npv", scenarios=scen, robust="maxmin")
    exp = solve_plan(items, cfg, objective="npv", scenarios=scen, robust="expected")
    assert rob["status"] == exp["status"] == "optimal"
    # худший сценарий робастного плана не хуже худшего сценария плана по ожиданию
    assert min(rob["npv_by_scenario"]) >= min(exp["npv_by_scenario"]) - 1e-3
    assert rob["objective_value"] == pytest.approx(min(rob["npv_by_scenario"]), abs=0.02)
    one = solve_plan(items, cfg, objective="npv", scenarios=scen[1:2], robust="maxmin")
    det = solve_plan(items, cfg, objective="npv")
    assert one["objective_value"] == pytest.approx(det["objective_value"], abs=1e-6)


def test_pareto_front_nondominated_with_endpoints() -> None:
    items, cfg = _demo()
    front = pareto_front(items, cfg, n_points=6)
    assert len(front) >= 2
    for p in front:
        assert not any(q["risk_years"] >= p["risk_years"] and q["npv"] >= p["npv"] and q is not p
                       and (q["risk_years"] > p["risk_years"] or q["npv"] > p["npv"]) for q in front)
    best_npv = solve_plan(items, cfg, objective="npv")
    best_risk = solve_plan(items, cfg, objective="risk_years")
    assert max(p["npv"] for p in front) == pytest.approx(best_npv["npv_by_scenario"][0], abs=0.02)
    assert max(p["risk_years"] for p in front) == pytest.approx(best_risk["risk_years"], abs=1e-6)


def test_dependency_order_and_deadline() -> None:
    items = [PlanItem("gw", capex=50.0, annual_benefit=0.0, life_years=10, risk=1.0),
             PlanItem("s1", capex=40.0, annual_benefit=40.0, life_years=10, risk=5.0, requires_ids=("gw",)),
             PlanItem("reg", capex=60.0, annual_benefit=0.0, life_years=10, mandatory=True, latest=1)]
    cfg = PlanConfig(periods=3, budgets=[60.0, 60.0, 60.0], discount_rate=R, horizon_years=10)
    sol = solve_plan(items, cfg, objective="npv")
    per = {s["item_id"]: s["period"] for s in sol["schedule"]}
    assert per["reg"] <= 1
    if "s1" in per:
        assert per["gw"] <= per["s1"]


def test_assumption_and_config_validation() -> None:
    with pytest.raises(ValueError):
        Assumption(0.1, STATUS_SOURCE)  # источник без ссылки
    with pytest.raises(ValueError):
        Assumption(float("nan"), STATUS_USER)
    with pytest.raises(ValueError):
        PlanConfig(periods=2, budgets=[1.0], discount_rate=R).validate([])
    with pytest.raises(ValueError):
        solve_plan([PlanItem("a", capex=1.0, requires_ids=("zz",))], PlanConfig(periods=1, budgets=[5.0], discount_rate=R))
    assert solve_plan([], PlanConfig(periods=1, budgets=[1.0], discount_rate=R))["status"] == "empty"


def test_npv_coefficient_formula() -> None:
    it = PlanItem("a", capex=100.0, annual_benefit=30.0, annual_opex=5.0, life_years=3)
    cfg = PlanConfig(periods=2, budgets=[1e9, 1e9], discount_rate=Assumption(0.1, STATUS_USER), horizon_years=4,
                     escalation=Assumption(0.05, STATUS_USER))
    c = npv_coefficients([it], cfg)
    exp0 = -100 + sum(25 / 1.1 ** y for y in (1, 2, 3))
    exp1 = -100 * 1.05 / 1.1 + sum(25 / 1.1 ** y for y in (2, 3, 4))
    assert c[0, 0] == pytest.approx(exp0)
    assert c[0, 1] == pytest.approx(exp1)
    assert np.all(np.isfinite(c))
