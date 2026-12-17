"""Confirm PPE violations from a rolling history of analyzed frames."""

from collections import deque
from dataclasses import dataclass, field

from shared.schemas import EventType

from .models import FrameDetections
from .ppe_binding import bind_ppe


@dataclass(frozen=True, slots=True)
class PPEViolation:
    camera_id: str
    track_id: str
    event_type: EventType
    timestamp_s: float


@dataclass(frozen=True, slots=True)
class _Observation:
    timestamp_s: float
    missing: frozenset[EventType]


@dataclass(slots=True)
class _CameraState:
    last_frame: float | None = None
    tracks: dict[str, deque[_Observation]] = field(default_factory=dict)
    cooldown: dict[tuple[str, EventType], float] = field(default_factory=dict)


class EventConsolidatorV3:
    """Require 60% supporting samples in 3 s, with at least 2 s of evidence.

    Only analyzed frames where the track is visible count. A break in observations
    resets the evidence but preserves the per-camera, per-track, per-type cooldown.
    """

    def __init__(self) -> None:
        self._cameras: dict[str, _CameraState] = {}
        self.window_s = 3.0
        self.min_span_s = 2.0
        self.max_gap_s = 1.5
        self.cooldown_s = 60.0

    def update(self, frame: FrameDetections) -> list[PPEViolation]:
        now = frame.timestamp_s
        state = self._cameras.setdefault(frame.camera_id, _CameraState())
        if state.last_frame is not None and now <= state.last_frame:
            return []
        state.last_frame = now

        for key, until in tuple(state.cooldown.items()):
            if until <= now:
                del state.cooldown[key]
        for track_id, history in tuple(state.tracks.items()):
            if now - history[-1].timestamp_s > self.max_gap_s:
                del state.tracks[track_id]

        if not frame.available:
            state.tracks.clear()
            return []

        confirmed = []
        seen = set()
        for person in bind_ppe(frame):
            track_id = person.track_id
            if track_id in seen:
                continue
            seen.add(track_id)
            missing = frozenset(
                event_type
                for event_type, item in ((EventType.NO_HELMET, person.helmet), (EventType.NO_VEST, person.vest))
                if item is None
            )
            history = state.tracks.setdefault(track_id, deque())
            history.append(_Observation(now, missing))
            while history[0].timestamp_s < now - self.window_s:
                history.popleft()
            if len(history) < 3 or now - history[0].timestamp_s < self.min_span_s:
                continue

            for event_type in sorted(missing):
                key = (track_id, event_type)
                if key in state.cooldown:
                    continue
                supporting = sum(event_type in observation.missing for observation in history)
                if 5 * supporting >= 3 * len(history):
                    confirmed.append(PPEViolation(frame.camera_id, track_id, event_type, now))
                    state.cooldown[key] = now + self.cooldown_s
        return confirmed
