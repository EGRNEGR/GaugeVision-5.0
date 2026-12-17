"""
GaugeVision 5.0 (T-22) — Одноразовый OCR-помощник калибровки шкалы (`POST /api/v1/calibration/ocr-suggest`).

Определяет диапазон шкалы (min_val, max_val) и единицы измерения (bar, MPa, kPa, psi, °C, кгс/см²)
через опциональный локальный OCR-бэкенд (pytesseract / easyocr без скачивания весов)
или напрямую по тексту OCR-детектора с очисткой от ГОСТ/классов точности.
"""
from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

_UNIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("кгс/см²", re.compile(r"(?:кгс\s*/\s*см\s*[2²]|kgf\s*/\s*cm\s*[2²]|kg\s*/\s*cm\s*[2²])", re.IGNORECASE)),
    ("MPa", re.compile(r"(?:\bmpa\b|\bмпа\b)", re.IGNORECASE)),
    ("kPa", re.compile(r"(?:\bkpa\b|\bкпа\b)", re.IGNORECASE)),
    ("bar", re.compile(r"(?:\bbar\b|\bбар\b)", re.IGNORECASE)),
    ("psi", re.compile(r"\bpsi\b", re.IGNORECASE)),
    ("°C", re.compile(r"(?:°\s*c|℃|\bdeg\s*c\b|\bград\.?\s*[cс]\b|°\s*с)", re.IGNORECASE)),
)

_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:кл(?:асс)?|cl(?:ass)?)\.?\s*\d+(?:[.,]\d+)?", re.IGNORECASE),
    re.compile(r"\b(?:гост|gost|din|en|iso)\s*[\d-]+", re.IGNORECASE),
    re.compile(r"(?:№|s/n|sn)\s*\d+", re.IGNORECASE),
)

_NUMBER_RE = re.compile(r"(?<![A-Za-zА-Яа-я_])([+-]?\d+(?:[.,]\d+)?)(?![A-Za-zА-Яа-я_])")


@dataclass(frozen=True)
class ScaleSuggestion:
    min_val: float | None
    max_val: float | None
    units: str | None
    confidence: float
    detected_numbers: list[float] = field(default_factory=list)
    raw_text: str = ""
    backend: str = "fallback_parser"
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_val": self.min_val,
            "max_val": self.max_val,
            "units": self.units,
            "confidence": round(float(self.confidence), 3),
            "detected_numbers": list(self.detected_numbers),
            "raw_text": self.raw_text,
            "backend": self.backend,
            "warnings": list(self.warnings),
        }


def detect_units(text: str) -> str | None:
    if not text:
        return None
    for canonical, pat in _UNIT_PATTERNS:
        if pat.search(text):
            return canonical
    return None


def _longest_arithmetic_progression(nums: list[float]) -> list[float]:
    n = len(nums)
    if n <= 2:
        return list(nums)
    best: list[float] = [nums[0], nums[-1]]
    for i in range(n):
        for j in range(i + 1, n):
            step = nums[j] - nums[i]
            if step <= 1e-9:
                continue
            seq = [nums[i], nums[j]]
            tol = max(1e-4, abs(step) * 0.03)
            nxt = nums[j] + step
            for k in range(j + 1, n):
                if abs(nums[k] - nxt) <= tol:
                    seq.append(nums[k])
                    nxt = nums[k] + step
            if len(seq) > len(best):
                best = seq
    if len(best) >= 3:
        return best
    return [nums[0], nums[-1]]


def parse_scale_from_text(
    text: str,
    *,
    backend: str = "text_parser",
    backend_confidence: float = 0.95,
    warnings: list[str] | None = None,
) -> ScaleSuggestion:
    raw = (text or "").strip()
    warns = list(warnings or [])
    units = detect_units(raw)

    cleaned = raw
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub(" ", cleaned)

    parsed: list[float] = []
    for match in _NUMBER_RE.finditer(cleaned):
        token = match.group(1).replace(",", ".")
        try:
            val = float(token)
        except ValueError:
            continue
        if not any(abs(val - prev) <= 1e-9 for prev in parsed):
            parsed.append(val)

    parsed.sort()
    if len(parsed) < 2:
        if not warns:
            warns.append("На шкале найдено меньше двух числовых отметок")
        conf = 0.15 if (units or parsed) else 0.0
        return ScaleSuggestion(
            min_val=None,
            max_val=None,
            units=units,
            confidence=min(conf, backend_confidence),
            detected_numbers=parsed,
            raw_text=raw,
            backend=backend,
            warnings=warns,
        )

    ap = _longest_arithmetic_progression(parsed)
    min_val = float(ap[0])
    max_val = float(ap[-1])

    score = 0.55
    if len(ap) >= 3:
        score += 0.25
    if units is not None:
        score += 0.15
    if min_val == 0.0:
        score += 0.05
    conf = min(1.0, score) * max(0.1, min(1.0, backend_confidence))
    return ScaleSuggestion(
        min_val=min_val,
        max_val=max_val,
        units=units,
        confidence=conf,
        detected_numbers=parsed,
        raw_text=raw,
        backend=backend,
        warnings=warns,
    )


def extract_text_local_ocr(frame: np.ndarray) -> tuple[str, str, float, list[str]]:
    """Пытается извлечь текст шкалы локальным OCR-движком без скачивания весов."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)

    if importlib.util.find_spec("pytesseract") is not None:
        try:
            import pytesseract  # type: ignore

            txt = pytesseract.image_to_string(enhanced, config="--psm 11")
            return txt, "pytesseract", 0.85, []
        except Exception as exc:
            return "", "pytesseract_error", 0.0, [f"Ошибка pytesseract: {exc}"]

    if importlib.util.find_spec("easyocr") is not None:
        try:
            import easyocr  # type: ignore

            reader = easyocr.Reader(["en", "ru"], gpu=False, download_enabled=False)
            results = reader.readtext(enhanced, detail=0)
            return " ".join(str(r) for r in results), "easyocr", 0.85, []
        except Exception as exc:
            return "", "easyocr_error", 0.0, [f"Ошибка easyocr: {exc}"]

    return (
        "",
        "fallback_parser",
        0.0,
        ["Локальный OCR-бэкенд (pytesseract/easyocr) не установлен; укажите ocr_text или заполните вручную"],
    )


def suggest_scale_calibration(
    *,
    frame: np.ndarray | None = None,
    ocr_text: str | None = None,
) -> ScaleSuggestion:
    """Возвращает предложенные min_val, max_val, units и confidence для мастера калибровки."""
    if ocr_text is not None and ocr_text.strip():
        return parse_scale_from_text(ocr_text, backend="text_parser", backend_confidence=0.96)

    if frame is None or frame.size == 0:
        return ScaleSuggestion(
            min_val=None,
            max_val=None,
            units=None,
            confidence=0.0,
            warnings=["Не передан ни снимок шкалы, ни текст OCR"],
        )

    extracted, backend, b_conf, warns = extract_text_local_ocr(frame)
    if not extracted.strip():
        return ScaleSuggestion(
            min_val=None,
            max_val=None,
            units=None,
            confidence=0.0,
            raw_text="",
            backend=backend,
            warnings=warns,
        )
    return parse_scale_from_text(
        extracted,
        backend=backend,
        backend_confidence=b_conf,
        warnings=warns,
    )
