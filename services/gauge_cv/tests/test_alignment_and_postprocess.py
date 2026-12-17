"""
GaugeVision 5.0 (T-05) — Синтетические unit-тесты для реперного автовыравнивания
(T-03: app.vision_engine.alignment) и физического пост-процессинга (T-04: app.postprocess).
"""
from __future__ import annotations

import math
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

try:
    import pytest  # type: ignore

    pytestmark = pytest.mark.fast
except ImportError:
    pytest = None  # type: ignore

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, vision  # noqa: E402
from app.postprocess import (  # noqa: E402
    STATUS_CONFIRMED_JUMP,
    STATUS_OCCLUDED,
    STATUS_OK as PP_OK,
    STATUS_REJECTED_RATE,
    PhysicalFilterConfig,
    PhysicalPostProcessor,
)
from app.stream_manager import render_gauge_frame  # noqa: E402
from app.vision_engine.alignment import (  # noqa: E402
    STATUS_CAMERA_SHIFTED,
    STATUS_OK as ALIGN_OK,
    AlignmentConfig,
    FrameAligner,
)
from app.vision_engine.profiles import VISION_PROFILES  # noqa: E402

CALIB_0_10 = {
    "v_min": 0.0,
    "theta_min": 135.0,
    "v_max": 10.0,
    "theta_max": 45.0,
    "direction": "cw",
}
THRESHOLDS_0_10 = {
    "ll_alert": 0.5,
    "l_warn": 1.0,
    "h_warn": 7.5,
    "hh_alert": 9.0,
    "lower_enabled": True,
}
FIDUCIALS: tuple[tuple[int, int, int, int], ...] = (
    (36, 36, 64, 64),
    (700, 500, 64, 64),
)


def _draw_fiducial(img: np.ndarray, box: tuple[int, int, int, int], seed: int) -> None:
    """Рисует высококонтрастную несимметричную реперную метку."""
    x, y, w, h = box
    cv2.rectangle(img, (x, y), (x + w, y + h), (235, 238, 242), -1)
    cv2.rectangle(img, (x, y), (x + w, y + h), (15, 18, 22), 2)
    cv2.rectangle(img, (x + 6, y + 6), (x + w // 2, y + h // 2), (20, 20, 20), -1)
    cv2.circle(img, (x + (3 * w) // 4, y + (3 * h) // 4), w // 6, (25, 25, 25), -1)
    if seed % 2 == 0:
        cv2.line(img, (x + 8, y + h - 8), (x + w - 8, y + 8), (30, 30, 30), 3)
    else:
        cv2.line(img, (x + 8, y + 8), (x + w - 8, y + h - 8), (30, 30, 30), 3)


def _make_panel_frame(value: float, width: int = 800, height: int = 600) -> np.ndarray:
    """Синтетический кадр щита с манометром 0..10 МПа, текстурой и 2 реперами."""
    frame = render_gauge_frame(
        code="PI-101",
        name="Synthetic Gauge",
        unit="МПа",
        value=value,
        v_min=0.0,
        v_max=10.0,
        width=width,
        height=height,
    )
    rng = np.random.default_rng(1234)
    for gx in range(28, width - 20, 90):
        for gy in range(28, height - 20, 90):
            if abs(gx - width // 2) < 230 and abs(gy - height // 2) < 230:
                continue
            cv2.circle(frame, (gx, gy), 5, (140, 148, 156), -1)
            cv2.circle(frame, (gx, gy), 2, (32, 36, 40), -1)
    for idx in range(24):
        px = int(rng.integers(25, 160)) if idx % 2 == 0 else int(rng.integers(width - 160, width - 25))
        py = int(rng.integers(120, height - 120))
        cv2.rectangle(frame, (px, py), (px + 14, py + 10), (160, 165, 170), 1)
    cv2.putText(frame, "PANEL-A1", (32, height - 32), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (190, 195, 200), 2, cv2.LINE_AA)
    cv2.putText(frame, "KTC-22", (width - 135, 58), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (190, 195, 200), 2, cv2.LINE_AA)

    for idx, box in enumerate(FIDUCIALS):
        _draw_fiducial(frame, box, idx)
    return frame


def _warp_frame(frame: np.ndarray, angle_deg: float, dx: float, dy: float) -> np.ndarray:
    """Поворачивает кадр вокруг центра на angle_deg и сдвигает на (dx, dy) пикселей."""
    h, w = frame.shape[:2]
    mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle_deg, 1.0)
    mat[0, 2] += dx
    mat[1, 2] += dy
    return cv2.warpAffine(frame, mat, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


class TestAlignmentAndPostprocess(unittest.TestCase):
    def test_fiducial_alignment_compensates_3_to_5_deg_rotation_and_shift(self) -> None:
        ref = _make_panel_frame(4.0)
        aligner = FrameAligner(AlignmentConfig(max_rotation_deg=10.0, max_shift_frac=0.08))
        aligner.set_reference(ref, fiducials=FIDUCIALS)

        cases = [
            (3.0, 10.0, -8.0, 4.0),
            (-4.0, -12.0, 7.0, 6.5),
            (5.0, 8.0, 10.0, 2.5),
        ]
        for rot_deg, dx, dy, true_val in cases:
            cur_ref_val = _make_panel_frame(true_val)
            shifted = _warp_frame(cur_ref_val, angle_deg=rot_deg, dx=dx, dy=dy)
            res = aligner.align(shifted)

            self.assertEqual(res.status, ALIGN_OK)
            self.assertTrue(res.ok)
            self.assertEqual(res.method, "template_affine")
            self.assertIsNotNone(res.aligned_frame)

            rot_err = abs(abs(res.rotation_deg) - abs(rot_deg))
            rot_accuracy = 1.0 - rot_err / max(abs(rot_deg), 1e-6)
            self.assertGreaterEqual(rot_accuracy, 0.95)
            self.assertLess(abs(res.shift_px - math.hypot(dx, dy)), 1.5)

            pipe = vision.GaugePipeline("cam-align", alignment_enabled=True)
            pipe.set_reference_frame(ref, fiducials=FIDUCIALS)
            reading = pipe.process(shifted, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False)
            self.assertTrue(reading.valid)
            self.assertIsNotNone(reading.value)
            scale_err_pct = abs(float(reading.value) - true_val) / 10.0 * 100.0
            self.assertLessEqual(scale_err_pct, 1.5)

    def test_orb_ransac_fallback_when_template_occluded(self) -> None:
        ref = _make_panel_frame(5.0)
        aligner = FrameAligner(AlignmentConfig(max_rotation_deg=10.0, max_shift_frac=0.08))
        aligner.set_reference(ref, fiducials=FIDUCIALS)

        true_val = 5.0
        shifted = _warp_frame(ref, angle_deg=4.0, dx=10.0, dy=-8.0)
        x, y, w, h = FIDUCIALS[0]
        cv2.rectangle(shifted, (max(0, x - 20), max(0, y - 20)), (x + w + 25, y + h + 25), (35, 38, 42), -1)

        res = aligner.align(shifted)
        self.assertEqual(res.status, ALIGN_OK)
        self.assertTrue(res.ok)
        self.assertEqual(res.method, "orb_homography")
        self.assertIsNotNone(res.aligned_frame)

        rot_err = abs(abs(res.rotation_deg) - 4.0)
        rot_accuracy = 1.0 - rot_err / 4.0
        self.assertGreaterEqual(rot_accuracy, 0.90)

        pipe = vision.GaugePipeline("cam-orb", alignment_enabled=True)
        pipe.set_reference_frame(ref, fiducials=FIDUCIALS)
        reading = pipe.process(shifted, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False)
        self.assertTrue(reading.valid)
        self.assertIsNotNone(reading.value)
        scale_err_pct = abs(float(reading.value) - true_val) / 10.0 * 100.0
        self.assertLessEqual(scale_err_pct, 1.5)

    def test_severe_camera_shift_returns_camera_shifted(self) -> None:
        ref = _make_panel_frame(4.0)
        aligner = FrameAligner(AlignmentConfig(max_rotation_deg=10.0, max_shift_frac=0.08))
        aligner.set_reference(ref, fiducials=FIDUCIALS)

        rot_heavy = _warp_frame(ref, angle_deg=25.0, dx=0.0, dy=0.0)
        res_rot = aligner.align(rot_heavy)
        self.assertEqual(res_rot.status, STATUS_CAMERA_SHIFTED)
        self.assertFalse(res_rot.ok)
        self.assertIsNone(res_rot.aligned_frame)
        self.assertTrue(res_rot.reason)

        shift_heavy = _warp_frame(ref, angle_deg=0.0, dx=140.0, dy=0.0)
        res_shift = aligner.align(shift_heavy)
        self.assertEqual(res_shift.status, STATUS_CAMERA_SHIFTED)
        self.assertFalse(res_shift.ok)
        self.assertIsNone(res_shift.aligned_frame)
        self.assertTrue(res_shift.reason)

        blank = np.full_like(ref, 40)
        res_blank = aligner.align(blank)
        self.assertEqual(res_blank.status, STATUS_CAMERA_SHIFTED)
        self.assertFalse(res_blank.ok)
        self.assertIsNone(res_blank.aligned_frame)
        self.assertTrue(res_blank.reason)

        pipe = vision.GaugePipeline("cam-shifted", alignment_enabled=True)
        pipe.set_reference_frame(ref, fiducials=FIDUCIALS)
        reading = pipe.process(shift_heavy, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False)
        self.assertFalse(reading.valid)
        self.assertFalse(reading.dial_found)
        self.assertEqual(reading.debug["invalid_reason"], "camera_shifted")
        self.assertEqual(reading.debug["event_type"], STATUS_CAMERA_SHIFTED)
        self.assertTrue(reading.debug["event_payload"]["reason"])

    def test_single_spike_rejected_rate_and_occlusion_no_false_alarm(self) -> None:
        cfg = PhysicalFilterConfig(max_delta_per_sec=1.5, confirm_frames=4, rejected_window_s=60.0)
        pp = PhysicalPostProcessor(cfg)

        r0 = pp.update(4.0, ts=10.0, valid=True, scale_span=10.0)
        self.assertEqual(r0.status, PP_OK)
        self.assertTrue(r0.accepted)
        self.assertEqual(r0.value, 4.0)

        r1 = pp.update(9.6, ts=11.0, valid=True, scale_span=10.0)
        self.assertEqual(r1.status, STATUS_REJECTED_RATE)
        self.assertFalse(r1.accepted)
        self.assertEqual(r1.value, 4.0)
        self.assertEqual(r1.event_type, STATUS_REJECTED_RATE)
        self.assertGreater(r1.rejected_rate, 0.0)
        payload = r1.to_event_payload("g-01")
        self.assertEqual(payload["instrument_id"], "g-01")
        self.assertGreater(payload["rejected_rate"], 0.0)
        self.assertLessEqual(payload["rejected_rate"], 1.0)

        r2 = pp.update(4.05, ts=12.0, valid=True, scale_span=10.0)
        self.assertEqual(r2.status, PP_OK)
        self.assertTrue(r2.accepted)
        self.assertEqual(r2.value, 4.05)

        r_occ = pp.update(None, ts=13.0, valid=False, invalid_reason="partial_occlusion", scale_span=10.0)
        self.assertEqual(r_occ.status, STATUS_OCCLUDED)
        self.assertFalse(r_occ.accepted)
        self.assertEqual(r_occ.value, 4.05)
        self.assertEqual(r_occ.event_type, STATUS_OCCLUDED)
        self.assertEqual(r_occ.to_event_payload("g-01"), {"instrument_id": "g-01", "reason": "partial_occlusion"})

        ref = _make_panel_frame(4.0)
        pipe = vision.GaugePipeline("cam-spike", postprocess_enabled=True, postprocess_config=cfg)
        r_steady = pipe.process(ref, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False, frame_ts=10.0)
        self.assertTrue(r_steady.valid)
        self.assertEqual(r_steady.status_level, "normal")

        spike_angle = vision.value_to_angle(9.6, CALIB_0_10)
        self.assertIsNotNone(spike_angle)
        with patch.object(
            vision,
            "estimate_needle",
            return_value=vision.NeedleResult(spike_angle, (320, 120), 0.95, "hough+moment/blackhat"),
        ):
            r_spike = pipe.process(ref, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False, frame_ts=11.0)
        self.assertFalse(r_spike.valid)
        self.assertEqual(r_spike.status_level, "normal")
        self.assertEqual(r_spike.debug["invalid_reason"], "rejected_rate")
        self.assertEqual(r_spike.debug["event_type"], STATUS_REJECTED_RATE)

    def test_sustained_jump_confirmed_after_4_frames(self) -> None:
        cfg = PhysicalFilterConfig(max_delta_per_sec=1.0, confirm_frames=4, rejected_window_s=60.0)
        pp = PhysicalPostProcessor(cfg)

        self.assertEqual(pp.update(4.0, ts=10.0, valid=True, scale_span=10.0).status, PP_OK)
        for idx in range(1, 4):
            res = pp.update(9.3, ts=10.0 + idx, valid=True, scale_span=10.0)
            self.assertEqual(res.status, STATUS_REJECTED_RATE)
            self.assertFalse(res.accepted)
            self.assertEqual(res.pending_count, idx)
            self.assertEqual(res.value, 4.0)

        res_ok = pp.update(9.3, ts=14.0, valid=True, scale_span=10.0)
        self.assertEqual(res_ok.status, STATUS_CONFIRMED_JUMP)
        self.assertTrue(res_ok.accepted)
        self.assertEqual(res_ok.value, 9.3)
        self.assertEqual(res_ok.pending_count, 4)

        ref = _make_panel_frame(4.0)
        jump_frame = _make_panel_frame(9.3)
        pipe = vision.GaugePipeline("cam-jump", postprocess_enabled=True, postprocess_config=cfg)
        r0 = pipe.process(ref, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False, frame_ts=10.0)
        self.assertTrue(r0.valid)
        self.assertEqual(r0.status_level, "normal")

        for idx in range(1, 4):
            rj = pipe.process(jump_frame, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False, frame_ts=10.0 + idx)
            self.assertFalse(rj.valid)
            self.assertEqual(rj.status_level, "normal")
            self.assertEqual(rj.debug["invalid_reason"], "rejected_rate")

        r_confirm = pipe.process(jump_frame, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False, frame_ts=14.0)
        self.assertTrue(r_confirm.valid)
        self.assertEqual(r_confirm.debug.get("postprocess_status"), STATUS_CONFIRMED_JUMP)
        self.assertIsNotNone(r_confirm.value)
        self.assertLessEqual(abs(float(r_confirm.value) - 9.3), 0.15)
        self.assertEqual(r_confirm.status_level, "alert")

    def test_backward_compatibility_flags_default_off_and_profiles_intact(self) -> None:
        self.assertFalse(config.ALIGNMENT_ENABLED)
        self.assertFalse(config.POSTPROCESS_ENABLED)
        self.assertEqual(set(VISION_PROFILES), {"legacy", "eco", "balanced", "precision"})

        frame = _make_panel_frame(4.0)
        pipe = vision.GaugePipeline("cam-legacy")
        reading = pipe.process(frame, CALIB_0_10, THRESHOLDS_0_10, "МПа", with_overlay=False)
        self.assertTrue(reading.valid)
        self.assertIsNotNone(reading.value)
        self.assertLessEqual(abs(float(reading.value) - 4.0), 0.15)
        self.assertNotIn("alignment", reading.debug)
        self.assertNotIn("postprocess", reading.debug)


if __name__ == "__main__":
    unittest.main()
