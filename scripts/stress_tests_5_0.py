"""Run section 8 with either Python or pytest, without starting network services."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import math
import os
import sqlite3
import struct
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPTS.parent))
_GATEWAY_DEPS = SCRIPTS.parent / "gateway" / ".t08-check" / "packages"
if importlib.util.find_spec("jwt") is None and _GATEWAY_DEPS.is_dir() and str(_GATEWAY_DEPS) not in sys.path:
    sys.path.append(str(_GATEWAY_DEPS))

from shared.db import IncidentStore, init_db
from shared.schemas import EventEnvelope, IncidentStatusUpdate

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@contextmanager
def _cv_fixture(work: Path):
    with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu"}):
        from services.gauge_cv.tests import test_alignment_and_postprocess as fixtures

        vision = fixtures.vision
        with (patch.object(fixtures.config, "YOLO_WEIGHTS", work / "unused.pt"),
              patch.object(vision, "_YOLO", False), patch.object(vision, "_VE_PROFILE", "legacy")):
            yield fixtures


def _alignment(work: Path) -> str:
    with _cv_fixture(work) as f:
        reference = f._make_panel_frame(4.0)
        errors = []
        for angle, dx, dy, value in ((3.0, 10, -8, 4.0), (-4.0, -12, 7, 6.5), (5.0, 8, 10, 2.5)):
            frame = f._warp_frame(f._make_panel_frame(value), angle, dx, dy)
            pipeline = f.vision.GaugePipeline("stress-align", alignment_enabled=True)
            pipeline.set_reference_frame(reference, fiducials=f.FIDUCIALS)
            reading = pipeline.process(frame, f.CALIB_0_10, f.THRESHOLDS_0_10, "МПа", with_overlay=False)
            assert reading.valid and reading.value is not None, reading.debug
            assert reading.debug["alignment"]["status"] == f.ALIGN_OK
            errors.append(abs(reading.value - value) / 10.0 * 100)
        worst = max(errors)
        assert worst <= 1.5, f"maximum scale error {worst:.3f}%"
        f.TestAlignmentAndPostprocess().test_severe_camera_shift_returns_camera_shifted()
    return f"Максимум {worst:.3f}% шкалы. При сильном сдвиге — CAMERA_SHIFTED."


def _postprocess(work: Path) -> str:
    with _cv_fixture(work) as f:
        tests = f.TestAlignmentAndPostprocess()
        tests.test_single_spike_rejected_rate_and_occlusion_no_false_alarm()
        tests.test_sustained_jump_confirmed_after_4_frames()
    return "Одиночный выброс — REJECTED_RATE без тревоги. Скачок подтверждён на 4-м кадре."


def _event(event_type: str, payload: dict, source: str = "gauge_cv") -> EventEnvelope:
    return EventEnvelope(
        event_id=str(uuid4()), timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        source=source, camera_id="cam-stress", event_type=event_type, severity="warning", status="new",
        confidence=None, crop_path=None, payload=payload,
    )


def _stale_and_sqlite(work: Path) -> str:
    from services.gauge_cv.app import config as gv_config
    from services.gauge_cv.app.main import GaugeService
    from services.gauge_cv.app.ng_contracts import Measurement
    from services.gauge_cv.app.reduced_ui import classify_diagnostic_status
    from services.gauge_cv.app.scada_gateway import FLAG_READING_STALE, ScadaGateway
    from services.gauge_cv.app.store_forward import StoreAndForwardBuffer

    last_valid = (datetime.now(UTC) - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    stale_reading = {
        "instrument_id": "g-07",
        "source_id": "cam-stress",
        "ts": last_valid,
        "valid": True,
        "value": 9.4,
        "raw_value": 9.4,
        "level": "alert",
        "last_valid_ts": last_valid,
    }
    cam_meta = {
        "id": "cam-stress",
        "name": "Stress Cam",
        "type": "rtsp",
        "gauge_type": "pressure",
        "unit": "МПа",
        "calibration": {"v_min": 0.0, "v_max": 10.0},
        "thresholds": {},
    }
    inst_meta = {
        "id": "g-07",
        "source_id": "cam-stress",
        "is_primary": False,
        "name": "Gauge 07",
        "code": "G-07",
        "gauge_type": "pressure",
        "unit": "МПа",
        "calibration": {"v_min": 0.0, "v_max": 10.0},
        "thresholds": {},
        "roi": {"cx": 0.5, "cy": 0.5, "r": 0.2},
        "enabled": True,
        "created_at": last_valid,
    }

    svc = GaugeService()
    svc.cameras["cam-stress"] = cam_meta
    svc.instruments["g-07"] = inst_meta
    svc.last["cam-stress"] = dict(stale_reading)
    svc.last["g-07"] = dict(stale_reading)
    offline_info = {"status": "offline", "fps": 0.0, "frames_total": 2, "fail_count": 3, "frame_age": 120.0}
    with patch.object(svc.streams, "info", return_value=offline_info), \
            patch.object(svc.streams, "status_of", return_value="offline"):
        pub_cam = svc.public_camera(cam_meta)
        pub_inst = svc.public_instrument(inst_meta, grid_pos=2)

    for pub in (pub_cam, pub_inst):
        assert pub["meas_state"] == "no_fresh_data"
        assert pub["diagnostic_status"] == "STALE"
        assert pub["reading"]["value"] is None
        assert pub["reading"]["valid"] is False
        assert pub["reading"]["level"] == "stale"
        assert classify_diagnostic_status(pub)[0] == "STALE"

    printed = Measurement.from_reading(pub_inst["reading"]).to_wire()
    assert printed["value"] is None and printed["raw_value"] is None and printed["level"] is None
    json.dumps(printed, allow_nan=False)

    scada = ScadaGateway()
    scada.modbus.update_from_instruments([pub_inst])
    row = scada.modbus.registers_snapshot()["instruments"][0]
    assert row["status_code"] == 3 and row["state_flags"] & FLAG_READING_STALE
    assert (row["raw_hi"], row["raw_lo"]) == (0x7FC0, 0)
    assert math.isnan(struct.unpack(">f", struct.pack(">HH", row["raw_hi"], row["raw_lo"]))[0])

    async def test_sf_drain() -> None:
        sf = StoreAndForwardBuffer(work / "sf_stress.db")
        sf.configure(deliver_cb=scada.deliver_batch)
        try:
            with patch.object(gv_config, "MQTT_ENABLED", False), \
                    patch.dict(os.environ, {"MQTT_TOPIC_PREFIX": "gaugevision/v1"}):
                await sf.init()
                await sf.set_outage(True, "stress outage")
                enq = await sf.enqueue(
                    channel_id="g-07",
                    payload_type="health",
                    severity="warning",
                    payload={
                        "event_type": "GAUGE_STALE",
                        "camera_id": "cam-stress",
                        "instrument_id": "g-07",
                        "last_valid_ts": last_valid,
                        "text": "no_fresh_data",
                        "ts": last_valid,
                    },
                )
                assert enq["status"] == "pending"
                assert await sf.pending_count() == 1
                await sf.set_outage(False, "recovered")
                if sf._recover_task is not None:
                    await sf._recover_task
                else:
                    await sf.flush_pending(max_batches=5)
                assert await sf.pending_count() == 0
                recent = scada.mqtt.recent_messages(limit=5)
                topics = [m["topic"] for m in recent]
                assert "gaugevision/v1/events/gauge_cv/cam-stress" in topics
                env_msg = next(m["payload"] for m in recent if m["topic"] == "gaugevision/v1/events/gauge_cv/cam-stress")
                EventEnvelope.model_validate(env_msg)
        finally:
            await sf.close()

    asyncio.run(test_sf_drain())

    db_path = work / "incidents.db"
    event = _event("GAUGE_STALE", {"instrument_id": "g-07", "last_valid_ts": last_valid})

    async def concurrent_writes() -> None:
        await init_db(db_path)
        store = IncidentStore(db_path)
        assert await asyncio.gather(*(store.create(event) for _ in range(12))) == [event] * 12
        ack = IncidentStatusUpdate(status="ack", reason="stress check")
        results = await asyncio.gather(*(store.update_status(event.event_id, ack, author="stress") for _ in range(12)))
        assert all(result.status == "ack" and result.timestamp == event.timestamp for result in results)
        assert await store.get(event.event_id) == results[0]

    asyncio.run(concurrent_writes())
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT event_id, status FROM incidents").fetchall() == [(event.event_id, "ack")]
        assert db.execute("SELECT event_id, status FROM operator_notes").fetchall() == [(event.event_id, "ack")]
    return "public_camera/instrument STALE->null, S&F дренаж EventEnvelope, Modbus qNaN, 12x SQLite ok."


def _ppe(work: Path) -> str:
    import cv2
    import numpy as np

    from services.safety_cv.core.consolidator import EventConsolidatorV3
    from services.safety_cv.core.models import MockDetector
    from services.safety_cv.core.ppe_binding import bind_ppe
    from services.safety_cv.detectors.zones_fire_blur import anonymize_faces
    from shared.schemas import EventType

    height, width = 240, 320
    frame = np.full((height, width, 3), (40, 90, 130), dtype=np.uint8)
    hx1, hy1, hx2, hy2 = int(0.43 * width), int(0.10 * height), int(0.57 * width), int(0.26 * height)
    for row in range(hy1, hy2, 4):
        for col in range(hx1, hx2, 4):
            color = (240, 240, 240) if ((row + col) // 4) % 2 == 0 else (20, 20, 20)
            frame[row : min(row + 4, hy2), col : min(col + 4, hx2)] = color

    detector = MockDetector(helmet=False, vest=True, track_id="trk-7")
    first_det = detector.detect(frame, camera_id="cam-stress", timestamp_s=0.0)
    (binding,) = bind_ppe(first_det)
    assert binding.helmet is None and binding.vest is not None

    consolidator = EventConsolidatorV3()
    for index in range(4):
        det = detector.detect(frame, camera_id="cam-stress", timestamp_s=index * 0.5)
        assert consolidator.update(det) == []

    confirmed = consolidator.update(detector.detect(frame, camera_id="cam-stress", timestamp_s=2.0))
    assert len(confirmed) == 1
    violation = confirmed[0]
    assert violation.event_type == EventType.NO_HELMET
    assert violation.track_id == "trk-7"
    assert violation.camera_id == "cam-stress"

    head = first_det.people[0].head
    assert head is not None
    anonymized = anonymize_faces(frame, [(head.x1, head.y1, head.x2, head.y2)], method="gaussian")
    crop_file = work / "no-helmet-trk-7.jpg"
    assert cv2.imwrite(str(crop_file), anonymized)
    assert crop_file.is_file() and crop_file.stat().st_size > 0

    roi_before = cv2.cvtColor(frame[hy1:hy2, hx1:hx2], cv2.COLOR_BGR2GRAY)
    roi_after = cv2.cvtColor(anonymized[hy1:hy2, hx1:hx2], cv2.COLOR_BGR2GRAY)
    assert not np.array_equal(roi_before, roi_after)
    assert cv2.Laplacian(roi_after, cv2.CV_64F).var() < cv2.Laplacian(roi_before, cv2.CV_64F).var() * 0.1

    bg_mask = np.ones((height, width), dtype=bool)
    bg_mask[int(head.y1) : int(math.ceil(head.y2)), int(head.x1) : int(math.ceil(head.x2))] = False
    assert np.array_equal(anonymized[bg_mask], frame[bg_mask])

    envelope = EventEnvelope(
        event_id=str(uuid4()),
        timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        source="safety_cv",
        camera_id="cam-stress",
        event_type="NO_HELMET",
        severity="warning",
        status="new",
        confidence=0.92,
        crop_path="crops/cam-stress/no-helmet-trk-7.jpg",
        payload={"track_id": "trk-7"},
    )
    assert EventEnvelope.model_validate_json(envelope.model_dump_json()) == envelope

    for index in range(5, 124):
        det = detector.detect(frame, camera_id="cam-stress", timestamp_s=index * 0.5)
        assert consolidator.update(det) == []

    return "NO_HELMET подтверждён за 2.0 с, кроп обезличен, 0 дублей за 60 с cooldown."


def _tracking(_work: Path) -> str:
    import numpy as np

    from services.safety_cv.detectors.drowsiness import DrowsinessDetector, FaceObservation
    from services.safety_cv.detectors.fall_detector import FallDetector, FallDetectorConfig, PoseObservation
    from services.safety_cv.detectors.zones_fire_blur import DangerZone, PolygonZoneChecker

    detector = FallDetector(FallDetectorConfig(immobility_threshold_s=3.5))

    # 1. Mechanic squat sequence: rapid drop + stationary crouch, but torso stays upright -> 0 false alarms.
    t_sq = 1000.0
    squat_alerts = 0
    for _ in range(5):
        res = detector.update(
            PoseObservation(track_id="trk-mech", timestamp=t_sq, shoulder_center=(200.0, 120.0), hip_center=(205.0, 220.0))
        )
        squat_alerts += int(res.event_type == "FALL_DETECTED")
        t_sq += 0.2
    for sy, hy in ((145.0, 235.0), (195.0, 275.0), (245.0, 315.0)):
        res = detector.update(
            PoseObservation(track_id="trk-mech", timestamp=t_sq, shoulder_center=(212.0, sy), hip_center=(202.0, hy))
        )
        squat_alerts += int(res.event_type == "FALL_DETECTED")
        t_sq += 0.2
    for _ in range(20):
        res = detector.update(
            PoseObservation(track_id="trk-mech", timestamp=t_sq, shoulder_center=(214.0, 245.0), hip_center=(202.0, 315.0))
        )
        assert res.factor_horizontal is False and res.fall_detected is False
        squat_alerts += int(res.event_type == "FALL_DETECTED")
        t_sq += 0.2
    assert squat_alerts == 0

    # 2. Real fall + 3.5 s immobility -> FALL_DETECTED within <= 5 s.
    t = 1_765_959_600.0
    for _ in range(4):
        res = detector.update(
            PoseObservation(track_id="trk-fall", timestamp=t, shoulder_center=(200.0, 110.0), hip_center=(200.0, 210.0))
        )
        assert res.fall_detected is False
        t += 0.25

    fall_start = t
    detector.update(
        PoseObservation(track_id="trk-fall", timestamp=t + 0.25, shoulder_center=(170.0, 200.0), hip_center=(205.0, 245.0))
    )
    impact = detector.update(
        PoseObservation(track_id="trk-fall", timestamp=t + 0.50, shoulder_center=(120.0, 275.0), hip_center=(215.0, 288.0))
    )
    assert impact.factor_velocity is True and impact.factor_horizontal is True and impact.fall_detected is False
    t += 0.50

    triggered_at: float | None = None
    triggered_envelope: dict[str, object] | None = None
    emitted = 0
    step = 0
    while t - fall_start <= 4.5:
        t += 0.25
        jitter = 2.0 if (step % 2 == 0) else -2.0
        step += 1
        res = detector.update(
            PoseObservation(
                track_id="trk-fall",
                timestamp=t,
                shoulder_center=(120.0 + jitter, 275.0 - jitter * 0.5),
                hip_center=(215.0 - jitter, 288.0 + jitter * 0.5),
                confidence=0.94,
            )
        )
        if res.event_type == "FALL_DETECTED":
            emitted += 1
            triggered_at = t
            triggered_envelope = res.to_event_envelope(camera_id="cam-stress", crop_path="crops/cam-stress/fall-trk.jpg")

    assert emitted == 1 and triggered_at is not None and triggered_envelope is not None
    elapsed = triggered_at - fall_start
    assert elapsed <= 5.0
    validated = EventEnvelope.model_validate(triggered_envelope)
    assert validated.event_type.value == "FALL_DETECTED"
    assert validated.severity.value == "critical"
    assert validated.payload["track_id"] == "trk-fall"

    # 3. Polygonal danger zone check -> ZONE_INTRUSION inside, 0 outside.
    checker = PolygonZoneChecker([DangerZone(zone_id="zone-hv", polygon=[(100, 100), (220, 100), (220, 220), (100, 220)])])
    assert checker.check_person((20, 20, 60, 90), track_id="trk-safe") == []
    zone_hits = checker.check_person((130, 80, 170, 180), track_id="trk-intruder", confidence=0.91)
    assert len(zone_hits) == 1 and zone_hits[0].zone_id == "zone-hv"
    EventEnvelope.model_validate({
        "event_id": str(uuid4()), "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "source": "safety_cv", "camera_id": "cam-stress", "event_type": "ZONE_INTRUSION",
        "severity": "critical", "status": "new", "confidence": zone_hits[0].confidence,
        "crop_path": None, "payload": zone_hits[0].to_event_payload(),
    })

    # 4. Drowsiness check on sharp, well-lit Profile B frame -> DROWSINESS_ALERT (Profile A guarded).
    sharp_frame = np.full((240, 320, 3), 120, dtype=np.uint8)
    for r in range(0, 240, 8):
        sharp_frame[r : r + 4, ::8] = 200
    drowsy = DrowsinessDetector()
    closed_eye = [(0.0, 10.0), (6.0, 9.0), (14.0, 9.0), (20.0, 10.0), (14.0, 11.0), (6.0, 11.0)]
    res_a = drowsy.process(sharp_frame, FaceObservation(
        track_id="trk-a", timestamp=10.0, face_bbox=(60.0, 40.0, 180.0, 160.0),
        left_eye=closed_eye, right_eye=closed_eye, camera_profile="A",
    ))
    assert res_a.event_type is None and res_a.status == "PROFILE_NOT_SUPPORTED"
    drowsy_env = None
    for step in range(6):
        res_b = drowsy.process(sharp_frame, FaceObservation(
            track_id="trk-b", timestamp=20.0 + step * 0.5, face_bbox=(60.0, 40.0, 180.0, 160.0),
            left_eye=closed_eye, right_eye=closed_eye, camera_profile="B", confidence=0.93,
        ))
        if res_b.event_type == "DROWSINESS_ALERT":
            drowsy_env = res_b.to_event_envelope(camera_id="cam-stress")
    assert drowsy_env is not None
    assert EventEnvelope.model_validate(drowsy_env).event_type.value == "DROWSINESS_ALERT"

    return (
        f"Приседание — 0 ложных тревог, падение — {elapsed:.1f} с, "
        f"зона ZONE_INTRUSION и сонливость DROWSINESS_ALERT (Profile B) подтверждены."
    )


def _visibility(_work: Path) -> str:
    import cv2
    import numpy as np

    from services.safety_cv.detectors.drowsiness import DrowsinessDetector, FaceObservation, evaluate_frame_quality
    from services.safety_cv.detectors.zones_fire_blur import FireSmokeDetector

    dark_frame = np.full((240, 320, 3), 15, dtype=np.uint8)
    backlit_frame = np.full((240, 320, 3), 250, dtype=np.uint8)

    for degraded in (dark_frame, backlit_frame):
        q = evaluate_frame_quality(degraded)
        assert q.ok is False and q.status == "LOW_LIGHT_DEGRADED"

    detector = DrowsinessDetector()
    closed_eye = [(0.0, 10.0), (6.0, 9.0), (14.0, 9.0), (20.0, 10.0), (14.0, 11.0), (6.0, 11.0)]
    drowsy_alerts = 0
    last_res = None

    for frame_idx, frame in enumerate((dark_frame, backlit_frame)):
        track_id = f"trk-vis-{frame_idx}"
        for step in range(10):
            res = detector.process(
                frame,
                FaceObservation(
                    track_id=track_id,
                    timestamp=100.0 + step * 0.3,
                    face_bbox=(80.0, 60.0, 200.0, 180.0),
                    left_eye=closed_eye,
                    right_eye=closed_eye,
                    camera_profile="B",
                    confidence=0.9,
                ),
            )
            assert res.status == "LOW_LIGHT_DEGRADED"
            assert res.event_type == "LOW_LIGHT_DEGRADED"
            assert res.drowsiness_alert is False
            if res.event_type == "DROWSINESS_ALERT":
                drowsy_alerts += 1
            last_res = res

    assert drowsy_alerts == 0 and last_res is not None
    envelope = last_res.to_event_envelope(camera_id="cam-stress")
    assert envelope is not None
    validated = EventEnvelope.model_validate(envelope)
    assert validated.event_type.value == "LOW_LIGHT_DEGRADED"

    # Fire & smoke detector check: clean frame -> None; synthetic fire frame -> FIRE_SMOKE; YOLO both -> FIRE_SMOKE.
    fire_det = FireSmokeDetector()
    clean_frame = np.full((240, 320, 3), 110, dtype=np.uint8)
    assert fire_det.detect(clean_frame) is None
    fire_frame = np.full((240, 320, 3), 40, dtype=np.uint8)
    cv2.rectangle(fire_frame, (100, 80), (190, 170), (20, 100, 250), -1)  # bright orange-red BGR
    hsv_fire = fire_det.detect(fire_frame)
    assert hsv_fire is not None and hsv_fire.fire_class == "fire"
    yolo_both = fire_det.detect(clean_frame, yolo_detections=[
        {"label": "fire", "confidence": 0.88, "bbox": [50, 50, 120, 120]},
        {"label": "smoke", "confidence": 0.81, "bbox": [130, 40, 220, 130]},
    ])
    assert yolo_both is not None and yolo_both.fire_class == "both"
    fire_env = EventEnvelope.model_validate({
        "event_id": str(uuid4()), "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "source": "safety_cv", "camera_id": "cam-stress", "event_type": "FIRE_SMOKE",
        "severity": "critical", "status": "new", "confidence": yolo_both.confidence,
        "crop_path": None, "payload": yolo_both.to_event_payload(),
    })
    assert fire_env.payload["class"] == "both"

    return "Тёмный/засвеченный кадры — LOW_LIGHT_DEGRADED (0 ложных DROWSINESS_ALERT); FireSmokeDetector — FIRE_SMOKE."


def _gateway_settings(work: Path):
    from gateway.config import Account, Role, Settings

    with patch.dict(os.environ, {"GATEWAY_ALLOW_DEFAULT_PASSWORDS": "1"}):
        base = Settings.from_env()
    return replace(base, db_path=work / "incidents.db", crop_root=work / "crops", gauge_cv_ca_file=None,
                   mqtt_host=None, doc_rag_url="http://doc-rag.test", accounts={
                       "operator1": Account(Role.OPERATOR, "stress"),
                       "operator2": Account(Role.OPERATOR, "stress"),
                       "supervisor": Account(Role.SUPERVISOR, "stress"),
                       "supervisor2": Account(Role.SUPERVISOR, "stress"),
                   })


def _login(client: TestClient, username: str) -> dict[str, str]:
    response = client.post("/api/v1/auth/login", json={"username": username, "password": "stress"})
    response.raise_for_status()
    return {"Cookie": f"gv_session={response.cookies['gv_session']}"}


def _ptt_and_tts(work: Path) -> str:
    from gateway.main import create_app
    from infra.go2rtc.ptt_manager import build_go2rtc_backchannel_post_url, build_tts_ffmpeg_command

    path = "/api/v1/webrtc/cam-stress/ptt"
    with TestClient(create_app(_gateway_settings(work)), base_url="https://stress.test") as client:
        lock, unlock = {"action": "lock"}, {"action": "unlock"}
        first, second = _login(client, "supervisor"), _login(client, "supervisor2")
        granted = client.post(path, json=lock, headers=first)
        assert granted.status_code == 200 and granted.json()["remaining_s"] == 30
        assert client.post(path, json=lock, headers=second).status_code == 409
        assert client.post(path, json=unlock, headers=second).status_code == 409
        released = client.post(path, json=unlock, headers=first)
        assert released.status_code == 200 and released.json()["locked"] is False
        assert client.post(path, json=lock, headers=second).status_code == 200
    command = build_tts_ffmpeg_command("cam-stress", "no_helmet")
    assert command[0] == "ffmpeg" and command[-1] == "rtsp://127.0.0.1:8554/cam-stress"
    assert command[command.index("-i") + 1] == "/config/alerts/no_helmet.wav"
    url = httpx.URL(build_go2rtc_backchannel_post_url("cam-stress", "no_helmet"))
    assert url.path == "/api/streams" and url.params["dst"] == "cam-stress"
    assert url.params["src"].startswith("ffmpeg:/config/alerts/no_helmet.wav")
    return "Второй оператор получил HTTP 409. Команда ffmpeg и URL для TTS сформированы."


def _factrag(work: Path) -> str:
    from gateway.main import create_app

    with patch.dict(os.environ, {"LLM_BACKEND": "mock", "RAG_LLM_BACKEND": "mock", "RAG_MODE": "development",
                                 "RAG_ALLOW_FALLBACK": "true", "RAG_DOCUMENT_ROOT": str(work)}):
        from services.doc_rag import api

        base_rag_settings = api.RAGPipeline.from_environment().settings

    reports = [
        {"id": "shift-1", "title": "Смена 1", "text": "В zone-B (cam-02) обнаружено NO_HELMET. Прибор g-07 превысил уставку HH."},
        {"id": "shift-2", "title": "Shift 2", "text": "NO_VEST repeated in zone-B. Gauge g-12 reported GAUGE_STALE and REJECTED_RATE."},
        {"id": "shift-3", "title": "Смена 3", "text": "В zone-B зарегистрирован FIRE_SMOKE. Манометр g-12 повторно выдаёт REJECTED_RATE."},
        {"id": "shift-4", "title": "Shift 4", "text": "Gauge g-07 reported OCCLUDED. The supervisor checked PPE compliance in zone-B."},
    ]
    settings = _gateway_settings(work)
    event = _event("GAUGE_THRESHOLD_BREACH", {
        "instrument_id": "g-07", "value": 9.4, "unit": "МПа", "setpoint": "HH", "setpoint_value": 9.0,
    })

    async def seed() -> None:
        await init_db(settings.db_path)
        await IncidentStore(settings.db_path).create(event)

    asyncio.run(seed())
    rag_settings = base_rag_settings.model_copy(update={
        "mode": "development", "allow_fallback": True, "llm_backend": "mock", "model_device": "cpu",
        "document_root": work / "documents", "generated_reports_dir": work / "generated_reports",
        "qdrant_path": work / "index", "incidents_db_path": settings.db_path,
        "embedding_model_path": work / "no-embedding", "reranker_model_path": work / "no-reranker",
        "nli_model_path": work / "no-nli", "llm_model_path": work / "no-llm",
    })
    with closing(api.RAGPipeline(rag_settings)) as rag:
        assert rag.settings.llm_backend == "mock"
        upstream = httpx.ASGITransport(app=api.create_app(rag))
        gateway = create_app(settings, upstream_transport=upstream)
        with TestClient(gateway, base_url="https://stress.test") as client:
            _login(client, "supervisor")
            response = client.post("/api/v1/rag/summarize-multi", json={"reports": reports, "language": "ru"})
            assert response.status_code == 200, response.text
            summary = response.json()
            assert summary["refused"] is False and "[S1]" in summary["summary"] and "zone-B" in summary["summary"]
            assert {source["document_id"] for source in summary["sources"]} == {report["id"] for report in reports}
            response = client.post("/api/v1/rag/generate-report", json={
                "reports": reports, "event_ids": [event.event_id], "language": "ru",
                "instructions": "Сформировать сводный отчёт смены", "template_type": "shift_supervisor_report",
            })
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["refused"] is False and len(payload["sources"]) == 5
            report = client.get(payload["download_url"])
            assert report.status_code == 200 and report.headers["content-type"] == DOCX
            assert ".docx" in report.headers["content-disposition"]

    with ZipFile(io.BytesIO(report.content)) as docx:
        assert docx.testzip() is None and "[Content_Types].xml" in docx.namelist()
        xml = ElementTree.fromstring(docx.read("word/document.xml"))
    text = "\n".join(xml.itertext())
    assert event.event_id in text and "СМЕННЫЙ РАПОРТ НАЧАЛЬНИКА СМЕНЫ" in text
    assert "{{" not in text and "[S1]" in text
    assert all(source["source_id"] in text for source in payload["sources"])

    # Verify RAG_NLI_ANCHOR_GUARD catches substituted/hallucinated numeric anchors in mock mode.
    from services.doc_rag.map_reduce import check_anchors, mark_violations

    units = [{"source_id": "S1", "text": "Прибор g-07 зафиксировал 9.4 МПа при уставке 9.0 МПа."}]
    ok_guard = check_anchors("Прибор g-07 зафиксировал 9.4 МПа [S1].", units, enabled=True)
    assert ok_guard["anchor_guard_passed"] is True and ok_guard["anchor_violations"] == []
    bad_guard = check_anchors("Прибор g-07 зафиксировал 19.7 МПа [S1].", units, enabled=True)
    assert bad_guard["anchor_guard_passed"] is False
    assert any("19.7" in v for v in bad_guard["anchor_violations"])
    marked = mark_violations("Прибор g-07 зафиксировал 19.7 МПа [S1].", bad_guard)
    assert "Требуют сверки с источниками" in marked

    return "4 отчёта RU/EN, DOCX (5 источников + ID инцидента) и RAG_NLI_ANCHOR_GUARD проверены."


CASES = [
    ("1", "КИПиА — выравнивание", _alignment),
    ("2", "КИПиА — физическая фильтрация", _postprocess),
    ("3", "КИПиА — свежесть и SQLite", _stale_and_sqlite),
    ("4", "ТБ — каска и жилет", _ppe),
    ("5", "ТБ — падение, зоны и сонливость", _tracking),
    ("6", "ТБ — дым, огонь и низкая освещённость", _visibility),
    ("7", "WebRTC — PTT и TTS", _ptt_and_tts),
    ("8", "FactRAG — сводка и DOCX", _factrag),
]


@pytest.fixture(scope="module")
def results(request):
    rows = []
    yield rows
    terminal = request.config.pluginmanager.get_plugin("terminalreporter")
    write = terminal.write_line if terminal is not None else print
    write("\n| № | Стресс-тест | Результат | Проверено |")
    write("| --- | --- | --- | --- |")
    for number, name, status, detail in rows:
        safe_detail = " ".join(detail.splitlines()).replace("|", "\\|")
        write(f"| {number} | {name} | {status} | {safe_detail} |")


@pytest.mark.parametrize(("number", "name", "check"), CASES, ids=[case[0] for case in CASES])
def test_section_8(number, name, check, results):
    with TemporaryDirectory(prefix=".stress-", dir=SCRIPTS, ignore_cleanup_errors=True) as temp:
        try:
            detail = check(Path(temp))
        except pytest.skip.Exception as exc:
            results.append((number, name, "SKIPPED", f"{exc}. EventEnvelope проверен."))
            raise
        except Exception as exc:
            results.append((number, name, "FAILED", str(exc) or type(exc).__name__))
            raise
        else:
            results.append((number, name, "PASSED", detail))


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q", "-p", "no:cacheprovider", *sys.argv[1:]]))
