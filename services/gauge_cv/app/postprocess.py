"""
GaugeVision 5.0 (T-04) — Физический пост-процессинг показаний (PreValue + MaxRateValue).

Отсеивает одиночные выбросы (блики, рука обходчика, случайные срывы стрелки)
по ограничению максимальной скорости изменения `max_delta_per_sec` и подтверждает
реальный устойчивый скачок только при сохранении нового уровня за 3–5
последовательных кадров (по умолчанию 4).
"""
from __future__ import annotations

import math
import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from . import config as app_config

STATUS_OK = "OK"
STATUS_CONFIRMED_JUMP = "CONFIRMED_JUMP"
STATUS_REJECTED_RATE = "REJECTED_RATE"
STATUS_OCCLUDED = "OCCLUDED"
STATUS_INVALID = "INVALID"

OCCLUSION_REASONS: frozenset[str] = frozenset({
    "partial_occlusion",
    "occluded",
    "severe_glare",
    "unreadable_dial",
    "scale_not_visible",
})


@dataclass(frozen=True)
class PhysicalFilterConfig:
    """Конфигурация физического фильтра выбросов и подтверждения скачка."""

    max_delta_per_sec: float = 0.0
    max_rate_pct_per_sec: float = 15.0
    confirm_frames: int = 4
    confirm_tolerance_pct: float = 8.0
    min_dt_s: float = 0.05
    rejected_window_s: float = 60.0
    rejected_rate_alert_threshold: float = 0.30

    def __post_init__(self) -> None:
        if self.confirm_frames < 2:
            object.__setattr__(self, "confirm_frames", 2)

    @classmethod
    def from_app_config(cls) -> "PhysicalFilterConfig":
        return cls(
            max_delta_per_sec=app_config.POSTPROCESS_MAX_DELTA_PER_SEC,
            max_rate_pct_per_sec=app_config.POSTPROCESS_MAX_RATE_PCT_PER_SEC,
            confirm_frames=app_config.POSTPROCESS_CONFIRM_FRAMES,
            rejected_window_s=app_config.POSTPROCESS_REJECTED_WINDOW_S,
        )


@dataclass
class PostProcessResult:
    """Результат физической фильтрации одного измерения."""

    status: str
    accepted: bool
    value: float | None
    raw_value: float | None
    pre_value: float | None
    delta: float | None = None
    rate_per_sec: float | None = None
    max_allowed_delta: float | None = None
    pending_count: int = 0
    rejected_rate: float = 0.0
    window_s: float = 60.0
    event_type: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "accepted": self.accepted,
            "value": self.value,
            "raw_value": self.raw_value,
            "pre_value": self.pre_value,
            "delta": round(self.delta, 4) if self.delta is not None else None,
            "rate_per_sec": round(self.rate_per_sec, 4) if self.rate_per_sec is not None else None,
            "max_allowed_delta": round(self.max_allowed_delta, 4) if self.max_allowed_delta is not None else None,
            "pending_count": self.pending_count,
            "rejected_rate": round(self.rejected_rate, 4),
            "window_s": self.window_s,
            "event_type": self.event_type,
            "reason": self.reason,
        }

    def to_event_payload(self, instrument_id: str) -> dict[str, Any]:
        """Формат payload событий REJECTED_RATE / OCCLUDED согласно CONTRACTS.md."""
        if self.event_type == STATUS_OCCLUDED:
            return {
                "instrument_id": instrument_id,
                "reason": self.reason or "occluded",
            }
        return {
            "instrument_id": instrument_id,
            "rejected_rate": round(float(self.rejected_rate), 4),
            "window_s": float(self.window_s),
        }


class PhysicalPostProcessor:
    """Фильтр PreValue + MaxRateValue с подтверждением скачка за N кадров."""

    def __init__(self, cfg: PhysicalFilterConfig | None = None) -> None:
        self.config = cfg or PhysicalFilterConfig.from_app_config()
        self.pre_value: float | None = None
        self.pre_ts: float | None = None
        self._pending: list[tuple[float, float]] = []
        self._history: deque[tuple[float, bool]] = deque()

    def reset(self) -> None:
        """Сбрасывает состояние фильтра (например, при смене калибровки)."""
        self.pre_value = None
        self.pre_ts = None
        self._pending.clear()
        self._history.clear()

    def _record_history(self, ts: float, rejected: bool) -> float:
        self._history.append((ts, rejected))
        cutoff = ts - self.config.rejected_window_s
        while self._history and self._history[0][0] < cutoff:
            self._history.popleft()
        if not self._history:
            return 0.0
        rej_count = sum(1 for _, is_rej in self._history if is_rej)
        return float(rej_count) / float(len(self._history))

    def update(
        self,
        raw_value: float | None,
        ts: float | None = None,
        *,
        valid: bool = True,
        invalid_reason: str | None = None,
        scale_span: float | None = None,
    ) -> PostProcessResult:
        now_ts = float(ts) if ts is not None else time.monotonic()

        if not valid or raw_value is None or not math.isfinite(raw_value):
            self._pending.clear()
            rej_rate = self._record_history(now_ts, rejected=True)
            if invalid_reason in OCCLUSION_REASONS:
                return PostProcessResult(
                    status=STATUS_OCCLUDED,
                    accepted=False,
                    value=self.pre_value,
                    raw_value=None,
                    pre_value=self.pre_value,
                    rejected_rate=rej_rate,
                    window_s=self.config.rejected_window_s,
                    event_type=STATUS_OCCLUDED,
                    reason=invalid_reason,
                )
            return PostProcessResult(
                status=STATUS_INVALID,
                accepted=False,
                value=self.pre_value,
                raw_value=None,
                pre_value=self.pre_value,
                rejected_rate=rej_rate,
                window_s=self.config.rejected_window_s,
                event_type=None,
                reason=invalid_reason or "invalid",
            )

        val = float(raw_value)
        if self.pre_value is None or self.pre_ts is None:
            self.pre_value = val
            self.pre_ts = now_ts
            self._pending.clear()
            rej_rate = self._record_history(now_ts, rejected=False)
            return PostProcessResult(
                status=STATUS_OK,
                accepted=True,
                value=val,
                raw_value=val,
                pre_value=val,
                delta=0.0,
                rate_per_sec=0.0,
                rejected_rate=rej_rate,
                window_s=self.config.rejected_window_s,
            )

        dt = max(self.config.min_dt_s, now_ts - self.pre_ts)
        span = abs(float(scale_span)) if (scale_span is not None and scale_span > 0) else 10.0
        max_rate = (
            self.config.max_delta_per_sec
            if self.config.max_delta_per_sec > 0.0
            else (self.config.max_rate_pct_per_sec / 100.0) * span
        )
        max_allowed_delta = max_rate * dt
        delta = abs(val - self.pre_value)
        rate = delta / dt

        if delta <= max_allowed_delta:
            self._pending.clear()
            prev = self.pre_value
            self.pre_value = val
            self.pre_ts = now_ts
            rej_rate = self._record_history(now_ts, rejected=False)
            return PostProcessResult(
                status=STATUS_OK,
                accepted=True,
                value=val,
                raw_value=val,
                pre_value=prev,
                delta=delta,
                rate_per_sec=rate,
                max_allowed_delta=max_allowed_delta,
                rejected_rate=rej_rate,
                window_s=self.config.rejected_window_s,
            )

        # Проверка согласованности серии кандидатов на реальный скачок
        tol = max(span * (self.config.confirm_tolerance_pct / 100.0), max_allowed_delta)
        if self._pending:
            med = statistics.median(v for _, v in self._pending)
            same_dir = (val - self.pre_value) * (med - self.pre_value) > 0.0
            if same_dir and abs(val - med) <= tol:
                self._pending.append((now_ts, val))
            else:
                self._pending = [(now_ts, val)]
        else:
            self._pending = [(now_ts, val)]

        if len(self._pending) >= self.config.confirm_frames:
            confirmed_n = len(self._pending)
            prev = self.pre_value
            self.pre_value = val
            self.pre_ts = now_ts
            self._pending.clear()
            rej_rate = self._record_history(now_ts, rejected=False)
            return PostProcessResult(
                status=STATUS_CONFIRMED_JUMP,
                accepted=True,
                value=val,
                raw_value=val,
                pre_value=prev,
                delta=delta,
                rate_per_sec=rate,
                max_allowed_delta=max_allowed_delta,
                pending_count=confirmed_n,
                rejected_rate=rej_rate,
                window_s=self.config.rejected_window_s,
                reason="jump_confirmed",
            )

        rej_rate = self._record_history(now_ts, rejected=True)
        return PostProcessResult(
            status=STATUS_REJECTED_RATE,
            accepted=False,
            value=self.pre_value,
            raw_value=val,
            pre_value=self.pre_value,
            delta=delta,
            rate_per_sec=rate,
            max_allowed_delta=max_allowed_delta,
            pending_count=len(self._pending),
            rejected_rate=rej_rate,
            window_s=self.config.rejected_window_s,
            event_type=STATUS_REJECTED_RATE,
            reason="rate_limit_exceeded",
        )


__all__ = [
    "OCCLUSION_REASONS",
    "PhysicalFilterConfig",
    "PhysicalPostProcessor",
    "PostProcessResult",
    "STATUS_CONFIRMED_JUMP",
    "STATUS_INVALID",
    "STATUS_OCCLUDED",
    "STATUS_OK",
    "STATUS_REJECTED_RATE",
]
