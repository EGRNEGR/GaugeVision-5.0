"""ER-02: проверка актуальности показаний и статуса свежести в /api/architecture/streams и /api/architecture/status."""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

from fastapi.testclient import TestClient

from app import config, main as app_main


def _login_operator(client: TestClient) -> dict[str, str]:
    r = client.post(
        "/api/auth/login",
        json={"username": config.OPERATOR_USERNAME, "password": config.OPERATOR_PASSWORD},
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_architecture_streams_and_status_hide_stale_and_empty_readings(tmp_path, monkeypatch):
    monkeypatch.setenv("GAUGEVISION_DEMO", "1")
    monkeypatch.setenv("GAUGEVISION_AUTH_REQUIRED", "1")
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "gv.db"))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(tmp_path / "sf.db"))
    monkeypatch.setenv("GAUGEVISION_VIDEOS_DIR", str(tmp_path / "videos"))
    monkeypatch.setenv("GAUGEVISION_INCIDENTS_DIR", str(tmp_path / "incidents"))
    monkeypatch.setenv("GAUGEVISION_AUTO_SPECS_DIR", str(tmp_path / "auto_specs"))
    monkeypatch.setenv("GAUGEVISION_MODBUS_ENABLED", "0")
    monkeypatch.setenv("GAUGEVISION_MQTT_ENABLED", "0")
    monkeypatch.setenv("GAUGEVISION_DEVICE", "cpu")

    svc = app_main.service
    with TestClient(app_main.app, base_url="https://testserver") as client:
        hdr = _login_operator(client)
        now = _dt.datetime.now(_dt.timezone.utc)
        old_ts = (now - _dt.timedelta(seconds=20.0)).isoformat()
        fresh_ts = (now - _dt.timedelta(seconds=0.4)).isoformat()

        cam_stale_id = "cam-er02-stale"
        cam_live_id = "cam-er02-live"
        bench_empty_id = "bench-er02-empty"
        bench_live_id = "bench-er02-live"

        monkeypatch.setitem(svc.cameras, cam_stale_id, {
            "id": cam_stale_id, "name": "Stale Cam", "type": "rtsp",
            "source_url": "rtsp://10.20.0.10/1", "unit": "МПа",
            "calibration": {"v_min": 0.0, "v_max": 10.0}, "thresholds": {},
        })
        monkeypatch.setitem(svc.last, cam_stale_id, {
            "value": 7.3333, "level": "normal", "valid": True,
            "last_valid_ts": old_ts, "confidence": 0.91, "process_ms": 14.0,
        })
        monkeypatch.setitem(svc.cameras, cam_live_id, {
            "id": cam_live_id, "name": "Live Cam", "type": "rtsp",
            "source_url": "rtsp://10.20.0.11/1", "unit": "МПа",
            "calibration": {"v_min": 0.0, "v_max": 10.0}, "thresholds": {},
        })
        monkeypatch.setitem(svc.last, cam_live_id, {
            "value": 6.4, "level": "warning", "valid": True,
            "last_valid_ts": fresh_ts, "confidence": 0.95, "process_ms": 12.0,
        })
        monkeypatch.setitem(svc.bench_channels, bench_empty_id, {
            "id": bench_empty_id, "code": "B-EMPTY", "name": "Empty Bench",
            "group": "Котлы", "type": "video_file",
            "source_url": "rtsp://edge-ktc-01.local:554/empty", "unit": "МПа",
        })
        svc.bench_last.pop(bench_empty_id, None)
        monkeypatch.setitem(svc.bench_channels, bench_live_id, {
            "id": bench_live_id, "code": "B-LIVE", "name": "Live Bench",
            "group": "Котлы", "type": "video_file",
            "source_url": "rtsp://edge-ktc-01.local:554/live", "unit": "МПа",
        })
        monkeypatch.setitem(svc.bench_last, bench_live_id, {
            "ts": fresh_ts, "value": 4.2, "valid": True, "level": "normal",
            "confidence": 0.88, "process_ms": 18.0,
        })

        orig_tel = svc.streams.channel_telemetry
        orig_info = svc.streams.info

        def fake_info(cid: str):
            if cid == cam_stale_id:
                return {"status": "reconnecting", "fps": 0.0, "frames_total": 12,
                        "fail_count": 3, "last_error": "timeout", "frame_age": 19.0}
            if cid in (cam_live_id, bench_live_id):
                return {"status": "online", "fps": 6.0, "frames_total": 40,
                        "fail_count": 0, "last_error": None, "frame_age": 0.2}
            if cid == bench_empty_id:
                return {"status": "offline", "fps": 0.0, "frames_total": 0,
                        "fail_count": 0, "last_error": None, "frame_age": None}
            return orig_info(cid)

        def fake_tel(cid: str):
            base = orig_tel(cid)
            if cid == cam_stale_id:
                q = dict(base["quality"], health_status="OFFLINE")
                return {**base, **fake_info(cid), "quality": q}
            if cid in (cam_live_id, bench_live_id):
                q = dict(base["quality"], health_status="ONLINE")
                return {**base, **fake_info(cid), "quality": q}
            if cid == bench_empty_id:
                q = dict(base["quality"], health_status="OFFLINE")
                return {**base, **fake_info(cid), "quality": q}
            return base

        monkeypatch.setattr(svc.streams, "info", fake_info)
        monkeypatch.setattr(svc.streams, "channel_telemetry", fake_tel)

        r_streams = client.get("/api/architecture/streams", headers=hdr)
        assert r_streams.status_code == 200
        r_status = client.get("/api/architecture/status", headers=hdr)
        assert r_status.status_code == 200

        for payload in (r_streams.json(), r_status.json()["streams"]):
            by_id = {row["id"]: row for row in payload}

            stale = by_id[cam_stale_id]
            assert stale["value"] is None
            assert stale["level"] == "stale"
            assert stale["valid"] is False
            assert stale["freshness"] == "no_fresh_data"
            assert stale["meas_state"] == "no_fresh_data"
            assert stale["quality_status"] == "no_fresh_data"
            assert stale["reading_age_s"] >= 15.0

            empty = by_id[bench_empty_id]
            assert empty["value"] is None
            assert empty["level"] == "stale"
            assert empty["valid"] is False
            assert empty["freshness"] == "no_data"
            assert empty["quality_status"] == "disconnected"

            live_cam = by_id[cam_live_id]
            assert live_cam["value"] == 6.4
            assert live_cam["level"] == "warning"
            assert live_cam["valid"] is True
            assert live_cam["freshness"] == "valid"
            assert live_cam["quality_status"] == "ok"

            live_bench = by_id[bench_live_id]
            assert live_bench["value"] == 4.2
            assert live_bench["level"] == "normal"
            assert live_bench["valid"] is True
            assert live_bench["freshness"] == "valid"
            assert live_bench["quality_status"] == "ok"


def test_architecture_js_guards_stale_values_and_has_no_middle_dot():
    js_path = Path(__file__).resolve().parents[1] / "static" / "js" / "console" / "architecture.js"
    src = js_path.read_text(encoding="utf-8")
    assert "\u00b7" not in src
    assert "formatStreamReading" in src
    assert "Нет свежих данных" in src
