"""Validated configuration for GaugeVision 5.0 doc_rag (mock, local, openai_compat)."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import struct
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

try:
    from pydantic_settings import BaseSettings as _PydanticBaseSettings
    from pydantic_settings import SettingsConfigDict

    _HAS_PYDANTIC_SETTINGS = True
except ImportError:  # pragma: no cover - fallback when pydantic-settings is absent
    _HAS_PYDANTIC_SETTINGS = False
    SettingsConfigDict = dict  # type: ignore[misc, assignment]

    class _PydanticBaseSettings(BaseModel):  # type: ignore[no-redef]
        """Lightweight BaseSettings fallback using os.environ and python-dotenv."""

        model_config = ConfigDict(
            extra="forbid",
            frozen=True,
            hide_input_in_errors=True,
            populate_by_name=True,
        )

        def __init__(self, **data: Any) -> None:
            env_values: dict[str, str] = {}
            env_file = Path(".env")
            if env_file.is_file():
                try:
                    from dotenv import dotenv_values

                    for key, val in dotenv_values(env_file).items():
                        if val is not None:
                            env_values[key] = val
                except Exception:
                    pass
            env_values.update(os.environ)

            merged = dict(data)
            for field_name, field_info in type(self).model_fields.items():
                if field_name in merged:
                    continue
                candidates: list[str] = []
                alias = field_info.validation_alias
                if isinstance(alias, AliasChoices):
                    for choice in alias.choices:
                        if isinstance(choice, str):
                            candidates.append(choice)
                elif isinstance(alias, str):
                    candidates.append(alias)
                candidates.append(f"RAG_{field_name.upper()}")
                candidates.append(field_name.upper())
                for env_key in candidates:
                    if env_key in env_values:
                        raw = env_values[env_key]
                        # Handle JSON-encoded complex types (e.g. api_tokens)
                        if field_name == "api_tokens" and raw.strip().startswith("["):
                            merged[field_name] = json.loads(raw)
                        else:
                            merged[field_name] = raw
                        break
            super().__init__(**merged)


def _nonempty_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Missing or empty local artifact: {path}")
    with path.open("rb") as stream:
        if stream.read(80).startswith(b"version https://git-lfs.github.com/spec/"):
            raise ValueError(f"Git LFS pointer instead of artifact: {path}")


def validate_transformer_directory(path: Path) -> None:
    """Check config, tokenizer and all declared weight shards without loading a model."""
    if not path.is_dir():
        raise ValueError(f"Local model directory does not exist: {path}")
    config = path / "config.json"
    _nonempty_file(config)
    if not isinstance(json.loads(config.read_text(encoding="utf-8")), dict):
        raise ValueError(f"Model config must be a JSON object: {config}")
    _nonempty_file(path / "tokenizer_config.json")
    tokenizers = [
        path / name
        for name in (
            "tokenizer.json",
            "sentencepiece.bpe.model",
            "spm.model",
            "tokenizer.model",
        )
    ]
    if not any(item.is_file() for item in tokenizers):
        raise ValueError(f"No local tokenizer artifact in {path}")
    for item in tokenizers:
        if item.exists():
            _nonempty_file(item)
    for name in ("model.safetensors.index.json", "pytorch_model.bin.index.json"):
        index = path / name
        if not index.exists():
            continue
        value = json.loads(index.read_text(encoding="utf-8"))
        mapping = value.get("weight_map") if isinstance(value, dict) else None
        if not isinstance(mapping, dict) or not mapping:
            raise ValueError(f"Invalid weight map: {index}")
        for shard in mapping.values():
            if not isinstance(shard, str):
                raise ValueError(f"Non-string shard in {index}")
            target = (path / shard).resolve()
            if not target.is_relative_to(path.resolve()):
                raise ValueError(f"Weight shard escapes model directory: {shard}")
            _nonempty_file(target)
        return
    for name in ("model.safetensors", "pytorch_model.bin"):
        weight = path / name
        if weight.exists():
            _nonempty_file(weight)
            return
    raise ValueError(f"No supported local weights in {path}")


class RAGSettings(_PydanticBaseSettings):
    """Load RAG_* and GaugeVision 5.0 LLM_* / OPENAI_* / INCIDENTS_* settings."""

    if _HAS_PYDANTIC_SETTINGS:
        model_config = SettingsConfigDict(
            env_prefix="RAG_",
            env_file=".env",
            env_file_encoding="utf-8",
            extra="forbid",
            frozen=True,
            hide_input_in_errors=True,
            populate_by_name=True,
        )

    mode: Literal["production", "development"] = Field(
        default="development",
        validation_alias=AliasChoices("RAG_MODE", "RAG_ENVIRONMENT", "environment", "mode"),
    )
    allow_fallback: bool = Field(
        default=True,
        validation_alias=AliasChoices("RAG_ALLOW_FALLBACK", "allow_fallback"),
    )
    embedding_model_path: Path = Path("models/bge-m3")
    reranker_model_path: Path = Path("models/bge-reranker-large")
    nli_model_path: Path = Path("models/mdeberta-v3-nli")
    llm_model_path: Path = Path("models/llm.gguf")
    llm_backend: Literal["mock", "openai_compat", "local", "llama_cpp", "vllm"] = Field(
        default="mock",
        validation_alias=AliasChoices("LLM_BACKEND", "RAG_LLM_BACKEND", "llm_backend"),
    )
    llm_local_provider: Literal["ollama", "vllm"] = Field(
        default="ollama",
        validation_alias=AliasChoices(
            "RAG_LLM_LOCAL_PROVIDER", "LLM_LOCAL_PROVIDER", "llm_local_provider"
        ),
    )
    max_question_chars: int = Field(default=4000, ge=1, le=32000)
    llm_api_base: str | None = Field(
        default=None,
        description="Base URL of OpenAI-compatible or local Ollama/vLLM API",
        validation_alias=AliasChoices(
            "OPENAI_BASE_URL", "RAG_LLM_API_BASE", "LLM_API_BASE", "llm_api_base"
        ),
    )
    llm_api_key: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices(
            "OPENAI_API_KEY", "RAG_LLM_API_KEY", "LLM_API_KEY", "llm_api_key"
        ),
    )
    llm_api_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OPENAI_MODEL", "LLM_MODEL", "RAG_LLM_API_MODEL", "LLM_API_MODEL", "llm_api_model"
        ),
    )
    llm_api_timeout: float = Field(default=120.0, gt=0, le=3600, allow_inf_nan=False)
    llm_api_stream: bool = False
    llm_tokenizer_mode: Literal["bytes", "llama_server"] = "bytes"
    generation_language: Literal["ru", "source"] = "ru"
    generation_repair_attempts: int = Field(default=0, ge=0, le=2)
    premise_guard: bool = True
    nli_evidence_focus: bool = False

    incidents_db_path: Path | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "INCIDENTS_DB_PATH", "RAG_INCIDENTS_DB_PATH", "incidents_db_path"
        ),
    )
    incidents_poll_interval_s: float = Field(
        default=5.0,
        ge=0.1,
        le=3600.0,
        validation_alias=AliasChoices(
            "RAG_INCIDENTS_POLL_INTERVAL_S", "INCIDENTS_POLL_INTERVAL_S", "incidents_poll_interval_s"
        ),
    )

    @field_validator("llm_api_base", mode="before")
    @classmethod
    def validate_api_url(cls, value: object) -> str | None:
        """Accept valid HTTP(S) URLs without credentials, query, or fragment."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, str):
            raise ValueError("LLM API URL must be a string")
        parsed = urlsplit(value.strip())
        host = parsed.hostname
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("LLM API URL requires HTTP(S), without credentials/query/fragment")
        authority = f"[{host}]" if ":" in host else host
        if parsed.port is not None:
            authority += f":{parsed.port}"
        return urlunsplit((parsed.scheme, authority, parsed.path.rstrip("/"), "", ""))

    @field_validator("llm_api_key", mode="before")
    @classmethod
    def blank_api_key_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("llm_api_model", mode="before")
    @classmethod
    def blank_model_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value.strip() if isinstance(value, str) else value

    llm_context_window: int = Field(default=8192, ge=512, le=131072)
    llm_seed: int = Field(default=42, ge=0)
    llm_gpu_layers: int = Field(default=-1, ge=-1)
    llm_cpu_retry: bool = True
    nli_max_length: int = Field(default=512, ge=32, le=8192)
    document_root: Path = Path("data/documents")
    generated_reports_dir: Path | None = None
    pdf_ocr_enabled: bool = False
    doc_rag_api_token: SecretStr = Field(default=SecretStr(""), validation_alias="DOC_RAG_API_TOKEN", repr=False)

    @property
    def reports_dir(self) -> Path:
        root = (self.generated_reports_dir or self.document_root.parent / "generated_reports").resolve()
        if root.is_relative_to(self.document_root):
            raise ValueError("RAG_GENERATED_REPORTS_DIR must be outside document_root")
        return root

    @property
    def requires_api_token(self) -> bool:
        return bool(self.doc_rag_api_token.get_secret_value() or self.api_tokens)

    qdrant_path: Path = Field(
        default=Path("data/qdrant"),
        validation_alias=AliasChoices(
            "RAG_QDRANT_PATH", "RAG_QDRANT_STORAGE_PATH", "qdrant_storage_path", "qdrant_path"
        ),
    )
    qdrant_collection: str = Field(default="rag_chunks", pattern=r"^[A-Za-z0-9_-]{1,80}$")
    embedding_batch_size: int = Field(default=16, ge=1, le=512)
    rerank_batch_size: int = Field(default=8, ge=1, le=256)
    rerank_max_length: int = Field(default=512, ge=32, le=8192)
    rerank_candidates: int = Field(default=60, ge=10, le=200)
    model_device: str = Field(default="auto", pattern=r"^(auto|cpu|cuda(?::\d+)?)$")
    model_precision: Literal["auto", "float16", "bfloat16", "float32"] = "auto"
    fallback_dimension: int = Field(default=512, ge=32)
    network_policy: Literal["local_only", "air_gap"] = "local_only"
    network_probe_timeout: float = Field(default=3.0, gt=0, le=30)
    minimum_free_ram_gb: float = Field(default=16.0, ge=0, allow_inf_nan=False)
    minimum_free_disk_gb: float = Field(default=10.0, ge=0, allow_inf_nan=False)

    @property
    def environment(self) -> Literal["production", "development"]:
        """Compatibility name for the deployment mode."""
        return self.mode

    @property
    def qdrant_storage_path(self) -> Path:
        """Compatibility name for embedded storage."""
        return self.qdrant_path

    api_tokens: tuple[SecretStr, ...] = Field(default=(), repr=False)
    max_upload_file_size_mb: int = Field(default=100, ge=1, le=100)
    max_document_pages: int = Field(default=500, ge=1, le=500)
    dense_candidates: int = Field(default=60, ge=30, le=100)
    sparse_candidates: int = Field(default=60, ge=30, le=100)
    rrf_k: int = Field(default=60, ge=1)
    dense_weight: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    sparse_weight: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    rerank_top_k: int = Field(default=8, ge=1, le=100)
    rerank_score_threshold: float = Field(default=0.05, ge=0, le=1)
    rerank_rrf_alpha: float = Field(default=0.2, ge=0, le=1)
    rerank_window_tokens: int = Field(default=384, ge=32, le=448)
    nli_entailment_threshold: float = Field(default=0.4, ge=0, le=1)
    nli_contradiction_threshold: float = Field(default=0.2, ge=0, le=1)
    nli_strong_entailment_threshold: float = Field(default=0.7, gt=0, le=1)
    nli_strong_entailment_enabled: bool = True
    claim_segmentation: Literal["v1", "v2"] = "v2"
    claim_citation_inheritance: bool = True
    nli_precision: Literal["auto", "float16", "bfloat16", "float32"] = "float16"
    nli_batch_size: int = Field(default=16, ge=1, le=256)
    nli_premise_cleanup: bool = True
    nli_window_scoring: bool = True
    nli_window_sentences: int = Field(default=2, ge=1, le=4)
    nli_window_entailment_threshold: float = Field(default=0.8, ge=0, le=1)
    nli_window_contradiction_threshold: float = Field(default=0.05, ge=0, le=1)
    nli_anchor_guard: bool = True
    nli_anchor_windows: bool = True
    nli_anchor_window_entailment_threshold: float = Field(default=0.4, ge=0, le=1)
    nli_anchor_window_contradiction_threshold: float = Field(default=0.2, ge=0, le=1)
    nli_code_span_min_chars: int = Field(default=12, ge=0, le=200)
    nli_aggregation: Literal["strict", "support_first"] = "support_first"
    nli_veto_contradiction_threshold: float = Field(default=0.9, ge=0, le=1)
    nli_premise_title: bool = True
    nli_co_verification: bool = True
    nli_co_verification_overlap: float = Field(default=0.5, ge=0, le=1)
    abstention_guard: bool = True
    sparse_coverage_weighting: bool = True
    chunk_target_tokens: int = Field(default=420, ge=300, le=600)
    chunk_max_tokens: int = Field(default=600, ge=300, le=600)
    chunk_overlap_tokens: int = Field(default=50, ge=0)
    ingestion_target_tokens: int = Field(default=650, ge=500, le=800)
    ingestion_max_tokens: int = Field(default=800, ge=500, le=800)
    ingestion_overlap_tokens: int = Field(default=75, ge=50, le=100)
    ingestion_batch_size: int = Field(default=2, ge=1, le=2)
    ingestion_max_chunks: int = Field(default=10000, ge=1, le=100000)
    summary_pool_size: int = Field(default=30, ge=10, le=100)
    summary_top_k: int = Field(default=12, ge=10, le=15)
    summary_mmr_lambda: float = Field(default=0.6, ge=0, le=1, allow_inf_nan=False)
    summary_contradiction_threshold: float = Field(default=0.3, ge=0, le=1)
    summary_similarity_threshold: float = Field(default=0.85, ge=0, le=1)
    summary_output_tokens: int = Field(default=768, ge=128, le=1024)
    summary_max_generation_calls: int = Field(default=16, ge=1, le=32)
    temperature: float = Field(
        default=0.0,
        ge=0,
        le=0.05,
        validation_alias=AliasChoices(
            "RAG_LLM_TEMPERATURE", "RAG_TEMPERATURE", "llm_temperature", "temperature"
        ),
    )
    top_p: float = Field(
        default=0.9,
        gt=0,
        le=1,
        validation_alias=AliasChoices("RAG_LLM_TOP_P", "RAG_TOP_P", "llm_top_p", "top_p"),
    )
    max_tokens: int = Field(
        default=1024,
        ge=1,
        le=1024,
        validation_alias=AliasChoices(
            "RAG_LLM_MAX_TOKENS", "RAG_MAX_TOKENS", "llm_max_tokens", "max_tokens"
        ),
    )

    @property
    def llm_temperature(self) -> float:
        return self.temperature

    @property
    def llm_top_p(self) -> float:
        return self.top_p

    @property
    def llm_max_tokens(self) -> int:
        return self.max_tokens

    @field_validator(
        "embedding_model_path",
        "reranker_model_path",
        "nli_model_path",
        "llm_model_path",
        "document_root",
        "qdrant_path",
    )
    @classmethod
    def absolute_path(cls, value: Path) -> Path:
        """Resolve symlinks and relative paths against the startup directory."""
        resolved = value.expanduser().resolve()
        if str(resolved).startswith(("\\\\", "//")):
            raise ValueError("Network paths are not allowed in a local deployment")
        return resolved

    @field_validator("incidents_db_path")
    @classmethod
    def resolve_incidents_db_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        resolved = value.expanduser().resolve()
        if str(resolved).startswith(("\\\\", "//")):
            raise ValueError("Network paths are not allowed for incidents_db_path")
        return resolved

    @model_validator(mode="after")
    def validate_deployment(self) -> Self:
        """Reject incomplete backend configuration and invalid thresholds."""
        if self.allow_fallback and self.mode != "development":
            raise ValueError("RAG_ALLOW_FALLBACK=true requires RAG_MODE=development")
        if self.summary_top_k > self.summary_pool_size:
            raise ValueError("summary_top_k must not exceed summary_pool_size")
        if self.llm_backend == "openai_compat":
            if self.llm_api_base is None or not self.llm_api_model:
                raise ValueError(
                    "llm_backend=openai_compat requires OPENAI_BASE_URL (RAG_LLM_API_BASE) and OPENAI_MODEL (RAG_LLM_API_MODEL)"
                )
        elif self.llm_backend in {"local", "vllm"}:
            if self.llm_api_base is None or not self.llm_api_model:
                raise ValueError(
                    f"llm_backend={self.llm_backend} requires RAG_LLM_API_BASE and RAG_LLM_API_MODEL"
                )
            host = urlsplit(self.llm_api_base).hostname or ""
            try:
                ip = ipaddress.ip_address(host)
                if not (ip.is_loopback or ip.is_private):
                    raise ValueError("Local LLM API must use a loopback or private address")
            except ValueError as exc:
                if "does not appear to be an IPv4 or IPv6 address" not in str(exc):
                    raise
                # Hostname: allow localhost / single-label docker service names
                if "." in host and not host.endswith(".local") and host != "host.docker.internal":
                    raise ValueError("Local LLM API must use a local hostname") from exc
        if not self.chunk_overlap_tokens < self.chunk_target_tokens <= self.chunk_max_tokens:
            raise ValueError("Require overlap < target <= maximum chunk tokens")
        if (
            not self.ingestion_overlap_tokens
            < self.ingestion_target_tokens
            <= self.ingestion_max_tokens
        ):
            raise ValueError("Require ingestion overlap < target <= maximum chunk tokens")
        if self.llm_max_tokens + 128 >= self.llm_context_window:
            raise ValueError("LLM context must exceed output budget plus 128 template tokens")
        if not (self.nli_entailment_threshold < self.nli_strong_entailment_threshold <= 1.0):
            raise ValueError("Require entailment threshold < strong entailment threshold <= 1")
        for path in (self.document_root, self.qdrant_path):
            if path.exists() and not path.is_dir():
                raise ValueError(f"Expected directory: {path}")
        values = [token.get_secret_value() for token in self.api_tokens]
        if len(set(values)) != len(values) or any(
            len(token) < 32 or token != token.strip() for token in values
        ):
            raise ValueError(
                "API tokens must be unique, at least 32 characters, without edge spaces"
            )
        if self.mode == "production" and not self.requires_api_token:
            raise ValueError("At least one API token is required in production")
        if not self.allow_fallback and self.llm_backend == "llama_cpp":
            for path in (self.embedding_model_path, self.reranker_model_path, self.nli_model_path):
                validate_transformer_directory(path)
            if self.llm_model_path.is_dir():
                validate_transformer_directory(self.llm_model_path)
            else:
                _nonempty_file(self.llm_model_path)
                with self.llm_model_path.open("rb") as stream:
                    header = stream.read(24)
                if len(header) != 24 or header[:4] != b"GGUF":
                    raise ValueError("LLM artifact is not a GGUF file")
                version, tensors, _ = struct.unpack("<IQQ", header[4:])
                if version not in {2, 3} or tensors == 0:
                    raise ValueError("Unsupported or empty GGUF model")
        return self

    def resolve_document(self, requested: str | Path, *, must_exist: bool = True) -> Path:
        """Resolve a document beneath the trusted root, including symlink targets."""
        path = (self.document_root / requested).resolve(strict=must_exist)
        if path == self.document_root or not path.is_relative_to(self.document_root):
            raise ValueError("Document path escapes document_root")
        if path.suffix.lower() not in {".pdf", ".docx", ".txt", ".md"}:
            raise ValueError("Unsupported document extension")
        if must_exist:
            if not path.is_file():
                raise ValueError("Document must be a regular file")
            if not 0 < path.stat().st_size <= self.max_upload_file_size_mb * 1024 * 1024:
                raise ValueError("Document is empty or exceeds the upload limit")
        return path

    def accepts_api_token(self, candidate: str) -> bool:
        """Compare every configured token without an early exit."""
        service_token = self.doc_rag_api_token.get_secret_value()
        accepted = bool(service_token) and secrets.compare_digest(candidate.encode(), service_token.encode())
        for token in self.api_tokens:
            accepted |= secrets.compare_digest(
                candidate.encode("utf-8"), token.get_secret_value().encode("utf-8")
            )
        return accepted

    @staticmethod
    def activate_offline_mode() -> None:
        """Call before importing model libraries; OS network isolation is separate."""
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"):
            os.environ[name] = "1"
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
