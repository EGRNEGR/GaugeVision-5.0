"""MATH-FINAL: точки бюджетной кривой (`budget_frontier`) не выдают нерешённую задачу за недопустимую.

Дефект (C3, 6c4fe47): в `optimize_modernization_budget` любая точка кривой без допустимого решения получала
`status = "infeasible"` с нулевыми покрытием, эффектом и целью — в том числе тайм-аут решателя без incumbent и
отмена. Недопустимость при этом не доказана, а нули читаются как «при этом бюджете ничего сделать нельзя».
Отмена с найденным допустимым решением тоже превращалась в `infeasible`.

Требования:
  • `infeasible` — только если решатель доказал недопустимость;
  • иной исход без проверенного решения → `not_computed` с причиной (статус решателя) и без числовых полей;
  • у рассчитанной точки — признак доказанной оптимальности (`optimality_proven`) и gap;
  • `frontier_complete = False`, если есть нерассчитанные точки.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import modernization_optimizer as mo  # noqa: E402
from app.ilp_solver import IlpSolution  # noqa: E402

DISPATCH = {"instruments": [
    {"id": f"P{i}", "group": "G", "gauge_type": "pressure", "health_score": 40.0 + 5 * i, "modernization_needed": True}
    for i in range(5)
]}

NUMERIC_KEYS = ("objective_value", "total_risk_reduction", "risk_coverage_pct", "total_net_annual_effect_rub",
                "total_capex_rub", "selected_count")


def _run(monkeypatch, fake_outcomes):
    """Основная задача решается настоящим решателем, точки кривой — по очереди подменёнными исходами
    (None — настоящий решатель)."""
    real = mo.solve_binary_ilp
    calls = {"n": 0}

    def fake(items, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(items, **kw)
        k = calls["n"] - 2
        out = fake_outcomes[k % len(fake_outcomes)]
        return real(items, **kw) if out is None else out

    monkeypatch.setattr(mo, "solve_binary_ilp", fake)
    return mo.optimize_modernization_budget(dispatch_overview=DISPATCH, budget_rub=200_000,
                                            objective="max_risk_reduction", include_frontier=True,
                                            time_limit_s=5.0, solver_backend="bnb")


def test_unsolved_frontier_points_are_not_reported_infeasible(monkeypatch) -> None:
    outcomes = [
        IlpSolution(status="time_limit", has_feasible_solution=False,
                    infeasibility_reason="Превышен лимит времени решателя до нахождения допустимого решения."),
        IlpSolution(status="cancelled", has_feasible_solution=False),
        None,
    ]
    res = _run(monkeypatch, outcomes)
    fr = res["budget_frontier"]
    assert len(fr) >= 3
    # ни один из подменённых исходов не доказывает недопустимость
    assert not any(p["status"] == "infeasible" for p in fr), fr
    unsolved = [p for p in fr if p["status"] == "not_computed"]
    assert {p["reason"] for p in unsolved} >= {"time_limit", "cancelled"}
    for p in unsolved:
        assert not any(k in p for k in NUMERIC_KEYS), p   # «не вычислено», а не нулевой эффект
    assert res["frontier_complete"] is False


def test_cancelled_with_incumbent_is_not_infeasible(monkeypatch) -> None:
    inc = IlpSolution(status="cancelled", selected_ids=["P0"], objective_value=1.0, total_cost=1.0,
                      has_feasible_solution=True)
    res = _run(monkeypatch, [inc])
    assert res["budget_frontier"] and not any(p["status"] == "infeasible" for p in res["budget_frontier"])


def test_proven_infeasible_point_stays_infeasible_and_solved_points_carry_optimality_flag() -> None:
    # обязательная позиция дороже части бюджетов сетки: недопустимость доказана решателем
    disp = {"instruments": DISPATCH["instruments"]}
    res = mo.optimize_modernization_budget(dispatch_overview=disp, budget_rub=10_000, mandatory_ids=["P0", "P1"],
                                           objective="max_risk_reduction", include_frontier=True,
                                           time_limit_s=5.0, solver_backend="bnb")
    fr = res["budget_frontier"]
    infeasible = [p for p in fr if p["status"] == "infeasible"]
    assert infeasible and all(p["budget_rub"] < res["summary"]["mandatory_capex_rub"] for p in infeasible)
    solved = [p for p in fr if p["status"] in ("optimal", "time_limit")]
    assert solved
    for p in solved:
        assert p["optimality_proven"] is (p["status"] == "optimal")
        assert "optimality_gap" in p
    assert res["frontier_complete"] is True
