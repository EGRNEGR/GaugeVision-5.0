"""Wave 9. Геометрия и запреты на применение сомнительных предложений."""
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import autocal as ac
from app.scale_vlm import ScaleVerdict, ScaleVLMVerifier


def _ring(values, radius=0.76):
    return [ac.Label(str(v), v, float(a % 360), radius, 0.99, (0, 0))
            for a, v in zip(np.linspace(155, 395, len(values)), values)]


TICKS = {"peaks": (np.linspace(155, 395, 41) % 360).tolist()}


@pytest.mark.parametrize("low, high", [(-1, 3), (-0.1, 0.3), (0, 17), (0, 16)])
def test_polar_wrap_direction_and_noise(low, high):
    assert ac.parse_number("ГОСТ 2405") is None
    assert ac.parse_number("123456789") is None
    noise = _ring([1.5, 2.5, 2026, 2405, 12345], 0.27)
    for cw in (True, False):
        values = np.linspace(low, high, 5)
        labels = _ring(values if cw else values[::-1]) + noise
        labels.append(ac.Label("2025", 2025, 200, 0.73, 1, (0, 0)))
        result = ac.fit_scale(labels, TICKS, {"МПа"}).response()
        assert result["status"] == "PROPOSED"
        assert result["inliers_count"] == 5
        assert result["clockwise"] is cw
        assert (result["angle_min"], result["angle_max"]) == ((155, 35) if cw else (35, 155))
        assert result["step"] == pytest.approx((high - low) / 40)
        assert result["v_min"] == low and result["v_max"] == high


def test_two_concentric_scales_do_not_mix_units():
    both = _ring([0, 50, 100, 150, 200], 0.59) + _ring([0, 4, 8, 12, 16], 0.87)
    primary = ac.fit_scale(both, TICKS, set())
    assert primary.ok and primary.calibration["v_max"] == 16
    assert primary.inliers == [5, 6, 7, 8, 9]
    # Нет координат единиц — связывать внешний ряд с одной из них небезопасно.
    assert ac.fit_scale(both, TICKS, {"бар", "psi"}).reason == "ambiguous"


def test_refuse_sparse_or_inconsistent_ticks():
    labels = _ring([0, 4, 8, 12, 16])
    for result in (ac.fit_scale(labels[:2], TICKS, set()),
                   ac.fit_scale(labels, {"peaks": [14, 33, 75]}, set()),
                   ac.fit_scale(labels, {"peaks": TICKS["peaks"][12:]}, set())):
        assert result.response()["status"] == "NEEDS_MANUAL_REVIEW"
        assert result.response()["v_max"] is None and result.response()["reasons"]


def test_unreadable(monkeypatch):
    monkeypatch.setattr(ac, "available", lambda: True)
    image = np.full((640, 640, 3), 255, np.uint8)
    for blur in (False, True):
        if blur:
            cv2.circle(image, (320, 320), 210, (0, 0, 0), 5)
            image = cv2.GaussianBlur(image, (101, 101), 24)
        assert ac.propose_wide(image).response()["status"] == "NEEDS_MANUAL_REVIEW"


def test_verifier_mock_no_network_and_conflict(monkeypatch):
    monkeypatch.setenv("VLM_BACKEND", "mock")
    monkeypatch.setattr("httpx.post", lambda *a, **k: pytest.fail("mock must be offline"))
    raw = dict(v_min=0, v_max=16, gauge_type="pressure", confidence=0.95, unit="bar")
    for extra in ({"v_min": 16}, {"confidence": 2}, {"v_max": "16"}, {"extra": True}):
        with pytest.raises(ValidationError):
            ScaleVerdict.model_validate({**raw, **extra})
    pr = ac.fit_scale(_ring([0, 4, 8, 12, 16]), TICKS, set())
    ac.check_verifier(pr, ScaleVLMVerifier(mock=ScaleVerdict(**raw)), None)
    assert pr.ok and pr.unit == "бар"
    raw["v_max"] = 25
    ac.check_verifier(pr, ScaleVLMVerifier(mock=ScaleVerdict(**raw)), None)
    assert pr.reason == "vlm_conflict" and pr.response()["v_max"] is None


def test_api_preview_does_not_mutate_instrument_or_setpoints(monkeypatch):
    import base64
    import struct
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", "1")
    monkeypatch.setattr(main.auth, "resolve_session", AsyncMock(side_effect=lambda token:
                        {"role": token, "username": "test"} if token in {"operator", "engineer", "admin"} else None))
    monkeypatch.setattr(main.db, "log_audit", AsyncMock())
    limits = {"ll_alert": 1, "l_warn": 2, "h_warn": 7, "hh_alert": 8}
    instrument = dict(is_primary=False, gauge_type="pressure", unit="МПа", thresholds=limits.copy(),
                      calibration={"v_min": 0, "v_max": 10})
    monkeypatch.setitem(main.service.instruments, "test-9", instrument)
    update = AsyncMock(return_value=instrument)
    monkeypatch.setattr(main.service, "mg_update_instrument", update)
    client = TestClient(main.app)
    url = "/api/v1/calibration/auto"
    assert client.post(url, json={}).status_code == 401
    client.headers["Authorization"] = "Bearer operator"
    bomb = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 8192, 8192)
    assert client.post(url, json={"image_base64": base64.b64encode(bomb).decode()}).status_code == 400
    monkeypatch.setattr(ac, "propose_wide", lambda image: ac.fit_scale(_ring([0, 4, 8, 12, 16]), TICKS, {"МПа"}))
    image = cv2.imencode(".png", np.full((300, 300, 3), 255, np.uint8))[1]
    roi = dict(mode="manual", cx=0.5, cy=0.5, r=0.45)
    response = client.post(url, json={"image_base64": base64.b64encode(image).decode(), "roi": roi})
    assert response.status_code == 200 and response.json()["status"] == "PROPOSED"
    assert response.json()["v_max"] == 16 and response.json()["step"] == 0.4
    assert instrument["calibration"]["v_max"] == 10 and instrument["thresholds"] == limits
    patch = {"calibration": {"v_min": 0, "v_max": 16, "theta_min": 155, "theta_max": 35}}
    path = "/api/instruments/test-9"
    assert client.patch(path, json=patch).status_code == 403
    update.assert_not_awaited()
    client.headers["Authorization"] = "Bearer engineer"
    assert client.patch(path, json=patch).status_code == 200
    assert set(update.await_args.args[1]) == {"calibration"}
    assert instrument["thresholds"] == limits
