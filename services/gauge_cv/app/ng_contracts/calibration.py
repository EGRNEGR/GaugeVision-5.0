"""
Calibration — контракт калибровки прибора и её ревизий.

Опирается на фактический код:
  • шкала — `main.CalibrationModel` / `vision.angle_to_value`: две точки (v_min, theta_min), (v_max, theta_max)
    и направление `cw|ccw`, линейная интерполяция; углы в системе кадра (ось Y вниз), по модулю 360;
  • ревизия — `instruments.calibration_rev` (INTEGER, растёт при смене калибровки) и
    `readings.calibration_rev` (ревизия, по которой получен отсчёт);
  • метаданные — `instruments.calibration_meta` (SHARED_DATA_CONTRACT § 4.4).

Расхождения документации и кода, зафиксированные контрактом:
  • многоточечная шкала `points` объявлена в SHARED_DATA_CONTRACT § 4.4, но `vision.angle_to_value` её
    игнорирует. Контракт хранит `points` как РЕЗЕРВНОЕ поле (`scale_kind = "piecewise_points"`), а
    `CalibrationScale.is_computable_by_current_engine` возвращает False для такой шкалы;
  • история ревизий калибровки в БД сейчас не хранится (есть только текущая калибровка и номер ревизии),
    поэтому `CalibrationRecord.effective_from/effective_to` необязательны (`None` = не известно).
    Таблица `calibration_history` вводится миграцией DATA-01 (см. DATA_MODEL.md).
"""
from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import field_validator, model_validator

from .common import NgModel, OptFloat, UtcIso

CalibrationSource = Literal["manual", "auto", "legacy"]
CalibrationStatus = Literal["confirmed", "proposed", "refused"]


class ScalePoint(NgModel):
    """Точка многоточечной шкалы (резерв, см. модульную документацию)."""

    theta: float
    value: float


class CalibrationScale(NgModel):
    """Геометрия шкалы. Совпадает по полям и смыслу с `main.CalibrationModel` (+ резерв `points`)."""

    v_min: float = 0.0
    theta_min: float = 135.0
    v_max: float = 10.0
    theta_max: float = 45.0
    direction: Literal["cw", "ccw"] = "cw"
    roi: dict[str, Any] | None = None
    fiducials: list[dict[str, float]] | None = None
    points: list[ScalePoint] | None = None
    """Резерв (§ 4.4): ≥ 3 точек, монотонно по ходу стрелки. Текущий движок их не использует."""

    @field_validator("v_min", "v_max", "theta_min", "theta_max")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("параметр шкалы должен быть конечным числом")
        return float(v)

    @field_validator("theta_min", "theta_max")
    @classmethod
    def _norm_angle(cls, v: float) -> float:
        return v % 360.0

    @model_validator(mode="after")
    def _geometry(self) -> "CalibrationScale":
        if abs(self.v_max - self.v_min) < 1e-9:
            raise ValueError("V_max должен отличаться от V_min (нулевой диапазон шкалы)")
        span = self.angular_span_deg
        if span < 5.0 or span > 355.0:
            raise ValueError("нулевой или вырожденный угловой размах шкалы (допустимо 5..355 градусов)")
        if self.points is not None and len(self.points) < 3:
            raise ValueError("многоточечная шкала требует не менее 3 точек")
        return self

    @property
    def angular_span_deg(self) -> float:
        d = (self.theta_max - self.theta_min) if self.direction == "cw" else (self.theta_min - self.theta_max)
        return d % 360.0

    @property
    def scale_kind(self) -> Literal["linear_two_point", "piecewise_points"]:
        return "piecewise_points" if self.points else "linear_two_point"

    @property
    def is_computable_by_current_engine(self) -> bool:
        """Текущий `vision.angle_to_value` считает только двухточечную линейную шкалу."""
        return self.scale_kind == "linear_two_point"

    @classmethod
    def from_legacy(cls, raw: dict[str, Any]) -> "CalibrationScale":
        """Из JSON `instruments.calibration` / `cameras.calibration`. Бросает ValidationError при мусоре."""
        return cls.model_validate(raw or {})


class CalibrationMeta(NgModel):
    """`instruments.calibration_meta` (SHARED_DATA_CONTRACT § 4.4). Все поля необязательны."""

    source: CalibrationSource | None = None
    status: CalibrationStatus | None = None
    confidence: OptFloat = None
    residual_deg: OptFloat = None
    ocr_labels: list[Any] | None = None
    confirmed_by: str | None = None
    confirmed_at: UtcIso = None
    rev: int | None = None


class CalibrationRecord(NgModel):
    """Калибровка прибора на конкретной ревизии. Запись ревизии неизменяема: смена калибровки = новая ревизия."""

    instrument_id: str
    rev: int
    scale: CalibrationScale
    meta: CalibrationMeta = CalibrationMeta()
    effective_from: UtcIso = None
    """Начало действия ревизии (UTC). `None` — неизвестно (история ревизий в БД 3.1 не хранится)."""
    effective_to: UtcIso = None
    """Конец действия. `None` у текущей ревизии — «действует до сих пор»; у старой — неизвестно."""

    @field_validator("rev")
    @classmethod
    def _rev_nonneg(cls, v: int) -> int:
        if v < 0:
            raise ValueError("ревизия калибровки не может быть отрицательной")
        return v

    @property
    def is_publishable(self) -> bool:
        """Можно ли публиковать значение как достоверное.

        Правило кода: значение по неподтверждённой автокалибровке (`proposed`/`refused`) достоверным не
        публикуется (`invalid_reason = calibration_unconfirmed`). `confirmed`, ручная и устаревшая (`legacy`,
        без статуса) калибровка публикуется.
        """
        return self.meta.status in (None, "confirmed")

    @classmethod
    def from_instrument_row(cls, row: dict[str, Any]) -> "CalibrationRecord":
        """Из строки `db.list_instruments()/get_instrument()` (JSON-поля уже разобраны `_row_to_instrument`)."""
        meta_raw = dict(row.get("calibration_meta") or {})
        rev = int(row.get("calibration_rev") or 0)
        return cls(
            instrument_id=str(row.get("id") or row.get("instrument_id")),
            rev=rev,
            scale=CalibrationScale.from_legacy(row.get("calibration") or {}),
            meta=CalibrationMeta.model_validate(meta_raw),
        )


def same_scale(a: CalibrationScale, b: CalibrationScale, *, tol: float = 1e-9) -> bool:
    """Равенство шкал (для решения «смена калибровки → новая ревизия»; ROI и points учитываются)."""
    fa = (a.v_min, a.theta_min, a.v_max, a.theta_max, a.direction)
    fb = (b.v_min, b.theta_min, b.v_max, b.theta_max, b.direction)
    if a.direction != b.direction:
        return False
    if any(abs(x - y) > tol for x, y in zip(fa[:4], fb[:4])):
        return False
    pa = [(p.theta, p.value) for p in (a.points or [])]
    pb = [(p.theta, p.value) for p in (b.points or [])]
    return pa == pb


__all__ = [
    "CalibrationMeta", "CalibrationRecord", "CalibrationScale", "CalibrationSource", "CalibrationStatus",
    "ScalePoint", "same_scale",
]
