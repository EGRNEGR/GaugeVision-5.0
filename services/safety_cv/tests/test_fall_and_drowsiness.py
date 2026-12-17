"""Synthetic unit tests for T-12 (FallDetector) and T-13 (DrowsinessDetector)."""

from __future__ import annotations

from pathlib import Path
import sys

import cv2
import numpy as np

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.safety_cv.detectors.drowsiness import (
    DrowsinessConfig,
    DrowsinessDetector,
    FaceObservation,
    compute_ear,
    compute_mar,
    evaluate_frame_quality,
)
from services.safety_cv.detectors.fall_detector import (
    FallDetector,
    FallDetectorConfig,
    PoseObservation,
)
from shared.schemas import EventEnvelope


def _make_sharp_lit_frame(width: int = 320, height: int = 240) -> np.ndarray:
    """Create a well-lit textured BGR frame with high Laplacian variance."""
    y_idx, x_idx = np.indices((height, width))
    checker = (((x_idx // 8) + (y_idx // 8)) % 2).astype(np.uint8)
    base = np.where(checker == 0, 95, 165).astype(np.uint8)
    return np.stack([base, base, base], axis=-1)


def _make_eye(open_ratio: float) -> list[tuple[float, float]]:
    """Return 6 synthetic eye landmarks whose EAR is approximately open_ratio."""
    half_h = open_ratio * 10.0
    return [
        (0.0, 10.0),
        (6.0, 10.0 - half_h),
        (14.0, 10.0 - half_h),
        (20.0, 10.0),
        (14.0, 10.0 + half_h),
        (6.0, 10.0 + half_h),
    ]


def _make_mouth_8(open_ratio: float) -> list[tuple[float, float]]:
    """Return 8 synthetic mouth landmarks whose MAR is approximately open_ratio."""
    half_h = open_ratio * 15.0
    return [
        (0.0, 20.0),
        (7.5, 20.0 - half_h),
        (15.0, 20.0 - half_h),
        (22.5, 20.0 - half_h),
        (30.0, 20.0),
        (22.5, 20.0 + half_h),
        (15.0, 20.0 + half_h),
        (7.5, 20.0 + half_h),
    ]


def test_mechanic_squat_produces_zero_fall_alerts() -> None:
    """Mechanic crouching rapidly to inspect equipment must not trigger FALL_DETECTED."""
    detector = FallDetector(FallDetectorConfig(immobility_threshold_s=3.5))
    events: list[str] = []
    t = 1000.0

    # Standing upright (torso ~86 deg)
    for _ in range(5):
        res = detector.update(
            PoseObservation(
                track_id="trk-mech",
                timestamp=t,
                shoulder_center=(200.0, 120.0),
                hip_center=(205.0, 220.0),
            )
        )
        if res.event_type:
            events.append(res.event_type)
        t += 0.2

    # Rapid vertical squat drop (dy/dt = 250 px/s) while torso stays upright (~78-85 deg)
    squat_y = [(145.0, 235.0), (195.0, 275.0), (245.0, 315.0)]
    for sy, hy in squat_y:
        res = detector.update(
            PoseObservation(
                track_id="trk-mech",
                timestamp=t,
                shoulder_center=(212.0, sy),
                hip_center=(202.0, hy),
            )
        )
        if res.event_type:
            events.append(res.event_type)
        t += 0.2

    # Motionless squat for 5.0 s (Factor 1 & 3 would look suspicious, but torso is NOT horizontal)
    for _ in range(25):
        res = detector.update(
            PoseObservation(
                track_id="trk-mech",
                timestamp=t,
                shoulder_center=(214.0, 245.0),
                hip_center=(202.0, 315.0),
            )
        )
        assert res.factor_horizontal is False
        assert res.fall_detected is False
        if res.event_type:
            events.append(res.event_type)
        t += 0.2

    # Also test slow controlled lie-down (horizontal pose, but no rapid drop)
    detector.reset_track("trk-slow")
    t_slow = 2000.0
    for i in range(30):
        # Gradually transition at low velocity (< 40 px/s)
        progress = min(1.0, i / 10.0)
        sy = 120.0 + progress * 140.0
        sx = 200.0 - progress * 80.0
        res = detector.update(
            PoseObservation(
                track_id="trk-slow",
                timestamp=t_slow,
                shoulder_center=(sx, sy),
                hip_center=(200.0, 260.0 + progress * 10.0),
            )
        )
        if res.event_type:
            events.append(res.event_type)
        t_slow += 0.5

    assert events == []


def test_real_fall_with_3_5s_immobility_triggers_within_5s() -> None:
    """Real fall + 3.5 s immobility triggers FALL_DETECTED within <= 5 s (Stress Test #5)."""
    detector = FallDetector(FallDetectorConfig(immobility_threshold_s=3.5))
    t0 = 1_765_959_600.0
    t = t0

    # Standing phase
    for _ in range(4):
        res = detector.update(
            PoseObservation(
                track_id="trk-14",
                timestamp=t,
                left_shoulder=(190.0, 110.0),
                right_shoulder=(210.0, 110.0),
                left_hip=(192.0, 210.0),
                right_hip=(208.0, 210.0),
            )
        )
        assert res.fall_detected is False
        t += 0.25

    # Sudden fall: shoulder drops from y=110 to y=275 in 0.5 s -> horizontal ~8 deg
    fall_start = t
    res_mid = detector.update(
        PoseObservation(
            track_id="trk-14",
            timestamp=t + 0.25,
            shoulder_center=(170.0, 200.0),
            hip_center=(205.0, 245.0),
        )
    )
    assert res_mid.fall_detected is False

    res_impact = detector.update(
        PoseObservation(
            track_id="trk-14",
            timestamp=t + 0.50,
            shoulder_center=(120.0, 275.0),
            hip_center=(215.0, 288.0),
        )
    )
    assert res_impact.factor_velocity is True
    assert res_impact.factor_horizontal is True
    assert res_impact.factor_immobility is False
    assert res_impact.fall_detected is False
    t = t + 0.50

    # Immobility phase for 3.6 s with realistic +-2 px keypoint jitter
    triggered_at: float | None = None
    triggered_envelope: dict[str, object] | None = None
    emitted_count = 0
    step = 0
    while t - fall_start <= 4.5:
        t += 0.25
        jitter = 2.0 if (step % 2 == 0) else -2.0
        step += 1
        res = detector.update(
            PoseObservation(
                track_id="trk-14",
                timestamp=t,
                shoulder_center=(120.0 + jitter, 275.0 - jitter * 0.5),
                hip_center=(215.0 - jitter, 288.0 + jitter * 0.5),
                confidence=0.94,
            )
        )
        if res.event_type == "FALL_DETECTED":
            emitted_count += 1
            triggered_at = t
            triggered_envelope = res.to_event_envelope(
                camera_id="cam-01",
                crop_path="crops/cam-01/fall-14.jpg",
            )

    assert emitted_count == 1
    assert triggered_at is not None
    assert (triggered_at - fall_start) <= 5.0
    assert triggered_envelope is not None
    validated = EventEnvelope.model_validate(triggered_envelope)
    assert validated.event_type.value == "FALL_DETECTED"
    assert validated.severity.value == "critical"
    assert validated.payload["track_id"] == "trk-14"


def test_fall_detector_bbox_fallback_and_multi_track_isolation() -> None:
    """Fallback bbox geometry works when keypoints are missing and tracks do not leak."""
    detector = FallDetector(FallDetectorConfig(immobility_threshold_s=3.0))
    t = 500.0

    # Track A falls using bbox-only observations; Track B stands upright.
    detector.update(PoseObservation(track_id="trk-A", timestamp=t, bbox=(100, 80, 150, 260)))
    detector.update(PoseObservation(track_id="trk-B", timestamp=t, bbox=(300, 80, 350, 260)))

    t += 0.4
    # Track A drops to horizontal bbox (w=170, h=45 -> ~14.8 deg)
    res_a = detector.update(
        PoseObservation(track_id="trk-A", timestamp=t, bbox=(80, 240, 250, 285))
    )
    assert res_a.used_fallback_bbox is True
    assert res_a.factor_velocity is True
    assert res_a.factor_horizontal is True

    # Hold immobile for 3.2 s
    alerts_a = 0
    alerts_b = 0
    for _ in range(16):
        t += 0.2
        ra = detector.update(
            PoseObservation(track_id="trk-A", timestamp=t, bbox=(81, 240, 251, 285))
        )
        rb = detector.update(
            PoseObservation(track_id="trk-B", timestamp=t, bbox=(300, 80, 350, 260))
        )
        if ra.event_type == "FALL_DETECTED":
            alerts_a += 1
        if rb.event_type == "FALL_DETECTED":
            alerts_b += 1

    assert alerts_a == 1
    assert alerts_b == 0


def test_drowsiness_dark_blurry_and_backlit_frames_degrade_with_zero_alerts() -> None:
    """Dark, blurred, or backlit frames return LOW_LIGHT_DEGRADED with 0 DROWSINESS_ALERTs."""
    detector = DrowsinessDetector(DrowsinessConfig(eye_closed_duration_s=1.0))

    dark_frame = np.full((240, 320, 3), 12, dtype=np.uint8)
    blur_frame = cv2.GaussianBlur(_make_sharp_lit_frame(), (31, 31), sigmaX=12.0)
    backlit_frame = np.full((240, 320, 3), 252, dtype=np.uint8)

    closed_eye = _make_eye(0.08)
    t = 100.0
    drowsy_alerts = 0

    for label, frame in (
        ("dark", dark_frame),
        ("blur", blur_frame),
        ("backlit", backlit_frame),
    ):
        q = evaluate_frame_quality(frame)
        assert q.ok is False, f"{label} frame should fail quality gate"
        assert q.status == "LOW_LIGHT_DEGRADED"

        for _ in range(8):
            res = detector.process(
                frame,
                FaceObservation(
                    track_id=f"trk-{label}",
                    timestamp=t,
                    face_bbox=(80.0, 40.0, 200.0, 160.0),  # 120x120 >= 80x80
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
            env = res.to_event_envelope(camera_id="cam-post-01")
            assert env is not None
            validated = EventEnvelope.model_validate(env)
            assert validated.event_type.value == "LOW_LIGHT_DEGRADED"
            t += 0.3

    assert drowsy_alerts == 0


def test_drowsiness_profile_b_closed_eyes_yawn_and_small_face_guard() -> None:
    """Profile B triggers DROWSINESS_ALERT on large faces; < 80x80 px and Profile A are ignored."""
    frame = _make_sharp_lit_frame()
    assert evaluate_frame_quality(frame).ok is True

    detector = DrowsinessDetector(
        DrowsinessConfig(
            eye_closed_duration_s=1.5,
            yawn_duration_s=2.0,
            min_consecutive_frames=3,
            smoothing_window=3,
        )
    )

    open_eye = _make_eye(0.32)
    closed_eye = _make_eye(0.10)
    neutral_mouth = _make_mouth_8(0.18)
    yawn_mouth = _make_mouth_8(0.75)

    assert compute_ear(open_eye) > 0.25
    assert compute_ear(closed_eye) < 0.15
    assert compute_mar(yawn_mouth) > 0.65

    # 1) Small face 40x40 px with closed eyes -> FACE_TOO_SMALL, 0 alerts
    t = 1000.0
    for _ in range(10):
        res = detector.process(
            frame,
            FaceObservation(
                track_id="trk-small",
                timestamp=t,
                face_bbox=(100.0, 100.0, 140.0, 140.0),  # 40x40 px
                left_eye=closed_eye,
                right_eye=closed_eye,
                camera_profile="B",
            ),
        )
        assert res.status == "FACE_TOO_SMALL"
        assert res.event_type is None
        assert res.drowsiness_alert is False
        t += 0.3

    # 2) Profile A camera -> PROFILE_NOT_SUPPORTED, 0 alerts
    res_prof_a = detector.process(
        frame,
        FaceObservation(
            track_id="trk-prof-a",
            timestamp=t,
            face_bbox=(60.0, 40.0, 180.0, 160.0),
            left_eye=closed_eye,
            right_eye=closed_eye,
            camera_profile="A",
        ),
    )
    assert res_prof_a.status == "PROFILE_NOT_SUPPORTED"
    assert res_prof_a.drowsiness_alert is False

    # 3) Profile B with >= 80x80 face: quick blink -> no alert; sustained closed eyes -> alert
    t = 2000.0
    for i in range(4):
        eye = closed_eye if i == 2 else open_eye  # 1-frame blink
        res = detector.process(
            frame,
            FaceObservation(
                track_id="trk-op",
                timestamp=t,
                face_bbox=(80.0, 40.0, 200.0, 160.0),
                left_eye=eye,
                right_eye=eye,
                mouth=neutral_mouth,
                camera_profile="B",
            ),
        )
        assert res.drowsiness_alert is False
        t += 0.25

    alert_res = None
    for _ in range(8):
        res = detector.process(
            frame,
            FaceObservation(
                track_id="trk-op",
                timestamp=t,
                face_bbox=(80.0, 40.0, 200.0, 160.0),
                left_eye=closed_eye,
                right_eye=closed_eye,
                mouth=neutral_mouth,
                camera_profile="B",
                confidence=0.91,
            ),
        )
        if res.event_type == "DROWSINESS_ALERT":
            alert_res = res
        t += 0.3

    assert alert_res is not None
    assert alert_res.drowsiness_alert is True
    assert alert_res.reason == "eyes_closed"
    env = alert_res.to_event_envelope(
        camera_id="cam-cabin-01",
        crop_path="crops/cam-cabin-01/drowsy-01.jpg",
    )
    assert env is not None
    validated = EventEnvelope.model_validate(env)
    assert validated.event_type.value == "DROWSINESS_ALERT"
    assert validated.payload["track_id"] == "trk-op"

    # 4) Profile B sustained yawning -> DROWSINESS_ALERT (yawning)
    t = 3000.0
    yawn_alert = None
    for _ in range(10):
        res = detector.process(
            frame,
            FaceObservation(
                track_id="trk-yawn",
                timestamp=t,
                face_bbox=(80.0, 40.0, 180.0, 140.0),  # 100x100 px
                left_eye=open_eye,
                right_eye=open_eye,
                mouth=yawn_mouth,
                camera_profile="B",
            ),
        )
        if res.event_type == "DROWSINESS_ALERT":
            yawn_alert = res
        t += 0.3

    assert yawn_alert is not None
    assert yawn_alert.reason == "yawning"
