"""Associate PPE detections with tracked people and sample moving frames."""

from dataclasses import dataclass
from math import isfinite

import cv2
from numpy import ndarray

from .models import BoundingBox, CameraProfile, Detection, FrameDetections


@dataclass(frozen=True, slots=True)
class PPEBinding:
    track_id: str
    helmet: Detection | None
    vest: Detection | None


def _body_region(box: BoundingBox, *, top: float, bottom: float, inset: float) -> BoundingBox:
    return BoundingBox(
        box.x1 + inset * box.width,
        box.y1 + top * box.height,
        box.x2 - inset * box.width,
        box.y1 + bottom * box.height,
    )


def _assign(
    regions: dict[str, BoundingBox], detections: tuple[Detection, ...], label: str
) -> dict[str, Detection]:
    """Match each item to at most one person by coverage, then center distance."""
    candidates = []
    for index, item in enumerate(detections):
        if item.label != label:
            continue
        x, y = item.bbox.center
        for track_id, region in regions.items():
            coverage = item.bbox.coverage(region)
            if coverage < 0.5:
                continue
            center_x, center_y = region.center
            distance = ((x - center_x) / region.width) ** 2 + ((y - center_y) / region.height) ** 2
            candidates.append((-coverage, distance, -item.confidence, track_id, index))

    matches = {}
    used = set()
    for _, _, _, track_id, index in sorted(candidates):
        if track_id not in matches and index not in used:
            matches[track_id] = detections[index]
            used.add(index)
    return matches


def bind_ppe(frame: FrameDetections) -> tuple[PPEBinding, ...]:
    if not frame.available:
        return ()

    closeup = frame.profile == CameraProfile.PROFILE_B_CLOSEUP
    head_regions = {
        person.track_id: _body_region(person.bbox, top=-0.07, bottom=0.40 if closeup else 0.30, inset=0.15)
        for person in frame.people
    }
    detected_heads = _assign(head_regions, frame.detections, "head")
    for person in frame.people:
        track_id = person.track_id
        head = person.head
        if head is None and track_id in detected_heads:
            head = detected_heads[track_id].bbox
        if head is not None:
            head_regions[track_id] = _body_region(head, top=-0.45, bottom=1.0, inset=-0.12)

    torso_regions = {
        person.track_id: _body_region(person.bbox, top=0.20, bottom=0.90 if closeup else 0.67, inset=0.04)
        for person in frame.people
    }
    helmets = _assign(head_regions, frame.detections, "hardhat")
    vests = _assign(torso_regions, frame.detections, "vest")
    return tuple(
        PPEBinding(person.track_id, helmets.get(person.track_id), vests.get(person.track_id))
        for person in frame.people
    )


class MotionSampler:
    """Use one sampler per camera. Periodic samples keep stationary people visible."""

    def __init__(self, *, min_mean_diff: float = 2.0, max_skip_s: float = 0.5) -> None:
        if not 0 < min_mean_diff <= 255 or not isfinite(max_skip_s) or max_skip_s <= 0:
            raise ValueError("Invalid motion sampler threshold or interval")
        self.min_mean_diff = min_mean_diff
        self.max_skip_s = max_skip_s
        self._reference: ndarray | None = None
        self._last_sample: float = 0.0

    def should_sample(self, image: ndarray, timestamp_s: float) -> bool:
        if not isfinite(timestamp_s):
            raise ValueError("Frame timestamp must be finite")
        thumbnail = cv2.resize(image, (96, 64), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(thumbnail, cv2.COLOR_BGR2GRAY) if thumbnail.ndim == 3 else thumbnail
        interval = timestamp_s - self._last_sample
        if (
            self._reference is None
            or interval < 0
            or interval >= self.max_skip_s
            or cv2.mean(cv2.absdiff(gray, self._reference))[0] >= self.min_mean_diff
        ):
            self._reference = gray
            self._last_sample = timestamp_s
            return True
        return False
