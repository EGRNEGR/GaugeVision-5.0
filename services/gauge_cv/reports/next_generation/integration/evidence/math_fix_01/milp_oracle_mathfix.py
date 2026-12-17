"""Повтор независимого перебора аудита (checks/milp_oracle.py) на дереве MATH-FIX-01.

Отличия от оригинала аудита (копия в audit_checks_copy/, оригинал не меняется):
  • дерево кода задаётся аргументом; генератор входов E-OPT-02 читается из каталога аудита (только чтение);
  • режим "nominal": для maxmin в solve_plan явно передаётся budget_policy="nominal" — повтор исторической
    постановки 1 500 + 180 задач без изменений оракула;
  • режим "robust": для maxmin оракул требует бюджет для номинала и CAPEX каждого сценария (новая постановка
    M-02 по умолчанию), решатель вызывается с политикой по умолчанию.
Запуск: python milp_oracle_mathfix.py <дерево> <nominal|robust> <out.json>
"""
import ast
from itertools import product
import json
import math
from pathlib import Path
import random
import sys
import time

AUDIT = Path("C:/Users/Egoru/Documents/GaugeVision-Mathematical-Audit")
TREE = Path(sys.argv[1]).resolve()
MODE = sys.argv[2]
OUT = Path(sys.argv[3])
sys.path.insert(0, str(TREE))

import numpy as np  # noqa: E402
from app.investment_planner import Assumption, PlanConfig, PlanItem, STATUS_USER, solve_plan  # noqa: E402


def original_generator(script="opt_multiperiod_verify.py", name="random_instance", **extra_scope):
    path = AUDIT / "research/research/mathematical" / script
    node = next(n for n in ast.parse(path.read_text(encoding="utf-8")).body
                if isinstance(n, ast.FunctionDef) and n.name == name)
    scope = dict(Assumption=Assumption, PlanConfig=PlanConfig, PlanItem=PlanItem, STATUS_USER=STATUS_USER,
                 **extra_scope)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), scope)
    return scope[node.name]


def costs(item, period, cfg):
    return item.capex * (1 + cfg.escalation.value) ** period


def feasible(items, schedule, cfg, mults=(1.0,)):
    return all(_feasible(items, schedule, cfg, m) for m in mults)


def _feasible(items, schedule, cfg, mult):
    selected = {i.item_id: (i, t) for i, t in zip(items, schedule) if t is not None}
    for i, t in zip(items, schedule):
        if t is None:
            if i.mandatory:
                return False
            continue
        if i.excluded or t < i.earliest or (i.latest is not None and t > i.latest):
            return False
        if any(req not in selected or selected[req][1] > t for req in i.requires_ids):
            return False
    counts = [0] * cfg.periods
    spend = [0.0] * cfg.periods
    groups, mutex = {}, set()
    for i, t in selected.values():
        counts[t] += 1
        spend[t] += costs(i, t, cfg) * mult
        groups[i.group] = groups.get(i.group, 0) + 1
        if i.mutex_group:
            if i.mutex_group in mutex:
                return False
            mutex.add(i.mutex_group)
    if cfg.max_items is not None and len(selected) > cfg.max_items:
        return False
    if any(groups.get(g, 0) < v for g, v in (cfg.min_per_group or {}).items()):
        return False
    if any(groups.get(g, 0) > v for g, v in (cfg.max_per_group or {}).items()):
        return False
    if cfg.capacity is not None and any(x > y for x, y in zip(counts, cfg.capacity)):
        return False
    if cfg.carry_over:
        return all(math.fsum(spend[:t]) <= math.fsum(cfg.budgets[:t]) + 1e-8 for t in range(1, cfg.periods + 1))
    return all(x <= y + 1e-8 for x, y in zip(spend, cfg.budgets))


def score(items, schedule, cfg, objective, scenarios, probs, robust):
    calendar_end = cfg.horizon_years if cfg.horizon_years is not None else cfg.periods + 10
    discount = 1 / (1 + cfg.discount_rate.value)

    def item_scores(i, t, s):
        if t is None:
            return 0.0, 0.0, 0.0
        flows = {t: -costs(i, t, cfg) * s.get("capex_mult", 1.0)}
        for year in range(t + 1, calendar_end + 1):
            if year - t <= i.life_years:
                flows[year] = i.annual_benefit * s.get("benefit_mult", 1.0) - i.annual_opex
        return sum(f * discount ** year for year, f in flows.items()), i.risk * max(0, calendar_end - t), i.utility * discount ** t

    scenarios = scenarios or [{}]
    if objective in ("utility", "risk_years"):
        scores = [item_scores(i, t, scenarios[0]) for i, t in zip(items, schedule)]
        return math.fsum(s[2 if objective == "utility" else 1] for s in scores)
    results = []
    for s in scenarios:
        npv = math.fsum(item_scores(i, t, s)[0] for i, t in zip(items, schedule))
        if objective == "weighted":
            risk = math.fsum(item_scores(i, t, s)[1] for i, t in zip(items, schedule))
            profiles = [[item_scores(i, t, s) for t in list(range(cfg.periods)) + [None]] for i in items]
            norm_npv = max(1e-9, sum(max(x[0] for x in p) for p in profiles))
            norm_risk = max(1e-9, sum(max(x[1] for x in p) for p in profiles))
            npv = 50 * (npv / norm_npv + risk / norm_risk)
        results.append(npv)
    return min(results) if robust == "maxmin" else math.fsum(p * v for p, v in zip(probs or [1 / len(results)] * len(results), results))


def check(items, cfg, objective, *, scenarios=None, probs=None, robust="expected"):
    value = lambda schedule: score(items, schedule, cfg, objective, scenarios, probs, robust)  # noqa: E731
    mults, kw = (1.0,), {}
    if robust == "maxmin":
        if MODE == "robust":
            mults = tuple(dict.fromkeys([1.0] + [s.get("capex_mult", 1.0) for s in (scenarios or [])]))
        else:
            kw = {"budget_policy": "nominal"}
    reference = max((value(s) for s in product((None, *range(cfg.periods)), repeat=len(items))
                     if feasible(items, s, cfg, mults)), default=None)
    answer = solve_plan(items, cfg, objective=objective, scenarios=scenarios, scenario_probs=probs, robust=robust, **kw)
    if reference is None:
        return answer["status"] == "infeasible", False, reference, answer
    by_id = {i.item_id: i for i in items}
    returned = {row["item_id"]: row["period"] for row in answer.get("schedule", [])}
    schedule = tuple(returned.get(i) for i in by_id)
    is_close = lambda x, y: abs(x - y) <= max(7e-7, 16 * math.ulp(y))  # noqa: E731
    matched = (answer["status"] == "optimal" and len(returned) == len(answer["schedule"])
               and set(returned) <= set(by_id) and feasible(items, schedule, cfg, mults)
               and is_close(value(schedule), reference) and is_close(answer["objective_value"], reference))
    return matched, True, reference, answer


def extra_cases():
    rng = random.Random(248390)
    for k in range(180):
        periods = rng.randint(1, 3)
        size = rng.randint(1, 4)
        items = [PlanItem(
            str(j), rng.randint(2, 45), rng.randint(-4, 24), rng.randint(0, 8),
            rng.randint(0, 6), rng.randint(0, 15), group="A" if j % 2 else "B",
            mandatory=rng.random() < .15, excluded=rng.random() < .05,
            earliest=rng.randrange(periods), mutex_group="m" if rng.random() < .25 else None,
            requires_ids=(str(j - 1),) if j and rng.random() < .35 else (),
        ) for j in range(size)]
        cfg = PlanConfig(periods, [rng.randint(0, 75) for _ in range(periods)],
                         Assumption(rng.choice([-.1, 0., .18]), STATUS_USER),
                         horizon_years=rng.randint(1, 8),
                         escalation=Assumption(rng.choice([-.15, 0., .3]), STATUS_USER),
                         carry_over=bool(k % 2), max_per_group={"A": rng.randint(0, 2)})
        obj = "npv" if k % 3 else "weighted"
        yield items, cfg, obj, {"scenarios": [{"benefit_mult": .7, "capex_mult": .9},
                                               {"benefit_mult": 1.2, "capex_mult": 1.4}],
                                "probs": [.3, .7], "robust": "maxmin" if (k // 2) % 2 else "expected"}


def run():
    start = time.perf_counter()
    rng = np.random.default_rng(20261130)
    gen = original_generator()
    original = ((*gen(rng), ("npv", "risk_years", "utility")[k % 3], {}) for k in range(1500))
    ans = {"mode": MODE, "tree": str(TREE)}
    for suite, cases in (("original_inputs", original), ("additional_inputs", extra_cases())):
        result = dict(total=0, matched=0, feasible=0, mismatches=[], modes={})
        for k, (items, cfg, obj, kwargs) in enumerate(cases):
            match, is_feasible, optimum, answer = check(items, cfg, obj, **kwargs)
            mode = obj + "/" + kwargs.get("robust", "single")
            bucket = result["modes"].setdefault(mode, [0, 0])
            bucket[0] += 1
            bucket[1] += int(match)
            result["total"] += 1
            result["matched"] += int(match)
            result["feasible"] += int(is_feasible)
            if not match:
                result["mismatches"].append(dict(case=k, status=answer["status"], expected=optimum,
                                                 got=answer.get("objective_value")))
        ans[suite] = result
    ans["elapsed_s"] = round(time.perf_counter() - start, 3)
    return ans


if __name__ == "__main__":
    OUT.write_text(json.dumps(run(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(OUT)
