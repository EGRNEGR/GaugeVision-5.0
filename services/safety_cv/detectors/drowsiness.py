"""Drowsiness detector (Profile B) with pre-inference frame quality gate (T-13).

Provides:
- ``evaluate_frame_quality(frame)`` checking mean brightness, strong backlight /
  overexposure ratio, and Laplacian variance sharpness. When quality drops below
  thresholds, returns ``LOW_LIGHT_DEGRADED`` and disables eye/yawn alerting.
- ``compute_ear`` (6-point Eye Aspect Ratio) and ``compute_mar`` (6- or 8-point
  Mouth Aspect Ratio).
- ``DrowsinessDetector`` restricted to Profile B (posts/cabins) with a minimum
  80x80 px face size guard (``FACE_TOO_SMALL``) and temporal smoothing to emit
  ``DROWSINESS_ALERT``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Sequence
import uuid

import cv2
import numpy as np

Point2D = tuple[float, float]
BBox = tuple[float, float, float, float]


def _format_utc_rfc3339(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _dist(a: Point2D, b: Point2D) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def compute_ear(eye_points: Sequence[Point2D]) -> float:
    """Compute 6-point Eye Aspect Ratio: (|p2-p6| + |p3-p5|) / (2 * |p1-p4|)."""
    if len(eye_points) != 6:
        raise ValueError(f"compute_ear expects 6 points, got {len(eye_points)}")
    p1, p2, p3, p4, p5, p6 = eye_points
    horiz = _dist(p1, p4)
    if horiz < 1e-6:
        return 0.0
    return (_dist(p2, p6) + _dist(p3, p5)) / (2.0 * horiz)


def compute_mar(mouth_points: Sequence[Point2D]) -> float:
    """Compute Mouth Aspect Ratio from 8 or 6 mouth landmarks."""
    n = len(mouth_points)
    if n == 8:
        p1, p2, p3, p4, p5, p6, p7, p8 = mouth_points
        horiz = _dist(p1, p5)
        if horiz < 1e-6:
            return 0.0
        return (_dist(p2, p8) + _dist(p3, p7) + _dist(p4, p6)) / (3.0 * horiz)
    if n == 6:
        p1, p2, p3, p4, p5, p6 = mouth_points
        horiz = _dist(p1, p4)
        if horiz < 1e-6:
            return 0.0
        return (_dist(p2, p6) + _dist(p3, p5)) / (2.0 * horiz)
    raise ValueError(f"compute_mar expects 6 or 8 points, got {n}")


@dataclass(slots=True)
class FrameQualityConfig:
    """Thresholds for pre-inference lighting and sharpness gating."""

    min_brightness: float = 40.0
    max_brightness: float = 235.0
    min_sharpness: float = 35.0
    overexposed_pixel_threshold: int = 245
    max_overexposed_ratio: float = 0.45


@dataclass(slots=True)
class FrameQualityResult:
    """Result of ``evaluate_frame_quality``."""

    ok: bool
    status: str
    reason: str | None
    brightness: float
    sharpness: float
    overexposed_ratio: float


def evaluate_frame_quality(
    frame: np.ndarray | None,
    config: FrameQualityConfig | None = None,
) -> FrameQualityResult:
    """Evaluate frame brightness, backlight overexposure, and Laplacian sharpness."""
    cfg = config or FrameQualityConfig()
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        return FrameQualityResult(
            ok=False,
            status="LOW_LIGHT_DEGRADED",
            reason="empty_frame",
            brightness=0.0,
            sharpness=0.0,
            overexposed_ratio=0.0,
        )

    if frame.ndim == 2:
        gray = frame
    elif frame.ndim == 3 and frame.shape[2] == 3:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    elif frame.ndim == 3 and frame.shape[2] == 4:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
    elif frame.ndim == 3 and frame.shape[2] == 1:
        gray = frame[:, :, 0]
    else:
        return FrameQualityResult(
            ok=False,
            status="LOW_LIGHT_DEGRADED",
            reason="unsupported_frame_shape",
            brightness=0.0,
            sharpness=0.0,
            overexposed_ratio=0.0,
        )

    brightness = float(np.mean(gray))
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    overexposed_ratio = float(np.mean(gray >= cfg.overexposed_pixel_threshold))

    reason: str | None = None
    if brightness < cfg.min_brightness:
        reason = "mean_luma_below_threshold"
    elif brightness > cfg.max_brightness:
        reason = "overexposed_frame"
    elif overexposed_ratio > cfg.max_overexposed_ratio:
        reason = "strong_backlight"
    elif sharpness < cfg.min_sharpness:
        reason = "low_sharpness_blur"

    if reason is not None:
        return FrameQualityResult(
            ok=False,
            status="LOW_LIGHT_DEGRADED",
            reason=reason,
            brightness=brightness,
            sharpness=sharpness,
            overexposed_ratio=overexposed_ratio,
        )

    return FrameQualityResult(
        ok=True,
        status="OK",
        reason=None,
        brightness=brightness,
        sharpness=sharpness,
        overexposed_ratio=overexposed_ratio,
    )


@dataclass(slots=True)
class DrowsinessConfig:
    """Configuration for Profile B drowsiness monitoring."""

    quality: FrameQualityConfig = field(default_factory=FrameQualityConfig)
    allowed_profile: str = "B"
    min_face_size_px: int = 80
    ear_threshold: float = 0.21
    mar_threshold: float = 0.60
    smoothing_window: int = 3
    eye_closed_duration_s: float = 1.5
    yawn_duration_s: float = 2.0
    min_consecutive_frames: int = 3
    alert_cooldown_s: float = 15.0

    def __post_init__(self) -> None:
        if self.min_face_size_px <= 0:
            raise ValueError("min_face_size_px must be > 0")
        if self.smoothing_window < 1:
            raise ValueError("smoothing_window must be >= 1")
        if self.min_consecutive_frames < 1:
            raise ValueError("min_consecutive_frames must be >= 1")
        if self.eye_closed_duration_s <= 0 or self.yawn_duration_s <= 0:
            raise ValueError("durations must be > 0")


@dataclass(slots=True)
class FaceObservation:
    """Per-frame face bounding box and eye/mouth landmarks for a tracked person."""

    track_id: str
    timestamp: float
    face_bbox: BBox | None
    left_eye: Sequence[Point2D] | None = None
    right_eye: Sequence[Point2D] | None = None
    mouth: Sequence[Point2D] | None = None
    camera_profile: str = "B"
    confidence: float = 1.0


@dataclass(slots=True)
class DrowsinessResult:
    """Result returned by ``DrowsinessDetector.process``."""

    track_id: str
    timestamp: float
    status: str
    event_type: str | None
    drowsiness_alert: bool
    reason: str | None
    quality: FrameQualityResult
    face_size_px: tuple[float, float] | None
    ear: float | None
    smoothed_ear: float | None
    mar: float | None
    smoothed_mar: float | None
    closed_eyes_duration_s: float
    yawn_duration_s: float
    confidence: float

    def to_event_envelope(
        self,
        camera_id: str,
        crop_path: str | None = None,
        event_id: str | None = None,
        timestamp_iso: str | None = None,
    ) -> dict[str, object] | None:
        """Build a CONTRACTS.md v1 EventEnvelope dict for DROWSINESS_ALERT / LOW_LIGHT_DEGRADED."""
        if self.event_type is None:
            return None

        ev_id = event_id or str(uuid.uuid4())
        ts_iso = timestamp_iso or _format_utc_rfc3339(self.timestamp)
        conf = max(0.0, min(1.0, float(self.confidence)))

        if self.event_type == "LOW_LIGHT_DEGRADED":
            return {
                "event_id": ev_id,
                "timestamp": ts_iso,
                "source": "safety_cv",
                "camera_id": camera_id,
                "event_type": "LOW_LIGHT_DEGRADED",
                "severity": "warning",
                "status": "new",
                "confidence": conf,
                "crop_path": crop_path,
                "payload": {
                    "reason": self.reason or "low_light_degraded",
                    "brightness": round(self.quality.brightness, 2),
                    "sharpness": round(self.quality.sharpness, 2),
                },
            }

        if self.event_type == "DROWSINESS_ALERT":
            return {
                "event_id": ev_id,
                "timestamp": ts_iso,
                "source": "safety_cv",
                "camera_id": camera_id,
                "event_type": "DROWSINESS_ALERT",
                "severity": "critical",
                "status": "new",
                "confidence": conf,
                "crop_path": crop_path,
                "payload": {
                    "track_id": self.track_id,
                    "reason": self.reason or "eyes_closed",
                    "smoothed_ear": (
                        round(self.smoothed_ear, 4)
                        if self.smoothed_ear is not None
                        else None
                    ),
                    "smoothed_mar": (
                        round(self.smoothed_mar, 4)
                        if self.smoothed_mar is not None
                        else None
                    ),
                    "closed_eyes_duration_s": round(self.closed_eyes_duration_s, 3),
                    "yawn_duration_s": round(self.yawn_duration_s, 3),
                },
            }

        return None


@dataclass(slots=True)
class _TrackDrowsinessState:
    ear_history: deque[float]
    mar_history: deque[float]
    closed_start_ts: float | None = None
    closed_frames: int = 0
    yawn_start_ts: float | None = None
    yawn_frames: int = 0
    last_alert_ts: float | None = None


class DrowsinessDetector:
    """Profile B drowsiness detector gated by pre-inference frame quality and face size."""

    def __init__(self, config: DrowsinessConfig | None = None) -> None:
        self.config = config or DrowsinessConfig()
        self._tracks: dict[str, _TrackDrowsinessState] = {}

    def reset(self) -> None:
        """Clear all tracked state."""
        self._tracks.clear()

    def reset_track(self, track_id: str) -> None:
        """Clear state for a specific track."""
        self._tracks.pop(track_id, None)

    def _get_or_create_track(self, track_id: str) -> _TrackDrowsinessState:
        st = self._tracks.get(track_id)
        if st is None:
            w = self.config.smoothing_window
            st = _TrackDrowsinessState(
                ear_history=deque(maxlen=w),
                mar_history=deque(maxlen=w),
            )
            self._tracks[track_id] = st
        return st

    def _reset_temporal_counters(self, track_id: str) -> None:
        st = self._tracks.get(track_id)
        if st is None:
            return
        st.ear_history.clear()
        st.mar_history.clear()
        st.closed_start_ts = None
        st.closed_frames = 0
        st.yawn_start_ts = None
        st.yawn_frames = 0

    def process(self, frame: np.ndarray | None, obs: FaceObservation) -> DrowsinessResult:
        """Evaluate frame quality first, then Profile B / face size guards, then EAR/MAR."""
        cfg = self.config
        ts = float(obs.timestamp)
        conf = max(0.0, min(1.0, float(obs.confidence)))

        # 1. Pre-inference frame quality gate (blocks drowsiness alerts in darkness/blur/glare).
        quality = evaluate_frame_quality(frame, cfg.quality)
        if not quality.ok:
            self._reset_temporal_counters(obs.track_id)
            return DrowsinessResult(
                track_id=obs.track_id,
                timestamp=ts,
                status="LOW_LIGHT_DEGRADED",
                event_type="LOW_LIGHT_DEGRADED",
                drowsiness_alert=False,
                reason=quality.reason,
                quality=quality,
                face_size_px=None,
                ear=None,
                smoothed_ear=None,
                mar=None,
                smoothed_mar=None,
                closed_eyes_duration_s=0.0,
                yawn_duration_s=0.0,
                confidence=conf,
            )

        # 2. Profile guard (Profile B only: posts/cabins).
        if obs.camera_profile.strip().upper() != cfg.allowed_profile.strip().upper():
            self._reset_temporal_counters(obs.track_id)
            return DrowsinessResult(
                track_id=obs.track_id,
                timestamp=ts,
                status="PROFILE_NOT_SUPPORTED",
                event_type=None,
                drowsiness_alert=False,
                reason=f"profile_{obs.camera_profile}_disabled",
                quality=quality,
                face_size_px=None,
                ear=None,
                smoothed_ear=None,
                mar=None,
                smoothed_mar=None,
                closed_eyes_duration_s=0.0,
                yawn_duration_s=0.0,
                confidence=conf,
            )

        # 3. Face presence & minimum size guard (>= 80x80 px).
        if obs.face_bbox is None:
            self._reset_temporal_counters(obs.track_id)
            return DrowsinessResult(
                track_id=obs.track_id,
                timestamp=ts,
                status="NO_FACE",
                event_type=None,
                drowsiness_alert=False,
                reason="no_face_bbox",
                quality=quality,
                face_size_px=None,
                ear=None,
                smoothed_ear=None,
                mar=None,
                smoothed_mar=None,
                closed_eyes_duration_s=0.0,
                yawn_duration_s=0.0,
                confidence=conf,
            )

        x1, y1, x2, y2 = obs.face_bbox
        face_w = max(0.0, float(x2 - x1))
        face_h = max(0.0, float(y2 - y1))
        face_size = (face_w, face_h)
        if face_w < cfg.min_face_size_px or face_h < cfg.min_face_size_px:
            self._reset_temporal_counters(obs.track_id)
            return DrowsinessResult(
                track_id=obs.track_id,
                timestamp=ts,
                status="FACE_TOO_SMALL",
                event_type=None,
                drowsiness_alert=False,
                reason="face_below_80x80",
                quality=quality,
                face_size_px=face_size,
                ear=None,
                smoothed_ear=None,
                mar=None,
                smoothed_mar=None,
                closed_eyes_duration_s=0.0,
                yawn_duration_s=0.0,
                confidence=conf,
            )

        # 4. EAR / MAR computation + temporal smoothing.
        st = self._get_or_create_track(obs.track_id)

        ear_samples: list[float] = []
        if obs.left_eye is not None:
            ear_samples.append(compute_ear(obs.left_eye))
        if obs.right_eye is not None:
            ear_samples.append(compute_ear(obs.right_eye))
        raw_ear = sum(ear_samples) / len(ear_samples) if ear_samples else None

        smoothed_ear: float | None = None
        if raw_ear is not None:
            st.ear_history.append(raw_ear)
            smoothed_ear = sum(st.ear_history) / len(st.ear_history)

        raw_mar = compute_mar(obs.mouth) if obs.mouth is not None else None
        smoothed_mar: float | None = None
        if raw_mar is not None:
            st.mar_history.append(raw_mar)
            smoothed_mar = sum(st.mar_history) / len(st.mar_history)

        closed_duration = 0.0
        if smoothed_ear is not None and smoothed_ear < cfg.ear_threshold:
            if st.closed_start_ts is None:
                st.closed_start_ts = ts
            st.closed_frames += 1
            closed_duration = max(0.0, ts - st.closed_start_ts)
        else:
            st.closed_start_ts = None
            st.closed_frames = 0

        yawn_duration = 0.0
        if smoothed_mar is not None and smoothed_mar > cfg.mar_threshold:
            if st.yawn_start_ts is None:
                st.yawn_start_ts = ts
            st.yawn_frames += 1
            yawn_duration = max(0.0, ts - st.yawn_start_ts)
        else:
            st.yawn_start_ts = None
            st.yawn_frames = 0

        eyes_trigger = (
            st.closed_frames >= cfg.min_consecutive_frames
            and closed_duration >= cfg.eye_closed_duration_s
        )
        yawn_trigger = (
            st.yawn_frames >= cfg.min_consecutive_frames
            and yawn_duration >= cfg.yawn_duration_s
        )

        alert_active = eyes_trigger or yawn_trigger
        event_type: str | None = None
        reason: str | None = None
        if alert_active:
            reason = "eyes_closed" if eyes_trigger else "yawning"
            cooldown_ok = (
                st.last_alert_ts is None
                or (ts - st.last_alert_ts) >= cfg.alert_cooldown_s
            )
            if cooldown_ok:
                event_type = "DROWSINESS_ALERT"
                st.last_alert_ts = ts
            status = "DROWSINESS_ALERT"
        else:
            status = "OK"

        return DrowsinessResult(
            track_id=obs.track_id,
            timestamp=ts,
            status=status,
            event_type=event_type,
            drowsiness_alert=alert_active,
            reason=reason,
            quality=quality,
            face_size_px=face_size,
            ear=raw_ear,
            smoothed_ear=smoothed_ear,
            mar=raw_mar,
            smoothed_mar=smoothed_mar,
            closed_eyes_duration_s=closed_duration,
            yawn_duration_s=yawn_duration,
            confidence=conf,
        )
