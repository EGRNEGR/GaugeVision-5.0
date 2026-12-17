"""
Общие примитивы контрактов GaugeVision AI Next Generation (ng_contracts).

Правила семантики (обязательны для всех контрактов пакета):

1. Версионирование: изменения только аддитивные (новые необязательные поля). Поле нельзя удалить,
   переименовать или изменить его тип и смысл. Потребитель обязан игнорировать неизвестные поля,
   поэтому модели принимают лишние поля (`extra="allow"`) и сохраняют их при сериализации.
2. `None` означает «не вычислено / неприменимо / неизвестно». Фиктивные значения (0, 0.0, "", "normal",
   пустой список как «нет данных») вместо `None` запрещены. Компонент, не умеющий вычислять поле,
   оставляет `None`; потребитель не вправе подставлять умолчание и трактовать `None` как норму.
3. Время — UTC, ISO 8601 с миллисекундами и смещением (`db.utcnow_iso()`). Наивное время отвергается.
4. Числа конечны: NaN и ±Inf запрещены и превращаются в `None` (адаптеры) либо отвергаются (валидаторы).
5. Состояние достоверности данных (QualityStatus) и уровень тревоги по уставкам (AlarmLevel) — разные оси.
   Тревога описывает процесс, качество — доверие к измерению. Их нельзя сливать в одно поле.
"""
from __future__ import annotations

import datetime as _dt
import math
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict

NG_CONTRACTS_VERSION = "ng-contracts/1.2"

#: Уровень тревоги по уставкам (ось «процесс»). Совпадает с `readings.status_level` и `events.level`.
AlarmLevel = Literal["normal", "warning", "alert"]
ALARM_LEVELS: tuple[str, ...] = ("normal", "warning", "alert")


class NgModel(BaseModel):
    """База контрактов: лишние поля сохраняются (forward compatibility), присваивание валидируется."""

    model_config = ConfigDict(extra="allow", populate_by_name=True, validate_assignment=True, protected_namespaces=())

    def to_wire(self, *, exclude_none: bool = False) -> dict[str, Any]:
        """Словарь для JSON: по алиасам, `None` сохраняется как явное «неизвестно» (если не exclude_none)."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=exclude_none)


def finite_or_none(v: Any) -> float | None:
    """Приводит значение к конечному float; нечисловое, NaN и ±Inf дают `None` (а не 0)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _check_finite(v: float | None) -> float | None:
    if v is not None and not math.isfinite(v):
        raise ValueError("число должно быть конечным (NaN/Inf запрещены, используйте null)")
    return v


#: Конечное число или `None`.
OptFloat = Annotated[float | None, AfterValidator(_check_finite)]


def parse_utc(ts: str | _dt.datetime | None) -> _dt.datetime | None:
    """Разбирает ISO 8601 в aware-datetime UTC. Наивное время и мусор дают `None`."""
    if ts is None:
        return None
    if isinstance(ts, _dt.datetime):
        dt = ts
    else:
        try:
            dt = _dt.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(_dt.timezone.utc)


def to_utc_iso(ts: str | _dt.datetime | None) -> str | None:
    """Нормализует метку времени к `2026-11-27T08:15:02.123+00:00`; невалидная даёт `None`."""
    dt = parse_utc(ts)
    return dt.isoformat(timespec="milliseconds") if dt else None


def _check_utc_iso(v: str | None) -> str | None:
    if v is None:
        return None
    norm = to_utc_iso(v)
    if norm is None:
        raise ValueError("метка времени должна быть ISO 8601 с часовым поясом (UTC)")
    return norm


#: Метка времени UTC (ISO 8601 с миллисекундами) или `None`.
UtcIso = Annotated[str | None, AfterValidator(_check_utc_iso)]

__all__ = [
    "ALARM_LEVELS", "AlarmLevel", "NG_CONTRACTS_VERSION", "NgModel", "OptFloat", "UtcIso",
    "finite_or_none", "parse_utc", "to_utc_iso",
]
