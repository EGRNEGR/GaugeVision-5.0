"""
DiagnosticEvent — диагностический вывод (гипотеза/аномалия/прогнозный переход), НЕ тревога.

Источники в коде 3.1:
  • `DispatchAnalyzer.analyze_instrument` — `root_cause` ∈ {process_anomaly, instrument_degradation,
    optical_degradation, nominal}, `health_score`, `urgency`, `recommendation`, `evidence_basis`;
  • `PredictiveAnalyzer` — `anomalies[]` (`mann_kendall_drift`, `cusum_level_shift`, `accelerating_drift`,
    `volatility_surge`, `mad_outliers`, …);
  • `PredictionEventTracker.update` — переходы `imminent | cleared | realized | withdrawn`
    (в журнале событий — `kind = "prediction"`).

Инварианты:
  • `is_alarm` всегда `False`: диагностика не заменяет `alarm` по уставкам, не квитируется и не управляет
    Modbus/MQTT-тревогами. Тревогу создаёт только переход зоны уставок по достоверному отсчёту;
  • текстовые поля, которые 3.1 отдаёт по-русски (`urgency`, `hypothesis_confidence`), не парсятся: числовая
    `confidence` (0..1) остаётся `None`, пока компонент не умеет её вычислять; текст лежит в `confidence_text`;
  • `evidence` — список наблюдаемых величин, а не вывод; свободный текст 3.1 хранится в `evidence_text`.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import field_validator

from .common import NgModel, OptFloat, UtcIso, finite_or_none

DiagnosticKind = Literal["root_cause", "anomaly", "prediction", "quality"]
Tone = Literal["normal", "warning", "alert", "stale"]
ROOT_CAUSE_CODES: tuple[str, ...] = ("process_anomaly", "instrument_degradation", "optical_degradation", "nominal")


class EvidenceItem(NgModel):
    """Наблюдаемая величина, на которой основан вывод."""

    metric: str
    value: float | str | None = None
    threshold: float | str | None = None
    unit: str | None = None
    description: str | None = None


class DiagnosticEvent(NgModel):
    kind: DiagnosticKind | str
    source_component: str
    instrument_id: str
    code: str
    label: str | None = None
    tone: Tone | None = None
    ts: UtcIso = None
    event_id: str | None = None
    health_score: OptFloat = None
    confidence: OptFloat = None
    confidence_text: str | None = None
    urgency: str | None = None
    recommendation: str | None = None
    evidence: list[EvidenceItem] | None = None
    evidence_text: str | None = None
    related_alarm_event_ids: list[int] | None = None
    calibration_rev: int | None = None
    modernization_needed: bool | None = None
    is_alarm: Literal[False] = False

    @field_validator("confidence")
    @classmethod
    def _conf_range(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("confidence должна быть в диапазоне 0..1")
        return v

    @field_validator("health_score")
    @classmethod
    def _health_range(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 100.0):
            raise ValueError("health_score должен быть в диапазоне 0..100")
        return v

    # ---- адаптеры ----
    @classmethod
    def from_dispatch_item(cls, item: dict[str, Any], *, ts: str | None = None,
                           calibration_rev: int | None = None) -> "DiagnosticEvent":
        """Из элемента `DispatchAnalyzer.analyze_instrument` / `overview()['items']`."""
        meta = item.get("root_cause_meta") or {}
        iid = str(item.get("instrument_id") or item.get("id") or "")
        if not iid:
            raise ValueError("в элементе диспетчерского анализа нет instrument_id/id")
        return cls(
            kind="root_cause",
            source_component="dispatch_analyzer",
            instrument_id=iid,
            code=str(item.get("root_cause") or "nominal"),
            label=meta.get("label"),
            tone=meta.get("tone"),
            ts=ts,
            health_score=finite_or_none(item.get("health_score")),
            confidence=None,
            confidence_text=item.get("hypothesis_confidence"),
            urgency=item.get("urgency"),
            recommendation=item.get("recommendation"),
            evidence_text=item.get("evidence_basis"),
            modernization_needed=item.get("modernization_needed"),
            calibration_rev=calibration_rev,
        )

    @classmethod
    def from_anomaly(cls, finding: dict[str, Any], *, instrument_id: str, ts: str | None = None,
                     calibration_rev: int | None = None) -> "DiagnosticEvent":
        """Из элемента `anomalies[]` прогнозной аналитики."""
        sev = finding.get("severity")
        return cls(
            kind="anomaly",
            source_component="predictive_analytics",
            instrument_id=instrument_id,
            code=str(finding.get("code") or "unknown"),
            label=finding.get("description"),
            tone=sev if sev in ("warning", "alert") else None,
            ts=ts,
            evidence=[EvidenceItem(metric=str(finding.get("code") or "metric"), value=finding.get("metric"),
                                   threshold=finding.get("threshold"), description=finding.get("description"))],
            calibration_rev=calibration_rev,
        )

    @classmethod
    def from_prediction_transition(cls, tr: dict[str, Any], *, ts: str | None = None,
                                   calibration_rev: int | None = None) -> "DiagnosticEvent":
        """Из перехода `PredictionEventTracker.update` (`text` ∈ imminent|cleared|realized|withdrawn)."""
        pred = tr.get("pred") or {}
        ev: list[EvidenceItem] = []
        eta = finite_or_none(pred.get("eta_alert_min"))
        if eta is not None:
            ev.append(EvidenceItem(metric="eta_alert_min", value=eta, unit="мин"))
        prob = finite_or_none(pred.get("breach_prob_alert_horizon"))
        if prob is not None:
            ev.append(EvidenceItem(metric="breach_prob_alert_horizon", value=prob))
        if tr.get("setpoint"):
            ev.append(EvidenceItem(metric="setpoint", value=tr.get("setpoint"),
                                   threshold=finite_or_none(tr.get("setpoint_value"))))
        level = tr.get("level")
        return cls(
            kind="prediction",
            source_component="prediction_events",
            instrument_id=str(tr["instrument_id"]),
            code=str(tr.get("text")),
            tone=level if level in ("normal", "warning", "alert") else None,
            ts=ts,
            evidence=ev or None,
            calibration_rev=calibration_rev,
        )


__all__ = ["DiagnosticEvent", "DiagnosticKind", "EvidenceItem", "ROOT_CAUSE_CODES", "Tone"]
