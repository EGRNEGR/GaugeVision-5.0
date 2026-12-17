"""Frame and detection types shared by the safety detector and its consumers."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from numpy import ndarray


logger = logging.getLogger(__name__)


class CameraProfile(StrEnum):
    PROFILE_A_OVERVIEW = "PROFILE_A_OVERVIEW"
    PROFILE_B_CLOSEUP = "PROFILE_B_CLOSEUP"


@dataclass(frozen=True, slots=True)
class BoundingBox:
    """Pixel coordinates in xyxy order."""

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        if not all(isfinite(value) for value in (self.x1, self.y1, self.x2, self.y2)):
            raise ValueError("Bounding box coordinates must be finite")
        if self.x1 >= self.x2 or self.y1 >= self.y2:
            raise ValueError("Bounding box must have positive area")

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def center(self) -> tuple[float, float]:
        return (self.x1 + self.width / 2, self.y1 + self.height / 2)

    def coverage(self, region: BoundingBox) -> float:
        """Fraction of this box inside region."""
        width = max(0.0, min(self.x2, region.x2) - max(self.x1, region.x1))
        height = max(0.0, min(self.y2, region.y2) - max(self.y1, region.y1))
        return width * height / (self.width * self.height)


@dataclass(frozen=True, slots=True)
class Detection:
    label: str
    bbox: BoundingBox
    confidence: float

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 1:
            raise ValueError("Detection confidence must be in [0, 1]")


@dataclass(frozen=True, slots=True)
class TrackedPerson:
    track_id: str
    bbox: BoundingBox
    head: BoundingBox | None = None


@dataclass(frozen=True, slots=True)
class FrameDetections:
    """One analyzed frame. timestamp_s is monotonic capture time within a camera."""

    camera_id: str
    timestamp_s: float
    profile: CameraProfile = CameraProfile.PROFILE_A_OVERVIEW
    detections: tuple[Detection, ...] = ()
    people: tuple[TrackedPerson, ...] = ()
    available: bool = True

    def __post_init__(self) -> None:
        if not isfinite(self.timestamp_s):
            raise ValueError("Frame timestamp must be finite")


class BaseDetector(ABC):
    @abstractmethod
    def detect(
        self,
        image: ndarray,
        *,
        camera_id: str,
        timestamp_s: float,
        profile: CameraProfile = CameraProfile.PROFILE_A_OVERVIEW,
    ) -> FrameDetections:
        """Return frame-local detections. A tracker can attach stable person IDs."""


class MockDetector(BaseDetector):
    """Fixed synthetic person and configurable PPE, scaled to the input image."""

    def __init__(self, *, helmet: bool = True, vest: bool = True, track_id: str = "mock-1") -> None:
        self.helmet = helmet
        self.vest = vest
        self.track_id = track_id

    def detect(
        self,
        image: ndarray,
        *,
        camera_id: str,
        timestamp_s: float,
        profile: CameraProfile = CameraProfile.PROFILE_A_OVERVIEW,
    ) -> FrameDetections:
        height, width = image.shape[:2]
        body = BoundingBox(0.30 * width, 0.10 * height, 0.70 * width, 0.95 * height)
        head = BoundingBox(0.43 * width, 0.10 * height, 0.57 * width, 0.26 * height)
        detections = [Detection("person", body, 0.99), Detection("head", head, 0.98)]
        if self.helmet:
            helmet = BoundingBox(0.43 * width, 0.08 * height, 0.57 * width, 0.17 * height)
            detections.append(Detection("hardhat", helmet, 0.96))
        if self.vest:
            vest = BoundingBox(0.34 * width, 0.29 * height, 0.66 * width, 0.53 * height)
            detections.append(Detection("vest", vest, 0.97))
        return FrameDetections(
            camera_id, timestamp_s, profile, tuple(detections), (TrackedPerson(self.track_id, body, head),)
        )


_LABEL_ALIASES = {"helmet": "hardhat", "hard_hat": "hardhat", "safety_vest": "vest"}


class YoloDetector(BaseDetector):
    """Optional local inference. Attach tracked people to its results before PPE binding."""

    def __init__(self, weights: str | Path, *, device: str | None = None) -> None:
        self.weights = Path(weights).resolve()
        self.device = device
        self._model = None
        self._missing_dependency = False

    def _load_model(self):
        if self._model is None and self.weights.is_file() and not self._missing_dependency:
            try:
                from ultralytics import YOLO
            except ImportError:
                logger.warning("Ultralytics is unavailable, YOLO detection disabled")
                self._missing_dependency = True
                return None
            try:
                self._model = YOLO(str(self.weights), task="detect")
            except FileNotFoundError:
                return None
        return self._model

    def detect(
        self,
        image: ndarray,
        *,
        camera_id: str,
        timestamp_s: float,
        profile: CameraProfile = CameraProfile.PROFILE_A_OVERVIEW,
    ) -> FrameDetections:
        model = self._load_model()
        if model is None:
            return FrameDetections(camera_id, timestamp_s, profile, available=False)

        detections = []
        for result in model.predict(image, device=self.device, verbose=False, save=False):
            if result.boxes is None:
                continue
            boxes = result.boxes.cpu().numpy()
            for coords, confidence, class_id in zip(boxes.xyxy, boxes.conf, boxes.cls, strict=True):
                x1, y1, x2, y2 = map(float, coords)
                if x2 <= x1 or y2 <= y1:
                    continue
                name = result.names[int(class_id)].strip().lower().replace("-", "_").replace(" ", "_")
                label = _LABEL_ALIASES.get(name, name)
                detections.append(Detection(label, BoundingBox(x1, y1, x2, y2), float(confidence)))
        return FrameDetections(camera_id, timestamp_s, profile, tuple(detections))
