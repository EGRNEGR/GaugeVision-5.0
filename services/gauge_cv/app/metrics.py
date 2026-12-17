"""
GaugeVision 5.0 (T-11) — Экспорт метрик в формате Prometheus / OpenMetrics (`GET /metrics`).
"""
from __future__ import annotations

import math

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _safe_float(value: float | int, *, non_negative: bool = True) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v):
        return 0.0
    if non_negative and v < 0.0:
        return 0.0
    return v


def compute_p95(values: list[float]) -> float:
    """Вычисляет 95-й перцентиль по списку неотрицательных значений."""
    clean = sorted(_safe_float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not clean:
        return 0.0
    if len(clean) == 1:
        return clean[0]
    idx = 0.95 * (len(clean) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return clean[lo]
    frac = idx - lo
    return clean[lo] * (1.0 - frac) + clean[hi] * frac


def render_prometheus_metrics(
    *,
    fps: float,
    reading_age_p95_seconds: float,
    mqtt_queue_depth: int | float,
    valid_ratio: float,
    stale_ratio: float,
    rejected_ratio: float,
    hard_cases_buffered: int = 0,
) -> str:
    """Формирует текстовый ответ Prometheus / OpenMetrics."""
    lines = [
        "# HELP gauge_cv_fps Average CV processing frames per second across active cameras.",
        "# TYPE gauge_cv_fps gauge",
        f"gauge_cv_fps {_safe_float(fps):.4f}",
        "# HELP gauge_cv_reading_age_p95_seconds 95th percentile age of latest instrument readings in seconds.",
        "# TYPE gauge_cv_reading_age_p95_seconds gauge",
        f"gauge_cv_reading_age_p95_seconds {_safe_float(reading_age_p95_seconds):.4f}",
        "# HELP gauge_cv_mqtt_queue_depth Number of pending telemetry/event messages in Store-and-Forward MQTT queue.",
        "# TYPE gauge_cv_mqtt_queue_depth gauge",
        f"gauge_cv_mqtt_queue_depth {int(_safe_float(mqtt_queue_depth))}",
        "# HELP gauge_cv_readings_ratio Share of readings by status (valid, stale, rejected).",
        "# TYPE gauge_cv_readings_ratio gauge",
        f'gauge_cv_readings_ratio{{status="valid"}} {_safe_float(valid_ratio):.6f}',
        f'gauge_cv_readings_ratio{{status="stale"}} {_safe_float(stale_ratio):.6f}',
        f'gauge_cv_readings_ratio{{status="rejected"}} {_safe_float(rejected_ratio):.6f}',
        "# HELP gauge_cv_hard_cases_buffered Number of hard case crops currently stored in ring buffer.",
        "# TYPE gauge_cv_hard_cases_buffered gauge",
        f"gauge_cv_hard_cases_buffered {int(_safe_float(hard_cases_buffered))}",
    ]
    return "\n".join(lines) + "\n"
