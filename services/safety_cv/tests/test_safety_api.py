"""Integration and API tests for services/safety_cv/api.py and pipeline.py."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
import sys

import cv2
from fastapi.testclient import TestClient
import httpx
import numpy as np
from PIL import Image

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.safety_cv.api import create_app
from services.safety_cv.connector import EventConnector, GatewayTransport
from services.safety_cv.core.models import MockDetector, YoloDetector
from services.safety_cv.pipeline import (
    SafetyPipeline,
    SafetyPipelineConfig,
    load_weights_manifest,
)
from shared.schemas import EventEnvelope


def _encode_b64_jpeg(frame: np.ndarray) -> str:
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    assert ok
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _make_sharp_lit_frame_with_face(
    width: int = 320,
    height: int = 240,
    face_box: tuple[int, int, int, int] = (120, 24, 200, 96),
) -> np.ndarray:
    """Create a well-lit textured BGR frame with a high-frequency checkerboard face ROI."""
    y_idx, x_idx = np.indices((height, width))
    bg_checker = (((x_idx // 16) + (y_idx // 16)) % 2).astype(np.uint8)
    base = np.where(bg_checker == 0, 95, 165).astype(np.uint8)
    frame = np.stack([base, base, base], axis=-1)

    x1, y1, x2, y2 = face_box
    fy, fx = np.indices((y2 - y1, x2 - x1))
    face_checker = (((fx // 4) + (fy // 4)) % 2).astype(np.uint8)
    face_gray = np.where(face_checker == 0, 20, 240).astype(np.uint8)
    frame[y1:y2, x1:x2] = np.stack([face_gray, face_gray, face_gray], axis=-1)
    return frame


def test_weights_manifest_and_cpu_yolo_load(tmp_path: Path) -> None:
    weights_dir = Path(__file__).resolve().parents[1] / "weights"
    gitignore = (weights_dir / ".gitignore").read_text(encoding="utf-8")
    assert "*.pt" in gitignore
    assert "!weights_manifest.json" in gitignore

    manifest_entries = load_weights_manifest(weights_dir / "weights_manifest.json")
    by_name = {item["name"]: item for item in manifest_entries}
    assert "yolo11n.pt" in by_name
    assert "yolo11n-pose.pt" in by_name
    assert by_name["yolo11n.pt"]["exists"] is True
    assert by_name["yolo11n-pose.pt"]["exists"] is True
    assert by_name["yolo11n.pt"]["size_mb"] >= 4.0
    assert by_name["yolo11n-pose.pt"]["size_mb"] >= 4.0

    # Verify YoloDetector loads and runs on CPU without touching GPU
    detector = YoloDetector(by_name["yolo11n.pt"]["path"], device="cpu")
    frame = _make_sharp_lit_frame_with_face()
    res = detector.detect(frame, camera_id="cam-01", timestamp_s=1.0)
    assert res.available is True
    assert res.camera_id == "cam-01"


def test_health_metrics_and_cameras_routes(tmp_path: Path) -> None:
    cfg = SafetyPipelineConfig(detector_mode="auto", device="cpu", crop_root=tmp_path)
    pipeline = SafetyPipeline(cfg)
    app = create_app(pipeline)

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        h_data = health.json()
        assert h_data["status"] == "ok"
        assert h_data["service"] == "safety_cv"
        assert h_data["detector_mode"] in {"yolo", "mock"}
        assert h_data["device"] == "cpu"
        assert len(h_data["weights"]) >= 2

        cameras = client.get("/api/v1/safety/cameras")
        assert cameras.status_code == 200
        cams_data = cameras.json()
        assert len(cams_data) >= 1
        assert {"camera_id", "online", "fps", "inference_ms"} <= set(cams_data[0].keys())

        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        m_text = metrics.text
        assert "safety_cv_fps" in m_text
        assert "safety_cv_events_total" in m_text
        assert "safety_cv_degraded_cameras" in m_text


def test_analyze_frame_zone_blur_connector_low_light_and_fire(tmp_path: Path) -> None:
    delivered: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/incidents":
            delivered.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"status": "created"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        base_url="https://gateway.local",
        transport=httpx.MockTransport(handler),
    )
    connector = EventConnector(
        tmp_path / "outbox.sqlite3",
        GatewayTransport(mock_http),
    )

    cfg = SafetyPipelineConfig(
        detector_mode="mock",
        device="cpu",
        crop_root=tmp_path,
        save_crops=True,
    )
    pipeline = SafetyPipeline(
        cfg,
        detector=MockDetector(helmet=True, vest=True, track_id="trk-zone"),
        connector=connector,
    )
    app = create_app(pipeline)

    face_box = (120, 24, 200, 96)
    lit_frame = _make_sharp_lit_frame_with_face(face_box=face_box)
    orig_roi_var = float(
        cv2.Laplacian(
            cv2.cvtColor(lit_frame[face_box[1] : face_box[3], face_box[0] : face_box[2]], cv2.COLOR_BGR2GRAY),
            cv2.CV_64F,
        ).var()
    )

    with TestClient(app) as client:
        # 1) Sharp frame with person standing inside danger zone -> ZONE_INTRUSION + blurred crop + gateway delivery
        resp_zone = client.post(
            "/api/v1/safety/analyze-frame",
            json={
                "camera_id": "cam-02",
                "image_base64": _encode_b64_jpeg(lit_frame),
                "timestamp_s": 100.0,
                "face_bboxes": [list(face_box)],
                "zones": [
                    {
                        "zone_id": "zone-press-1",
                        "polygon": [[60, 100], [260, 100], [260, 235], [60, 235]],
                        "severity": "critical",
                    }
                ],
                "run_fire_detector": False,
            },
        )
        assert resp_zone.status_code == 200
        z_data = resp_zone.json()
        assert z_data["frame_quality"]["ok"] is True
        assert len(z_data["events"]) == 1
        zone_ev = z_data["events"][0]
        assert zone_ev["event_type"] == "ZONE_INTRUSION"
        assert zone_ev["payload"]["zone_id"] == "zone-press-1"
        assert EventEnvelope.model_validate(zone_ev)
        assert z_data["published_count"] == 1
        assert len(delivered) == 1

        # Verify saved crop exists and face ROI was anonymized (sharpness dropped sharply)
        crop_rel = zone_ev["crop_path"]
        assert crop_rel is not None
        saved_crop_path = tmp_path / crop_rel
        assert saved_crop_path.is_file()
        saved_img = cv2.imread(str(saved_crop_path))
        assert saved_img is not None
        blurred_roi_var = float(
            cv2.Laplacian(
                cv2.cvtColor(saved_img[face_box[1] : face_box[3], face_box[0] : face_box[2]], cv2.COLOR_BGR2GRAY),
                cv2.CV_64F,
            ).var()
        )
        assert blurred_roi_var < orig_roi_var * 0.2

        # 2) Flame frame -> FIRE_SMOKE (class=fire)
        # Use a textured background with v <= 90 so quality gate passes without triggering smoke heuristic.
        fy_idx, fx_idx = np.indices((240, 320))
        f_chk = (((fx_idx // 12) + (fy_idx // 12)) % 2).astype(np.uint8)
        flame_frame = np.where(f_chk[..., None] == 0, 50, 88).astype(np.uint8)
        flame_frame = np.repeat(flame_frame, 3, axis=2)
        cv2.rectangle(flame_frame, (20, 120), (95, 205), (15, 110, 250), thickness=-1)
        resp_fire = client.post(
            "/api/v1/safety/analyze-frame",
            json={
                "camera_id": "cam-02",
                "image_base64": _encode_b64_jpeg(flame_frame),
                "timestamp_s": 101.0,
                "zones": [],
                "run_ppe_detector": False,
                "run_fire_detector": True,
            },
        )
        assert resp_fire.status_code == 200
        fire_events = [e for e in resp_fire.json()["events"] if e["event_type"] == "FIRE_SMOKE"]
        assert len(fire_events) == 1
        assert fire_events[0]["payload"]["class"] == "fire"
        assert EventEnvelope.model_validate(fire_events[0])

        # 3) Dark frame -> LOW_LIGHT_DEGRADED and degraded camera metric = 1
        dark_frame = np.full((240, 320, 3), 10, dtype=np.uint8)
        resp_dark = client.post(
            "/api/v1/safety/analyze-frame",
            json={
                "camera_id": "cam-02",
                "image_base64": _encode_b64_jpeg(dark_frame),
                "timestamp_s": 102.0,
            },
        )
        assert resp_dark.status_code == 200
        d_data = resp_dark.json()
        assert d_data["frame_quality"]["ok"] is False
        assert [e["event_type"] for e in d_data["events"]] == ["LOW_LIGHT_DEGRADED"]

        # 4) GET /api/v1/safety/events and GET /metrics reflect recorded events & degraded camera
        events_resp = client.get("/api/v1/safety/events", params={"camera_id": "cam-02"})
        assert events_resp.status_code == 200
        all_types = [e["event_type"] for e in events_resp.json()]
        assert "ZONE_INTRUSION" in all_types
        assert "FIRE_SMOKE" in all_types
        assert "LOW_LIGHT_DEGRADED" in all_types

        metrics_text = client.get("/metrics").text
        assert "safety_cv_degraded_cameras 1" in metrics_text


def test_checkpoint_kpp_route(tmp_path: Path) -> None:
    pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path)
    )
    app = create_app(pipeline)

    with TestClient(app) as client:
        granted = client.post(
            "/api/v1/safety/checkpoint",
            json={
                "ppe_status": {"helmet": True, "vest": True, "mask": True},
                "ok_gesture": True,
            },
        )
        assert granted.status_code == 200
        assert granted.json()["decision"] == "GRANTED"
        assert granted.json()["granted"] is True

        denied = client.post(
            "/api/v1/safety/checkpoint",
            json={
                "ppe_status": {"helmet": False, "vest": True, "mask": True},
                "ok_gesture": True,
            },
        )
        assert denied.status_code == 200
        assert denied.json()["decision"] == "DENIED"
        assert denied.json()["granted"] is False
        assert denied.json()["missing_ppe"] == ["helmet"]


def test_vlm_receives_pre_anonymized_frame(tmp_path: Path) -> None:
    from services.safety_cv.detectors import AlertCandidate, VLMVerificationResult, VLMVerifier

    captured_frames: list[np.ndarray] = []

    class CapturingVLM(VLMVerifier):
        async def verify(self, candidate: AlertCandidate) -> VLMVerificationResult:
            if candidate.frame is not None:
                captured_frames.append(candidate.frame.copy())
            return VLMVerificationResult(
                confirmed=True,
                decision="CONFIRMED",
                vlm_called=True,
                original_confidence=candidate.confidence,
                verified_confidence=candidate.confidence,
                reason="captured",
                backend="mock",
                latency_ms=0.1,
            )

    face_box = (120, 24, 200, 96)
    lit_frame = _make_sharp_lit_frame_with_face(face_box=face_box)
    orig_roi_var = float(
        cv2.Laplacian(
            cv2.cvtColor(lit_frame[face_box[1] : face_box[3], face_box[0] : face_box[2]], cv2.COLOR_BGR2GRAY),
            cv2.CV_64F,
        ).var()
    )

    pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path),
        detector=MockDetector(helmet=False, vest=True, track_id="trk-vlm"),
        vlm_verifier=CapturingVLM(),
    )

    async def _run() -> None:
        # Run enough frames for EventConsolidatorV3 (window=5) to emit NO_HELMET
        for i in range(6):
            await pipeline.analyze_frame(
                lit_frame,
                camera_id="cam-vlm",
                timestamp_s=10.0 + i * 0.5,
                face_bboxes=[face_box],
                run_fire_detector=False,
            )

    asyncio.run(_run())
    assert len(captured_frames) >= 1
    vlm_frame = captured_frames[0]
    vlm_roi_var = float(
        cv2.Laplacian(
            cv2.cvtColor(vlm_frame[face_box[1] : face_box[3], face_box[0] : face_box[2]], cv2.COLOR_BGR2GRAY),
            cv2.CV_64F,
        ).var()
    )
    assert vlm_roi_var < orig_roi_var * 0.2


def test_fail_closed_anonymization_empty_face_boxes_and_horizontal_fall(tmp_path: Path) -> None:
    from services.safety_cv.detectors import FallDetector, FallDetectorConfig, PoseObservation

    pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path, save_crops=True),
        detector=MockDetector(helmet=True, vest=True, track_id="trk-fc"),
    )

    # 1) Direct _save_anonymized_crop with empty face_boxes must still blur (fail-closed)
    lit_frame = _make_sharp_lit_frame_with_face(face_box=(120, 24, 200, 96))
    orig_var = float(cv2.Laplacian(cv2.cvtColor(lit_frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    rel = pipeline._save_anonymized_crop(lit_frame, "cam-fc", "evt-direct", [])
    assert rel is not None
    saved = cv2.imread(str(tmp_path / rel))
    assert saved is not None
    saved_var = float(cv2.Laplacian(cv2.cvtColor(saved, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    assert saved_var < orig_var * 0.2

    # 2) Horizontal bbox blur covers both ends for FALL_DETECTED
    fall_pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path, save_crops=True),
        detector=MockDetector(helmet=True, vest=True, track_id="trk-fall"),
        fall_detector=FallDetector(
            FallDetectorConfig(velocity_threshold_px_per_s=50.0, immobility_threshold_s=0.5)
        ),
    )
    horiz_frame = _make_sharp_lit_frame_with_face(face_box=(20, 120, 70, 180))
    # Add another high-frequency patch on the right end of the horizontal bbox
    fy, fx = np.indices((60, 50))
    chk = (((fx // 4) + (fy // 4)) % 2).astype(np.uint8)
    patch = np.where(chk == 0, 20, 240).astype(np.uint8)
    horiz_frame[120:180, 230:280] = np.stack([patch, patch, patch], axis=-1)

    left_orig = float(cv2.Laplacian(cv2.cvtColor(horiz_frame[120:180, 20:70], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    right_orig = float(cv2.Laplacian(cv2.cvtColor(horiz_frame[120:180, 230:280], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())

    async def _run_fall() -> list[str]:
        # Frame 0: upright
        await fall_pipeline.analyze_frame(
            horiz_frame,
            camera_id="cam-fall",
            timestamp_s=1.0,
            pose_observations=[PoseObservation(track_id="p1", timestamp=1.0, bbox=(20, 20, 80, 180))],
            run_ppe_detector=False,
            run_fire_detector=False,
        )
        # Frame 1: rapid drop + horizontal
        await fall_pipeline.analyze_frame(
            horiz_frame,
            camera_id="cam-fall",
            timestamp_s=1.5,
            pose_observations=[PoseObservation(track_id="p1", timestamp=1.5, bbox=(20, 120, 280, 180))],
            run_ppe_detector=False,
            run_fire_detector=False,
        )
        # Frame 2: immobile >= 0.5s -> FALL_DETECTED
        res = await fall_pipeline.analyze_frame(
            horiz_frame,
            camera_id="cam-fall",
            timestamp_s=2.2,
            pose_observations=[PoseObservation(track_id="p1", timestamp=2.2, bbox=(20, 120, 280, 180))],
            run_ppe_detector=False,
            run_fire_detector=False,
        )
        return res.crop_paths

    crop_paths = asyncio.run(_run_fall())
    assert len(crop_paths) == 1
    fall_img = cv2.imread(str(tmp_path / crop_paths[0]))
    assert fall_img is not None
    left_after = float(cv2.Laplacian(cv2.cvtColor(fall_img[120:180, 20:70], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    right_after = float(cv2.Laplacian(cv2.cvtColor(fall_img[120:180, 230:280], cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    assert left_after < left_orig * 0.2
    assert right_after < right_orig * 0.2


def test_bearer_token_auth_and_oversized_image_413(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SAFETY_CV_API_TOKEN", "secret-token-123")
    pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path)
    )
    app = create_app(pipeline)

    with TestClient(app) as client:
        # /health and /metrics remain open
        assert client.get("/health").status_code == 200
        assert client.get("/metrics").status_code == 200

        # /api/v1/safety/* requires Bearer token
        assert client.get("/api/v1/safety/cameras").status_code == 401
        assert client.get("/api/v1/safety/events").status_code == 401
        assert client.post("/api/v1/safety/checkpoint", json={"ppe_status": {}}).status_code == 401
        assert client.post("/api/v1/safety/analyze-frame", json={"camera_id": "cam-01"}).status_code == 401

        # Wrong token -> 401
        assert (
            client.get(
                "/api/v1/safety/cameras",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )

        # Valid token -> 200
        headers = {"Authorization": "Bearer secret-token-123"}
        assert client.get("/api/v1/safety/cameras", headers=headers).status_code == 200

        # Oversized base64 (> SAFETY_CV_MAX_IMAGE_BYTES) -> 413
        monkeypatch.setenv("SAFETY_CV_MAX_IMAGE_BYTES", "2048")
        big_payload = base64.b64encode(b"x" * 3000).decode("ascii")
        resp_big = client.post(
            "/api/v1/safety/analyze-frame",
            headers=headers,
            json={"camera_id": "cam-01", "image_base64": big_payload},
        )
        assert resp_big.status_code == 413

        # Decompression-bomb / oversized image dimensions (> 4096x4096) -> 413
        monkeypatch.setenv("SAFETY_CV_MAX_IMAGE_BYTES", str(10 * 1024 * 1024))
        huge_img = Image.new("RGB", (5000, 5000), color=(128, 128, 128))
        buf = io.BytesIO()
        huge_img.save(buf, format="PNG")
        huge_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        resp_bomb = client.post(
            "/api/v1/safety/analyze-frame",
            headers=headers,
            json={"camera_id": "cam-01", "image_base64": huge_b64},
        )
        assert resp_bomb.status_code == 413


def test_crop_quota_ring_rotation(tmp_path: Path) -> None:
    pipeline = SafetyPipeline(
        SafetyPipelineConfig(
            detector_mode="mock",
            device="cpu",
            crop_root=tmp_path,
            max_stored_crops=3,
            save_crops=True,
        )
    )
    frame = _make_sharp_lit_frame_with_face()
    for i in range(6):
        pipeline._save_anonymized_crop(frame, "cam-quota", f"evt-{i:03d}", [(120, 24, 200, 96)])

    crops = list((tmp_path / "crops" / "cam-quota").glob("*.jpg"))
    assert len(crops) == 3


def test_lifespan_starts_and_stops_connector_drain_loop(tmp_path: Path) -> None:
    delivered: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/incidents":
            delivered.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"status": "created"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        base_url="https://gateway.local",
        transport=httpx.MockTransport(handler),
    )
    connector = EventConnector(tmp_path / "outbox.sqlite3", GatewayTransport(mock_http))

    # Track calls to connector.run
    run_started = False
    run_stopped = False
    orig_run = connector.run

    async def tracked_run(stop: asyncio.Event, *, retry_interval: float = 5.0) -> None:
        nonlocal run_started, run_stopped
        run_started = True
        await orig_run(stop, retry_interval=0.05)
        run_stopped = True

    connector.run = tracked_run  # type: ignore[method-assign]

    pipeline = SafetyPipeline(
        SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=tmp_path),
        connector=connector,
    )
    app = create_app(pipeline)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert run_started is True
    assert run_stopped is True
