"""MATH-FINAL: `budget_frontier` — дискретная бюджетная кривая, а не фронт Парето.

Кривая строится так: для нескольких бюджетов сетки отдельно решается та же задача 0-1 ILP. Это не гарантирует ни
полноты (между точками сетки есть другие изломы), ни недоминируемости по паре «бюджет — покрытие риска»: при цели
`weighted_utility` (по умолчанию в пульте) покрытие риска не оптимизируется и с ростом бюджета может падать.
Пример ниже это воспроизводит. Гарантировано только то, что доказанный оптимум цели не убывает с ростом бюджета
(множество допустимых портфелей вложено); это проверяется и публикуется в `frontier_meta`.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import investment_planner as ip  # noqa: E402
from app.modernization_optimizer import optimize_modernization_budget  # noqa: E402

DISPATCH = {"instruments": [
    # A: сильный износ, малый эффект; B: умеренный износ, большой экономический эффект
    {"id": "A", "group": "G", "gauge_type": "pressure", "health_score": 10.0, "modernization_needed": True},
    {"id": "B", "group": "G", "gauge_type": "pressure", "health_score": 45.0, "modernization_needed": True},
]}
PASSPORTS = {
    "A": {"custom_capex_rub": 100_000, "custom_downtime_risk_rub_yr": 0},
    "B": {"custom_capex_rub": 150_000, "custom_downtime_risk_rub_yr": 10_000_000},
}


def _solve(**kw):
    return optimize_modernization_budget(dispatch_overview=DISPATCH, passports_by_id=PASSPORTS, budget_rub=120_000,
                                         include_frontier=True, time_limit_s=5.0, solver_backend="bnb", **kw)


def test_risk_coverage_on_budget_curve_is_not_monotone_under_weighted_objective() -> None:
    res = _solve(objective="weighted_utility")
    pts = sorted((p for p in res["budget_frontier"] if p["status"] == "optimal"), key=lambda p: p["budget_rub"])
    cov = [p["risk_coverage_pct"] for p in pts]
    # покрытие риска падает при росте бюджета: точка с большим бюджетом доминируется по паре (бюджет, покрытие)
    assert any(b < a for a, b in zip(cov, cov[1:])), cov
    meta = res["frontier_meta"]
    assert meta["kind"] == "budget_sensitivity_curve"
    assert meta["is_pareto_front"] is False and meta["complete"] is False
    assert "Парето" not in meta["label"]
    # доказанный оптимум цели не убывает с ростом бюджета — это проверяется
    assert meta["objective_nondecreasing"] is True
    obj = [p["objective_value"] for p in pts]
    assert all(b >= a - 1e-4 for a, b in zip(obj, obj[1:])), obj


def test_monotonicity_check_ignores_unproven_points() -> None:
    res = _solve(objective="max_risk_reduction")
    meta = res["frontier_meta"]
    proven = [p for p in res["budget_frontier"] if p.get("optimality_proven")]
    assert meta["objective_nondecreasing"] is (True if len(proven) >= 2 else None)
    assert meta["grid_size"] == len(res["budget_frontier"])


def test_no_pareto_wording_for_budget_curve_in_operator_ui() -> None:
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "js" / "console" / "dispatch.js").read_text(encoding="utf-8")
    assert "Парето" not in html and "Парето" not in js


def test_multiperiod_pareto_front_docstring_states_sampling_limits() -> None:
    doc = ip.pareto_front.__doc__ or ""
    assert "не гарантир" in doc and "выборк" in doc
