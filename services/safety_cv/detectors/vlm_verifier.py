"""Asynchronous secondary VLM verifier for borderline safety_cv alerts."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import cv2
import httpx
import numpy as np

VLMBackendName = Literal["mock", "ollama", "openai_compat"]


@dataclass(slots=True)
class VLMVerifierConfig:
    """Configuration for secondary VLM alert verification."""

    backend: VLMBackendName = "mock"
    min_confidence: float = 0.35
    high_confidence: float = 0.65
    timeout_s: float = 8.0
    ollama_base_url: str = "http://127.0.0.1:11434"
    openai_base_url: str = ""
    openai_api_key: str = ""
    model: str = "smolvlm"
    fail_open: bool = False

    def __post_init__(self) -> None:
        backend_norm = str(self.backend).strip().lower()
        if backend_norm not in {"mock", "ollama", "openai_compat"}:
            raise ValueError(f"Unsupported VLM_BACKEND: {self.backend!r}")
        self.backend = backend_norm  # type: ignore[assignment]
        if not (0.0 <= self.min_confidence < self.high_confidence <= 1.0):
            raise ValueError(
                "Expected 0.0 <= min_confidence < high_confidence <= 1.0, "
                f"got min={self.min_confidence}, high={self.high_confidence}"
            )
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

    @classmethod
    def from_env(cls) -> VLMVerifierConfig:
        """Build configuration from environment variables."""
        backend = os.getenv("VLM_BACKEND", "mock").strip().lower() or "mock"
        return cls(
            backend=backend,  # type: ignore[arg-type]
            min_confidence=float(os.getenv("VLM_MIN_CONFIDENCE", "0.35")),
            high_confidence=float(os.getenv("VLM_HIGH_CONFIDENCE", "0.65")),
            timeout_s=float(os.getenv("VLM_TIMEOUT_S", "8.0")),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip(),
            openai_base_url=(
                os.getenv("VLM_OPENAI_BASE_URL") or os.getenv("OPENAI_BASE_URL", "")
            ).strip(),
            openai_api_key=(
                os.getenv("VLM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY", "")
            ).strip(),
            model=os.getenv("VLM_MODEL", "smolvlm").strip() or "smolvlm",
            fail_open=os.getenv("VLM_FAIL_OPEN", "false").strip().lower() in {"1", "true", "yes"},
        )


@dataclass(slots=True)
class AlertCandidate:
    """Candidate safety alert routed through confidence gating and optional VLM check."""

    event_type: str
    confidence: float
    camera_id: str = "cam-01"
    payload: dict[str, Any] = field(default_factory=dict)
    frame: np.ndarray | bytes | None = None


@dataclass(slots=True, frozen=True)
class VLMVerificationResult:
    """Outcome of VLM verification or confidence-threshold short-circuit."""

    confirmed: bool
    decision: Literal["confirmed", "rejected", "uncertain"]
    vlm_called: bool
    backend: str
    original_confidence: float
    verified_confidence: float
    reason: str
    latency_ms: float
    raw_response: str | None = None


def _encode_frame_jpeg_b64(frame: np.ndarray | bytes | None) -> str | None:
    if frame is None:
        return None
    if isinstance(frame, (bytes, bytearray)):
        return base64.b64encode(bytes(frame)).decode("ascii")
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not ok:
        raise ValueError("Failed to encode frame as JPEG")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _extract_json_verdict(raw_text: str, fallback_conf: float) -> tuple[bool, float, str]:
    text = raw_text.strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            confirmed = bool(data.get("confirmed", False))
            conf = float(data.get("confidence", fallback_conf))
            conf = max(0.0, min(1.0, conf))
            reason = str(data.get("reason") or ("VLM confirmed" if confirmed else "VLM rejected"))
            return confirmed, conf, reason
        except (ValueError, TypeError):
            pass

    lower = text.lower()
    if any(token in lower for token in ("confirmed", "true", "yes", "violation")):
        return True, max(fallback_conf, 0.7), text[:200] or "VLM confirmed"
    return False, min(fallback_conf, 0.3), text[:200] or "VLM rejected"


class VLMVerifier:
    """Asynchronous secondary VLM verifier with confidence gating (0.35 - 0.65)."""

    def __init__(
        self,
        config: VLMVerifierConfig | None = None,
        *,
        mock_responder: Callable[[AlertCandidate], tuple[bool, float, str]] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config or VLMVerifierConfig.from_env()
        self._mock_responder = mock_responder
        self._http_client = http_client
        self.call_count: int = 0

    @staticmethod
    def _build_prompt(candidate: AlertCandidate) -> str:
        return (
            f"Verify industrial safety alert '{candidate.event_type}' on camera '{candidate.camera_id}'. "
            f"Detector confidence={candidate.confidence:.2f}, payload={json.dumps(candidate.payload, ensure_ascii=False)}. "
            'Reply ONLY with JSON: {"confirmed": true|false, "confidence": 0.0-1.0, "reason": "short explanation"}.'
        )

    async def verify(
        self,
        candidate: AlertCandidate | None = None,
        *,
        event_type: str | None = None,
        confidence: float | None = None,
        frame: np.ndarray | bytes | None = None,
        camera_id: str = "cam-01",
        payload: dict[str, Any] | None = None,
    ) -> VLMVerificationResult:
        """Verify an alert candidate; only borderline confidence [0.35, 0.65) invokes the VLM."""
        if candidate is None:
            if event_type is None or confidence is None:
                raise ValueError("Provide either candidate or both event_type and confidence")
            candidate = AlertCandidate(
                event_type=event_type,
                confidence=float(confidence),
                camera_id=camera_id,
                payload=dict(payload or {}),
                frame=frame,
            )

        t0 = time.perf_counter()
        conf = float(candidate.confidence)

        if conf >= self.config.high_confidence:
            return VLMVerificationResult(
                confirmed=True,
                decision="confirmed",
                vlm_called=False,
                backend=self.config.backend,
                original_confidence=conf,
                verified_confidence=conf,
                reason=f"Confidence {conf:.2f} >= {self.config.high_confidence:.2f}; accepted without VLM",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        if conf < self.config.min_confidence:
            return VLMVerificationResult(
                confirmed=False,
                decision="rejected",
                vlm_called=False,
                backend=self.config.backend,
                original_confidence=conf,
                verified_confidence=conf,
                reason=f"Confidence {conf:.2f} < {self.config.min_confidence:.2f}; dropped without VLM",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        self.call_count += 1
        if self.config.backend == "mock":
            return await self._verify_mock(candidate, t0)
        if self.config.backend == "ollama":
            return await self._verify_ollama(candidate, t0)
        return await self._verify_openai_compat(candidate, t0)

    async def verify_batch(self, candidates: Sequence[AlertCandidate]) -> list[VLMVerificationResult]:
        """Verify multiple alert candidates concurrently."""
        return list(await asyncio.gather(*(self.verify(c) for c in candidates)))

    async def _verify_mock(self, candidate: AlertCandidate, t0: float) -> VLMVerificationResult:
        await asyncio.sleep(0)
        if self._mock_responder is not None:
            confirmed, verified_conf, reason = self._mock_responder(candidate)
        else:
            confirmed = candidate.confidence >= 0.45
            verified_conf = min(0.92, round(candidate.confidence + (0.28 if confirmed else -0.15), 3))
            verified_conf = max(0.0, verified_conf)
            reason = (
                f"Mock VLM confirmed borderline {candidate.event_type}"
                if confirmed
                else f"Mock VLM rejected low-signal {candidate.event_type}"
            )
        return VLMVerificationResult(
            confirmed=bool(confirmed),
            decision="confirmed" if confirmed else "rejected",
            vlm_called=True,
            backend="mock",
            original_confidence=float(candidate.confidence),
            verified_confidence=float(verified_conf),
            reason=reason,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            raw_response=json.dumps({"confirmed": confirmed, "confidence": verified_conf, "reason": reason}),
        )

    async def _verify_ollama(self, candidate: AlertCandidate, t0: float) -> VLMVerificationResult:
        prompt = self._build_prompt(candidate)
        image_b64 = _encode_frame_jpeg_b64(candidate.frame)
        message: dict[str, Any] = {"role": "user", "content": prompt}
        if image_b64 is not None:
            message["images"] = [image_b64]

        url = f"{self.config.ollama_base_url.rstrip('/')}/api/chat"
        body = {"model": self.config.model, "messages": [message], "stream": False}
        return await self._post_vlm_request(
            url=url,
            headers={"Content-Type": "application/json"},
            body=body,
            candidate=candidate,
            t0=t0,
            extractor=lambda data: str(data.get("message", {}).get("content", "")),
        )

    async def _verify_openai_compat(self, candidate: AlertCandidate, t0: float) -> VLMVerificationResult:
        if not self.config.openai_base_url:
            raise ValueError("openai_base_url must be configured when VLM_BACKEND=openai_compat")

        prompt = self._build_prompt(candidate)
        image_b64 = _encode_frame_jpeg_b64(candidate.frame)
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        if image_b64 is not None:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                }
            )

        headers = {"Content-Type": "application/json"}
        if self.config.openai_api_key:
            headers["Authorization"] = f"Bearer {self.config.openai_api_key}"

        url = f"{self.config.openai_base_url.rstrip('/')}/chat/completions"
        body = {
            "model": self.config.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.0,
        }
        return await self._post_vlm_request(
            url=url,
            headers=headers,
            body=body,
            candidate=candidate,
            t0=t0,
            extractor=lambda data: str(data["choices"][0]["message"]["content"]),
        )

    async def _post_vlm_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        candidate: AlertCandidate,
        t0: float,
        extractor: Callable[[dict[str, Any]], str],
    ) -> VLMVerificationResult:
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self.config.timeout_s)
        try:
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            raw_text = extractor(data)
            confirmed, verified_conf, reason = _extract_json_verdict(raw_text, candidate.confidence)
            return VLMVerificationResult(
                confirmed=confirmed,
                decision="confirmed" if confirmed else "rejected",
                vlm_called=True,
                backend=self.config.backend,
                original_confidence=float(candidate.confidence),
                verified_confidence=verified_conf,
                reason=reason,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                raw_response=raw_text,
            )
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            return VLMVerificationResult(
                confirmed=self.config.fail_open,
                decision="uncertain",
                vlm_called=True,
                backend=self.config.backend,
                original_confidence=float(candidate.confidence),
                verified_confidence=float(candidate.confidence),
                reason=f"VLM request failed ({exc.__class__.__name__}): {exc}",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )
        finally:
            if owns_client:
                await client.aclose()
