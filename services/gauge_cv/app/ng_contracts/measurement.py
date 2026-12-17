"""
Measurement — типизированное представление записи `gv.reading/1` (SHARED_DATA_CONTRACT § 2).

Модель аддитивна: все поля существующей записи сохранены с прежними именами и смыслом; новые поля
необязательны и по умолчанию `None` («не вычислено»). WS-сообщение `reading`, `/api/instruments[].reading`,
Modbus, MQTT и история продолжают работать без изменений: `Measurement` — слой валидации и адаптации,
а не новый формат передачи.

Временная семантика:
  • `ts` — время обработки кадра сервером (UTC), как и раньше;
  • `last_frame_ts` — время получения кадра сервером от источника (UTC);
  • `source_ts` (новое) — метка времени на стороне источника (кадр камеры/телефона), `None`, если источник её
    не передаёт; серверное время НЕ подставляется вместо неё;
  • `mono_ns` (новое) — монотонные часы сервера (`time.monotonic_ns()`) для упорядочивания и расчёта возраста,
    устойчивого к скачкам системных часов; сравнимо только в пределах одного запуска сервера.

Идемпотентность логического измерения: `measurement_key()` — детерминированный ключ
`instrument_id | кадр-время (мс) | calibration_rev`; повторная запись того же ключа — дубль, не новое измерение.
"""
from __future__ import annotations

import hashlib
from typing import Any

from pydantic import Field, field_validator

from .calibration import CalibrationRecord
from .common import AlarmLevel, NgModel, OptFloat, UtcIso, finite_or_none, parse_utc, to_utc_iso
from .quality import QualityStatus, legacy_level_to_axes
from .runtime import RuntimeStamp

READING_SCHEMA = "gv.reading/1"


def measurement_key(instrument_id: str, frame_ts: str | None, calibration_rev: int | None) -> str | None:
    """Ключ идемпотентности логического измерения; `None`, если время кадра неизвестно/некорректно.

    Время нормализуется к миллисекундам UTC, поэтому `…:02.123+00:00` и `…:02.123Z` дают один ключ.
    Ревизия калибровки входит в ключ: пересчёт того же кадра по новой шкале — другое измерение.
    """
    norm = to_utc_iso(frame_ts)
    if not instrument_id or norm is None:
        return None
    rev = "" if calibration_rev is None else str(int(calibration_rev))
    return hashlib.sha1(f"{instrument_id}|{norm}|{rev}".encode("utf-8")).hexdigest()[:32]


class Measurement(NgModel):
    """Один результат обработки одного прибора на одном кадре."""

    schema_: str = Field(READING_SCHEMA, alias="schema")
    instrument_id: str
    source_id: str | None = None
    ts: UtcIso = None
    last_frame_ts: UtcIso = None
    source_ts: UtcIso = None
    """Только достоверная метка источника; `None`, если источник её не передаёт или ей нельзя доверять.
    `last_frame_ts` (получение кадра сервером) и `ts` (обработка) от неё независимы и не подменяют её."""
    mono_ns: int | None = None

    value: OptFloat = None
    """Показываемое значение (сглаженное EMA). `None`, пока нет достоверного отсчёта после калибровки."""
    raw_value: OptFloat = None
    """Мгновенное значение по текущему кадру."""
    unit: str | None = None
    angle: OptFloat = None
    valid: bool = False
    confidence: OptFloat = None
    level: AlarmLevel | None = None
    """Уровень тревоги (процесс). Не качество. `None` — уровень неизвестен."""
    invalid_reason: str | None = None
    out_of_scale: bool | None = None
    awaiting_post_cal: bool | None = None
    last_valid_value: OptFloat = None
    last_valid_level: AlarmLevel | None = None
    last_valid_ts: UtcIso = None
    dial_found: bool | None = None
    dial_source: str | None = None
    method: str | None = None
    process_ms: OptFloat = None
    calibration_rev: int | None = None
    quality: str | None = None
    """Прежнее строковое поле `quality` записи `gv.reading/1` (значения `QualityState`), без изменений."""
    conn_state: str | None = None
    meas_state: str | None = None
    track: dict[str, Any] | None = None

    # --- аддитивные поля Next Generation (все необязательны) ---
    quality_status: QualityStatus | None = None
    """Типизированная достоверность измерения (ось «доверие», не тревога)."""
    runtime: RuntimeStamp | None = None
    calibration: CalibrationRecord | None = None
    """Калибровка, по которой получен отсчёт (если вызывающий её приложил; в WS не дублируется)."""
    value_uncertainty: OptFloat = None
    """Только калиброванное 1σ значения в единицах прибора. `confidence` — оценка (score), не вероятность и не
    неопределённость; одно в другое не пересчитывается. Ни один компонент 3.1 её не вычисляет — остаётся `None`."""
    measurement_key: str | None = None

    @field_validator("confidence")
    @classmethod
    def _conf_range(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("confidence должна быть в диапазоне 0..1")
        return v

    @classmethod
    def from_reading(cls, state: dict[str, Any]) -> "Measurement":
        """Из словаря `gv.reading/1` (то, что `_on_reading` кладёт в `self.last` и рассылает в WS).

        • строковое `quality` (`ok`, `hold`, …) сохраняется как есть, а типизированный `QualityStatus`
          кладётся в `quality_status`;
        • `level == "stale"` (устаревшая смесь осей в dispatch/predictive) не попадает в `level`;
        • NaN/Inf становятся `None`; неизвестные поля сохраняются.
        """
        d = dict(state)
        iid = str(d.get("instrument_id") or d.get("cam_id") or "")
        if not iid:
            raise ValueError("в записи измерения нет instrument_id/cam_id")
        d["instrument_id"] = iid
        q = QualityStatus.from_reading(d)
        lvl, _ = legacy_level_to_axes(d.get("level"))
        last_lvl, _ = legacy_level_to_axes(d.get("last_valid_level"))
        d["level"], d["last_valid_level"] = lvl, last_lvl
        for k in ("value", "raw_value", "angle", "last_valid_value", "process_ms", "confidence"):
            if k in d:
                d[k] = finite_or_none(d[k])
        d["quality_status"] = q
        d["runtime"] = RuntimeStamp.from_reading(d)
        for k in ("ts", "last_frame_ts", "last_valid_ts", "source_ts"):
            if k in d and d[k] is not None and to_utc_iso(d[k]) is None:
                d[k] = None  # наивное/мусорное время не принимается и не подменяется серверным
        frame_ts = d.get("source_ts") or d.get("last_frame_ts") or d.get("ts")
        d.setdefault("measurement_key", measurement_key(iid, frame_ts, d.get("calibration_rev")))
        return cls.model_validate(d)

    def to_reading_dict(self) -> dict[str, Any]:
        """Словарь в формате `gv.reading/1`: без аддитивных NG-полей, `quality` — строка. Для WS/MQTT/Modbus."""
        d = self.to_wire()
        for k in ("quality_status", "runtime", "calibration", "value_uncertainty", "measurement_key", "source_ts",
                  "mono_ns"):
            d.pop(k, None)
        return d

    def age_s(self, now: Any = None) -> float | None:
        """Возраст измерения по `ts`, секунды; `None`, если время неизвестно."""
        import datetime as _dt
        t = parse_utc(self.ts)
        if t is None:
            return None
        ref = parse_utc(now) if now is not None else _dt.datetime.now(_dt.timezone.utc)
        return None if ref is None else max(0.0, (ref - t).total_seconds())

    def is_analytics_grade(self) -> bool:
        """Достоверное свежее измерение, пригодное для прогноза/аналитики (`valid` и `quality.usable`)."""
        return bool(self.valid and self.value is not None and self.quality_status is not None
                    and self.quality_status.usable)


__all__ = ["Measurement", "READING_SCHEMA", "measurement_key"]
