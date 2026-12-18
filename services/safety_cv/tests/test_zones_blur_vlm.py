"""Unit tests for safety_cv polygonal zones, fire/smoke, face blur, KPP gate, and VLM verifier."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import cv2
import numpy as np

# Allow PEP 420 namespace package import (`detectors.*`) without creating detectors/__init__.py.
SAFETY_CV_ROOT = Path(__file__).resolve().parents[1]
if str(SAFETY_CV_ROOT) not in sys.path:
    sys.path.insert(0, str(SAFETY_CV_ROOT))

from detectors.vlm_verifier import AlertCandidate, VLMVerifier, VLMVerifierConfig
from detectors.zones_fire_blur import (
    CheckpointGateEvaluator,
    DangerZone,
    FireSmokeDetector,
    HaarFaceDetector,
    PolygonZoneChecker,
    anonymize_faces,
    anonymize_frame_fail_closed,
)


def test_polygon_zone_checker_foot_point() -> None:
    checker = PolygonZoneChecker(
        [
            DangerZone(
                zone_id="zone-press-1",
                polygon=np.array([[100, 100], [300, 100], [300, 300], [100, 300]]),
                severity="critical",
            )
        ]
    )

    # Feet (bottom-center = (200, 250)) strictly inside polygon -> ZONE_INTRUSION.
    inside_events = checker.check_person([170, 120, 230, 250], track_id="trk-7", confidence=0.91)
    assert len(inside_events) == 1
    ev = inside_events[0]
    assert ev.event_type == "ZONE_INTRUSION"
    assert ev.zone_id == "zone-press-1"
    assert ev.track_id == "trk-7"
    assert ev.foot_point == (200.0, 250.0)
    assert ev.to_event_payload()["zone_id"] == "zone-press-1"
    assert ev.to_event_payload()["track_id"] == "trk-7"

    # Completely outside polygon -> no event.
    assert checker.check_person([10, 10, 70, 90], track_id="trk-8") == []

    # Upper body overlaps polygon, but feet (200, 340) are outside -> no event.
    assert checker.check_person([170, 220, 230, 340], track_id="trk-9") == []


def test_fire_smoke_detector_flame_and_clean_gray() -> None:
    detector = FireSmokeDetector()

    # Synthetic dark scene with bright orange-red flame patch (BGR: B=15, G=110, R=250).
    flame_frame = np.full((240, 320, 3), (25, 25, 25), dtype=np.uint8)
    cv2.rectangle(flame_frame, (110, 70), (200, 170), (15, 110, 250), thickness=-1)
    flame_event = detector.detect(flame_frame)
    assert flame_event is not None
    assert flame_event.event_type == "FIRE_SMOKE"
    assert flame_event.fire_class == "fire"
    assert flame_event.to_event_payload()["class"] == "fire"
    assert len(flame_event.bboxes) >= 1

    # Clean uniform gray frame must NOT trigger false FIRE_SMOKE.
    clean_gray = np.full((240, 320, 3), (140, 140, 140), dtype=np.uint8)
    assert detector.detect(clean_gray) is None

    # External YOLO smoke detection support.
    yolo_event = detector.detect(
        clean_gray,
        yolo_detections=[{"label": "smoke", "confidence": 0.78, "bbox": [40, 30, 180, 160]}],
    )
    assert yolo_event is not None
    assert yolo_event.fire_class == "smoke"
    assert yolo_event.detector_source == "yolo"


def test_anonymize_faces_blurs_roi_only() -> None:
    frame = np.full((180, 220, 3), (40, 90, 130), dtype=np.uint8)
    face_box = (60, 40, 140, 120)
    x1, y1, x2, y2 = face_box

    # Draw high-frequency checkerboard inside face bbox so blur effect is unmistakable.
    for row in range(y1, y2, 8):
        for col in range(x1, x2, 8):
            color = (240, 240, 240) if ((row + col) // 8) % 2 == 0 else (20, 20, 20)
            frame[row : row + 8, col : col + 8] = color

    original_copy = frame.copy()
    blurred = anonymize_faces(frame, [face_box], method="gaussian")

    # Input frame must not be mutated when inplace=False.
    assert np.array_equal(frame, original_copy)

    # Face ROI must change and its high-frequency edge energy (Laplacian variance) must drop sharply.
    roi_before = cv2.cvtColor(original_copy[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    roi_after = cv2.cvtColor(blurred[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    assert not np.array_equal(roi_before, roi_after)
    assert cv2.Laplacian(roi_after, cv2.CV_64F).var() < cv2.Laplacian(roi_before, cv2.CV_64F).var() * 0.1

    # Background outside face bbox must remain bit-for-bit untouched.
    mask = np.ones(frame.shape[:2], dtype=bool)
    mask[y1:y2, x1:x2] = False
    assert np.array_equal(blurred[mask], original_copy[mask])


def test_checkpoint_gate_evaluator() -> None:
    gate = CheckpointGateEvaluator(required_ppe=("helmet", "vest", "mask"), require_ok_gesture=True)

    no_helmet = gate.evaluate({"helmet": False, "vest": True, "mask": True}, ok_gesture=True)
    assert no_helmet.decision == "DENIED"
    assert no_helmet.granted is False
    assert no_helmet.missing_ppe == ["helmet"]

    no_gesture = gate.evaluate({"helmet": True, "vest": True, "mask": True}, ok_gesture=False)
    assert no_gesture.decision == "DENIED"
    assert no_gesture.granted is False
    assert no_gesture.missing_ppe == []

    granted = gate.evaluate({"helmet": True, "vest": True, "mask": True}, ok_gesture=True)
    assert granted.decision == "GRANTED"
    assert granted.granted is True
    assert granted.missing_ppe == []


def test_vlm_verifier_confidence_gating_and_mock_backend(monkeypatch) -> None:
    monkeypatch.setenv("VLM_BACKEND", "mock")
    verifier = VLMVerifier(VLMVerifierConfig.from_env())

    async def _run_checks() -> None:
        # High confidence >= 0.65: confirmed immediately without calling VLM.
        high_res = await verifier.verify(AlertCandidate(event_type="NO_HELMET", confidence=0.80))
        assert high_res.confirmed is True
        assert high_res.vlm_called is False
        assert verifier.call_count == 0

        # Low confidence < 0.35: rejected immediately without calling VLM.
        low_res = await verifier.verify(AlertCandidate(event_type="NO_HELMET", confidence=0.20))
        assert low_res.confirmed is False
        assert low_res.vlm_called is False
        assert verifier.call_count == 0

        # Borderline confidence 0.50 in [0.35, 0.65): invokes mock VLM backend.
        mid_res = await verifier.verify(AlertCandidate(event_type="NO_HELMET", confidence=0.50))
        assert mid_res.vlm_called is True
        assert mid_res.backend == "mock"
        assert mid_res.confirmed is True
        assert verifier.call_count == 1

    asyncio.run(_run_checks())


def test_haar_face_detector_safe_init_and_fail_closed_anonymization() -> None:
    detector = HaarFaceDetector(cascade_path="/nonexistent/haarcascade_frontalface_default.xml")
    assert detector.available is False
    frame = np.full((180, 220, 3), 120, dtype=np.uint8)
    for row in range(40, 120, 8):
        for col in range(60, 140, 8):
            color = (240, 240, 240) if ((row + col) // 8) % 2 == 0 else (20, 20, 20)
            frame[row : row + 8, col : col + 8] = color
    assert detector.detect(frame) == []

    # Fail-closed with empty face_bboxes and force_fallback_blur=True blurs entire frame.
    blurred = anonymize_frame_fail_closed(frame, [], force_fallback_blur=True)
    orig_var = float(cv2.Laplacian(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    blur_var = float(cv2.Laplacian(cv2.cvtColor(blurred, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
    assert blur_var < orig_var * 0.1

    # With face_bboxes present, padding_ratio is at least 0.15.
    roi_blurred = anonymize_frame_fail_closed(frame, [(60, 40, 140, 120)], padding_ratio=0.0)
    # Pixel just outside original box (55, 45) should be blurred due to 0.15 padding (pad_x = 12).
    assert not np.array_equal(roi_blurred[45, 55], frame[45, 55])
