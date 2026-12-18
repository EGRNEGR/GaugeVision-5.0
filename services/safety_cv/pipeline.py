"""Unified SafetyPipeline combining core PPE tracking, specialized detectors, face anonymization, VLM verification, and event delivery."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib.util
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Literal, Mapping, Sequence

import cv2
import numpy as np

from shared.schemas import EventEnvelope, EventType, Severity

from .connector import EventConnector, make_event
from .core.consolidator import EventConsolidatorV3
from .core.models import (
    BaseDetector,
    BoundingBox,
    CameraProfile,
    Detection,
    FrameDetections,
    MockDetector,
    TrackedPerson,
    YoloDetector,
)
from .detectors import (
    AlertCandidate,
    CheckpointDecision,
    CheckpointGateEvaluator,
    DangerZone,
    DrowsinessConfig,
    DrowsinessDetector,
    FaceObservation,
    FallDetector,
    FallDetectorConfig,
    FireSmokeDetector,
    FrameQualityResult,
    HaarFaceDetector,
    PolygonZoneChecker,
    PoseObservation,
    VLMVerifier,
    VLMVerifierConfig,
    anonymize_faces,
    anonymize_frame_fail_closed,
    evaluate_frame_quality,
)

logger = logging.getLogger(__name__)

_SAFETY_CV_DIR = Path(__file__).resolve().parent
_DEFAULT_WEIGHTS_DIR = _SAFETY_CV_DIR / "weights"
_DEFAULT_MANIFEST_PATH = _DEFAULT_WEIGHTS_DIR / "weights_manifest.json"
_DEFAULT_CROP_ROOT = _SAFETY_CV_DIR / "data"


def load_weights_manifest(manifest_path: Path | None = None) -> list[dict[str, Any]]:
    """Load and resolve CV weight entries from ``weights/weights_manifest.json``."""
    path = Path(manifest_path) if manifest_path is not None else _DEFAULT_MANIFEST_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read weights manifest %s: %s", path, exc)
        return []

    base_dir = path.parent
    items: list[dict[str, Any]] = []
    for entry in raw.get("weights", []):
        rel = entry.get("relative_path") or entry.get("name", "")
        resolved = (base_dir / rel).resolve()
        exists = resolved.is_file()
        size_mb = (
            round(resolved.stat().st_size / (1024 * 1024), 2)
            if exists
            else entry.get("size_mb")
        )
        items.append(
            {
                "name": entry.get("name", rel),
                "task": entry.get("task", "detect"),
                "path": str(resolved),
                "exists": exists,
                "size_mb": size_mb,
                "source": entry.get("source", "manifest"),
            }
        )

    repo_root = _SAFETY_CV_DIR.parents[1]
    for entry in raw.get("local_discovered", []):
        p_str = entry.get("path", "")
        if p_str:
            raw_path = Path(p_str)
            resolved = (
                raw_path.resolve()
                if raw_path.is_absolute()
                else (repo_root / raw_path).resolve()
            )
        else:
            resolved = Path("")
        exists = bool(p_str) and resolved.is_file()
        items.append(
            {
                "name": entry.get("name", resolved.name),
                "task": entry.get("task", "local"),
                "path": str(resolved) if p_str else "",
                "exists": exists,
                "size_mb": (
                    round(resolved.stat().st_size / (1024 * 1024), 2)
                    if exists
                    else entry.get("size_mb")
                ),
                "source": entry.get("note", "local_discovered"),
            }
        )
    return items


@dataclass(slots=True)
class SafetyPipelineConfig:
    """Configuration for ``SafetyPipeline``."""

    detector_mode: Literal["auto", "yolo", "mock"] = "auto"
    device: str = "cpu"
    weights_detect: Path | None = None
    weights_pose: Path | None = None
    crop_root: Path = _DEFAULT_CROP_ROOT
    default_cameras: tuple[str, ...] = ("cam-01",)
    max_recent_events: int = 500
    max_stored_crops: int = 1000
    save_crops: bool = True

    @classmethod
    def from_env(cls) -> SafetyPipelineConfig:
        mode_raw = os.getenv("SAFETY_CV_DETECTOR_MODE", "auto").strip().lower() or "auto"
        mode: Literal["auto", "yolo", "mock"] = (
            mode_raw if mode_raw in {"auto", "yolo", "mock"} else "auto"  # type: ignore[assignment]
        )
        device = os.getenv("SAFETY_CV_DEVICE", "cpu").strip() or "cpu"
        crop_root = Path(os.getenv("CROP_ROOT", str(_DEFAULT_CROP_ROOT)))

        weights_detect_env = os.getenv("SAFETY_CV_WEIGHTS_DETECT", "").strip()
        weights_pose_env = os.getenv("SAFETY_CV_WEIGHTS_POSE", "").strip()
        manifest = load_weights_manifest()

        detect_path = Path(weights_detect_env) if weights_detect_env else None
        pose_path = Path(weights_pose_env) if weights_pose_env else None
        if detect_path is None:
            for item in manifest:
                if item.get("task") == "detect" and item.get("exists"):
                    detect_path = Path(item["path"])
                    break
        if pose_path is None:
            for item in manifest:
                if item.get("task") == "pose" and item.get("exists"):
                    pose_path = Path(item["path"])
                    break

        cams_raw = os.getenv("SAFETY_CV_CAMERAS", "cam-01")
        default_cameras = tuple(c.strip() for c in cams_raw.split(",") if c.strip()) or ("cam-01",)

        max_stored_crops_raw = os.getenv("SAFETY_MAX_STORED_CROPS", "1000").strip()
        try:
            max_stored_crops = max(1, int(max_stored_crops_raw))
        except ValueError:
            max_stored_crops = 1000

        return cls(
            detector_mode=mode,
            device=device,
            weights_detect=detect_path,
            weights_pose=pose_path,
            crop_root=crop_root,
            default_cameras=default_cameras,
            max_stored_crops=max_stored_crops,
        )


@dataclass(slots=True)
class CameraTelemetry:
    """Live per-camera metrics exported via /api/v1/safety/cameras and /metrics."""

    camera_id: str
    online: bool = True
    fps: float | None = None
    inference_ms: float | None = None
    frames_processed: int = 0
    last_ts: float | None = None
    degraded: bool = False
    degraded_reason: str | None = None


@dataclass(slots=True)
class PipelineResult:
    """Result returned by ``SafetyPipeline.analyze_frame``."""

    camera_id: str
    detector_mode: str
    inference_ms: float
    frame_quality: FrameQualityResult
    events: list[EventEnvelope]
    vlm_verifications: list[dict[str, Any]]
    crop_paths: list[str]
    published_count: int = 0


def _ultralytics_available() -> bool:
    return importlib.util.find_spec("ultralytics") is not None


class SafetyPipeline:
    """Orchestrates all safety_cv detectors, anonymization, VLM gating, and delivery."""

    def __init__(
        self,
        config: SafetyPipelineConfig | None = None,
        *,
        detector: BaseDetector | None = None,
        connector: EventConnector | None = None,
        vlm_verifier: VLMVerifier | None = None,
        fall_detector: FallDetector | None = None,
        drowsiness_detector: DrowsinessDetector | None = None,
        fire_detector: FireSmokeDetector | None = None,
        checkpoint_gate: CheckpointGateEvaluator | None = None,
    ) -> None:
        self.config = config or SafetyPipelineConfig.from_env()
        self.connector = connector
        self.weights_manifest = load_weights_manifest()

        self.ultralytics_available = _ultralytics_available()
        if detector is not None:
            self.detector = detector
            self.active_detector_mode = (
                "yolo" if isinstance(detector, YoloDetector) else "mock"
            )
        else:
            self.detector, self.active_detector_mode = self._init_detector()

        self.consolidator = EventConsolidatorV3()
        self.fall_detector = fall_detector or FallDetector(FallDetectorConfig())
        self.drowsiness_detector = drowsiness_detector or DrowsinessDetector(
            DrowsinessConfig()
        )
        self.fire_detector = fire_detector or FireSmokeDetector()
        self.vlm_verifier = vlm_verifier or VLMVerifier(VLMVerifierConfig.from_env())
        self.checkpoint_gate = checkpoint_gate or CheckpointGateEvaluator()
        self.face_detector = HaarFaceDetector()
        self._pose_model: Any = None
        self._pose_model_attempted: bool = False

        self._zone_checkers: dict[str, PolygonZoneChecker] = {}
        self._cameras: dict[str, CameraTelemetry] = {
            cam_id: CameraTelemetry(camera_id=cam_id, online=True)
            for cam_id in self.config.default_cameras
        }
        self._events: deque[EventEnvelope] = deque(maxlen=self.config.max_recent_events)
        self._event_counts: dict[tuple[str, str], int] = {}

    def _init_detector(self) -> tuple[BaseDetector, str]:
        mode = self.config.detector_mode
        weights = self.config.weights_detect
        if mode in {"auto", "yolo"} and self.ultralytics_available and weights and weights.is_file():
            return YoloDetector(weights, device=self.config.device), "yolo"
        if mode == "yolo":
            logger.warning(
                "Requested yolo detector mode, falling back to MockDetector "
                "(ultralytics=%s, weights=%s)",
                self.ultralytics_available,
                weights,
            )
        return MockDetector(), "mock"

    def set_zones(self, camera_id: str, zones: Sequence[DangerZone | Mapping[str, Any]]) -> None:
        """Configure danger zones for a specific camera."""
        self._zone_checkers[camera_id] = PolygonZoneChecker(zones)

    def _ensure_camera(self, camera_id: str) -> CameraTelemetry:
        cam = self._cameras.get(camera_id)
        if cam is None:
            cam = CameraTelemetry(camera_id=camera_id, online=True)
            self._cameras[camera_id] = cam
        return cam

    @staticmethod
    def _ensure_people(frame_det: FrameDetections) -> FrameDetections:
        """Populate TrackedPerson entries from raw YOLO 'person' detections when absent."""
        if frame_det.people:
            return frame_det
        people = tuple(
            TrackedPerson(track_id=f"trk-{idx + 1}", bbox=det.bbox)
            for idx, det in enumerate(frame_det.detections)
            if det.label == "person"
        )
        if not people:
            return frame_det
        return FrameDetections(
            camera_id=frame_det.camera_id,
            timestamp_s=frame_det.timestamp_s,
            profile=frame_det.profile,
            detections=frame_det.detections,
            people=people,
            available=frame_det.available,
        )

    def _get_pose_model(self) -> Any:
        """Lazily load YOLO pose model only when active_detector_mode == 'yolo'."""
        if self._pose_model_attempted:
            return self._pose_model
        self._pose_model_attempted = True
        if (
            self.active_detector_mode != "yolo"
            or not self.ultralytics_available
            or self.config.weights_pose is None
            or not self.config.weights_pose.is_file()
        ):
            return None
        try:
            from ultralytics import YOLO

            self._pose_model = YOLO(str(self.config.weights_pose))
        except Exception as exc:
            logger.warning("Failed to load YOLO pose model %s: %s", self.config.weights_pose, exc)
            self._pose_model = None
        return self._pose_model

    def _extract_pose_observations(self, frame: np.ndarray, ts_s: float) -> list[PoseObservation]:
        """Extract PoseObservation list from yolo11n-pose keypoints (0=nose, 5/6=shoulders, 11/12=hips)."""
        model = self._get_pose_model()
        if model is None:
            return []
        try:
            results = model.predict(frame, device=self.config.device, verbose=False)
        except Exception as exc:
            logger.warning("YOLO pose inference failed: %s", exc)
            return []

        observations: list[PoseObservation] = []
        for res in results or ():
            keypoints = getattr(res, "keypoints", None)
            boxes = getattr(res, "boxes", None)
            if keypoints is None or getattr(keypoints, "xy", None) is None:
                continue
            xy_tensor = keypoints.xy
            conf_tensor = getattr(keypoints, "conf", None)
            n_people = len(xy_tensor)
            for idx in range(n_people):
                pts = xy_tensor[idx]
                kp_confs = conf_tensor[idx] if conf_tensor is not None else None

                def _kp(k_idx: int) -> tuple[float, float] | None:
                    if k_idx >= len(pts):
                        return None
                    px, py = float(pts[k_idx][0]), float(pts[k_idx][1])
                    if px <= 0.0 and py <= 0.0:
                        return None
                    if kp_confs is not None and float(kp_confs[k_idx]) < 0.25:
                        return None
                    return (px, py)

                bbox: tuple[float, float, float, float] | None = None
                conf = 1.0
                if boxes is not None and getattr(boxes, "xyxy", None) is not None and idx < len(boxes.xyxy):
                    b = boxes.xyxy[idx]
                    bbox = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
                if boxes is not None and getattr(boxes, "conf", None) is not None and idx < len(boxes.conf):
                    conf = float(boxes.conf[idx])

                nose = _kp(0)
                observations.append(
                    PoseObservation(
                        track_id=f"pose-{idx + 1}",
                        timestamp=ts_s,
                        left_shoulder=_kp(5),
                        right_shoulder=_kp(6),
                        left_hip=_kp(11),
                        right_hip=_kp(12),
                        bbox=bbox,
                        confidence=conf,
                        nose=nose,
                        head_center=nose,
                    )
                )
        return observations

    @staticmethod
    def _extract_face_observations(
        frame_det: FrameDetections,
        haar_boxes: Sequence[tuple[float, float, float, float]],
        explicit_faces: Sequence[Sequence[float]] | None,
        ts_s: float,
        profile: CameraProfile,
    ) -> list[FaceObservation]:
        """Auto-extract Profile B FaceObservation objects when caller did not pass face_observations."""
        if profile != CameraProfile.PROFILE_B_CLOSEUP:
            return []
        candidate_boxes: list[tuple[float, float, float, float]] = []
        if explicit_faces:
            for b in explicit_faces:
                if len(b) == 4:
                    candidate_boxes.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
        for b in haar_boxes:
            if len(b) == 4:
                candidate_boxes.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
        for det in frame_det.detections:
            if det.label in {"head", "face"}:
                candidate_boxes.append((det.bbox.x1, det.bbox.y1, det.bbox.x2, det.bbox.y2))
        for person in frame_det.people:
            if person.head is not None:
                candidate_boxes.append(
                    (person.head.x1, person.head.y1, person.head.x2, person.head.y2)
                )
        return [
            FaceObservation(
                track_id=f"face-{idx + 1}",
                timestamp=ts_s,
                face_bbox=box,
                camera_profile="B",
            )
            for idx, box in enumerate(candidate_boxes)
        ]

    @staticmethod
    def _collect_face_boxes(
        frame_det: FrameDetections,
        explicit_faces: Sequence[Sequence[float]] | None,
        face_observations: Sequence[FaceObservation],
        pose_observations: Sequence[PoseObservation] = (),
        haar_boxes: Sequence[Sequence[float]] = (),
    ) -> list[tuple[float, float, float, float]]:
        boxes: list[tuple[float, float, float, float]] = []
        if explicit_faces:
            for b in explicit_faces:
                if len(b) == 4:
                    boxes.append((float(b[0]), float(b[1]), float(b[2]), float(b[3])))
        for obs in face_observations:
            if obs.face_bbox is not None:
                boxes.append(tuple(float(v) for v in obs.face_bbox))  # type: ignore[arg-type]
        for pose in pose_observations:
            bw = 0.0
            bh = 0.0
            if pose.bbox is not None:
                x1, y1, x2, y2 = (float(v) for v in pose.bbox)
                bw = max(0.0, x2 - x1)
                bh = max(0.0, y2 - y1)
                if bw > bh and bw > 0.0 and bh > 0.0:
                    # Horizontal person (e.g. FALL_DETECTED): cover both horizontal ends.
                    boxes.append((x1, y1, x1 + 0.25 * bw, y2))
                    boxes.append((x2 - 0.25 * bw, y1, x2, y2))
            head_pt = pose.head_center or pose.nose
            if head_pt is not None:
                r = max(16.0, 0.15 * max(bw, bh)) if (bw > 0.0 or bh > 0.0) else 24.0
                boxes.append((head_pt[0] - r, head_pt[1] - r, head_pt[0] + r, head_pt[1] + r))
        for person in frame_det.people:
            if person.head is not None:
                boxes.append((person.head.x1, person.head.y1, person.head.x2, person.head.y2))
            else:
                bw = person.bbox.width
                bh = person.bbox.height
                if bw > bh:
                    # Horizontal person: anonymize both horizontal ends.
                    boxes.append(
                        (person.bbox.x1, person.bbox.y1, person.bbox.x1 + 0.25 * bw, person.bbox.y2)
                    )
                    boxes.append(
                        (person.bbox.x2 - 0.25 * bw, person.bbox.y1, person.bbox.x2, person.bbox.y2)
                    )
                else:
                    # Vertical/standing fallback: anonymize top 25% of person bbox.
                    boxes.append(
                        (
                            person.bbox.x1,
                            person.bbox.y1,
                            person.bbox.x2,
                            person.bbox.y1 + 0.25 * bh,
                        )
                    )
        for det in frame_det.detections:
            if det.label in {"head", "face"}:
                boxes.append((det.bbox.x1, det.bbox.y1, det.bbox.x2, det.bbox.y2))
        for hb in haar_boxes:
            if len(hb) == 4:
                boxes.append((float(hb[0]), float(hb[1]), float(hb[2]), float(hb[3])))
        return boxes

    def _enforce_crop_quota(self) -> None:
        """Delete oldest crop files when stored crops exceed config.max_stored_crops."""
        limit = self.config.max_stored_crops
        if limit <= 0:
            return
        crops_dir = self.config.crop_root / "crops"
        if not crops_dir.is_dir():
            return
        files = [p for p in crops_dir.rglob("*") if p.is_file()]
        if len(files) <= limit:
            return
        files.sort(key=lambda p: (p.stat().st_mtime_ns, str(p)))
        excess = len(files) - limit
        for old_file in files[:excess]:
            try:
                old_file.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to remove old crop %s: %s", old_file, exc)

    def _save_anonymized_crop(
        self,
        frame: np.ndarray,
        camera_id: str,
        event_id: str,
        face_boxes: Sequence[Sequence[float]],
        *,
        already_anonymized: bool = False,
    ) -> str | None:
        if not self.config.save_crops or frame is None or frame.size == 0:
            return None
        if already_anonymized:
            safe_frame = frame
        else:
            safe_frame = anonymize_frame_fail_closed(
                frame,
                face_boxes,
                padding_ratio=0.15,
                force_fallback_blur=not bool(face_boxes),
            )
        rel_path = f"crops/{camera_id}/{event_id}.jpg"
        dest = self.config.crop_root / "crops" / camera_id / f"{event_id}.jpg"
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, encoded = cv2.imencode(".jpg", safe_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if not ok:
            return None
        dest.write_bytes(encoded.tobytes())
        self._enforce_crop_quota()
        return rel_path

    def _record_event(self, event: EventEnvelope) -> None:
        self._events.appendleft(event)
        key = (event.camera_id, event.event_type.value)
        self._event_counts[key] = self._event_counts.get(key, 0) + 1

    async def analyze_frame(
        self,
        frame: np.ndarray,
        *,
        camera_id: str = "cam-01",
        timestamp_s: float | None = None,
        profile: CameraProfile = CameraProfile.PROFILE_A_OVERVIEW,
        zones: Sequence[DangerZone | Mapping[str, Any]] | None = None,
        pose_observations: Sequence[PoseObservation] = (),
        face_observations: Sequence[FaceObservation] = (),
        face_bboxes: Sequence[Sequence[float]] | None = None,
        yolo_fire_detections: Sequence[Mapping[str, Any]] | None = None,
        run_ppe_detector: bool = True,
        run_fire_detector: bool = True,
    ) -> PipelineResult:
        """Analyze one BGR frame through quality gate, CV detectors, face blur, VLM, and connector."""
        t0 = time.perf_counter()
        ts_s = float(timestamp_s if timestamp_s is not None else time.time())
        ts_dt = datetime.now(timezone.utc)
        cam = self._ensure_camera(camera_id)

        if zones is not None:
            self.set_zones(camera_id, zones)

        quality = evaluate_frame_quality(frame)
        candidates: list[tuple[EventType, dict[str, Any], float, Severity | None]] = []
        frame_det = FrameDetections(camera_id=camera_id, timestamp_s=ts_s, profile=profile)
        effective_poses: Sequence[PoseObservation] = pose_observations
        effective_faces: Sequence[FaceObservation] = face_observations
        haar_boxes: list[tuple[float, float, float, float]] = []

        if not quality.ok:
            cam.degraded = True
            cam.degraded_reason = quality.reason
            candidates.append(
                (
                    EventType.LOW_LIGHT_DEGRADED,
                    {"reason": quality.reason or "low_light_degraded"},
                    0.95,
                    Severity.WARNING,
                )
            )
        else:
            cam.degraded = False
            cam.degraded_reason = None

            # 1. Core object/PPE detection + EventConsolidatorV3
            if run_ppe_detector:
                raw_det = self.detector.detect(
                    frame, camera_id=camera_id, timestamp_s=ts_s, profile=profile
                )
                frame_det = self._ensure_people(raw_det)
                for violation in self.consolidator.update(frame_det):
                    candidates.append(
                        (
                            violation.event_type,
                            {"track_id": violation.track_id},
                            0.85,
                            Severity.WARNING,
                        )
                    )

            # 2. Polygonal danger zones
            checker = self._zone_checkers.get(camera_id)
            if checker is not None and frame_det.people:
                for person in frame_det.people:
                    bbox_tuple = (
                        person.bbox.x1,
                        person.bbox.y1,
                        person.bbox.x2,
                        person.bbox.y2,
                    )
                    for z_ev in checker.check_person(
                        bbox_tuple,
                        track_id=person.track_id,
                        confidence=0.90,
                        frame_shape=frame.shape,
                    ):
                        candidates.append(
                            (
                                EventType.ZONE_INTRUSION,
                                z_ev.to_event_payload(),
                                z_ev.confidence,
                                Severity.CRITICAL,
                            )
                        )

            # 3. 3-factor fall detection
            if not pose_observations:
                effective_poses = self._extract_pose_observations(frame, ts_s)
            for pose in effective_poses:
                fall_res = self.fall_detector.update(pose)
                if fall_res.event_type == "FALL_DETECTED":
                    candidates.append(
                        (
                            EventType.FALL_DETECTED,
                            {"track_id": fall_res.track_id},
                            fall_res.confidence,
                            Severity.CRITICAL,
                        )
                    )

            # 4. Profile B drowsiness monitoring
            haar_boxes = self.face_detector.detect(frame)
            if not face_observations and profile == CameraProfile.PROFILE_B_CLOSEUP:
                effective_faces = self._extract_face_observations(
                    frame_det, haar_boxes, face_bboxes, ts_s, profile
                )
            for face_obs in effective_faces:
                drowsy_res = self.drowsiness_detector.process(frame, face_obs)
                if drowsy_res.event_type == "DROWSINESS_ALERT":
                    candidates.append(
                        (
                            EventType.DROWSINESS_ALERT,
                            {"track_id": drowsy_res.track_id},
                            drowsy_res.confidence,
                            Severity.CRITICAL,
                        )
                    )

            # 5. Fire & smoke detection
            if run_fire_detector:
                fire_ev = self.fire_detector.detect(
                    frame, yolo_detections=yolo_fire_detections
                )
                if fire_ev is not None:
                    candidates.append(
                        (
                            EventType.FIRE_SMOKE,
                            fire_ev.to_event_payload(),
                            fire_ev.confidence,
                            Severity.CRITICAL,
                        )
                    )

        # Mandatory face anonymization STRICTLY BEFORE VLM verification and crop saving
        face_boxes = self._collect_face_boxes(
            frame_det,
            face_bboxes,
            effective_faces,
            pose_observations=effective_poses,
            haar_boxes=haar_boxes,
        )
        candidate_types = {ev_type for ev_type, _, _, _ in candidates}
        force_fallback_blur = (not face_boxes) and (
            not quality.ok
            or not self.face_detector.available
            or not run_ppe_detector
            or not frame_det.available
            or bool(
                candidate_types
                & {
                    EventType.FALL_DETECTED,
                    EventType.FIRE_SMOKE,
                    EventType.LOW_LIGHT_DEGRADED,
                }
            )
        )
        safe_frame = anonymize_frame_fail_closed(
            frame,
            face_boxes,
            padding_ratio=0.15,
            force_fallback_blur=force_fallback_blur,
        )
        emitted_events: list[EventEnvelope] = []
        vlm_verifications: list[dict[str, Any]] = []
        crop_paths: list[str] = []
        published_count = 0

        for ev_type, payload, conf, sev in candidates:
            if ev_type != EventType.LOW_LIGHT_DEGRADED:
                ver = await self.vlm_verifier.verify(
                    AlertCandidate(
                        event_type=ev_type.value,
                        confidence=conf,
                        camera_id=camera_id,
                        payload=payload,
                        frame=safe_frame,
                    )
                )
                vlm_verifications.append(
                    {
                        "event_type": ev_type.value,
                        "confirmed": ver.confirmed,
                        "decision": ver.decision,
                        "vlm_called": ver.vlm_called,
                        "verified_confidence": ver.verified_confidence,
                        "reason": ver.reason,
                    }
                )
                if not ver.confirmed:
                    continue
                final_conf = ver.verified_confidence
            else:
                final_conf = conf

            envelope = make_event(
                ev_type,
                camera_id,
                payload,
                timestamp=ts_dt,
                severity=sev,
                confidence=final_conf,
                crop_path=None,
            )
            crop_rel = self._save_anonymized_crop(
                safe_frame,
                camera_id,
                envelope.event_id,
                face_boxes,
                already_anonymized=True,
            )
            if crop_rel is not None:
                envelope = envelope.model_copy(update={"crop_path": crop_rel})
                crop_paths.append(crop_rel)

            self._record_event(envelope)
            emitted_events.append(envelope)

            if self.connector is not None:
                if await self.connector.publish(envelope):
                    published_count += 1

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if cam.last_ts is not None and (ts_s - cam.last_ts) > 1e-4:
            cam.fps = round(min(120.0, 1.0 / (ts_s - cam.last_ts)), 2)
        elif elapsed_ms > 0:
            cam.fps = round(min(120.0, 1000.0 / elapsed_ms), 2)
        cam.inference_ms = elapsed_ms
        cam.frames_processed += 1
        cam.last_ts = ts_s

        return PipelineResult(
            camera_id=camera_id,
            detector_mode=self.active_detector_mode,
            inference_ms=elapsed_ms,
            frame_quality=quality,
            events=emitted_events,
            vlm_verifications=vlm_verifications,
            crop_paths=crop_paths,
            published_count=published_count,
        )

    def evaluate_checkpoint(
        self,
        ppe_status: Mapping[str, bool],
        *,
        ok_gesture: bool = False,
    ) -> CheckpointDecision:
        """Evaluate mandatory PPE + OK gesture at a KPP checkpoint."""
        return self.checkpoint_gate.evaluate(ppe_status, ok_gesture=ok_gesture)

    def list_cameras(self) -> list[dict[str, Any]]:
        """Return camera telemetry matching gateway SafetyCamera schema."""
        return [
            {
                "camera_id": cam.camera_id,
                "online": cam.online,
                "fps": cam.fps,
                "inference_ms": cam.inference_ms,
            }
            for cam in self._cameras.values()
        ]

    def list_events(
        self,
        *,
        camera_id: str | None = None,
        event_type: str | None = None,
        severity: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return recent safety events newest-first matching EventEnvelope."""
        results: list[dict[str, Any]] = []
        for ev in self._events:
            if camera_id and ev.camera_id != camera_id:
                continue
            if event_type and ev.event_type.value != event_type:
                continue
            if severity and ev.severity.value != severity:
                continue
            if status and ev.status.value != status:
                continue
            results.append(ev.model_dump(mode="json"))
            if len(results) >= limit:
                break
        return results

    def health_status(self) -> dict[str, Any]:
        """Return service readiness, active detector mode, and weights inventory."""
        return {
            "status": "ok",
            "service": "safety_cv",
            "detector_mode": self.active_detector_mode,
            "device": self.config.device,
            "ultralytics_available": self.ultralytics_available,
            "weights": self.weights_manifest,
            "cameras_count": len(self._cameras),
            "events_cached": len(self._events),
        }

    def render_prometheus_metrics(self) -> str:
        """Render Prometheus / OpenMetrics text exposition."""
        lines: list[str] = [
            "# HELP safety_cv_fps Current per-camera processing FPS.",
            "# TYPE safety_cv_fps gauge",
        ]
        for cam in self._cameras.values():
            fps_val = cam.fps if cam.fps is not None else 0.0
            lines.append(f'safety_cv_fps{{camera_id="{cam.camera_id}"}} {fps_val:.3f}')

        lines.extend(
            [
                "# HELP safety_cv_events_total Total safety events emitted by camera and type.",
                "# TYPE safety_cv_events_total counter",
            ]
        )
        for (cam_id, ev_type), count in sorted(self._event_counts.items()):
            lines.append(
                f'safety_cv_events_total{{camera_id="{cam_id}",event_type="{ev_type}"}} {count}'
            )

        degraded_count = sum(1 for cam in self._cameras.values() if cam.degraded)
        lines.extend(
            [
                "# HELP safety_cv_degraded_cameras Number of cameras currently in LOW_LIGHT_DEGRADED state.",
                "# TYPE safety_cv_degraded_cameras gauge",
                f"safety_cv_degraded_cameras {degraded_count}",
            ]
        )
        return "\n".join(lines) + "\n"
