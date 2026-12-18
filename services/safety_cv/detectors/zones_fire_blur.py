"""Safety CV detectors for polygonal danger zones, fire/smoke, face anonymization, and KPP gate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import os
from typing import Any, Literal

import cv2
import numpy as np


def _normalize_polygon(polygon: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray:
    """Validate and reshape a 2D polygon into OpenCV contour shape (-1, 1, 2) float32."""
    pts = np.asarray(polygon, dtype=np.float32)
    if pts.ndim == 3 and pts.shape[1:] == (1, 2):
        contour = pts
    elif pts.ndim == 2 and pts.shape[1] == 2:
        contour = pts.reshape(-1, 1, 2)
    else:
        raise ValueError(f"Polygon must have shape (N, 2) or (N, 1, 2), got {pts.shape}")
    if contour.shape[0] < 3:
        raise ValueError("Polygon must contain at least 3 vertices")
    return contour


@dataclass(slots=True)
class DangerZone:
    """Polygonal danger zone definition."""

    zone_id: str
    polygon: np.ndarray
    name: str = ""
    severity: Literal["info", "warning", "critical"] = "critical"
    normalized: bool = False

    def __post_init__(self) -> None:
        if not self.zone_id.strip():
            raise ValueError("zone_id must be non-empty")
        self.polygon = _normalize_polygon(self.polygon)

    def scaled_contour(self, frame_shape: tuple[int, ...] | None = None) -> np.ndarray:
        """Return contour in pixel coordinates, scaling if normalized=True."""
        if not self.normalized:
            return self.polygon
        if frame_shape is None or len(frame_shape) < 2:
            raise ValueError("frame_shape (height, width, ...) is required for normalized polygons")
        height, width = int(frame_shape[0]), int(frame_shape[1])
        scaled = self.polygon.copy()
        scaled[:, 0, 0] *= float(width)
        scaled[:, 0, 1] *= float(height)
        return scaled


@dataclass(slots=True, frozen=True)
class ZoneIntrusionEvent:
    """Detected intrusion into a polygonal danger zone."""

    zone_id: str
    track_id: str | None
    foot_point: tuple[float, float]
    bbox: tuple[float, float, float, float]
    distance_px: float
    confidence: float = 1.0
    severity: Literal["info", "warning", "critical"] = "critical"
    event_type: str = "ZONE_INTRUSION"

    def to_event_payload(self) -> dict[str, Any]:
        """Serialize to EventEnvelope.payload compatible with shared/schemas.py."""
        return {
            "zone_id": self.zone_id,
            "track_id": self.track_id,
            "foot_point": [round(self.foot_point[0], 1), round(self.foot_point[1], 1)],
        }


class PolygonZoneChecker:
    """Checks whether person foot-points fall inside polygonal danger zones."""

    def __init__(
        self,
        zones: Sequence[DangerZone | Mapping[str, Any]] | None = None,
        *,
        include_boundary: bool = True,
    ) -> None:
        self.include_boundary = include_boundary
        self._zones: dict[str, DangerZone] = {}
        if zones:
            for item in zones:
                if isinstance(item, DangerZone):
                    self.add_zone(item)
                else:
                    self.add_zone(
                        DangerZone(
                            zone_id=str(item["zone_id"]),
                            polygon=item["polygon"],
                            name=str(item.get("name", "")),
                            severity=item.get("severity", "critical"),
                            normalized=bool(item.get("normalized", False)),
                        )
                    )

    @property
    def zones(self) -> dict[str, DangerZone]:
        return dict(self._zones)

    def add_zone(self, zone: DangerZone) -> None:
        self._zones[zone.zone_id] = zone

    def remove_zone(self, zone_id: str) -> bool:
        return self._zones.pop(zone_id, None) is not None

    @staticmethod
    def foot_point_from_bbox(bbox: Sequence[float]) -> tuple[float, float]:
        """Return bottom-center (x, y2) of [x1, y1, x2, y2]."""
        if len(bbox) != 4:
            raise ValueError(f"Expected 4-element bbox [x1, y1, x2, y2], got {len(bbox)}")
        x1, _, x2, y2 = (float(v) for v in bbox)
        return ((x1 + x2) / 2.0, y2)

    def is_point_in_zone(
        self,
        point: tuple[float, float],
        zone_id: str,
        frame_shape: tuple[int, ...] | None = None,
    ) -> tuple[bool, float]:
        """Test whether a point lies inside (or on boundary of) the named zone."""
        zone = self._zones.get(zone_id)
        if zone is None:
            raise KeyError(f"Unknown zone_id: {zone_id}")
        contour = zone.scaled_contour(frame_shape)
        dist = float(cv2.pointPolygonTest(contour, (float(point[0]), float(point[1])), True))
        inside = dist >= 0.0 if self.include_boundary else dist > 0.0
        return inside, dist

    def check_person(
        self,
        bbox: Sequence[float],
        *,
        track_id: str | None = None,
        confidence: float = 1.0,
        frame_shape: tuple[int, ...] | None = None,
    ) -> list[ZoneIntrusionEvent]:
        """Check one person bbox against all configured zones using its foot-point."""
        foot = self.foot_point_from_bbox(bbox)
        bbox_tuple = tuple(float(v) for v in bbox)
        events: list[ZoneIntrusionEvent] = []
        for zone in self._zones.values():
            inside, dist = self.is_point_in_zone(foot, zone.zone_id, frame_shape=frame_shape)
            if inside:
                events.append(
                    ZoneIntrusionEvent(
                        zone_id=zone.zone_id,
                        track_id=track_id,
                        foot_point=foot,
                        bbox=(bbox_tuple[0], bbox_tuple[1], bbox_tuple[2], bbox_tuple[3]),
                        distance_px=round(dist, 2),
                        confidence=float(confidence),
                        severity=zone.severity,
                    )
                )
        return events

    def check_detections(
        self,
        detections: Sequence[Mapping[str, Any]],
        frame_shape: tuple[int, ...] | None = None,
    ) -> list[ZoneIntrusionEvent]:
        """Batch-check person detections containing 'bbox', optional 'track_id' and 'confidence'."""
        events: list[ZoneIntrusionEvent] = []
        for det in detections:
            events.extend(
                self.check_person(
                    det["bbox"],
                    track_id=det.get("track_id"),
                    confidence=float(det.get("confidence", 1.0)),
                    frame_shape=frame_shape,
                )
            )
        return events


@dataclass(slots=True)
class FireSmokeConfig:
    """Thresholds for lightweight OpenCV HSV fire/smoke detection and YOLO fusion."""

    min_fire_area_ratio: float = 0.004
    min_fire_area_px: int = 120
    fire_saturation_min: int = 120
    fire_value_min: int = 180
    fire_red_min: int = 180
    fire_red_blue_diff_min: int = 50

    min_smoke_area_ratio: float = 0.02
    max_smoke_area_ratio: float = 0.85
    min_smoke_area_px: int = 400
    smoke_saturation_max: int = 45
    smoke_value_min: int = 105
    smoke_value_max: int = 230
    min_smoke_texture_std: float = 6.0

    yolo_min_confidence: float = 0.35
    use_hsv_fallback_with_yolo: bool = False


@dataclass(slots=True, frozen=True)
class FireSmokeEvent:
    """Detected fire and/or smoke event."""

    fire_class: Literal["fire", "smoke", "both"]
    confidence: float
    bboxes: list[tuple[int, int, int, int]]
    fire_area_ratio: float
    smoke_area_ratio: float
    detector_source: Literal["hsv_fallback", "yolo", "hybrid"]
    severity: Literal["info", "warning", "critical"] = "critical"
    event_type: str = "FIRE_SMOKE"

    def to_event_payload(self) -> dict[str, Any]:
        """Serialize to EventEnvelope.payload matching CONTRACTS.md ('class': fire|smoke|both)."""
        return {
            "class": self.fire_class,
            "detector_source": self.detector_source,
            "fire_area_ratio": round(self.fire_area_ratio, 5),
            "smoke_area_ratio": round(self.smoke_area_ratio, 5),
            "bboxes": [list(box) for box in self.bboxes],
        }


class FireSmokeDetector:
    """Lightweight CPU OpenCV HSV + area detector with optional external YOLO detections."""

    _FIRE_LABELS = {"fire", "flame", "open_fire"}
    _SMOKE_LABELS = {"smoke", "dense_smoke"}

    def __init__(self, config: FireSmokeConfig | None = None) -> None:
        self.config = config or FireSmokeConfig()

    def _detect_hsv(self, frame: np.ndarray) -> FireSmokeEvent | None:
        height, width = frame.shape[:2]
        total_px = max(1, height * width)

        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        h_ch, s_ch, v_ch = cv2.split(hsv)
        b_ch, g_ch, r_ch = cv2.split(frame)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        cfg = self.config
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))

        # Fire: bright orange-red hue + high saturation + strong red channel dominance.
        fire_mask = (
            ((h_ch <= 32) | (h_ch >= 170))
            & (s_ch >= cfg.fire_saturation_min)
            & (v_ch >= cfg.fire_value_min)
            & (r_ch >= cfg.fire_red_min)
            & (r_ch.astype(np.int16) - b_ch.astype(np.int16) >= cfg.fire_red_blue_diff_min)
            & (r_ch >= g_ch)
        ).astype(np.uint8) * 255
        fire_mask = cv2.morphologyEx(fire_mask, cv2.MORPH_OPEN, kernel)
        fire_mask = cv2.morphologyEx(fire_mask, cv2.MORPH_CLOSE, kernel)

        fire_boxes, fire_px = self._extract_region_boxes(
            fire_mask,
            min_area_px=max(cfg.min_fire_area_px, int(total_px * cfg.min_fire_area_ratio)),
        )
        fire_ratio = fire_px / float(total_px)

        # Smoke: low saturation + mid-high luminance + non-flat texture inside contour.
        smoke_mask = (
            (s_ch <= cfg.smoke_saturation_max)
            & (v_ch >= cfg.smoke_value_min)
            & (v_ch <= cfg.smoke_value_max)
        ).astype(np.uint8) * 255
        if fire_px > 0:
            smoke_mask = cv2.bitwise_and(smoke_mask, cv2.bitwise_not(fire_mask))
        smoke_mask = cv2.morphologyEx(smoke_mask, cv2.MORPH_OPEN, kernel)
        smoke_mask = cv2.morphologyEx(smoke_mask, cv2.MORPH_CLOSE, kernel)

        smoke_boxes, smoke_px = self._extract_region_boxes(
            smoke_mask,
            min_area_px=max(cfg.min_smoke_area_px, int(total_px * cfg.min_smoke_area_ratio)),
            max_area_px=int(total_px * cfg.max_smoke_area_ratio),
            gray=gray,
            min_texture_std=cfg.min_smoke_texture_std,
        )
        smoke_ratio = smoke_px / float(total_px)

        has_fire = len(fire_boxes) > 0
        has_smoke = len(smoke_boxes) > 0
        if not has_fire and not has_smoke:
            return None

        if has_fire and has_smoke:
            fire_class: Literal["fire", "smoke", "both"] = "both"
        elif has_fire:
            fire_class = "fire"
        else:
            fire_class = "smoke"

        conf = min(0.95, 0.55 + fire_ratio * 8.0 + smoke_ratio * 2.5)
        return FireSmokeEvent(
            fire_class=fire_class,
            confidence=round(float(conf), 3),
            bboxes=fire_boxes + smoke_boxes,
            fire_area_ratio=fire_ratio,
            smoke_area_ratio=smoke_ratio,
            detector_source="hsv_fallback",
        )

    @staticmethod
    def _extract_region_boxes(
        mask: np.ndarray,
        *,
        min_area_px: int,
        max_area_px: int | None = None,
        gray: np.ndarray | None = None,
        min_texture_std: float = 0.0,
    ) -> tuple[list[tuple[int, int, int, int]], int]:
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[tuple[int, int, int, int]] = []
        total_area = 0
        for contour in contours:
            area = float(cv2.contourArea(contour))
            if area < min_area_px:
                continue
            if max_area_px is not None and area > max_area_px:
                continue
            x, y, w, h = cv2.boundingRect(contour)
            if gray is not None and min_texture_std > 0.0:
                roi_gray = gray[y : y + h, x : x + w]
                roi_mask = mask[y : y + h, x : x + w] > 0
                if not np.any(roi_mask):
                    continue
                if float(np.std(roi_gray[roi_mask])) < min_texture_std:
                    continue
            boxes.append((int(x), int(y), int(x + w), int(y + h)))
            total_area += int(area)
        return boxes, total_area

    def _parse_yolo(
        self,
        yolo_detections: Sequence[Mapping[str, Any]],
        frame_shape: tuple[int, ...],
    ) -> FireSmokeEvent | None:
        height, width = int(frame_shape[0]), int(frame_shape[1])
        total_px = max(1, height * width)

        has_fire = False
        has_smoke = False
        max_conf = 0.0
        boxes: list[tuple[int, int, int, int]] = []
        fire_area = 0
        smoke_area = 0

        for det in yolo_detections:
            label = str(det.get("label") or det.get("class") or "").strip().lower()
            conf = float(det.get("confidence", 0.0))
            if conf < self.config.yolo_min_confidence:
                continue
            is_fire = label in self._FIRE_LABELS
            is_smoke = label in self._SMOKE_LABELS
            if not is_fire and not is_smoke:
                continue

            raw_box = det.get("bbox")
            area = 0
            if raw_box is not None and len(raw_box) == 4:
                x1 = max(0, min(width, int(round(float(raw_box[0])))))
                y1 = max(0, min(height, int(round(float(raw_box[1])))))
                x2 = max(0, min(width, int(round(float(raw_box[2])))))
                y2 = max(0, min(height, int(round(float(raw_box[3])))))
                if x2 > x1 and y2 > y1:
                    boxes.append((x1, y1, x2, y2))
                    area = (x2 - x1) * (y2 - y1)

            if is_fire:
                has_fire = True
                fire_area += area
            if is_smoke:
                has_smoke = True
                smoke_area += area
            max_conf = max(max_conf, conf)

        if not has_fire and not has_smoke:
            return None

        fire_class: Literal["fire", "smoke", "both"] = (
            "both" if (has_fire and has_smoke) else ("fire" if has_fire else "smoke")
        )
        return FireSmokeEvent(
            fire_class=fire_class,
            confidence=round(min(1.0, max_conf), 3),
            bboxes=boxes,
            fire_area_ratio=fire_area / float(total_px),
            smoke_area_ratio=smoke_area / float(total_px),
            detector_source="yolo",
        )

    def detect(
        self,
        frame: np.ndarray,
        yolo_detections: Sequence[Mapping[str, Any]] | None = None,
    ) -> FireSmokeEvent | None:
        """Detect fire/smoke using external YOLO outputs or CPU OpenCV HSV fallback."""
        if frame is None or frame.ndim != 3 or frame.size == 0:
            raise ValueError("frame must be a non-empty 3-channel BGR image")

        if yolo_detections is None:
            return self._detect_hsv(frame)

        yolo_event = self._parse_yolo(yolo_detections, frame.shape)
        if not self.config.use_hsv_fallback_with_yolo:
            return yolo_event

        hsv_event = self._detect_hsv(frame)
        if yolo_event is None:
            return hsv_event
        if hsv_event is None:
            return yolo_event

        classes = {yolo_event.fire_class, hsv_event.fire_class}
        combined_class: Literal["fire", "smoke", "both"] = (
            "both" if ("both" in classes or len(classes) > 1) else yolo_event.fire_class
        )
        return FireSmokeEvent(
            fire_class=combined_class,
            confidence=max(yolo_event.confidence, hsv_event.confidence),
            bboxes=yolo_event.bboxes + hsv_event.bboxes,
            fire_area_ratio=max(yolo_event.fire_area_ratio, hsv_event.fire_area_ratio),
            smoke_area_ratio=max(yolo_event.smoke_area_ratio, hsv_event.smoke_area_ratio),
            detector_source="hybrid",
        )


def anonymize_faces(
    frame: np.ndarray,
    face_bboxes: Sequence[Sequence[int | float]],
    *,
    method: Literal["gaussian", "pixelate", "both"] = "gaussian",
    kernel_size: int | None = None,
    pixelate_blocks: int = 10,
    padding_ratio: float = 0.0,
    inplace: bool = False,
) -> np.ndarray:
    """Anonymize face/head regions strictly inside face_bboxes without touching background."""
    if frame is None or frame.ndim < 2 or frame.size == 0:
        raise ValueError("frame must be a non-empty image array")

    output = frame if inplace else frame.copy()
    height, width = output.shape[:2]

    for bbox in face_bboxes:
        if len(bbox) != 4:
            continue
        raw_x1, raw_y1, raw_x2, raw_y2 = (float(v) for v in bbox)
        bw = raw_x2 - raw_x1
        bh = raw_y2 - raw_y1
        if bw <= 0 or bh <= 0:
            continue

        pad_x = bw * max(0.0, padding_ratio)
        pad_y = bh * max(0.0, padding_ratio)

        x1 = max(0, min(width, int(np.floor(raw_x1 - pad_x))))
        y1 = max(0, min(height, int(np.floor(raw_y1 - pad_y))))
        x2 = max(0, min(width, int(np.ceil(raw_x2 + pad_x))))
        y2 = max(0, min(height, int(np.ceil(raw_y2 + pad_y))))
        if x2 <= x1 or y2 <= y1:
            continue

        roi = output[y1:y2, x1:x2]
        roi_h, roi_w = roi.shape[:2]

        if method in {"pixelate", "both"}:
            blocks = max(2, int(pixelate_blocks))
            small_w = max(1, min(roi_w, blocks))
            small_h = max(1, min(roi_h, blocks))
            downscaled = cv2.resize(roi, (small_w, small_h), interpolation=cv2.INTER_AREA)
            roi = cv2.resize(downscaled, (roi_w, roi_h), interpolation=cv2.INTER_NEAREST)

        if method in {"gaussian", "both"}:
            if kernel_size is None:
                k = max(15, int(min(roi_w, roi_h) * 0.45) | 1)
            else:
                k = max(3, int(kernel_size) | 1)
            roi = cv2.GaussianBlur(roi, (k, k), 0)

        output[y1:y2, x1:x2] = roi

    return output


class HaarFaceDetector:
    """Lightweight offline OpenCV Haar cascade face detector with graceful unavailability."""

    def __init__(self, cascade_path: str | None = None) -> None:
        self.available: bool = False
        self._classifier: Any = None
        if not hasattr(cv2, "CascadeClassifier"):
            return
        if cascade_path is None:
            cv2_data = getattr(cv2, "data", None)
            haarcascades = (
                getattr(cv2_data, "haarcascades", None)
                if cv2_data is not None
                else None
            )
            if not haarcascades:
                return
            cascade_path = os.path.join(
                haarcascades, "haarcascade_frontalface_default.xml"
            )
        if not os.path.isfile(cascade_path):
            return
        classifier = cv2.CascadeClassifier(cascade_path)
        if classifier is None or classifier.empty():
            return
        self._classifier = classifier
        self.available = True

    def detect(self, frame: np.ndarray) -> list[tuple[float, float, float, float]]:
        """Detect faces in a BGR/gray frame, returning [] when unavailable."""
        if not self.available or self._classifier is None:
            return []
        if frame is None or frame.ndim < 2 or frame.size == 0:
            return []
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        faces = self._classifier.detectMultiScale(
            gray,
            scaleFactor=1.1,
            minNeighbors=4,
            minSize=(20, 20),
        )
        if faces is None or len(faces) == 0:
            return []
        return [
            (float(x), float(y), float(x + w), float(y + h))
            for (x, y, w, h) in faces
            if w > 0 and h > 0
        ]


def anonymize_frame_fail_closed(
    frame: np.ndarray,
    face_bboxes: Sequence[Sequence[int | float]],
    *,
    padding_ratio: float = 0.15,
    force_fallback_blur: bool = False,
) -> np.ndarray:
    """Anonymize face_bboxes with >=0.15 padding, or blur full frame on fail-closed fallback."""
    if frame is None or frame.ndim < 2 or frame.size == 0:
        raise ValueError("frame must be a non-empty image array")

    valid_boxes = [
        b
        for b in face_bboxes
        if len(b) == 4 and float(b[2]) > float(b[0]) and float(b[3]) > float(b[1])
    ]
    if valid_boxes:
        return anonymize_faces(
            frame,
            valid_boxes,
            padding_ratio=max(0.15, float(padding_ratio)),
        )
    if force_fallback_blur:
        h, w = frame.shape[:2]
        k = max(31, int(min(w, h) * 0.25) | 1)
        return cv2.GaussianBlur(frame, (k, k), 0)
    return frame.copy()


@dataclass(slots=True, frozen=True)
class CheckpointDecision:
    """Result of evaluating PPE checklist and OK gesture at a KPP checkpoint."""

    decision: Literal["GRANTED", "DENIED"]
    granted: bool
    missing_ppe: list[str]
    present_ppe: list[str]
    ok_gesture: bool
    reasons: list[str] = field(default_factory=list)


class CheckpointGateEvaluator:
    """Evaluates mandatory PPE checkboxes + OK gesture for KPP checkpoint access."""

    def __init__(
        self,
        required_ppe: Sequence[str] = ("helmet", "vest", "mask"),
        *,
        require_ok_gesture: bool = True,
    ) -> None:
        self.required_ppe = tuple(str(item).strip().lower() for item in required_ppe if str(item).strip())
        if not self.required_ppe:
            raise ValueError("required_ppe must contain at least one PPE item")
        self.require_ok_gesture = require_ok_gesture

    def evaluate(
        self,
        ppe_status: Mapping[str, bool],
        *,
        ok_gesture: bool = False,
    ) -> CheckpointDecision:
        """Return GRANTED only when all required PPE are present and OK gesture is confirmed."""
        normalized = {str(k).strip().lower(): bool(v) for k, v in ppe_status.items()}
        present_ppe = [item for item in self.required_ppe if normalized.get(item, False)]
        missing_ppe = [item for item in self.required_ppe if not normalized.get(item, False)]

        reasons: list[str] = []
        if missing_ppe:
            reasons.append(f"Missing required PPE: {', '.join(missing_ppe)}")
        if self.require_ok_gesture and not ok_gesture:
            reasons.append("OK gesture confirmation is required")

        granted = not missing_ppe and (not self.require_ok_gesture or bool(ok_gesture))
        return CheckpointDecision(
            decision="GRANTED" if granted else "DENIED",
            granted=granted,
            missing_ppe=missing_ppe,
            present_ppe=present_ppe,
            ok_gesture=bool(ok_gesture),
            reasons=reasons,
        )
