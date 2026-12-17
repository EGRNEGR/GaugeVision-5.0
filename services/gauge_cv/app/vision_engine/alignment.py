"""
GaugeVision 5.0 (T-03) — Реперное автовыравнивание кадра.

Компенсирует смещение и поворот камеры относительно эталонного снимка:
  1. Основной путь: 2 реперные метки через cv2.matchTemplate (TM_CCOEFF_NORMED
     с субпиксельной параболической интерполяцией) + cv2.estimateAffinePartial2D.
  2. Fallback: ORB + Lowe ratio test + RANSAC homography, если шаблон не нашёлся.
  3. При превышении допустимого сдвига/поворота/масштаба или срыве матчинга
     возвращает явный статус CAMERA_SHIFTED (без тихой выдачи мусорных показаний).
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from .. import config as app_config

STATUS_OK = "OK"
STATUS_CAMERA_SHIFTED = "CAMERA_SHIFTED"
STATUS_NO_REFERENCE = "NO_REFERENCE"


@dataclass(frozen=True)
class AlignmentConfig:
    """Параметры реперного автовыравнивания и порогов срыва камеры."""

    template_min_score: float = 0.60
    max_shift_px: float | None = None
    max_shift_frac: float = 0.08
    max_rotation_deg: float = 10.0
    scale_range: tuple[float, float] = (0.85, 1.15)
    orb_nfeatures: int = 800
    orb_ratio: float = 0.75
    orb_min_matches: int = 12
    orb_min_inliers: int = 8
    orb_min_inlier_ratio: float = 0.35
    orb_ransac_reproj_thresh: float = 4.0
    fiducial_size: int = 48

    @classmethod
    def from_app_config(cls) -> "AlignmentConfig":
        return cls(
            template_min_score=app_config.ALIGNMENT_TEMPLATE_MIN_SCORE,
            max_shift_frac=app_config.ALIGNMENT_MAX_SHIFT_FRAC,
            max_rotation_deg=app_config.ALIGNMENT_MAX_ROTATION_DEG,
        )


@dataclass
class AlignmentResult:
    """Результат выравнивания одного кадра."""

    status: str
    aligned_frame: np.ndarray | None
    method: str = "none"
    dx: float = 0.0
    dy: float = 0.0
    shift_px: float = 0.0
    rotation_deg: float = 0.0
    scale: float = 1.0
    confidence: float = 0.0
    reason: str | None = None
    matrix: np.ndarray | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK and self.aligned_frame is not None

    def to_event_payload(self) -> dict[str, Any]:
        """Формат payload события CAMERA_SHIFTED согласно CONTRACTS.md."""
        return {
            "reason": self.reason or "camera_shifted",
            "method": self.method,
            "shift_px": round(float(self.shift_px), 2),
            "rotation_deg": round(float(self.rotation_deg), 2),
        }

    def to_debug_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "method": self.method,
            "dx": round(float(self.dx), 2),
            "dy": round(float(self.dy), 2),
            "shift_px": round(float(self.shift_px), 2),
            "rotation_deg": round(float(self.rotation_deg), 3),
            "scale": round(float(self.scale), 4),
            "confidence": round(float(self.confidence), 3),
            "reason": self.reason,
        }


def _to_gray(frame_bgr: np.ndarray) -> np.ndarray:
    if frame_bgr.ndim == 2:
        return frame_bgr
    return cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)


def _subpixel_peak(score_map: np.ndarray, max_loc: tuple[int, int]) -> tuple[float, float]:
    """Параболическая субпиксельная интерполяция пика 3×3 карты matchTemplate."""
    ix, iy = max_loc
    h, w = score_map.shape
    dx_sub = 0.0
    dy_sub = 0.0
    if 0 < ix < w - 1 and 0 < iy < h - 1:
        patch = score_map[iy - 1:iy + 2, ix - 1:ix + 2].astype(np.float64)
        denom_x = 2.0 * (patch[1, 0] - 2.0 * patch[1, 1] + patch[1, 2])
        if abs(denom_x) > 1e-6:
            dx_sub = float(np.clip((patch[1, 0] - patch[1, 2]) / denom_x, -0.5, 0.5))
        denom_y = 2.0 * (patch[0, 1] - 2.0 * patch[1, 1] + patch[2, 1])
        if abs(denom_y) > 1e-6:
            dy_sub = float(np.clip((patch[0, 1] - patch[2, 1]) / denom_y, -0.5, 0.5))
    return float(ix) + dx_sub, float(iy) + dy_sub


def _select_auto_fiducials(gray: np.ndarray, patch_size: int) -> list[tuple[int, int, int, int]]:
    """Автовыбор 2 разнесённых высококонтрастных патчей на эталонном кадре."""
    h, w = gray.shape
    ps = max(16, min(patch_size, min(h, w) // 4))
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad = cv2.magnitude(gx, gy)

    step = max(8, ps // 2)
    cx_img, cy_img = w / 2.0, h / 2.0
    outer_min_r = 0.35 * min(h, w)
    min_sep = 0.35 * min(h, w)

    outer_cands: list[tuple[float, int, int]] = []
    all_cands: list[tuple[float, int, int]] = []
    for y in range(0, h - ps + 1, step):
        for x in range(0, w - ps + 1, step):
            patch = gray[y:y + ps, x:x + ps]
            if float(np.std(patch)) < 12.0:
                continue
            energy = float(np.mean(grad[y:y + ps, x:x + ps]))
            px = x + ps / 2.0
            py = y + ps / 2.0
            item = (energy, x, y)
            all_cands.append(item)
            if math.hypot(px - cx_img, py - cy_img) >= outer_min_r:
                outer_cands.append(item)

    pool = outer_cands if len(outer_cands) >= 2 else all_cands
    pool.sort(key=lambda t: t[0], reverse=True)
    if not pool:
        return []

    first = pool[0]
    chosen = [(first[1], first[2], ps, ps)]
    fx, fy = first[1] + ps / 2.0, first[2] + ps / 2.0
    for _, x, y in pool[1:]:
        if math.hypot((x + ps / 2.0) - fx, (y + ps / 2.0) - fy) >= min_sep:
            chosen.append((x, y, ps, ps))
            break
    if len(chosen) < 2 and len(all_cands) >= 2:
        all_cands.sort(key=lambda t: t[0], reverse=True)
        for _, x, y in all_cands:
            if (x, y, ps, ps) != chosen[0] and math.hypot((x + ps / 2.0) - fx, (y + ps / 2.0) - fy) >= 0.2 * min(h, w):
                chosen.append((x, y, ps, ps))
                break
    return chosen


class FrameAligner:
    """Выравнивает входящий кадр к эталонному снимку по реперам или ORB+RANSAC."""

    def __init__(self, cfg: AlignmentConfig | None = None) -> None:
        self.config = cfg or AlignmentConfig.from_app_config()
        self._ref_gray: np.ndarray | None = None
        self._ref_shape: tuple[int, int] | None = None  # (h, w)
        self._templates: list[tuple[np.ndarray, tuple[float, float]]] = []
        self._orb = cv2.ORB_create(nfeatures=self.config.orb_nfeatures)
        self._ref_kp: tuple[cv2.KeyPoint, ...] = ()
        self._ref_des: np.ndarray | None = None

    @property
    def has_reference(self) -> bool:
        return self._ref_gray is not None and self._ref_shape is not None

    def set_reference(
        self,
        ref_bgr: np.ndarray,
        fiducials: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> None:
        """Задаёт эталонный кадр и (опционально) 2+ реперные области (x, y, w, h)."""
        if ref_bgr is None or ref_bgr.size == 0:
            raise ValueError("Эталонный кадр пуст")
        ref_gray = _to_gray(ref_bgr).copy()
        h, w = ref_gray.shape[:2]
        self._ref_gray = ref_gray
        self._ref_shape = (h, w)

        boxes: list[tuple[int, int, int, int]] = []
        if fiducials is not None:
            for box in fiducials:
                x, y, bw, bh = (int(v) for v in box)
                if bw >= 8 and bh >= 8 and 0 <= x and 0 <= y and x + bw <= w and y + bh <= h:
                    boxes.append((x, y, bw, bh))
        else:
            boxes = _select_auto_fiducials(ref_gray, self.config.fiducial_size)

        self._templates = []
        for x, y, bw, bh in boxes:
            crop = ref_gray[y:y + bh, x:x + bw].copy()
            center = (x + (bw - 1) / 2.0, y + (bh - 1) / 2.0)
            self._templates.append((crop, center))

        kp, des = self._orb.detectAndCompute(ref_gray, None)
        self._ref_kp = tuple(kp) if kp is not None else ()
        self._ref_des = des

    def _max_shift_limit(self) -> float:
        assert self._ref_shape is not None
        if self.config.max_shift_px is not None:
            return float(self.config.max_shift_px)
        h, w = self._ref_shape
        return float(self.config.max_shift_frac) * float(min(h, w))

    def _check_transform_limits(self, dx: float, dy: float, rotation_deg: float, scale: float) -> str | None:
        s_lo, s_hi = self.config.scale_range
        if not (s_lo <= scale <= s_hi):
            return "scale_exceeded"
        if abs(rotation_deg) > self.config.max_rotation_deg:
            return "rotation_exceeded"
        if math.hypot(dx, dy) > self._max_shift_limit():
            return "shift_exceeded"
        return None

    def _align_via_templates(self, frame: np.ndarray, cur_gray: np.ndarray) -> AlignmentResult | None:
        if len(self._templates) < 2:
            return None
        assert self._ref_shape is not None
        ref_h, ref_w = self._ref_shape
        cur_pts: list[tuple[float, float]] = []
        ref_pts: list[tuple[float, float]] = []
        scores: list[float] = []

        for tpl, ref_center in self._templates:
            th, tw = tpl.shape[:2]
            if cur_gray.shape[0] < th or cur_gray.shape[1] < tw:
                return None
            res = cv2.matchTemplate(cur_gray, tpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if not math.isfinite(max_val) or max_val < self.config.template_min_score:
                return None
            px, py = _subpixel_peak(res, max_loc)
            cur_center = (px + (tw - 1) / 2.0, py + (th - 1) / 2.0)
            cur_pts.append(cur_center)
            ref_pts.append(ref_center)
            scores.append(float(max_val))

        src = np.asarray(cur_pts, dtype=np.float32)
        dst = np.asarray(ref_pts, dtype=np.float32)
        matrix, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
        if matrix is None or not np.all(np.isfinite(matrix)):
            return None

        scale = math.hypot(float(matrix[0, 0]), float(matrix[1, 0]))
        s_lo, s_hi = self.config.scale_range
        if not (s_lo <= scale <= s_hi):
            # Ложное срабатывание одного из шаблонов (например, перекрытый репер совпал с другим объектом):
            # передаём управление fallback-ветке ORB + RANSAC.
            return None

        rotation_deg = math.degrees(math.atan2(float(matrix[1, 0]), float(matrix[0, 0])))
        cx, cy = ref_w / 2.0, ref_h / 2.0
        c_out = matrix @ np.array([cx, cy, 1.0], dtype=np.float64)
        dx = float(c_out[0] - cx)
        dy = float(c_out[1] - cy)
        shift_px = math.hypot(dx, dy)
        min_score = min(scores)

        limit_reason = self._check_transform_limits(dx, dy, rotation_deg, scale)
        if limit_reason is not None:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="template_affine",
                dx=dx,
                dy=dy,
                shift_px=shift_px,
                rotation_deg=rotation_deg,
                scale=scale,
                confidence=min_score,
                reason=limit_reason,
                matrix=matrix,
                details={"template_scores": scores},
            )

        aligned = cv2.warpAffine(
            frame,
            matrix,
            (ref_w, ref_h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
        return AlignmentResult(
            status=STATUS_OK,
            aligned_frame=aligned,
            method="template_affine",
            dx=dx,
            dy=dy,
            shift_px=shift_px,
            rotation_deg=rotation_deg,
            scale=scale,
            confidence=min_score,
            matrix=matrix,
            details={"template_scores": scores},
        )

    def _align_via_orb(self, frame: np.ndarray, cur_gray: np.ndarray) -> AlignmentResult:
        assert self._ref_shape is not None
        ref_h, ref_w = self._ref_shape

        if self._ref_des is None or len(self._ref_kp) < self.config.orb_min_matches:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                reason="insufficient_reference_features",
            )

        kp_cur, des_cur = self._orb.detectAndCompute(cur_gray, None)
        if des_cur is None or kp_cur is None or len(kp_cur) < self.config.orb_min_matches:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                reason="matching_failed",
            )

        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        pairs = matcher.knnMatch(des_cur, self._ref_des, k=2)
        good = []
        for pair in pairs:
            if len(pair) == 2:
                m, n = pair
                if m.distance < self.config.orb_ratio * n.distance:
                    good.append(m)

        if len(good) < self.config.orb_min_matches:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                reason="matching_failed",
                details={"good_matches": len(good)},
            )

        src_pts = np.float32([kp_cur[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        dst_pts = np.float32([self._ref_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
        homography, mask = cv2.findHomography(
            src_pts,
            dst_pts,
            cv2.RANSAC,
            self.config.orb_ransac_reproj_thresh,
        )
        if homography is None or mask is None or not np.all(np.isfinite(homography)):
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                reason="homography_failed",
            )

        inliers = int(mask.ravel().sum())
        inlier_ratio = float(inliers) / float(len(good))
        if inliers < self.config.orb_min_inliers or inlier_ratio < self.config.orb_min_inlier_ratio:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                confidence=inlier_ratio,
                reason="low_inlier_ratio",
                details={"inliers": inliers, "good_matches": len(good)},
            )

        det = float(homography[0, 0] * homography[1, 1] - homography[0, 1] * homography[1, 0])
        if det <= 1e-6:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                confidence=inlier_ratio,
                reason="degenerate_homography",
            )

        corners = np.float32([[[0.0, 0.0]], [[ref_w, 0.0]], [[ref_w, ref_h]], [[0.0, ref_h]]])
        proj_corners = cv2.perspectiveTransform(corners, homography)
        if not np.all(np.isfinite(proj_corners)) or not cv2.isContourConvex(proj_corners.astype(np.float32)):
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                confidence=inlier_ratio,
                reason="degenerate_homography",
            )

        proj_area = float(cv2.contourArea(proj_corners.astype(np.float32)))
        ref_area = float(ref_w * ref_h)
        s_lo, s_hi = self.config.scale_range
        area_ratio = proj_area / max(ref_area, 1.0)
        if not ((s_lo * s_lo) <= area_ratio <= (s_hi * s_hi)):
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                scale=math.sqrt(max(area_ratio, 0.0)),
                confidence=inlier_ratio,
                reason="scale_exceeded",
            )

        cx, cy = ref_w / 2.0, ref_h / 2.0
        c_vec = homography @ np.array([cx, cy, 1.0], dtype=np.float64)
        if abs(float(c_vec[2])) < 1e-6:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                confidence=inlier_ratio,
                reason="degenerate_homography",
            )
        dx = float(c_vec[0] / c_vec[2] - cx)
        dy = float(c_vec[1] / c_vec[2] - cy)
        shift_px = math.hypot(dx, dy)
        scale = math.sqrt(det)
        rotation_deg = math.degrees(math.atan2(float(homography[1, 0]), float(homography[0, 0])))

        limit_reason = self._check_transform_limits(dx, dy, rotation_deg, scale)
        if limit_reason is not None:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="orb_homography",
                dx=dx,
                dy=dy,
                shift_px=shift_px,
                rotation_deg=rotation_deg,
                scale=scale,
                confidence=inlier_ratio,
                reason=limit_reason,
                matrix=homography,
                details={"inliers": inliers, "good_matches": len(good)},
            )

        aligned = cv2.warpPerspective(
            frame,
            homography,
            (ref_w, ref_h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
        return AlignmentResult(
            status=STATUS_OK,
            aligned_frame=aligned,
            method="orb_homography",
            dx=dx,
            dy=dy,
            shift_px=shift_px,
            rotation_deg=rotation_deg,
            scale=scale,
            confidence=inlier_ratio,
            matrix=homography,
            details={"inliers": inliers, "good_matches": len(good)},
        )

    def align(self, frame_bgr: np.ndarray) -> AlignmentResult:
        """Выравнивает кадр по эталону; при срыве возвращает CAMERA_SHIFTED."""
        if not self.has_reference:
            return AlignmentResult(
                status=STATUS_NO_REFERENCE,
                aligned_frame=None,
                method="none",
                reason="no_reference",
            )
        if frame_bgr is None or frame_bgr.size == 0:
            return AlignmentResult(
                status=STATUS_CAMERA_SHIFTED,
                aligned_frame=None,
                method="none",
                reason="empty_frame",
            )

        assert self._ref_shape is not None
        ref_h, ref_w = self._ref_shape
        frame = frame_bgr
        if frame.shape[0] != ref_h or frame.shape[1] != ref_w:
            frame = cv2.resize(frame, (ref_w, ref_h), interpolation=cv2.INTER_LINEAR)
        cur_gray = _to_gray(frame)

        tpl_res = self._align_via_templates(frame, cur_gray)
        if tpl_res is not None:
            return tpl_res

        return self._align_via_orb(frame, cur_gray)


__all__ = [
    "AlignmentConfig",
    "AlignmentResult",
    "FrameAligner",
    "STATUS_CAMERA_SHIFTED",
    "STATUS_NO_REFERENCE",
    "STATUS_OK",
]
