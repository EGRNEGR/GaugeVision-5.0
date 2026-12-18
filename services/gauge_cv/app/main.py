"""
GaugeVision AI — FastAPI-приложение: REST API, WebSocket-эндпоинты, оркестрация
конвейера зрения для всех камер.

WebSocket:
  /ws/dashboard              — живая телеметрия, статусы, события для дашборда
  /ws/phone/{cam_id}?token=  — бинарные JPEG/WebP-кадры со смартфона (WSS)

REST (основное):
  GET    /api/meta                      справочники, LAN IP, ссылки, версия
  GET    /api/cameras                   список приборов с живым состоянием
  POST   /api/cameras                   добавить прибор/камеру
  PATCH  /api/cameras/{id}              изменить (имя, тип, шкала, уставки…)
  DELETE /api/cameras/{id}              удалить
  POST   /api/cameras/{id}/restart      перезапустить поток
  POST   /api/cameras/{id}/redetect     повторная локализация циферблата
  GET    /api/cameras/{id}/frame.jpg    последний кадр (с оверлеем анализа)
  GET    /api/cameras/{id}/mjpeg        MJPEG-поток кадров с оверлеем
  GET    /api/cameras/{id}/history      история телеметрии
  GET    /api/cameras/{id}/trend        агрегированный тренд (min/max/среднее) с момента since
  GET    /api/events                    журнал событий пульта (срабатывания, связь, действия)
  GET    /api/events/{id}/frame.jpg     стоп-кадр распознавания в момент срабатывания
  GET    /api/cameras/{id}/export.csv   экспорт истории в CSV (ISO 8601)
  POST   /api/phone/session             «Смартфон как камера»: токен + QR-код
  GET    /api/discover                  ONVIF WS-Discovery + скан подсети /24
  POST   /api/alarms/ack                квитирование аварий на всех дашбордах
  GET    /api/cert.pem                  самоподписный сертификат (для смартфона)
"""
from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import datetime as _dt
import io
import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator, Literal
from urllib.parse import quote

import cv2
import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from . import __app_name__, __version__, auth, config, db, demo, discovery, vision
from .contracts import default_passport_for_instrument, resolve_instrument_identity
from .dispatch_analyzer import SPARKLINE_SEED, DispatchAnalyzer
from .events import EventLog, crossed_setpoint
from .forecast_calibration import IntervalCalibrator
from . import investment_planner as ip
from .modernization_optimizer import (
    OBJECTIVE_META,
    build_modernization_candidates,
    mandatory_scope_check,
    optimize_modernization_budget,
)
from .ng_contracts.measurement import measurement_key
from .hard_collector import HardCaseCollector
from .edge_ingest import (
    DEFAULT_ESP32_CALIBRATION,
    DEFAULT_ESP32_THRESHOLDS,
    decode_jpeg_bytes,
    parse_multipart_or_raw_image,
    process_esp32_frame,
    validate_gauge_id,
    verify_device_token,
)
from .metrics import PROMETHEUS_CONTENT_TYPE, compute_p95, render_prometheus_metrics
from .ocr_calibration import suggest_scale_calibration
from .prediction_events import PredictionEventTracker
from .predictive_analytics import PredictiveAnalyzer
from .quality_log import QualityIntervalTracker
from .reduced_ui import apply_freshness_contract, classify_diagnostic_status, render_reduced_html
from .request_limits import RequestBodyLimitMiddleware
from .scada_gateway import ScadaGateway
from .security import (
    install_log_redaction,
    mask_url_credentials,
    sanitize_non_finite,
    validate_device_source,
    validate_network_stream_url,
    validate_video_file_path,
)
from .spec_generator import (
    DIGITAL_SENSOR_CATALOG,
    LEGAL_DISCLAIMER,
    PERIOD_LABELS,
    build_evidence_frame_jpeg,
    generate_spec_bundle,
    llm_status,
    render_spec_docx,
)
from .multigauge_service import MultiGaugeServiceMixin
from .store_forward import StoreAndForwardBuffer
from .stream_manager import EdgeStreamManager, FrameBroker, apply_signal_fault, encode_jpeg, render_gauge_frame
from .streamer import decode_frame_bytes
from .vision_engine.alignment import AlignmentConfig, FrameAligner, STATUS_OK as ALIGN_STATUS_OK

logger = logging.getLogger("gaugevision.main")


# ---------------------------------------------------------------------------
# Pydantic-схемы
# ---------------------------------------------------------------------------
GaugeType = Literal["pressure", "temperature", "draft", "level", "electrical", "flow"]
CameraType = Literal["device", "rtsp", "http_mjpeg", "phone_ws", "video_file"]


class RoiModel(BaseModel):
    mode: Literal["auto", "manual"] = "auto"
    cx: float = Field(0.5, ge=0.05, le=0.95)
    cy: float = Field(0.5, ge=0.05, le=0.95)
    r: float = Field(0.45, ge=0.05, le=1.0)

    @model_validator(mode="before")
    @classmethod
    def _coerce_xywh(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        if {"x", "y", "w", "h"} <= set(raw.keys()) and not ({"cx", "cy", "r"} <= set(raw.keys())):
            try:
                x = float(raw["x"])
                y = float(raw["y"])
                w = float(raw["w"])
                h = float(raw["h"])
            except (TypeError, ValueError) as exc:
                raise ValueError("ROI x/y/w/h должны быть числами") from exc
            if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0.0 or h <= 0.0:
                raise ValueError("ROI w и h должны быть положительными конечными числами")
            # Если координаты нормированы в [0, 1] и явно не заданы frame_width/frame_height
            if raw.get("frame_width") is None and raw.get("frame_height") is None and max(abs(x + w), abs(y + h)) <= 1.0:
                fw, fh = 1.0, 1.0
            else:
                fw = float(raw.get("frame_width") or max(640.0, x + w))
                fh = float(raw.get("frame_height") or max(480.0, y + h))
            if fw <= 0.0 or fh <= 0.0:
                raise ValueError("Размеры кадра ROI должны быть положительными")
            cx = max(0.05, min(0.95, (x + w / 2.0) / fw))
            cy = max(0.05, min(0.95, (y + h / 2.0) / fh))
            r = max(0.05, min(1.0, min(w / fw, h / fh) / 2.0))
            return {"mode": raw.get("mode", "manual"), "cx": cx, "cy": cy, "r": r}
        return raw


def _normalize_fiducials(raw_list: Any) -> list[dict[str, float]] | None:
    if raw_list is None:
        return None
    if not isinstance(raw_list, list):
        raise ValueError("fiducials должен быть списком точек/областей")
    out: list[dict[str, float]] = []
    for item in raw_list:
        if isinstance(item, dict):
            x = item.get("x")
            y = item.get("y")
            if x is None or y is None:
                raise ValueError("Каждый репер должен содержать x и y")
            xf, yf = float(x), float(y)
            if not (math.isfinite(xf) and math.isfinite(yf)):
                raise ValueError("Координаты репера должны быть конечными числами")
            entry: dict[str, float] = {"x": xf, "y": yf}
            if item.get("w") is not None and item.get("h") is not None:
                wf, hf = float(item["w"]), float(item["h"])
                if not (math.isfinite(wf) and math.isfinite(hf)) or wf <= 0 or hf <= 0:
                    raise ValueError("Размеры репера w/h должны быть положительными")
                entry["w"] = wf
                entry["h"] = hf
            out.append(entry)
        elif isinstance(item, (list, tuple)) and len(item) in (2, 4):
            vals = [float(v) for v in item]
            if not all(math.isfinite(v) for v in vals):
                raise ValueError("Координаты репера должны быть конечными числами")
            entry = {"x": vals[0], "y": vals[1]}
            if len(vals) == 4:
                if vals[2] <= 0 or vals[3] <= 0:
                    raise ValueError("Размеры репера w/h должны быть положительными")
                entry["w"], entry["h"] = vals[2], vals[3]
            out.append(entry)
        else:
            raise ValueError("Некорректный формат репера")
    return out


class CalibrationModel(BaseModel):
    v_min: float = 0.0
    theta_min: float = 135.0
    v_max: float = 10.0
    theta_max: float = 45.0
    direction: Literal["cw", "ccw"] = "cw"
    roi: RoiModel | None = None
    fiducials: list[dict[str, float]] | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_scale_aliases(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        if "v_min" not in data and "scale_min" in data:
            data["v_min"] = data.pop("scale_min")
        else:
            data.pop("scale_min", None)
        if "v_max" not in data and "scale_max" in data:
            data["v_max"] = data.pop("scale_max")
        else:
            data.pop("scale_max", None)
        if "fiducials" in data and data["fiducials"] is not None:
            data["fiducials"] = _normalize_fiducials(data["fiducials"])
        return data

    @field_validator("v_min", "v_max")
    @classmethod
    def _finite_val(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("значение шкалы должно быть конечным числом")
        return float(v)

    @field_validator("theta_min", "theta_max")
    @classmethod
    def _norm_angle(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("угол должен быть числом")
        return v % 360.0

    @field_validator("v_max")
    @classmethod
    def _span(cls, v: float, info: Any) -> float:
        if "v_min" in info.data and abs(v - info.data["v_min"]) < 1e-9:
            raise ValueError("V_max должен отличаться от V_min (нулевой диапазон шкалы)")
        return v

    def check_geometry(self) -> None:
        if self.direction == "cw":
            ang_span = (self.theta_max - self.theta_min) % 360.0
        else:
            ang_span = (self.theta_min - self.theta_max) % 360.0
        if ang_span < 5.0 or ang_span > 355.0:
            raise HTTPException(
                422,
                "Нулевой или вырожденный угловой размах шкалы: задайте две различимые отметки θmin и θmax",
            )
        if self.roi and self.roi.mode == "manual":
            if self.roi.cx - self.roi.r < -0.15 or self.roi.cx + self.roi.r > 1.15 \
                    or self.roi.cy - self.roi.r < -0.15 or self.roi.cy + self.roi.r > 1.15:
                raise HTTPException(422, "Область ROI выходит за пределы кадра")


class ThresholdsModel(BaseModel):
    ll_alert: float | None = None
    l_warn: float | None = None
    h_warn: float | None = None
    hh_alert: float | None = None
    lower_enabled: bool | None = None

    @field_validator("ll_alert", "l_warn", "h_warn", "hh_alert")
    @classmethod
    def _finite_thr(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("уставка должна быть конечным числом")
        return v

    def check_order(self, scale_lo: float | None = None, scale_hi: float | None = None) -> None:
        """MIN ≤ LL < L < H < HH ≤ MAX (незаданные или отключённые нижние уставки пропускаются)."""
        keys = ("h_warn", "hh_alert") if self.lower_enabled is False else (
            "ll_alert", "l_warn", "h_warn", "hh_alert"
        )
        seq = [(n, getattr(self, n)) for n in keys]
        seq = [(n, v) for n, v in seq if v is not None]
        for (n1, v1), (n2, v2) in zip(seq, seq[1:]):
            if v1 >= v2:
                raise HTTPException(
                    422,
                    f"Уставки должны строго возрастать без равных границ: {n1} ({v1}) ≥ {n2} ({v2})",
                )
        if scale_lo is not None and scale_hi is not None:
            lo, hi = min(scale_lo, scale_hi), max(scale_lo, scale_hi)
            for name, val in seq:
                if val < lo - 1e-9 or val > hi + 1e-9:
                    raise HTTPException(
                        422,
                        f"Уставка {name} ({val}) выходит за границы шкалы [{lo}…{hi}]",
                    )


class CameraCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    type: CameraType
    gauge_type: GaugeType = "pressure"
    unit: str | None = None
    source_url: str | None = Field(None, max_length=2000)
    calibration: CalibrationModel | None = None
    thresholds: ThresholdsModel | None = None


class CameraUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    type: CameraType | None = None
    gauge_type: GaugeType | None = None
    unit: str | None = None
    source_url: str | None = Field(None, max_length=2000)
    calibration: CalibrationModel | None = None
    thresholds: ThresholdsModel | None = None


class AnchorModel(BaseModel):
    """Якорная ROI прибора в долях кадра источника (SHARED_DATA_CONTRACT § 4.4)."""
    mode: Literal["auto", "manual"] = "auto"
    cx: float = Field(..., ge=0.0, le=1.0)
    cy: float = Field(..., ge=0.0, le=1.0)
    r: float = Field(..., gt=0.005, le=1.0)
    axes: list[float] | None = Field(None, min_length=2, max_length=2)
    angle: float | None = None

    @field_validator("axes")
    @classmethod
    def _axes_positive(cls, v: list[float] | None) -> list[float] | None:
        if v is not None and not all(math.isfinite(a) and 0.0 < a <= 1.0 for a in v):
            raise ValueError("полуоси — доли меньшей стороны кадра в (0; 1]")
        return v


class InstrumentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    code: str | None = Field(None, max_length=40)
    tag: str | None = Field(None, max_length=80)
    gauge_type: GaugeType = "pressure"
    unit: str | None = None
    roi: AnchorModel
    calibration: CalibrationModel | None = None
    thresholds: ThresholdsModel | None = None


class InstrumentUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    code: str | None = Field(None, max_length=40)
    tag: str | None = Field(None, max_length=80)
    gauge_type: GaugeType | None = None
    unit: str | None = None
    roi: AnchorModel | None = None
    calibration: CalibrationModel | None = None
    thresholds: ThresholdsModel | None = None
    enabled: bool | None = None


class PhoneSessionRequest(BaseModel):
    cam_id: str | None = None
    name: str | None = Field(None, max_length=200)
    gauge_type: GaugeType = "pressure"
    unit: str | None = None
    regenerate: bool = False


class DemoRunStartRequest(BaseModel):
    cam_id: str | None = None
    label: str | None = Field(None, max_length=120)


class DemoRunStopRequest(BaseModel):
    run_id: str | None = None


class DemoScenarioRequest(BaseModel):
    scenario: Literal["mixed", "nominal", "peak", "cascade"]


class AckRequest(BaseModel):
    event_id: int | None = None
    cam_id: str | None = None


class OutageToggleRequest(BaseModel):
    active: bool
    reason: str = Field("Симуляция обрыва канала АСУ ТП", max_length=200)


class ModbusFreezeRequest(BaseModel):
    frozen: bool
    reason: str = Field("Стендовая проверка зависания heartbeat без обрыва TCP", max_length=200)


class DegradeRequest(BaseModel):
    stream_id: str = Field(..., min_length=1, max_length=120)
    mode: Literal["freeze", "steam", "low_light", "glare", "packet_loss", "offline", "partial_occlusion", "recover", "none"]


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class EconomicsConfigModel(BaseModel):
    commissioning_rate: float | None = Field(None, ge=0.0, le=1.0)
    rounds_savings_per_unit_rub: int | None = Field(None, ge=0, le=10_000_000)
    opex_per_sensor_rub_yr: int | None = Field(None, ge=0, le=10_000_000)
    downtime_risk_multiplier: float | None = Field(None, ge=0.0, le=20.0)
    demo_pricing: bool | None = None

    @field_validator("commissioning_rate", "downtime_risk_multiplier")
    @classmethod
    def _finite_eco(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("экономический параметр должен быть конечным числом")
        return v


class SpecGenerateRequest(BaseModel):
    period: Literal["12h", "24h", "7d", "30d"] = "12h"
    group: str = "all"
    instrument_id: str = "all"
    mode: Literal["deterministic", "llm_enhanced"] = "deterministic"
    format: Literal["docx", "md"] = "docx"
    plant_name: str | None = Field(None, max_length=200)
    branch_name: str | None = Field(None, max_length=200)
    workshop: str | None = Field(None, max_length=200)
    customer: str | None = Field(None, max_length=200)
    contractor: str | None = Field(None, max_length=200)
    doc_number: str | None = Field(None, max_length=80)
    economics_config: EconomicsConfigModel | None = None
    selected_instrument_ids: list[str] | None = None
    optimization_plan_id: int | None = None
    optimization_budget_rub: int | None = Field(None, ge=0, le=500_000_000)
    optimization_objective: Literal["weighted_utility", "max_risk_reduction", "max_net_effect"] = "weighted_utility"


class PassportUpdateRequest(BaseModel):
    criticality_class: Literal[1, 2, 3] | None = None
    criticality_weight: float | None = Field(None, ge=0.2, le=5.0)
    hazardous_zone: bool | None = None
    mandatory_regulation: bool | None = None
    install_year: int | None = Field(None, ge=1950, le=2100)
    verification_due_date: str | None = Field(None, max_length=32)
    custom_capex_rub: int | None = Field(None, ge=0, le=50_000_000)
    custom_downtime_risk_rub_yr: int | None = Field(None, ge=0, le=100_000_000)
    notes: str | None = Field(None, max_length=500)
    equipment_id: str | None = Field(None, max_length=64)   # агрегат/оборудование: группировка приборов для аналитики

    @field_validator("criticality_weight")
    @classmethod
    def _finite_weight(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("criticality_weight должен быть конечным числом")
        return v

    @field_validator("verification_due_date")
    @classmethod
    def _valid_iso_date(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        try:
            _dt.date.fromisoformat(v.strip())
        except ValueError as exc:
            raise ValueError("verification_due_date должен быть в формате YYYY-MM-DD") from exc
        return v.strip()


class OptimizerSolveRequest(BaseModel):
    budget_rub: int = Field(500_000, ge=0, le=500_000_000)
    objective: Literal["weighted_utility", "max_risk_reduction", "max_net_effect"] = "weighted_utility"
    alpha_risk: float = Field(0.65, ge=0.0, le=1.0)
    beta_economics: float = Field(0.35, ge=0.0, le=1.0)
    max_items: int | None = Field(None, ge=1, le=1000)
    group: str = Field("all", max_length=120)
    min_per_group: dict[str, int] | None = None
    max_per_group: dict[str, int] | None = None
    mandatory_ids: list[str] | None = Field(None, max_length=250)
    excluded_ids: list[str] | None = Field(None, max_length=250)
    dependencies: dict[str, list[str]] | None = None
    auto_mandatory_critical: bool = False
    include_healthy: bool = False
    window_min: float = Field(60.0, ge=5.0, le=1440.0)
    horizon_min: float = Field(60.0, ge=5.0, le=720.0)
    include_frontier: bool = True
    time_limit_s: float = Field(2.0, ge=0.05, le=5.0)
    economics_config: EconomicsConfigModel | None = None

    @field_validator("alpha_risk", "beta_economics", "window_min", "horizon_min", "time_limit_s")
    @classmethod
    def _finite_opt_floats(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("числовой параметр оптимизатора должен быть конечным")
        return v

    @field_validator("min_per_group", "max_per_group")
    @classmethod
    def _bounded_group_quotas(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        if v is None:
            return None
        if len(v) > 50:
            raise ValueError("слишком много групп в ограничениях квот (макс. 50)")
        out: dict[str, int] = {}
        for k, cnt in v.items():
            if not k or len(k) > 120:
                raise ValueError("некорректное имя группы в квотах")
            iv = int(cnt)
            if iv < 0 or iv > 1000:
                raise ValueError(f"квота группы «{k}» должна быть в диапазоне 0..1000")
            out[k] = iv
        return out

    @field_validator("dependencies")
    @classmethod
    def _bounded_dependencies(cls, v: dict[str, list[str]] | None) -> dict[str, list[str]] | None:
        if v is None:
            return None
        if len(v) > 250:
            raise ValueError("слишком много правил зависимостей (макс. 250)")
        for k, reqs in v.items():
            if len(k) > 120 or len(reqs) > 20 or any(len(r) > 120 for r in reqs):
                raise ValueError("превышен допустимый размер графа зависимостей")
        return v


class MultiPeriodScenario(BaseModel):
    benefit_mult: float = Field(1.0, ge=0.0, le=10.0)
    capex_mult: float = Field(1.0, ge=0.0, le=10.0)


class MultiPeriodRequest(BaseModel):
    """Многопериодный план модернизации. Экономические допущения вводит пользователь явно: ставка дисконтирования
    и срок службы обязательны, значений по умолчанию нет (MATH-REQ-04)."""
    budgets: list[float] = Field(..., min_length=1, max_length=40)
    discount_rate: float = Field(..., ge=-0.5, le=5.0)
    life_years: int = Field(..., ge=1, le=100)
    carry_over: bool = False
    escalation: float | None = Field(None, ge=-0.5, le=5.0)   # None = удорожания нет (фиксируется в допущениях)
    horizon_years: int | None = Field(None, ge=1, le=200)
    objective: Literal["npv", "risk_years", "utility", "weighted"] = "npv"
    robust: Literal["expected", "maxmin"] = "expected"
    # M-02: "nominal" — бюджет по номинальному CAPEX, "robust" — по номиналу и CAPEX каждого сценария;
    # None — "robust" для maxmin, "nominal" для expected (фиксируется в ответе в budget_policy)
    budget_policy: Literal["nominal", "robust"] | None = None
    scenarios: list[MultiPeriodScenario] | None = Field(None, max_length=10)
    scenario_probs: list[float] | None = Field(None, max_length=10)
    max_items: int | None = Field(None, ge=1, le=1000)
    group: str = Field("all", max_length=120)
    mandatory_ids: list[str] | None = Field(None, max_length=250)
    excluded_ids: list[str] | None = Field(None, max_length=250)
    include_healthy: bool = False
    window_min: float = Field(60.0, ge=5.0, le=1440.0)
    horizon_min: float = Field(60.0, ge=5.0, le=720.0)
    time_limit_s: float = Field(10.0, ge=0.1, le=30.0)
    mip_rel_gap: float = Field(0.0, ge=0.0, le=0.5)
    pareto_points: int | None = Field(None, ge=2, le=20)
    economics_config: EconomicsConfigModel | None = None
    save_as: str | None = Field(None, min_length=1, max_length=160)

    @field_validator("budgets")
    @classmethod
    def _finite_budgets(cls, v: list[float]) -> list[float]:
        if any((not math.isfinite(b)) or b < 0 or b > 5e9 for b in v):
            raise ValueError("бюджеты периодов: конечные неотрицательные значения до 5 млрд")
        return v

    @field_validator("discount_rate", "escalation", "time_limit_s", "mip_rel_gap")
    @classmethod
    def _finite_scalar(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("числовой параметр должен быть конечным")
        return v

    @field_validator("escalation")
    @classmethod
    def _bounded_escalation_scale(cls, v: float | None, info) -> float | None:
        if v is not None:
            budgets = info.data.get("budgets")
            if budgets and len(budgets) > 1 and abs(math.log1p(v)) * (len(budgets) - 1) > math.log(1e6):
                raise ValueError("масштаб удорожания (1 + escalation)^(T-1) превышает допустимый предел 1e6")
        return v

    @field_validator("horizon_years")
    @classmethod
    def _valid_horizon(cls, v: int | None, info) -> int | None:
        if v is not None:
            budgets = info.data.get("budgets")
            if budgets and v < len(budgets):
                raise ValueError("horizon_years должен быть не меньше числа периодов len(budgets)")
            dr = info.data.get("discount_rate")
            if dr is not None and math.isfinite(dr) and abs(math.log1p(dr)) * v > math.log(1e9):
                raise ValueError("масштаб дисконтирования (1 + discount_rate)^horizon_years превышает допустимый предел 1e9")
        return v

    @field_validator("scenario_probs")
    @classmethod
    def _valid_scenario_probs(cls, v: list[float] | None, info) -> list[float] | None:
        if v is not None:
            if any((not math.isfinite(p)) or p < 0.0 for p in v) or abs(math.fsum(v) - 1.0) > 1e-9:
                raise ValueError("scenario_probs: конечные неотрицательные значения с суммой 1")
            scen = info.data.get("scenarios")
            exp_len = len(scen) if scen else 1
            if len(v) != exp_len:
                raise ValueError("scenario_probs: количество вероятностей должно совпадать со scenarios")
        return v

    @model_validator(mode="after")
    def _valid_effective_discount_scale(self) -> "MultiPeriodRequest":
        if self.horizon_years is None and self.discount_rate < 0.0 and math.isfinite(self.discount_rate):
            eff_h = len(self.budgets) + 10
            if -math.log1p(self.discount_rate) * eff_h > math.log(1e9):
                raise ValueError("масштаб дисконтирования (1 + discount_rate)^(-horizon) превышает допустимый предел 1e9")
        return self


class OptimizerPlanSaveRequest(OptimizerSolveRequest):
    name: str = Field(..., min_length=1, max_length=160)


def _validate_unit(gauge_type: str, unit: str | None) -> str:
    units = config.GAUGE_TYPES[gauge_type]["units"]
    if unit is None:
        return units[0]
    if unit not in units:
        raise HTTPException(422, f"Единица «{unit}» недопустима для типа «{gauge_type}». "
                                 f"Допустимо: {', '.join(units)}")
    return unit


def _validate_source(cam_type: str, url: str | None) -> str | None:
    url = (url or "").strip() or None
    if cam_type == "device":
        try:
            return validate_device_source(url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if cam_type == "phone_ws":
        return None
    if not url:
        raise HTTPException(422, "Не указан адрес потока (source_url)")
    if cam_type in ("rtsp", "http_mjpeg"):
        try:
            return validate_network_stream_url(cam_type, url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if cam_type == "video_file":
        try:
            return validate_video_file_path(url, allowed_root=config.get_videos_dir())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return url


# ---------------------------------------------------------------------------
# Хаб WebSocket-клиентов дашборда
# ---------------------------------------------------------------------------
class DashboardHub:
    """
    Рассылка событий всем дашбордам. У каждого клиента своя очередь и
    задача-отправитель: медленный клиент (смартфон в плохом Wi-Fi) не
    тормозит остальных, а конкурентные send() не перемешиваются.
    """

    QUEUE_SIZE = 300

    def __init__(self) -> None:
        self._clients: dict[WebSocket, asyncio.Queue[str]] = {}

    @property
    def count(self) -> int:
        return len(self._clients)

    def add(self, ws: WebSocket) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(self.QUEUE_SIZE)
        self._clients[ws] = q
        return q

    def remove(self, ws: WebSocket) -> None:
        self._clients.pop(ws, None)

    def broadcast(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, ensure_ascii=False, default=_json_default)
        for ws, q in list(self._clients.items()):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                # клиент не успевает — отбрасываем самое старое сообщение
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(data)


def _json_default(o: Any) -> Any:
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    return str(o)


# ---------------------------------------------------------------------------
# Сервис мониторинга: камеры, конвейеры зрения, телеметрия
# ---------------------------------------------------------------------------
def _round(v: float | None, nd: int = 4) -> float | None:
    return None if v is None else round(float(v), nd)


def _bin_series(pts: list[tuple[float, float]], width_s: float) -> list[tuple[float, float]]:
    """Средние по корзинам времени ширины width_s (время — среднее отсчётов корзины), по возрастанию."""
    bins: dict[int, list[tuple[float, float]]] = {}
    for t, v in pts:
        bins.setdefault(int(t // width_s), []).append((t, v))
    out = [(sum(p[0] for p in g) / len(g), sum(p[1] for p in g) / len(g)) for g in bins.values()]
    out.sort()
    return out


class GaugeService(MultiGaugeServiceMixin):
    def __init__(self) -> None:
        self.hub = DashboardHub()
        self.broker = FrameBroker()
        self.streams = EdgeStreamManager(self.broker, on_status=self._on_status)
        self.store_forward = StoreAndForwardBuffer()
        self.scada = ScadaGateway()
        self.dispatch = DispatchAnalyzer()
        self.predictive = PredictiveAnalyzer()
        self.interval_cal = IntervalCalibrator()
        self._cal_revs: dict[str, Any] = {}
        self._last_predictive_overview: dict[str, Any] | None = None
        self.prediction_events = PredictionEventTracker()
        # задержка event loop за последние 5 мин (таймер 250 мс): диагностика оперативного контура
        self.loop_lag_ms: collections.deque[float] = collections.deque(maxlen=1200)
        self._predictive_cache: dict[tuple[float, float, int], tuple[float, dict[str, Any]]] = {}
        self._predictive_cache_ttl_s: float = 5.0
        self._sse_clients: set[asyncio.Queue[str]] = set()
        self.bench_channels: dict[str, dict[str, Any]] = {}
        self.bench_last: dict[str, dict[str, Any]] = {}
        self._bench_tasks: dict[str, asyncio.Task] = {}
        self.executor = ThreadPoolExecutor(max_workers=config.VISION_EXECUTOR_WORKERS,
                                           thread_name_prefix="vision")
        self.analytics_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="analytics")
        self._optimizer_sem: asyncio.Semaphore | None = None
        self._active_opt_cancels: dict[str, Any] = {}
        self.cameras: dict[str, dict[str, Any]] = {}
        self.pipelines: dict[str, vision.GaugePipeline] = {}
        self.last: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._db_buffer: list[tuple[Any, ...]] = []
        self._last_db_write: dict[str, float] = {}
        self._quality_tracker = QualityIntervalTracker(config.QUALITY_INTERVAL_HEARTBEAT_S)
        self._quality_buffer: list[dict[str, Any]] = []
        self.db_flush_dropped_rows = 0
        self._bg: list[asyncio.Task] = []
        self._pending_io: set[asyncio.Task] = set()
        self.lan_ip = config.get_lan_ip()
        self.started_at = time.time()
        self.events = EventLog()
        self.sim_adapter = demo.SimulatedTelemetryAdapter(config.DEMO_SEED)
        self._sim_prev_levels: dict[str, str] = {}
        self._live_spark: dict[str, list[float]] = {}
        self.active_run: dict[str, Any] | None = None
        self.hard_collector = HardCaseCollector(
            config.get_hard_cases_dir(), max_items=config.HARD_CASES_MAX_ITEMS
        )
        self._metrics_reading_counts: dict[str, int] = {"valid": 0, "stale": 0, "rejected": 0}
        self._metrics_frame_ts: collections.deque[float] = collections.deque(maxlen=120)
        self._last_diag_event: dict[str, str | None] = {}
        self._mg_reset()

    def _broadcast_sse(self, event_name: str, payload: dict[str, Any]) -> None:
        if not self._sse_clients:
            return
        msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False, default=_json_default)}\n\n"
        for q in list(self._sse_clients):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(msg)

    def _on_sf_change(self, sf_stats: dict[str, Any]) -> None:
        msg = {"type": "store_forward", "store_forward": sf_stats}
        self.hub.broadcast(msg)
        self._broadcast_sse("store_forward", sf_stats)

    def emit(self, kind: str, **fields: Any) -> dict[str, Any]:
        """Запись в журнал событий (RAM + SQLite) и рассылка всем пультам + буфер Store-and-Forward."""
        cam_id = fields.get("cam_id")
        if cam_id and kind != "link":
            # cam_id событий прибора = instrument_id (контракт § 1.2); источник — по реестру приборов
            fields.setdefault("instrument_id", cam_id)
            inst = self.instruments.get(cam_id)
            fields.setdefault("source_id", inst["source_id"] if inst else cam_id)
        elif cam_id:
            fields.setdefault("source_id", cam_id)
        ev = self.events.add(kind, **fields)
        snap = self.events.snapshot(ev["id"]) if ev.get("has_frame") else None
        self.hub.broadcast({"type": "event", "event": ev})
        self._broadcast_sse("event", ev)
        try:
            # Персистентное сохранение события и стоп-кадра в SQLite (DEF-20)
            self._spawn_io(db.save_event(ev, snap))
            if kind in ("alarm", "link", "prediction"):
                sev = ev.get("level") or ("warning" if ev.get("text") in ("offline", "reconnecting") else "info")
                if kind == "prediction":
                    sev = "warning" if ev.get("text") == "imminent" else "info"
                self._spawn_io(self.store_forward.enqueue(
                    channel_id=str(ev.get("cam_id") or "station"),
                    payload_type="alarm" if kind in ("alarm", "prediction") else "health",
                    severity=str(sev),
                    payload={k: v for k, v in ev.items() if k != "has_frame"},
                    frame_blob=snap,
                ))
        except RuntimeError:
            pass
        return ev

    def _spawn_io(self, coro: Any) -> None:
        """Фоновая запись с удержанием ссылки: задача не теряется сборщиком мусора,
        а при остановке сервиса дожидается завершения до закрытия БД."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            raise
        self._pending_io.add(task)

        def _on_done(done_task: asyncio.Task) -> None:
            self._pending_io.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.error("Фоновая I/O-задача завершилась с ошибкой: %s", exc, exc_info=exc)

        task.add_done_callback(_on_done)

    # -- жизненный цикл ------------------------------------------------------
    async def start(self) -> None:
        self.cameras.clear()
        self.pipelines.clear()
        self.last.clear()
        self.bench_channels.clear()
        self.bench_last.clear()
        self._db_buffer.clear()
        self._last_db_write.clear()
        self._quality_tracker = QualityIntervalTracker(config.QUALITY_INTERVAL_HEARTBEAT_S)
        self._quality_buffer.clear()
        self.active_run = None
        self.hard_collector = HardCaseCollector(
            config.get_hard_cases_dir(), max_items=config.HARD_CASES_MAX_ITEMS
        )
        self._metrics_reading_counts = {"valid": 0, "stale": 0, "rejected": 0}
        self._metrics_frame_ts.clear()
        self._last_diag_event.clear()
        await db.init_db()
        await self.load_interval_calibrator()
        await auth.bootstrap_default_users()
        persisted_evs, persisted_snaps = await db.load_persisted_events(limit=config.EVENTS_MAX)
        if persisted_evs:
            self.events.restore(persisted_evs, persisted_snaps)
        self.store_forward.configure(deliver_cb=self.scada.deliver_batch, on_change=self._on_sf_change)
        await self.store_forward.start()
        await self.scada.start()
        if config.is_demo_mode():
            await self._ensure_demo_camera()
        # загрузка и прогрев YOLO (torch/CUDA) — вне event-loop, до старта конвейеров
        await asyncio.get_running_loop().run_in_executor(self.executor, vision.yolo_available)
        self._mg_reset()
        await self._mg_load()
        for cam in await db.list_cameras():
            self.cameras[cam["id"]] = cam
            self._start_camera(cam)
        if config.is_demo_mode():
            self._sim_prev_levels.clear()
            self._sync_simulated_events()
            live_cam = self.cameras.get(config.DEMO_LIVE_CAM_ID)
            if live_cam:
                self.active_run = await db.create_demo_run(
                    camera_id=live_cam["id"],
                    unit=live_cam["unit"],
                    calibration=live_cam["calibration"],
                    thresholds=live_cam["thresholds"],
                )
            self._start_demo_bench_streams()
            self._bg.append(asyncio.create_task(self._demo_sim_loop(), name="demo-sim"))
        self._bg.append(asyncio.create_task(self._architecture_sync_loop(), name="arch-sync"))
        self._bg.append(asyncio.create_task(self._db_writer(), name="db-writer"))
        self._bg.append(asyncio.create_task(self._housekeeping(), name="housekeeping"))
        self._bg.append(asyncio.create_task(self._loop_lag_monitor(), name="loop-lag"))
        logger.info("Загружено камер: %d (деморежим: %s, Edge-узел: %s)",
                    len(self.cameras), config.is_demo_mode(), config.EDGE_NODE_ID)

    async def _ensure_demo_camera(self) -> None:
        """Идемпотентно создаёт основной прибор МТП-160 в демо-БД без дубликатов."""
        spec = demo.LIVE_DEMO_SPEC
        existing = await db.get_camera(spec["id"])
        if existing is None:
            await db.create_camera(
                cam_id=spec["id"],
                name=spec["name"],
                type="phone_ws",
                gauge_type=spec["gauge_type"],
                unit=spec["unit"],
                calibration=spec["calibration"],
                thresholds=spec["thresholds"],
            )
        else:
            th = existing.get("thresholds") or {}
            if (
                th.get("lower_enabled") is False
                and th.get("ll_alert") is None
                and th.get("l_warn") is None
                and th.get("h_warn") == spec["thresholds"]["h_warn"]
                and th.get("hh_alert") == spec["thresholds"]["hh_alert"]
            ):
                await db.update_camera(spec["id"], {"thresholds": spec["thresholds"]})

    def _sync_simulated_events(self) -> None:
        """Регистрирует переходы зон уставок и обрывы связи для синтетических приборов сценария."""
        for inst in self.sim_adapter.all_instruments():
            iid = inst["id"]
            rd = inst.get("reading") or {}
            cam_label = f"{inst['code']} {inst['short_name']}"
            if not rd.get("valid"):
                if self._sim_prev_levels.get(iid) != "offline":
                    self._sim_prev_levels[iid] = "offline"
                    self.emit("link", cam_id=iid, cam_name=cam_label, text="reconnecting")
                continue
            lv = rd.get("level") or "normal"
            prev_lv = self._sim_prev_levels.get(iid, "normal")
            if prev_lv == "offline":
                self.emit("link", cam_id=iid, cam_name=cam_label, text="online")
                prev_lv = "normal"
            self._sim_prev_levels[iid] = lv
            if lv != prev_lv:
                sp = crossed_setpoint(rd.get("value"), inst["thresholds"])
                sp_val = vision._num(
                    inst["thresholds"].get(
                        {"LL": "ll_alert", "L": "l_warn", "H": "h_warn", "HH": "hh_alert"}.get(sp or "", ""),
                    )
                )
                self.emit(
                    "alarm",
                    cam_id=iid,
                    cam_name=cam_label,
                    level=lv,
                    prev_level=prev_lv,
                    value=rd.get("value"),
                    unit=inst["unit"],
                    setpoint=sp,
                    setpoint_value=sp_val,
                )

    async def set_demo_scenario(self, scenario: str) -> dict[str, Any]:
        if not config.is_demo_mode():
            raise HTTPException(409, "Сценарии симуляции доступны только в деморежиме")
        try:
            self.sim_adapter.set_scenario(scenario)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        self._sync_simulated_events()
        st = await self.demo_state()
        self.hub.broadcast({
            "type": "snapshot",
            "cameras": self.public_cameras(),
            "instruments": self.public_instruments(),
            "demo": st,
        })
        return st

    async def _demo_sim_loop(self) -> None:
        """Плавное обновление 35 синтетических приборов (1 Гц, без CV-воркеров)."""
        last_persist = 0.0
        while True:
            await asyncio.sleep(config.DEMO_SIM_INTERVAL)
            if config.is_demo_mode():
                self._sync_simulated_events()
                if self.hub.count > 0:
                    self.hub.broadcast(self.sim_adapter.tick_payload())
                now_m = time.monotonic()
                if now_m - last_persist >= config.DEMO_SIM_PERSIST_INTERVAL:
                    last_persist = now_m
                    await self._persist_simulated_readings()

    async def _persist_simulated_readings(self) -> None:
        """Пишет текущие отсчёты стендовых приборов в instrument_readings: протокол ТЗ за период
        строится по сохранённой истории SQLite для всех 36 позиций, а не только для живой камеры."""
        ts = db.utcnow_iso()
        rows = []
        for inst in self.sim_adapter.all_instruments():
            rd = inst.get("reading") or {}
            if rd.get("valid") and rd.get("value") is not None:
                rows.append((inst["id"], "simulated", ts, rd.get("value"), rd.get("level") or "normal", inst.get("unit")))
        try:
            await db.insert_instrument_readings(rows)
        except Exception as exc:
            logger.warning("Запись стендовой телеметрии: %s", exc)

    def _start_demo_bench_streams(self) -> None:
        """
        Запускает 2 лёгких стендовых Edge-видеопотока OpenCV (К1-Т01 и ТА2-Т02),
        проходящих реальный CV-конвейер, анализ качества, Adaptive FPS и Ring Buffer.
        Не меняет состав 36 приборов /api/instruments.
        """
        bench_specs = [
            ("edge-bench-k1t01", "sim-02", "Edge-камера №2 — Котёл К-1 (перегретый пар)"),
            ("edge-bench-ta2t02", "sim-12", "Edge-камера №3 — Турбина Т-2 (подшипник)"),
        ]
        for bid, sim_id, label in bench_specs:
            spec = demo.SIMULATED_BY_ID.get(sim_id)
            if not spec:
                continue
            ch = {
                "id": bid,
                "linked_inst_id": sim_id,
                "code": spec["code"],
                "name": label,
                "group": spec["group"],
                "type": "video_file",
                "source_kind": "edge_bench_cv",
                "source_url": f"rtsp://edge-ktc-01.local:554/stream/{spec['code'].lower()}",
                "unit": spec["unit"],
                "calibration": spec["calibration"],
                "thresholds": spec["thresholds"],
            }
            self.bench_channels[bid] = ch
            self.pipelines[bid] = vision.GaugePipeline(bid)
            self.streams.start_bench_stream(
                bid,
                spec,
                lambda s=spec: self.sim_adapter.value_at(s, time.time()),
            )
            self._bench_tasks[bid] = asyncio.create_task(
                self._bench_process_loop(bid), name=f"bench-cv-{bid[:10]}"
            )

    async def _sleep_with_motion_wakeup(self, stream_id: str, adaptive: Any, last_no: int, budget_s: float) -> None:
        """
        Ожидает до следующего цикла CV, периодически (~8 Гц) проверяя межкадровую
        разницу (`check_motion_wakeup`, < 0,3 мс) в режиме `eco_idle` (DEF-12).
        """
        if budget_s <= 0.05:
            await asyncio.sleep(0.05)
            return
        if adaptive.mode != "eco_idle":
            await asyncio.sleep(budget_s)
            return
        deadline = time.monotonic() + budget_s
        step = max(0.05, min(0.15, float(config.ADAPTIVE_WAKE_CHECK_INTERVAL)))
        seen_no = last_no
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            await asyncio.sleep(min(step, max(0.02, rem)))
            frm, fno = self.broker.latest_frame(stream_id)
            if frm is not None and fno != seen_no:
                seen_no = fno
                if adaptive.check_motion_wakeup(frm):
                    break

    async def _bench_process_loop(self, bench_id: str) -> None:
        """Обработка кадров стендового Edge-потока с Adaptive FPS, motion wake-up, анализом качества и Ring Buffer."""
        loop = asyncio.get_running_loop()
        last_no = 0
        adaptive = self.streams.adaptive_controller(bench_id)
        qa = self.streams.quality_analyzer(bench_id)
        ring = self.streams.ring_buffer(bench_id)
        while True:
            t0 = time.monotonic()
            try:
                ch = self.bench_channels.get(bench_id)
                pipeline = self.pipelines.get(bench_id)
                if ch is None or pipeline is None:
                    return
                fault = self.streams.get_fault(bench_id)
                frame, frame_no = self.broker.latest_frame(bench_id)
                if fault == "offline":
                    qa.set_offline("Симуляция обрыва канала", injected_fault="offline")
                    adaptive.update(value=None, span=1.0, level=None, degraded=True)
                elif frame is not None and frame_no != last_no:
                    last_no = frame_no
                    qrep = qa.analyze(frame, stream_online=True, injected_fault=fault)
                    reading, jpeg, _ = await loop.run_in_executor(
                        self.executor, self._run_pipeline, pipeline, frame, ch
                    )
                    if jpeg:
                        self.broker.publish_overlay(bench_id, jpeg)
                        ring.push(jpeg)
                    cal = ch["calibration"]
                    span = abs(float(cal.get("v_max", 10.0)) - float(cal.get("v_min", 0.0))) or 1.0
                    prev_lv = (self.bench_last.get(bench_id) or {}).get("level")
                    adaptive.update(
                        value=reading.ema_value if reading.valid else None,
                        span=span,
                        level=reading.status_level if reading.valid else None,
                        degraded=(qrep.health_status == "DEGRADED"),
                        process_ms=reading.process_ms,
                    )
                    if reading.valid and reading.status_level in ("warning", "alert") and reading.status_level != prev_lv:
                        ring.trigger(f"Выход за уставку ({reading.status_level})", reading.status_level, reading.ema_value)
                    self.bench_last[bench_id] = {
                        "ts": db.utcnow_iso(),
                        "value": _round(reading.ema_value) if reading.valid else None,
                        "angle": _round(reading.angle, 2),
                        "valid": reading.valid,
                        "level": reading.status_level if reading.valid else "stale",
                        "confidence": reading.needle_confidence,
                        "process_ms": reading.process_ms,
                    }
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[%s] bench loop: %s", bench_id, exc)
            await self._sleep_with_motion_wakeup(bench_id, adaptive, last_no, max(0.08, adaptive.interval - (time.monotonic() - t0)))

    async def _process_auto_spec_triggers(self, disp: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """
        Персистентный механизм автогенерации проектов ТЗ при критическом состоянии (DEF-20, REQ-DA-09).
        Предотвращает дубликаты через fingerprint (инструмент + первопричина + временной бакет cooldown),
        автоматически формирует .md/.docx, фиксирует статус/попытки и сохраняет на диск.
        """
        bucket = int(time.time() // max(60.0, config.AUTO_SPEC_COOLDOWN_SECONDS))
        snaps: dict[str, bytes] | None = None
        for item in disp.get("instruments") or []:
            if not item.get("critical_wear"):
                continue
            iid = str(item["id"])
            rc = str(item.get("root_cause") or "process_anomaly")
            fp = f"{iid}:{rc}:{bucket}"
            last = await db.get_last_auto_spec_trigger(iid, rc)
            if last is not None and last.get("fingerprint") != fp and last.get("status") == "completed":
                last_ts = _dt.datetime.fromisoformat(str(last["triggered_at"]))
                age_s = (_dt.datetime.now(_dt.timezone.utc) - last_ts).total_seconds()
                if age_s < config.AUTO_SPEC_COOLDOWN_SECONDS:
                    continue  # то же состояние уже задокументировано в пределах cooldown
            inc_ids = [
                int(e["id"]) for e in events
                if e.get("cam_id") == iid and e.get("kind") == "alarm" and e.get("id") is not None
            ][:10]
            trig, created = await db.create_or_get_auto_spec_trigger(
                fingerprint=fp,
                instrument_id=iid,
                code=str(item.get("code") or iid),
                name=str(item.get("name") or ""),
                group_name=str(item.get("group") or ""),
                health_score=float(item.get("health_score") or 0.0),
                root_cause=rc,
                reason=str((item.get("root_cause_meta") or {}).get("label") or rc),
                incident_ids=inc_ids,
            )
            if not created and trig.get("status") == "completed":
                continue
            if int(trig.get("attempts") or 0) >= 3:
                continue
            attempts = int(trig.get("attempts") or 0) + 1
            try:
                if snaps is None:
                    snaps = _collect_snapshots_by_inst(events)
                now_utc = _dt.datetime.now(_dt.timezone.utc)
                since_iso = (now_utc - _dt.timedelta(hours=24)).isoformat(timespec="milliseconds")
                hstats = await db.get_period_reading_stats(since_iso, now_utc.isoformat(timespec="milliseconds"), [iid])
                doc_num = f"АВТО-ТЗ-{str(item.get('code') or iid).replace(' ', '')}-{now_utc.strftime('%Y%m%d')}-{trig['id']:03d}"
                bundle = await generate_spec_bundle(
                    dispatch_overview=disp,
                    events=events,
                    snapshot_lookup=snaps,
                    period="24h",
                    instrument_id=iid,
                    requisites={"doc_number": doc_num},
                    mode="deterministic",
                    history_stats=hstats,
                    strict_scope=False,
                )
                docx_bytes = await asyncio.get_running_loop().run_in_executor(None, render_spec_docx, bundle)
                out_dir = config.get_auto_specs_dir()
                out_dir.mkdir(parents=True, exist_ok=True)
                safe_name = f"auto_spec_{trig['id']:04d}_{iid[:24]}"
                md_path = out_dir / f"{safe_name}.md"
                docx_path = out_dir / f"{safe_name}.docx"
                md_path.write_text(bundle["markdown"], encoding="utf-8")
                docx_path.write_bytes(docx_bytes)
                await db.update_auto_spec_trigger(
                    int(trig["id"]),
                    status="completed",
                    attempts=attempts,
                    doc_number=doc_num,
                    md_path=str(md_path),
                    docx_path=str(docx_path),
                    error=None,
                )
            except Exception as exc:
                await db.update_auto_spec_trigger(
                    int(trig["id"]),
                    status="failed",
                    attempts=attempts,
                    error=str(exc)[:300],
                )

    async def collect_predictive_series(
        self,
        instruments: list[dict[str, Any]],
        *,
        window_min: float = 60.0,
        now_unix: float | None = None,
    ) -> dict[str, list[tuple[float, float]]]:
        """
        Собирает реальные временные ряды `(t_unix, value)` для прогнозной аналитики:
          1. Архив SQLite (`readings` + `instrument_readings` по `COALESCE(instrument_id, camera_id)`).
          2. Живое скользящее окно `DispatchAnalyzer` (последние не сброшенные в БД точки).
          3. Для стендовых симулируемых приборов в демопрофиле (только если в SQLite ещё не
             накопилось 6 точек после свежего старта) — 15-минутный расчётный профиль симулятора.
             Для живых камер никогда не подставляются синтетические данные.

        Причинность (MATH-FIX-01, P-01): ряд формируется «по состоянию на» `now` — из архива, RAM и симулятора
        берутся только отсчёты с меткой t ≤ now, и фильтр применяется ДО усреднения по корзинам. Отсчёт, записанный
        после `now` (конкурентное поступление), не попадает ни в ряд, ни в корзину с более ранними точками.

        Ревизии шкалы (MATH-FIX-01, P-02): ряд берётся только из сегмента (calibration_rev, unit), с которым
        поступил прибор в `instruments`: архив фильтруется по этой ревизии и единице, окно RAM используется, только
        если оно помечено тем же сегментом. Точек нового сегмента мало — прогноз честно `insufficient_data`.
        """
        now = float(time.time() if now_unix is None else now_unix)
        since_dt = _dt.datetime.fromtimestamp(now - max(5.0, float(window_min)) * 60.0, tz=_dt.timezone.utc)
        until_dt = _dt.datetime.fromtimestamp(now, tz=_dt.timezone.utc)
        ids = [resolve_instrument_identity(inst).instrument_id for inst in instruments]
        keys = {resolve_instrument_identity(inst).instrument_id: DispatchAnalyzer.series_key(inst) for inst in instruments}
        db_series = await db.get_instrument_series(
            ids,
            since_iso=since_dt.isoformat(timespec="milliseconds"),
            until_iso=until_dt.isoformat(timespec="milliseconds"),
            max_per_instrument=300,
            calibration_revs={k: v[0] for k, v in keys.items() if v[0] is not None},
            units={k: v[1] for k, v in keys.items() if v[1]},
        )
        mem_key = getattr(self.dispatch, "_series_key", {})
        out: dict[str, list[tuple[float, float]]] = {}
        for inst in instruments:
            ident = resolve_instrument_identity(inst)
            iid = ident.instrument_id
            key = keys[iid]
            pts: list[tuple[float, float]] = [p for p in (db_series.get(iid) or []) if p[0] <= now]
            buf = self.dispatch._series.get(iid, ())
            if key[0] is not None and mem_key.get(iid) != key:
                buf = ()  # окно RAM другого (или неизвестного) сегмента шкалы
            mem_pts = [(p[0], p[1]) for p in buf
                       if since_dt.timestamp() <= p[0] <= now and not (len(p) > 2 and p[2] == SPARKLINE_SEED)]
            if mem_pts:
                pts.extend(mem_pts)
            # Если стендовый симулятор только что запущен и в SQLite/RAM ещё нет 6 точек — берём его историю
            if ident.source_kind == "simulated" and config.is_demo_mode():
                span_ok = len(pts) >= 6 and (max(p[0] for p in pts) - min(p[0] for p in pts)) >= 30.0
                if not span_ok:
                    sim_rows = self.sim_adapter.history_rows(iid, limit=60, window_s=min(900.0, window_min * 60.0))
                    for r in sim_rows:
                        try:
                            t_r = _dt.datetime.fromisoformat(str(r["timestamp_iso8601"]).replace("Z", "+00:00")).timestamp()
                            v_r = float(r["value"])
                            if math.isfinite(v_r) and t_r <= now:
                                pts.append((t_r, v_r))
                        except (TypeError, ValueError, KeyError):
                            continue
            if ident.source_kind != "simulated" and config.PREDICTIVE_CV_BIN_S > 0:
                pts = _bin_series(pts, config.PREDICTIVE_CV_BIN_S)
            out[iid] = pts
        return out

    @staticmethod
    def predictive_inputs(insts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Прибор без свежих кадров источника — недостоверный текущий отсчёт: прогноз отзывается, а не
        продолжается от застывшего значения."""
        return [i if demo.reading_is_live(i) or not i.get("reading") else
                {**i, "reading": {**i["reading"], "valid": False}} for i in insts]

    async def compute_predictive_overview(
        self,
        *,
        instruments: list[dict[str, Any]] | None = None,
        window_min: float = 60.0,
        horizon_min: float = 60.0,
        persist: bool = False,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        insts = instruments if instruments is not None else self.public_instruments()
        cache_key = (round(float(window_min), 1), round(float(horizon_min), 1),
                     tuple((str(i.get("id")), i.get("calibration_rev")) for i in insts))
        now_m = time.monotonic()
        if use_cache and not persist:
            cached = self._predictive_cache.get(cache_key)
            if cached is not None and (now_m - cached[0]) <= self._predictive_cache_ttl_s:
                return cached[1]
        now = time.time()
        insts = self.predictive_inputs(insts)
        series_map = await self.collect_predictive_series(insts, window_min=window_min, now_unix=now)
        loop = asyncio.get_running_loop()
        ov = await loop.run_in_executor(
            self.analytics_executor,
            lambda: self.predictive.overview(
                insts, series_map, window_min=window_min, horizon_min=horizon_min, now_unix=now
            ),
        )
        if config.PREDICTIVE_INTERVAL_CALIBRATION:
            ov = self._apply_interval_calibration(ov, insts, now)
        self._last_predictive_overview = ov
        self._predictive_cache[cache_key] = (time.monotonic(), ov)
        if len(self._predictive_cache) > 16:
            oldest_k = min(self._predictive_cache, key=lambda k: self._predictive_cache[k][0])
            self._predictive_cache.pop(oldest_k, None)
        if persist and ov.get("instruments"):
            await db.save_predictive_snapshots(ov["instruments"])
        return ov

    def _apply_interval_calibration(self, ov: dict[str, Any], insts: list[dict[str, Any]], now: float) -> dict[str, Any]:
        """Калиброванные интервалы рядом с исходными (аддитивно). Ряд калибратора привязан к ревизии калибровки
        прибора: смена ревизии сбрасывает состояние (R7). Исходные поля прогноза не изменяются."""
        revs = {str(i.get("id")): i.get("calibration_rev") for i in insts}
        items = []
        for it in ov.get("instruments") or []:
            iid = str(it.get("instrument_id"))
            rev = revs.get(iid)
            if iid in self._cal_revs and self._cal_revs[iid] != rev:
                self.interval_cal.reset(iid)
            self._cal_revs[iid] = rev
            self.interval_cal.register(it, t_origin=now, rev=rev)
            items.append(self.interval_cal.calibrate(it))
        return {**ov, "instruments": items}

    async def save_interval_calibrator(self) -> None:
        if config.PREDICTIVE_INTERVAL_CALIBRATION:
            await db.set_state("forecast_calibrator", {"state": self.interval_cal.state_dict(),
                                                       "revs": {k: v for k, v in self._cal_revs.items()}})

    async def load_interval_calibrator(self) -> None:
        if not config.PREDICTIVE_INTERVAL_CALIBRATION:
            return
        saved = await db.get_state("forecast_calibrator")
        if not saved:
            return
        try:
            self.interval_cal.load_state_dict(saved["state"])
            self._cal_revs = dict(saved.get("revs") or {})
        except Exception as exc:  # noqa: BLE001 - несовместимое состояние = старт с априорных значений
            logger.warning("Состояние калибратора интервалов не загружено: %s", exc)
            self.interval_cal = IntervalCalibrator()

    def _publish_prediction_events(self, pred_ov: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Переходы прогноза прибора (app/prediction_events.py) — в журнал, SQLite, пульты и S&F."""
        if not pred_ov:
            return []
        preds = {str(x["instrument_id"]): x for x in pred_ov.get("instruments") or [] if x.get("instrument_id")}
        revs = {iid: (self.instruments.get(iid) or {}).get("calibration_rev") for iid in preds}
        emitted: list[dict[str, Any]] = []
        for tr in self.prediction_events.update(preds, time.time(), revs):
            p = tr["pred"]
            iid = tr["instrument_id"]
            eta = p.get("eta_alert_min")
            emitted.append(self.emit(
                "prediction", cam_id=iid, cam_name=p.get("code") or p.get("name") or iid,
                level=tr["level"], value=round(float(eta), 1) if isinstance(eta, (int, float)) else None,
                unit="мин", setpoint=tr["setpoint"], setpoint_value=tr["setpoint_value"], text=tr["text"],
            ))
        return emitted

    async def run_optimizer_nonblocking(self, **kwargs: Any) -> dict[str, Any]:
        """
        Выполняет 0-1 ILP оптимизацию в выделенном пуле потоков с ограничением
        конкурентности (защита от CPU DoS) и кооперативной отменой, не блокируя
        asyncio event loop мониторинга, телеметрии и Modbus TCP.
        """
        import threading as _threading

        if self._optimizer_sem is None:
            self._optimizer_sem = asyncio.Semaphore(2)
        try:
            await asyncio.wait_for(self._optimizer_sem.acquire(), timeout=2.5)
        except asyncio.TimeoutError as exc:
            raise HTTPException(
                429,
                "Оптимизатор занят обработкой параллельных расчётов. Повторите запрос через несколько секунд.",
            ) from exc

        cancel_ev = _threading.Event()
        job_id = db.new_uuid()
        self._active_opt_cancels[job_id] = cancel_ev
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                self.analytics_executor,
                lambda: optimize_modernization_budget(**kwargs, cancel_event=cancel_ev),
            )
        except asyncio.CancelledError:
            cancel_ev.set()
            raise
        finally:
            cancel_ev.set()
            self._active_opt_cancels.pop(job_id, None)
            self._optimizer_sem.release()

    async def get_merged_passports(self, instruments: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
        insts = instruments if instruments is not None else self.public_instruments()
        stored = await db.list_passports()
        merged: dict[str, dict[str, Any]] = {}
        for inst in insts:
            ident = resolve_instrument_identity(inst)
            base = default_passport_for_instrument(inst)
            if ident.instrument_id in stored:
                merged[ident.instrument_id] = {**base, **stored[ident.instrument_id]}
            else:
                merged[ident.instrument_id] = base
        return merged

    async def _architecture_sync_loop(self) -> None:
        """Периодическая синхронизация Modbus TCP, Store-and-Forward и аналитики треков 1 и 2."""
        tick_n = 0
        while True:
            try:
                await asyncio.sleep(2.0)
                tick_n += 1
                instruments = self.public_instruments()
                events = self.events.list(limit=300)
                st_map = self.stream_telemetry_map()
                disp = self.dispatch.overview(instruments, events, st_map)
                health_by_id = {x["id"]: x["health_score"] for x in disp["instruments"]}
                # Раз в 10 с обновляем прогнозные регистры Modbus, раз в 30 с — сохраняем снапшоты в SQLite
                if tick_n == 1 or tick_n % 5 == 0:
                    pred_ov = await self.compute_predictive_overview(
                        instruments=instruments,
                        window_min=60.0,
                        horizon_min=60.0,
                        persist=(tick_n % 15 == 0),
                        use_cache=False,
                    )
                    self._publish_prediction_events(pred_ov)
                else:
                    pred_ov = self._last_predictive_overview
                pred_by_id = {
                    x["instrument_id"]: x for x in (pred_ov or {}).get("instruments") or []
                }
                sf_pending = await self.store_forward.pending_count()
                self.scada.modbus.update_from_instruments(
                    instruments,
                    health_by_id=health_by_id,
                    predictive_by_id=pred_by_id,
                    sf_pending=sf_pending,
                    # HR 905: и имитация обрыва, и реальный отказ доставки брокеру
                    outage_active=self.store_forward.outage_active or self.store_forward.delivery_failing,
                )
                if tick_n % 3 == 1:
                    await self._process_auto_spec_triggers(disp, events)
                # Каждые 2 с кладём телеметрический пакет в Store-and-Forward (при обрыве — копится на диске!)
                for inst in instruments:
                    if inst.get("source_kind") == "simulated":
                        continue
                    iid = str(inst.get("instrument_id") or inst.get("id") or "")
                    if not iid:
                        continue
                    if inst.get("meas_state") == "no_fresh_data":
                        if self._last_diag_event.get(iid) != "GAUGE_STALE":
                            self._last_diag_event[iid] = "GAUGE_STALE"
                            rd_inst = inst.get("reading") or {}
                            src_id = str(inst.get("camera_id") or inst.get("source_id") or iid)
                            await self.store_forward.enqueue(
                                channel_id=iid,
                                payload_type="health",
                                severity="warning",
                                payload={
                                    "event_type": "GAUGE_STALE",
                                    "camera_id": src_id,
                                    "instrument_id": iid,
                                    "last_valid_ts": rd_inst.get("last_valid_ts"),
                                    "text": "no_fresh_data",
                                    "ts": db.utcnow_iso(),
                                },
                            )
                crit_codes = [x["code"] for x in disp["instruments"] if x["level"] == "alert"]
                warn_codes = [x["code"] for x in disp["instruments"] if x["level"] == "warning"]
                pred_imminent = [
                    x["code"] for x in pred_by_id.values()
                    if x.get("status") == "ok" and (
                        (x.get("eta_alert_min") is not None and float(x["eta_alert_min"]) <= 30.0)
                        or float(x.get("anomaly_score") or 0.0) >= 60.0
                    )
                ]
                await self.store_forward.enqueue(
                    channel_id="ktc-telemetry" if (tick_n % 2 == 0) else config.DEMO_LIVE_CAM_ID,
                    payload_type="telemetry",
                    severity="alert" if crit_codes else ("warning" if (warn_codes or pred_imminent) else "info"),
                    payload={
                        "avg_health_score": disp["summary"]["avg_health_score"],
                        "critical_count": len(crit_codes),
                        "warning_count": len(warn_codes),
                        "critical_codes": crit_codes[:6],
                        "predictive_imminent_codes": pred_imminent[:6],
                        "scenario": self.sim_adapter.scenario if config.is_demo_mode() else "live",
                    },
                )
                if self.hub.count > 0 or self._sse_clients:
                    sf_st = await self.store_forward.stats(recent_limit=6)
                    pkt = {
                        "type": "architecture_tick",
                        "ts": db.utcnow_iso(),
                        "store_forward": sf_st,
                        "scada": self.scada.status(),
                        "avg_health_score": disp["summary"]["avg_health_score"],
                    }
                    self.hub.broadcast(pkt)
                    self._broadcast_sse("architecture", pkt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("architecture sync loop: %s", exc)

    def stream_telemetry_map(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for cid in self.cameras:
            out[cid] = self.streams.channel_telemetry(cid)
        for bid, ch in self.bench_channels.items():
            tel = self.streams.channel_telemetry(bid)
            out[bid] = tel
            if ch.get("linked_inst_id"):
                out[ch["linked_inst_id"]] = tel
        return out

    async def architecture_status(self) -> dict[str, Any]:
        streams_list = self.architecture_streams()
        sf = await self.store_forward.stats()
        sc = self.scada.status()
        online_n = sum(1 for s in streams_list if s["health_status"] == "ONLINE")
        degraded_n = sum(1 for s in streams_list if s["health_status"] == "DEGRADED")
        offline_n = sum(1 for s in streams_list if s["health_status"] == "OFFLINE")
        avg_lat = [s["inference_ms"] for s in streams_list if s.get("inference_ms")]
        avg_savings = [s["adaptive"]["cpu_savings_pct"] for s in streams_list if s.get("adaptive")]
        return {
            "ts": db.utcnow_iso(),
            "edge_node": {
                "id": config.EDGE_NODE_ID,
                "plant_name": config.PLANT_NAME,
                "uptime_s": int(time.time() - self.started_at),
                "yolo_available": vision.yolo_available(),
                "yolo_device": vision.yolo_device(),
                "channels_total": len(streams_list),
                "channels_online": online_n,
                "channels_degraded": degraded_n,
                "channels_offline": offline_n,
                "avg_inference_ms": round(sum(avg_lat) / max(1, len(avg_lat)), 1) if avg_lat else 0.0,
                "avg_cpu_savings_pct": round(sum(avg_savings) / max(1, len(avg_savings)), 1) if avg_savings else 0.0,
            },
            "streams": streams_list,
            "store_forward": sf,
            "scada": sc,
        }

    def architecture_streams(self) -> list[dict[str, Any]]:
        def _fresh_reading(cam_meta: dict[str, Any], tel: dict[str, Any], rd: dict[str, Any]) -> dict[str, Any]:
            last_valid_ts = rd.get("last_valid_ts") or (rd.get("ts") if rd.get("valid") else None)
            rd_live = {**rd, "last_valid_ts": last_valid_ts} if rd else None
            states = demo.compute_live_states(cam_meta, tel, rd_live)
            meas_state = states["meas_state"]
            is_fresh = meas_state in ("valid", "hold") and rd.get("value") is not None
            value = rd.get("value") if is_fresh else None
            level = (rd.get("level") or ("normal" if meas_state == "valid" else "stale")) if is_fresh else "stale"
            return {
                "value": value,
                "level": level,
                "valid": bool(states["has_fresh_reading"]),
                "confidence": rd.get("confidence") if is_fresh else None,
                "freshness": meas_state,
                "meas_state": meas_state,
                "reading_age_s": states["reading_age_s"],
                "frame_age_s": states["frame_age_s"],
                "quality_status": states["quality"],
                "conn_state": states["conn_state"],
                "has_fresh_frame": states["has_fresh_frame"],
                "has_fresh_reading": states["has_fresh_reading"],
                "last_valid_ts": last_valid_ts,
            }

        out: list[dict[str, Any]] = []
        for cid, cam in self.cameras.items():
            tel = self.streams.channel_telemetry(cid)
            rd = self.last.get(cid) or {}
            pub = self.public_camera(cam)
            fresh = _fresh_reading(cam, tel, rd)
            out.append({
                "id": cid,
                "code": pub.get("code") or cid[:8],
                "name": cam["name"],
                "group": pub.get("group") or "Котлоагрегаты",
                "type": cam["type"],
                "source_url": mask_url_credentials(cam.get("source_url")) or ("wss://android-phone" if cam["type"] == "phone_ws" else "local"),
                "is_bench": False,
                "status": tel.get("status", "offline"),
                "health_status": tel["quality"]["health_status"],
                "fps": tel.get("fps", 0.0),
                "frames_total": tel.get("frames_total", 0),
                "fail_count": tel.get("fail_count", 0),
                "last_error": tel.get("last_error"),
                "inference_ms": rd.get("process_ms") or tel["adaptive"]["inference_ms"],
                "unit": cam["unit"],
                **fresh,
                "quality": tel["quality"],
                "adaptive": tel["adaptive"],
                "ring_buffer": tel["ring_buffer"],
                "injected_fault": tel.get("injected_fault"),
                "frame_url": f"/api/architecture/streams/{cid}/frame.jpg",
            })
        for bid, ch in self.bench_channels.items():
            tel = self.streams.channel_telemetry(bid)
            rd = self.bench_last.get(bid) or {}
            fresh = _fresh_reading(ch, tel, rd)
            out.append({
                "id": bid,
                "code": ch["code"],
                "name": ch["name"],
                "group": ch["group"],
                "type": "rtsp_bench",
                "source_url": ch["source_url"],
                "is_bench": True,
                "status": tel.get("status", "offline"),
                "health_status": tel["quality"]["health_status"],
                "fps": tel.get("fps", 0.0),
                "frames_total": tel.get("frames_total", 0),
                "fail_count": tel.get("fail_count", 0),
                "last_error": tel.get("last_error"),
                "inference_ms": rd.get("process_ms") or tel["adaptive"]["inference_ms"],
                "unit": ch["unit"],
                **fresh,
                "quality": tel["quality"],
                "adaptive": tel["adaptive"],
                "ring_buffer": tel["ring_buffer"],
                "injected_fault": tel.get("injected_fault"),
                "frame_url": f"/api/architecture/streams/{bid}/frame.jpg",
            })
        return out

    async def stop(self) -> None:
        all_tasks = list(self._tasks.values()) + list(self._bench_tasks.values()) + self._bg
        for t in all_tasks:
            t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        self._tasks.clear()
        self._bench_tasks.clear()
        self._bg.clear()
        await self.streams.stop_all()
        if self._pending_io:
            # последние события и тревоги сохраняются до закрытия БД и очереди
            await asyncio.wait(list(self._pending_io), timeout=10.0)
        await self.scada.stop()
        await self.store_forward.close()
        self._quality_buffer.extend(self._quality_tracker.flush_open())
        await self._flush_db()
        with contextlib.suppress(Exception):
            await self.save_interval_calibrator()
        await db.close_db()
        from . import multigauge

        old_executor = getattr(self, "executor", None)
        old_analytics = getattr(self, "analytics_executor", None)
        if old_executor is not None:
            old_executor.shutdown(wait=False, cancel_futures=True)
            self.executor = ThreadPoolExecutor(
                max_workers=config.VISION_EXECUTOR_WORKERS,
                thread_name_prefix="vision",
            )
        if old_analytics is not None:
            old_analytics.shutdown(wait=False, cancel_futures=True)
            self.analytics_executor = ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="analytics",
            )
        multigauge.shutdown_pool(wait=False, cancel_futures=True)

    def _start_camera(self, cam: dict[str, Any]) -> None:
        cam_id = cam["id"]
        self.pipelines[cam_id] = vision.GaugePipeline(
            cam_id,
            hard_collector=self.hard_collector if config.HARD_CASES_ENABLED else None,
        )
        try:
            self.streams.start_camera(
                cam_id, cam["type"], cam.get("source_url"),
                allowed_video_root=config.get_videos_dir() if cam["type"] == "video_file" else None,
            )
        except Exception as exc:  # сбой одной камеры не должен мешать остальным
            logger.error("Не удалось запустить поток %s: %s", cam_id, exc)
        old = self._tasks.pop(cam_id, None)
        if old:
            old.cancel()
        self._tasks[cam_id] = asyncio.create_task(self._process_loop(cam_id),
                                                  name=f"process-{cam_id[:8]}")

    async def _stop_camera(self, cam_id: str, drop_frames: bool = True) -> None:
        task = self._tasks.pop(cam_id, None)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.streams.stop_camera(cam_id, drop_frames=drop_frames)

    # -- статусы потоков -----------------------------------------------------
    async def _on_status(self, cam_id: str, status: str) -> None:
        cam = self.cameras.get(cam_id)
        if cam is None:
            return
        cam["status"] = status
        try:
            await db.set_camera_status(cam_id, status)
        except Exception as exc:
            logger.warning("DB status %s: %s", cam_id, exc)
        self.hub.broadcast({"type": "status", "cam_id": cam_id, "status": status,
                            "stream": self.streams.info(cam_id)})
        self.emit("link", cam_id=cam_id, cam_name=cam["name"], text=status)

    # -- конвейер зрения ------------------------------------------------------
    @staticmethod
    def _run_pipeline(pipeline: vision.GaugePipeline, frame: np.ndarray,
                      cam: dict[str, Any]) -> tuple[vision.GaugeReading, bytes | None, bytes | None]:
        reading = pipeline.process(frame, cam["calibration"], cam["thresholds"], cam["unit"])
        jpeg = None
        if reading.overlay is not None:
            ov = reading.overlay
            h, w = ov.shape[:2]
            if w > config.PREVIEW_MAX_WIDTH:
                k = config.PREVIEW_MAX_WIDTH / float(w)
                ov = cv2.resize(ov, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
            jpeg = encode_jpeg(ov, 78)
            reading.overlay = None
        snap = None
        if reading.snapshot is not None:
            snap = encode_jpeg(reading.snapshot, config.SNAPSHOT_JPEG_QUALITY)
            reading.snapshot = None
        return reading, jpeg, snap

    async def _process_loop(self, cam_id: str) -> None:
        """Анализ свежих кадров камеры с Adaptive FPS, контролем качества и Ring Buffer."""
        loop = asyncio.get_running_loop()
        adaptive = self.streams.adaptive_controller(cam_id)
        qa = self.streams.quality_analyzer(cam_id)
        ring = self.streams.ring_buffer(cam_id)
        last_no = 0
        while True:
            t0 = time.monotonic()
            try:
                cam = self.cameras.get(cam_id)
                pipeline = self.pipelines.get(cam_id)
                if cam is None or pipeline is None:
                    return
                fault = self.streams.get_fault(cam_id)
                frame, frame_no = self.broker.latest_frame(cam_id)
                if fault == "offline":
                    qa.set_offline("Симуляция обрыва канала", injected_fault="offline")
                    adaptive.update(value=None, span=1.0, level=None, degraded=True)
                elif frame is not None and frame_no != last_no:
                    last_no = frame_no
                    eff_frame = apply_signal_fault(frame, fault) if fault in ("steam", "low_light", "glare", "partial_occlusion") else frame
                    # анализ качества кадра (2-5 мс) — в пул потоков, а не в цикл событий (IND-REQ-04)
                    qrep = await loop.run_in_executor(
                        self.executor, lambda: qa.analyze(eff_frame, stream_online=True, injected_fault=fault))
                    if self.is_multi(cam_id):
                        # несколько приборов в кадре: один проход детектора на весь источник
                        views = self.multi_views(cam_id)
                        res, jpeg, snaps = await loop.run_in_executor(
                            self.executor, self._run_multi, self.mg_processor(cam_id), eff_frame, views)
                        if jpeg:
                            self.broker.publish_overlay(cam_id, jpeg)
                            ring.push(jpeg)
                        self._mg_after_frame(cam_id, views, res, snaps, adaptive,
                                             degraded=(qrep.health_status == "DEGRADED"))
                    else:
                        cam_rev = int((self.instruments.get(cam_id) or {}).get("calibration_rev") or 0)
                        reading, jpeg, snap = await loop.run_in_executor(
                            self.executor, self._run_pipeline, pipeline, eff_frame, cam)
                        if jpeg:
                            self.broker.publish_overlay(cam_id, jpeg)
                            ring.push(jpeg)
                        cal = cam.get("calibration") or {}
                        span = abs(float(cal.get("v_max", 10.0)) - float(cal.get("v_min", 0.0))) or 1.0
                        adaptive.update(
                            value=reading.ema_value if reading.valid else None,
                            span=span,
                            level=reading.status_level if reading.valid else None,
                            degraded=(qrep.health_status == "DEGRADED"),
                            process_ms=reading.process_ms,
                        )
                        self._on_reading(cam_id, {**cam, "calibration_rev": cam_rev}, reading, snap)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("[%s] ошибка конвейера: %s", cam_id[:8], exc)
            await self._sleep_with_motion_wakeup(cam_id, adaptive, last_no, max(0.05, adaptive.interval - (time.monotonic() - t0)))

    def _invalidate_instrument_series(self, inst_id: str) -> None:
        """Смена шкалы или единицы прибора (MATH-FIX-01, P-02): окно RAM, спарклайн, кэш и последний обзор прогноза
        прежней шкалы больше не используются; состояние калибратора интервалов прибора сбрасывается."""
        self.dispatch.forget_series(inst_id)
        self._live_spark.pop(inst_id, None)
        self._predictive_cache.clear()
        self._last_predictive_overview = None
        self.interval_cal.reset(inst_id)
        self._cal_revs.pop(inst_id, None)

    def _reset_instrument_filter(self, inst_id: str, source_id: str) -> None:
        mp = self.mg.get(source_id)
        if mp is not None and inst_id in mp.pipelines:
            mp.pipelines[inst_id].reset()
        elif inst_id in self.pipelines:
            self.pipelines[inst_id].reset(keep_roi=True)

    def _on_reading(self, cam_id: str, cam: dict[str, Any], r: vision.GaugeReading,
                    snap: bytes | None = None, source_id: str | None = None) -> None:
        """Отсчёт прибора cam_id (= instrument_id; для однокамерного источника — id камеры)."""
        source_id = source_id or cam_id
        inst_row = self.instruments.get(cam_id) or {}
        cal_rev = int(inst_row.get("calibration_rev") or 0)
        used_rev = cam.get("calibration_rev")
        if used_rev is not None and int(used_rev) != cal_rev:
            # кадр обрабатывался по прежней шкале, пока инженер её менял: такой отсчёт не принадлежит
            # ни старой, ни новой ревизии — отбрасывается, сглаживание прибора начинается заново
            self._reset_instrument_filter(cam_id, source_id)
            return
        ts = db.utcnow_iso()
        prev = self.last.get(cam_id) or {}
        if prev.get("calibration_rev") is not None and int(prev["calibration_rev"]) != cal_rev:
            # первый отсчёт новой ревизии шкалы: спарклайн прежней шкалы не продолжается (P-02)
            self._live_spark.pop(cam_id, None)
        stream_info = self.streams.info(source_id)
        out_of_scale = bool(r.debug.get("out_of_scale"))

        last_valid_ts = ts if r.valid else prev.get("last_valid_ts")
        last_valid_value = _round(r.ema_value) if r.valid else prev.get("last_valid_value")
        last_valid_level = r.status_level if r.valid else prev.get("last_valid_level")
        awaiting_post_cal = False if r.valid else bool(prev.get("awaiting_post_cal"))

        shown_val = None if awaiting_post_cal else _round(r.ema_value)
        shown_level = r.status_level if r.valid else (None if awaiting_post_cal else last_valid_level)

        state: dict[str, Any] = {
            "schema": "gv.reading/1",
            "instrument_id": cam_id,
            "source_id": source_id,
            "unit": cam.get("unit"),
            "invalid_reason": None if r.valid else r.debug.get("invalid_reason"),
            "calibration_rev": cal_rev,
            "track": r.debug.get("track"),
            "ts": ts,
            "last_frame_ts": stream_info.get("last_frame_utc") or ts,
            "value": shown_val,
            "raw_value": _round(r.value),
            "angle": _round(r.angle, 2),
            "valid": r.valid,
            "out_of_scale": out_of_scale,
            "awaiting_post_cal": awaiting_post_cal,
            "confidence": r.needle_confidence,
            "level": shown_level,
            "last_valid_value": last_valid_value,
            "last_valid_level": last_valid_level,
            "dial_found": r.dial_found,
            "dial_source": r.dial_source,
            "method": r.debug.get("needle_method"),
            "vision_engine": r.debug.get("vision_engine") or config.VISION_ENGINE_VERSION,
            "vision_profile": r.debug.get("vision_profile") or vision.get_vision_profile(),
            "needle_ms": r.debug.get("needle_ms"),
            "process_ms": r.process_ms,
            "geom": r.debug.get("geom"),
            "last_valid_ts": last_valid_ts,
            "event_type": r.debug.get("event_type"),
            "postprocess_status": r.debug.get("postprocess_status"),
        }
        state.update(demo.compute_live_states(cam, stream_info, state))
        self._metrics_frame_ts.append(time.monotonic())
        if r.valid:
            self._metrics_reading_counts["valid"] += 1
        elif r.debug.get("invalid_reason") in {
            "rejected_rate",
            "camera_shifted",
            "partial_occlusion",
            "occluded",
            "severe_glare",
            "unreadable_dial",
            "scale_not_visible",
            "out_of_scale",
            "low_confidence",
            "low_confidence_unconfirmed",
        }:
            self._metrics_reading_counts["rejected"] += 1
        else:
            self._metrics_reading_counts["stale"] += 1
        if r.valid and shown_val is not None:
            buf = self._live_spark.setdefault(cam_id, [])
            buf.append(float(shown_val))
            if len(buf) > 24:
                del buf[:-24]
            state["sparkline"] = list(buf)
        elif cam_id in self._live_spark:
            state["sparkline"] = list(self._live_spark[cam_id])
        self.last[cam_id] = state
        self.hub.broadcast({"type": "reading", "cam_id": cam_id, **state})
        # периоды недостоверности (причина, состояние качества) — в журнал интервалов, а не «дырой» в истории
        usable = bool(r.valid and shown_val is not None)
        if usable and config.PREDICTIVE_INTERVAL_CALIBRATION:
            self.interval_cal.observe(cam_id, time.time(), float(shown_val), rev=cal_rev)
        self._quality_buffer.extend(self._quality_tracker.observe(
            cam_id, ts, usable, state=state.get("quality"),
            reason=None if usable else (state.get("invalid_reason") or ("awaiting_post_cal" if awaiting_post_cal else None)),
            calibration_rev=cal_rev, mono=time.monotonic()))

        # Переходы зон уставок фиксируются только по достоверному измерению CV
        diag_ev_type = r.debug.get("event_type")
        if r.valid:
            self._last_diag_event.pop(cam_id, None)
        elif diag_ev_type in ("CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"):
            if self._last_diag_event.get(cam_id) != diag_ev_type:
                self._last_diag_event[cam_id] = diag_ev_type
                try:
                    self._spawn_io(self.store_forward.enqueue(
                        channel_id=cam_id,
                        payload_type="alarm",
                        severity="critical" if diag_ev_type == "CAMERA_SHIFTED" else "warning",
                        payload={
                            "event_type": diag_ev_type,
                            "camera_id": source_id,
                            "instrument_id": cam_id,
                            "confidence": r.needle_confidence,
                            "ts": ts,
                            "event_payload": dict(r.debug.get("event_payload") or {}),
                        },
                        frame_blob=snap,
                    ))
                except RuntimeError:
                    pass

        if r.valid and r.ema_value is not None:
            prev_valid_level = prev.get("last_valid_level") or "normal"
            if r.status_level != prev_valid_level:
                sp = crossed_setpoint(state["value"], cam["thresholds"])
                if r.status_level in ("warning", "alert"):
                    self.streams.ring_buffer(source_id).trigger(
                        f"Превышение уставки {sp or r.status_level}", r.status_level, state["value"]
                    )
                self.emit(
                    "alarm",
                    cam_id=cam_id,
                    cam_name=cam["name"],
                    instrument_id=cam_id,
                    source_id=source_id,
                    level=r.status_level,
                    prev_level=prev_valid_level,
                    value=state["value"],
                    unit=cam["unit"],
                    setpoint=sp,
                    setpoint_value=vision._num(
                        cam["thresholds"].get(
                            {"LL": "ll_alert", "L": "l_warn", "H": "h_warn", "HH": "hh_alert"}.get(sp or "", ""),
                        )
                    ),
                    snapshot=snap if r.status_level != "normal" else None,
                )

        now = time.monotonic()
        if r.valid and r.ema_value is not None and \
                now - self._last_db_write.get(cam_id, 0.0) >= config.DB_WRITE_INTERVAL:
            self._last_db_write[cam_id] = now
            active_run_id: str | None = None
            if self.active_run and self.active_run.get("camera_id") == cam_id \
                    and self.active_run.get("ended_at") is None:
                active_run_id = self.active_run["id"]
                self.active_run["readings_count"] = int(self.active_run.get("readings_count") or 0) + 1
            self._db_buffer.append((
                source_id,
                ts,
                float(r.ema_value),
                None if r.angle is None else float(r.angle),
                r.status_level,
                cam["unit"],
                active_run_id,
                cam_id,
                cal_rev,
                state.get("quality"),
                r.needle_confidence,
                None,  # source_ts: источники кадров метку своих часов пока не передают (NULL, не серверное время)
                measurement_key(cam_id, state.get("last_frame_ts") or ts, cal_rev),
                state.get("vision_engine"),
                state.get("vision_profile"),
            ))

    # -- фоновые задачи -------------------------------------------------------
    async def _flush_db(self) -> None:
        if self._quality_buffer:
            qrows, self._quality_buffer = self._quality_buffer, []
            qrows = [q for q in qrows if q["instrument_id"] in self.instruments or q["instrument_id"] in self.cameras]
            try:
                await db.upsert_quality_intervals(qrows)
            except Exception as exc:
                logger.error("Ошибка записи интервалов недостоверности (%d): %s", len(qrows), exc)
                self._quality_buffer = (qrows + self._quality_buffer)[-config.DB_FLUSH_RETRY_MAX_ROWS:]
        if not self._db_buffer:
            return
        rows, self._db_buffer = self._db_buffer, []
        rows = [r for r in rows if r[0] in self.cameras]
        try:
            await db.insert_readings(rows)
        except Exception as exc:
            # пачка возвращается в буфер и повторится: вставка идемпотентна (measurement_key), дублей не будет;
            # память ограничена, при переполнении теряются самые старые строки и это считается
            merged = rows + self._db_buffer
            over = max(0, len(merged) - config.DB_FLUSH_RETRY_MAX_ROWS)
            if over:
                self.db_flush_dropped_rows += over
            self._db_buffer = merged[over:]
            logger.error("Ошибка записи телеметрии (%d строк, повтор, потеряно всего %d): %s", len(rows),
                         self.db_flush_dropped_rows, exc)

    async def _db_writer(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            await self._flush_db()

    async def _loop_lag_monitor(self) -> None:
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.25)
            self.loop_lag_ms.append(max(0.0, (time.perf_counter() - t - 0.25) * 1000.0))

    def loop_lag_summary(self) -> dict[str, float | int | None]:
        vals = sorted(self.loop_lag_ms)
        if not vals:
            return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
        q = lambda f: round(vals[min(len(vals) - 1, int(f * (len(vals) - 1)))], 1)  # noqa: E731
        return {"n": len(vals), "p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": round(vals[-1], 1)}

    async def collect_metrics_snapshot(self) -> dict[str, Any]:
        """Собирает срез оперативных метрик для /metrics и /reduced."""
        fps_vals: list[float] = []
        for cam_id in self.cameras:
            info = self.streams.info(cam_id)
            if isinstance(info, dict) and info.get("fps") is not None:
                try:
                    fps_vals.append(float(info["fps"]))
                except (TypeError, ValueError):
                    pass
        if fps_vals:
            fps = sum(fps_vals) / len(fps_vals)
        elif len(self._metrics_frame_ts) >= 2:
            span = max(1e-3, self._metrics_frame_ts[-1] - self._metrics_frame_ts[0])
            fps = (len(self._metrics_frame_ts) - 1) / span
        else:
            fps = 0.0

        now_epoch = time.time()
        ages: list[float] = []
        seen_readings: list[dict[str, Any]] = list(self.last.values())
        if not seen_readings:
            for inst in self.public_instruments():
                rd = inst.get("reading")
                if isinstance(rd, dict):
                    seen_readings.append(rd)
        for rd in seen_readings:
            ts_raw = rd.get("last_valid_ts") or rd.get("ts")
            if isinstance(ts_raw, str) and ts_raw:
                try:
                    dt = _dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    ages.append(max(0.0, now_epoch - dt.timestamp()))
                except ValueError:
                    pass
        age_p95 = compute_p95(ages)

        try:
            mqtt_depth = await self.store_forward.pending_count()
        except Exception:
            mqtt_depth = 0

        total_counts = sum(self._metrics_reading_counts.values())
        if total_counts > 0:
            valid_ratio = self._metrics_reading_counts["valid"] / total_counts
            stale_ratio = self._metrics_reading_counts["stale"] / total_counts
            rejected_ratio = self._metrics_reading_counts["rejected"] / total_counts
        elif seen_readings:
            v_cnt = s_cnt = r_cnt = 0
            for rd in seen_readings:
                st, _, _ = classify_diagnostic_status({"reading": rd})
                if st == "VALID":
                    v_cnt += 1
                elif st in ("CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"):
                    r_cnt += 1
                else:
                    s_cnt += 1
            n = len(seen_readings)
            valid_ratio, stale_ratio, rejected_ratio = v_cnt / n, s_cnt / n, r_cnt / n
        else:
            valid_ratio = stale_ratio = rejected_ratio = 0.0

        return {
            "fps": round(fps, 4),
            "reading_age_p95_seconds": round(age_p95, 4),
            "mqtt_queue_depth": int(mqtt_depth),
            "valid_ratio": round(valid_ratio, 6),
            "stale_ratio": round(stale_ratio, 6),
            "rejected_ratio": round(rejected_ratio, 6),
            "hard_cases_buffered": self.hard_collector.count(),
        }

    async def _housekeeping(self) -> None:
        """Раз в час: актуализация LAN IP, раз в сутки — очистка старой истории."""
        last_prune = 0.0
        while True:
            try:
                self.lan_ip = config.get_lan_ip()
                await db.prune_sessions()
                await self.save_interval_calibrator()
                if time.time() - last_prune > 86400:
                    removed = await db.prune_history(config.HISTORY_KEEP_DAYS)
                    last_prune = time.time()
                    if removed:
                        logger.info("Удалено устаревших отсчётов: %d", removed)
            except Exception as exc:
                logger.warning("housekeeping: %s", exc)
            await asyncio.sleep(3600)

    # -- CRUD и единая модель приборов --------------------------------------
    def public_camera(self, cam: dict[str, Any]) -> dict[str, Any]:
        cam_id = cam["id"]
        st_info = self.streams.info(cam_id)
        rd_raw = self.last.get(cam_id)
        states = demo.compute_live_states(cam, st_info, rd_raw)
        rd, diag_status, inv_reason = apply_freshness_contract(cam, states, rd_raw)
        raw_cam = {
            **cam,
            "source_url": mask_url_credentials(cam.get("source_url")),
            "status": self.streams.status_of(cam_id),
            "stream": st_info,
            "reading": rd,
        }
        is_demo_primary = config.is_demo_mode() and cam_id == config.DEMO_LIVE_CAM_ID
        pos = 1 if is_demo_primary else (list(self.cameras.keys()).index(cam_id) + 1 if cam_id in self.cameras else 1)
        out = demo.unify_camera(raw_cam, grid_pos=pos, is_primary_demo=is_demo_primary)
        out.update(self.instrument_fields(cam_id))
        out["diagnostic_status"] = diag_status
        out["invalid_reason"] = inv_reason
        return out

    def public_cameras(self) -> list[dict[str, Any]]:
        return [self.public_camera(c) for c in self.cameras.values()]

    def _unified_source(self, cam: dict[str, Any], grid_pos: int) -> dict[str, Any]:
        """Основной прибор источника на пульте; код позиции из реестра приборов, если задан инженером."""
        out = demo.unify_camera(self.public_camera(cam), grid_pos=grid_pos, is_primary_demo=False)
        code = (self.instruments.get(cam["id"]) or {}).get("code")
        if code:
            out["code"] = code
        return out

    def public_instruments(self) -> list[dict[str, Any]]:
        """Единый список приборов пульта (в демопрофиле: 36 позиций — 1 живая + 35 симуляция)."""
        if not config.is_demo_mode():
            out: list[dict[str, Any]] = []
            for c in self.cameras.values():
                out.append(self._unified_source(c, grid_pos=len(out) + 1))
                # дополнительные приборы источника — сразу за его основным прибором (Multi-Gauge)
                for inst in self.secondary_instruments(c["id"]):
                    out.append(self.public_instrument(inst, grid_pos=len(out) + 1))
            return out
        out = []
        primary = self.cameras.get(config.DEMO_LIVE_CAM_ID)
        if primary:
            out.append(self.public_camera(primary))
        out.extend(self.sim_adapter.all_instruments())
        extra_pos = len(out) + 1
        if primary:
            for inst in self.secondary_instruments(primary["id"]):
                out.append(self.public_instrument(inst, grid_pos=extra_pos))
                extra_pos += 1
        for cid, cam in self.cameras.items():
            if cid == config.DEMO_LIVE_CAM_ID:
                continue
            out.append(self._unified_source(cam, grid_pos=extra_pos))
            extra_pos += 1
            for inst in self.secondary_instruments(cid):
                out.append(self.public_instrument(inst, grid_pos=extra_pos))
                extra_pos += 1
        return out

    async def demo_state(self) -> dict[str, Any]:
        if not config.is_demo_mode():
            return {"enabled": False, "db_path": str(config.get_db_path()), "active_run": None, "runs": []}
        await self._flush_db()
        if self.active_run:
            fresh = await db.get_demo_run(self.active_run["id"])
            if fresh:
                self.active_run = fresh
        runs = await db.list_demo_runs(config.DEMO_LIVE_CAM_ID, limit=20)
        return {
            "enabled": True,
            "live_cam_id": config.DEMO_LIVE_CAM_ID,
            "total_positions": config.DEMO_TOTAL_POSITIONS,
            "simulator_url": config.simulator_url(),
            "stale_seconds": config.READING_STALE_SECONDS,
            "db_path": str(config.get_db_path()),
            "scenario": self.sim_adapter.scenario,
            "scenarios": list(demo.DEMO_SCENARIOS),
            "groups": list(demo.DEMO_GROUPS),
            "preset": demo.LIVE_DEMO_SPEC,
            "active_run": self.active_run,
            "runs": runs,
        }

    async def start_demo_run(self, cam_id: str | None = None, label: str | None = None) -> dict[str, Any]:
        await self._flush_db()
        target_id = cam_id or (config.DEMO_LIVE_CAM_ID if config.is_demo_mode() else next(iter(self.cameras), None))
        if not target_id or target_id not in self.cameras:
            raise HTTPException(404, "Живой прибор для записи прогона не найден")
        cam = self.cameras[target_id]
        self.active_run = await db.create_demo_run(
            camera_id=target_id,
            label=(label or "").strip() or None,
            unit=cam["unit"],
            calibration=cam["calibration"],
            thresholds=cam["thresholds"],
        )
        self.hub.broadcast({"type": "demo_run", "run": self.active_run})
        return self.active_run

    async def stop_demo_run(self, run_id: str | None = None) -> dict[str, Any]:
        await self._flush_db()
        rid = run_id or (self.active_run["id"] if self.active_run else None)
        if not rid:
            raise HTTPException(404, "Активный прогон не найден")
        stopped = await db.finish_demo_run(rid)
        if stopped is None:
            raise HTTPException(404, "Прогон не найден")
        if self.active_run and self.active_run["id"] == rid:
            self.active_run = stopped
        self.hub.broadcast({"type": "demo_run", "run": stopped})
        return stopped

    async def add_camera(self, data: CameraCreate) -> dict[str, Any]:
        unit = _validate_unit(data.gauge_type, data.unit)
        source = _validate_source(data.type, data.source_url)
        cal_dict = None
        if data.calibration:
            data.calibration.check_geometry()
            cal_dict = data.calibration.model_dump()
        scale_lo = cal_dict["v_min"] if cal_dict else db.DEFAULT_CALIBRATION["v_min"]
        scale_hi = cal_dict["v_max"] if cal_dict else db.DEFAULT_CALIBRATION["v_max"]
        if data.thresholds:
            data.thresholds.check_order(scale_lo, scale_hi)
        cam = await db.create_camera(
            name=data.name.strip(), type=data.type, gauge_type=data.gauge_type, unit=unit,
            source_url=source,
            calibration=cal_dict,
            thresholds=data.thresholds.model_dump() if data.thresholds else None,
        )
        self.cameras[cam["id"]] = cam
        await self._mg_reload_source(cam["id"])
        self._start_camera(cam)
        out = self.public_camera(cam)
        self.hub.broadcast({"type": "camera_added", "camera": out})
        self.emit("config", cam_id=cam["id"], cam_name=cam["name"], text="added")
        return out

    async def update_camera(self, cam_id: str, data: CameraUpdate) -> dict[str, Any]:
        cam = self.cameras.get(cam_id)
        if cam is None:
            raise HTTPException(404, "Прибор не найден")
        patch = data.model_dump(exclude_unset=True)
        gauge_type = patch.get("gauge_type", cam["gauge_type"])
        if "unit" in patch or "gauge_type" in patch:
            unit = patch.get("unit")
            if unit is None and cam["unit"] in config.GAUGE_TYPES[gauge_type]["units"]:
                unit = cam["unit"]
            patch["unit"] = _validate_unit(gauge_type, unit)
        new_type = patch.get("type", cam["type"])
        restart = False
        if "type" in patch or "source_url" in patch:
            patch["source_url"] = _validate_source(new_type, patch.get("source_url", cam.get("source_url")))
            restart = (new_type != cam["type"]) or (patch["source_url"] != cam.get("source_url"))

        reset_roi = False
        scale_changed = False
        eff_cal = cam["calibration"]
        if data.calibration is not None:
            data.calibration.check_geometry()
            patch["calibration"] = data.calibration.model_dump()
            eff_cal = patch["calibration"]
            reset_roi = eff_cal.get("roi") != cam["calibration"].get("roi")
            scale_keys = ("v_min", "v_max", "theta_min", "theta_max", "direction")
            scale_changed = any(eff_cal.get(k) != cam["calibration"].get(k) for k in scale_keys)

        unit_changed = "unit" in patch and patch["unit"] != cam["unit"]

        if data.thresholds is not None:
            data.thresholds.check_order(eff_cal.get("v_min"), eff_cal.get("v_max"))
            thr_dump = data.thresholds.model_dump()
            if thr_dump.get("lower_enabled") is False:
                thr_dump["ll_alert"] = None
                thr_dump["l_warn"] = None
            patch["thresholds"] = thr_dump
        elif scale_changed:
            # Если меняются границы шкалы, проверяем совместимость сохранённых уставок
            cur_thr = ThresholdsModel(**cam["thresholds"])
            cur_thr.check_order(eff_cal.get("v_min"), eff_cal.get("v_max"))

        updated = await db.update_camera(cam_id, patch)
        if updated is None:
            raise HTTPException(404, "Прибор не найден")
        self.cameras[cam_id] = updated
        await self._mg_reload_source(cam_id)
        mp = self.mg.get(cam_id)
        if mp is not None and cam_id in mp.pipelines and (reset_roi or scale_changed or unit_changed):
            mp.pipelines[cam_id].reset()
        if scale_changed or unit_changed:
            self._invalidate_instrument_series(cam_id)
        if restart:
            await self._stop_camera(cam_id)
            self.last.pop(cam_id, None)
            self._start_camera(updated)
        elif (reset_roi or scale_changed or unit_changed) and cam_id in self.pipelines:
            self.pipelines[cam_id].reset(keep_roi=not reset_roi)
            prev_last = self.last.get(cam_id)
            if prev_last and (scale_changed or unit_changed):
                # Не наследуем сглаженное значение старой шкалы как новое измерение
                prev_last["value"] = None
                prev_last["raw_value"] = None
                prev_last["valid"] = False
                prev_last["level"] = None
                prev_last["awaiting_post_cal"] = True
        elif "thresholds" in patch and cam_id in self.last:
            prev_last = self.last[cam_id]
            if prev_last.get("valid") and prev_last.get("value") is not None:
                new_lv = vision.classify_level(prev_last["value"], updated["thresholds"])
                prev_lv = prev_last.get("last_valid_level") or "normal"
                prev_last["level"] = new_lv
                prev_last["last_valid_level"] = new_lv
                if new_lv != prev_lv:
                    sp = crossed_setpoint(prev_last["value"], updated["thresholds"])
                    self.emit(
                        "alarm", cam_id=cam_id, cam_name=updated["name"],
                        level=new_lv, prev_level=prev_lv, value=prev_last["value"], unit=updated["unit"],
                        setpoint=sp,
                        setpoint_value=vision._num(updated["thresholds"].get(
                            {"LL": "ll_alert", "L": "l_warn", "H": "h_warn", "HH": "hh_alert"}.get(sp or "", ""),
                        )),
                    )

        # Синхронизация активного демопрогона при смене конфигурации
        if self.active_run and self.active_run.get("camera_id") == cam_id and self.active_run.get("ended_at") is None:
            await self._flush_db()
            fresh_run = await db.get_demo_run(self.active_run["id"])
            has_rows = int((fresh_run or {}).get("readings_count") or 0) > 0
            if (scale_changed or unit_changed) and has_rows:
                # Смена шкалы или единицы во время записи открывает новый чистый прогон
                self.active_run = await db.create_demo_run(
                    camera_id=cam_id,
                    unit=updated["unit"],
                    calibration=updated["calibration"],
                    thresholds=updated["thresholds"],
                )
            else:
                self.active_run = await db.update_demo_run_config(
                    self.active_run["id"],
                    unit=updated["unit"],
                    calibration=updated["calibration"],
                    thresholds=updated["thresholds"],
                    reset_start=not has_rows,
                )
            self.hub.broadcast({"type": "demo_run", "run": self.active_run})

        out = self.public_camera(updated)
        self.hub.broadcast({"type": "camera_updated", "camera": out})
        changed = [k for k in ("name", "type", "source_url", "gauge_type", "unit", "calibration", "thresholds")
                   if k in patch and patch[k] != cam.get(k)]
        if changed:
            self.emit("config", cam_id=cam_id, cam_name=updated["name"], text=",".join(changed))
        return out

    async def delete_camera(self, cam_id: str) -> None:
        if config.is_demo_mode() and cam_id == config.DEMO_LIVE_CAM_ID:
            raise HTTPException(409, "Основной прибор демонстрации закреплён за позицией 01 и не удаляется в демопрофиле")
        cam = self.cameras.get(cam_id)
        if cam is None:
            raise HTTPException(404, "Прибор не найден")
        await self._stop_camera(cam_id)
        self.streams.revoke_phone_token(cam_id)
        self.cameras.pop(cam_id, None)
        self.pipelines.pop(cam_id, None)
        self.last.pop(cam_id, None)
        self._mg_forget_source(cam_id)
        self._last_db_write.pop(cam_id, None)
        self._db_buffer = [r for r in self._db_buffer if r[0] != cam_id]
        self._quality_tracker.forget(cam_id)
        self._quality_buffer = [q for q in self._quality_buffer if q["instrument_id"] != cam_id]
        await db.delete_camera(cam_id)
        self.hub.broadcast({"type": "camera_deleted", "cam_id": cam_id})
        self.events.forget_camera(cam_id)
        self.emit("config", cam_id=cam_id, cam_name=cam["name"], text="deleted")

    async def restart_camera(self, cam_id: str) -> dict[str, Any]:
        cam = self.cameras.get(cam_id)
        if cam is None:
            raise HTTPException(404, "Прибор не найден")
        await self._stop_camera(cam_id, drop_frames=False)
        self._start_camera(cam)
        return self.public_camera(cam)


service = GaugeService()


# ---------------------------------------------------------------------------
# Приложение
# ---------------------------------------------------------------------------
@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    default_handler = loop.get_exception_handler()

    def _quiet_resets(lp: asyncio.AbstractEventLoop, ctx: dict[str, Any]) -> None:
        # Windows Proactor: клиент закрыл вкладку/потерял Wi-Fi -> WinError 10054. Не авария.
        if isinstance(ctx.get("exception"), (ConnectionResetError, ConnectionAbortedError)):
            logger.debug("Соединение сброшено клиентом: %s", ctx.get("exception"))
            return
        if default_handler:
            default_handler(lp, ctx)
        else:
            lp.default_exception_handler(ctx)

    loop.set_exception_handler(_quiet_resets)
    # uvicorn уже настроил журналы: маскируем ?token= в access-логе и пароли в URL
    install_log_redaction()
    await service.start()
    try:
        yield
    finally:
        await service.stop()


def _api_docs_enabled() -> bool:
    import os

    return config.is_demo_mode() or os.environ.get("GAUGEVISION_ENABLE_API_DOCS", "").strip() == "1"


_docs_enabled = _api_docs_enabled()
app = FastAPI(
    title=__app_name__,
    version=__version__,
    lifespan=lifespan,
    docs_url="/api/docs" if _docs_enabled else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=10 * 1024 * 1024)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Санитизирует NaN/Infinity в ошибках валидации FastAPI/Pydantic, исключая HTTP 500 (DEF-09)."""
    safe_errors = sanitize_non_finite(exc.errors())
    return JSONResponse({"detail": safe_errors}, status_code=422)


@app.middleware("http")
async def _security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
    # Дополнительная CSRF-проверка Origin для изменяющих запросов с cookie-сессией (defense-in-depth к SameSite=Strict)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.cookies.get(auth.SESSION_COOKIE_NAME):
        origin_hdr = (request.headers.get("origin") or "").strip()
        if origin_hdr:
            from urllib.parse import urlsplit as _urlsplit
            host_hdr = (request.headers.get("host") or "").strip().lower()
            try:
                ohost = (_urlsplit(origin_hdr).netloc or "").lower()
            except ValueError:
                ohost = ""
            allowed_cors = {o.strip().lower() for o in config.CORS_ORIGINS.split(",") if o.strip()}
            if ohost != host_hdr and origin_hdr.lower() not in allowed_cors:
                return JSONResponse({"detail": "Отклонено политикой CSRF (несовпадение Origin)"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self'; connect-src 'self' wss: ws:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    # Строгий CORS: только явно разрешённые origins (никогда не '*')
    origin = request.headers.get("origin")
    if origin and config.CORS_ORIGINS:
        allowed = {o.strip() for o in config.CORS_ORIGINS.split(",") if o.strip()}
        if origin in allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
    if request.url.path in ("/", "/index.html", "/capture", "/capture.html", "/reduced") \
            or request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


def _no_signal_jpeg() -> bytes:
    img = np.full((360, 640, 3), (32, 28, 24), np.uint8)
    cv2.putText(img, "NO SIGNAL", (190, 190), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (90, 90, 90), 3, cv2.LINE_AA)
    return encode_jpeg(img, 70) or b""


NO_SIGNAL = _no_signal_jpeg()


# -- страницы ----------------------------------------------------------------
@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def page_index() -> FileResponse:
    return FileResponse(config.STATIC_DIR / "index.html")


@app.get("/capture", include_in_schema=False)
@app.get("/capture.html", include_in_schema=False)
async def page_capture() -> FileResponse:
    return FileResponse(config.STATIC_DIR / "capture.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="28" '
           'fill="#0f172a" stroke="#22c55e" stroke-width="5"/><line x1="32" y1="32" x2="48" y2="18" '
           'stroke="#f59e0b" stroke-width="5" stroke-linecap="round"/></svg>')
    return Response(svg, media_type="image/svg+xml")


@app.get("/reduced", include_in_schema=False)
async def page_reduced(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> HTMLResponse:
    """Аварийный Reduced UI без тяжёлых JS-фреймворков (T-11)."""
    instruments = service.public_instruments()
    known_ids = {str(item.get("id")) for item in instruments}
    for inst_id, rd in service.last.items():
        if inst_id not in known_ids:
            instruments.append({
                "id": inst_id,
                "code": inst_id,
                "name": inst_id,
                "unit": rd.get("unit") or "",
                "reading": rd,
            })
    snap = await service.collect_metrics_snapshot()
    html_body = render_reduced_html(
        instruments,
        hard_cases_count=int(snap["hard_cases_buffered"]),
        hard_cases_max=service.hard_collector.max_items,
        fps=float(snap["fps"]),
        mqtt_queue_depth=int(snap["mqtt_queue_depth"]),
        generated_at=db.utcnow_iso(),
    )
    return HTMLResponse(content=html_body, status_code=200)


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(
    _user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> Response:
    """Метрики в текстовом формате Prometheus / OpenMetrics (T-11)."""
    snap = await service.collect_metrics_snapshot()
    body = render_prometheus_metrics(
        fps=float(snap["fps"]),
        reading_age_p95_seconds=float(snap["reading_age_p95_seconds"]),
        mqtt_queue_depth=int(snap["mqtt_queue_depth"]),
        valid_ratio=float(snap["valid_ratio"]),
        stale_ratio=float(snap["stale_ratio"]),
        rejected_ratio=float(snap["rejected_ratio"]),
        hard_cases_buffered=int(snap["hard_cases_buffered"]),
    )
    return Response(content=body, media_type=PROMETHEUS_CONTENT_TYPE, status_code=200)


@app.get("/api/v1/hard-cases")
async def api_hard_cases_list(
    limit: int = Query(200, ge=1, le=1000),
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    """Список накопленных трудных кропов (T-10)."""
    items = await asyncio.to_thread(service.hard_collector.list_cases, limit=limit)
    return {
        "count": len(items),
        "max_items": service.hard_collector.max_items,
        "items": items,
    }


@app.get("/api/v1/hard-cases/export.zip")
async def api_hard_cases_export_zip(
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> Response:
    """Экспорт всех накопленных трудных кропов и метаданных в ZIP (T-10)."""
    try:
        zip_bytes = await asyncio.to_thread(service.hard_collector.export_zip_bytes)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="hard_cases.zip"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/v1/edge/esp32/frame")
async def api_edge_esp32_frame(
    request: Request,
    gauge_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """HTTP-приёмник снимков ESP32-CAM (multipart/form-data или raw image/jpeg, T-22)."""
    token = request.headers.get("x-device-token") or request.query_params.get("device_token")
    if not verify_device_token(token):
        raise HTTPException(401, "Неверный или отсутствующий X-Device-Token")

    body = await request.body()
    content_type = request.headers.get("content-type", "")
    try:
        image_bytes, form_fields = await asyncio.to_thread(
            parse_multipart_or_raw_image, body, content_type
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if not image_bytes:
        raise HTTPException(400, "Изображение не найдено в теле запроса")

    frame = await asyncio.to_thread(decode_jpeg_bytes, image_bytes)
    if frame is None:
        raise HTTPException(400, "Не удалось декодировать JPEG/PNG-кадр")

    raw_gid = gauge_id or request.headers.get("x-gauge-id") or form_fields.get("gauge_id")
    try:
        gid = validate_gauge_id(raw_gid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    cam_meta = service.cameras.get(gid) or {}
    calibration = cam_meta.get("calibration") or dict(DEFAULT_ESP32_CALIBRATION)
    thresholds = cam_meta.get("thresholds") or dict(DEFAULT_ESP32_THRESHOLDS)
    unit = str(cam_meta.get("unit") or "bar")

    pipeline = service.pipelines.get(gid)
    if pipeline is None:
        dynamic_count = sum(1 for k in service.pipelines if k not in service.cameras and k not in service.bench_channels)
        if dynamic_count >= config.MAX_DYNAMIC_EDGE_PIPELINES:
            raise HTTPException(429, "Превышен лимит динамических ESP32-приборов")
        pipeline = vision.GaugePipeline(
            gid,
            hard_collector=service.hard_collector if config.HARD_CASES_ENABLED else None,
        )
        service.pipelines[gid] = pipeline

    result = await asyncio.to_thread(
        process_esp32_frame,
        frame,
        gauge_id=gid,
        pipeline=pipeline,
        calibration=calibration,
        thresholds=thresholds,
        unit=unit,
        device_authenticated=True,
    )
    snapshot = result.pop("reading_snapshot")
    service.last[gid] = snapshot
    return result


class AlignmentTestRequest(BaseModel):
    instrument_id: str | None = None
    camera_id: str | None = None
    calibration: CalibrationModel | None = None
    fiducials: list[Any] | None = None
    reference_image_base64: str | None = None
    frame_image_base64: str | None = None
    test_shift_dx: float = Field(8.0, ge=-500.0, le=500.0)
    test_shift_dy: float = Field(-6.0, ge=-500.0, le=500.0)
    test_rotation_deg: float = Field(3.0, ge=-45.0, le=45.0)


def _draw_test_fiducial(img: np.ndarray, x: int, y: int, w: int, h: int, seed: int) -> None:
    cv2.rectangle(img, (x, y), (x + w, y + h), (235, 238, 242), -1)
    cv2.rectangle(img, (x, y), (x + w, y + h), (15, 18, 22), 2)
    cv2.rectangle(img, (x + 4, y + 4), (x + max(6, w // 2), y + max(6, h // 2)), (20, 20, 20), -1)
    cv2.circle(img, (x + (3 * w) // 4, y + (3 * h) // 4), max(3, w // 6), (25, 25, 25), -1)
    if seed % 2 == 0:
        cv2.line(img, (x + 5, y + h - 5), (x + w - 5, y + 5), (30, 30, 30), 2)
    else:
        cv2.line(img, (x + 5, y + 5), (x + w - 5, y + h - 5), (30, 30, 30), 2)


def _fiducials_to_boxes(
    fiducials: list[dict[str, float]] | None, frame_shape: tuple[int, int]
) -> list[tuple[int, int, int, int]] | None:
    if not fiducials:
        return None
    h, w = frame_shape[:2]
    boxes: list[tuple[int, int, int, int]] = []
    for item in fiducials:
        fw = int(round(item.get("w") or 48.0))
        fh = int(round(item.get("h") or 48.0))
        fw = max(16, min(fw, max(16, w // 3)))
        fh = max(16, min(fh, max(16, h // 3)))
        if "w" in item and "h" in item:
            x = int(round(item["x"]))
            y = int(round(item["y"]))
        else:
            x = int(round(item["x"] - fw / 2.0))
            y = int(round(item["y"] - fh / 2.0))
        x = max(0, min(w - fw, x))
        y = max(0, min(h - fh, y))
        boxes.append((x, y, fw, fh))
    return boxes if len(boxes) >= 2 else None


def _decode_b64_image(raw_b64: str) -> np.ndarray | None:
    cleaned = raw_b64.split(",", 1)[1] if "," in raw_b64 else raw_b64
    raw = base64.b64decode(cleaned, validate=True)
    return decode_frame_bytes(raw)


def _run_alignment_test(
    *,
    ref_frame: np.ndarray | None,
    test_frame: np.ndarray | None,
    calib: dict[str, Any],
    thresholds: dict[str, Any],
    unit: str,
    fiducials: list[dict[str, float]] | None,
    shift_dx: float,
    shift_dy: float,
    rotation_deg: float,
) -> dict[str, Any]:
    v_min = float(calib.get("v_min", 0.0))
    v_max = float(calib.get("v_max", 10.0))
    span = abs(v_max - v_min) or 10.0

    if ref_frame is None:
        ref_w, ref_h = 640, 480
        mid_val = v_min + 0.4 * (v_max - v_min)
        ref_frame = render_gauge_frame(
            code="ALIGN", name="Alignment Test", unit=unit,
            value=mid_val, v_min=v_min, v_max=v_max, width=ref_w, height=ref_h,
        )
        boxes = _fiducials_to_boxes(fiducials, (ref_h, ref_w)) or [(36, 36, 48, 48), (556, 40, 48, 48)]
        for idx, (bx, by, bw, bh) in enumerate(boxes):
            _draw_test_fiducial(ref_frame, bx, by, bw, bh, idx)
    else:
        boxes = _fiducials_to_boxes(fiducials, ref_frame.shape[:2])

    if test_frame is None:
        h, w = ref_frame.shape[:2]
        mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), rotation_deg, 1.0)
        mat[0, 2] += shift_dx
        mat[1, 2] += shift_dy
        test_frame = cv2.warpAffine(ref_frame, mat, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)

    aligner = FrameAligner(AlignmentConfig.from_app_config())
    aligner.set_reference(ref_frame, fiducials=boxes)
    res = aligner.align(test_frame)

    error_pct: float | None = None
    if res.ok and res.aligned_frame is not None:
        pipe = vision.GaugePipeline("align-test", alignment_enabled=False, postprocess_enabled=False)
        cal_clean = {k: v for k, v in calib.items() if k != "fiducials"}
        r_ref = pipe.process(ref_frame, cal_clean, thresholds, unit, with_overlay=False)
        pipe.reset()
        r_ali = pipe.process(res.aligned_frame, cal_clean, thresholds, unit, with_overlay=False)
        if r_ref.valid and r_ali.valid and r_ref.value is not None and r_ali.value is not None:
            error_pct = round(abs(float(r_ali.value) - float(r_ref.value)) / span * 100.0, 4)
        else:
            # Fallback geometric error estimate if needle wasn't readable on a custom image
            geom_err = math.hypot(abs(res.dx) - abs(shift_dx), abs(res.dy) - abs(shift_dy))
            error_pct = round(min(100.0, geom_err / max(1.0, min(ref_frame.shape[:2])) * 100.0), 4)

    return {
        "status": res.status,
        "ok": res.ok,
        "method": res.method,
        "error_pct": error_pct,
        "scale_error_pct": error_pct,
        "dx": round(float(res.dx), 3),
        "dy": round(float(res.dy), 3),
        "shift_px": round(float(res.shift_px), 3),
        "rotation_deg": round(float(res.rotation_deg), 3),
        "scale": round(float(res.scale), 4),
        "confidence": round(float(res.confidence), 4),
        "reason": res.reason,
        "fiducials_used": len(boxes) if boxes else 0,
    }


@app.post("/api/v1/alignment/test")
async def api_alignment_test(
    req: AlignmentTestRequest,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    """Прогоняет реальный FrameAligner (cv/alignment.py) и возвращает ошибку шкалы и статус."""
    target_id = req.instrument_id or req.camera_id
    cam_meta: dict[str, Any] = {}
    if target_id:
        if target_id in service.cameras:
            cam_meta = service.cameras[target_id]
        elif target_id in service.instruments:
            cam_meta = service.instrument_view(service.instruments[target_id])

    calib = dict(cam_meta.get("calibration") or db.DEFAULT_CALIBRATION)
    if req.calibration is not None:
        req.calibration.check_geometry()
        calib = {**calib, **req.calibration.model_dump(exclude_none=True)}
    thresholds = dict(cam_meta.get("thresholds") or db.DEFAULT_THRESHOLDS)
    unit = str(cam_meta.get("unit") or "МПа")

    raw_fids = req.fiducials if req.fiducials is not None else calib.get("fiducials")
    try:
        fiducials = _normalize_fiducials(raw_fids) if raw_fids is not None else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    ref_frame: np.ndarray | None = None
    if req.reference_image_base64:
        try:
            ref_frame = await asyncio.to_thread(_decode_b64_image, req.reference_image_base64)
        except Exception as exc:
            raise HTTPException(400, "Невалидный reference_image_base64") from exc
        if ref_frame is None:
            raise HTTPException(400, "Не удалось декодировать reference_image_base64")
    elif target_id:
        src_id = (service.instruments.get(target_id) or {}).get("source_id") or target_id
        live_frame, _ = service.broker.latest_frame(src_id)
        if live_frame is not None:
            ref_frame = live_frame.copy()

    test_frame: np.ndarray | None = None
    if req.frame_image_base64:
        try:
            test_frame = await asyncio.to_thread(_decode_b64_image, req.frame_image_base64)
        except Exception as exc:
            raise HTTPException(400, "Невалидный frame_image_base64") from exc
        if test_frame is None:
            raise HTTPException(400, "Не удалось декодировать frame_image_base64")

    return await asyncio.to_thread(
        _run_alignment_test,
        ref_frame=ref_frame,
        test_frame=test_frame,
        calib=calib,
        thresholds=thresholds,
        unit=unit,
        fiducials=fiducials,
        shift_dx=req.test_shift_dx,
        shift_dy=req.test_shift_dy,
        rotation_deg=req.test_rotation_deg,
    )


@app.post("/api/v1/calibration/ocr-suggest")
async def api_calibration_ocr_suggest(
    request: Request,
    ocr_text: str | None = Query(default=None),
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    """Одноразовый OCR-помощник калибровки шкалы (T-22)."""
    body = await request.body()
    content_type = request.headers.get("content-type", "").lower()

    frame: np.ndarray | None = None
    text_candidate: str | None = ocr_text

    if content_type.startswith("application/json"):
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(400, "Невалидный JSON в запросе") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "Ожидался JSON-объект")
        if not text_candidate and isinstance(payload.get("ocr_text"), str):
            text_candidate = payload["ocr_text"]
        img_b64 = payload.get("image_base64")
        if isinstance(img_b64, str) and img_b64.strip():
            raw_b64 = img_b64.split(",", 1)[1] if "," in img_b64 else img_b64
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
                frame = await asyncio.to_thread(decode_jpeg_bytes, raw_bytes)
            except Exception as exc:
                raise HTTPException(400, "Невалидный image_base64") from exc
    else:
        try:
            image_bytes, form_fields = await asyncio.to_thread(
                parse_multipart_or_raw_image, body, request.headers.get("content-type", "")
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not text_candidate and form_fields.get("ocr_text"):
            text_candidate = form_fields["ocr_text"]
        if image_bytes:
            frame = await asyncio.to_thread(decode_jpeg_bytes, image_bytes)

    if frame is None and not (text_candidate and text_candidate.strip()):
        raise HTTPException(400, "Передайте изображение манометра или ocr_text")

    suggestion = await asyncio.to_thread(
        suggest_scale_calibration,
        frame=frame,
        ocr_text=text_candidate,
    )
    return suggestion.to_dict()


# -- аутентификация и RBAC (DEF-07) ------------------------------------------
@app.post("/api/auth/login")
async def api_auth_login(req: LoginRequest, request: Request) -> JSONResponse:
    ip = request.client.host if request.client else None
    retry_after = auth.login_retry_after(req.username, ip)
    if retry_after is not None:
        await db.log_audit(username=req.username, role=None, action="LOGIN_LOCKED", target="/api/auth/login", status_code=429, ip=ip)
        raise HTTPException(
            429,
            f"Слишком много неудачных попыток входа. Повторите через {retry_after} с",
            headers={"Retry-After": str(retry_after)},
        )
    sess = await auth.authenticate_user(req.username, req.password)
    if sess is None:
        auth.register_login_failure(req.username, ip)
        await db.log_audit(username=req.username, role=None, action="LOGIN_FAILED", target="/api/auth/login", status_code=401, ip=ip)
        raise HTTPException(401, "Неверное имя пользователя или пароль")
    auth.reset_login_failures(req.username, ip)
    await db.log_audit(username=sess["username"], role=sess["role"], action="LOGIN_OK", target="/api/auth/login", status_code=200, ip=ip)
    resp = JSONResponse({
        "ok": True,
        "username": sess["username"],
        "role": sess["role"],
        "permissions": sess["permissions"],
        "expires_at": sess["expires_at"],
        "token": sess["token"],
    })
    resp.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=sess["token"],
        httponly=True,
        samesite="strict",
        secure=(request.url.scheme == "https"),
        max_age=config.SESSION_TTL_SECONDS,
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request) -> JSONResponse:
    tok = auth.extract_token_from_request(request)
    if tok:
        sess = await auth.resolve_session(tok)
        await db.delete_session(auth.hash_token(tok))
        if sess:
            await db.log_audit(
                username=sess.get("username"),
                role=sess.get("role"),
                action="LOGOUT",
                target="/api/auth/logout",
                status_code=200,
                ip=request.client.host if request.client else None,
            )
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
async def api_auth_me(request: Request) -> dict[str, Any]:
    sess = await auth.get_optional_user(request)
    if sess is None:
        return {
            "authenticated": False,
            "auth_required": auth.is_auth_required(),
            "username": None,
            "role": None,
            "permissions": [],
        }
    return {
        "authenticated": True,
        "auth_required": auth.is_auth_required(),
        "username": sess["username"],
        "role": sess["role"],
        "permissions": auth.ROLE_PERMISSIONS.get(sess["role"], []),
        "expires_at": sess["expires_at"],
    }


@app.get("/api/auth/users")
async def api_auth_users(_user: dict[str, Any] = Depends(auth.require_role("admin"))) -> list[dict[str, Any]]:
    return await db.list_users()


@app.get("/api/auth/audit")
async def api_auth_audit(
    limit: int = Query(100, ge=1, le=500),
    _user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> list[dict[str, Any]]:
    return await db.list_audit_log(limit=limit)


# -- справочники и сервис -----------------------------------------------------
@app.get("/api/meta")
async def api_meta(request: Request) -> dict[str, Any]:
    from .cert_gen import cert_fingerprint
    fingerprint = None
    with contextlib.suppress(Exception):
        fingerprint = cert_fingerprint()
    sess = await auth.get_optional_user(request)
    if auth.is_auth_required() and sess is None:
        # До входа — только справочники для экрана входа: без путей, адресов и состояния объекта
        return {
            "app": __app_name__,
            "version": __version__,
            "gauge_types": config.GAUGE_TYPES,
            "camera_types": list(config.CAMERA_TYPES),
            "trend_windows": list(config.TREND_WINDOWS),
            "trend_default": config.TREND_WINDOW_DEFAULT,
            "demo_mode": config.is_demo_mode(),
            "auth_required": True,
            "authenticated": False,
            "user": None,
            "stale_seconds": config.READING_STALE_SECONDS,
            "disclaimer": LEGAL_DISCLAIMER,
        }
    return {
        "app": __app_name__,
        "version": __version__,
        "lan_ip": service.lan_ip,
        "port": config.HTTPS_PORT,
        "urls": [f"https://localhost:{config.HTTPS_PORT}", f"https://{service.lan_ip}:{config.HTTPS_PORT}"],
        "gauge_types": config.GAUGE_TYPES,
        "camera_types": list(config.CAMERA_TYPES),
        "trend_windows": list(config.TREND_WINDOWS),
        "trend_default": config.TREND_WINDOW_DEFAULT,
        "ema_alpha": config.EMA_ALPHA,
        "process_fps": config.PROCESS_FPS,
        "phone_fps": config.PHONE_CAPTURE_FPS,
        "yolo": vision.yolo_available(),
        "yolo_device": vision.yolo_device(),
        "vision_engine": vision.vision_engine_status(),
        "cert_sha256": fingerprint,
        "dashboards": service.hub.count,
        "uptime_s": int(time.time() - service.started_at),
        "demo_mode": config.is_demo_mode(),
        "auth_required": auth.is_auth_required(),
        "authenticated": sess is not None,
        "user": {"username": sess["username"], "role": sess["role"], "permissions": auth.ROLE_PERMISSIONS.get(sess["role"], [])} if sess else None,
        "fault_injection_allowed": auth.is_fault_injection_allowed(),
        "disclaimer": LEGAL_DISCLAIMER,
        "db_path": str(config.get_db_path()),
        "stale_seconds": config.READING_STALE_SECONDS,
        "simulator_url": config.simulator_url(),
        "demo": await service.demo_state(),
    }


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    counts: dict[str, int] = {"online": 0, "reconnecting": 0, "offline": 0}
    for cam_id in service.cameras:
        st = service.streams.status_of(cam_id)
        counts[st] = counts.get(st, 0) + 1
    return {
        "ok": True,
        "cameras": len(service.cameras),
        "status": counts,
        "vision_profile": vision.get_vision_profile(),
        "loop_lag_ms": service.loop_lag_summary(),
    }


class VisionProfileRequest(BaseModel):
    profile: Literal["legacy", "eco", "balanced", "precision"]


@app.get("/api/vision/status")
async def api_vision_status(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> dict[str, Any]:
    return vision.vision_engine_status()


@app.get("/api/vision/models")
async def api_vision_models(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> dict[str, Any]:
    from .vision_engine.registry import get_registry
    return {"models": get_registry().list_models()}


@app.post("/api/vision/profile")
async def api_vision_set_profile(
    body: VisionProfileRequest,
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    prev = vision.get_vision_profile()
    active = vision.set_vision_profile(body.profile)
    if active != prev:
        service.emit("config", cam_id=None, cam_name="Vision Engine",
                     text=f"vision_profile:{prev}->{active}")
        await db.log_audit(
            username=_user.get("username"),
            role=_user.get("role"),
            action="SET_VISION_PROFILE",
            target=f"{prev}->{active}",
            status_code=200,
            ip=request.client.host if request.client else None,
        )
    return vision.vision_engine_status()


@app.get("/api/cert.pem", include_in_schema=False)
async def api_cert() -> FileResponse:
    if not config.CERT_FILE.exists():
        raise HTTPException(404, "Сертификат не найден")
    return FileResponse(config.CERT_FILE, media_type="application/x-x509-ca-cert",
                        filename="gaugevision-cert.pem")


# -- камеры и единый реестр приборов ------------------------------------------
@app.get("/api/cameras")
async def api_cameras(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> list[dict[str, Any]]:
    return service.public_cameras()


@app.get("/api/instruments")
async def api_instruments(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> list[dict[str, Any]]:
    return service.public_instruments()


@app.get("/api/instruments/{inst_id}/history")
async def api_instrument_history(
    inst_id: str,
    limit: int = Query(120, ge=1, le=5000),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    if inst_id in demo.SIMULATED_BY_ID:
        if not config.is_demo_mode():
            raise HTTPException(404, "Симулируемый прибор доступен только в демопрофиле")
        return service.sim_adapter.history_rows(inst_id, limit=limit)
    pub = _instrument_public(inst_id)
    await service._flush_db()
    rows = await db.get_history(inst_id, limit)
    return [
        {
            "id": r["id"],
            "timestamp_iso8601": r["timestamp"],
            "instrument_id": pub.get("code") or inst_id,
            "source_kind": pub.get("source_kind", "phone_cv"),
            "value": r["value"],
            "unit": r.get("unit") or pub["unit"],
            "raw_angle_deg": r["raw_angle"],
            "status_level": r["status_level"],
            "calibration_rev": r.get("calibration_rev"),
        }
        for r in rows
        if r["value"] is not None
    ]


@app.get("/api/instruments/{inst_id}/export.csv")
async def api_instrument_export_csv(
    inst_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    if inst_id in demo.SIMULATED_BY_ID:
        if not config.is_demo_mode():
            raise HTTPException(404, "Симулируемый прибор доступен только в демопрофиле")
        spec = demo.SIMULATED_BY_ID[inst_id]
        rows = service.sim_adapter.history_rows(inst_id, limit=120)
        lines = ["timestamp_iso8601;instrument_id;source_kind;value;unit;raw_angle_deg;status_level"]
        for r in rows:
            lines.append(
                f"{r['timestamp_iso8601']};{r['instrument_id']};simulated;{r['value']:.4f};{r['unit']};;{r['status_level']}"
            )
        return _csv_response("\n".join(lines) + "\n", f"{spec['code']}_{spec['short_name']}", f"sim_{inst_id}")
    if inst_id in service.cameras:
        return await api_export_csv(inst_id, format="demo")
    pub = _instrument_public(inst_id)
    await service._flush_db()
    csv_text = await db.export_csv(inst_id, demo_format=True, instrument_id=pub.get("code") or inst_id,
                                   source_kind=pub.get("source_kind", "camera_cv"), unit_override=pub["unit"])
    return _csv_response(csv_text, f"{pub.get('code', 'gauge')}_{pub['name']}", f"gauge_{inst_id[:8]}")


@app.get("/api/instruments/{inst_id}/trend")
async def api_instrument_trend(
    inst_id: str,
    since: _dt.datetime,
    until: _dt.datetime | None = None,
    step: float = Query(60.0, gt=0, description="ширина корзины, с"),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    if since.tzinfo is None:
        raise HTTPException(422, "since: нужна метка времени с часовым поясом (ISO 8601)")
    if until is not None and until.tzinfo is None:
        raise HTTPException(422, "until: нужна метка времени с часовым поясом (ISO 8601)")
    if inst_id in demo.SIMULATED_BY_ID:
        if not config.is_demo_mode():
            raise HTTPException(404, "Симулируемый прибор доступен только в демопрофиле")
        return service.sim_adapter.trend(inst_id, since, step, until)
    _instrument_public(inst_id)
    await service._flush_db()
    end_ref = until or _dt.datetime.now(_dt.timezone.utc)
    span = max(1.0, (end_ref - since).total_seconds())
    step = max(step, config.DB_WRITE_INTERVAL, span / config.TREND_BUCKETS_MAX)
    return await db.get_trend(inst_id, since, step, until)


def _instrument_public(inst_id: str) -> dict[str, Any]:
    """Прибор пульта по instrument_id: основной (камера) или дополнительный (Multi-Gauge)."""
    if inst_id in service.cameras:
        return service.public_camera(service.cameras[inst_id])
    inst = service.instruments.get(inst_id)
    if inst is None:
        raise HTTPException(404, "Прибор не найден")
    return service.public_instrument(inst, grid_pos=0)


def _instrument_payload(data: InstrumentCreate | InstrumentUpdate, base_calibration: dict[str, Any],
                        base_gauge_type: str, base_unit: str | None,
                        current_thresholds: dict[str, Any] | None = None) -> dict[str, Any]:
    """Проверенные поля прибора: единица по типу, геометрия шкалы, порядок уставок."""
    patch = data.model_dump(exclude_unset=True, exclude={"calibration", "thresholds", "roi"})
    gauge_type = patch.get("gauge_type") or base_gauge_type
    if "unit" in patch or "gauge_type" in patch or isinstance(data, InstrumentCreate):
        unit = patch.get("unit")
        if unit is None and base_unit in config.GAUGE_TYPES[gauge_type]["units"]:
            unit = base_unit
        patch["unit"] = _validate_unit(gauge_type, unit)
    eff_cal = base_calibration
    if data.calibration is not None:
        data.calibration.check_geometry()
        eff_cal = data.calibration.model_dump(exclude={"roi"})
        patch["calibration"] = eff_cal
    if data.thresholds is not None:
        data.thresholds.check_order(eff_cal.get("v_min"), eff_cal.get("v_max"))
        thr = data.thresholds.model_dump()
        if thr.get("lower_enabled") is False:
            thr["ll_alert"] = thr["l_warn"] = None
        patch["thresholds"] = thr
    elif data.calibration is not None and current_thresholds:
        # новая шкала должна вмещать уже сохранённые уставки
        ThresholdsModel(**current_thresholds).check_order(eff_cal.get("v_min"), eff_cal.get("v_max"))
    if data.roi is not None:
        patch["roi"] = data.roi.model_dump(exclude_none=True)
    for k in ("name", "code", "tag"):
        if isinstance(patch.get(k), str):
            patch[k] = patch[k].strip() or None
    return patch


@app.get("/api/sources/{source_id}/instruments")
async def api_source_instruments(
    source_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    _get_cam(source_id)
    return {"source_id": source_id, "multi_gauge": service.is_multi(source_id),
            "instruments": service.public_source_instruments(source_id)}


@app.post("/api/sources/{source_id}/instruments/detect")
async def api_source_detect(
    source_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    return await service.mg_detect(source_id)


@app.post("/api/sources/{source_id}/instruments", status_code=201)
async def api_add_instrument(
    source_id: str,
    data: InstrumentCreate,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    _get_cam(source_id)
    payload = _instrument_payload(data, dict(db.DEFAULT_CALIBRATION), data.gauge_type, data.unit)
    if payload.get("name") is None:
        raise HTTPException(422, "Укажите наименование прибора")
    payload.setdefault("gauge_type", data.gauge_type)
    res = await service.mg_add_instrument(source_id, payload)
    await db.log_audit(username=user["username"], role=user["role"], action="CREATE_INSTRUMENT",
                       target=res["id"], status_code=201, ip=request.client.host if request.client else None)
    return res


@app.patch("/api/instruments/{inst_id}")
async def api_update_instrument(
    inst_id: str,
    data: InstrumentUpdate,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    inst = service.instruments.get(inst_id)
    if inst is None:
        raise HTTPException(404, "Прибор не найден")
    if inst["is_primary"]:
        cam = _get_cam(inst_id)
        if data.enabled is False:
            raise HTTPException(409, "Основной прибор источника нельзя отключить")
        cam_fields = data.model_dump(exclude_unset=True, include={"name", "gauge_type", "unit"})
        if data.calibration is not None:
            # ручная ROI камеры сохраняется, если новая калибровка её не передала
            cal = data.calibration.model_dump(exclude={"roi"})
            roi_val = data.calibration.roi if data.calibration.roi is not None else cam["calibration"].get("roi")
            cam_fields["calibration"] = CalibrationModel(**{**cal, "roi": roi_val})
        if data.thresholds is not None:
            cam_fields["thresholds"] = data.thresholds
        if cam_fields:
            await service.update_camera(inst_id, CameraUpdate(**cam_fields))
        rest = data.model_dump(exclude_unset=True, include={"code", "tag"})
        if data.roi is not None:
            rest["roi"] = data.roi.model_dump(exclude_none=True)
        if rest:
            await service.mg_update_instrument(inst_id, rest)
        res = _instrument_public(inst_id)
    else:
        patch = _instrument_payload(data, inst["calibration"], inst["gauge_type"], inst["unit"],
                                    current_thresholds=inst["thresholds"])
        res = await service.mg_update_instrument(inst_id, patch) if patch else _instrument_public(inst_id)
    await db.log_audit(username=user["username"], role=user["role"], action="UPDATE_INSTRUMENT",
                       target=inst_id, status_code=200, ip=request.client.host if request.client else None)
    return res


@app.delete("/api/instruments/{inst_id}", status_code=204)
async def api_delete_instrument(
    inst_id: str,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> Response:
    await service.mg_delete_instrument(inst_id)
    await db.log_audit(username=user["username"], role=user["role"], action="DELETE_INSTRUMENT",
                       target=inst_id, status_code=204, ip=request.client.host if request.client else None)
    return Response(status_code=204)


@app.post("/api/cameras", status_code=201)
async def api_create_camera(
    data: CameraCreate,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    res = await service.add_camera(data)
    await db.log_audit(username=user["username"], role=user["role"], action="CREATE_CAMERA",
                       target=res["id"], status_code=201, ip=request.client.host if request.client else None)
    return res


def _get_cam(cam_id: str) -> dict[str, Any]:
    cam = service.cameras.get(cam_id)
    if cam is None:
        raise HTTPException(404, "Прибор не найден")
    return cam


@app.get("/api/cameras/{cam_id}")
async def api_camera(
    cam_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return service.public_camera(_get_cam(cam_id))


@app.patch("/api/cameras/{cam_id}")
async def api_update_camera(
    cam_id: str,
    data: CameraUpdate,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    res = await service.update_camera(cam_id, data)
    await db.log_audit(username=user["username"], role=user["role"], action="UPDATE_CAMERA",
                       target=cam_id, status_code=200, ip=request.client.host if request.client else None)
    return res


@app.delete("/api/cameras/{cam_id}", status_code=204)
async def api_delete_camera(
    cam_id: str,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> Response:
    await service.delete_camera(cam_id)
    await db.log_audit(username=user["username"], role=user["role"], action="DELETE_CAMERA",
                       target=cam_id, status_code=204, ip=request.client.host if request.client else None)
    return Response(status_code=204)


@app.post("/api/cameras/{cam_id}/restart")
async def api_restart_camera(
    cam_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    return await service.restart_camera(cam_id)


@app.post("/api/cameras/{cam_id}/redetect")
async def api_redetect(
    cam_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    _get_cam(cam_id)
    pipeline = service.pipelines.get(cam_id)
    if pipeline:
        pipeline.reset()
    return {"ok": True}


@app.get("/api/cameras/{cam_id}/frame.jpg")
async def api_frame(
    cam_id: str,
    overlay: int = 1,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    _get_cam(cam_id)
    jpeg, _ = await asyncio.get_running_loop().run_in_executor(
        None, service.broker.latest_jpeg, cam_id, bool(overlay))
    return Response(jpeg or NO_SIGNAL, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/cameras/{cam_id}/mjpeg")
async def api_mjpeg(
    cam_id: str,
    request: Request,
    overlay: int = 1,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> StreamingResponse:
    _get_cam(cam_id)
    boundary = "gaugevisionframe"

    async def gen() -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        last_no = -1
        sent_placeholder = False
        period = 1.0 / config.MJPEG_FPS
        while cam_id in service.cameras:
            if await request.is_disconnected():
                break
            jpeg, no = await loop.run_in_executor(None, service.broker.latest_jpeg, cam_id, bool(overlay))
            if jpeg is None and not sent_placeholder:
                jpeg, no, sent_placeholder = NO_SIGNAL, -2, True
            if jpeg is not None and no != last_no:
                last_no = no
                yield (f"--{boundary}\r\nContent-Type: image/jpeg\r\n"
                       f"Content-Length: {len(jpeg)}\r\n\r\n").encode() + jpeg + b"\r\n"
            await asyncio.sleep(period)

    return StreamingResponse(gen(), media_type=f"multipart/x-mixed-replace; boundary={boundary}",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/cameras/{cam_id}/history")
async def api_history(
    cam_id: str,
    limit: int = Query(config.HISTORY_DEFAULT_LIMIT, ge=1, le=100_000),
    run_id: str | None = None,
    since: _dt.datetime | None = None,
    until: _dt.datetime | None = None,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    _get_cam(cam_id)
    await service._flush_db()
    since_iso = since.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds") if since else None
    until_iso = until.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds") if until else None
    if run_id:
        run_obj = await db.get_demo_run(run_id)
        if run_obj is None or run_obj["camera_id"] != cam_id:
            raise HTTPException(404, "Прогон не найден для выбранного прибора")
        since_iso = since_iso or run_obj["started_at"]
        until_iso = until_iso or run_obj["ended_at"]
    return await db.get_history(cam_id, limit, since=since_iso, until=until_iso, run_id=run_id)


@app.get("/api/cameras/{cam_id}/trend")
async def api_trend(
    cam_id: str,
    since: _dt.datetime,
    until: _dt.datetime | None = None,
    step: float = Query(60.0, gt=0, description="ширина корзины, с"),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    _get_cam(cam_id)
    if since.tzinfo is None:
        raise HTTPException(422, "since: нужна метка времени с часовым поясом (ISO 8601)")
    if until is not None and until.tzinfo is None:
        raise HTTPException(422, "until: нужна метка времени с часовым поясом (ISO 8601)")
    await service._flush_db()
    end_ref = until or _dt.datetime.now(_dt.timezone.utc)
    span = max(1.0, (end_ref - since).total_seconds())
    step = max(step, config.DB_WRITE_INTERVAL, span / config.TREND_BUCKETS_MAX)
    return await db.get_trend(cam_id, since, step, until)


@app.get("/api/events")
async def api_events(
    limit: int = Query(300, ge=1, le=config.EVENTS_MAX),
    cam_id: str | None = None,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    return service.events.list(limit, cam_id)


@app.get("/api/events/{ev_id}/frame.jpg")
async def api_event_frame(
    ev_id: int,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    jpeg = service.events.snapshot(ev_id)
    if jpeg is None:
        raise HTTPException(404, "Стоп-кадр не сохранён")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.post("/api/events/{ev_id}/ack")
async def api_ack_event(
    ev_id: int,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    """Адресное идемпотентное квитирование конкретного события журнала."""
    actor = f"{user['username']} ({request.client.host if request.client else '?'})"
    ts = db.utcnow_iso()
    ev, changed = service.events.acknowledge_one(ev_id, ts, actor)
    if ev is None:
        raise HTTPException(404, "Событие не найдено")
    ids = [ev_id] if changed else []
    if changed:
        await db.update_events_ack(ids, ts, actor)
        service.hub.broadcast({"type": "ack", "ts": ts, "by": actor, "ids": ids})
        service.emit("ack", cam_id=ev.get("cam_id"), cam_name=ev.get("cam_name"),
                     text=actor, value=1.0, ref_event_id=ev_id)
    return {"ok": True, "already_acked": not changed, "ts": ev.get("acked_ts") or ts, "ids": ids, "event": ev}


@app.delete("/api/cameras/{cam_id}/history", status_code=204)
async def api_clear_history(
    cam_id: str,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> Response:
    _get_cam(cam_id)
    await service._flush_db()
    await db.clear_history(cam_id)
    await db.log_audit(username=user["username"], role=user["role"], action="CLEAR_HISTORY",
                       target=cam_id, status_code=204, ip=request.client.host if request.client else None)
    return Response(status_code=204)


@app.delete("/api/instruments/{inst_id}/history", status_code=204)
async def api_clear_instrument_history(
    inst_id: str,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> Response:
    _instrument_public(inst_id)
    await service._flush_db()
    await db.clear_history(inst_id)
    await db.log_audit(username=user["username"], role=user["role"], action="CLEAR_HISTORY",
                       target=inst_id, status_code=204, ip=request.client.host if request.client else None)
    return Response(status_code=204)


def _csv_response(csv_text: str, prefix: str, ascii_prefix: str, stamp: str | None = None) -> Response:
    st = stamp or time.strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in prefix)[:60] or "gauge"
    filename = f"{safe}_{st}.csv"
    ascii_name = f"{ascii_prefix}_{st}.csv"
    return Response(
        "\ufeff" + csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/cameras/{cam_id}/export.csv")
async def api_export_csv(
    cam_id: str,
    run_id: str | None = None,
    since: _dt.datetime | None = None,
    until: _dt.datetime | None = None,
    format: Literal["legacy", "demo"] = "legacy",
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    cam = _get_cam(cam_id)
    await service._flush_db()
    since_iso = since.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds") if since else None
    until_iso = until.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds") if until else None
    unit_ov: str | None = None
    stamp: str | None = None
    if run_id:
        run_obj = await db.get_demo_run(run_id)
        if run_obj is None or run_obj["camera_id"] != cam_id:
            raise HTTPException(404, "Прогон не найден для выбранного прибора")
        since_iso = since_iso or run_obj["started_at"]
        until_iso = until_iso or run_obj["ended_at"]
        unit_ov = run_obj.get("unit")
        stamp = run_obj["started_at"][:19].replace(":", "").replace("-", "").replace("T", "_")
    pub = service.public_camera(cam)
    csv_text = await db.export_csv(
        cam_id,
        since=since_iso,
        until=until_iso,
        run_id=run_id,
        demo_format=(format == "demo"),
        instrument_id=pub.get("code") or cam_id,
        source_kind=pub.get("source_kind", "phone_cv"),
        unit_override=unit_ov,
    )
    code_prefix = f"{pub.get('code', 'gauge')}_{cam['name']}" if format == "demo" else cam["name"]
    return _csv_response(csv_text, code_prefix, f"gauge_{cam_id[:8]}", stamp)


# -- демопрогоны и выгрузка текущего показа ------------------------------------
@app.get("/api/demo/state")
async def api_demo_state(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> dict[str, Any]:
    return await service.demo_state()


@app.get("/api/demo/scenarios")
async def api_demo_scenarios(_user: dict[str, Any] = Depends(auth.require_role("operator"))) -> dict[str, Any]:
    return {"scenario": service.sim_adapter.scenario, "scenarios": list(demo.DEMO_SCENARIOS)}


@app.post("/api/demo/scenario")
async def api_set_demo_scenario(
    req: DemoScenarioRequest,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    return await service.set_demo_scenario(req.scenario)


@app.get("/api/demo/runs")
async def api_demo_runs(
    cam_id: str | None = None,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    await service._flush_db()
    target = cam_id or (config.DEMO_LIVE_CAM_ID if config.is_demo_mode() else None)
    return await db.list_demo_runs(target, limit=30)


@app.post("/api/demo/runs/start")
async def api_demo_run_start(
    req: DemoRunStartRequest | None = None,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    body = req or DemoRunStartRequest()
    return await service.start_demo_run(body.cam_id, body.label)


@app.post("/api/demo/runs/stop")
async def api_demo_run_stop(
    req: DemoRunStopRequest | None = None,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    body = req or DemoRunStopRequest()
    return await service.stop_demo_run(body.run_id)


@app.get("/api/demo/runs/{run_id}/readings")
async def api_demo_run_readings(
    run_id: str,
    limit: int = Query(5000, ge=1, le=100_000),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    await service._flush_db()
    run_obj = await db.get_demo_run(run_id)
    if run_obj is None:
        raise HTTPException(404, "Прогон не найден")
    cam = service.cameras.get(run_obj["camera_id"])
    pub = service.public_camera(cam) if cam else {}
    rows = await db.get_history(
        run_obj["camera_id"],
        limit,
        since=run_obj["started_at"],
        until=run_obj["ended_at"],
        run_id=run_id,
    )
    inst_code = pub.get("code") or run_obj["camera_id"]
    src_kind = pub.get("source_kind", "phone_cv")
    items = [
        {
            "id": r["id"],
            "timestamp_iso8601": r["timestamp"],
            "instrument_id": inst_code,
            "source_kind": src_kind,
            "value": r["value"],
            "unit": r.get("unit") or run_obj["unit"],
            "raw_angle_deg": r["raw_angle"],
            "status_level": r["status_level"],
        }
        for r in rows
        if r["value"] is not None
    ]
    return {"run": run_obj, "count": len(items), "readings": items}


@app.get("/api/demo/runs/{run_id}/export.csv")
async def api_demo_run_export_csv(
    run_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    await service._flush_db()
    run_obj = await db.get_demo_run(run_id)
    if run_obj is None:
        raise HTTPException(404, "Прогон не найден")
    cam_id = run_obj["camera_id"]
    cam = service.cameras.get(cam_id)
    pub = service.public_camera(cam) if cam else {}
    inst_code = pub.get("code") or cam_id
    csv_text = await db.export_csv(
        cam_id,
        since=run_obj["started_at"],
        until=run_obj["ended_at"],
        run_id=run_id,
        demo_format=True,
        instrument_id=inst_code,
        source_kind=pub.get("source_kind", "phone_cv"),
        unit_override=run_obj["unit"],
    )
    stamp = run_obj["started_at"][:19].replace(":", "").replace("-", "").replace("T", "_")
    return _csv_response(csv_text, f"{inst_code}_{run_obj['label']}", f"demo_{cam_id[:8]}", stamp)


# -- смартфон как камера ---------------------------------------------------------
def _qr_svg(data: str) -> str:
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


@app.post("/api/phone/session")
async def api_phone_session(
    req: PhoneSessionRequest,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    target_id = req.cam_id
    if not target_id and config.is_demo_mode() and config.DEMO_LIVE_CAM_ID in service.cameras:
        # В демопрофиле повторная выдача QR всегда привязана к закреплённому прибору #01
        target_id = config.DEMO_LIVE_CAM_ID
    if target_id:
        cam = _get_cam(target_id)
        if cam["type"] != "phone_ws":
            raise HTTPException(422, "Прибор не является смартфон-камерой")
    else:
        n = sum(1 for c in service.cameras.values() if c["type"] == "phone_ws") + 1
        cam = await service.add_camera(CameraCreate(
            name=(req.name or f"Смартфон-камера №{n}"), type="phone_ws",
            gauge_type=req.gauge_type, unit=req.unit))
    cam_id = cam["id"]
    if service.streams.phone_worker(cam_id) is None:
        service._start_camera(service.cameras[cam_id])
    worker = service.streams.phone_worker(cam_id)
    token, regenerated = service.streams.get_or_issue_phone_token(cam_id, regenerate=req.regenerate)
    if regenerated and worker and worker.active_ws is not None:
        old_ws = worker.active_ws
        worker.detach_ws(old_ws)
        with contextlib.suppress(Exception):
            await old_ws.close(code=4401, reason="session regenerated")
        service.hub.broadcast({
            "type": "status", "cam_id": cam_id, "status": worker.status, "stream": worker.info(),
        })
    url = config.capture_url(cam_id, token, service.lan_ip)
    return {
        "cam_id": cam_id,
        "token": token,
        "regenerated": regenerated,
        "url": url,
        "qr_svg": _qr_svg(url),
        "camera": service.public_camera(service.cameras[cam_id]),
    }


def _decode_image(data: bytes) -> np.ndarray | None:
    """Декодирование кадра смартфона с проверкой формата и размеров по заголовку до распаковки (IND-SEC-004)."""
    return decode_frame_bytes(data)


@app.websocket("/ws/phone/{cam_id}")
async def ws_phone(ws: WebSocket, cam_id: str, token: str = "") -> None:
    cam = service.cameras.get(cam_id)
    if cam is None or cam["type"] != "phone_ws" or not service.streams.verify_phone_token(cam_id, token):
        await ws.close(code=4401, reason="invalid session")
        return
    await ws.accept()
    worker = service.streams.phone_worker(cam_id)
    if worker is None:
        service._start_camera(cam)
        worker = service.streams.phone_worker(cam_id)
    assert worker is not None
    prev_ws = worker.attach_ws(ws)
    if prev_ws is not None:
        with contextlib.suppress(Exception):
            await prev_ws.close(code=4401, reason="superseded by new phone connection")
    service.hub.broadcast({"type": "status", "cam_id": cam_id, "status": worker.status, "stream": worker.info()})
    loop = asyncio.get_running_loop()
    await ws.send_json({"type": "hello", "cam_id": cam_id, "name": cam["name"],
                        "unit": cam["unit"], "gauge_type": cam["gauge_type"],
                        "fps": config.PHONE_CAPTURE_FPS})
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            payload = msg.get("bytes")
            if payload:
                if len(payload) > 8 * 1024 * 1024:
                    await ws.send_json({"type": "error", "message": "кадр слишком большой"})
                    continue
                try:
                    frame = await loop.run_in_executor(None, _decode_image, payload)
                except Exception:
                    frame = None
                accepted = False
                if frame is not None:
                    accepted = worker.push_frame(frame, ws=ws)
                current = service.cameras.get(cam_id)
                await ws.send_json({"type": "ack", "ok": accepted, "status": worker.status,
                                    "unit": current["unit"] if current else cam["unit"],
                                    "reading": service.last.get(cam_id)})
                continue
            text = msg.get("text")
            if text:
                with contextlib.suppress(json.JSONDecodeError):
                    data = json.loads(text)
                    mtype = data.get("type")
                    if mtype == "ping":
                        await ws.send_json({"type": "pong", "t": data.get("t")})
                    elif mtype == "client_state":
                        c_state = str(data.get("state") or "")[:40]
                        c_err = str(data.get("error") or "")[:200] or None
                        if worker.set_client_state(ws, c_state, c_err):
                            service.hub.broadcast({
                                "type": "status", "cam_id": cam_id,
                                "status": worker.status, "stream": worker.info(),
                            })
            if cam_id not in service.cameras:
                break
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as exc:
        logger.warning("[%s] phone ws: %s", cam_id[:8], exc)
    finally:
        was_active = worker.detach_ws(ws)
        if was_active and cam_id in service.cameras:
            service.hub.broadcast({
                "type": "status", "cam_id": cam_id, "status": worker.status, "stream": worker.info(),
            })


# -- дашборд -------------------------------------------------------------------
@app.websocket("/ws/dashboard")
async def ws_dashboard(ws: WebSocket) -> None:
    sess = await auth.authorize_ws(ws, min_role="operator")
    if sess is None:
        await ws.close(code=4401, reason="unauthorized or invalid origin")
        return
    await ws.accept()
    queue = service.hub.add(ws)

    async def sender() -> None:
        while True:
            data = await queue.get()
            await ws.send_text(data)

    send_task = asyncio.create_task(sender())

    async def session_guard() -> None:
        # Выход из системы, истечение или отключение учётной записи закрывают уже открытый поток
        token_hash = sess.get("token_hash")
        if not token_hash:
            return
        while True:
            await asyncio.sleep(config.WS_SESSION_RECHECK_SECONDS)
            if auth.is_auth_required() and await db.get_session(token_hash) is None:
                with contextlib.suppress(Exception):
                    await ws.close(code=4401, reason="session expired")
                return

    guard_task = asyncio.create_task(session_guard())
    try:
        snapshot_msg = {
            "type": "snapshot",
            "cameras": service.public_cameras(),
            "instruments": service.public_instruments(),
            "demo": await service.demo_state(),
        }
        await ws.send_text(json.dumps(snapshot_msg, ensure_ascii=False, default=_json_default))
        while True:
            text = await ws.receive_text()
            with contextlib.suppress(json.JSONDecodeError):
                data = json.loads(text)
                if data.get("type") == "ping":
                    queue.put_nowait(json.dumps({"type": "pong", "t": data.get("t")}))
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as exc:
        logger.debug("dashboard ws: %s", exc)
    finally:
        service.hub.remove(ws)
        send_task.cancel()
        guard_task.cancel()


@app.post("/api/alarms/ack")
async def api_ack(
    request: Request,
    body: AckRequest | None = None,
    user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    actor = f"{user['username']} ({request.client.host if request.client else '?'})"
    ts = db.utcnow_iso()
    ev_id = body.event_id if body else None
    cam_id = body.cam_id if body else None
    if ev_id is not None:
        ev, changed = service.events.acknowledge_one(ev_id, ts, actor)
        if ev is None:
            raise HTTPException(404, "Событие не найдено")
        ids = [ev_id] if changed else []
        if changed:
            await db.update_events_ack(ids, ts, actor)
            service.hub.broadcast({"type": "ack", "ts": ts, "by": actor, "ids": ids})
            service.emit("ack", cam_id=ev.get("cam_id"), cam_name=ev.get("cam_name"),
                         text=actor, value=1.0, ref_event_id=ev_id)
        return {"ok": True, "already_acked": not changed, "ts": ev.get("acked_ts") or ts, "ids": ids}
    ids = service.events.acknowledge(ts, actor, cam_id=cam_id)
    logger.info("Аварии квитированы оператором (%s): %d", actor, len(ids))
    if ids:
        await db.update_events_ack(ids, ts, actor)
        service.hub.broadcast({"type": "ack", "ts": ts, "by": actor, "ids": ids})
        service.emit("ack", cam_id=cam_id, text=actor, value=float(len(ids)))
    return {"ok": True, "ts": ts, "ids": ids}


# -- сетевое обнаружение -----------------------------------------------------------
_discover_lock = asyncio.Lock()


@app.get("/api/discover")
async def api_discover(
    request: Request,
    subnet: str | None = Query(None, description="IP из подсети /24 для сканирования"),
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> dict[str, Any]:
    if _discover_lock.locked():
        raise HTTPException(409, "Сканирование уже выполняется")
    async with _discover_lock:
        t0 = time.monotonic()
        base = subnet or service.lan_ip
        await db.log_audit(username=user["username"], role=user["role"], action="NETWORK_DISCOVER",
                           target=base, status_code=200, ip=request.client.host if request.client else None)
        devices = await discovery.discover_all(timeout=config.ONVIF_PROBE_TIMEOUT, base_ip=base)
        known = {(c.get("source_url") or "") for c in service.cameras.values()}
        for d in devices:
            d["already_added"] = bool(d.get("suggested_url")) and d["suggested_url"] in known
        return {"subnet": f"{'.'.join(base.split('.')[:3])}.0/24", "devices": devices,
                "elapsed_s": round(time.monotonic() - t0, 2)}


# ---------------------------------------------------------------------------
# Трек №2: Архитектурная видеоаналитика, Store-and-Forward, SCADA, SSE
# ---------------------------------------------------------------------------
@app.get("/api/events/stream")
async def api_events_sse(
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> StreamingResponse:
    """Server-Sent Events (SSE) поток событий, телеметрии и статуса Store-and-Forward."""
    q: asyncio.Queue[str] = asyncio.Queue(100)
    service._sse_clients.add(q)

    async def gen() -> AsyncIterator[bytes]:
        try:
            init_payload = {
                "edge_node": config.EDGE_NODE_ID,
                "ts": db.utcnow_iso(),
                "store_forward": await service.store_forward.stats(recent_limit=4),
            }
            yield f"event: connected\ndata: {json.dumps(init_payload, ensure_ascii=False)}\n\n".encode("utf-8")
            while True:
                if await request.is_disconnected():
                    break
                try:
                    chunk = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield chunk.encode("utf-8")
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
        finally:
            service._sse_clients.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/architecture/status")
async def api_architecture_status(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return await service.architecture_status()


@app.get("/api/architecture/streams")
async def api_architecture_streams(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    return service.architecture_streams()


@app.get("/api/architecture/streams/{stream_id}/frame.jpg")
async def api_architecture_stream_frame(
    stream_id: str,
    overlay: int = 1,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    if stream_id not in service.cameras and stream_id not in service.bench_channels:
        raise HTTPException(404, "Видеоканал не найден")
    jpeg, _ = await asyncio.get_running_loop().run_in_executor(
        None, service.broker.latest_jpeg, stream_id, bool(overlay)
    )
    return Response(jpeg or NO_SIGNAL, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/architecture/outage")
async def api_architecture_outage(
    req: OutageToggleRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> dict[str, Any]:
    if not auth.is_fault_injection_allowed():
        raise HTTPException(403, "Симуляция отказов отключена вне демонстрационного/стендового профиля")
    sf = await service.store_forward.set_outage(req.active, req.reason)
    await db.log_audit(username=user["username"], role=user["role"], action="FAULT_OUTAGE_TOGGLE",
                       target=f"active={req.active}", status_code=200, ip=request.client.host if request.client else None)
    service.emit(
        "link",
        cam_id=config.EDGE_NODE_ID,
        cam_name="Шлюз АСУ ТП (Store-and-Forward)",
        text="offline" if req.active else "online",
    )
    return {"ok": True, "store_forward": sf}


@app.post("/api/architecture/degrade")
async def api_architecture_degrade(
    req: DegradeRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> dict[str, Any]:
    if not auth.is_fault_injection_allowed():
        raise HTTPException(403, "Симуляция деградации видеосигнала отключена вне демонстрационного/стендового профиля")
    if req.stream_id not in service.cameras and req.stream_id not in service.bench_channels:
        raise HTTPException(404, "Видеоканал не найден")
    try:
        applied = service.streams.set_fault(req.stream_id, req.mode)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.log_audit(username=user["username"], role=user["role"], action="FAULT_DEGRADE",
                       target=f"{req.stream_id}:{req.mode}", status_code=200, ip=request.client.host if request.client else None)
    return {
        "ok": True,
        "stream_id": req.stream_id,
        "injected_fault": applied,
        "telemetry": service.streams.channel_telemetry(req.stream_id),
    }


@app.get("/api/architecture/store-forward")
async def api_store_forward_stats(
    limit: int = Query(20, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return await service.store_forward.stats(recent_limit=limit)


@app.post("/api/architecture/store-forward/flush")
async def api_store_forward_flush(
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    res = await service.store_forward.flush_pending(max_batches=20)
    return {"ok": True, **res, "store_forward": await service.store_forward.stats()}


@app.get("/api/scada/status")
async def api_scada_status(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return service.scada.status()


@app.post("/api/architecture/modbus/freeze")
async def api_architecture_modbus_freeze(
    req: ModbusFreezeRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("admin")),
) -> dict[str, Any]:
    if not auth.is_fault_injection_allowed():
        raise HTTPException(403, "Симуляция зависания Modbus отключена вне демонстрационного/стендового профиля")
    frozen = service.scada.modbus.set_sync_frozen(req.frozen)
    await db.log_audit(username=user["username"], role=user["role"], action="FAULT_MODBUS_FREEZE",
                       target=f"frozen={frozen}", status_code=200, ip=request.client.host if request.client else None)
    return {"ok": True, "sync_frozen": frozen, "modbus": service.scada.modbus.status()}


@app.get("/api/scada/modbus/registers")
async def api_scada_modbus_registers(
    limit: int = Query(36, ge=1, le=100),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    if not service.scada.modbus.sync_frozen:
        instruments = service.public_instruments()
        events = service.events.list(limit=300)
        disp = service.dispatch.overview(instruments, events, service.stream_telemetry_map())
        health_by_id = {x["id"]: x["health_score"] for x in disp["instruments"]}
        sf_pending = await service.store_forward.pending_count()
        service.scada.modbus.update_from_instruments(
            instruments,
            health_by_id=health_by_id,
            predictive_by_id={
                x["instrument_id"]: x for x in (service._last_predictive_overview or {}).get("instruments") or []
            },
            sf_pending=sf_pending,
            outage_active=service.store_forward.outage_active,
            advance_heartbeat=(service.scada.modbus.heartbeat == 0),
        )
    return service.scada.modbus.registers_snapshot(limit=limit)


@app.get("/api/scada/mqtt/messages")
async def api_scada_mqtt_messages(
    limit: int = Query(30, ge=1, le=100),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return {
        "status": service.scada.mqtt.status(),
        "messages": service.scada.mqtt.recent_messages(limit=limit),
    }


# ---------------------------------------------------------------------------
# Трек №1: Умная диспетчеризация, Health Score и автогенерация ТЗ (.md / .docx)
# ---------------------------------------------------------------------------
def _collect_snapshots_by_inst(events: list[dict[str, Any]]) -> dict[str, bytes]:
    snaps: dict[str, bytes] = {}
    for ev in events:
        cid = ev.get("cam_id")
        if cid and cid not in snaps and ev.get("has_frame"):
            raw = service.events.snapshot(ev["id"])
            if raw:
                snaps[cid] = raw
    for bid, ch in service.bench_channels.items():
        linked = ch.get("linked_inst_id")
        if linked and linked not in snaps:
            kf = service.streams.ring_buffer(bid).latest_keyframe()
            if kf:
                snaps[linked] = kf
    return snaps


@app.get("/api/dispatch/overview")
async def api_dispatch_overview(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    instruments = service.public_instruments()
    events = service.events.list(limit=500)
    ov = service.dispatch.overview(instruments, events, service.stream_telemetry_map())
    ov["auto_spec_triggers"] = await db.list_auto_spec_triggers(limit=30)
    pred = service._last_predictive_overview or await service.compute_predictive_overview(instruments=instruments)
    pred_by_id = {x["instrument_id"]: x for x in (pred or {}).get("instruments") or []}
    for item in ov["instruments"]:
        pr = pred_by_id.get(item["id"])
        if pr:
            item["predictive"] = {
                "status": pr["status"],
                "trend_class": pr["trend_class"],
                "trend_short": (pr.get("trend_meta") or {}).get("short"),
                "eta_warning_min": pr["eta_warning_min"],
                "eta_alert_min": pr["eta_alert_min"],
                "breach_prob_alert_horizon": pr["breach_prob_alert_horizon"],
                "anomaly_score": pr["anomaly_score"],
                "forecast_confidence": pr["forecast_confidence"],
            }
    ov["predictive_summary"] = (pred or {}).get("summary")
    return ov


@app.get("/api/dispatch/instrument/{inst_id}")
async def api_dispatch_instrument(
    inst_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    instruments = service.public_instruments()
    target = next((x for x in instruments if x["id"] == inst_id), None)
    if target is None:
        raise HTTPException(404, "Прибор не найден")
    events = service.events.list(limit=500)
    item = service.dispatch.analyze_instrument(target, events, service.stream_telemetry_map().get(inst_id))
    now = time.time()  # один момент расчёта для сборки ряда и прогноза (причинность, P-01)
    series_map = await service.collect_predictive_series([target], window_min=60.0, now_unix=now)
    pred = service.predictive.analyze_series(target, series_map.get(inst_id, []), window_min=60.0, horizon_min=60.0,
                                             now_unix=now)
    return {
        **item,
        "rate_series": item.get("rate_series") or service.dispatch.rate_series_for(inst_id, item.get("sparkline") or []),
        "evidence_url": f"/api/dispatch/evidence/{inst_id}/frame.jpg",
        "predictive": pred,
    }


# ---------------------------------------------------------------------------
# Этапы Roadmap: Predictive Analytics и Modernization Optimizer (0-1 ILP)
# ---------------------------------------------------------------------------
@app.get("/api/predictive/overview")
async def api_predictive_overview(
    window_min: float = Query(60.0, ge=5.0, le=1440.0),
    horizon_min: float = Query(60.0, ge=5.0, le=720.0),
    persist: bool = Query(False),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    await service._flush_db()
    return await service.compute_predictive_overview(
        window_min=window_min,
        horizon_min=horizon_min,
        persist=persist,
    )


@app.get("/api/predictive/instrument/{inst_id}")
async def api_predictive_instrument(
    inst_id: str,
    window_min: float = Query(60.0, ge=5.0, le=1440.0),
    horizon_min: float = Query(60.0, ge=5.0, le=720.0),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    await service._flush_db()
    instruments = service.public_instruments()
    target = next((x for x in instruments if resolve_instrument_identity(x).instrument_id == inst_id), None)
    if target is None:
        raise HTTPException(404, "Прибор не найден")
    target = service.predictive_inputs([target])[0]
    now = time.time()
    series_map = await service.collect_predictive_series([target], window_min=window_min, now_unix=now)
    pts = series_map.get(inst_id, [])
    pred = service.predictive.analyze_series(target, pts, window_min=window_min, horizon_min=horizon_min, now_unix=now)
    # Отдаём очищенную историю (до 120 точек) для построения совмещённого графика «факт + прогноз + ДИ»
    pts_sorted = sorted(pts, key=lambda p: p[0])
    if len(pts_sorted) > 120:
        step = (len(pts_sorted) - 1) / 119.0
        pts_sorted = [pts_sorted[int(round(i * step))] for i in range(120)]
    t_ref = pts_sorted[-1][0] if pts_sorted else now
    pred["history_points"] = [
        {
            "t_rel_min": round((t - t_ref) / 60.0, 2),
            "ts": _dt.datetime.fromtimestamp(t, tz=_dt.timezone.utc).isoformat(timespec="seconds"),
            "value": round(v, 4),
        }
        for t, v in pts_sorted
    ]
    pred["snapshots_history"] = await db.list_predictive_snapshots(inst_id, limit=24)
    return pred


@app.get("/api/predictive/history/{inst_id}")
async def api_predictive_history(
    inst_id: str,
    limit: int = Query(30, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    if not inst_id or len(inst_id) > 120 or any(ord(ch) < 32 for ch in inst_id):
        raise HTTPException(422, "Некорректный идентификатор прибора")
    instruments = service.public_instruments()
    known_ids = {resolve_instrument_identity(x).instrument_id for x in instruments}
    rows = await db.list_predictive_snapshots(inst_id, limit=limit)
    if inst_id not in known_ids and not rows:
        raise HTTPException(404, "Прибор не найден")
    return rows


@app.get("/api/passports")
async def api_passports_list(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    merged = await service.get_merged_passports()
    return sorted(merged.values(), key=lambda p: (int(p.get("criticality_class") or 2), str(p.get("code") or "")))


@app.patch("/api/passports/{inst_id}")
async def api_passport_update(
    inst_id: str,
    body: PassportUpdateRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    instruments = service.public_instruments()
    target = next((x for x in instruments if resolve_instrument_identity(x).instrument_id == inst_id), None)
    if target is None:
        raise HTTPException(404, "Прибор не найден")
    merged = await service.get_merged_passports([target])
    cur = dict(merged[inst_id])
    patch = body.model_dump(exclude_unset=True)
    for k, v in patch.items():
        cur[k] = v
    if "criticality_class" in patch and "criticality_weight" not in patch:
        cur["criticality_weight"] = {1: 1.55, 2: 1.15, 3: 0.85}.get(int(cur["criticality_class"]), 1.15)
    saved = await db.upsert_passport(cur)
    await db.log_audit(
        username=user["username"], role=user["role"], action="PASSPORT_UPDATE",
        target=inst_id, status_code=200, ip=request.client.host if request.client else None,
    )
    return saved


@app.post("/api/optimizer/solve")
async def api_optimizer_solve(
    req: OptimizerSolveRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    await service._flush_db()
    instruments = service.public_instruments()
    events = service.events.list(limit=500)
    loop = asyncio.get_running_loop()
    disp = await loop.run_in_executor(
        service.analytics_executor,
        lambda: service.dispatch.overview(instruments, events, service.stream_telemetry_map()),
    )
    pred = await service.compute_predictive_overview(
        instruments=instruments,
        window_min=req.window_min,
        horizon_min=req.horizon_min,
    )
    passports = await service.get_merged_passports(instruments)
    try:
        res = await service.run_optimizer_nonblocking(
            dispatch_overview=disp,
            predictive_overview=pred,
            passports_by_id=passports,
            budget_rub=req.budget_rub,
            objective=req.objective,
            alpha_risk=req.alpha_risk,
            beta_economics=req.beta_economics,
            max_items=req.max_items,
            group_filter=req.group,
            min_per_group=req.min_per_group,
            max_per_group=req.max_per_group,
            mandatory_ids=req.mandatory_ids,
            excluded_ids=req.excluded_ids,
            dependencies=req.dependencies,
            auto_mandatory_critical=req.auto_mandatory_critical,
            include_healthy=req.include_healthy,
            economics_config=req.economics_config.model_dump(exclude_none=True) if req.economics_config else None,
            include_frontier=req.include_frontier,
            time_limit_s=req.time_limit_s,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.log_audit(
        username=user["username"], role=user["role"], action="OPTIMIZER_SOLVE",
        target=f"budget={req.budget_rub}:{req.objective}:{res.get('status')}",
        status_code=200, ip=request.client.host if request.client else None,
    )
    return res


@app.post("/api/optimizer/multiperiod")
async def api_optimizer_multiperiod(
    req: MultiPeriodRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    """Календарный план модернизации (MILP, `investment_planner`). Допущения — только введённые пользователем и
    справочные коэффициенты продукта с явной пометкой; план с `save_as` сохраняется вместе с допущениями."""
    if not ip.HIGHS_AVAILABLE:
        raise HTTPException(503, "Многопериодный планировщик недоступен: нет решателя HiGHS (scipy.optimize.milp)")
    await service._flush_db()
    instruments = service.public_instruments()
    events = service.events.list(limit=500)
    loop = asyncio.get_running_loop()
    disp = await loop.run_in_executor(
        service.analytics_executor,
        lambda: service.dispatch.overview(instruments, events, service.stream_telemetry_map()),
    )
    pred = await service.compute_predictive_overview(instruments=instruments, window_min=req.window_min,
                                                     horizon_min=req.horizon_min)
    passports = await service.get_merged_passports(instruments)
    life = ip.Assumption(float(req.life_years), ip.STATUS_USER)
    esc = ip.Assumption(float(req.escalation or 0.0), ip.STATUS_USER,
                        "удорожание не задано пользователем: принято 0" if req.escalation is None else "")
    cfg = ip.PlanConfig(periods=len(req.budgets), budgets=list(req.budgets),
                        discount_rate=ip.Assumption(req.discount_rate, ip.STATUS_USER), escalation=esc,
                        horizon_years=req.horizon_years, carry_over=req.carry_over, max_items=req.max_items)
    scen = [s.model_dump() for s in req.scenarios] if req.scenarios else None

    def _solve() -> dict[str, Any]:
        cands = build_modernization_candidates(
            dispatch_overview=disp, predictive_overview=pred, passports_by_id=passports,
            economics_config=req.economics_config.model_dump(exclude_none=True) if req.economics_config else None,
            group_filter=req.group, include_healthy=req.include_healthy,
            mandatory_ids=set(req.mandatory_ids or []), excluded_ids=set(req.excluded_ids or []),
            auto_mandatory_critical=False)
        # MATH-FIX-01 (M-04): обязательная позиция не может пропасть из-за неизвестного ID или фильтра группы —
        # такие запросы получают статус invalid_input / infeasible с диагностикой, решатель не вызывается
        scope = mandatory_scope_check(dispatch_overview=disp, candidates=cands,
                                      mandatory_ids=set(req.mandatory_ids or []),
                                      excluded_ids=set(req.excluded_ids or []), group_filter=req.group)
        items = ip.items_from_candidates(cands, life_years=life)
        policy = req.budget_policy or ("robust" if req.robust == "maxmin" else "nominal")
        eco_dump = req.economics_config.model_dump(exclude_none=True) if req.economics_config else {}
        econ_origin_meta = {
            "pricing_basis": "demo" if eco_dump.get("demo_pricing", config.is_demo_mode()) else "user_supplied",
            "catalog": "spec_generator.DIGITAL_SENSOR_CATALOG",
            "config_defaults": {
                "commissioning_rate": eco_dump.get("commissioning_rate", config.ECO_COMMISSIONING_RATE),
                "rounds_savings_per_unit_rub": eco_dump.get("rounds_savings_per_unit_rub", config.ECO_ROUNDS_SAVINGS_RUB_YR),
                "opex_per_sensor_rub_yr": eco_dump.get("opex_per_sensor_rub_yr", config.ECO_OPEX_PER_SENSOR_RUB_YR),
            },
            "items": {i.item_id: (i.economics_origin or {}) for i in items},
        }
        if scope["status"] != "ok":
            res = ip.plan_result(scope["status"], cfg, objective=req.objective, robust=req.robust,
                                 t0=time.perf_counter(), mip_rel_gap=req.mip_rel_gap, message=scope["message"],
                                 infeasibility_reasons=scope["reasons"], budget_policy=policy,
                                 scenarios=scen, scenario_probs=req.scenario_probs,
                                 economics_origin=econ_origin_meta)
        else:
            res = ip.solve_plan(items, cfg, objective=req.objective, scenarios=scen,
                                scenario_probs=req.scenario_probs, robust=req.robust,
                                time_limit_s=req.time_limit_s, mip_rel_gap=req.mip_rel_gap, budget_policy=policy)
            planned = {r["item_id"] for r in res.get("schedule") or []}
            lost = sorted(i.item_id for i in items if i.mandatory and i.item_id not in planned)
            if res.get("has_feasible_solution") and lost:  # защита: независимая сверка обязательных с планом
                res = ip.plan_result("numerical_error", cfg, objective=req.objective, robust=req.robust,
                                     t0=time.perf_counter(), mip_rel_gap=req.mip_rel_gap, budget_policy=policy,
                                     scenarios=scen, scenario_probs=req.scenario_probs,
                                     economics_origin=econ_origin_meta,
                                     message=f"обязательные позиции отсутствуют в плане: {lost}")
        res["economics_origin"] = econ_origin_meta
        res.setdefault("assumptions", {})["economics_origin"] = econ_origin_meta
        res["mandatory_scope"] = scope
        res["candidates_total"] = len(items)
        # годовой чистый эффект плана: Σ (benefit − OPEX) выбранных позиций, номинально, без дисконта и сценариев —
        # та же семантика, что у однопериодного total_net_annual_effect_rub (M-05: раньше всегда 0)
        planned_ids = {r["item_id"] for r in res.get("schedule") or []} if res.get("has_feasible_solution") else set()
        res["_net_annual_effect"] = int(round(math.fsum(i.annual_benefit - i.annual_opex
                                                        for i in items if i.item_id in planned_ids)))
        res["life_years"] = vars(life)
        if req.pareto_points and res.get("has_feasible_solution"):
            pf_pts, pf_meta = ip.pareto_front(
                items, cfg, n_points=req.pareto_points, scenarios=scen,
                scenario_probs=req.scenario_probs, robust=req.robust,
                budget_policy=policy, time_limit_s=req.time_limit_s, return_meta=True,
            )
            res["pareto_front"] = pf_pts
            res["pareto_front_meta"] = {
                **pf_meta,
                "method": "epsilon_constraint_sample", "points_requested": req.pareto_points, "complete": False,
                "nondominance": "только внутри выборки, по неокруглённым значениям цели и риск-годам",
                "basis": f"сценарии={len(res.get('scenarios') or [1])}, робастность={req.robust}, бюджет={policy}",
            }
        return res

    try:
        res = await loop.run_in_executor(service.analytics_executor, _solve)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # MATH-FIX-01 (M-01): результат ядра имеет единую схему при любом статусе; план есть только при
    # has_feasible_solution (недопустимая задача, тайм-аут без incumbent — статус без плана, не KeyError)
    res.setdefault("assumptions", {})["life_years"] = vars(life)
    has_plan = bool(res.get("has_feasible_solution"))
    res["kind"] = "multiperiod"
    res["budget_rub"] = int(sum(req.budgets))
    res["selected"] = [{"instrument_id": x["item_id"], "period": x["period"], "capex_rub": x["capex"]}
                       for x in (res.get("schedule") or [])] if has_plan else []
    net_eff = int(res.pop("_net_annual_effect", 0) or 0)
    net_eff = net_eff if has_plan else 0
    total_capex = int(sum(res.get("spend_by_period") or [])) if has_plan else 0
    res["summary"] = {"total_capex_rub": total_capex,
                      "selected_count": len(res["selected"]), "total_net_annual_effect_rub": net_eff,
                      "total_risk_reduction": res.get("risk_years") if has_plan else None,
                      "candidates_total": res.get("candidates_total"),
                      "remaining_budget_rub": max(0, int(sum(req.budgets)) - total_capex) if has_plan else None}
    # фактический статус решателя для потребителей формата однопериодного плана (ТЗ, контракт EngineeringPlan):
    # без этого блока генератор ТЗ подставлял «optimal» и gap 0 к плану time_limit
    res["solver"] = {"status": res.get("status"), "solver_name": "highs_milp",
                     "optimality_gap": res.get("optimality_gap"), "has_feasible_solution": has_plan,
                     "infeasibility_reason": None if has_plan else res.get("message")}
    if req.save_as:
        if not has_plan or res.get("status") not in ("optimal", "time_limit"):
            raise HTTPException(422, f"План не сохранён: статус решателя «{res.get('status')}», допустимого плана нет")
        saved = await db.save_modernization_plan(name=req.save_as, created_by=user["username"], result=res)
        res["plan_id"] = saved["id"]
    await db.log_audit(
        username=user["username"], role=user["role"], action="OPTIMIZER_MULTIPERIOD",
        target=f"periods={len(req.budgets)}:{req.objective}:{res.get('status')}", status_code=200,
        ip=request.client.host if request.client else None,
    )
    return res


@app.post("/api/optimizer/plans")
async def api_optimizer_plan_save(
    req: OptimizerPlanSaveRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    result = await api_optimizer_solve(req, request=request, user=user)
    solver_info = result.get("solver") or {}
    has_feasible = bool(solver_info.get("has_feasible_solution"))
    if not has_feasible or result.get("status") not in ("optimal", "time_limit"):
        raise HTTPException(
            422,
            solver_info.get("infeasibility_reason")
            or f"План не сохранён: статус решателя «{result.get('status')}», допустимого плана нет",
        )
    saved = await db.save_modernization_plan(name=req.name, created_by=user["username"], result=result)
    await db.log_audit(
        username=user["username"], role=user["role"], action="OPTIMIZER_PLAN_SAVE",
        target=f"plan#{saved['id']}:{req.budget_rub}", status_code=200,
        ip=request.client.host if request.client else None,
    )
    return saved


@app.get("/api/optimizer/plans")
async def api_optimizer_plans_list(
    limit: int = Query(30, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    return await db.list_modernization_plans(limit=limit)


@app.get("/api/optimizer/plans/{plan_id}")
async def api_optimizer_plan_get(
    plan_id: int,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    plan = await db.get_modernization_plan(plan_id)
    if plan is None:
        raise HTTPException(404, "План модернизации не найден")
    return plan


@app.get("/api/dispatch/incidents")
async def api_dispatch_incidents(
    limit: int = Query(30, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    instruments = service.public_instruments()
    by_id = {x["id"]: x for x in instruments}
    events = service.events.list(limit=500)
    disp = service.dispatch.overview(instruments, events, service.stream_telemetry_map())
    disp_by_id = {x["id"]: x for x in disp["instruments"]}
    out: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("kind") not in ("alarm", "link"):
            continue
        cid = ev.get("cam_id")
        if not cid or cid not in by_id:
            continue
        d = disp_by_id.get(cid)
        frame_url = f"/api/events/{ev['id']}/frame.jpg" if ev.get("has_frame") else f"/api/dispatch/evidence/{cid}/frame.jpg"
        out.append({
            **ev,
            "code": by_id[cid].get("code") or cid,
            "group": by_id[cid].get("group") or "",
            "health_score": d["health_score"] if d else None,
            "equipment_health": d["equipment_health"] if d else None,
            "optical_health": d["optical_health"] if d else None,
            "root_cause": d["root_cause"] if d else "nominal",
            "root_cause_label": d["root_cause_meta"]["label"] if d else "Штатно",
            "evidence_url": frame_url,
        })
        if len(out) >= limit:
            break
    return out


@app.get("/api/dispatch/evidence/{inst_id}/frame.jpg")
async def api_dispatch_evidence_frame(
    inst_id: str,
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    instruments = service.public_instruments()
    target = next((x for x in instruments if x["id"] == inst_id), None)
    if target is None:
        raise HTTPException(404, "Прибор не найден")
    events = service.events.list(limit=300)
    snaps = _collect_snapshots_by_inst(events)
    item = service.dispatch.analyze_instrument(target, events, service.stream_telemetry_map().get(inst_id))
    jpeg = await asyncio.get_running_loop().run_in_executor(
        None, build_evidence_frame_jpeg, item, snaps.get(inst_id)
    )
    return Response(jpeg or NO_SIGNAL, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/specs/catalog")
async def api_specs_catalog(
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> dict[str, Any]:
    return {
        "catalog": DIGITAL_SENSOR_CATALOG,
        "llm": llm_status(),
        "disclaimer": LEGAL_DISCLAIMER,
        "economics_defaults": {
            "commissioning_rate": config.ECO_COMMISSIONING_RATE,
            "rounds_savings_per_unit_rub": config.ECO_ROUNDS_SAVINGS_RUB_YR,
            "opex_per_sensor_rub_yr": config.ECO_OPEX_PER_SENSOR_RUB_YR,
        },
        "defaults": {
            "plant_name": config.PLANT_NAME,
            "branch_name": config.PLANT_BRANCH,
            "workshop": "Котлотурбинный цех (КТЦ)",
            "customer": "ПАО «Интер РАО»",
            "contractor": "Служба КИПиА, АСУ ТП и видеоаналитики GaugeVision AI",
        },
    }


@app.get("/api/specs/auto")
async def api_auto_specs_list(
    limit: int = Query(30, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> list[dict[str, Any]]:
    """Персистентный реестр автоматически сформированных проектов ТЗ (DEF-20)."""
    return await db.list_auto_spec_triggers(limit=limit)


@app.get("/api/specs/auto/{trigger_id}/download")
async def api_auto_spec_download(
    trigger_id: int,
    format: Literal["docx", "md"] = "docx",
    _user: dict[str, Any] = Depends(auth.require_role("operator")),
) -> Response:
    trig = await db.get_auto_spec_trigger(trigger_id)
    if trig is None:
        raise HTTPException(404, "Автоматически сформированный документ не найден")
    path_str = trig.get("docx_path") if format == "docx" else trig.get("md_path")
    if not path_str:
        raise HTTPException(404, "Файл документа ещё не сформирован")
    p = config.Path(path_str).resolve()
    if not p.is_relative_to(config.get_auto_specs_dir().resolve()) or not p.is_file():
        raise HTTPException(404, "Файл документа недоступен")
    media = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if format == "docx" else "text/markdown; charset=utf-8"
    )
    return Response(
        p.read_bytes(),
        media_type=media,
        headers={
            "Content-Disposition": f"attachment; filename=\"{p.name}\"",
            "Cache-Control": "no-store",
        },
    )


async def _load_period_history_and_events(period: str) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], _dt.datetime]:
    """Загружает фактическую историю из SQLite `readings` и `events` строго за выбранный период (DEF-03)."""
    await service._flush_db()
    _, period_hours = PERIOD_LABELS.get(period, PERIOD_LABELS["12h"])
    now_utc = _dt.datetime.now(_dt.timezone.utc)
    since_iso = (now_utc - _dt.timedelta(hours=period_hours)).isoformat(timespec="milliseconds")
    until_iso = now_utc.isoformat(timespec="milliseconds")
    hstats = await db.get_period_reading_stats(since_iso, until_iso)
    db_evs = await db.list_events_in_period(since_iso, until_iso, limit=5000)
    # Объединяем персистентные события БД с ещё не записанными в БД событиями из памяти без дубликатов
    by_id = {int(e["id"]): e for e in db_evs if e.get("id") is not None}
    for e in service.events.list(limit=1000):
        eid = e.get("id")
        if eid is not None and int(eid) not in by_id:
            by_id[int(eid)] = e
    merged_evs = list(by_id.values())
    return hstats, merged_evs, now_utc


async def _resolve_spec_optimization(
    req: SpecGenerateRequest,
    instruments: list[dict[str, Any]],
    disp: dict[str, Any],
    pred: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[str] | None]:
    opt_res: dict[str, Any] | None = None
    sel_ids: list[str] | None = req.selected_instrument_ids
    if req.optimization_plan_id is not None:
        plan = await db.get_modernization_plan(req.optimization_plan_id)
        if plan is None:
            raise HTTPException(404, "Указанный план оптимизации модернизации не найден")
        opt_res = plan.get("result") or None
        sel_ids = plan.get("selected_ids") or []
    elif req.optimization_budget_rub is not None:
        passports = await service.get_merged_passports(instruments)
        opt_res = await service.run_optimizer_nonblocking(
            dispatch_overview=disp,
            predictive_overview=pred,
            passports_by_id=passports,
            budget_rub=req.optimization_budget_rub,
            objective=req.optimization_objective,
            group_filter=req.group,
            economics_config=req.economics_config.model_dump(exclude_none=True) if req.economics_config else None,
            include_frontier=False,
            time_limit_s=2.0,
        )
        solver_info = opt_res.get("solver") or {}
        has_feasible = bool(solver_info.get("has_feasible_solution"))
        if not has_feasible or opt_res.get("status") not in ("optimal", "time_limit"):
            raise HTTPException(
                422,
                solver_info.get("infeasibility_reason")
                or f"Оптимизация для ТЗ не дала допустимого решения (статус «{opt_res.get('status')}»)",
            )
        sel_ids = [x["instrument_id"] for x in opt_res.get("selected") or []]
    return opt_res, sel_ids


@app.post("/api/specs/preview")
async def api_specs_preview(
    req: SpecGenerateRequest,
    _user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> dict[str, Any]:
    instruments = service.public_instruments()
    hstats, events, now_utc = await _load_period_history_and_events(req.period)
    disp = service.dispatch.overview(instruments, events, service.stream_telemetry_map())
    pred = service._last_predictive_overview or await service.compute_predictive_overview(instruments=instruments)
    opt_res, sel_ids = await _resolve_spec_optimization(req, instruments, disp, pred)
    try:
        bundle = await generate_spec_bundle(
            dispatch_overview=disp,
            events=events,
            snapshot_lookup={},
            period=req.period,
            group_filter=req.group,
            instrument_id=req.instrument_id,
            requisites=req.model_dump(
                exclude_none=True,
                exclude={"economics_config", "selected_instrument_ids", "optimization_plan_id", "optimization_budget_rub", "optimization_objective"},
            ),
            mode=req.mode,
            history_stats=hstats,
            economics_config=req.economics_config.model_dump(exclude_none=True) if req.economics_config else None,
            predictive_overview=pred,
            optimization_result=opt_res,
            selected_instrument_ids=sel_ids,
            strict_scope=True,
            now_utc=now_utc,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "doc_number": bundle["doc_number"],
        "date_str": bundle["date_str"],
        "period": bundle["period"],
        "period_hours": bundle["period_hours"],
        "db_samples_count": bundle["db_samples_count"],
        "coverage_hours": bundle["coverage_hours"],
        "coverage_sufficient": bundle["coverage_sufficient"],
        "period_events_count": bundle["period_events_count"],
        "engine_used": bundle["engine_used"],
        "executive_summary": bundle["executive_summary"],
        "scoped_count": len(bundle["scoped_items"]),
        "defective_count": len(bundle["defective_items"]),
        "tz_count": len(bundle["tz_items"]),
        "economics": bundle["economics"],
        "optimization_applied": opt_res is not None or sel_ids is not None,
        "markdown": bundle["markdown"],
    }


@app.post("/api/specs/generate")
async def api_specs_generate(
    req: SpecGenerateRequest,
    request: Request,
    user: dict[str, Any] = Depends(auth.require_role("engineer")),
) -> Response:
    instruments = service.public_instruments()
    hstats, events, now_utc = await _load_period_history_and_events(req.period)
    disp = service.dispatch.overview(instruments, events, service.stream_telemetry_map())
    pred = service._last_predictive_overview or await service.compute_predictive_overview(instruments=instruments)
    opt_res, sel_ids = await _resolve_spec_optimization(req, instruments, disp, pred)
    snaps = _collect_snapshots_by_inst(events)
    try:
        bundle = await generate_spec_bundle(
            dispatch_overview=disp,
            events=events,
            snapshot_lookup=snaps,
            period=req.period,
            group_filter=req.group,
            instrument_id=req.instrument_id,
            requisites=req.model_dump(
                exclude_none=True,
                exclude={"economics_config", "selected_instrument_ids", "optimization_plan_id", "optimization_budget_rub", "optimization_objective"},
            ),
            mode=req.mode,
            history_stats=hstats,
            economics_config=req.economics_config.model_dump(exclude_none=True) if req.economics_config else None,
            predictive_overview=pred,
            optimization_result=opt_res,
            selected_instrument_ids=sel_ids,
            strict_scope=True,
            now_utc=now_utc,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await db.log_audit(username=user["username"], role=user["role"], action="GENERATE_SPEC",
                       target=f"{bundle['doc_number']}:{req.period}:{req.format}", status_code=200,
                       ip=request.client.host if request.client else None)
    safe_doc = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in bundle["doc_number"])[:50] or "TZ_KIP"
    if req.format == "md":
        fname = f"{safe_doc}_TZ_GaugeVision.md"
        return Response(
            bundle["markdown"].encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f"attachment; filename=\"TZ_GaugeVision.md\"; filename*=UTF-8''{quote(fname)}",
                "Cache-Control": "no-store",
            },
        )
    docx_bytes = await asyncio.get_running_loop().run_in_executor(None, render_spec_docx, bundle)
    fname = f"{safe_doc}_Дефектная_ведомость_и_ТЗ.docx"
    return Response(
        docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": f"attachment; filename=\"TZ_GaugeVision.docx\"; filename*=UTF-8''{quote(fname)}",
            "Cache-Control": "no-store",
        },
    )


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Необработанная ошибка %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse({"detail": "Внутренняя ошибка сервера"}, status_code=500)
