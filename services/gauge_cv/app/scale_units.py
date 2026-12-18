"""Единицы шкалы для текстовых подсказок и числовой калибровки."""
import re

_UNIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("кгс/см²", re.compile(r"(?:кгс\s*/\s*см\s*[2²]|kgf\s*/\s*cm\s*[2²]|kg\s*/\s*cm\s*[2²])", re.IGNORECASE)),
    ("MPa", re.compile(r"(?:\bmpa\b|\bмпа\b)", re.IGNORECASE)),
    ("kPa", re.compile(r"(?:\bkpa\b|\bкпа\b)", re.IGNORECASE)),
    ("bar", re.compile(r"(?:\bbar\b|\bбар\b)", re.IGNORECASE)),
    ("А", re.compile(r"^[AА]$", re.I)),
    ("В", re.compile(r"^[VВ]$", re.I)),
    ("Па", re.compile(r"^(?:Pa|Па)$", re.I)),
    ("%", re.compile(r"^%$")),
    ("psi", re.compile(r"\bpsi\b", re.IGNORECASE)),
    ("°C", re.compile(r"(?:°\s*c|℃|\bdeg\s*c\b|\bград\.?\s*[cс]\b|°\s*с)", re.IGNORECASE)),
)

def detect_units(text: str) -> str | None:
    if not text:
        return None
    for canonical, pat in _UNIT_PATTERNS:
        if pat.search(text):
            return canonical
    return None


def service_unit(unit: str) -> str:
    return {"MPa": "МПа", "bar": "бар", "kPa": "кПа", "V": "В", "A": "А"}.get(unit, unit)
