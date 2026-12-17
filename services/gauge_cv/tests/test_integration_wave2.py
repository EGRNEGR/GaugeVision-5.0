"""
Интеграционные проверки второй волны (ветка integration-v4): безопасное декодирование кадра смартфона (IND-REQ-01),
калибровка интервалов прогноза за флагом (MATH-REQ-01), API многопериодного плана (MATH-REQ-04).
"""
from __future__ import annotations

import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.standard

NOW = 1_765_000_000.0


def _png(w: int, h: int, payload: bool = False) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"\x00" + b"\x80" * (w * 3) if payload else b""
    idat = zlib.compress(raw * h if payload else b"")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def test_phone_frame_decode_rejects_oversized_header_before_decompression():
    from app.main import _decode_image

    ok = _decode_image(_png(16, 8, payload=True))
    assert isinstance(ok, np.ndarray) and ok.shape[:2] == (8, 16)
    assert _decode_image(_png(30000, 30000)) is None          # заголовок 30000x30000: отказ без распаковки
    assert _decode_image(b"not an image") is None


def _inst(rev: int) -> dict:
    return {"id": "sim-02", "code": "T1", "name": "T", "short_name": "T", "group": "Котлоагрегаты",
            "gauge_type": "temperature", "unit": "°C", "source_kind": "simulated", "calibration_rev": rev,
            "calibration": {"v_min": 0.0, "v_max": 600.0},
            "thresholds": {"ll_alert": 485.0, "l_warn": 505.0, "h_warn": 555.0, "hh_alert": 565.0},
            "reading": {"value": 535.0, "valid": True, "level": "normal"}}


def test_interval_calibration_is_off_by_default_and_additive_when_on(monkeypatch):
    from app import config
    from app.main import GaugeService
    from app.ng_contracts import ForecastResult
    from app.predictive_analytics import PredictiveAnalyzer

    assert config.PREDICTIVE_INTERVAL_CALIBRATION is False                    # выключено по умолчанию
    inst = _inst(0)
    pts = [(NOW + m * 60.0, 535.0 + 0.5 * m) for m in range(-30, 1)]
    ov = PredictiveAnalyzer().overview([inst], {"sim-02": pts}, now_unix=NOW)
    original = ov["instruments"][0]
    assert "interval_calibration" not in original

    svc = GaugeService()
    out = svc._apply_interval_calibration(ov, [inst], NOW)
    cal = out["instruments"][0]
    fh, fh0 = cal["forecast_at_horizon"], original["forecast_at_horizon"]
    for k in fh0:                                                             # исходные поля не изменены
        assert fh[k] == fh0[k]
    assert fh["lo95_cal"] < fh["yhat"] < fh["hi95_cal"] and fh["lo80_cal"] >= fh["lo95_cal"]
    assert cal["interval_calibration"]["method_id"] == "pi_cal_qt_v1" and cal["interval_calibration"]["prior_only"]
    fr = ForecastResult.from_legacy(cal)
    assert fr.forecast_at_horizon.hi95_cal == fh["hi95_cal"] and fr.interval_calibration["prior_only"] is True

    # реализованная ошибка обучает калибратор; смена ревизии калибровки сбрасывает состояние (R7)
    t_target = NOW + 30 * 60.0
    svc.interval_cal.observe("sim-02", t_target, 600.0)                       # сильный промах
    assert svc.interval_cal._state("sim-02").resolved >= 1
    svc._apply_interval_calibration(ov, [_inst(1)], NOW + 120.0)
    assert svc.interval_cal._state("sim-02").resolved == 0


async def test_interval_calibrator_state_survives_restart(tmp_path, monkeypatch):
    from app import config, db
    from app.main import GaugeService

    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "cal.db"))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setattr(config, "PREDICTIVE_INTERVAL_CALIBRATION", True)
    await db.init_db()
    try:
        a = GaugeService()
        st = a.interval_cal._state("i1")
        st.log_q[0.95][0] = 1.7
        st.resolved = 12
        a._cal_revs["i1"] = 3
        await a.save_interval_calibrator()
        b = GaugeService()
        await b.load_interval_calibrator()
        assert b.interval_cal._state("i1").log_q[0.95][0] == pytest.approx(1.7)
        assert b.interval_cal._state("i1").resolved == 12 and b._cal_revs == {"i1": 3}
        await db.set_state("forecast_calibrator", {"state": {"horizons": [1.0]}, "revs": {}})   # несовместимо
        c = GaugeService()
        await c.load_interval_calibrator()                                    # не падает, старт с априорных
        assert c.interval_cal._state("i1").resolved == 0
    finally:
        await db.close_db()


def test_multiperiod_plan_api_requires_explicit_assumptions_and_saves_with_them():
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory(prefix="gv_mp_api_") as tmp:
        keys = ("GAUGEVISION_DEMO", "GAUGEVISION_DB", "GAUGEVISION_SF_DB", "GAUGEVISION_AUTH_REQUIRED")
        orig = {k: os.environ.get(k) for k in keys}
        os.environ.update({"GAUGEVISION_DEMO": "1", "GAUGEVISION_DB": str(Path(tmp) / "mp.db"),
                           "GAUGEVISION_SF_DB": str(Path(tmp) / "sf.db"), "GAUGEVISION_AUTH_REQUIRED": "1"})
        try:
            from app import config, main as gv_main

            config.configure_runtime(demo=True, db_path=os.environ["GAUGEVISION_DB"], device="cpu")
            with TestClient(gv_main.app) as client:
                r = client.post("/api/auth/login", json={"username": config.OPERATOR_USERNAME,
                                                          "password": config.OPERATOR_PASSWORD})
                assert r.status_code == 200
                body = {"budgets": [150000, 150000, 150000], "discount_rate": 0.12, "life_years": 10,
                        "time_limit_s": 5.0}
                assert client.post("/api/optimizer/multiperiod", json=body).status_code == 403     # только engineer
                r = client.post("/api/auth/login", json={"username": config.ENGINEER_USERNAME,
                                                          "password": config.ENGINEER_PASSWORD})
                assert r.status_code == 200
                # допущения обязательны: без ставки дисконтирования и срока службы — 422, значений по умолчанию нет
                assert client.post("/api/optimizer/multiperiod", json={"budgets": [1000]}).status_code == 422
                assert client.post("/api/optimizer/multiperiod", json={**body, "budgets": [-1]}).status_code == 422
                res = client.post("/api/optimizer/multiperiod", json={**body, "save_as": "План 3 года"})
                assert res.status_code == 200, res.text
                d = res.json()
                assert d["status"] in ("optimal", "time_limit") and d["kind"] == "multiperiod"
                assert d["assumptions"]["discount_rate"]["status"] == "предположение пользователя"
                assert d["assumptions"]["life_years"]["value"] == 10.0
                assert "удорожание не задано" in d["assumptions"]["escalation"]["source"]
                assert len(d["spend_by_period"]) == 3 and all(s <= 150000 + 1e-6 for s in d["spend_by_period"])
                assert d["schedule"] and {x["period"] for x in d["schedule"]} <= {0, 1, 2}
                assert d["optimality_gap"] is not None and d["plan_id"]
                plans = client.get("/api/optimizer/plans").json()
                assert any(p["id"] == d["plan_id"] for p in plans)
                from app.ng_contracts import plan_from_multiperiod

                plan = plan_from_multiperiod(d)
                assert plan.budgets == [150000.0] * 3 and plan.assumptions["discount_rate"]["value"] == 0.12
        finally:
            for k, v in orig.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
