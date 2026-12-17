"""MATH-FINAL: сводка многопериодного плана и раздел ТЗ не искажают экономику и статус решателя.

Дефекты (C3, 6c4fe47):
  1. (M-05) `/api/optimizer/multiperiod` всегда возвращал `summary.total_net_annual_effect_rub = 0`; это значение
     записывалось и в столбец `modernization_plans.total_net_annual_effect_rub` при `save_as`.
  2. У многопериодного результата нет блока `solver`, а генератор ТЗ подставлял по умолчанию статус `optimal` и
     gap 0: план со статусом `time_limit` (оптимальность не доказана, gap 0,25) попадал в ТЗ как
     «Оптимальный портфель … статус решателя: optimal, gap = 0». Сохранённый план передаётся в ТЗ кнопкой «В ТЗ».

Требования: годовой эффект — сумма номинальных годовых (benefit − OPEX) позиций плана (та же семантика, что у
однопериодного `total_net_annual_effect_rub`); статус и gap в ТЗ — фактические, без подстановки `optimal`.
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

from app.modernization_optimizer import build_modernization_candidates  # noqa: E402
from app.spec_generator import generate_spec_bundle  # noqa: E402

DISPATCH = {"instruments": [
    {"id": "A", "group": "G", "gauge_type": "pressure", "health_score": 50.0, "modernization_needed": True},
    {"id": "B", "group": "G", "gauge_type": "pressure", "health_score": 40.0, "modernization_needed": True},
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


def test_multiperiod_summary_reports_annual_net_effect_and_solver_status() -> None:
    res = asyncio.run(_multi())
    assert res["status"] == "optimal" and res["selected"]
    cands = {c["instrument_id"]: c for c in build_modernization_candidates(dispatch_overview=DISPATCH)}
    expected = sum(int(cands[s["instrument_id"]]["net_annual_effect_rub_yr"]) for s in res["selected"])
    assert expected > 0
    assert res["summary"]["total_net_annual_effect_rub"] == expected
    assert res["summary"]["candidates_total"] == res["candidates_total"] == 2
    assert res["summary"]["remaining_budget_rub"] == 10_000_000 - res["summary"]["total_capex_rub"]
    assert res["solver"]["status"] == res["status"]
    assert res["solver"]["optimality_gap"] == res["optimality_gap"]
    assert res["solver"]["has_feasible_solution"] is True


def test_multiperiod_without_plan_has_no_effect_and_honest_solver_block() -> None:
    res = asyncio.run(_multi(mandatory_ids=["missing"]))
    assert res["status"] == "invalid_input"
    assert res["summary"]["total_net_annual_effect_rub"] == 0 and res["solver"]["status"] == "invalid_input"
    assert res["solver"]["has_feasible_solution"] is False


def _md(opt):
    b = asyncio.run(generate_spec_bundle(dispatch_overview={"instruments": []}, events=[], snapshot_lookup={},
                                         optimization_result=opt, selected_instrument_ids=[]))
    md = b["markdown"]
    return md[md.find("5.2."):]


def test_spec_does_not_relabel_time_limit_plan_as_optimal() -> None:
    # сохранённый многопериодный план прежнего формата: статус и gap на верхнем уровне, блока solver нет
    opt = {"status": "time_limit", "optimality_gap": 0.25, "objective": "npv", "budget_rub": 300_000,
           "summary": {"total_capex_rub": 100_000, "selected_count": 1}}
    sec = _md(opt)
    assert "статус решателя: `time_limit`" in sec and "gap = 0,2500" in sec
    assert "`optimal`" not in sec and "Оптимальный портфель" not in sec
    ok = _md({**opt, "status": "optimal", "optimality_gap": 0.0})
    assert "Оптимальный портфель" in ok and "статус решателя: `optimal`" in ok
