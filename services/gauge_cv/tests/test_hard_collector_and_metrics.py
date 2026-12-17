"""
GaugeVision 5.0 (T-10 + T-11) — Unit-тесты сборщика трудных кропов, Reduced UI и /metrics.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import sys
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"
os.environ["YOLO_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import main, vision  # noqa: E402
from app.hard_collector import HardCaseCollector  # noqa: E402
from app.stream_manager import render_gauge_frame  # noqa: E402


def _make_crop(seed: int) -> np.ndarray:
    img = np.full((120, 120, 3), (30 + seed * 10, 40, 50), dtype=np.uint8)
    cv2.circle(img, (60, 60), 40, (220, 220, 220), 2)
    cv2.line(img, (60, 60), (60 + seed * 3, 25), (0, 200, 255), 2)
    return img


def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    hc_dir = tmp_path / "hard_cases"
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "gv.db"))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(tmp_path / "sf.db"))
    monkeypatch.setenv("GAUGEVISION_HARD_CASES_DIR", str(hc_dir))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", "0")
    return hc_dir


def test_hard_collector_ring_buffer_rotation_5_of_8(tmp_path: Path) -> None:
    hc_dir = tmp_path / "hc_ring"
    collector = HardCaseCollector(hc_dir, max_items=5)
    reasons = [
        "low_confidence",
        "opencv_nn_disagreement",
        "REJECTED_RATE",
        "CAMERA_SHIFTED",
        "low_confidence",
        "REJECTED_RATE",
        "opencv_nn_disagreement",
        "CAMERA_SHIFTED",
    ]
    for idx in range(1, 9):
        meta = collector.save(
            _make_crop(idx),
            gauge_id=f"g-0{idx}",
            reason=reasons[idx - 1],
            confidence=0.2 + idx * 0.05,
            opencv_val=4.0 + idx * 0.1,
            nn_val=5.5 + idx * 0.1,
        )
        assert meta.gauge_id == f"g-0{idx}"

    assert collector.count() == 5
    jpgs = list(hc_dir.glob("*.jpg"))
    jsons = list(hc_dir.glob("*.json"))
    assert len(jpgs) == 5
    assert len(jsons) == 5

    cases = collector.list_cases()
    kept_ids = {item["gauge_id"] for item in cases}
    assert kept_ids == {"g-04", "g-05", "g-06", "g-07", "g-08"}
    for item in cases:
        for key in ("timestamp", "gauge_id", "reason", "confidence", "opencv_val", "nn_val"):
            assert key in item


def test_hard_collector_triggers_and_pipeline_hook(tmp_path: Path) -> None:
    collector = HardCaseCollector(
        tmp_path / "hc_trig",
        max_items=20,
        low_conf_threshold=0.45,
        disagree_pct=8.0,
    )
    crop = _make_crop(1)

    # Normal reading -> skipped
    assert collector.maybe_collect(
        crop, gauge_id="g-ok", confidence=0.92, opencv_val=5.0, nn_val=5.1, scale_span=10.0
    ) is None
    assert collector.count() == 0

    # Low confidence
    m1 = collector.maybe_collect(crop, gauge_id="g-low", confidence=0.21)
    assert m1 is not None and m1.reason == "low_confidence"

    # OpenCV vs NN disagreement (> 8% of span 10.0 -> > 0.8)
    m2 = collector.maybe_collect(
        crop, gauge_id="g-dis", confidence=0.85, opencv_val=3.0, nn_val=5.2, scale_span=10.0
    )
    assert m2 is not None and m2.reason == "opencv_nn_disagreement"

    # REJECTED_RATE & CAMERA_SHIFTED
    m3 = collector.maybe_collect(crop, gauge_id="g-rej", confidence=0.70, event_type="REJECTED_RATE")
    assert m3 is not None and m3.reason == "REJECTED_RATE"

    # Pipeline hook on CAMERA_SHIFTED
    ref = render_gauge_frame(
        code="PI-101", name="Gauge", unit="МПа", value=4.0, v_min=0.0, v_max=10.0, width=640, height=480
    )
    pipe = vision.GaugePipeline("cam-hc", alignment_enabled=True, hard_collector=collector)
    pipe.set_reference_frame(ref, fiducials=((24, 24, 48, 48), (560, 400, 48, 48)))
    blank = np.full_like(ref, 30)
    calib = {"v_min": 0.0, "theta_min": 135.0, "v_max": 10.0, "theta_max": 45.0, "direction": "cw"}
    thresh = {"ll_alert": 0.5, "l_warn": 1.0, "h_warn": 7.5, "hh_alert": 9.0, "lower_enabled": True}
    reading = pipe.process(blank, calib, thresh, "МПа", with_overlay=False)
    assert not reading.valid
    assert collector.count() == 4
    assert collector.list_cases()[0]["reason"] == "CAMERA_SHIFTED"


def test_zip_export_integrity_and_hard_cases_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hc_dir = _isolated_env(monkeypatch, tmp_path)
    direct = HardCaseCollector(hc_dir, max_items=10)
    for i in range(3):
        direct.save(
            _make_crop(i + 1),
            gauge_id=f"g-zip-{i}",
            reason="low_confidence",
            confidence=0.18,
            opencv_val=2.1,
            nn_val=4.5,
        )

    raw_zip = direct.export_zip_bytes()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["count"] == 3
        for item in manifest["items"]:
            img_bytes = zf.read(item["image_file"])
            arr = cv2.imdecode(np.frombuffer(img_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
            assert arr is not None and arr.size > 0
            meta_json = json.loads(zf.read(item["meta_file"]).decode("utf-8"))
            assert meta_json["gauge_id"] == item["gauge_id"]

    with TestClient(main.app) as client:
        r_list = client.get("/api/v1/hard-cases")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["count"] == 3
        assert len(body["items"]) == 3

        r_zip = client.get("/api/v1/hard-cases/export.zip")
        assert r_zip.status_code == 200
        assert "application/zip" in r_zip.headers["content-type"]
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf2:
            assert zf2.testzip() is None
            m2 = json.loads(zf2.read("manifest.json").decode("utf-8"))
            assert m2["count"] == 3


def test_reduced_ui_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path)
    with TestClient(main.app) as client:
        main.service.last["g-valid"] = {
            "ts": "2026-12-17T18:00:00Z",
            "value": 4.2,
            "unit": "МПа",
            "valid": True,
            "confidence": 0.91,
            "level": "normal",
        }
        main.service.last["g-stale"] = {
            "ts": "2026-12-17T17:58:00Z",
            "value": None,
            "unit": "МПа",
            "valid": False,
            "confidence": 0.10,
            "level": "stale",
            "invalid_reason": "low_confidence",
        }
        main.service.last["g-shift"] = {
            "ts": "2026-12-17T18:00:01Z",
            "value": None,
            "unit": "МПа",
            "valid": False,
            "confidence": 0.0,
            "invalid_reason": "camera_shifted",
            "event_type": "CAMERA_SHIFTED",
        }
        main.service.last["g-rate"] = {
            "ts": "2026-12-17T18:00:02Z",
            "value": 4.1,
            "unit": "МПа",
            "valid": False,
            "confidence": 0.65,
            "invalid_reason": "rejected_rate",
            "event_type": "REJECTED_RATE",
        }
        main.service.last["g-occ"] = {
            "ts": "2026-12-17T18:00:03Z",
            "value": 4.1,
            "unit": "МПа",
            "valid": False,
            "confidence": 0.0,
            "invalid_reason": "partial_occlusion",
            "event_type": "OCCLUDED",
        }

        resp = client.get("/reduced")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        text = resp.text
        assert "<script" not in text.lower()
        assert "/api/v1/hard-cases/export.zip" in text
        for token in (
            "VALID",
            "STALE",
            "CAMERA_SHIFTED",
            "REJECTED_RATE",
            "OCCLUDED",
            "E-STALE",
            "E-SHIFT",
            "E-RATE",
            "E-OCCL",
            "g-valid",
        ):
            assert token in text


def test_prometheus_metrics_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path)
    with TestClient(main.app) as client:
        main.service._metrics_reading_counts = {"valid": 7, "stale": 2, "rejected": 1}
        main.service.last["g-m1"] = {
            "ts": "2026-12-17T18:00:00Z",
            "last_valid_ts": "2026-12-17T18:00:00Z",
            "value": 5.0,
            "valid": True,
        }
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")
        body = resp.text

        for expected in (
            "gauge_cv_fps",
            "gauge_cv_reading_age_p95_seconds",
            "gauge_cv_mqtt_queue_depth",
            'gauge_cv_readings_ratio{status="valid"}',
            'gauge_cv_readings_ratio{status="stale"}',
            'gauge_cv_readings_ratio{status="rejected"}',
        ):
            assert expected in body

        for line in body.splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            m = re.match(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(?:\{[^}]*\})?\s+([+-]?\d+(?:\.\d+)?)$", line.strip())
            assert m is not None, f"Invalid Prometheus metric line: {line}"
            assert math.isfinite(float(m.group(1)))
