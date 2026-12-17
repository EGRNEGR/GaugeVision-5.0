"""Воспроизведение пяти блокирующих дефектов аудита (P-01, P-02, M-01, M-04, M-02) на заданном дереве.

Запуск: python repro.py <корень репозитория> > out.json
Минимальные примеры взяты из checks/counterexamples.py независимого аудита (копия, оригинал не меняется).
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(ROOT))

from app import investment_planner as ip  # noqa: E402
from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402


def compact(d):
    return {k: v for k, v in d.items() if k not in ("solve_time_ms",)} if isinstance(d, dict) else d


def p01():
    pa = PredictiveAnalyzer()
    now = 1_700_000_000.
    x = [(now + t, 5 + t / 60) for t in (-80, -64, -48, -32, -16, 0)]
    inst = dict(id="fixture", source_kind="camera_cv", calibration=dict(v_min=0., v_max=100.),
                thresholds=dict(h_warn=9., lower_enabled=False), reading=dict(value=5., valid=True))

    def run(pts):
        r = pa.analyze_series(inst, pts, now_unix=now, window_min=60, horizon_min=5)
        p = r["forecast_at_horizon"]
        return dict(n=r["sample_count"], span=r["actual_span_min"], yhat_h5=p["yhat"] if p else None,
                    first_ts=r["forecast_points"][0]["ts"] if p else None)
    return dict(past_only=run(x), appended_future=run(x + [(now + 55, 50)]))


async def api_cases():
    from app import main
    r = SimpleNamespace(client=None)
    u = {"username": "audit", "role": "engineer"}
    svc = SimpleNamespace(_flush_db=AsyncMock(), public_instruments=lambda: [], events=SimpleNamespace(list=lambda **k: []),
                          analytics_executor=None, dispatch=SimpleNamespace(overview=lambda *a: {}),
                          stream_telemetry_map=lambda: {}, compute_predictive_overview=AsyncMock(return_value={}),
                          get_merged_passports=AsyncMock(return_value={}))
    out = {}
    cand_a = dict(instrument_id="A", capex_rub=100, risk_avoided_rub_yr=500, rounds_savings_rub_yr=50,
                  opex_rub_yr=30, risk_reduction_points=1, mandatory=True)
    with patch.object(main, "service", svc), patch.object(main.db, "log_audit", AsyncMock()):
        for name, cand, budget in (("empty", [], 100), ("infeasible", [cand_a], 0), ("positive", [cand_a], 100)):
            req = main.MultiPeriodRequest(budgets=[budget], discount_rate=0., life_years=1)
            try:
                with patch.object(main, "build_modernization_candidates", return_value=cand):
                    res = await main.api_optimizer_multiperiod(req, r, u)
                    out[name] = {k: res.get(k) for k in ("status", "has_feasible_solution", "schedule")}
            except Exception as exc:  # noqa: BLE001
                out[name] = [type(exc).__name__, str(exc)]
        req = main.MultiPeriodRequest(budgets=[100], discount_rate=0., life_years=1, save_as="audit")
        no_incumbent = SimpleNamespace(status=1, x=None, message="Time limit reached")
        save = AsyncMock(return_value={"id": "temp"})
        with patch.object(main, "build_modernization_candidates", return_value=[cand_a]), \
                patch.object(ip, "milp", return_value=no_incumbent), patch.object(main.db, "save_modernization_plan", save):
            try:
                res = await main.api_optimizer_multiperiod(req, r, u)
                out["timeout"] = {k: res.get(k) for k in ("status", "has_feasible_solution", "schedule")}
            except Exception as exc:  # noqa: BLE001
                out["timeout"] = [type(exc).__name__, str(exc)[:200], "save_called", save.called]
    # P-02
    paper = dict(id="X", source_kind="camera_cv", calibration_rev=2)
    observed = [(1000 + i * 30., 5. + i) for i in range(6)]
    svc.dispatch._series = {"X": observed}
    svc.sim_adapter = None
    with patch.object(main.db, "get_instrument_series", AsyncMock(return_value={"X": [(1180., 1.)]})):
        try:
            out["merge_after_rev_change"] = await main.GaugeService.collect_predictive_series(svc, [paper], now_unix=1180.)
        except Exception as exc:  # noqa: BLE001
            out["merge_after_rev_change"] = [type(exc).__name__, str(exc)]
    with patch.object(main.db, "get_instrument_series", AsyncMock(return_value={"X": [(1180., 1.), (1184., 100.)]})) as arch:
        svc.dispatch._series = {}
        out["merge_future_bin"] = await main.GaugeService.collect_predictive_series(svc, [paper], now_unix=1180.)
        out["archive_query_until"] = arch.call_args.kwargs["until_iso"]
    # M-04
    build = main.build_modernization_candidates
    dispatch = {"instruments": [{"id": "A", "group": "A-group", "gauge_type": "pressure", "health_score": 50.,
                                 "modernization_needed": True}]}
    out["mandatory_scope"] = dict(
        unknown=[(i["instrument_id"], i["mandatory"]) for i in build(dispatch_overview=dispatch, mandatory_ids={"missing"})],
        filtered=build(dispatch_overview=dispatch, mandatory_ids={"A"}, group_filter="B-group"),
    )
    return out


def m02():
    rate = ip.Assumption(0., ip.STATUS_USER)
    one = ip.PlanConfig(1, [100.], rate, horizon_years=1)
    benefit = ip.PlanItem("A", 100, 300, 10)
    scenarios = [dict(capex_mult=1.), dict(capex_mult=2.)]
    res = ip.solve_plan([benefit], one, scenarios=scenarios, robust="maxmin")
    return {k: res.get(k) for k in ("status", "schedule", "npv_by_scenario", "budget_policy", "spend_by_scenario")}


print(json.dumps(dict(P01=p01(), API=asyncio.run(api_cases()), M02=m02()), indent=1, ensure_ascii=False, default=str))
