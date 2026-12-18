"""
GaugeVision 5.0 (T-22) — Приёмник снимков ESP32-CAM (`POST /api/v1/edge/esp32/frame`).

Принимает JPEG/PNG-кадры (multipart/form-data без зависимости от python-multipart
или raw image/jpeg), проверяет опциональный X-Device-Token, декодирует через OpenCV
и прогоняет через существующий GaugePipeline.
"""
from __future__ import annotations

import email.parser
import email.policy
import hmac
import os
import re
from datetime import datetime, timezone
from typing import Any

import cv2
import numpy as np

from . import auth
from .reduced_ui import classify_diagnostic_status
from .streamer import decode_frame_bytes

MAX_EDGE_FRAME_BYTES: int = 10 * 1024 * 1024
_GAUGE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

DEFAULT_ESP32_CALIBRATION: dict[str, Any] = {
    "v_min": 0.0,
    "theta_min": 135.0,
    "v_max": 10.0,
    "theta_max": 45.0,
    "direction": "cw",
}

DEFAULT_ESP32_THRESHOLDS: dict[str, Any] = {
    "ll_alert": 0.5,
    "l_warn": 1.0,
    "h_warn": 7.5,
    "hh_alert": 9.0,
    "lower_enabled": True,
}


def utcnow_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_gauge_id(raw: str | None) -> str:
    value = (raw or "").strip() or "esp32-default"
    if not _GAUGE_ID_RE.fullmatch(value):
        raise ValueError(f"Некорректный gauge_id: {raw!r}")
    return value


def verify_device_token(
    provided: str | None,
    expected: str | None = None,
    *,
    auth_required: bool | None = None,
) -> bool:
    exp = (
        os.environ.get("GAUGEVISION_ESP32_DEVICE_TOKEN", "").strip()
        if expected is None
        else expected.strip()
    )
    req_auth = auth.is_auth_required() if auth_required is None else bool(auth_required)
    if not exp:
        # Fail-closed при включённой аутентификации: без заданного токена устройства доступ запрещён
        return not req_auth
    if not provided:
        return False
    return hmac.compare_digest(provided.strip().encode("utf-8"), exp.encode("utf-8"))


def parse_multipart_or_raw_image(
    body: bytes,
    content_type: str,
    *,
    max_bytes: int = MAX_EDGE_FRAME_BYTES,
) -> tuple[bytes | None, dict[str, str]]:
    """Извлекает байты изображения и поля формы из multipart/form-data или raw image/*."""
    if not body:
        return None, {}
    if len(body) > max_bytes:
        raise ValueError(f"Размер кадра превышает лимит {max_bytes} байт")

    ct = (content_type or "").strip()
    ct_lower = ct.lower()
    fields: dict[str, str] = {}

    if ct_lower.startswith("multipart/form-data"):
        raw_mime = f"Content-Type: {ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace") + body
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(raw_mime)
        image_bytes: bytes | None = None
        if msg.is_multipart():
            for part in msg.iter_parts():
                name = (part.get_param("name", header="content-disposition") or "").strip()
                filename = part.get_filename()
                part_ct = (part.get_content_type() or "").lower()
                payload = part.get_payload(decode=True) or b""
                if filename or part_ct.startswith("image/") or name in {"file", "image", "frame"}:
                    if payload and image_bytes is None:
                        image_bytes = payload
                elif name:
                    fields[name] = payload.decode("utf-8", "replace").strip()
        return image_bytes, fields

    is_image_ct = (
        ct_lower.startswith("image/")
        or ct_lower == "application/octet-stream"
        or ct_lower == ""
    )
    has_image_magic = body.startswith(b"\xff\xd8") or body.startswith(b"\x89PNG\r\n\x1a\n")
    if is_image_ct or has_image_magic:
        return body, fields

    return None, fields


def decode_jpeg_bytes(image_bytes: bytes) -> np.ndarray | None:
    """Декодирует JPEG/PNG/WebP с проверкой заголовка и защитой от decompression bomb."""
    if not image_bytes:
        return None
    return decode_frame_bytes(image_bytes)


def process_esp32_frame(
    frame: np.ndarray,
    *,
    gauge_id: str,
    pipeline: Any,
    calibration: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
    unit: str = "bar",
    device_authenticated: bool = True,
) -> dict[str, Any]:
    """Прогоняет кадр ESP32-CAM через GaugePipeline и формирует JSON-ответ."""
    calib = calibration or dict(DEFAULT_ESP32_CALIBRATION)
    thresh = thresholds or dict(DEFAULT_ESP32_THRESHOLDS)
    reading = pipeline.process(frame, calib, thresh, unit, with_overlay=False)
    ts = utcnow_rfc3339()

    val = reading.ema_value if reading.ema_value is not None else reading.value
    snapshot = {
        "ts": ts,
        "value": round(float(val), 4) if val is not None else None,
        "raw_value": round(float(reading.value), 4) if reading.value is not None else None,
        "unit": unit,
        "valid": bool(reading.valid),
        "level": reading.status_level,
        "confidence": float(reading.needle_confidence),
        "angle": reading.angle,
        "invalid_reason": reading.debug.get("invalid_reason"),
        "event_type": reading.debug.get("event_type"),
    }
    status, diag_code, _ = classify_diagnostic_status({"reading": snapshot})
    return {
        "gauge_id": gauge_id,
        "value": snapshot["value"],
        "raw_value": snapshot["raw_value"],
        "unit": unit,
        "status": status,
        "diag_code": diag_code,
        "valid": snapshot["valid"],
        "level": snapshot["level"],
        "confidence": snapshot["confidence"],
        "angle_deg": reading.angle,
        "invalid_reason": snapshot["invalid_reason"],
        "process_ms": reading.process_ms,
        "timestamp": ts,
        "device_authenticated": device_authenticated,
        "reading_snapshot": snapshot,
    }
