"""Unified LLM backend layer for GaugeVision 5.0 doc_rag.

Supports three modes controlled by ``LLM_BACKEND`` / ``RAG_LLM_BACKEND``:
- ``mock``: deterministic, zero-GPU, zero-network backend grounded in retrieved chunks.
- ``openai_compat``: any OpenAI-compatible HTTP endpoint via ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY``.
- ``local``: local Ollama or vLLM endpoint without loading ``.gguf`` weights at startup.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from settings import RAGSettings

REFUSAL_TEXT = (
    "В предоставленной нормативно-технической документации отсутствуют сведения "
    "для ответа на поставленный вопрос."
)

_DOC_HEADER_RE = re.compile(r"^Документ:[^\n]*\nРаздел:[^\n]*\n")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


class LLMBackendError(RuntimeError):
    """Raised when the configured LLM backend fails or is misconfigured."""


class ChatReply(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    text: str
    finish_reason: str
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    ttft_ms: float | None = Field(default=None, ge=0)


class LLMChatBackend(Protocol):
    backend_name: str
    is_mock: bool

    def count_tokens(self, text: str) -> int: ...
    def complete(self, system_prompt: str, prompt: str) -> ChatReply: ...
    def close(self) -> None: ...


def _norm_tokens(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    tokens = re.findall(r"[^\W_]+", normalized, re.UNICODE)
    expanded: set[str] = set()
    for tok in tokens:
        expanded.add(tok)
        if len(tok) >= 5 and re.search(r"[а-я]", tok):
            expanded.add(tok[:5])
    return expanded


def _strip_doc_header(text: str) -> str:
    return _DOC_HEADER_RE.sub("", text).strip()


def _extract_sentences(text: str) -> list[str]:
    body = _strip_doc_header(text)
    if not body:
        return []
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(body) if p.strip()]
    # Filter out pure markdown headings without factual content
    sentences = [p for p in parts if not p.startswith("#") and len(p) >= 8]
    return sentences or parts


class MockLLMBackend:
    """Deterministic zero-GPU backend returning grounded verbatim sentences with [S#] citations."""

    backend_name = "mock"
    is_mock = True

    def __init__(self, settings: RAGSettings | None = None) -> None:
        self.settings = settings

    def count_tokens(self, text: str) -> int:
        return len(text.encode("utf-8"))

    def complete(self, system_prompt: str, prompt: str) -> ChatReply:
        del system_prompt
        try:
            payload = json.loads(prompt)
        except ValueError:
            payload = {}

        if not isinstance(payload, dict) or not isinstance(payload.get("sources"), dict):
            return ChatReply(
                text=REFUSAL_TEXT,
                finish_reason="stop",
                prompt_tokens=self.count_tokens(prompt),
                completion_tokens=self.count_tokens(REFUSAL_TEXT),
            )

        question = str(payload.get("question", "")).strip()
        sources: dict[str, Mapping[str, Any]] = payload["sources"]
        if not sources:
            return ChatReply(
                text=REFUSAL_TEXT,
                finish_reason="stop",
                prompt_tokens=self.count_tokens(prompt),
                completion_tokens=self.count_tokens(REFUSAL_TEXT),
            )

        q_tokens = _norm_tokens(question)

        def source_rank(item: tuple[int, str, Mapping[str, Any]]) -> tuple[int, int]:
            idx, _, src = item
            text = _strip_doc_header(str(src.get("text", "")))
            overlap = len(q_tokens.intersection(_norm_tokens(text)))
            # Prefer higher token overlap, break ties by retriever rank (earlier index)
            return (overlap, -idx)

        ordered = sorted(
            ((i, key, val) for i, (key, val) in enumerate(sources.items())),
            key=source_rank,
            reverse=True,
        )
        # Always include S1 if present and top up to 3 sources
        selected: list[tuple[str, Mapping[str, Any]]] = []
        seen_keys: set[str] = set()
        if "S1" in sources:
            selected.append(("S1", sources["S1"]))
            seen_keys.add("S1")
        for _, key, val in ordered:
            if key not in seen_keys:
                selected.append((key, val))
                seen_keys.add(key)
            if len(selected) >= 3:
                break

        lines: list[str] = []
        for key, src in selected:
            raw_text = str(src.get("text", ""))
            sentences = _extract_sentences(raw_text)
            if not sentences:
                continue
            scored_sents = sorted(
                ((len(q_tokens.intersection(_norm_tokens(s))), -i, s) for i, s in enumerate(sentences)),
                reverse=True,
            )
            chosen = [s for _, _, s in scored_sents[:2]]
            for sent in chosen:
                clean_sent = sent.rstrip()
                if clean_sent[-1:] not in ".!?":
                    clean_sent += "."
                lines.append(f"{clean_sent} [{key}]")

        answer = "\n".join(lines) if lines else REFUSAL_TEXT
        return ChatReply(
            text=answer,
            finish_reason="stop",
            prompt_tokens=self.count_tokens(prompt),
            completion_tokens=self.count_tokens(answer),
        )

    def summarize_sources(self, sources: Mapping[str, Mapping[str, Any]]) -> str:
        if not sources:
            return REFUSAL_TEXT
        lines: list[str] = []
        for key, src in sources.items():
            sentences = _extract_sentences(str(src.get("text", "")))
            if sentences:
                first = sentences[0].rstrip()
                if first[-1:] not in ".!?":
                    first += "."
                lines.append(f"- {first} [{key}]")
        return "\n".join(lines) if lines else REFUSAL_TEXT

    def generate_report(self, sources: Mapping[str, Mapping[str, Any]], instructions: str) -> str:
        if not sources:
            return REFUSAL_TEXT
        lines = [
            "# Отчёт по документам и инцидентам",
            f"Инструкции: {instructions.strip()}",
            "",
            "## Выявленные факты",
        ]
        for key, src in sources.items():
            sentences = _extract_sentences(str(src.get("text", "")))
            if sentences:
                summary_line = " ".join(sentences[:2])
                lines.append(f"- {summary_line} [{key}]")
        return "\n".join(lines)

    def close(self) -> None:
        return None


class _OpenAIHTTPBackend:
    """Shared lazy OpenAI-compatible HTTP chat/completions client."""

    def __init__(
        self,
        *,
        backend_name: str,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 120.0,
        temperature: float = 0.0,
        top_p: float = 0.9,
        max_tokens: int = 512,
        native_ollama: bool = False,
    ) -> None:
        self.backend_name = backend_name
        self.is_mock = False
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.native_ollama = native_ollama

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        self.client = httpx.Client(
            base_url=self.base_url + "/",
            headers=headers,
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        )

    def count_tokens(self, text: str) -> int:
        return len(text.encode("utf-8"))

    def complete(self, system_prompt: str, prompt: str) -> ChatReply:
        if self.native_ollama:
            response = self.client.post(
                "api/chat",
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    "stream": False,
                    "options": {
                        "temperature": self.temperature,
                        "top_p": self.top_p,
                        "num_predict": self.max_tokens,
                    },
                },
            )
            response.raise_for_status()
            data = response.json()
            text = str(data.get("message", {}).get("content", "")).strip()
            if not text:
                raise LLMBackendError("Ollama returned empty completion")
            return ChatReply(
                text=text,
                finish_reason="stop" if data.get("done", True) else "length",
                prompt_tokens=data.get("prompt_eval_count"),
                completion_tokens=data.get("eval_count"),
            )

        endpoint = "chat/completions"
        if not self.base_url.endswith("/v1") and not urlsplit(self.base_url).path.endswith("/v1"):
            endpoint = "v1/chat/completions"
        response = self.client.post(
            endpoint,
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                "temperature": self.temperature,
                "top_p": self.top_p,
                "max_tokens": self.max_tokens,
                "stream": False,
            },
        )
        response.raise_for_status()
        result = response.json()
        try:
            choice = result["choices"][0]
            text = choice["message"]["content"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Empty/non-text completion")
            usage = result.get("usage", {})
            return ChatReply(
                text=text.strip(),
                finish_reason=choice.get("finish_reason") or "stop",
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMBackendError(f"Invalid OpenAI-compatible completion: {exc}") from exc

    def close(self) -> None:
        self.client.close()


class OpenAICompatLLMBackend(_OpenAIHTTPBackend):
    """OpenAI-compatible API backend configured via OPENAI_BASE_URL / OPENAI_API_KEY."""

    def __init__(self, settings: RAGSettings) -> None:
        if not settings.llm_api_base or not settings.llm_api_model:
            raise LLMBackendError("openai_compat requires llm_api_base and llm_api_model")
        super().__init__(
            backend_name="openai_compat",
            base_url=settings.llm_api_base,
            model=settings.llm_api_model,
            api_key=settings.llm_api_key.get_secret_value() if settings.llm_api_key else None,
            timeout=settings.llm_api_timeout,
            temperature=settings.llm_temperature,
            top_p=settings.llm_top_p,
            max_tokens=settings.llm_max_tokens,
            native_ollama=False,
        )


class LocalLLMBackend(_OpenAIHTTPBackend):
    """Local Ollama/vLLM HTTP backend without loading .gguf weights on startup."""

    def __init__(self, settings: RAGSettings) -> None:
        if not settings.llm_api_base or not settings.llm_api_model:
            raise LLMBackendError("local backend requires llm_api_base and llm_api_model")
        provider = settings.llm_local_provider
        path = urlsplit(settings.llm_api_base).path.rstrip("/")
        native_ollama = provider == "ollama" and not path.endswith("/v1")
        super().__init__(
            backend_name=f"local:{provider}",
            base_url=settings.llm_api_base,
            model=settings.llm_api_model,
            api_key=settings.llm_api_key.get_secret_value() if settings.llm_api_key else None,
            timeout=settings.llm_api_timeout,
            temperature=settings.llm_temperature,
            top_p=settings.llm_top_p,
            max_tokens=settings.llm_max_tokens,
            native_ollama=native_ollama,
        )


def create_llm_backend(settings: RAGSettings) -> LLMChatBackend:
    """Factory creating the configured LLM backend without downloading heavy models."""
    if settings.llm_backend == "mock":
        return MockLLMBackend(settings)
    if settings.llm_backend == "openai_compat":
        return OpenAICompatLLMBackend(settings)
    if settings.llm_backend in {"local", "vllm"}:
        return LocalLLMBackend(settings)
    raise LLMBackendError(f"Unsupported LLM backend for unified layer: {settings.llm_backend}")
