"""
EngineeringPlan — план модернизации КИПиА (результат оптимизации бюджета).

Основа — вывод `modernization_optimizer.optimize_modernization_budget` и таблица `modernization_plans`
(`result_json`). Ключи вывода сохраняются; обязательно только то, без чего план не интерпретировать
(`status`, `budget_rub`, `objective`). Денежные величины — целые рубли, как в коде.

Семантика:
  • `status` берётся из решателя (`optimal`, `time_limit`, `cancelled`, `infeasible`, `empty`, …) — открытый
    список; план со статусом, отличным от `optimal`, нельзя выдавать как оптимальный;
  • кривая `budget_frontier` может содержать точки `status = "not_computed"` (лимит времени, отмена или иной
    исход решателя без проверенного решения; статус решателя — в `reason`) — это «не вычислено», а не «нулевой
    эффект»; `infeasible` — только доказанная решателем недопустимость; у рассчитанной точки
    `optimality_proven = False` при `status = "time_limit"`;
  • `economics.basis`: `demo` — иллюстративные расценки (`demo_pricing`), `user_supplied` — введены
    пользователем, `None` — не известно. Расчёт по `demo` не является сметой;
  • воспроизводимость: `input_digest` (SHA-256 канонического JSON входов), `solver_backend`, `time_limit_s`,
    `seed` (если решатель случаен). 3.1 их не публикует — остаются `None`, пока владелец не добавит.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from .common import NgModel, OptFloat, UtcIso, finite_or_none


class PlanItem(NgModel):
    """Позиция плана (строка `selected[]` / `deferred[]`). Минимум — идентификатор и стоимость."""

    instrument_id: str
    capex_rub: int | None = None
    selected: bool | None = None
    mandatory: bool | None = None
    excluded: bool | None = None
    mandatory_reasons: list[str] | None = None
    code: str | None = None
    name: str | None = None
    group: str | None = None
    gauge_type: str | None = None
    criticality_class: int | None = None
    root_cause: str | None = None
    health_score: OptFloat = None
    trend_class: str | None = None
    eta_alert_min: OptFloat = None
    breach_prob_alert_horizon: OptFloat = None
    risk_reduction_points: OptFloat = None
    utility_score: OptFloat = None
    net_annual_effect_rub_yr: int | None = None
    payback_years: OptFloat = None
    replacement: dict[str, Any] | str | None = None


class SolverInfo(NgModel):
    """`solver` в выводе 3.1 (`ilp_solver.IlpSolution.to_dict`). Все поля необязательны."""

    status: str | None = None
    solver_name: str | None = None
    optimality_gap: OptFloat = None
    objective_value: OptFloat = None
    upper_bound: OptFloat = None
    solve_time_ms: OptFloat = None
    nodes_explored: int | None = None
    has_feasible_solution: bool | None = None
    infeasibility_reason: str | None = None


class PlanEconomics(NgModel):
    basis: Literal["demo", "user_supplied"] | None = None
    config: dict[str, Any] | None = None


class PlanReproducibility(NgModel):
    input_digest: str | None = None
    solver_backend: str | None = None
    time_limit_s: OptFloat = None
    seed: int | None = None
    source_forecast_ids: list[str] | None = None
    """Какие прогнозы (`ForecastResult.experiment_id`/id снимков) использованы входом; `None` — не фиксировалось."""


class EngineeringPlan(NgModel):
    plan_id: int | None = None
    name: str | None = None
    created_at: UtcIso = None
    computed_at: UtcIso = None
    created_by: str | None = None

    status: str
    objective: str
    budget_rub: int | None = None
    """Бюджет однопериодного плана; у многопериодного — `None`, бюджеты по периодам в `budgets`."""
    budgets: list[float] | None = None
    weights: dict[str, float] | None = None
    constraints: dict[str, Any] | None = None
    solver: SolverInfo | None = None
    summary: dict[str, Any] | None = None
    selected: list[PlanItem] | None = None
    deferred: list[PlanItem] | None = None
    greedy_comparison: dict[str, Any] | None = None
    budget_frontier: list[dict[str, Any]] | None = None
    frontier_complete: bool | None = None
    elapsed_s: OptFloat = None
    # --- многопериодный план (MATH-REQ-04, `investment_planner.solve_plan`); у однопериодного — None ---
    schedule: list[dict[str, Any]] | None = None
    """Календарь: `{item_id, period, capex}`."""
    spend_by_period: list[float] | None = None
    npv_by_scenario: list[float] | None = None
    risk_years: OptFloat = None
    optimality_gap: OptFloat = None
    dual_bound: OptFloat = None
    gap_tolerance: OptFloat = None
    assumptions: dict[str, Any] | None = None
    """Экономические допущения с происхождением (статус «предположение пользователя» и т. п.); значения по умолчанию
    в многопериодный план не подставляются."""

    economics: PlanEconomics | None = None
    reproducibility: PlanReproducibility | None = None

    @property
    def is_optimal(self) -> bool:
        return self.status == "optimal"

    @classmethod
    def from_optimizer_result(cls, res: dict[str, Any], *, input_digest: str | None = None,
                              economics_config: dict[str, Any] | None = None, plan_id: int | None = None,
                              name: str | None = None, created_by: str | None = None,
                              solver_backend: str | None = None) -> "EngineeringPlan":
        """Из результата `optimize_modernization_budget` (и из `result_json` сохранённого плана)."""
        d = {k: v for k, v in res.items() if k not in ("solver", "elapsed_s", "time_limit_s")}
        d["solver"] = res.get("solver")
        d["elapsed_s"] = finite_or_none(res.get("elapsed_s"))
        d["plan_id"] = plan_id
        d["name"] = name
        d["created_by"] = created_by
        if economics_config is not None:
            basis = "demo" if economics_config.get("demo_pricing") else "user_supplied"
            d["economics"] = {"basis": basis, "config": economics_config}
        d["reproducibility"] = {
            "input_digest": input_digest,
            "solver_backend": solver_backend,
            "time_limit_s": finite_or_none(res.get("time_limit_s")),
        }
        return cls.model_validate(d)


def plan_from_multiperiod(res: dict[str, Any], *, input_digest: str | None = None, plan_id: int | None = None,
                          name: str | None = None, created_by: str | None = None) -> EngineeringPlan:
    """Из результата `investment_planner.solve_plan` (ключи сохраняются, бюджеты — в `budgets`)."""
    d = {k: v for k, v in res.items() if k not in ("x", "solve_time_ms")}
    d.setdefault("objective", res.get("objective") or "npv")
    d["plan_id"], d["name"], d["created_by"] = plan_id, name, created_by
    d["solver"] = {"status": res.get("status"), "solver_name": "highs_milp",
                   "optimality_gap": finite_or_none(res.get("optimality_gap")),
                   "solve_time_ms": finite_or_none(res.get("solve_time_ms"))}
    d["reproducibility"] = {"input_digest": input_digest}
    return EngineeringPlan.model_validate(d)


def digest_inputs(payload: Any) -> str:
    """SHA-256 канонического JSON входов (ключи отсортированы, без пробелов, `ensure_ascii=False`)."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = ["EngineeringPlan", "PlanEconomics", "PlanItem", "PlanReproducibility", "SolverInfo", "digest_inputs",
           "plan_from_multiperiod"]
