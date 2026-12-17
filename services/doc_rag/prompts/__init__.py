"""System prompt loader and language detection for GaugeVision 5.0 doc_rag."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

PROMPTS_DIR = Path(__file__).resolve().parent
AVAILABLE_PROMPTS: tuple[str, ...] = ("qa", "map_reduce_summary", "safety_act")

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def detect_language(text: str) -> Literal["ru", "en"]:
    """Detect whether text is Russian or English (defaults to 'ru' when Cyrillic or empty)."""
    if not text or not text.strip():
        return "ru"
    if _CYRILLIC_RE.search(text):
        return "ru"
    if _LATIN_RE.search(text):
        return "en"
    return "ru"


def load_prompt(name: str, lang: str = "ru") -> str:
    """Load a RU or EN system prompt from `services/doc_rag/prompts/`."""
    if name not in AVAILABLE_PROMPTS:
        raise ValueError(f"Unknown prompt name {name!r}; expected one of {AVAILABLE_PROMPTS}")
    normalized_lang = lang.strip().lower()
    if normalized_lang not in {"ru", "en"}:
        raise ValueError(f"Unsupported prompt language {lang!r}; expected 'ru' or 'en'")
    path = PROMPTS_DIR / f"{name}_{normalized_lang}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {path}")
    return path.read_text(encoding="utf-8").strip()


__all__ = ["AVAILABLE_PROMPTS", "PROMPTS_DIR", "detect_language", "load_prompt"]
