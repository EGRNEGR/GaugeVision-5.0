"""Второе мнение о пределах шкалы. Вызов только из рабочего потока CV."""
from __future__ import annotations

import base64
import os

import cv2
import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ScaleVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    v_min: float
    v_max: float
    unit: str = Field(min_length=1, max_length=24)
    gauge_type: str = Field(min_length=1, max_length=32)
    confidence: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.v_min >= self.v_max:
            raise ValueError("Invalid scale range")
        return self


class ScaleVLMVerifier:
    def __init__(self, backend: str | None = None, *, mock: ScaleVerdict | None = None):
        self.backend = backend or os.getenv("VLM_BACKEND", "mock")
        self.mock = mock
        if self.backend not in ("mock", "ollama", "openai_compat"):
            raise ValueError("Unsupported VLM_BACKEND")

    def verify(self, frame) -> ScaleVerdict | None:
        if self.backend == "mock":
            return self.mock  # нет независимого сигнала, не выдумываем подтверждение
        ok, buf = cv2.imencode(".jpg", frame)
        if not ok:
            return None
        image = base64.b64encode(buf).decode("ascii")
        prompt = ("Read the outer analog dial scale, not the needle. Return ONLY JSON with "
                  "v_min and v_max (numbers), unit (MPa, bar, kPa, psi, °C, V, A), "
                  "gauge_type (pressure, temperature, electrical, level, draft, flow), "
                  "confidence (0..1, zero if uncertain).")
        model = os.getenv("VLM_MODEL", "smolvlm")
        headers = {}
        if self.backend == "ollama":
            url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/generate"
            payload = dict(model=model, prompt=prompt, images=[image], stream=False,
                           format="json", options={"temperature": 0})
        else:
            url = os.getenv("VLM_OPENAI_BASE_URL", "").rstrip("/") + "/chat/completions"
            if key := os.getenv("VLM_OPENAI_API_KEY"):
                headers["Authorization"] = "Bearer " + key
            content = [{"type": "text", "text": prompt},
                       {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}}]
            payload = dict(model=model, temperature=0, messages=[dict(role="user", content=content)],
                           response_format={"type": "json_object"})
        try:
            response = httpx.post(url, json=payload, headers=headers, timeout=1.8)
            data = response.raise_for_status().json()
            raw = data["response"] if self.backend == "ollama" else data["choices"][0]["message"]["content"]
            return ScaleVerdict.model_validate_json(raw)
        except (ValueError, KeyError, TypeError, IndexError, httpx.HTTPError):
            return None
