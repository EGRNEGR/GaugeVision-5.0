"""Three-factor fall detector for safety_cv (T-12).

Detects human falls strictly when all three physical factors hold:
1. Rapid downward vertical velocity of the upper torso / shoulders.
2. Near-horizontal torso orientation (via shoulder-hip keypoints or bbox fallback).
3. Post-fall immobility sustained for ``immobility_threshold_s`` (default 3.0 s,
   typically 3.0-5.0 s).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import uuid

Point2D = tuple[float, float]
BBox = tuple[float, float, float, float]


def _format_utc_rfc3339(ts: float) -> str:
    """Format a POSIX timestamp in seconds as UTC RFC 3339 with trailing Z."""
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _mean_point(points: list[Point2D]) -> Point2D | None:
    if not points:
        return None
    sx = sum(p[0] for p in points) / len(points)
    sy = sum(p[1] for p in points) / len(points)
    return (sx, sy)


@dataclass(slots=True)
class FallDetectorConfig:
    """Configuration thresholds for the 3-factor fall detector."""

    velocity_threshold_px_per_s: float = 180.0
    horizontal_angle_deg: float = 35.0
    horizontal_exit_angle_deg: float = 45.0
    immobility_threshold_s: float = 3.0
    immobility_max_displacement_px: float = 18.0
    impact_latch_window_s: float = 2.0
    alert_cooldown_s: float = 30.0

    def __post_init__(self) -> None:
        if self.velocity_threshold_px_per_s <= 0:
            raise ValueError("velocity_threshold_px_per_s must be > 0")
        if not (0.0 < self.horizontal_angle_deg < 90.0):
            raise ValueError("horizontal_angle_deg must be in (0, 90)")
        if self.horizontal_exit_angle_deg < self.horizontal_angle_deg:
            raise ValueError("horizontal_exit_angle_deg must be >= horizontal_angle_deg")
        if self.immobility_threshold_s <= 0:
            raise ValueError("immobility_threshold_s must be > 0")
        if self.immobility_max_displacement_px < 0:
            raise ValueError("immobility_max_displacement_px must be >= 0")
        if self.impact_latch_window_s <= 0:
            raise ValueError("impact_latch_window_s must be > 0")
        if self.alert_cooldown_s < 0:
            raise ValueError("alert_cooldown_s must be >= 0")


@dataclass(slots=True)
class PoseObservation:
    """Single-frame tracked person observation."""

    track_id: str
    timestamp: float
    left_shoulder: Point2D | None = None
    right_shoulder: Point2D | None = None
    left_hip: Point2D | None = None
    right_hip: Point2D | None = None
    shoulder_center: Point2D | None = None
    hip_center: Point2D | None = None
    bbox: BBox | None = None
    confidence: float = 1.0
    nose: Point2D | None = None
    head_center: Point2D | None = None


@dataclass(slots=True)
class FallDetectionResult:
    """Output of a single ``FallDetector.update`` evaluation."""

    track_id: str
    timestamp: float
    status: str
    event_type: str | None
    fall_detected: bool
    vertical_velocity_px_per_s: float
    peak_velocity_px_per_s: float
    torso_angle_deg: float | None
    immobility_duration_s: float
    factor_velocity: bool
    factor_horizontal: bool
    factor_immobility: bool
    confidence: float
    used_fallback_bbox: bool

    def to_event_envelope(
        self,
        camera_id: str,
        crop_path: str | None = None,
        event_id: str | None = None,
        timestamp_iso: str | None = None,
    ) -> dict[str, object] | None:
        """Build a CONTRACTS.md v1 EventEnvelope dict when FALL_DETECTED fires."""
        if self.event_type != "FALL_DETECTED":
            return None
        return {
            "event_id": event_id or str(uuid.uuid4()),
            "timestamp": timestamp_iso or _format_utc_rfc3339(self.timestamp),
            "source": "safety_cv",
            "camera_id": camera_id,
            "event_type": "FALL_DETECTED",
            "severity": "critical",
            "status": "new",
            "confidence": max(0.0, min(1.0, float(self.confidence))),
            "crop_path": crop_path,
            "payload": {
                "track_id": self.track_id,
                "vertical_velocity_px_per_s": round(self.peak_velocity_px_per_s, 2),
                "torso_angle_deg": (
                    round(self.torso_angle_deg, 2)
                    if self.torso_angle_deg is not None
                    else None
                ),
                "immobility_duration_s": round(self.immobility_duration_s, 3),
            },
        }


@dataclass(slots=True)
class _TrackFallState:
    last_ts: float | None = None
    prev_upper_y: float | None = None
    rapid_drop_ts: float | None = None
    peak_velocity_px_per_s: float = 0.0
    in_horizontal_watch: bool = False
    anchor_center: Point2D | None = None
    immobility_start_ts: float | None = None
    alerted: bool = False
    last_alert_ts: float | None = None


def _extract_torso_geometry(
    obs: PoseObservation,
) -> tuple[float | None, Point2D | None, float | None, bool]:
    """Return (upper_y, torso_center, torso_angle_deg, used_fallback_bbox)."""
    shoulder = obs.shoulder_center
    if shoulder is None:
        shoulders = [p for p in (obs.left_shoulder, obs.right_shoulder) if p is not None]
        shoulder = _mean_point(shoulders)

    hip = obs.hip_center
    if hip is None:
        hips = [p for p in (obs.left_hip, obs.right_hip) if p is not None]
        hip = _mean_point(hips)

    if shoulder is not None and hip is not None:
        sx, sy = shoulder
        hx, hy = hip
        angle = math.degrees(math.atan2(abs(hy - sy), abs(hx - sx)))
        center = ((sx + hx) * 0.5, (sy + hy) * 0.5)
        return sy, center, angle, False

    if obs.bbox is not None:
        x1, y1, x2, y2 = obs.bbox
        w = max(0.0, x2 - x1)
        h = max(0.0, y2 - y1)
        if w > 0.0 or h > 0.0:
            angle = math.degrees(math.atan2(h, w))
            upper_y = y1 + 0.2 * h
            center = ((x1 + x2) * 0.5, (y1 + y2) * 0.5)
            return upper_y, center, angle, True

    return None, None, None, False


class FallDetector:
    """Stateful per-track 3-factor fall detector."""

    def __init__(self, config: FallDetectorConfig | None = None) -> None:
        self.config = config or FallDetectorConfig()
        self._tracks: dict[str, _TrackFallState] = {}

    def reset(self) -> None:
        """Clear all tracked state."""
        self._tracks.clear()

    def reset_track(self, track_id: str) -> None:
        """Clear state for a single track."""
        self._tracks.pop(track_id, None)

    def prune_stale_tracks(self, now_ts: float, max_age_s: float = 30.0) -> list[str]:
        """Remove tracks that have not been updated within ``max_age_s``."""
        stale = [
            tid
            for tid, st in self._tracks.items()
            if st.last_ts is not None and (now_ts - st.last_ts) > max_age_s
        ]
        for tid in stale:
            del self._tracks[tid]
        return stale

    def update(self, obs: PoseObservation) -> FallDetectionResult:
        """Process one pose observation and evaluate all 3 fall factors."""
        cfg = self.config
        st = self._tracks.setdefault(obs.track_id, _TrackFallState())
        ts = float(obs.timestamp)

        upper_y, torso_center, torso_angle_deg, used_fallback = _extract_torso_geometry(obs)

        # Factor 1: downward vertical velocity of upper torso / shoulders.
        vertical_velocity = 0.0
        if (
            upper_y is not None
            and st.prev_upper_y is not None
            and st.last_ts is not None
        ):
            dt = ts - st.last_ts
            if dt > 1e-4:
                vertical_velocity = (upper_y - st.prev_upper_y) / dt
                if vertical_velocity >= cfg.velocity_threshold_px_per_s:
                    st.rapid_drop_ts = ts
                    st.peak_velocity_px_per_s = max(
                        st.peak_velocity_px_per_s, vertical_velocity
                    )

        if upper_y is not None:
            st.prev_upper_y = upper_y
        st.last_ts = ts

        # Factor 2: near-horizontal torso angle with hysteresis.
        factor_horizontal = False
        if torso_angle_deg is not None:
            threshold_deg = (
                cfg.horizontal_exit_angle_deg
                if st.in_horizontal_watch
                else cfg.horizontal_angle_deg
            )
            factor_horizontal = torso_angle_deg <= threshold_deg

        # Factor 1 remains latched while horizontal watch is active (entered from a drop)
        # or within impact_latch_window_s of the rapid drop.
        drop_recent = (
            st.rapid_drop_ts is not None
            and (ts - st.rapid_drop_ts) <= cfg.impact_latch_window_s
        )
        factor_velocity = st.in_horizontal_watch or drop_recent

        # Factor 3: immobility timer starts ONLY when both Factor 1 and Factor 2 hold.
        immobility_duration_s = 0.0
        if factor_horizontal and factor_velocity and torso_center is not None:
            if not st.in_horizontal_watch:
                st.in_horizontal_watch = True
                st.anchor_center = torso_center
                st.immobility_start_ts = ts
            else:
                assert st.anchor_center is not None
                assert st.immobility_start_ts is not None
                drift = math.hypot(
                    torso_center[0] - st.anchor_center[0],
                    torso_center[1] - st.anchor_center[1],
                )
                if drift > cfg.immobility_max_displacement_px:
                    st.anchor_center = torso_center
                    st.immobility_start_ts = ts
                else:
                    immobility_duration_s = max(0.0, ts - st.immobility_start_ts)
        else:
            # Person is upright / moving out of horizontal pose -> reset fall episode.
            st.in_horizontal_watch = False
            st.anchor_center = None
            st.immobility_start_ts = None
            st.alerted = False
            if not drop_recent:
                st.peak_velocity_px_per_s = 0.0

        factor_immobility = immobility_duration_s >= cfg.immobility_threshold_s
        all_three = factor_velocity and factor_horizontal and factor_immobility

        event_type: str | None = None
        if all_three:
            cooldown_elapsed = (
                st.last_alert_ts is None
                or (ts - st.last_alert_ts) >= cfg.alert_cooldown_s
            )
            if not st.alerted or cooldown_elapsed:
                event_type = "FALL_DETECTED"
                st.alerted = True
                st.last_alert_ts = ts
            status = "FALL_DETECTED"
        elif st.in_horizontal_watch:
            status = "IMMOBILE_WATCH"
        elif factor_velocity:
            status = "FALL_CANDIDATE"
        else:
            status = "NORMAL"

        return FallDetectionResult(
            track_id=obs.track_id,
            timestamp=ts,
            status=status,
            event_type=event_type,
            fall_detected=all_three,
            vertical_velocity_px_per_s=vertical_velocity,
            peak_velocity_px_per_s=st.peak_velocity_px_per_s,
            torso_angle_deg=torso_angle_deg,
            immobility_duration_s=immobility_duration_s,
            factor_velocity=factor_velocity,
            factor_horizontal=factor_horizontal,
            factor_immobility=factor_immobility,
            confidence=max(0.0, min(1.0, float(obs.confidence))),
            used_fallback_bbox=used_fallback,
        )
