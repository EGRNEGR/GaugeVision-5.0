"""
ForecastResult — результат прогноза/аномального анализа одного прибора.

Основа — фактический вывод `predictive_analytics.PredictiveAnalyzer.analyze_series` (ключи сохраняются), плюс
необязательные поля идентификации метода для сравнения алгоритмов (`method_id`, `baseline_id`).

Принципиальные уточнения семантики (в коде 3.1 они не соблюдались и фиксируются адаптером `from_legacy`):
  • при `status != "ok"` прогнозных величин НЕТ: вероятности и `forecast_confidence`, которые код 3.1 отдаёт
    как `0.0`, в контракте имеют значение `None` («не вычислено»), а не «вероятность пробоя нулевая»;
  • `eta_*_min = None` при `status == "ok"` означает «пересечение уставки в пределах MAX_ETA не ожидается»,
    а при `status != "ok"` — «не вычислено». Различать нужно по `status`;
  • `current_level == "stale"` (код 3.1) — это качество, а не тревога: в контракте `current_level` = `None`,
    а недостоверность выражена `valid = False` и `status = "stale_channel"`.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import field_validator

from .common import AlarmLevel, NgModel, OptFloat, UtcIso, finite_or_none
from .quality import legacy_level_to_axes

ForecastStatus = Literal["ok", "insufficient_data", "stale_channel"]
TrendClass = Literal["stable", "rising_drift", "falling_drift", "accelerating_drift", "oscillating_chatter",
                     "step_shift", "insufficient_data"]
ThresholdLabel = Literal["LL", "L", "H", "HH"]
Severity = Literal["warning", "alert"]


class ForecastModelInfo(NgModel):
    """Параметры подогнанной модели (`model` в выводе 3.1). Другие методы вправе заполнять иное подмножество."""

    method: str | None = None
    slope_per_min: OptFloat = None
    slope_se_per_min: OptFloat = None
    accel_per_min2: OptFloat = None
    residual_std: OptFloat = None
    n_eff: OptFloat = None


class ForecastPoint(NgModel):
    """Прогноз на горизонте `h_min` с интервалами. Любой интервал может отсутствовать."""

    h_min: OptFloat = None
    yhat: OptFloat = None
    se: OptFloat = None
    lo80: OptFloat = None
    hi80: OptFloat = None
    lo95: OptFloat = None
    hi95: OptFloat = None
    lo80_cal: OptFloat = None
    hi80_cal: OptFloat = None
    lo95_cal: OptFloat = None
    hi95_cal: OptFloat = None
    """Калиброванные границы (онлайн-калибровка интервалов, MATH-REQ-01); `None` — калибровка не применялась.
    Исходные `lo*/hi*` не заменяются."""


class ThresholdEta(NgModel):
    """Оценка достижения одной уставки (`thresholds_eta[label]`)."""

    threshold: OptFloat = None
    severity: Severity | None = None
    direction: Literal["high", "low"] | None = None
    status: Literal["breached", "imminent", "approaching", "safe"] | None = None
    eta_median_min: OptFloat = None
    eta_early_min: OptFloat = None
    eta_late_min: OptFloat = None
    breach_prob_horizon: OptFloat = None


class AnomalyFinding(NgModel):
    """Один сигнал аномалии (`anomalies[]` в выводе 3.1)."""

    code: str
    severity: Severity | None = None
    metric: str | None = None
    threshold: str | None = None
    description: str | None = None


class ForecastResult(NgModel):
    instrument_id: str
    camera_id: str | None = None
    gauge_slot: int | None = None
    computed_at: UtcIso = None
    window_min: OptFloat = None
    horizon_min: OptFloat = None
    sample_count: int | None = None
    actual_span_min: OptFloat = None

    status: ForecastStatus
    status_reason: str | None = None
    trend_class: TrendClass | str | None = None
    """Открытый список: 3.1 даёт значения `TrendClass`; новые методы могут добавлять свои классы."""

    current_value: OptFloat = None
    current_level: AlarmLevel | None = None
    valid: bool = False
    unit: str | None = None
    calibration_rev: int | None = None
    """Ревизия калибровки, на ряде которой посчитан прогноз (ряды разных ревизий смешивать нельзя)."""

    model: ForecastModelInfo | None = None
    forecast_at_horizon: ForecastPoint | None = None
    forecast_points: list[dict[str, Any]] | None = None
    uncertainty_pct: OptFloat = None
    forecast_confidence: OptFloat = None
    nearest_threshold: dict[str, Any] | str | None = None

    eta_warning_min: OptFloat = None
    eta_warning_ci: list[float | None] | dict[str, Any] | None = None
    eta_alert_min: OptFloat = None
    eta_alert_ci: list[float | None] | dict[str, Any] | None = None
    breach_prob_warning_horizon: OptFloat = None
    breach_prob_alert_horizon: OptFloat = None
    thresholds_eta: dict[str, ThresholdEta] | None = None

    interval_calibration: dict[str, Any] | None = None
    """Описание применённой калибровки интервалов: `method_id`, `baseline_id`, `prior_only`, число проверенных
    прогнозов. `None` — не применялась (по умолчанию)."""
    anomaly_score: OptFloat = None
    anomalies: list[AnomalyFinding] | None = None
    diagnostics: dict[str, Any] | None = None

    # --- сопоставимость экспериментов (все необязательны) ---
    method_id: str | None = None
    """Идентификатор метода прогноза (например `theil_sen_robust` или код нового кандидата)."""
    baseline_id: str | None = None
    """Идентификатор базового метода, с которым результат сравнивается в эксперименте."""
    experiment_id: str | None = None

    @field_validator("breach_prob_warning_horizon", "breach_prob_alert_horizon", "forecast_confidence")
    @classmethod
    def _unit_interval(cls, v: float | None) -> float | None:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("вероятность/уверенность должна быть в диапазоне 0..1")
        return v

    @property
    def is_computed(self) -> bool:
        return self.status == "ok"

    @classmethod
    def from_legacy(cls, raw: dict[str, Any], *, calibration_rev: int | None = None) -> "ForecastResult":
        """Из вывода `PredictiveAnalyzer.analyze_series`; применяет уточнения семантики из модульной документации."""
        d = dict(raw)
        status = d.get("status")
        lvl, _ = legacy_level_to_axes(d.get("current_level"))
        d["current_level"] = lvl
        d["calibration_rev"] = calibration_rev if calibration_rev is not None else d.get("calibration_rev")
        if status != "ok":
            for k in ("forecast_confidence", "breach_prob_warning_horizon", "breach_prob_alert_horizon",
                      "anomaly_score", "uncertainty_pct"):
                d[k] = None
            d["anomalies"] = None
            d["forecast_points"] = None
        else:
            for k in ("forecast_confidence", "breach_prob_warning_horizon", "breach_prob_alert_horizon",
                      "anomaly_score", "uncertainty_pct", "eta_warning_min", "eta_alert_min"):
                d[k] = finite_or_none(d.get(k))
        d.setdefault("method_id", (d.get("model") or {}).get("method") if isinstance(d.get("model"), dict) else None)
        if not d.get("thresholds_eta"):
            d["thresholds_eta"] = None if status != "ok" else (d.get("thresholds_eta") or {})
        d.pop("thresholds", None)  # уставки/калибровка принадлежат прибору, а не прогнозу
        d.pop("calibration", None)
        return cls.model_validate(d)


__all__ = [
    "AnomalyFinding", "ForecastModelInfo", "ForecastPoint", "ForecastResult", "ForecastStatus",
    "ThresholdEta", "TrendClass",
]
