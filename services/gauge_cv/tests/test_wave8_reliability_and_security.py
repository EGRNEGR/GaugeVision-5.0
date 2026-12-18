"""Wave 8 unit tests for gauge_cv MQTT EventEnvelope, freshness, alignment test, and security."""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from cryptography import x509
from fastapi.testclient import TestClient

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"
os.environ["YOLO_OFFLINE"] = "1"

ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = ROOT.parent.parent
for p in (str(REPO_ROOT), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import cert_gen, config, edge_ingest, main, net_policy, scada_gateway, security  # noqa: E402
from app.hard_collector import HardCaseCollector  # noqa: E402
from app.reduced_ui import classify_diagnostic_status  # noqa: E402
from app.streamer import CaptureWorker, FrameBroker  # noqa: E402
from shared.schemas import EventEnvelope  # noqa: E402


def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, auth_required: str = "1") -> None:
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "gv.db"))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(tmp_path / "sf.db"))
    monkeypatch.setenv("GAUGEVISION_HARD_CASES_DIR", str(tmp_path / "hard_cases"))
    monkeypatch.setenv("GAUGEVISION_VIDEOS_DIR", str(tmp_path / "videos"))
    monkeypatch.setenv("GAUGEVISION_DEMO", "1")
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", auth_required)
    monkeypatch.setenv("GAUGEVISION_MODBUS_ENABLED", "0")
    monkeypatch.setenv("GAUGEVISION_MQTT_ENABLED", "0")


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_mqtt_event_envelope_all_5_types_and_prefix_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GAUGEVISION_MQTT_TOPIC_PREFIX", raising=False)
    monkeypatch.setenv("MQTT_TOPIC_PREFIX", "custom/v1")
    monkeypatch.setenv("MQTT_HOST", "mosquitto")
    monkeypatch.setenv("MQTT_PORT", "1884")
    importlib.reload(config)
    assert config.MQTT_TOPIC_PREFIX == "custom/v1"
    assert config.MQTT_HOST == "mosquitto"
    assert config.MQTT_PORT == 1884

    # net_policy allows plaintext to mosquitto when GAUGEVISION_MQTT_ALLOW_PLAINTEXT=1
    monkeypatch.delenv("GAUGEVISION_MQTT_ALLOW_PLAINTEXT", raising=False)
    assert net_policy.mqtt_transport_error() is not None
    monkeypatch.setenv("GAUGEVISION_MQTT_ALLOW_PLAINTEXT", "1")
    assert net_policy.mqtt_transport_error() is None

    gw = scada_gateway.ScadaGateway()
    items = [
        {
            "seq_id": 1,
            "event_uuid": "11111111-1111-4111-8111-111111111111",
            "channel_id": "g-01",
            "payload_type": "alarm",
            "severity": "alert",
            "created_at": "2026-12-17T10:00:00Z",
            "payload": {
                "kind": "alarm",
                "camera_id": "cam.01",
                "instrument_id": "g-01",
                "level": "alert",
                "value": 9.5,
                "unit": "МПа",
                "setpoint": "HH",
                "setpoint_value": 9.0,
            },
        },
        {
            "seq_id": 2,
            "event_uuid": "22222222-2222-4222-8222-222222222222",
            "channel_id": "g-01",
            "payload_type": "health",
            "severity": "warning",
            "created_at": "2026-12-17T10:00:05Z",
            "payload": {
                "event_type": "GAUGE_STALE",
                "camera_id": "cam-01",
                "instrument_id": "g-01",
                "last_valid_ts": "2026-12-17T09:58:00Z",
            },
        },
        {
            "seq_id": 3,
            "event_uuid": "33333333-3333-4333-8333-333333333333",
            "channel_id": "cam-01",
            "payload_type": "alarm",
            "severity": "critical",
            "created_at": "2026-12-17T10:00:10Z",
            "payload": {
                "event_type": "CAMERA_SHIFTED",
                "camera_id": "cam-01",
                "event_payload": {"reason": "shift_exceeded"},
            },
        },
        {
            "seq_id": 4,
            "event_uuid": "44444444-4444-4444-8444-444444444444",
            "channel_id": "g-01",
            "payload_type": "alarm",
            "severity": "warning",
            "created_at": "2026-12-17T10:00:15Z",
            "payload": {
                "event_type": "REJECTED_RATE",
                "camera_id": "cam-01",
                "instrument_id": "g-01",
                "event_payload": {"instrument_id": "g-01", "rejected_rate": 0.4, "window_s": 60.0},
            },
        },
        {
            "seq_id": 5,
            "event_uuid": "55555555-5555-4555-8555-555555555555",
            "channel_id": "g-01",
            "payload_type": "alarm",
            "severity": "warning",
            "created_at": "2026-12-17T10:00:20Z",
            "payload": {
                "event_type": "OCCLUDED",
                "camera_id": "cam-01",
                "instrument_id": "g-01",
                "event_payload": {"instrument_id": "g-01", "reason": "partial_occlusion"},
            },
        },
    ]

    async def _run() -> None:
        res = await gw.deliver_batch(items)
        assert bool(res) and res.delivered == 5

    asyncio.run(_run())
    msgs = gw.mqtt.recent_messages(limit=20)
    v1_msgs = [m for m in msgs if "/events/gauge_cv/" in m["topic"]]
    assert len(v1_msgs) == 5
    seen_types = set()
    for m in v1_msgs:
        assert m["topic"].startswith("custom/v1/events/gauge_cv/")
        env = EventEnvelope.model_validate(m["payload"])
        seen_types.add(env.event_type.value)
    assert seen_types == {"GAUGE_THRESHOLD_BREACH", "GAUGE_STALE", "CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"}


def test_freshness_contract_stale_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path, auth_required="0")
    svc = main.GaugeService()
    cam = {
        "id": "cam-stale-1",
        "name": "Stale Gauge",
        "type": "rtsp",
        "gauge_type": "pressure",
        "unit": "МПа",
        "calibration": {"v_min": 0.0, "v_max": 10.0},
        "thresholds": {},
    }
    inst = {
        "id": "inst-stale-1",
        "source_id": "cam-stale-1",
        "is_primary": False,
        "name": "Secondary",
        "gauge_type": "pressure",
        "unit": "МПа",
        "calibration": {"v_min": 0.0, "v_max": 10.0},
        "thresholds": {},
        "roi": {"cx": 0.5, "cy": 0.5, "r": 0.2},
        "enabled": True,
        "created_at": "2026-12-17T10:00:00Z",
    }
    svc.cameras["cam-stale-1"] = cam
    svc.instruments["inst-stale-1"] = inst
    stale_rd = {
        "ts": "2026-12-17T09:50:00Z",
        "last_valid_ts": "2026-12-17T09:50:00Z",
        "value": 7.77,
        "raw_value": 7.77,
        "valid": True,
        "level": "normal",
    }
    svc.last["cam-stale-1"] = dict(stale_rd)
    svc.last["inst-stale-1"] = dict(stale_rd)

    with patch.object(svc.streams, "info", return_value={"status": "offline", "frames_total": 3, "frame_age": 120.0}), \
            patch.object(svc.streams, "status_of", return_value="offline"):
        p_cam = svc.public_camera(cam)
        p_inst = svc.public_instrument(inst, grid_pos=2)

    for pub in (p_cam, p_inst):
        assert pub["meas_state"] == "no_fresh_data"
        assert pub["diagnostic_status"] == "STALE"
        assert pub["reading"]["value"] is None
        assert pub["reading"]["valid"] is False
        assert pub["reading"]["last_valid_value"] == 7.77
        assert classify_diagnostic_status(pub)[0] == "STALE"


def test_calibration_model_and_alignment_test_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_env(monkeypatch, tmp_path, auth_required="1")
    cal = main.CalibrationModel(
        scale_min=0.0,
        scale_max=16.0,
        theta_min=135.0,
        theta_max=45.0,
        direction="cw",
        roi={"x": 160, "y": 80, "w": 320, "h": 320, "frame_width": 640, "frame_height": 480},
        fiducials=[{"x": 100, "y": 80}, {"x": 540, "y": 80}],
    )
    assert cal.v_min == 0.0 and cal.v_max == 16.0
    assert cal.roi is not None and cal.roi.mode == "manual"
    assert cal.fiducials == [{"x": 100.0, "y": 80.0}, {"x": 540.0, "y": 80.0}]

    with TestClient(main.app, base_url="https://testserver") as client:
        hdr = _login(client, config.OPERATOR_USERNAME, config.OPERATOR_PASSWORD)
        r_ok = client.post(
            "/api/v1/alignment/test",
            json={
                "calibration": cal.model_dump(),
                "test_shift_dx": 8.0,
                "test_shift_dy": -6.0,
                "test_rotation_deg": 3.0,
            },
            headers=hdr,
        )
        assert r_ok.status_code == 200, r_ok.text
        d_ok = r_ok.json()
        assert d_ok["status"] == "OK" and d_ok["ok"] is True
        assert d_ok["error_pct"] is not None and d_ok["error_pct"] <= 1.5

        r_shift = client.post(
            "/api/v1/alignment/test",
            json={
                "calibration": cal.model_dump(),
                "test_shift_dx": 180.0,
                "test_shift_dy": 0.0,
                "test_rotation_deg": 25.0,
            },
            headers=hdr,
        )
        assert r_shift.status_code == 200, r_shift.text
        d_shift = r_shift.json()
        assert d_shift["status"] == "CAMERA_SHIFTED" and d_shift["ok"] is False


def test_security_auth_ssrf_device_token_zip_and_cert_san(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _isolated_env(monkeypatch, tmp_path, auth_required="1")

    # 1. Fail-closed edge_ingest when auth enabled and token unset
    monkeypatch.delenv("GAUGEVISION_ESP32_DEVICE_TOKEN", raising=False)
    assert edge_ingest.verify_device_token("any", auth_required=True) is False
    assert edge_ingest.verify_device_token(None, auth_required=True) is False

    # 2. Decompression-bomb-safe header rejection in decode_jpeg_bytes
    fake_huge_png = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + (20000).to_bytes(4, "big") + (20000).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"
    assert edge_ingest.decode_jpeg_bytes(fake_huge_png) is None

    # 3. device_token masking in security.py
    redacted = security.redact_secrets_in_text("POST /api/v1/edge/esp32/frame?device_token=supersecret123&gauge_id=g1")
    assert "supersecret123" not in redacted and "device_token=***" in redacted

    # 4. device source validation in CaptureWorker
    worker = CaptureWorker("cam-dev", "device", "http://169.254.169.254/latest", FrameBroker(), asyncio.new_event_loop(), None)
    assert worker._open_capture() is None
    assert "отклонён" in (worker.last_error or "")

    # 5. hard_collector ZIP path traversal guard
    hc = HardCaseCollector(tmp_path / "hc_zip")
    img = np.full((32, 32, 3), 128, dtype=np.uint8)
    hc.save(img, gauge_id="g1", reason="low_confidence")
    (tmp_path / "hc_zip" / "bad.json").write_text('{"case_id": "../evil"}', encoding="utf-8")
    raw_zip = hc.export_zip_bytes()
    assert b"evil" not in raw_zip

    # 6. cert_gen DNS SAN includes gauge_cv
    cert_p, key_p = cert_gen.generate_self_signed_cert(tmp_path / "c.pem", tmp_path / "k.pem", lan_ip="127.0.0.1")
    cert_obj = x509.load_pem_x509_certificate(cert_p.read_bytes())
    dns_names = cert_obj.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    assert "gauge_cv" in dns_names and "localhost" in dns_names

    # 7. _spawn_io logs uncaught exceptions
    svc = main.GaugeService()

    async def _boom() -> None:
        raise RuntimeError("boom_io_test")

    async def _run_io() -> None:
        svc._spawn_io(_boom())
        await asyncio.sleep(0.05)

    with caplog.at_level(logging.ERROR):
        asyncio.run(_run_io())
    assert "boom_io_test" in caplog.text

    # 8. Auth on 5 v5.0 endpoints + cam_type='device' SSRF rejection + edge_ingest token-before-multipart
    with TestClient(main.app, base_url="https://testserver") as client:
        for method, path in (
            ("GET", "/reduced"),
            ("GET", "/metrics"),
            ("GET", "/api/v1/hard-cases"),
            ("GET", "/api/v1/hard-cases/export.zip"),
            ("POST", "/api/v1/calibration/ocr-suggest"),
        ):
            r = client.request(method, path)
            assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

        op_hdr = _login(client, config.OPERATOR_USERNAME, config.OPERATOR_PASSWORD)
        assert client.get("/reduced", headers=op_hdr).status_code == 200
        assert client.get("/metrics", headers=op_hdr).status_code == 403
        assert client.get("/api/v1/hard-cases", headers=op_hdr).status_code == 403

        eng_hdr = _login(client, config.ENGINEER_USERNAME, config.ENGINEER_PASSWORD)
        assert client.get("/api/v1/hard-cases", headers=eng_hdr).status_code == 200
        assert client.get("/api/v1/hard-cases/export.zip", headers=eng_hdr).status_code == 200

        adm_hdr = _login(client, config.ADMIN_USERNAME, config.ADMIN_PASSWORD)
        assert client.get("/metrics", headers=adm_hdr).status_code == 200

        r_dev = client.post(
            "/api/cameras",
            json={"name": "BadDev", "type": "device", "source_url": "rtsp://10.0.0.1/stream"},
            headers=eng_hdr,
        )
        assert r_dev.status_code == 422

        # Fail-closed ESP32 when token unset even with auth_required=1
        r_esp_unauth = client.post("/api/v1/edge/esp32/frame", content=b"not-parsed", headers={"Content-Type": "image/jpeg"})
        assert r_esp_unauth.status_code == 401
