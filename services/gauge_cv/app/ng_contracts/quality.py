"""
QualityStatus — состояние достоверности измерения (ось «доверие к данным», не тревога).

Совместимость с кодом (`demo.compute_live_states`, `vision.GaugeReading.debug["invalid_reason"]`):
  • `QualityState` — ровно те значения, которые уже публикует поле `quality` записи `gv.reading/1`;
  • `reason` — любой код `invalid_reason` (список открытый; неизвестный код допустим и получает класс `unknown`);
  • `conn_state` / `meas_state` — прежние раздельные состояния соединения и измерения.

Что НЕ делает контракт: не присваивает уровень тревоги, не вычисляет оптический балл и не требует
`optical_score`, `confidence` и т. п. — они `None`, если компонент их не умеет вычислять.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from .common import NgModel, OptFloat, finite_or_none


class QualityState(str, Enum):
    """Значения поля `quality` из `demo.compute_live_states` (без изменений)."""

    OK = "ok"                                # свежий достоверный отсчёт
    HOLD = "hold"                            # кадр свежий, отсчёта нет, последний достоверный ещё в допуске
    NO_FRESH_DATA = "no_fresh_data"          # достоверный отсчёт устарел
    AWAITING_READING = "awaiting_reading"    # кадры идут, достоверного отсчёта ещё не было
    NEEDS_CALIBRATION = "needs_calibration"  # стрелка вне рабочей дуги шкалы
    DISCONNECTED = "disconnected"            # нет канала и нет достоверных данных


ReasonClass = Literal["optical", "geometry", "tracking", "calibration", "confidence", "link", "unsupported", "unknown"]
ConnState = Literal["connected", "interrupted", "connecting", "disconnected"]

#: Классификация известных кодов недостоверности (SHARED_DATA_CONTRACT § 2.1 + коды vision/vision_engine).
INVALID_REASON_CLASS: dict[str, ReasonClass] = {
    "no_frame": "link",
    "dial_not_found": "geometry",
    "scale_not_visible": "geometry",
    "empty_dial": "geometry",
    "unreadable_dial": "optical",
    "blur": "optical",
    "dark": "optical",
    "overexposed": "optical",
    "severe_glare": "optical",
    "partial_occlusion": "optical",
    "track_lost": "tracking",
    "track_ambiguous": "tracking",
    "not_calibrated": "calibration",
    "calibration_unconfirmed": "calibration",
    "out_of_scale": "calibration",
    "ocr_unavailable": "calibration",
    "low_confidence": "confidence",
    "low_confidence_unconfirmed": "confidence",
    "no_needle_candidate": "confidence",
    "no_valid_needle": "confidence",
    "neural_not_visible": "confidence",
    "fusion_low_confidence": "confidence",
    "fusion_angle_disagreement": "confidence",
    "unsupported_instrument": "unsupported",
    # CV-02 (запрос Sol, 2026-11-30): причины отказа экспериментальной геометрии; не тревога, диагностика
    "geometry_ambiguous": "geometry",
    "geometry_identity_unverified": "geometry",
    "geometry_out_of_view": "geometry",
    # GaugeVision 5.0 P0: сдвиг камеры, фильтр скорости изменения, окклюзия
    "camera_shifted": "geometry",
    "rejected_rate": "confidence",
    "occluded": "optical",
}


def classify_invalid_reason(reason: str | None) -> ReasonClass | None:
    """Класс причины недостоверности. `None` для отсутствия причины; неизвестный код — `unknown`."""
    if not reason:
        return None
    return INVALID_REASON_CLASS.get(str(reason), "unknown")


class QualityStatus(NgModel):
    """Достоверность одного измерения/канала. Тревогу (`AlarmLevel`) сюда не добавлять."""

    state: QualityState
    usable: bool
    """Можно ли использовать значение в аналитике и прогнозе: свежий достоверный отсчёт (`state == ok`)."""
    reason: str | None = None
    """Код `invalid_reason`; `None`, если измерение достоверно или причина не определена компонентом."""
    reason_class: ReasonClass | None = None
    conn_state: ConnState | None = None
    meas_state: str | None = None
    frame_age_s: OptFloat = None
    reading_age_s: OptFloat = None
    confidence: OptFloat = None
    """Уверенность стрелки 0..1, если CV её вычислил."""
    optical_score: OptFloat = None
    """Оптический балл 0..100 от стримера; `None`, если анализ качества кадра не выполнялся."""

    @classmethod
    def from_reading(cls, reading: dict[str, Any]) -> "QualityStatus":
        """Строит статус из записи `gv.reading/1` (как публикует `_on_reading`) без домысливания.

        Недостающие поля остаются `None`. Если в записи нет `quality`, состояние выводится из `valid`/`value`:
        достоверный отсчёт — `ok`, иначе `awaiting_reading` (консервативно, usable только при `ok`).
        """
        valid = bool(reading.get("valid")) and finite_or_none(reading.get("value")) is not None
        raw_q = reading.get("quality")
        try:
            state = QualityState(raw_q) if raw_q is not None else (
                QualityState.OK if valid else QualityState.AWAITING_READING)
        except ValueError:
            state = QualityState.OK if valid else QualityState.AWAITING_READING
        reason = reading.get("invalid_reason")
        conn = reading.get("conn_state")
        return cls(
            state=state,
            usable=bool(state is QualityState.OK and valid),
            reason=str(reason) if reason else None,
            reason_class=classify_invalid_reason(reason),
            conn_state=conn if conn in ("connected", "interrupted", "connecting", "disconnected") else None,
            meas_state=reading.get("meas_state"),
            frame_age_s=finite_or_none(reading.get("frame_age_s")),
            reading_age_s=finite_or_none(reading.get("reading_age_s")),
            confidence=finite_or_none(reading.get("confidence")),
        )


def legacy_level_to_axes(level: str | None) -> tuple[str | None, QualityState | None]:
    """Разделяет смешанные оси: `level == "stale"` (dispatch/predictive) — это качество, не тревога.

    Возвращает `(alarm_level, quality_state)`: для `stale` — `(None, NO_FRESH_DATA)`; для normal/warning/alert —
    `(level, None)`; для прочего — `(None, None)`.
    """
    if level in ("normal", "warning", "alert"):
        return level, None
    if level == "stale":
        return None, QualityState.NO_FRESH_DATA
    return None, None


__all__ = [
    "INVALID_REASON_CLASS", "QualityState", "QualityStatus", "ReasonClass", "classify_invalid_reason",
    "legacy_level_to_axes",
]
