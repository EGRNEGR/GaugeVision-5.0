"""
GaugeVision 5.0 (T-22) — Unit-тесты приёмника ESP32-CAM и OCR-помощника калибровки шкалы.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import cv2
import pytest
from fastapi.testclient import TestClient

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"
os.environ["YOLO_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import main  # noqa: E402
from app.ocr_calibration import parse_scale_from_text  # noqa: E402
from app.stream_manager import render_gauge_frame  # noqa: E402


def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "gv.db"))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(tmp_path / "sf.db"))
    monkeypatch.setenv("GAUGEVISION_HARD_CASES_DIR", str(tmp_path / "hard_cases"))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", "0")


def _render_gauge_jpeg(value: float = 5.2, unit: str = "bar") -> bytes:
    img = render_gauge_frame(
        code="ESP-01",
        name="ESP32 Manometer",
        unit=unit,
        value=value,
        v_min=0.0,
        v_max=10.0,
        width=640,
        height=480,
    )
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    assert ok
    return buf.tobytes()


def _build_multipart(fields: dict[str, str], filename: str, file_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = "----gv5testboundary7391"
    parts: list[bytes] = []
    for key, val in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def test_esp32_frame_ingest_raw_multipart_and_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path)
    monkeypatch.delenv("GAUGEVISION_ESP32_DEVICE_TOKEN", raising=False)
    jpeg = _render_gauge_jpeg(value=6.4, unit="bar")

    with TestClient(main.app) as client:
        # 1. Raw image/jpeg
        r_raw = client.post(
            "/api/v1/edge/esp32/frame?gauge_id=esp32-01",
            content=jpeg,
            headers={"Content-Type": "image/jpeg"},
        )
        assert r_raw.status_code == 200, r_raw.text
        data = r_raw.json()
        assert data["gauge_id"] == "esp32-01"
        assert data["status"] in {"VALID", "STALE", "CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"}
        assert data["timestamp"].endswith("Z")
        assert 0.0 <= data["confidence"] <= 1.0
        assert "esp32-01" in main.service.last

        # 2. Multipart/form-data
        mp_body, mp_ct = _build_multipart({"gauge_id": "esp32-02"}, "frame.jpg", jpeg, "image/jpeg")
        r_mp = client.post("/api/v1/edge/esp32/frame", content=mp_body, headers={"Content-Type": mp_ct})
        assert r_mp.status_code == 200, r_mp.text
        assert r_mp.json()["gauge_id"] == "esp32-02"

        # 3. X-Device-Token enforcement
        monkeypatch.setenv("GAUGEVISION_ESP32_DEVICE_TOKEN", "esp32-secret-42")
        r_unauth = client.post(
            "/api/v1/edge/esp32/frame?gauge_id=esp32-01",
            content=jpeg,
            headers={"Content-Type": "image/jpeg"},
        )
        assert r_unauth.status_code == 401

        r_auth = client.post(
            "/api/v1/edge/esp32/frame?gauge_id=esp32-01",
            content=jpeg,
            headers={"Content-Type": "image/jpeg", "X-Device-Token": "esp32-secret-42"},
        )
        assert r_auth.status_code == 200

        # 4. Broken JPEG -> 400
        r_bad = client.post(
            "/api/v1/edge/esp32/frame?gauge_id=esp32-01",
            content=b"not-a-valid-jpeg",
            headers={"Content-Type": "image/jpeg", "X-Device-Token": "esp32-secret-42"},
        )
        assert r_bad.status_code == 400


def test_ocr_scale_parser_units_and_ranges() -> None:
    s_bar = parse_scale_from_text("0 2 4 6 8 10 bar кл. 1.5")
    assert s_bar.min_val == 0.0
    assert s_bar.max_val == 10.0
    assert s_bar.units == "bar"
    assert s_bar.confidence >= 0.8

    s_mpa = parse_scale_from_text("0 0,4 0,8 1,2 1,6 МПа ГОСТ 2405")
    assert s_mpa.min_val == 0.0
    assert s_mpa.max_val == 1.6
    assert s_mpa.units == "MPa"

    s_temp = parse_scale_from_text("0 20 40 60 80 100 120 °C")
    assert s_temp.min_val == 0.0
    assert s_temp.max_val == 120.0
    assert s_temp.units == "°C"

    s_kpa = parse_scale_from_text("-5 -2,5 0 2,5 5 kPa")
    assert s_kpa.min_val == -5.0
    assert s_kpa.max_val == 5.0
    assert s_kpa.units == "kPa"

    s_kgf = parse_scale_from_text("0 4 8 12 16 кгс/см2")
    assert s_kgf.min_val == 0.0
    assert s_kgf.max_val == 16.0
    assert s_kgf.units == "кгс/см²"

    s_psi = parse_scale_from_text("0 50 100 150 200 psi")
    assert s_psi.min_val == 0.0
    assert s_psi.max_val == 200.0
    assert s_psi.units == "psi"


def test_ocr_suggest_endpoint_json_multipart_and_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path)
    jpeg = _render_gauge_jpeg(value=3.5, unit="МПа")

    with TestClient(main.app) as client:
        # 1. JSON with ocr_text
        r_json = client.post(
            "/api/v1/calibration/ocr-suggest",
            json={"ocr_text": "0 0.5 1.0 1.5 2.0 2.5 MPa"},
        )
        assert r_json.status_code == 200, r_json.text
        body = r_json.json()
        assert body["min_val"] == 0.0
        assert body["max_val"] == 2.5
        assert body["units"] == "MPa"
        assert body["confidence"] > 0.7

        # 2. Multipart image + ocr_text
        mp_body, mp_ct = _build_multipart({"ocr_text": "0 2 4 6 8 10 bar"}, "dial.jpg", jpeg, "image/jpeg")
        r_mp = client.post("/api/v1/calibration/ocr-suggest", content=mp_body, headers={"Content-Type": mp_ct})
        assert r_mp.status_code == 200
        assert r_mp.json()["units"] == "bar"
        assert r_mp.json()["max_val"] == 10.0

        # 3. Raw JPEG without ocr_text (fallback without model downloads)
        r_img = client.post(
            "/api/v1/calibration/ocr-suggest",
            content=jpeg,
            headers={"Content-Type": "image/jpeg"},
        )
        assert r_img.status_code == 200
        assert "confidence" in r_img.json()
        assert "backend" in r_img.json()

        # 4. Empty request -> 400
        r_empty = client.post("/api/v1/calibration/ocr-suggest", json={})
        assert r_empty.status_code == 400
