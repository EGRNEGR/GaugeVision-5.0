"""
GaugeVision AI — многопериодный инвестиционный планировщик модернизации КИПиА (OPT-01, кандидат 4.0).

Расширяет однопериодный 0-1 ILP (app/ilp_solver.py — НЕ изменяется) до календарного плана:
    x[i, t] ∈ {0, 1} — мероприятие i выполняется в начале периода t (t = 0..T−1), Σ_t x[i, t] ≤ 1.

Ограничения:
  • бюджет периода B_t (без переноса) или накопительный бюджет с переносом остатка;
  • зависимости «a требует b»: b выполнено не позже a (Σ_{τ≤t} x[b, τ] ≥ Σ_{τ≤t} x[a, τ]);
  • взаимоисключающие альтернативы, обязательные (с крайним сроком) и исключённые мероприятия;
  • окна выполнения [earliest, latest], пропускная способность бригад K_t, max_items, квоты групп.

Экономическая модель (каждый коэффициент — `Assumption` с источником или статусом):
  CAPEX_i(t) = capex_i · (1 + escalation)^t, дисконт (1 + r)^−t;
  чистый эффект (benefit_i − opex_i) начисляется в конце лет t+1 .. min(t + life_i, H);
  NPV_i(t) = −CAPEX_i(t)(1+r)^−t + Σ_y (benefit_i − opex_i)(1+r)^−y.
  Риск-годы: risk_i · min(life_i, H − t) — раннее устранение риска ценнее.

Цели: "npv", "risk_years", "utility" (utility_i/(1+r)^t; при T = 1 совпадает с solve_binary_ilp),
"weighted". Сценарии (множители эффекта/CAPEX): "expected" или робастный "maxmin" (max-min NPV).
Выборка фронта Парето NPV ↔ риск-годы — метод ε-ограничений, каждая точка решается отдельной MILP; полнота и
недоминируемость относительно всех планов не гарантируются (см. `pareto_front`).
Решатель: HiGHS через scipy.optimize.milp; отчёт содержит статус, двойственную границу и optimality gap.

Результат `solve_plan` (MATH-FIX-01, M-01) — единая схема при любом исходе: одни и те же ключи, план только при
`has_feasible_solution = True`. Статусы:
  • "optimal" — HiGHS доказал оптимальность в пределах `gap_tolerance` (= mip_rel_gap; 0 — точный оптимум);
  • "time_limit" — лимит времени: при `has_feasible_solution = True` план допустим, но оптимальность не доказана
    (`optimality_gap` > 0 возможен), без incumbent плана нет;
  • "infeasible" — допустимого плана нет; "unbounded" — цель не ограничена;
  • "numerical_error" — ошибка модели решателя (HiGHS «Model error», например диапазон коэффициентов) или план
    решателя не прошёл независимую проверку ограничений (`verify_plan`); план не выдаётся;
  • "error" — прочий отказ решателя; "empty" — нет позиций, а ограничения (квоты групп) выполнимы пустым планом.
Каждый выданный план проверяется независимым пересчётом ограничений (`verification`), а не только статусом решателя.
"""
from __future__ import annotations

import math
import time
import warnings
from dataclasses import dataclass, field
from typing import Any

import numpy as np

try:
    from scipy import sparse as _sp
    from scipy.optimize import Bounds, LinearConstraint, milp

    HIGHS_AVAILABLE = True
except Exception:  # pragma: no cover - зависит от среды
    HIGHS_AVAILABLE = False

STATUS_USER = "предположение пользователя"
STATUS_PRODUCT = "справочное допущение продукта (config/spec_generator, внешний источник не указан)"
STATUS_SOURCE = "источник"


@dataclass(frozen=True)
class Assumption:
    """Экономический коэффициент с происхождением (без источника — только как явное предположение)."""

    value: float
    status: str
    source: str = ""

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.value)):
            raise ValueError("Коэффициент должен быть конечным числом")
        if self.status not in (STATUS_USER, STATUS_PRODUCT, STATUS_SOURCE):
            raise ValueError(f"Неизвестный статус коэффициента: {self.status}")
        if self.status == STATUS_SOURCE and not self.source:
            raise ValueError("Для статуса «источник» обязательна ссылка на источник")


@dataclass(frozen=True)
class PlanItem:
    item_id: str
    capex: float
    annual_benefit: float = 0.0
    annual_opex: float = 0.0
    life_years: int = 10
    risk: float = 0.0
    utility: float = 0.0
    group: str = ""
    mandatory: bool = False
    excluded: bool = False
    mutex_group: str | None = None
    requires_ids: tuple[str, ...] = ()
    earliest: int = 0
    latest: int | None = None
    economics_origin: dict[str, Any] | None = None


@dataclass
class PlanConfig:
    periods: int
    budgets: list[float]
    discount_rate: Assumption
    horizon_years: int | None = None
    escalation: Assumption = field(default_factory=lambda: Assumption(0.0, STATUS_USER, "нет удорожания"))
    carry_over: bool = False
    capacity: list[int] | None = None
    max_items: int | None = None
    min_per_group: dict[str, int] | None = None
    max_per_group: dict[str, int] | None = None

    def validate(self, items: list[PlanItem]) -> None:
        if self.periods < 1:
            raise ValueError("periods ≥ 1")
        if len(self.budgets) != self.periods or any((not math.isfinite(b)) or b < 0 for b in self.budgets):
            raise ValueError("budgets: по одному неотрицательному конечному значению на период")
        if self.capacity is not None and (len(self.capacity) != self.periods or any(c < 0 for c in self.capacity)):
            raise ValueError("capacity: по одному неотрицательному значению на период")
        if not (-0.99 < self.discount_rate.value < 10):
            raise ValueError("discount_rate вне разумного диапазона")
        if not (-0.99 < self.escalation.value < 10):
            raise ValueError("escalation вне разумного диапазона")
        if self.horizon < self.periods:
            raise ValueError("horizon_years должен быть не меньше числа периодов periods")
        ids = [it.item_id for it in items]
        if len(set(ids)) != len(ids):
            raise ValueError("Дублирующиеся item_id")
        for it in items:
            for v in (it.capex, it.annual_benefit, it.annual_opex, it.risk, it.utility):
                if not math.isfinite(float(v)):
                    raise ValueError(f"Нечисловой коэффициент у «{it.item_id}»")
            if it.capex < 0 or it.life_years < 0:
                raise ValueError(f"Отрицательный CAPEX/срок службы у «{it.item_id}»")
            for r in it.requires_ids:
                if r not in ids:
                    raise ValueError(f"«{it.item_id}» требует отсутствующую позицию «{r}»")

    @property
    def horizon(self) -> int:
        return int(self.horizon_years if self.horizon_years is not None else self.periods + 10)


def npv_coefficients(items: list[PlanItem], cfg: PlanConfig, *, benefit_mult: float = 1.0,
                     capex_mult: float = 1.0) -> np.ndarray:
    """c[i, t] — NPV мероприятия i при выполнении в период t."""
    r, e, H = cfg.discount_rate.value, cfg.escalation.value, cfg.horizon
    c = np.zeros((len(items), cfg.periods))
    for i, it in enumerate(items):
        net = it.annual_benefit * benefit_mult - it.annual_opex
        for t in range(cfg.periods):
            v = -it.capex * capex_mult * (1 + e) ** t / (1 + r) ** t
            for y in range(t + 1, min(t + it.life_years, H) + 1):
                v += net / (1 + r) ** y
            c[i, t] = v
    if not np.all(np.isfinite(c)):
        raise ValueError("Переполнение коэффициентов NPV при заданных периодах, ставке и удорожании")
    return c


def risk_coefficients(items: list[PlanItem], cfg: PlanConfig) -> np.ndarray:
    H = cfg.horizon
    return np.array(
        [[
            it.risk * max(0, min(it.life_years, H - t))
            for t in range(cfg.periods)
        ] for it in items],
        dtype=float,
    )


def utility_coefficients(items: list[PlanItem], cfg: PlanConfig) -> np.ndarray:
    r = cfg.discount_rate.value
    u = np.array([[it.utility / (1 + r) ** t for t in range(cfg.periods)] for it in items], dtype=float)
    if not np.all(np.isfinite(u)):
        raise ValueError("Переполнение коэффициентов полезности при заданной ставке дисконтирования")
    return u


def capex_matrix(items: list[PlanItem], cfg: PlanConfig, capex_mult: float = 1.0) -> np.ndarray:
    e = cfg.escalation.value
    cap = np.array([[it.capex * capex_mult * (1 + e) ** t for t in range(cfg.periods)] for it in items], dtype=float)
    if not np.all(np.isfinite(cap)):
        raise ValueError("Переполнение коэффициентов CAPEX при заданном удорожании и числе периодов")
    return cap


def _constraints(items: list[PlanItem], cfg: PlanConfig, n_extra: int = 0,
                 capex_mults: tuple[float, ...] = (1.0,)):
    """`capex_mults` — множители CAPEX, для каждого из которых ставится бюджетное ограничение (M-02):
    (1.0,) — номинальный бюджет; при робастной политике — номинал и CAPEX каждого сценария."""
    N, T = len(items), cfg.periods
    nv = N * T + n_extra
    idx = {it.item_id: i for i, it in enumerate(items)}
    rows: list[tuple[dict[int, float], float, float]] = []
    lb = np.zeros(nv)
    ub = np.ones(nv)
    for i, it in enumerate(items):
        lat = T - 1 if it.latest is None else min(T - 1, it.latest)
        for t in range(T):
            if it.excluded or t < it.earliest or t > lat:
                ub[i * T + t] = 0.0
        row = {i * T + t: 1.0 for t in range(T)}
        rows.append((row, 1.0 if it.mandatory else 0.0, 1.0))
    total_budget_bound = math.fsum(cfg.budgets)
    cap_mats = [capex_matrix(items, cfg, capex_mult=m) for m in capex_mults]
    for cap in cap_mats:
        for i in range(N):
            for t in range(T):
                if ub[i * T + t] == 0.0:
                    continue
                rhs_b = total_budget_bound if cfg.carry_over else float(cfg.budgets[t])
                if cap[i, t] > rhs_b + 1e-9 * max(1.0, abs(rhs_b)):
                    ub[i * T + t] = 0.0
    for cap in cap_mats:
        for t in range(T):
            if cfg.carry_over:
                row = {
                    i * T + tau: float(cap[i, tau])
                    for i in range(N) for tau in range(t + 1)
                    if ub[i * T + tau] > 0.0
                }
                rows.append((row, -np.inf, float(sum(cfg.budgets[: t + 1]))))
            else:
                row = {
                    i * T + t: float(cap[i, t])
                    for i in range(N)
                    if ub[i * T + t] > 0.0
                }
                rows.append((row, -np.inf, float(cfg.budgets[t])))
    for t in range(T):
        if cfg.capacity is not None:
            rows.append(({i * T + t: 1.0 for i in range(N)}, -np.inf, float(cfg.capacity[t])))
    for a, it in enumerate(items):
        for req in it.requires_ids:
            b = idx[req]
            if b == a:
                continue
            for t in range(T):
                row: dict[int, float] = {}
                for tau in range(t + 1):
                    row[b * T + tau] = row.get(b * T + tau, 0.0) + 1.0
                    row[a * T + tau] = row.get(a * T + tau, 0.0) - 1.0
                rows.append((row, 0.0, np.inf))
    mutex: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        if it.mutex_group:
            mutex.setdefault(it.mutex_group, []).append(i)
    for g, mem in mutex.items():
        rows.append(({i * T + t: 1.0 for i in mem for t in range(T)}, -np.inf, 1.0))
    if cfg.max_items is not None:
        rows.append(({k: 1.0 for k in range(N * T)}, -np.inf, float(cfg.max_items)))
    for g, v in (cfg.min_per_group or {}).items():
        rows.append(({i * T + t: 1.0 for i, it in enumerate(items) if it.group == g for t in range(T)}, float(v), np.inf))
    for g, v in (cfg.max_per_group or {}).items():
        rows.append(({i * T + t: 1.0 for i, it in enumerate(items) if it.group == g for t in range(T)}, -np.inf, float(v)))
    return rows, lb, ub, nv


def _to_sparse(rows, nv):
    data, ri, ci, lo, hi = [], [], [], [], []
    for r, (row, l, h) in enumerate(rows):
        for k, v in row.items():
            ri.append(r)
            ci.append(k)
            data.append(v)
        lo.append(l)
        hi.append(h)
    A = _sp.csr_array((data, (ri, ci)), shape=(len(rows), nv))
    return A, np.array(lo, dtype=float), np.array(hi, dtype=float)


def _objective(items, cfg, objective, scenarios, weights):
    if objective == "npv":
        return [npv_coefficients(items, cfg, **s) for s in scenarios]
    if objective == "risk_years":
        rk = risk_coefficients(items, cfg)
        return [rk for _ in scenarios]
    if objective == "utility":
        ut = utility_coefficients(items, cfg)
        return [ut for _ in scenarios]
    if objective == "weighted":
        a, b = weights
        out = []
        rk = risk_coefficients(items, cfg)
        rs_pos = float(np.sum(np.max(np.maximum(rk, 0.0), axis=1)))
        rs = rs_pos if rs_pos > 1e-9 else max(float(np.sum(np.max(np.abs(rk), axis=1))), 1.0)
        for s in scenarios:
            nc = npv_coefficients(items, cfg, **s)
            pos_ns = float(np.sum(np.max(np.maximum(nc, 0.0), axis=1)))
            if pos_ns > 1e-9:
                ns = pos_ns
            else:
                abs_ns = float(np.sum(np.max(np.abs(nc), axis=1)))
                cap_ns = float(np.sum(capex_matrix(items, cfg, capex_mult=float(s.get("capex_mult", 1.0)))))
                ns = max(abs_ns, cap_ns, 1.0)
            out.append(a * nc / ns * 100.0 + b * rk / rs * 100.0)
        return out
    raise ValueError(f"Неизвестная цель: {objective}")


def verify_plan(items: list[PlanItem], cfg: PlanConfig, periods: list[int | None], *,
                capex_mults: tuple[float, ...] = (1.0,), rel_tol: float = 1e-9) -> list[str]:
    """Независимая проверка расписания (`periods[i]` — период позиции i или None) по определению ограничений,
    без матрицы модели. Возвращает список нарушений (пусто — план допустим). Бюджет проверяется для каждого
    множителя CAPEX из `capex_mults` (номинал — 1.0); допуск `rel_tol · max(1, |B|)`."""
    bad: list[str] = []
    T = cfg.periods
    chosen = {it.item_id: t for it, t in zip(items, periods) if t is not None}
    for it, t in zip(items, periods):
        if t is None:
            if it.mandatory:
                bad.append(f"обязательная позиция «{it.item_id}» не включена")
            continue
        lat = T - 1 if it.latest is None else min(T - 1, it.latest)
        if it.excluded:
            bad.append(f"исключённая позиция «{it.item_id}» включена")
        if not (0 <= t < T) or t < it.earliest or t > lat:
            bad.append(f"«{it.item_id}»: период {t} вне окна [{it.earliest}, {lat}]")
        for req in it.requires_ids:
            if req != it.item_id and (req not in chosen or chosen[req] > t):
                bad.append(f"«{it.item_id}» требует «{req}» не позже периода {t}")
    mutex: dict[str, int] = {}
    groups: dict[str, int] = {}
    counts = [0] * T
    for it, t in zip(items, periods):
        if t is None:
            continue
        if it.mutex_group:
            mutex[it.mutex_group] = mutex.get(it.mutex_group, 0) + 1
        groups[it.group] = groups.get(it.group, 0) + 1
        if 0 <= t < T:
            counts[t] += 1
    bad += [f"взаимоисключающая группа «{g}»: выбрано {n}" for g, n in mutex.items() if n > 1]
    if cfg.max_items is not None and len(chosen) > cfg.max_items:
        bad.append(f"выбрано {len(chosen)} > max_items {cfg.max_items}")
    bad += [f"группа «{g}»: {groups.get(g, 0)} < {v}" for g, v in (cfg.min_per_group or {}).items() if groups.get(g, 0) < v]
    bad += [f"группа «{g}»: {groups.get(g, 0)} > {v}" for g, v in (cfg.max_per_group or {}).items() if groups.get(g, 0) > v]
    if cfg.capacity is not None:
        bad += [f"период {t}: {counts[t]} работ > бригад {cfg.capacity[t]}" for t in range(T) if counts[t] > cfg.capacity[t]]
    e = cfg.escalation.value
    for m in capex_mults:
        spend = [math.fsum(it.capex * m * (1 + e) ** t for it, t in zip(items, periods) if t == tau) for tau in range(T)]
        for tau in range(T):
            lhs = math.fsum(spend[: tau + 1]) if cfg.carry_over else spend[tau]
            rhs = math.fsum(cfg.budgets[: tau + 1]) if cfg.carry_over else float(cfg.budgets[tau])
            if lhs > rhs + rel_tol * max(1.0, abs(rhs)):
                bad.append(f"бюджет периода {tau} (множитель CAPEX {m:g}): {lhs:.6f} > {rhs:.6f}")
    return bad


def mandatory_conflicts(items: list[PlanItem], cfg: PlanConfig, *, capex_mults: tuple[float, ...] = (1.0,)) -> list[str]:
    """Достаточные причины недопустимости из-за обязательных позиций (диагностика для статуса infeasible):
    обязательная и исключённая одновременно, пустое окно, две обязательные в одной взаимоисключающей группе,
    обязательная требует исключённую/недоступную, минимальный CAPEX обязательных больше суммы бюджетов."""
    T = cfg.periods
    by_id = {it.item_id: it for it in items}
    out: list[str] = []

    def window(it: PlanItem) -> list[int]:
        lat = T - 1 if it.latest is None else min(T - 1, it.latest)
        return [] if it.excluded else [t for t in range(T) if it.earliest <= t <= lat]
    mand = [it for it in items if it.mandatory]
    for it in mand:
        if it.excluded:
            out.append(f"«{it.item_id}» одновременно обязательна и исключена")
        elif not window(it):
            out.append(f"«{it.item_id}»: пустое окно выполнения [{it.earliest}, {it.latest}] при {T} периодах")
        for req in it.requires_ids:
            if req in by_id and not window(by_id[req]):
                out.append(f"обязательная «{it.item_id}» требует недоступную позицию «{req}»")
    mutex: dict[str, list[str]] = {}
    for it in mand:
        if it.mutex_group:
            mutex.setdefault(it.mutex_group, []).append(it.item_id)
    out += [f"обязательные {ids} в одной взаимоисключающей группе «{g}»" for g, ids in mutex.items() if len(ids) > 1]
    e = cfg.escalation.value
    total_budget = math.fsum(cfg.budgets)
    for m in capex_mults:
        need = math.fsum(min((it.capex * m * (1 + e) ** t for t in window(it)), default=0.0) for it in mand)
        if need > total_budget * (1 + 1e-9) + 1e-9:
            out.append(f"минимальный CAPEX обязательных позиций {need:.2f} (множитель {m:g}) > суммы бюджетов "
                       f"{total_budget:.2f}")
    return out


def plan_result(status: str, cfg: PlanConfig, *, objective: str, robust: str, t0: float,
                mip_rel_gap: float, message: str | None = None, budget_policy: str = "nominal",
                budget_capex_mults: tuple[float, ...] = (1.0,),
                scenarios: list[dict[str, float]] | None = None,
                scenario_probs: list[float] | None = None,
                economics_origin: dict[str, Any] | None = None, **plan: Any) -> dict[str, Any]:
    """Единая схема результата `solve_plan`: все ключи присутствуют при любом статусе (M-01)."""
    has_plan = bool(plan.get("has_feasible_solution"))
    scen_list = [
        {"benefit_mult": float(s.get("benefit_mult", 1.0)), "capex_mult": float(s.get("capex_mult", 1.0))}
        for s in (scenarios or [{"benefit_mult": 1.0, "capex_mult": 1.0}])
    ]
    probs_list = [float(p) for p in (scenario_probs if scenario_probs is not None else [1.0 / len(scen_list)] * len(scen_list))]
    econ = economics_origin or {"source": STATUS_PRODUCT, "items": {}}
    return {
        "status": status,
        "has_feasible_solution": has_plan,
        "objective": objective,
        "robust": robust,
        "objective_value": plan.get("objective_value"),
        "dual_bound": plan.get("dual_bound"),
        "optimality_gap": plan.get("optimality_gap"),
        "gap_tolerance": float(mip_rel_gap),  # «optimal» у HiGHS = gap ≤ допуска; 0 — точный оптимум
        "schedule": plan.get("schedule") or [],
        "x": plan.get("x"),
        "spend_by_period": plan.get("spend_by_period"),
        "budgets": list(cfg.budgets),
        "npv_by_scenario": plan.get("npv_by_scenario"),
        "risk_years": plan.get("risk_years"),
        "verification": plan.get("verification") or {"checked": False, "violations": []},
        "infeasibility_reasons": list(plan.get("infeasibility_reasons") or []),
        # M-02: политика бюджета и затраты плана по множителям CAPEX (номинал 1.0 и каждый сценарий)
        "budget_policy": budget_policy,
        "budget_capex_mults": [float(m) for m in budget_capex_mults],
        "spend_by_scenario": plan.get("spend_by_scenario"),
        "budget_ok_by_scenario": plan.get("budget_ok_by_scenario"),
        # M-05a: полная трассируемость сценариев и происхождения стоимостных оценок
        "scenarios": scen_list,
        "scenario_probs": probs_list,
        "economics_origin": econ,
        "assumptions": {
            "discount_rate": vars(cfg.discount_rate), "escalation": vars(cfg.escalation),
            "horizon_years": cfg.horizon, "carry_over": cfg.carry_over,
            "scenarios": scen_list, "scenario_probs": probs_list, "economics_origin": econ,
        },
        "message": message,
        "solve_time_ms": round((time.perf_counter() - t0) * 1e3, 2),
    }


def solve_plan(
    items: list[PlanItem],
    cfg: PlanConfig,
    *,
    objective: str = "npv",
    scenarios: list[dict[str, float]] | None = None,
    scenario_probs: list[float] | None = None,
    robust: str = "expected",
    weights: tuple[float, float] = (0.5, 0.5),
    extra_rows: list[tuple[dict[int, float], float, float]] | None = None,
    time_limit_s: float = 10.0,
    mip_rel_gap: float = 0.0,
    budget_policy: str | None = None,
) -> dict[str, Any]:
    """Решает многопериодную MILP. Возвращает план, экономику по сценариям и качество решения.

    Политика бюджета (MATH-FIX-01, M-02), поле `budget_policy` результата:
      • "nominal" — бюджеты периодов ограничивают номинальный CAPEX (множитель 1); затраты плана по сценариям
        выдаются в `spend_by_scenario` / `budget_ok_by_scenario` и могут превышать бюджет;
      • "robust" — бюджеты выполняются для номинального CAPEX и для CAPEX КАЖДОГО заданного сценария
        (робастная допустимость на конечном множестве сценариев; при переносе — по накопленным суммам).
    По умолчанию "robust" при robust="maxmin" (робастный режим защищает и цель, и бюджет), иначе "nominal".
    Цель maxmin не меняется: максимизируется худшее по сценариям значение цели. Ожидаемые затраты (Σ p·CAPEX)
    ограничением не служат ни в одной политике. `budget_capex_mults` — множители, по которым проверен бюджет."""
    if not HIGHS_AVAILABLE:
        raise RuntimeError("Требуется HiGHS (scipy.optimize.milp)")
    cfg.validate(items)
    t0 = time.perf_counter()
    raw_scen = scenarios if (scenarios is not None and len(scenarios) > 0) else [{"benefit_mult": 1.0, "capex_mult": 1.0}]
    scen = [
        {"benefit_mult": float(s.get("benefit_mult", 1.0)), "capex_mult": float(s.get("capex_mult", 1.0))}
        for s in raw_scen
    ]
    for s in scen:
        if (not math.isfinite(s["benefit_mult"])) or s["benefit_mult"] < 0:
            raise ValueError("benefit_mult сценария: конечное неотрицательное число")
        if (not math.isfinite(s["capex_mult"])) or s["capex_mult"] < 0:
            raise ValueError("capex_mult сценария: конечное неотрицательное число")
    probs = [float(p) for p in scenario_probs] if scenario_probs is not None else [1.0 / len(scen)] * len(scen)
    if (
        len(probs) != len(scen)
        or any((not math.isfinite(p)) or p < 0.0 for p in probs)
        or abs(math.fsum(probs) - 1.0) > 1e-9
    ):
        raise ValueError("scenario_probs: конечные неотрицательные значения с суммой 1, по одному на сценарий")
    if robust not in ("expected", "maxmin"):
        raise ValueError("robust: expected | maxmin")
    policy = budget_policy or ("robust" if robust == "maxmin" else "nominal")
    if policy not in ("nominal", "robust"):
        raise ValueError("budget_policy: nominal | robust")
    declared = [s["capex_mult"] for s in (scen if scenarios else [])]
    report_mults = tuple(dict.fromkeys([1.0] + declared))
    mults = report_mults if policy == "robust" else (1.0,)
    N, T = len(items), cfg.periods
    robust_label = robust if len(scen) > 1 else "none"
    econ_origin = {
        "source": STATUS_PRODUCT,
        "items": {
            it.item_id: (
                dict(it.economics_origin)
                if it.economics_origin is not None
                else {
                    "capex": it.capex,
                    "annual_benefit": it.annual_benefit,
                    "annual_opex": it.annual_opex,
                    "source": STATUS_USER,
                }
            )
            for it in items
        },
    }
    bud = dict(budget_policy=policy, budget_capex_mults=mults, scenarios=scen, scenario_probs=probs,
               economics_origin=econ_origin)
    if N == 0:
        # пустой набор: ограничения проверяются и при N = 0 (квота min_per_group > 0 невыполнима)
        unmet = verify_plan([], cfg, [])
        if unmet:
            return plan_result("infeasible", cfg, objective=objective, robust=robust_label, t0=t0,
                               mip_rel_gap=mip_rel_gap, message="; ".join(unmet),
                               verification={"checked": True, "violations": unmet}, **bud)
        return plan_result("empty", cfg, objective=objective, robust=robust_label, t0=t0, mip_rel_gap=mip_rel_gap,
                           spend_by_scenario=[[0.0] * T for _ in report_mults],
                           budget_ok_by_scenario=[True] * len(report_mults), **bud,
                           has_feasible_solution=True, objective_value=0.0, optimality_gap=0.0, x=[],
                            spend_by_period=[0.0] * T, npv_by_scenario=[0.0] * len(scen), risk_years=0.0,
                            verification={"checked": True, "violations": []})
    coefs = _objective(items, cfg, objective, scen, weights)
    use_z = robust == "maxmin" and len(coefs) > 1
    rows, lb, ub, nv = _constraints(items, cfg, n_extra=1 if use_z else 0, capex_mults=mults)
    rows = rows + list(extra_rows or [])
    c = np.zeros(nv)
    integrality = np.ones(nv)
    if use_z:
        z = N * T
        integrality[z] = 0
        lb[z], ub[z] = -np.inf, np.inf
        c[z] = -1.0
        for cs in coefs:
            flat = cs.ravel()
            row = {k: -float(flat[k]) for k in range(N * T) if ub[k] > 0.0}
            row[z] = 1.0
            rows.append((row, -np.inf, 0.0))
    else:
        agg = sum(p * cs for p, cs in zip(probs, coefs))
        flat_agg = agg.ravel()
        for k in range(N * T):
            c[k] = -float(flat_agg[k]) if ub[k] > 0.0 else 0.0
    A, lo, hi = _to_sparse(rows, nv)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Unrecognized options detected.*", category=RuntimeWarning)
        res = milp(
            c,
            constraints=LinearConstraint(A, lo, hi),
            integrality=integrality,
            bounds=Bounds(lb, ub),
            options={
                "time_limit": float(time_limit_s),
                "mip_rel_gap": float(mip_rel_gap),
                "mip_feasibility_tolerance": 1e-9,
                "primal_feasibility_tolerance": 1e-9,
                "disp": False,
            },
        )
    msg = str(getattr(res, "message", "") or "")
    status_map = {0: "optimal", 1: "time_limit", 2: "infeasible", 3: "unbounded", 4: "error"}
    status = status_map.get(int(res.status), "error")
    if status == "infeasible" and "model error" in msg.lower():
        status = "numerical_error"  # scipy отдаёт «Model error» HiGHS кодом 2; это не доказанная недопустимость
    common = dict(objective=objective, robust=robust_label, t0=t0, mip_rel_gap=mip_rel_gap, **bud)
    if res.x is None:
        # решения нет: план не извлекается и не подменяется пустым (статус 0 без x — отказ решателя)
        reasons = mandatory_conflicts(items, cfg, capex_mults=mults) if status == "infeasible" else []
        return plan_result("error" if status == "optimal" else status, cfg, message=msg,
                           infeasibility_reasons=reasons, **common)
    xr = np.asarray(res.x[: N * T], dtype=float)
    x = np.round(xr).reshape(N, T)
    periods = [next((t for t in range(T) if x[i, t] > 0.5), None) for i in range(N)]
    violations = verify_plan(items, cfg, periods, capex_mults=mults)
    if float(np.max(np.abs(xr - np.round(xr)), initial=0.0)) > 1e-6 or np.any(x.sum(axis=1) > 1.5):
        violations.append("решение решателя не целочисленно или позиция выбрана в нескольких периодах")
    verification = {"checked": True, "violations": violations}
    if violations:
        return plan_result("numerical_error", cfg, verification=verification,
                            message="план решателя не прошёл независимую проверку ограничений: "
                                    + "; ".join(violations[:5]), **common)
    obj = float(-res.fun)
    dual = getattr(res, "mip_dual_bound", None)
    gap = getattr(res, "mip_gap", None)
    if status == "optimal" and (gap is None or not math.isfinite(gap)):
        gap = 0.0
    cap = capex_matrix(items, cfg)
    schedule = [{"item_id": items[i].item_id, "period": int(t), "capex": round(float(cap[i, t]), 2)}
                for i in range(N) for t in range(T) if x[i, t] > 0.5]
    spend = [round(float(np.sum(cap[:, t] * x[:, t])), 2) for t in range(T)]
    npv_s = [round(float(np.sum(npv_coefficients(items, cfg, **s) * x)), 2) for s in scen]
    spend_s = [[round(float(np.sum(capex_matrix(items, cfg, m)[:, t] * x[:, t])), 2) for t in range(T)]
               for m in report_mults]
    ok_s = [not verify_plan(items, cfg, periods, capex_mults=(m,)) for m in report_mults]
    return plan_result(
        status, cfg, message=None if status == "optimal" else msg, has_feasible_solution=True,
        spend_by_scenario=spend_s, budget_ok_by_scenario=ok_s,
        objective_value=round(obj, 6),
        dual_bound=None if dual is None or not math.isfinite(-dual) else round(float(-dual), 6),
        optimality_gap=None if gap is None or not math.isfinite(gap) else round(float(gap), 9),
        schedule=schedule, x=x.astype(int).tolist(), spend_by_period=spend, npv_by_scenario=npv_s,
        risk_years=round(float(np.sum(risk_coefficients(items, cfg) * x)), 4), verification=verification, **common)


class ParetoFrontResult(list):
    """Список точек фронта Парето с метаданными статуса решателя (M-07)."""

    def __init__(self, items: list[dict[str, Any]] = (), *, status: str = "optimal", meta: dict[str, Any] | None = None):
        super().__init__(items)
        self.status = status
        self.meta = dict(meta or {})


def pareto_front(
    items: list[PlanItem],
    cfg: PlanConfig,
    *,
    n_points: int = 8,
    time_limit_s: float = 10.0,
    scenarios: list[dict[str, float]] | None = None,
    scenario_probs: list[float] | None = None,
    robust: str = "expected",
    budget_policy: str | None = None,
    return_meta: bool = False,
) -> ParetoFrontResult | tuple[list[dict[str, Any]], dict[str, Any]]:
    """Выборка точек фронта Парето NPV ↔ риск-годы методом ε-ограничений (каждая точка — отдельная MILP).

    Возвращает точки со статусом решателя `optimal` (недоказанные и ошибочные точки отражаются в `status`/`meta`),
    без доминируемых по неокруглённым значениям цели и риск-лет внутри выборки, отсортированные по риск-годам.
    Ограничения:
      • полнота не гарантируется: `n_points` значений ε дают выборку, недостающие изломы фронта не ищутся;
      • точка ε-задачи (max NPV при риск-годах ≥ ε) слабо эффективна; недоминируемость относительно всех
        допустимых планов не гарантируется и не проверяется;
      • `time_limit_s` действует на каждую из до `n_points + 2` задач, а не на весь расчёт.
    Пустой список возвращается при `empty` или сбое крайних точек; статус отказа/тайм-аута сохраняется в `.status`/`.meta`."""
    best_npv = solve_plan(
        items, cfg, objective="npv", scenarios=scenarios, scenario_probs=scenario_probs,
        robust=robust, budget_policy=budget_policy, time_limit_s=time_limit_s,
    )
    best_risk = solve_plan(
        items, cfg, objective="risk_years", scenarios=scenarios, scenario_probs=scenario_probs,
        robust=robust, budget_policy=budget_policy, time_limit_s=time_limit_s,
    )
    endpoint_statuses = {"npv": best_npv["status"], "risk_years": best_risk["status"]}
    if best_npv["status"] != "optimal" or best_risk["status"] != "optimal":
        if best_npv["status"] == "empty" and best_risk["status"] == "empty":
            err_status = "empty"
        else:
            prio = ("numerical_error", "error", "unbounded", "time_limit", "infeasible")
            candidates_st = [s for s in (best_npv["status"], best_risk["status"]) if s != "optimal"]
            err_status = next((p for p in prio if p in candidates_st), candidates_st[0] if candidates_st else "error")
        meta = {
            "status": err_status,
            "endpoint_statuses": endpoint_statuses,
            "point_statuses": [],
            "errors": [m for m in (best_npv.get("message"), best_risk.get("message")) if m],
            "n_requested": max(2, n_points),
            "n_optimal": 0,
            "n_failed": 0,
        }
        res_empty = ParetoFrontResult([], status=err_status, meta=meta)
        return (list(res_empty), meta) if return_meta else res_empty

    scen = best_npv["scenarios"]
    probs = best_npv["scenario_probs"]
    rk_mat = risk_coefficients(items, cfg)
    npv_mats = [npv_coefficients(items, cfg, **s) for s in scen]

    def _exact_metrics(x_list: Any) -> tuple[float, float]:
        x_arr = np.asarray(x_list, dtype=float)
        r_val = float(np.sum(rk_mat * x_arr))
        npv_vals = [float(np.sum(m * x_arr)) for m in npv_mats]
        if robust == "maxmin" and len(npv_vals) > 1:
            n_val = min(npv_vals)
        else:
            n_val = math.fsum(p * v for p, v in zip(probs, npv_vals))
        return r_val, n_val

    lo_r, _ = _exact_metrics(best_npv["x"])
    hi_r, _ = _exact_metrics(best_risk["x"])
    rk = rk_mat.ravel()
    pts: list[dict[str, Any]] = []
    point_statuses: list[str] = []
    errors: list[str] = []
    for eps in np.linspace(lo_r, hi_r, max(2, n_points)):
        row = {k: float(v) for k, v in enumerate(rk) if v != 0}
        sol = solve_plan(
            items, cfg, objective="npv", scenarios=scenarios, scenario_probs=scenario_probs,
            robust=robust, budget_policy=budget_policy,
            extra_rows=[(row, float(eps) - 1e-7, np.inf)], time_limit_s=time_limit_s,
        )
        point_statuses.append(sol["status"])
        if sol["status"] == "optimal" and sol.get("x") is not None:
            raw_r, raw_n = _exact_metrics(sol["x"])
            pts.append({
                "_raw_risk": raw_r,
                "_raw_npv": raw_n,
                "risk_years": round(raw_r, 8),
                "npv": round(raw_n, 8),
                "schedule": sol["schedule"],
                "npv_by_scenario": sol["npv_by_scenario"],
            })
        elif sol.get("message"):
            errors.append(str(sol["message"]))

    nd = [
        p for p in pts
        if not any(
            q["_raw_risk"] >= p["_raw_risk"]
            and q["_raw_npv"] >= p["_raw_npv"]
            and (q["_raw_risk"] > p["_raw_risk"] or q["_raw_npv"] > p["_raw_npv"])
            for q in pts
        )
    ]
    uniq: dict[tuple[float, float], dict[str, Any]] = {}
    for p in nd:
        key = (round(p["_raw_risk"], 10), round(p["_raw_npv"], 10))
        if key not in uniq:
            uniq[key] = {
                "risk_years": p["risk_years"],
                "npv": p["npv"],
                "schedule": p["schedule"],
                "npv_by_scenario": p["npv_by_scenario"],
            }
    front_items = sorted(uniq.values(), key=lambda p: (p["risk_years"], -p["npv"]))
    n_failed = sum(1 for st in point_statuses if st != "optimal")
    overall_status = "optimal" if n_failed == 0 else "partial"
    meta = {
        "status": overall_status,
        "endpoint_statuses": endpoint_statuses,
        "point_statuses": point_statuses,
        "failed_statuses": sorted({st for st in point_statuses if st != "optimal"}),
        "errors": errors,
        "n_requested": max(2, n_points),
        "n_optimal": len(pts),
        "n_failed": n_failed,
    }
    res_front = ParetoFrontResult(front_items, status=overall_status, meta=meta)
    return (list(res_front), meta) if return_meta else res_front


def items_from_candidates(candidates: list[dict[str, Any]], *, life_years: Assumption) -> list[PlanItem]:
    """Позиции плана из кандидатов modernization_optimizer.build_modernization_candidates.
    CAPEX, эффект и OPEX — справочные допущения продукта (spec_generator/config); срок службы —
    значение `life_years` с указанным статусом."""
    max_risk = max((float(c["risk_reduction_points"]) for c in candidates), default=1.0)
    max_effect = max(
        (max(0.0, float(c["risk_avoided_rub_yr"]) + float(c["rounds_savings_rub_yr"]) - float(c["opex_rub_yr"]))
         for c in candidates),
        default=1.0,
    )
    out = []
    for c in candidates:
        benefit = float(c["risk_avoided_rub_yr"]) + float(c["rounds_savings_rub_yr"])
        opex = float(c["opex_rub_yr"])
        risk_pts = float(c["risk_reduction_points"])
        raw_u = c.get("utility_score")
        if raw_u is None or not math.isfinite(float(raw_u)):
            r_norm = (risk_pts / max(max_risk, 1.0)) * 100.0
            e_norm = (max(0.0, benefit - opex) / max(max_effect, 1.0)) * 100.0
            u_val = round(0.65 * r_norm + 0.35 * e_norm, 4)
        else:
            u_val = float(raw_u)
        origin = c.get("economics_origin") or {
            "capex": float(c["capex_rub"]),
            "annual_benefit": benefit,
            "annual_opex": opex,
            "source": STATUS_PRODUCT,
        }
        out.append(PlanItem(
            item_id=str(c["instrument_id"]), capex=float(c["capex_rub"]),
            annual_benefit=benefit,
            annual_opex=opex, life_years=int(life_years.value),
            risk=risk_pts, utility=u_val,
            group=str(c.get("group") or ""), mandatory=bool(c.get("mandatory")), excluded=bool(c.get("excluded")),
            economics_origin=origin,
        ))
    return out
