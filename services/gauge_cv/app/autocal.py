"""Одноразовое предложение шкалы. Вход — только пиксели и геометрия ROI.
Углы в системе vision. Ни конфигурация прибора, ни уставки здесь не изменяются.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import cv2
import numpy as np

from . import config, vision
from .scale_units import detect_units, service_unit
from .scale_vlm import ScaleVLMVerifier

log = logging.getLogger("gaugevision.autocal")

WIDE = 1.2                     # «широкий» циферблат: радиус ROI → size / 2 / WIDE
LABEL_RHO = (0.35, 1.15)       # кольцо подписей, доли радиуса ROI
LABEL_MIN_SCORE = 0.6          # уверенность OCR
FIT_TOL_DEG = 10.0
MIN_INLIERS = 4
STANDARD = (0.6, 1, 1.6, 2.5, 4, 6, 10, 16, 25, 40, 60, 100, 160, 250, 400, 600)
ANG_STEP = 0.25                # шаг полярной развёртки, градусы

_NUM_RE = re.compile(r"^[-−]?\d+(?:[.,]\d+)?$")


@dataclass
class Label:
    text: str
    value: float
    angle: float          # градусы, система vision
    rho: float            # доли радиуса ROI
    score: float
    xy: tuple[int, int]   # центр на «широком» циферблате


class DialLocator(Protocol):
    """Точка подключения будущего детектора позы циферблата."""
    def __call__(self, frame: np.ndarray) -> vision.DialROI | None: ...


REASONS = {
    "no_frame": "Нет снимка прибора.",
    "text_only": "Текст без координат не подтверждает геометрию шкалы.",
    "ocr_unavailable": "RapidOCR недоступен.",
    "unreadable": "Низкий контраст или нерезкое изображение.",
    "few_labels": "Недостаточно согласованных чисел на одном кольце.",
    "ambiguous": "На шкале несколько возможных диапазонов или единиц.",
    "no_arc": "Не найдена непрерывная дуга регулярных делений.",
    "bad_fit": "Значения не согласуются с углами и шагом делений.",
    "endpoints": "Крайние деления не подтверждают пределы шкалы.",
    "vlm_conflict": "Проверка VLM противоречит подписям шкалы.",
    "vlm_unavailable": "Нет достоверного ответа проверяющей модели.",
    "timeout": "Превышено время анализа снимка.",
    "bad_roi": "Проверьте область прибора.",
}


@dataclass
class Proposal:
    ok: bool
    calibration: dict[str, Any] | None = None
    confidence: float = 0.0
    reason: str | None = None
    labels: list[Label] = field(default_factory=list)
    inliers: list[int] = field(default_factory=list)
    ticks: list[float] = field(default_factory=list)
    ms: float = 0.0
    debug: dict[str, Any] = field(default_factory=dict)

    step: float | None = None
    unit: str | None = None
    gauge_type: str | None = None
    current_reading: float | None = None
    warnings: list[str] = field(default_factory=list)

    def response(self) -> dict[str, Any]:
        cal = self.calibration if self.ok else {}
        return {
            "status": "PROPOSED" if self.ok else "NEEDS_MANUAL_REVIEW",
            "v_min": cal.get("v_min"), "v_max": cal.get("v_max"),
            "angle_min": cal.get("theta_min"), "angle_max": cal.get("theta_max"),
            "clockwise": cal["direction"] == "cw" if cal else None,
            "step": self.step if cal else None, "unit": self.unit, "gauge_type": self.gauge_type,
            "current_reading": self.current_reading if cal else None,
            "confidence": round(self.confidence, 3) if cal else 0.0, "inliers_count": len(self.inliers),
            "processing_ms": round(self.ms, 1), "warnings": self.warnings,
            "reasons": [] if self.ok else [REASONS[self.reason]],
            "backend": "rapidocr", "min_val": cal.get("v_min"), "max_val": cal.get("v_max"),
            "units": self.unit,
        }

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "calibration": self.calibration, "confidence": round(self.confidence, 3),
            "reason": self.reason, "ms": round(self.ms, 1),
            "ticks": [round(a, 2) for a in self.ticks],
            "labels": [{"text": lb.text, "value": lb.value, "angle": round(lb.angle, 1), "rho": round(lb.rho, 3),
                        "score": round(lb.score, 2), "inlier": i in self.inliers}
                       for i, lb in enumerate(self.labels)],
            "debug": self.debug,
        }


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------
_ocr = None
_ocr_lock = threading.RLock()
_ocr_error: str | None = None


def _engine():
    with _ocr_lock:
        return _load_engine()


def _load_engine():
    global _ocr, _ocr_error
    if _ocr is not None or _ocr_error is not None:
        return _ocr
    try:
        from rapidocr_onnxruntime import RapidOCR
        _ocr = RapidOCR(det_limit_side_len=448, rec_img_shape=[3, 48, 80], rec_batch_num=4,
                        intra_op_num_threads=config.AUTOCAL_OCR_THREADS,
                        inter_op_num_threads=1)
    except Exception as exc:  # noqa: BLE001 — модуль необязательный, без OCR работает отказом
        _ocr_error = f"{type(exc).__name__}: {exc}"
        log.warning("Auto Calibration: OCR недоступно (%s)", _ocr_error)
    return _ocr


def available() -> bool:
    return _engine() is not None


def parse_number(text: str) -> float | None:
    t = text.strip().replace(" ", "").replace("−", "-").replace(",", ".")
    if not _NUM_RE.match(t) or sum(ch.isdigit() for ch in t) > 5:   # заводские и серийные номера
        return None
    # «02», «025» — OCR потеряло десятичную точку у подписи вида 0.2 / 0.25
    if len(t) >= 2 and t[0] == "0" and t[1].isdigit():
        t = "0." + t[1:]
    try:
        return float(t)
    except ValueError:
        return None


def read_labels(wide: np.ndarray) -> tuple[list[Label], set[str]]:
    """Два масштаба, объединение повторных наблюдений в координатах исходной ROI."""
    labels: list[Label] = []
    units = set()
    gray = cv2.cvtColor(wide, cv2.COLOR_BGR2GRAY)
    enhanced = cv2.createCLAHE(2.0, (8, 8)).apply(gray)
    for i, image in enumerate((wide, cv2.resize(enhanced, (480, 480)))):
        if i and len(labels) >= 5:
            break
        c = image.shape[1] / 2
        with _ocr_lock:
            res, _ = _engine()(image, use_cls=False)
        for box, text, score in res or []:
            if score < LABEL_MIN_SCORE:
                continue
            unit = detect_units(text.strip())
            if unit:
                units.add(service_unit(unit))
            value = parse_number(text)
            if value is None:
                continue
            x, y = np.mean(box, axis=0)
            rho = math.hypot(x - c, y - c) * WIDE / c
            if not LABEL_RHO[0] <= rho <= LABEL_RHO[1]:
                continue
            angle = math.degrees(math.atan2(y - c, x - c)) % 360
            xy = tuple(round(float(z * wide.shape[1] / (2 * c))) for z in (x, y))
            label = Label(text, value, angle, rho, float(score), xy)
            same = next((lb for lb in labels if math.dist(xy, lb.xy) < 0.04 * wide.shape[1]), None)
            if same is None:
                labels.append(label)
            elif score > same.score:
                labels[labels.index(same)] = label
    return sorted(labels, key=lambda lb: -lb.score)[:32], units


# ---------------------------------------------------------------------------
# Риски шкалы
# ---------------------------------------------------------------------------
def wide_dial(frame_bgr: np.ndarray, roi: vision.DialROI) -> np.ndarray:
    """Нормализованный циферблат с полем до WIDE радиусов ROI (масштаб относительно центра)."""
    size = config.DIAL_SIZE
    c = size / 2.0
    k = 1.0 / WIDE
    m = roi.matrix.copy()
    m[:, :2] *= k
    m[:, 2] = k * (m[:, 2] - c) + c
    return cv2.warpAffine(frame_bgr, m, (size, size), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def tick_evidence(wide_bgr: np.ndarray) -> list[dict]:
    """Радиальные штрихи рисок: длина штриха по углу (доли радиуса ROI) и основные риски."""
    size = wide_bgr.shape[1]
    c = size / 2.0
    r_roi = c / WIDE
    n_ang = int(round(360.0 / ANG_STEP))
    gray = cv2.cvtColor(wide_bgr, cv2.COLOR_BGR2GRAY)
    polar = cv2.warpPolar(gray, (int(c), n_ang), (c, c), c, cv2.WARP_POLAR_LINEAR)  # строки — угол
    # отклик — с 0,5 радиуса (длина основных рисок), кольцо рисок ищется только с 0,7 радиуса
    lo, hi = int(0.50 * r_roi), min(int(c) - 1, int(1.15 * r_roi))
    j_min = int(0.70 * r_roi) - lo
    band = polar[:, lo:hi]
    # штрих поперёк угла: ядро ~3° по углу; развёртка циклическая — дополняем строками с другого края
    kh = max(3, int(round(3.0 / ANG_STEP)) | 1)
    pad = kh
    ext = np.vstack([band[-pad:], band, band[:pad]])
    kern = cv2.getStructuringElement(cv2.MORPH_RECT, (1, kh))
    resp = {"dark": cv2.morphologyEx(ext, cv2.MORPH_BLACKHAT, kern)[pad:-pad].astype(np.float32),
            "light": cv2.morphologyEx(ext, cv2.MORPH_TOPHAT, kern)[pad:-pad].astype(np.float32)}

    # кольцо рисок — радиальное окно, в котором пики углового профиля складываются в самую длинную
    # цепочку с постоянным шагом: так выглядят только риски (надписи, стрелка и ободок регулярного
    # «гребня» не образуют)
    win_cols = max(4, int(0.06 * r_roi))
    stride = max(2, int(0.02 * r_roi))
    candidates = []
    for polarity, r in resp.items():
        for j0 in range(j_min, r.shape[1] - win_cols + 1, stride):
            profile = r[:, j0:j0 + win_cols].mean(axis=1)
            peaks = _profile_peaks(profile)
            chain = tick_chain(peaks)
            if chain:
                candidates.append({"polarity": polarity, "peaks": chain["peaks"],
                                   "strength": float(np.percentile(profile, 95)), "chain": chain,
                                   "raw": peaks})
    return candidates


def _profile_peaks(prof: np.ndarray) -> np.ndarray:
    """Локальные максимумы углового профиля (окно ±0,6°) выше фона, градусы."""
    w = max(1, int(round(0.6 / ANG_STEP)))
    ext_p = np.concatenate([prof[-w:], prof, prof[:w]])
    win = np.lib.stride_tricks.sliding_window_view(ext_p, 2 * w + 1).max(axis=1)
    med, p95 = float(np.median(prof)), float(np.percentile(prof, 95))
    idx = np.where((prof >= win) & (prof > med + 0.3 * (p95 - med)))[0]
    return np.array([float(g.mean()) * ANG_STEP for g in np.split(idx, np.where(np.diff(idx) > 1)[0] + 1) if len(g)])


def tick_chain(peaks: np.ndarray) -> dict[str, Any] | None:
    """Самая длинная цепочка пиков с постоянным шагом (допускается одна пропущенная риска подряд)."""
    pk = np.sort(np.asarray(peaks, float) % 360.0)
    n = len(pk)
    if n < 6:
        return None
    diffs = (np.roll(pk, -1) - pk) % 360.0
    cand = diffs[(diffs >= 1.0) & (diffs <= 15.0)]
    if len(cand) < 5:
        return None
    hist, edges = np.histogram(cand, bins=np.arange(1.0, 15.5, 0.5))
    k = int(np.argmax(hist))
    sel = cand[(cand >= edges[k] - 0.5) & (cand <= edges[k + 1] + 0.5)]
    s = float(np.median(sel))
    # Сначала ищем реальные промежутки между рисками. Один пропуск допустим.
    multiple = np.rint(diffs / s)
    ok = (multiple >= 1) & (multiple <= 2) & (np.abs(diffs / s - multiple) < 0.32)
    # Выбросы от стрелки и букв внутри дуги не должны менять разрез окружности.
    supported = np.flatnonzero(ok & (np.roll(ok, 1) | np.roll(ok, -1)))
    if len(supported) < 7:
        return None
    ids = np.union1d(supported, (supported + 1) % n)
    gaps = (np.roll(pk[ids], -1) - pk[ids]) % 360
    chain = np.roll(pk[ids], -int(gaps.argmax()) - 1)
    span = (chain[-1] - chain[0]) % 360
    if not 60 <= span <= 335 or len(chain) * s < 0.65 * span:
        return None
    return {"start": float(chain[0]), "end": float(chain[-1]), "spacing": float(s),
            "n": len(chain), "peaks": chain.tolist()}


def polar_fit(labels: list[Label], start: float, span: float):
    """Детерминированный RANSAC по парам в одном кольце. Разрез в мёртвой зоне."""
    u = np.array([(lb.angle - start + (360 - span) / 2) % 360 - (360 - span) / 2 for lb in labels])
    v = np.array([lb.value for lb in labels], float)
    rho = np.array([lb.rho for lb in labels])
    # Если минимум две дробные подписи подтверждают порядок величины, проверяем
    # гипотезу пропущенной точки в целых токенах. Решает согласие с остальным рядом.
    fractional = [x for x in v if x != round(x)]
    variants = [v]
    if len(fractional) >= 2:
        magnitude = max(map(abs, fractional))
        for factor in (10, 100):
            corrected = np.where((abs(v) > 4 * magnitude) & (v == np.round(v)), v / factor, v)
            if np.any(corrected != v):
                variants.append(corrected)
    hypotheses = [_fit_ring(u, values, rho, span) for values in variants]
    return max((f for f in hypotheses if f), key=lambda f: (len(f[0]), -f[3]), default=None)


def _fit_ring(u, v, rho, span):
    fits = {}
    for i, j in zip(*np.triu_indices(len(v), 1)):
        if abs(u[i] - u[j]) < 30 or v[i] == v[j] or abs(rho[i] - rho[j]) > 0.19:
            continue
        slope = (u[j] - u[i]) / (v[j] - v[i])
        err = abs(u - u[i] - slope * (v - v[i]))
        mask = (err <= FIT_TOL_DEG) & (abs(rho - (rho[i] + rho[j]) / 2) < 0.115)
        idx = tuple(int(k) for k in np.flatnonzero(mask))
        if len(idx) < MIN_INLIERS or idx in fits:
            continue
        k = list(idx)
        if len(set(v[k])) != len(k) or np.ptp(u[k]) < max(55, 0.49 * span):
            continue
        a, b = np.polyfit(v[k], u[k], 1)
        rms = float(np.sqrt(np.mean((u[k] - a * v[k] - b) ** 2)))
        if rms <= min(5.5, span * 0.025):
            fits[idx] = (len(k), float(np.median(rho[k])), -rms)
    if not fits:
        return None
    # Внешняя шкала приоритетна только среди равноценных согласованных колец.
    best = max(fits, key=lambda k: (fits[k][0], round(fits[k][1], 1), fits[k][2]))
    ambiguous = any(len(k) == len(best) and len(set(k) & set(best)) <= 1
                    and abs(fits[k][1] - fits[best][1]) < 0.12 for k in fits)
    return list(best), u[list(best)], v[list(best)], -fits[best][2], ambiguous


def fit_scale(labels: list[Label], ticks: dict, units: set[str]) -> Proposal:
    pr = Proposal(False, labels=labels, ticks=ticks["peaks"])
    def reject(reason):
        pr.reason = reason
        return pr

    if len(labels) < MIN_INLIERS:
        return reject("few_labels")
    chain = ticks.get("chain") or tick_chain(np.asarray(pr.ticks))
    if not chain:
        return reject("no_arc")
    start = chain["start"]
    arc = (np.array(chain["peaks"]) - start) % 360
    span = float(arc[-1])
    fit = polar_fit(labels, start, span)
    if not fit:
        return reject("few_labels")
    idx, u, v, rms, ambiguous = fit
    pr.inliers = idx
    pr.debug.update(span=span, rms=rms, marks=len(arc))
    if ambiguous or len(units) > 1:
        return reject("ambiguous")
    # Проверка регулярности до восстановления пропущенных делений.
    gaps = np.diff(arc)
    pitch = float(np.median(gaps))
    multiples = np.maximum(1, np.rint(gaps / pitch))
    if np.max(multiples) > 6 or np.mean(abs(gaps / pitch - multiples)) > 0.18:
        return reject("no_arc")
    ordinal = np.r_[0, np.cumsum(multiples)]
    n = ordinal[-1]
    pos = np.interp(u, arc, ordinal)
    a, _ = np.polyfit(v, pos, 1)
    step = float(np.min(np.diff(np.sort(v))))
    m = round(abs(a) * step)
    if not 1 <= m <= 100:
        return reject("bad_fit")
    t = math.copysign(m / step, a)
    offset = np.median(pos - t * v)
    residual = float(max(abs(pos - t * v - offset)))
    pr.debug.update(residual=residual, divisions=float(n), pitch=pitch)
    if residual * pitch > 10 or residual > max(1.7, 0.03 * n):
        return reject("bad_fit")
    # Ни один подтверждённый номинал не может оказаться за концами дуги.
    grid = np.rint(((np.array([0, n]) - offset) / t - v.min()) / step) * step + v.min()
    lo, hi = sorted(round(float(x), 9) for x in grid)
    pr.debug.update(grid=[lo, hi], end_error=float(max(abs(t * grid + offset - [0, n]))))
    if (lo > v.min() + 1e-8 or hi < v.max() - 1e-8 or hi <= lo
            or pr.debug["end_error"] > min(m * 0.32, max(1.5, 0.025 * n))
            or np.ptp(v) < 0.54 * (hi - lo) - 1e-8
            or min(u) < -8 or max(u) > span + 8):
        return reject("endpoints")
    # Отрицательный предел требует видимой подписи со знаком. Положительное
    # начало в одном интервале от нуля неотличимо от обрезанной шкалы.
    if (lo < 0 and min(v) >= 0) or (0 < lo <= step + 1e-8 and lo < hi / 2):
        return reject("endpoints")
    bounds = [start, chain["end"]]
    missing = int(round(abs(t) * (hi - lo) - n))
    if abs(missing) > 1:
        return reject("endpoints")
    if missing:
        side = int(abs(t * grid[1] + offset - n) > abs(t * grid[0] + offset))
        delta = (1 if side else -1) * missing
        local = float(np.median(gaps[-5:] if side else gaps[:5]))
        predicted = bounds[side] + local * delta
        raw = np.asarray(ticks.get("raw", pr.ticks))
        distance = abs((raw - predicted + 180) % 360 - 180)
        if min(distance) < 0.32 * pitch:
            bounds[side] = float(raw[distance.argmin()])
        elif pitch > 0.035 * span:
            return reject("endpoints")
        pr.debug["edge_correction"] = delta
    clockwise = t > 0
    first, last = bounds if clockwise else bounds[::-1]
    pr.calibration = {"v_min": lo, "v_max": hi, "theta_min": round(first, 3),
                      "theta_max": round(last, 3), "direction": "cw" if clockwise else "ccw"}
    pr.step = round(step / m, 10)
    standard = hi in STANDARD and lo in (0, -0.1, -1)
    pr.confidence = min(0.99, 0.55 + 0.055 * len(idx) + 0.05 * standard - 0.025 * rms)
    pr.unit = next(iter(units), None)
    pr.gauge_type = type_for(pr.unit)
    pr.ok = True
    return pr


def type_for(unit):
    return next((name for name, cfg in config.GAUGE_TYPES.items() if unit in cfg["units"]), None)


def propose_wide(wide_bgr: np.ndarray) -> Proposal:
    if not available():
        return Proposal(False, reason="ocr_unavailable")
    gray = cv2.cvtColor(wide_bgr, cv2.COLOR_BGR2GRAY)
    if gray.std() < 5 or cv2.Laplacian(gray, cv2.CV_32F).var() < 5:
        return Proposal(False, reason="unreadable")
    labels, units = read_labels(wide_bgr)
    if len(labels) < MIN_INLIERS:
        return Proposal(False, reason="few_labels", labels=labels)
    bands = tick_evidence(wide_bgr)
    if not bands:
        return Proposal(False, reason="no_arc", labels=labels)
    # Выбор кольца по плотности, контрасту штрихов и согласованности подписей.
    def support(band):
        return len(band["peaks"]) * math.sqrt(band["strength"])

    bands.sort(key=support, reverse=True)
    candidates = []
    for band in bands:
        if support(band) < 0.65 * support(bands[0]):
            break
        candidate = fit_scale(labels, band, units)
        if candidate.ok:
            candidates.append((support(band) / (1 + candidate.debug["end_error"]), candidate))
    if not candidates:
        return fit_scale(labels, bands[0], units)
    weight, chosen = max(candidates, key=lambda pair: pair[0])
    for score, other in candidates:
        if score < weight * 0.75:
            continue
        if any(other.calibration[k] != chosen.calibration[k] for k in ("v_min", "v_max", "direction")):
            return Proposal(False, reason="ambiguous", labels=labels)
    return chosen


def propose(frame_bgr: np.ndarray, roi: vision.DialROI | dict | None = None, *,
            locator: DialLocator = vision.detect_dial, verifier: ScaleVLMVerifier | None = None) -> Proposal:
    start = time.perf_counter()
    if isinstance(roi, dict):
        roi = vision.manual_roi(frame_bgr, roi)
        if roi is None:
            return Proposal(False, reason="bad_roi")
    if roi is None:
        roi = locator(frame_bgr) or vision.frame_roi(frame_bgr)
    wide = wide_dial(frame_bgr, roi)
    pr = propose_wide(wide)
    if pr.ok:
        verifier = verifier or ScaleVLMVerifier()
        if not pr.unit or len(pr.inliers) <= 5 or pr.confidence < 0.8:
            check_verifier(pr, verifier, wide)
    if pr.ok:
        needle = vision.estimate_needle(vision.normalize_dial(frame_bgr, roi),
                                        vision.needle_search_arc(pr.calibration))
        if needle.angle_deg is not None and needle.confidence >= 0.35:
            pr.current_reading = vision.angle_to_value(needle.angle_deg, pr.calibration)
        if pr.current_reading is None:
            pr.warnings.append("Стрелка не распознана уверенно.")
        if not pr.unit:
            pr.warnings.append("Единица измерения не подтверждена. Проверьте её вручную.")
    pr.ms = (time.perf_counter() - start) * 1000
    if pr.ms > 3000:
        pr.ok, pr.reason = False, "timeout"
    if not pr.ok:
        pr.calibration, pr.confidence = None, 0.0
    return pr


def check_verifier(pr: Proposal, verifier: ScaleVLMVerifier, frame: np.ndarray) -> None:
    result = verifier.verify(frame)
    if result is None and verifier.backend == "mock":
        return
    if not result or result.confidence < 0.7:
        pr.ok, pr.reason = False, "vlm_unavailable"
        return
    unit = service_unit(result.unit)
    if (not math.isclose(result.v_min, pr.calibration["v_min"])
            or not math.isclose(result.v_max, pr.calibration["v_max"])
            or (pr.unit and pr.unit != unit) or type_for(unit) != result.gauge_type):
        pr.ok, pr.reason = False, "vlm_conflict"
        return
    pr.unit, pr.gauge_type = unit, result.gauge_type
