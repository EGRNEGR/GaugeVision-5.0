"""FastAPI microservice entrypoint for services/safety_cv (port 8002)."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import hmac
import io
import os
from pathlib import Path
from typing import Any, Literal

import cv2
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
import httpx
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field

from .connector import EventConnector, GatewayTransport, MQTTTransport
from .core.models import CameraProfile
from .detectors import CheckpointGateEvaluator
from .pipeline import SafetyPipeline, SafetyPipelineConfig


class ZoneInput(BaseModel):
    zone_id: str = Field(min_length=1)
    polygon: list[list[float]] = Field(min_length=3)
    name: str = ""
    severity: Literal["info", "warning", "critical"] = "critical"
    normalized: bool = False


class AnalyzeFrameRequest(BaseModel):
    camera_id: str = Field(default="cam-01", pattern=r"^[A-Za-z0-9_-]+$")
    image_base64: str | None = None
    timestamp_s: float | None = None
    profile: Literal["A", "B", "PROFILE_A_OVERVIEW", "PROFILE_B_CLOSEUP"] = "A"
    zones: list[ZoneInput] | None = None
    face_bboxes: list[list[float]] | None = None
    yolo_fire_detections: list[dict[str, Any]] | None = None
    run_ppe_detector: bool = True
    run_fire_detector: bool = True


class CheckpointRequest(BaseModel):
    ppe_status: dict[str, bool] = Field(default_factory=dict)
    ok_gesture: bool = False
    required_ppe: list[str] | None = None
    require_ok_gesture: bool | None = None


_DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_IMAGE_DIM = 4096
_MAX_IMAGE_PIXELS = 4096 * 4096  # 16 MP


def _verify_bearer_token(request: Request) -> None:
    expected = os.getenv("SAFETY_CV_API_TOKEN", "").strip()
    if not expected:
        return
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    provided = auth_header[7:].strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="Invalid Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _decode_image_b64(image_base64: str | None) -> np.ndarray:
    if not image_base64:
        return np.full((240, 320, 3), 128, dtype=np.uint8)
    raw = image_base64.strip()
    if "," in raw and raw.startswith("data:"):
        raw = raw.split(",", 1)[1]

    max_bytes_raw = os.getenv("SAFETY_CV_MAX_IMAGE_BYTES", str(_DEFAULT_MAX_IMAGE_BYTES)).strip()
    try:
        max_bytes = max(1024, int(max_bytes_raw))
    except ValueError:
        max_bytes = _DEFAULT_MAX_IMAGE_BYTES

    max_b64_len = ((max_bytes + 2) // 3) * 4 + 4
    if len(raw) > max_b64_len:
        raise HTTPException(status_code=413, detail="Encoded image exceeds maximum allowed size")

    try:
        img_bytes = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 image: {exc}") from exc

    if len(img_bytes) > max_bytes:
        raise HTTPException(status_code=413, detail="Decoded image exceeds maximum allowed size")

    try:
        with Image.open(io.BytesIO(img_bytes)) as img:
            width, height = img.size
    except Image.DecompressionBombError as exc:
        raise HTTPException(status_code=413, detail="Image exceeds decompression bomb limit") from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image header: {exc}") from exc

    if width <= 0 or height <= 0:
        raise HTTPException(status_code=400, detail="Invalid image dimensions")
    if width > _MAX_IMAGE_DIM or height > _MAX_IMAGE_DIM or (width * height) > _MAX_IMAGE_PIXELS:
        raise HTTPException(
            status_code=413,
            detail=f"Image dimensions {width}x{height} exceed limit ({_MAX_IMAGE_DIM}x{_MAX_IMAGE_DIM}, 16 MP)",
        )

    arr = np.frombuffer(img_bytes, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None or frame.size == 0:
        raise HTTPException(status_code=400, detail="Failed to decode image bytes")
    return frame


def _build_default_connector(config: SafetyPipelineConfig) -> tuple[EventConnector | None, httpx.AsyncClient | None]:
    gateway_url = os.getenv("GATEWAY_URL", "").strip()
    mqtt_host = os.getenv("MQTT_HOST", "").strip()
    if not gateway_url and not mqtt_host:
        return None, None

    outbox_path = Path(os.getenv("SAFETY_CV_OUTBOX_DB", str(config.crop_root / "outbox.sqlite3")))
    client: httpx.AsyncClient | None = None
    gateway_transport: GatewayTransport | None = None
    if gateway_url:
        client = httpx.AsyncClient(base_url=gateway_url, timeout=5.0)
        username = os.getenv("GATEWAY_SUPERVISOR_USERNAME", "").strip()
        password = os.getenv("GATEWAY_SUPERVISOR_PASSWORD", "").strip()
        credentials = (username, password) if (username and password) else None
        gateway_transport = GatewayTransport(client, credentials=credentials)

    mqtt_transport: MQTTTransport | None = None
    if mqtt_host:
        mqtt_port_raw = os.getenv("MQTT_PORT", "1883").strip()
        try:
            mqtt_port = int(mqtt_port_raw)
        except ValueError:
            mqtt_port = 1883
        mqtt_transport = MQTTTransport(mqtt_host, port=mqtt_port)

    connector = EventConnector(outbox_path, gateway_transport, mqtt=mqtt_transport)
    return connector, client


def create_app(pipeline: SafetyPipeline | None = None) -> FastAPI:
    """Create the safety_cv FastAPI application."""
    managed_client: httpx.AsyncClient | None = None
    if pipeline is None:
        cfg = SafetyPipelineConfig.from_env()
        connector, managed_client = _build_default_connector(cfg)
        active_pipeline = SafetyPipeline(cfg, connector=connector)
    else:
        active_pipeline = pipeline

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        app_instance.state.pipeline = active_pipeline
        stop_event = asyncio.Event()
        drain_task: asyncio.Task[None] | None = None
        if active_pipeline.connector is not None:
            retry_raw = os.getenv("SAFETY_CV_OUTBOX_RETRY_INTERVAL", "5.0").strip()
            try:
                retry_interval = max(0.1, float(retry_raw))
            except ValueError:
                retry_interval = 5.0
            drain_task = asyncio.create_task(
                active_pipeline.connector.run(stop_event, retry_interval=retry_interval)
            )
        try:
            yield
        finally:
            stop_event.set()
            if drain_task is not None:
                try:
                    await drain_task
                except asyncio.CancelledError:
                    pass
            if managed_client is not None:
                await managed_client.aclose()

    application = FastAPI(
        title="GaugeVision 5.0 safety_cv",
        version="5.0.0",
        lifespan=lifespan,
    )
    application.state.pipeline = active_pipeline

    @application.get("/health")
    def health() -> dict[str, Any]:
        return active_pipeline.health_status()

    @application.get("/metrics", response_class=PlainTextResponse)
    def metrics() -> PlainTextResponse:
        return PlainTextResponse(
            content=active_pipeline.render_prometheus_metrics(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @application.get("/api/v1/safety/cameras", dependencies=[Depends(_verify_bearer_token)])
    def get_cameras() -> list[dict[str, Any]]:
        return active_pipeline.list_cameras()

    @application.get("/api/v1/safety/events", dependencies=[Depends(_verify_bearer_token)])
    def get_events(
        camera_id: str | None = None,
        event_type: str | None = None,
        severity: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return active_pipeline.list_events(
            camera_id=camera_id,
            event_type=event_type,
            severity=severity,
            status=status,
            limit=limit,
        )

    @application.post("/api/v1/safety/analyze-frame", dependencies=[Depends(_verify_bearer_token)])
    async def analyze_frame(body: AnalyzeFrameRequest) -> dict[str, Any]:
        frame = await asyncio.to_thread(_decode_image_b64, body.image_base64)
        profile = (
            CameraProfile.PROFILE_B_CLOSEUP
            if body.profile in {"B", "PROFILE_B_CLOSEUP"}
            else CameraProfile.PROFILE_A_OVERVIEW
        )
        zones_payload = (
            [z.model_dump() for z in body.zones] if body.zones is not None else None
        )
        result = await active_pipeline.analyze_frame(
            frame,
            camera_id=body.camera_id,
            timestamp_s=body.timestamp_s,
            profile=profile,
            zones=zones_payload,
            face_bboxes=body.face_bboxes,
            yolo_fire_detections=body.yolo_fire_detections,
            run_ppe_detector=body.run_ppe_detector,
            run_fire_detector=body.run_fire_detector,
        )
        return {
            "camera_id": result.camera_id,
            "detector_mode": result.detector_mode,
            "inference_ms": result.inference_ms,
            "frame_quality": {
                "ok": result.frame_quality.ok,
                "status": result.frame_quality.status,
                "reason": result.frame_quality.reason,
                "brightness": round(result.frame_quality.brightness, 2),
                "sharpness": round(result.frame_quality.sharpness, 2),
            },
            "events": [ev.model_dump(mode="json") for ev in result.events],
            "crop_paths": result.crop_paths,
            "vlm_verifications": result.vlm_verifications,
            "published_count": result.published_count,
        }

    @application.post("/api/v1/safety/checkpoint", dependencies=[Depends(_verify_bearer_token)])
    def checkpoint(body: CheckpointRequest) -> dict[str, Any]:
        if body.required_ppe is not None or body.require_ok_gesture is not None:
            gate = CheckpointGateEvaluator(
                required_ppe=body.required_ppe or active_pipeline.checkpoint_gate.required_ppe,
                require_ok_gesture=(
                    body.require_ok_gesture
                    if body.require_ok_gesture is not None
                    else active_pipeline.checkpoint_gate.require_ok_gesture
                ),
            )
            decision = gate.evaluate(body.ppe_status, ok_gesture=body.ok_gesture)
        else:
            decision = active_pipeline.evaluate_checkpoint(
                body.ppe_status, ok_gesture=body.ok_gesture
            )
        return {
            "decision": decision.decision,
            "granted": decision.granted,
            "missing_ppe": decision.missing_ppe,
            "present_ppe": decision.present_ppe,
            "ok_gesture": decision.ok_gesture,
            "reasons": decision.reasons,
        }

    return application


app = create_app()
