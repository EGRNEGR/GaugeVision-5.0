"""Совместимость с текстовым T-22. Фотографии обрабатывает только app.autocal."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .scale_units import detect_units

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


def suggest_scale_calibration(frame: np.ndarray | None, ocr_text: str | None,
                              roi: dict | None = None) -> dict[str, Any]:
    """Текст без координат недостаточен для предложения, пригодного к сохранению."""
    from .autocal import Proposal, propose

    if ocr_text and ocr_text.strip():
        hint = parse_scale_from_text(ocr_text, backend_confidence=0.96)
        return {**Proposal(False, reason="text_only").response(), **hint.to_dict()}
    if frame is None:
        return Proposal(False, reason="no_frame").response()
    return propose(frame, roi).response()
