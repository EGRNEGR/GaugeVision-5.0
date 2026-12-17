"""Регрессия аудита E-PA-02: ETA не экстраполируется дальше 4× фактического охвата ряда."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402

T0 = 1_700_000_000.0
INST = {"id": "x", "calibration": {"v_min": 0, "v_max": 10}, "thresholds": {"h_warn": 8, "hh_alert": 9},
        "reading": {"value": 5.05, "valid": True}}


def test_short_span_gives_no_far_eta() -> None:
    pts = [(T0 + 4 * i, 5.0 + 0.01 * i) for i in range(6)]  # 20 с наблюдений
    r = PredictiveAnalyzer().analyze_series(INST, pts, window_min=60, horizon_min=60, now_unix=pts[-1][0])
    assert r["status"] == "ok"
    for d in r["thresholds_eta"].values():
        assert d["eta_median_min"] is None or d["eta_median_min"] <= 4 * 20 / 60 + 1e-9
        assert d["eta_early_min"] is None or d["eta_early_min"] <= 4 * 20 / 60 + 1e-9


def test_long_span_linear_eta_preserved() -> None:
    pts = [(T0 + 30 * i, 5.0 + 0.02 * i) for i in range(120)]  # 60 мин, 0,04/мин -> до 8,0 ещё ~25 мин
    inst = {**INST, "reading": {"value": pts[-1][1], "valid": True}}
    r = PredictiveAnalyzer().analyze_series(inst, pts, window_min=60, horizon_min=60, now_unix=pts[-1][0])
    eta = r["thresholds_eta"]["H"]["eta_median_min"]
    assert eta is not None and abs(eta - (8.0 - pts[-1][1]) / 0.04) < 1.0
