"""
Тесты контрактов Next Generation (`app/ng_contracts`).

Принцип: контракты проверяются на реальных продюсерах (PredictiveAnalyzer, DispatchAnalyzer,
PredictionEventTracker, optimize_modernization_budget, ModelRegistry/VISION_PROFILES, demo.compute_live_states),
а не на выдуманных словарях, чтобы расхождение кода и контракта ловилось сразу.

Запуск: python -m pytest tests/test_ng_contracts.py -q   (marker: fast)
"""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pydantic import ValidationError  # noqa: E402

from app import demo  # noqa: E402
from app.dispatch_analyzer import DispatchAnalyzer  # noqa: E402
from app.modernization_optimizer import optimize_modernization_budget  # noqa: E402
from app.ng_contracts import (  # noqa: E402
    CalibrationRecord,
    CalibrationScale,
    DiagnosticEvent,
    EngineeringPlan,
    ForecastResult,
    Measurement,
    ModelRegistryContract,
    QualityState,
    QualityStatus,
    RuntimeProfile,
    RuntimeStamp,
    classify_invalid_reason,
    digest_inputs,
    legacy_level_to_axes,
    measurement_key,
    normalize_profile_name,
    to_utc_iso,
)
from app.prediction_events import PredictionEventTracker  # noqa: E402
from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402
from app.vision_engine.profiles import VISION_PROFILES  # noqa: E402

pytestmark = pytest.mark.fast

NOW = 1_765_000_000.0


def _inst(valid: bool = True, value: float | None = 535.0) -> dict:
    return {
        "id": "sim-02", "code": "К1-Т01", "name": "Термометр", "short_name": "К-1", "group": "Котлоагрегаты",
        "gauge_type": "temperature", "unit": "°C", "decimals": 1, "source_kind": "simulated",
        "calibration": {"v_min": 0.0, "v_max": 600.0},
        "thresholds": {"ll_alert": 485.0, "l_warn": 505.0, "h_warn": 555.0, "hh_alert": 565.0, "lower_enabled": True},
        "reading": {"value": value, "valid": valid, "level": "normal" if valid else "stale"},
    }


# ---------------------------------------------------------------- Measurement / Quality
def _reading_state(**over) -> dict:
    st = {
        "schema": "gv.reading/1", "instrument_id": "cam-1", "source_id": "cam-1", "unit": "МПа",
        "invalid_reason": None, "calibration_rev": 3, "track": None,
        "ts": "2026-11-27T08:15:02.123+00:00", "last_frame_ts": "2026-11-27T08:15:02.100+00:00",
        "value": 4.39, "raw_value": 4.41, "angle": 91.2, "valid": True, "out_of_scale": False,
        "awaiting_post_cal": False, "confidence": 0.93, "level": "normal", "last_valid_value": 4.39,
        "last_valid_level": "normal", "dial_found": True, "dial_source": "yolo", "method": "moment/x",
        "vision_engine": "3.1.0", "vision_profile": "legacy", "process_ms": 31.5,
        "last_valid_ts": "2026-11-27T08:15:02.123+00:00",
        "conn_state": "connected", "meas_state": "valid", "quality": "ok", "reading_age_s": 0.1,
    }
    st.update(over)
    return st


def test_measurement_roundtrip_keeps_legacy_fields_and_unknown_extras():
    st = _reading_state(cam_id="cam-1", sparkline=[1.0, 2.0], future_field={"x": 1})
    m = Measurement.from_reading(st)
    assert m.instrument_id == "cam-1" and m.value == 4.39 and m.quality == "ok"
    assert m.quality_status is not None and m.quality_status.usable and m.is_analytics_grade()
    back = m.to_reading_dict()
    for k, v in st.items():
        assert back[k] == v, k          # ни одно прежнее поле не потеряно и не изменено
    assert back["future_field"] == {"x": 1}
    assert "quality_status" not in back  # аддитивные поля не попадают в WS/MQTT-формат
    assert m.to_wire()["schema"] == "gv.reading/1"


def test_measurement_none_semantics_no_fake_values():
    st = _reading_state(value=None, raw_value=float("nan"), angle=None, valid=False, confidence=None,
                        level=None, quality="awaiting_reading", invalid_reason="dial_not_found")
    m = Measurement.from_reading(st)
    assert m.value is None and m.raw_value is None and m.angle is None and m.confidence is None
    assert m.value_uncertainty is None and m.source_ts is None and m.mono_ns is None
    assert m.quality_status.state is QualityState.AWAITING_READING and not m.quality_status.usable
    assert m.quality_status.reason_class == "geometry"
    assert not m.is_analytics_grade()


def test_stale_level_is_quality_not_alarm():
    assert legacy_level_to_axes("stale") == (None, QualityState.NO_FRESH_DATA)
    assert legacy_level_to_axes("alert") == ("alert", None)
    m = Measurement.from_reading(_reading_state(level="stale", valid=False, value=None, quality="no_fresh_data"))
    assert m.level is None
    assert not m.quality_status.usable


def test_hold_state_is_not_usable_for_analytics():
    q = QualityStatus.from_reading(_reading_state(quality="hold", valid=False, value=4.39))
    assert q.state is QualityState.HOLD and q.usable is False


def test_naive_or_garbage_timestamps_are_not_accepted_or_replaced():
    m = Measurement.from_reading(_reading_state(ts="2026-11-27 08:15:02", last_frame_ts="мусор"))
    assert m.ts is None and m.last_frame_ts is None and m.measurement_key is None
    with pytest.raises(ValidationError):
        Measurement(instrument_id="x", ts="2026-11-27T08:15:02")  # без часового пояса


def test_measurement_confidence_range_and_nan_rejected():
    with pytest.raises(ValidationError):
        Measurement(instrument_id="x", confidence=1.5)
    with pytest.raises(ValidationError):
        Measurement(instrument_id="x", value=float("inf"))


def test_measurement_key_idempotent_and_depends_on_calibration_rev():
    a = measurement_key("i1", "2026-11-27T08:15:02.123+00:00", 3)
    b = measurement_key("i1", "2026-11-27T11:15:02.123+03:00", 3)   # тот же момент в другом поясе
    c = measurement_key("i1", "2026-11-27T08:15:02.123+00:00", 4)
    assert a == b and a != c and a is not None
    assert measurement_key("i1", None, 3) is None
    assert to_utc_iso("2026-11-27T08:15:02Z") == "2026-11-27T08:15:02.000+00:00"


def test_quality_state_values_match_demo_compute_live_states():
    """Каждое значение `quality`, которое реально выдаёт код, входит в QualityState."""
    cam = {"type": "phone_ws", "status": "online"}
    produced = set()
    for frame_age, frames_total, reading in [
        (0.5, 10, {"valid": True, "value": 1.0, "last_valid_ts": demo._dt.datetime.now(demo._dt.timezone.utc).isoformat()}),
        (0.5, 10, {"valid": False, "value": None, "out_of_scale": True}),
        (0.5, 10, {"valid": False, "value": None}),
        (None, 0, None),
        (None, 5, {"valid": False, "value": None, "last_valid_ts": "2020-01-01T00:00:00+00:00"}),
        (0.5, 10, {"valid": False, "value": None, "last_valid_ts": demo._dt.datetime.now(demo._dt.timezone.utc).isoformat()}),
    ]:
        info = {"status": "online" if frame_age is not None else "offline", "frame_age": frame_age,
                "frames_total": frames_total}
        produced.add(demo.compute_live_states(cam, info, reading)["quality"])
    assert produced, "compute_live_states ничего не вернул"
    assert produced <= {s.value for s in QualityState}, produced - {s.value for s in QualityState}


def test_invalid_reason_classes_cover_documented_codes():
    for code in ("no_frame", "dial_not_found", "track_lost", "blur", "dark", "overexposed", "scale_not_visible",
                 "low_confidence_unconfirmed", "out_of_scale", "not_calibrated", "calibration_unconfirmed",
                 "unsupported_instrument", "partial_occlusion", "low_confidence"):
        assert classify_invalid_reason(code) not in (None, "unknown"), code
    assert classify_invalid_reason("brand_new_code") == "unknown"
    assert classify_invalid_reason(None) is None


# ---------------------------------------------------------------- Calibration
def test_calibration_scale_matches_main_calibration_model():
    from app.main import CalibrationModel

    raw = {"v_min": 0.0, "theta_min": 135.0, "v_max": 10.0, "theta_max": 45.0, "direction": "cw"}
    assert CalibrationScale.from_legacy(raw).model_dump(exclude={"roi", "points"}) == \
        CalibrationModel(**raw).model_dump(exclude={"roi"})
    for bad in ({"v_min": 1, "v_max": 1}, {"theta_min": 10, "theta_max": 10}, {"v_max": float("nan")}):
        with pytest.raises(ValidationError):
            CalibrationScale.from_legacy(bad)


def test_calibration_points_reserved_and_not_computable_by_engine():
    from app import vision

    pts = [{"theta": 135, "value": 0}, {"theta": 90, "value": 5}, {"theta": 45, "value": 10}]
    sc = CalibrationScale.from_legacy({"points": pts})
    assert sc.scale_kind == "piecewise_points" and not sc.is_computable_by_current_engine
    # фиксируем факт 3.1: движок игнорирует points (результат совпадает со шкалой без points)
    base = {"v_min": 0.0, "theta_min": 135.0, "v_max": 10.0, "theta_max": 45.0, "direction": "cw"}
    assert vision.angle_to_value(100.0, {**base, "points": pts}) == vision.angle_to_value(100.0, base)


def test_calibration_record_publishable_and_from_row():
    row = {"id": "i1", "calibration": {"v_min": 0, "v_max": 16}, "calibration_rev": 2,
           "calibration_meta": {"source": "auto", "status": "proposed", "confidence": 0.8}}
    rec = CalibrationRecord.from_instrument_row(row)
    assert rec.rev == 2 and not rec.is_publishable and rec.effective_from is None
    row["calibration_meta"] = {}
    assert CalibrationRecord.from_instrument_row(row).is_publishable
    with pytest.raises(ValidationError):
        CalibrationRecord(instrument_id="i", rev=-1, scale=CalibrationScale())


# ---------------------------------------------------------------- Forecast
def test_forecast_ok_from_real_analyzer():
    pa = PredictiveAnalyzer()
    pts = [(NOW + m * 60.0, 535.0 + 0.5 * m) for m in range(-30, 1)]
    raw = pa.analyze_series(_inst(), pts, window_min=60.0, horizon_min=60.0, now_unix=NOW)
    fr = ForecastResult.from_legacy(raw, calibration_rev=5)
    assert fr.is_computed and fr.status == "ok" and fr.calibration_rev == 5
    assert abs(fr.eta_warning_min - 40.0) < 0.25
    assert fr.forecast_at_horizon.lo95 <= fr.forecast_at_horizon.yhat <= fr.forecast_at_horizon.hi95
    assert fr.thresholds_eta["HH"].severity == "alert"
    assert fr.method_id == "theil_sen_robust" or fr.method_id
    assert "thresholds" not in fr.to_wire() and fr.to_wire()["trend_class"] == "rising_drift"


@pytest.mark.parametrize("valid,n,expected", [(False, 31, "stale_channel"), (True, 3, "insufficient_data")])
def test_forecast_not_computed_has_none_not_zero(valid, n, expected):
    pa = PredictiveAnalyzer()
    pts = [(NOW + m * 60.0, 535.0 + 0.5 * m) for m in range(-30, 1)][:n]
    raw = pa.analyze_series(_inst(valid=valid), pts, now_unix=NOW)
    assert raw["status"] == expected
    assert raw["breach_prob_alert_horizon"] == 0.0           # факт 3.1: «0.0» вместо «не вычислено»
    fr = ForecastResult.from_legacy(raw)
    assert fr.status == expected and not fr.is_computed
    assert fr.breach_prob_alert_horizon is None and fr.forecast_confidence is None and fr.anomaly_score is None
    assert (fr.current_level is None) == (not valid)         # «stale» — не уровень тревоги
    assert fr.eta_alert_min is None


def test_forecast_probability_range_validated():
    with pytest.raises(ValidationError):
        ForecastResult(instrument_id="x", status="ok", breach_prob_alert_horizon=1.2)


# ---------------------------------------------------------------- Diagnostics
def test_diagnostic_event_from_dispatch_is_not_alarm_and_confidence_not_invented():
    da = DispatchAnalyzer()
    inst = _inst()
    inst["reading"]["level"] = "alert"
    item = da.analyze_instrument(inst, [], None, now_unix=NOW)
    ev = DiagnosticEvent.from_dispatch_item(item, ts="2026-11-27T08:15:02.123+00:00", calibration_rev=1)
    assert ev.kind == "root_cause" and ev.code == "process_anomaly" and ev.is_alarm is False
    assert ev.confidence is None and ev.confidence_text            # текст 3.1 не парсится в число
    assert ev.health_score is not None and 0 <= ev.health_score <= 100
    with pytest.raises(ValidationError):
        DiagnosticEvent(kind="root_cause", source_component="x", instrument_id="i", code="c", is_alarm=True)


def test_diagnostic_event_from_anomaly_and_prediction_transition():
    pa = PredictiveAnalyzer()
    pts = [(NOW + m * 60.0, 535.0 + (0.0 if m < 0 else 40.0)) for m in range(-30, 1)]  # ступенька
    raw = pa.analyze_series(_inst(value=575.0), pts, now_unix=NOW)
    assert raw["status"] == "ok"
    assert raw["anomalies"], "ступенчатый сдвиг должен дать аномалию"
    ev = DiagnosticEvent.from_anomaly(raw["anomalies"][0], instrument_id="sim-02")
    assert ev.kind == "anomaly" and ev.is_alarm is False and ev.evidence

    tracker = PredictionEventTracker()
    pred = {"status": "ok", "valid": True, "current_level": "normal", "eta_alert_min": 10.0,
            "breach_prob_alert_horizon": 0.9,
            "thresholds_eta": {"HH": {"severity": "alert", "eta_median_min": 10.0, "threshold": 565.0}}}
    assert tracker.update({"sim-02": pred}, 1.0, {"sim-02": 1}) == []
    trans = tracker.update({"sim-02": pred}, 2.0, {"sim-02": 1})
    assert [t["text"] for t in trans] == ["imminent"]
    d = DiagnosticEvent.from_prediction_transition(trans[0], calibration_rev=1)
    assert d.kind == "prediction" and d.code == "imminent" and d.tone == "warning"
    assert {e.metric for e in d.evidence} >= {"eta_alert_min", "setpoint"}


# ---------------------------------------------------------------- EngineeringPlan
def test_engineering_plan_from_real_optimizer_result():
    disp = {"instruments": [
        {"id": f"p{i}", "code": f"К{i}", "name": f"Прибор {i}", "short_name": f"П{i}", "group": "Котлоагрегаты",
         "gauge_type": "temperature", "unit": "°C", "calibration": {"v_min": 0, "v_max": 600},
         "health_score": 40.0 + i, "equipment_health": 40.0 + i, "instrument_health": 80.0, "optical_health": 95.0,
         "root_cause": "process_anomaly", "root_cause_meta": {"label": "Перегрузка"},
         "modernization_needed": True, "critical_wear": False, "trips_24h": 3} for i in range(4)]}
    cfg = {"demo_pricing": True}
    res = optimize_modernization_budget(dispatch_overview=disp, predictive_overview=None, budget_rub=400_000,
                                        economics_config=cfg, time_limit_s=1.0)
    plan = EngineeringPlan.from_optimizer_result(res, input_digest=digest_inputs({"d": disp, "b": 400_000}),
                                                 economics_config=cfg, solver_backend="auto")
    assert plan.status == res["status"] and plan.budget_rub == 400_000
    assert plan.economics.basis == "demo"
    assert plan.reproducibility.input_digest and len(plan.reproducibility.input_digest) == 64
    assert all(it.instrument_id.startswith("p") for it in (plan.selected or []) + (plan.deferred or []))
    assert plan.solver is not None and plan.solver.solver_name
    assert digest_inputs({"a": 1, "b": 2}) == digest_inputs({"b": 2, "a": 1})


def test_engineering_plan_empty_status_is_not_optimal():
    res = optimize_modernization_budget(dispatch_overview={"instruments": []}, budget_rub=1000)
    plan = EngineeringPlan.from_optimizer_result(res)
    assert plan.status == "empty" and not plan.is_optimal


# ---------------------------------------------------------------- Registry / Runtime
def test_runtime_profiles_mirror_vision_profiles_without_changes():
    for name, cfg in VISION_PROFILES.items():
        rp = RuntimeProfile.from_vision_profile(cfg)
        assert rp.name == name
        for f in ("detector", "needle_mode", "imgsz", "redetect_every_n", "min_neural_conf", "use_seg"):
            assert getattr(rp, f) == getattr(cfg, f), (name, f)
    assert set(VISION_PROFILES) == {"legacy", "eco", "balanced", "precision"}
    assert normalize_profile_name(" ECO ") == "eco" and normalize_profile_name("zzz") == "legacy"
    assert normalize_profile_name(None) == "legacy"


def test_model_registry_manifest_validates_and_roundtrips():
    raw = json.loads((ROOT / "models" / "registry.json").read_text(encoding="utf-8"))
    reg = ModelRegistryContract.from_manifest(raw)
    assert reg.schema_ == "gv.model_registry/1" and len(reg.models) == len(raw["models"]) >= 1
    for m in reg.models:
        assert m.has_valid_sha256, m.model_id
        assert m.verified is None            # сверка не выполнялась — не «успешна»
    assert reg.to_manifest()["models"][0]["model_id"] == raw["models"][0]["model_id"]
    assert reg.find("нет-такой") is None


def test_model_registry_matches_runtime_registry_records():
    from app.vision_engine.registry import ModelRegistry

    live = ModelRegistry().list_models()
    reg = ModelRegistryContract.from_manifest(json.loads((ROOT / "models" / "registry.json").read_text("utf-8")))
    assert {m["model_id"] for m in live} == {m.model_id for m in reg.models}


def test_runtime_stamp_from_reading_does_not_invent_fallback():
    st = RuntimeStamp.from_reading(_reading_state(vision_profile="Balanced"))
    assert st.profile == "balanced" and st.requested_profile is None and st.fallback_reason is None
    assert st.model_sha256 is None and st.device is None


def test_no_nan_in_wire_output():
    m = Measurement.from_reading(_reading_state(raw_value=float("nan")))
    assert all(not (isinstance(v, float) and math.isnan(v)) for v in m.to_wire().values())


def test_cv02_additions_are_optional_and_geometry_reasons_classified():
    for code in ("geometry_ambiguous", "geometry_identity_unverified", "geometry_out_of_view"):
        assert classify_invalid_reason(code) == "geometry"
    st = RuntimeStamp(geometry_method="classical", geometry_state_id="src|inst|rev3|1280x720",
                      needle_estimator_revs={"opencv_v2": "r1"})
    assert st.geometry_model_rev is None and st.geometry_state_id.endswith("1280x720")
    # старая запись без новых полей по-прежнему разбирается, новые поля остаются None
    old = RuntimeStamp.from_reading(_reading_state())
    assert old.geometry_method is None and old.needle_estimator_revs is None
    m = Measurement.from_reading(_reading_state(invalid_reason="geometry_out_of_view", valid=False, value=None,
                                                 quality="awaiting_reading"))
    assert m.quality_status.reason_class == "geometry" and m.value is None
