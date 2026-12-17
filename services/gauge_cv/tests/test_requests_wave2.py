"""
Запросы смежных направлений, исполняемые в ветке architecture: разбор переменных окружения (IND-REQ-02),
анализ кадра вне цикла событий (IND-REQ-04), хранилище состояния подсистем, качество отсчётов и агрегат прибора
для аналитики (MATH-REQ-02/03), контрактные поля калибровки интервалов и многопериодного плана (MATH-REQ-01/04).
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.standard


# ------------------------------------------------------------------------------------------ IND-REQ-02
def _import_config(**env: str) -> dict:
    code = ("import json;from app import config;"
            "print(json.dumps({'port':config.HTTPS_PORT,'stale':config.READING_STALE_SECONDS,"
            "'auth':config.AUTH_REQUIRED,'fault':config.ALLOW_FAULT_INJECTION,'keep':config.HISTORY_KEEP_DAYS,"
            "'problems':config._env_problems}))")
    full = {k: v for k, v in os.environ.items() if not k.startswith("GAUGEVISION_")}
    full.update(env)
    full["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=full, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr[-500:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_config_survives_malformed_env_and_reports_problems():
    r = _import_config(GAUGEVISION_STALE_SECONDS="abc", GAUGEVISION_PORT="-5", GAUGEVISION_KEEP_DAYS="0")
    assert (r["stale"], r["port"], r["keep"]) == (6.0, 8443, 90)
    assert len(r["problems"]) == 3


def test_security_flags_fail_closed_on_unknown_values():
    r = _import_config(GAUGEVISION_AUTH_REQUIRED="ture", GAUGEVISION_ALLOW_FAULT_INJECTION="yess")
    assert r["auth"] is True and r["fault"] is False and len(r["problems"]) == 2
    assert _import_config(GAUGEVISION_AUTH_REQUIRED="off")["auth"] is False        # явное отключение работает
    assert _import_config()["problems"] == []


def test_all_service_ports_reject_out_of_range_values():
    code = "from app import config;print(config.MODBUS_PORT, config.MQTT_PORT, config.HTTPS_PORT)"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GAUGEVISION_")}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update({"GAUGEVISION_MODBUS_PORT": "-5", "GAUGEVISION_MQTT_PORT": "70000", "GAUGEVISION_PORT": "0"})
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert out.returncode == 0 and out.stdout.split() == ["15020", "1883", "8443"], out.stderr[-300:]


# ------------------------------------------------------------------------------------------ IND-REQ-04
def test_frame_quality_analysis_runs_in_executor_not_in_event_loop():
    src = (ROOT / "app/main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_process_loop")
    calls = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "analyze" \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "qa":
            calls.append(node)
    assert calls, "вызов qa.analyze не найден"
    parents = {c: p for p in ast.walk(fn) for c in ast.iter_child_nodes(p)}
    for call in calls:
        anc, in_lambda = call, False
        while anc in parents:
            anc = parents[anc]
            if isinstance(anc, ast.Lambda):
                in_lambda = True
                break
        assert in_lambda, "qa.analyze вызывается напрямую в цикле событий"


# ------------------------------------------------------------------------------------------ состояние, качество
@pytest_asyncio.fixture
async def db_(tmp_path, monkeypatch):
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "w2.db"))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    from app import db

    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1")
    yield db
    await db.close_db()


async def test_app_state_roundtrip_and_corruption_is_not_fatal(db_):
    db = db_
    assert await db.get_state("forecast_calibrator") is None
    await db.set_state("forecast_calibrator", {"eta": 0.05, "instruments": {"c1": {"log_q": {"0.95": [1.0]}}}})
    await db.set_state("forecast_calibrator", {"eta": 0.06})                      # перезапись по ключу
    assert (await db.get_state("forecast_calibrator")) == {"eta": 0.06}
    async with db._lock:
        conn = await db._get_conn()
        await conn.execute("UPDATE app_state SET value = '{не json' WHERE key = 'forecast_calibrator'")
        await conn.commit()
    assert await db.get_state("forecast_calibrator") is None                     # повреждение не бросает
    assert await db.delete_state("forecast_calibrator") is True and await db.delete_state("zzz") is False


async def test_series_with_confidence_and_quality_summary(db_):
    db = db_
    base = "2026-11-30T10:00:%02d.000+00:00"
    rows = [("c1", base % s, 1.0 + s / 100, 5.0, "normal", "МПа", None, "c1", 0, "ok", 0.9 if s < 6 else 0.3, None,
             f"k{s}", "3.1.0", "legacy") for s in range(10)]
    rows.append(("c1", "2026-11-30T10:00:20.000+00:00", 2.0, 5.0, "normal", "МПа", None, "c1", 0))   # без confidence
    await db.insert_readings(rows)
    await db.upsert_quality_intervals([{"instrument_id": "c1", "start_ts": "2026-11-30T10:00:30.000+00:00",
                                        "end_ts": "2026-11-30T10:00:45.000+00:00", "reason": "blur", "closed": True}])
    ser = await db.get_instrument_series_ext("c1", since_iso="2026-11-30T09:59:00.000+00:00")
    assert len(ser) == 11 and ser[0]["confidence"] == 0.9 and ser[-1]["confidence"] is None   # NULL, не 0
    assert [p["t"] for p in ser] == sorted(p["t"] for p in ser)
    s = await db.get_quality_summary("c1", since_iso="2026-11-30T10:00:00.000+00:00",
                                     until_iso="2026-11-30T10:01:00.000+00:00")
    assert s["n_valid"] == 11 and s["n_with_confidence"] == 10 and s["low_confidence_share"] == pytest.approx(0.4)
    assert s["invalid_s"] == pytest.approx(15.0) and s["invalid_share"] == pytest.approx(0.25)
    assert s["invalid_by_reason_s"] == {"blur": pytest.approx(15.0)}
    empty = await db.get_quality_summary("zzz", since_iso="2026-11-30T10:00:00.000+00:00",
                                         until_iso="2026-11-30T10:00:00.000+00:00")
    assert empty["low_confidence_share"] is None and empty["invalid_share"] is None and empty["mean_confidence"] is None


async def test_passport_equipment_id_roundtrip_and_survives_patch_merge(db_):
    db = db_
    p = {"instrument_id": "c1", "code": "C1", "equipment_id": "boiler-1"}
    saved = await db.upsert_passport(p)
    assert saved["equipment_id"] == "boiler-1"
    merged = {**saved, "notes": "n"}                                             # как PATCH: слияние со сохранённым
    assert (await db.upsert_passport(merged))["equipment_id"] == "boiler-1"
    assert (await db.upsert_passport({"instrument_id": "c1", "code": "C1"}))["equipment_id"] is None


# ------------------------------------------------------------------------------------------ контракты
def test_contract_fields_for_interval_calibration_and_multiperiod_plan():
    from app.ng_contracts import EngineeringPlan, ForecastResult, plan_from_multiperiod

    fr = ForecastResult.from_legacy({
        "status": "ok", "instrument_id": "i", "valid": True, "current_level": "normal",
        "forecast_at_horizon": {"h_min": 30.0, "yhat": 5.0, "lo95": 4.0, "hi95": 6.0, "lo95_cal": 3.5, "hi95_cal": 6.5},
        "interval_calibration": {"method_id": "pi_cal_qt_v1", "prior_only": True}})
    assert fr.forecast_at_horizon.lo95_cal == 3.5 and fr.interval_calibration["method_id"] == "pi_cal_qt_v1"
    plain = ForecastResult.from_legacy({"status": "ok", "instrument_id": "i", "valid": True,
                                        "forecast_at_horizon": {"h_min": 30.0, "yhat": 5.0}})
    assert plain.forecast_at_horizon.lo95_cal is None and plain.interval_calibration is None

    res = {"status": "optimal", "objective": "npv", "objective_value": 1.0, "dual_bound": 1.0, "optimality_gap": 0.0,
           "gap_tolerance": 0.0, "schedule": [{"item_id": "a", "period": 0, "capex": 10.0}], "x": [[1, 0]],
           "spend_by_period": [10.0, 0.0], "budgets": [10.0, 5.0], "npv_by_scenario": [3.5], "risk_years": 2.0,
           "assumptions": {"discount_rate": {"value": 0.1, "status": "предположение пользователя"}},
           "solve_time_ms": 5.0}
    plan = plan_from_multiperiod(res, input_digest="d" * 64)
    assert plan.budget_rub is None and plan.budgets == [10.0, 5.0] and plan.is_optimal
    assert plan.schedule[0]["item_id"] == "a" and plan.assumptions["discount_rate"]["value"] == 0.1
    assert plan.solver.solver_name == "highs_milp" and plan.optimality_gap == 0.0
    old = EngineeringPlan(status="optimal", objective="x", budget_rub=1)          # однопериодный контракт прежний
    assert old.schedule is None and old.npv_by_scenario is None
