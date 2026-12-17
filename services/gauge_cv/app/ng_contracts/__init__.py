"""
GaugeVision AI Next Generation — архитектурные контракты (ng_contracts).

Аддитивный слой типизированных моделей поверх существующих форматов 3.1 (`gv.reading/1`, прогноз, диагностика,
план модернизации, реестр моделей). Ничего не меняет в рабочем конвейере; нужен для валидации, адаптации и
согласования веток. Описание и правила — reports/next_generation/architecture/ARCHITECTURE_CONTRACTS.md.
"""
from .calibration import CalibrationMeta, CalibrationRecord, CalibrationScale, ScalePoint, same_scale
from .common import ALARM_LEVELS, NG_CONTRACTS_VERSION, AlarmLevel, finite_or_none, parse_utc, to_utc_iso
from .diagnostics import ROOT_CAUSE_CODES, DiagnosticEvent, EvidenceItem
from .engineering_plan import EngineeringPlan, PlanItem, SolverInfo, digest_inputs, plan_from_multiperiod
from .forecast import AnomalyFinding, ForecastResult, ThresholdEta
from .measurement import READING_SCHEMA, Measurement, measurement_key
from .quality import INVALID_REASON_CLASS, QualityState, QualityStatus, classify_invalid_reason, legacy_level_to_axes
from .runtime import (
    VISION_PROFILE_NAMES,
    ModelRecordContract,
    ModelRegistryContract,
    RuntimeProfile,
    RuntimeStamp,
    normalize_profile_name,
)

__all__ = [
    "ALARM_LEVELS", "AlarmLevel", "AnomalyFinding", "CalibrationMeta", "CalibrationRecord", "CalibrationScale",
    "DiagnosticEvent", "EngineeringPlan", "EvidenceItem", "ForecastResult", "INVALID_REASON_CLASS", "Measurement",
    "ModelRecordContract", "ModelRegistryContract", "NG_CONTRACTS_VERSION", "PlanItem", "QualityState",
    "QualityStatus", "READING_SCHEMA", "ROOT_CAUSE_CODES", "RuntimeProfile", "RuntimeStamp", "ScalePoint",
    "SolverInfo", "ThresholdEta", "VISION_PROFILE_NAMES", "classify_invalid_reason", "digest_inputs",
    "finite_or_none", "legacy_level_to_axes", "plan_from_multiperiod", "measurement_key", "normalize_profile_name", "parse_utc",
    "same_scale", "to_utc_iso",
]
