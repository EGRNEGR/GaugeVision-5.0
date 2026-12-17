"""Тесты онлайн-калибровки предиктивных интервалов (app/forecast_calibration.py)."""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")

from app.forecast_calibration import PRIOR_Q, Z95, IntervalCalibrator  # noqa: E402


def _pred(iid: str, yhat: float, se: float, hs=(15.0, 30.0, 60.0)) -> dict:
    pts = [{"h_min": h, "yhat": yhat, "lo95": yhat - Z95 * se, "hi95": yhat + Z95 * se,
            "lo80": yhat - 1.2816 * se, "hi80": yhat + 1.2816 * se} for h in hs]
    return {"status": "ok", "instrument_id": iid, "forecast_points": pts,
            "forecast_at_horizon": dict(pts[-1])}


def test_prior_only_matches_prior_quantiles_and_interpolates() -> None:
    cal = IntervalCalibrator()
    out = cal.calibrate(_pred("a", 10.0, 1.0, hs=(15.0, 30.0, 20.0)))
    by_h = {p["h_min"]: p for p in out["forecast_points"]}
    assert by_h[15.0]["hi95_cal"] == pytest.approx(10.0 + PRIOR_Q[0.95][1], abs=1e-3)
    assert by_h[30.0]["lo80_cal"] == pytest.approx(10.0 - PRIOR_Q[0.80][2], abs=1e-3)
    # 20 мин — между 15 и 30: множитель строго между соседними
    q20 = by_h[20.0]["hi95_cal"] - 10.0
    assert PRIOR_Q[0.95][1] < q20 < PRIOR_Q[0.95][2]
    assert out["interval_calibration"]["prior_only"] is True
    # исходные поля не тронуты
    assert by_h[15.0]["hi95"] == pytest.approx(10.0 + Z95)


def test_no_update_before_target_time() -> None:
    cal = IntervalCalibrator()
    cal.register(_pred("a", 0.0, 1.0), t_origin=0.0)
    q0 = cal.multiplier("a", 15.0)
    assert cal.observe("a", 15 * 60.0 - 1.0, 100.0) == 0  # цель ещё не наступила
    assert cal.multiplier("a", 15.0) == q0
    assert cal.observe("a", 15 * 60.0, 100.0) == 1  # огромный промах — множитель растёт
    assert cal.multiplier("a", 15.0) > q0


def test_stale_target_dropped_without_update() -> None:
    cal = IntervalCalibrator(match_tol_s=30.0)
    cal.register(_pred("a", 0.0, 1.0), t_origin=0.0)
    q0 = cal.multiplier("a", 15.0)
    assert cal.observe("a", 15 * 60.0 + 600.0, 100.0) == 0
    assert cal.multiplier("a", 15.0) == q0


def test_min_spacing_limits_registrations() -> None:
    cal = IntervalCalibrator(min_spacing_s=60.0)
    assert cal.register(_pred("a", 0.0, 1.0), t_origin=0.0) == 3
    assert cal.register(_pred("a", 0.0, 1.0), t_origin=30.0) == 0
    assert cal.register(_pred("a", 0.0, 1.0), t_origin=61.0) == 3


@pytest.mark.parametrize("true_scale", [0.4, 3.0])
def test_converges_to_nominal_coverage(true_scale: float) -> None:
    """Ошибки N(0, (true_scale·se)^2): калиброванный PI95 должен покрыть ≈95 % после адаптации
    (и сужаться, если априорный множитель завышен; и расширяться, если занижен)."""
    rng = np.random.default_rng(3)
    cal = IntervalCalibrator(eta=0.05, min_spacing_s=60.0)
    hits = []
    t = 0.0
    for k in range(6000):
        t = k * 60.0
        pred = _pred("x", 0.0, 1.0)
        c = cal.calibrate(pred)
        p15 = next(p for p in c["forecast_points"] if p["h_min"] == 15.0)
        cal.register(pred, t_origin=t)
        y = float(rng.normal(0.0, true_scale))
        cal.observe("x", t, y)  # закрывает прогнозы, сделанные 15/30/60 мин назад
        if k > 3000:
            hits.append(p15["lo95_cal"] <= y <= p15["hi95_cal"])
    cov = float(np.mean(hits))
    assert 0.93 <= cov <= 0.97, cov
    assert cal.multiplier("x", 15.0) == pytest.approx(1.959964 * true_scale, rel=0.2)


def test_state_roundtrip_and_reset() -> None:
    cal = IntervalCalibrator()
    cal.register(_pred("a", 0.0, 1.0), t_origin=0.0)
    cal.observe("a", 900.0, 50.0)
    sd = cal.state_dict()
    cal2 = IntervalCalibrator()
    cal2.load_state_dict(sd)
    assert cal2.multiplier("a", 15.0) == pytest.approx(cal.multiplier("a", 15.0))
    cal2.reset("a")
    assert cal2.multiplier("a", 15.0) == pytest.approx(PRIOR_Q[0.95][1])


def test_not_ok_prediction_passthrough_and_validation() -> None:
    cal = IntervalCalibrator()
    out = cal.calibrate({"status": "insufficient_data", "instrument_id": "a", "forecast_points": []})
    assert out["interval_calibration"] is None
    assert cal.register({"status": "stale_channel"}, t_origin=0.0) == 0
    with pytest.raises(ValueError):
        IntervalCalibrator(prior_q={0.95: (1.0, 2.0)})
    with pytest.raises(ValueError):
        IntervalCalibrator(prior_q={0.95: (1.0, -2.0, 3.0, 4.0)})
    with pytest.raises(ValueError):
        IntervalCalibrator(eta=-1.0)


def test_with_real_analyzer_output() -> None:
    from app.predictive_analytics import PredictiveAnalyzer

    rng = np.random.default_rng(11)
    t0 = 1_700_000_000.0
    pts = [(t0 + 30.0 * i, 5.0 + 0.002 * i + float(rng.normal(0, 0.05))) for i in range(120)]
    inst = {"id": "PT-1", "unit": "бар", "calibration": {"v_min": 0.0, "v_max": 10.0},
            "thresholds": {"h_warn": 8.0, "hh_alert": 9.0}, "reading": {"value": pts[-1][1], "valid": True}}
    pred = PredictiveAnalyzer().analyze_series(inst, pts, window_min=60.0, horizon_min=60.0, now_unix=pts[-1][0])
    assert pred["status"] == "ok"
    out = IntervalCalibrator().calibrate(pred)
    for p in out["forecast_points"]:
        assert p["lo95_cal"] <= p["yhat"] <= p["hi95_cal"]
        assert p["lo80_cal"] >= p["lo95_cal"] - 1e-9 and p["hi80_cal"] <= p["hi95_cal"] + 1e-9
        assert math.isfinite(p["hi95_cal"])
