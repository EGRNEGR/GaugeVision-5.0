"""Disk-only neural retrieval with persistent Qdrant and recoverable BM25.

Qdrant is authoritative. The JSON BM25 cache is disposable and rebuilt on restart
when absent, stale or corrupt. One process owns an embedded Qdrant directory.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, time as day_time
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, Self

import numpy as np
from pydantic import BaseModel, ConfigDict

try:
    from qdrant_client import QdrantClient, models
except ImportError:  # pragma: no cover - optional in lightweight Windows env
    QdrantClient = None  # type: ignore[assignment, misc]
    models = None  # type: ignore[assignment]

try:
    from rank_bm25 import BM25Okapi
except ImportError:  # pragma: no cover - fallback PureBM25Okapi used
    BM25Okapi = None  # type: ignore[assignment, misc]

from document_parser import DocumentChunk, ParsedChunk
from settings import RAGSettings, validate_transformer_directory

LOGGER = logging.getLogger(__name__)
_STOP_WORDS = frozenset(
    "и в во на к ко с со из за от до по при для а но или что как это the a an and or of to in on for with is are".split()
)


class RetrievalError(RuntimeError):
    """A local retrieval dependency, index or model failed."""


_CYRILLIC_RE = re.compile(r"[а-я]")


def tokenize(text: str) -> list[str]:
    """Unicode normalization, multilingual words/numbers, and lightweight RU stems."""
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    words = re.findall(r"[^\W_]+", normalized, re.UNICODE)
    result: list[str] = []
    for word in words:
        if word in _STOP_WORDS:
            continue
        result.append(word)
        if _CYRILLIC_RE.search(word):
            if len(word) >= 6:
                result.append(word[:5])
            elif len(word) == 5:
                result.append(word[:4])
    return result


class PureBM25Okapi:
    """Dependency-free Okapi BM25 with non-negative IDF for small corpora."""

    def __init__(self, corpus: Sequence[Sequence[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.corpus_size = len(corpus)
        self.doc_freqs: list[Counter[str]] = []
        self.doc_lens: list[int] = []
        df: Counter[str] = Counter()
        for doc in corpus:
            freq = Counter(doc)
            self.doc_freqs.append(freq)
            self.doc_lens.append(len(doc))
            for term in freq:
                df[term] += 1
        self.avgdl = sum(self.doc_lens) / self.corpus_size if self.corpus_size else 1.0
        self.idf = {
            term: math.log((self.corpus_size - count + 0.5) / (count + 0.5) + 1.0)
            for term, count in df.items()
        }

    def get_scores(self, query_terms: Sequence[str]) -> list[float]:
        scores = [0.0] * self.corpus_size
        if not self.corpus_size or not query_terms:
            return scores
        for i, freq in enumerate(self.doc_freqs):
            dl = self.doc_lens[i]
            denom_base = self.k1 * (1.0 - self.b + self.b * (dl / max(self.avgdl, 1e-9)))
            score = 0.0
            for term in query_terms:
                tf = freq.get(term, 0)
                if tf <= 0:
                    continue
                idf = self.idf.get(term, 0.0)
                score += idf * (tf * (self.k1 + 1.0)) / (tf + denom_base)
            scores[i] = score
        return scores


def text_with_context(chunk: DocumentChunk) -> str:
    """Enrich external chunks; do not duplicate a prefix already emitted by the parser."""
    prefix = f"Документ: {chunk.document_id}\nРаздел: {' > '.join(chunk.section_path)}\n"
    return chunk.text if chunk.text.startswith(prefix) else prefix + chunk.text


def heading_only(chunk: DocumentChunk) -> bool:
    """An exact title without body is navigation, not evidence for a factual claim."""
    if not chunk.section_path:
        return False
    body = re.sub(r"^Документ:[^\n]*\nРаздел:[^\n]*\n", "", chunk.text).strip()

    def normalize(value: str) -> str:
        value = re.sub(r"^[\d.]+\s+", "", value.strip())
        return " ".join(value.casefold().split())

    return bool(body) and normalize(body) == normalize(chunk.section_path[-1])


class Encoder(Protocol):
    dimension: int

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one finite vector per input."""
        ...


class Reranker(Protocol):
    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """Return one probability in [0, 1] per pair."""
        ...


def _char_ngrams(text: str, n_min: int = 3, n_max: int = 4) -> list[str]:
    cleaned = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")).strip()
    grams: list[str] = []
    for n in range(n_min, n_max + 1):
        if len(cleaned) >= n:
            grams.extend(cleaned[i : i + n] for i in range(len(cleaned) - n + 1))
    return grams


class TfidfCharNgramEncoder:
    """Offline RU/EN lexical+char-ngram vector encoder with L2 normalization (no weights)."""

    def __init__(self, dimension: int = 512) -> None:
        if dimension < 32:
            raise ValueError("dimension must be >= 32")
        self.dimension = dimension

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        result: list[list[float]] = []
        for text in texts:
            vec = np.zeros(self.dimension, dtype=np.float64)
            for word in tokenize(text):
                slot = (
                    int.from_bytes(hashlib.blake2b(f"w:{word}".encode(), digest_size=8).digest(), "big")
                    % self.dimension
                )
                vec[slot] += 1.5
            for gram in _char_ngrams(text):
                slot = (
                    int.from_bytes(hashlib.blake2b(f"g:{gram}".encode(), digest_size=8).digest(), "big")
                    % self.dimension
                )
                vec[slot] += 0.35
            norm = float(np.linalg.norm(vec))
            if norm > 0.0:
                vec /= norm
            result.append(vec.tolist())
        return result


HashingEncoder = TfidfCharNgramEncoder


class LexicalReranker:
    """Development/offline RU+EN reranker combining token coverage and char-ngram similarity."""

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        q_tokens = set(tokenize(query))
        q_grams = set(_char_ngrams(query, 3, 3))
        scores: list[float] = []
        for text in texts:
            t_tokens = set(tokenize(text))
            tok_cov = len(q_tokens.intersection(t_tokens)) / max(len(q_tokens), 1)
            t_grams = set(_char_ngrams(text, 3, 3))
            if q_grams and t_grams:
                gram_sim = len(q_grams.intersection(t_grams)) / math.sqrt(len(q_grams) * len(t_grams))
            else:
                gram_sim = 0.0
            combined = max(0.0, min(1.0, 0.65 * tok_cov + 0.35 * gram_sim))
            scores.append(combined)
        return scores


class SentenceTransformerEncoder:
    """BGE-M3 loaded from an absolute local directory with no remote code."""

    def __init__(self, settings: RAGSettings) -> None:
        settings.activate_offline_mode()
        validate_transformer_directory(settings.embedding_model_path)
        if not (settings.embedding_model_path / "modules.json").is_file():
            raise RetrievalError(
                "BGE-M3 requires its SentenceTransformer modules.json; implicit mean pooling is forbidden"
            )
        from sentence_transformers import SentenceTransformer
        from model_runtime import runtime

        device, dtype = runtime(settings)

        tokenizer_options = {
            "processor_kwargs"
            if "processor_kwargs" in inspect.signature(SentenceTransformer).parameters
            else "tokenizer_kwargs": {"local_files_only": True}
        }

        self._model = SentenceTransformer(
            str(settings.embedding_model_path),
            device=device,
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs={"local_files_only": True},
            **tokenizer_options,
        )
        if device.startswith("cuda"):
            self._model.to(dtype=dtype)
        dimension = self._model.get_sentence_embedding_dimension()
        if dimension is None or dimension <= 0:
            raise RetrievalError("Embedding model does not declare a positive dimension")
        self.dimension = int(dimension)
        self._batch_size = settings.embedding_batch_size

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        import torch

        with torch.inference_mode():
            vectors = self._model.encode(
                list(texts),
                batch_size=self._batch_size,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        return [[float(value) for value in vector] for vector in vectors]


class CrossEncoderReranker:
    """Single-logit bge-reranker with explicit sigmoid normalization."""

    def __init__(self, settings: RAGSettings) -> None:
        settings.activate_offline_mode()
        validate_transformer_directory(settings.reranker_model_path)
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        from model_runtime import runtime

        device, dtype = runtime(settings)

        self._tokenizer = AutoTokenizer.from_pretrained(
            str(settings.reranker_model_path), local_files_only=True, trust_remote_code=False
        )
        self._model, loading = AutoModelForSequenceClassification.from_pretrained(
            str(settings.reranker_model_path),
            local_files_only=True,
            trust_remote_code=False,
            output_loading_info=True,
        )
        if any(loading.get(name) for name in ("missing_keys", "mismatched_keys", "error_msgs")):
            raise RetrievalError(
                "Incomplete reranker checkpoint; randomly initialized parameters are forbidden"
            )
        if self._model.config.num_labels != 1:
            raise RetrievalError("Reranker must expose exactly one classification logit")
        self._model.to(device=device, dtype=dtype).eval()
        self._device = device
        self._max_length = min(settings.rerank_max_length, int(self._tokenizer.model_max_length))
        self._batch_size = settings.rerank_batch_size
        self._window_tokens = settings.rerank_window_tokens
        self.diagnostics: list[dict[str, int]] = []

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        import torch

        scores: list[float] = []
        self.diagnostics = []
        query_length = len(self._tokenizer.encode(query, add_special_tokens=False))
        pair_limit = min(self._max_length, query_length + self._window_tokens + 4)
        if pair_limit - query_length - 4 <= 64:
            raise RetrievalError("Query leaves insufficient reranker context")
        with torch.inference_mode():
            for offset in range(0, len(texts), self._batch_size):
                batch = [
                    re.sub(r"^Документ:[^\n]*\nРаздел:[^\n]*\n", "", text)
                    for text in texts[offset : offset + self._batch_size]
                ]
                encoded = self._tokenizer(
                    [query] * len(batch),
                    batch,
                    padding=True,
                    truncation="only_second",
                    max_length=pair_limit,
                    stride=64,
                    return_overflowing_tokens=True,
                    return_tensors="pt",
                )
                mapping = encoded.pop("overflow_to_sample_mapping").tolist()
                values: list[float] = []
                for start in range(0, len(mapping), self._batch_size):
                    inputs = {
                        key: value[start : start + self._batch_size].to(self._device)
                        for key, value in encoded.items()
                    }
                    logits = self._model(**inputs).logits.reshape(-1)
                    values.extend(float(v) for v in torch.sigmoid(logits.float()).cpu().tolist())
                for index, text in enumerate(batch):
                    windows = [
                        v for owner, v in zip(mapping, values, strict=True) if owner == index
                    ]
                    scores.append(max(windows))
                    self.diagnostics.append(
                        {
                            "pair_tokens": query_length
                            + 4
                            + len(self._tokenizer.encode(text, add_special_tokens=False)),
                            "windows": len(windows),
                            "window_limit": pair_limit,
                        }
                    )
        return scores


@dataclass(slots=True, frozen=True)
class SearchResult:
    """Legacy score is the RRF score; reranking probability is separate."""

    chunk: ParsedChunk
    score: float
    dense_score: float | None = None
    sparse_score: float | None = None
    rerank_score: float | None = None
    sources: tuple[str, ...] = ()
    final_score: float | None = None

    @property
    def rrf_score(self) -> float:
        return self.score


@dataclass(slots=True, frozen=True)
class RetrieverConfig:
    """Legacy constructor adapter; values are revalidated through RAGSettings."""

    dense_weight: float = 1.0
    sparse_weight: float = 1.0
    rrf_k: int = 60
    dense_candidates: int = 60
    sparse_candidates: int = 60
    rerank_candidates: int = 60
    top_k: int = 5
    rerank_threshold: float = 0.5


def coverage_weight(terms: Sequence[str], vocabulary: set[str], base: float) -> float:
    """BM25 RRF weight scaled by the share of query terms present in the index.

    BM25 can match only terms the index contains (for a Russian question over English
    documents: its Latin identifiers); unmatched words should not dilute the fusion.
    """
    return base * sum(term in vocabulary for term in terms) / len(terms) if terms else base


def reciprocal_rank_fusion(
    rankings: Mapping[str, Sequence[str]],
    *,
    weights: Mapping[str, float] | None = None,
    k: int = 60,
) -> dict[str, float]:
    """One-based weighted RRF; duplicate IDs are invalid, ties sort by chunk ID."""
    if k <= 0:
        raise ValueError("k must be positive")
    fused: dict[str, float] = {}
    for name in sorted(rankings):
        ranking = rankings[name]
        if len(set(ranking)) != len(ranking):
            raise ValueError(f"Duplicate IDs in {name} ranking")
        weight = (weights or {}).get(name, 1.0)
        if not math.isfinite(weight) or weight < 0:
            raise ValueError("RRF weights must be finite and nonnegative")
        if weight == 0:
            continue
        for rank, identifier in enumerate(ranking, 1):
            fused[identifier] = fused.get(identifier, 0.0) + weight / (k + rank)
    return dict(sorted(fused.items(), key=lambda item: (-item[1], item[0])))


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str
    document_id: str
    text: str
    source: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    element_ids: tuple[str, ...]
    token_count: int
    metadata: dict[str, Any]
    table_context: Any
    footnote_context: Any
    embedding_signature: str

    def chunk(self) -> DocumentChunk:
        return DocumentChunk(
            self.chunk_id,
            self.text,
            self.document_id,
            self.source,
            self.section_path,
            self.page_start,
            self.page_end,
            self.element_ids,
            self.token_count,
            {
                **self.metadata,
                "table_context": self.table_context,
                "footnote_context": self.footnote_context,
            },
        )


def document_complete(chunks: Sequence[ParsedChunk]) -> bool:
    """Legacy records are complete; managed documents require every manifest ordinal."""
    if not chunks:
        return False
    counts = [c.metadata.get("ingestion_chunk_count") for c in chunks]
    if all(n is None for n in counts):
        return True
    expected = counts[0]
    return (
        type(expected) is int
        and expected == len(chunks)
        and all(n == expected for n in counts)
        and {c.metadata.get("ingestion_ordinal") for c in chunks} == set(range(expected))
        and all(c.metadata.get("file_sha256") == c.document_id for c in chunks)
    )


def _timestamp(value: str, *, end: bool = False) -> datetime:
    dt = datetime.fromisoformat(value)
    if len(value) == 10 and end:
        dt = datetime.combine(dt.date(), day_time.max)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


class PayloadFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    shift_id: str | None = None
    contour: str | None = None
    zone_id: str | None = None
    date_from: str | None = None
    date_to: str | None = None

    def model_post_init(self, context: Any) -> None:
        start, end = self.bounds
        if start and end and start > end:
            raise ValueError("date_from must not exceed date_to")

    @property
    def bounds(self) -> tuple[datetime | None, datetime | None]:
        return (
            _timestamp(self.date_from) if self.date_from else None,
            _timestamp(self.date_to, end=True) if self.date_to else None,
        )

    def _conditions(self):
        for key in ("shift_id", "zone_id", "contour"):
            value = getattr(self, key)
            if value:
                yield [(key, value), ("payload." + key, value)]
        start, end = self.bounds
        if start or end:
            yield [("timestamp", (start, end)), ("payload.timestamp", (start, end))]

    def matches(self, metadata: Mapping[str, Any]) -> bool:
        payload = metadata.get("payload") or {}

        def match(key, expected):
            value = payload.get(key[8:]) if key.startswith("payload.") else metadata.get(key)
            if isinstance(expected, tuple):
                try:
                    dt = _timestamp(str(value))
                except ValueError:
                    return False
                start, end = expected
                return (not start or dt >= start) and (not end or dt <= end)
            return value == expected

        return all(any(match(*pair) for pair in options) for options in self._conditions())

    def qdrant_conditions(self) -> list[Any]:
        def condition(key, expected):
            field = "metadata." + key
            if isinstance(expected, tuple):
                start, end = expected
                return models.FieldCondition(key=field, range=models.DatetimeRange(gte=start, lte=end))
            return models.FieldCondition(key=field, match=models.MatchValue(value=expected))

        return [models.Filter(should=[condition(*pair) for pair in options])
                for options in self._conditions()]


class _LocalPoint:
    def __init__(self, payload: dict[str, Any], score: float) -> None:
        self.payload = payload
        self.score = score


class _LocalQueryResponse:
    def __init__(self, points: list[_LocalPoint]) -> None:
        self.points = points


class LocalVectorStore:
    """In-memory + JSON-persisted cosine vector store when qdrant-client is absent."""

    def __init__(self, storage_dir: Path, collection: str, dimension: int) -> None:
        self.storage_file = storage_dir / f"{collection}.store.json"
        self.collection = collection
        self.dimension = dimension
        self._records: dict[str, tuple[list[float], dict[str, Any]]] = {}
        if self.storage_file.is_file():
            try:
                raw = json.loads(self.storage_file.read_text(encoding="utf-8"))
                if raw.get("dimension") == dimension and isinstance(raw.get("points"), dict):
                    for pid, item in raw["points"].items():
                        self._records[pid] = (list(item["vector"]), dict(item["payload"]))
            except (OSError, ValueError, KeyError, TypeError):
                self._records.clear()

    def _persist(self) -> None:
        payload = {
            "dimension": self.dimension,
            "points": {
                pid: {"vector": vec, "payload": meta}
                for pid, (vec, meta) in self._records.items()
            },
        }
        tmp = self.storage_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        os.replace(tmp, self.storage_file)

    def scroll_all(self) -> list[dict[str, Any]]:
        return [meta for _, meta in self._records.values()]

    def upsert_points(self, points: Sequence[tuple[str, list[float], dict[str, Any]]]) -> None:
        for pid, vec, meta in points:
            self._records[pid] = (list(vec), dict(meta))
        self._persist()

    def delete_ids(self, point_ids: Sequence[str]) -> None:
        for pid in point_ids:
            self._records.pop(pid, None)
        self._persist()

    def query(
        self, query_vector: Sequence[float], limit: int, excluded_doc_ids: set[str],
        filters: PayloadFilters | None = None,
    ) -> list[_LocalPoint]:
        if not self._records:
            return []
        q = np.asarray(query_vector, dtype=np.float64)
        q_norm = float(np.linalg.norm(q))
        if q_norm > 0.0:
            q = q / q_norm
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for pid, (vec, meta) in self._records.items():
            if excluded_doc_ids and meta.get("document_id") in excluded_doc_ids:
                continue
            if filters and not filters.matches(meta["metadata"]):
                continue
            v = np.asarray(vec, dtype=np.float64)
            v_norm = float(np.linalg.norm(v))
            sim = float(np.dot(q, v) / v_norm) if v_norm > 0.0 else 0.0
            scored.append((sim, pid, meta))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [_LocalPoint(meta, sim) for sim, _, meta in scored[:limit]]

    def close(self) -> None:
        return None


class HybridRetriever:
    """Serialize model/index access; fail closed after ambiguous storage failures."""

    def __init__(
        self,
        encoder: Encoder | None = None,
        reranker: Reranker | None = None,
        *,
        settings: RAGSettings | None = None,
        config: RetrieverConfig | None = None,
        qdrant_path: str | Path | None = None,
        qdrant_collection: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._failed = False
        self._dense_candidate_ids: list[str] = []
        self._sparse_candidate_ids: list[str] = []
        self._client: QdrantClient | None = None
        try:
            current = settings or RAGSettings()
            values = current.model_dump()
            if config is not None:
                values.update(
                    dense_weight=config.dense_weight,
                    sparse_weight=config.sparse_weight,
                    rrf_k=config.rrf_k,
                    dense_candidates=config.dense_candidates,
                    sparse_candidates=config.sparse_candidates,
                    rerank_candidates=config.rerank_candidates,
                    rerank_top_k=config.top_k,
                    rerank_score_threshold=config.rerank_threshold,
                )
            if qdrant_path is not None:
                values["qdrant_path"] = Path(qdrant_path)
            if qdrant_collection is not None:
                values["qdrant_collection"] = qdrant_collection
            self.settings = RAGSettings.model_validate(values)
            self.settings.activate_offline_mode()
            if not self.settings.allow_fallback and (encoder is not None or reranker is not None):
                raise RetrievalError(
                    "Injected adapters are allowed only in explicit development fallback mode"
                )
            self.fallback_reasons: list[str] = []
            if encoder is None:
                if self.settings.allow_fallback and not self.settings.embedding_model_path.is_dir():
                    self.fallback_reasons.append("embedding: local model directory absent; using TfidfCharNgramEncoder")
                    encoder = TfidfCharNgramEncoder(self.settings.fallback_dimension)
                else:
                    try:
                        encoder = SentenceTransformerEncoder(self.settings)
                    except Exception as exc:
                        if not self.settings.allow_fallback:
                            raise
                        self.fallback_reasons.append(f"embedding: {type(exc).__name__}: {exc}")
                        encoder = TfidfCharNgramEncoder(self.settings.fallback_dimension)
            if reranker is None:
                if self.settings.allow_fallback and not self.settings.reranker_model_path.is_dir():
                    self.fallback_reasons.append("reranker: local model directory absent; using LexicalReranker")
                    reranker = LexicalReranker()
                else:
                    try:
                        reranker = CrossEncoderReranker(self.settings)
                    except Exception as exc:
                        if not self.settings.allow_fallback:
                            raise
                        self.fallback_reasons.append(f"reranker: {type(exc).__name__}: {exc}")
                        reranker = LexicalReranker()
            self.encoder, self.reranker = encoder, reranker
            if self.fallback_reasons:
                LOGGER.warning("Explicit development fallbacks: %s", self.fallback_reasons)
            self._signature = self._embedding_signature()
            self._collection = self.settings.qdrant_collection
            self.settings.qdrant_storage_path.mkdir(parents=True, exist_ok=True)
            self._cache = self.settings.qdrant_storage_path / f"{self._collection}.bm25.json"
            self._chunks: dict[str, DocumentChunk] = {}
            self._local_store: LocalVectorStore | None = None

            if QdrantClient is not None and models is not None:
                self._client = QdrantClient(path=str(self.settings.qdrant_storage_path))
                if not self._client.collection_exists(self._collection):
                    self._client.create_collection(
                        self._collection,
                        vectors_config=models.VectorParams(
                            size=self.encoder.dimension, distance=models.Distance.COSINE
                        ),
                    )
                vector_config = self._client.get_collection(self._collection).config.params.vectors
                if (
                    not isinstance(vector_config, models.VectorParams)
                    or vector_config.size != self.encoder.dimension
                    or vector_config.distance != models.Distance.COSINE
                ):
                    raise RetrievalError(
                        "Collection vector dimension/distance mismatch; reindex in a new collection"
                    )
                offset: Any = None
                while True:
                    points, offset = self._client.scroll(
                        self._collection,
                        limit=256,
                        offset=offset,
                        with_payload=True,
                        with_vectors=False,
                    )
                    for point in points:
                        payload = _Payload.model_validate(point.payload)
                        if payload.embedding_signature != self._signature:
                            raise RetrievalError(
                                "Embedding signature changed; use a new collection and reindex"
                            )
                        self._chunks[payload.chunk_id] = payload.chunk()
                    if offset is None:
                        break
            else:
                self._local_store = LocalVectorStore(
                    self.settings.qdrant_storage_path, self._collection, self.encoder.dimension
                )
                for raw_payload in self._local_store.scroll_all():
                    payload = _Payload.model_validate(raw_payload)
                    if payload.embedding_signature != self._signature:
                        raise RetrievalError(
                            "Embedding signature changed; use a new collection and reindex"
                        )
                    self._chunks[payload.chunk_id] = payload.chunk()
            self._bm25: Any = None
            self._restore_bm25()
        except Exception as exc:
            if self._client is not None:
                self._client.close()
            raise RetrievalError(f"Retriever initialization failed: {exc}") from exc

    def _embedding_signature(self) -> str:
        digest = hashlib.sha256(
            f"context-v1:{type(self.encoder).__module__}.{type(self.encoder).__qualname__}:{self.encoder.dimension}".encode()
        )
        if isinstance(self.encoder, SentenceTransformerEncoder):
            for path in sorted(self.settings.embedding_model_path.rglob("*")):
                if path.is_file() and path.suffix in {
                    ".json",
                    ".safetensors",
                    ".bin",
                    ".model",
                    ".txt",
                }:
                    digest.update(
                        path.relative_to(self.settings.embedding_model_path).as_posix().encode()
                    )
                    with path.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
        return digest.hexdigest()

    def _payload(self, chunk: DocumentChunk) -> dict[str, Any]:
        payload = _Payload(
            chunk_id=chunk.chunk_id,
            document_id=chunk.document_id,
            text=chunk.text,
            source=chunk.source,
            section_path=chunk.section_path,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            element_ids=chunk.element_ids,
            token_count=chunk.token_count,
            metadata=dict(chunk.metadata),
            table_context=chunk.metadata.get("table_context", ()),
            footnote_context=chunk.metadata.get("footnote_context", ()),
            embedding_signature=self._signature,
        )
        result: dict[str, Any] = json.loads(
            json.dumps(payload.model_dump(mode="json"), allow_nan=False)
        )
        return result

    def _restore_bm25(self) -> None:
        grouped: dict[str, list[ParsedChunk]] = {}
        for chunk in self._chunks.values():
            grouped.setdefault(chunk.document_id, []).append(chunk)
        self._pending_documents = {
            key for key, group in grouped.items() if not document_complete(group)
        }
        self._ordered_ids = sorted(
            key
            for key, chunk in self._chunks.items()
            if chunk.document_id not in self._pending_documents
        )
        corpus = [tokenize(text_with_context(self._chunks[key])) for key in self._ordered_ids]
        state = {"version": 1, "ids": self._ordered_ids, "tokens": corpus}
        # Exact comparison detects stale or manually corrupted cache contents.
        try:
            cached = json.loads(self._cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        bm25_cls = BM25Okapi if BM25Okapi is not None else PureBM25Okapi
        self._bm25 = bm25_cls(corpus) if corpus and any(corpus) else None
        self._token_sets = [set(tokens) for tokens in corpus]
        self._vocabulary: set[str] = set().union(*self._token_sets)
        if cached != state:
            self._write_cache(state)

    def _write_cache(self, state: dict[str, Any]) -> None:
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._cache.parent,
                prefix=self._cache.name,
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(state, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._cache)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _ready(self) -> Any:
        if self._closed or self._failed or (self._client is None and self._local_store is None):
            raise RetrievalError("Retriever is closed or failed; reopen to recover from storage")
        return self._client if self._client is not None else self._local_store

    def _vectors(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = self.encoder.encode(texts)
        if len(vectors) != len(texts) or any(
            len(v) != self.encoder.dimension or not all(math.isfinite(x) for x in v)
            for v in vectors
        ):
            raise RetrievalError(
                "Encoder returned invalid vector count, dimension or nonfinite values"
            )
        return vectors

    @property
    def size(self) -> int:
        with self._lock:
            self._ready()
            return len(self._chunks)

    def add(self, chunks: Sequence[ParsedChunk]) -> int:
        """Upsert by chunk ID; validate the whole batch before writing anything."""
        with self._lock:
            client = self._ready()
            if not chunks:
                return 0
            if len({chunk.chunk_id for chunk in chunks}) != len(chunks):
                raise ValueError("Duplicate chunk IDs in batch")
            payloads = [self._payload(chunk) for chunk in chunks]
            vectors = self._vectors([text_with_context(chunk) for chunk in chunks])
            try:
                if self._client is not None and models is not None:
                    points = [
                        models.PointStruct(
                            id=str(uuid.uuid5(uuid.NAMESPACE_URL, chunk.chunk_id)),
                            vector=vector,
                            payload=payload,
                        )
                        for chunk, vector, payload in zip(chunks, vectors, payloads, strict=True)
                    ]
                    client.upsert(self._collection, points=points, wait=True)
                elif self._local_store is not None:
                    self._local_store.upsert_points(
                        [
                            (str(uuid.uuid5(uuid.NAMESPACE_URL, chunk.chunk_id)), vector, payload)
                            for chunk, vector, payload in zip(chunks, vectors, payloads, strict=True)
                        ]
                    )
                self._chunks.update({chunk.chunk_id: chunk for chunk in chunks})
                self._restore_bm25()
            except Exception as exc:
                self._failed = True
                raise RetrievalError(
                    "Index mutation failed; restart to recover the BM25 cache"
                ) from exc
            return len(chunks)

    def get_chunk(self, chunk_id: str) -> ParsedChunk | None:
        """Read an indexed chunk without rerunning retrieval or changing its trace."""
        with self._lock:
            self._ready()
            return self._chunks.get(chunk_id)

    def document_chunks(self, document_id: str) -> tuple[ParsedChunk, ...]:
        """Read document records for content-hash deduplication and recovery."""
        with self._lock:
            self._ready()
            return tuple(c for c in self._chunks.values() if c.document_id == document_id)

    def add_incremental(self, chunks: Sequence[ParsedChunk], *, batch_size: int) -> int:
        """Bound embedding/upsert batches; rebuild BM25 once after the document.

        An interrupted write may leave a partial document in Qdrant. The ingestion
        manifest in each chunk detects this on retry; this instance fails closed.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        with self._lock:
            client = self._ready()
            if not chunks:
                return 0
            if len({c.chunk_id for c in chunks}) != len(chunks):
                raise ValueError("Duplicate chunk IDs in document")
            payloads = [self._payload(c) for c in chunks]
            try:
                for start in range(0, len(chunks), batch_size):
                    batch = chunks[start : start + batch_size]
                    vectors = self._vectors([text_with_context(c) for c in batch])
                    if self._client is not None and models is not None:
                        points = [
                            models.PointStruct(
                                id=str(uuid.uuid5(uuid.NAMESPACE_URL, c.chunk_id)),
                                vector=v,
                                payload=p,
                            )
                            for c, v, p in zip(
                                batch, vectors, payloads[start : start + batch_size], strict=True
                            )
                        ]
                        client.upsert(self._collection, points=points, wait=True)
                    elif self._local_store is not None:
                        self._local_store.upsert_points(
                            [
                                (str(uuid.uuid5(uuid.NAMESPACE_URL, c.chunk_id)), v, p)
                                for c, v, p in zip(
                                    batch, vectors, payloads[start : start + batch_size], strict=True
                                )
                            ]
                        )
                    self._chunks.update({c.chunk_id: c for c in batch})
                self._restore_bm25()
            except Exception as exc:
                self._failed = True
                raise RetrievalError(
                    "Incremental write failed; reopen and retry the file to recover"
                ) from exc
            return len(chunks)

    def delete_document(self, document_id: str) -> int:
        """Delete from both indexes; survive a restart between dense and cache writes."""
        with self._lock:
            client = self._ready()
            keys = [key for key, chunk in self._chunks.items() if chunk.document_id == document_id]
            if not keys:
                return 0
            try:
                point_ids = [str(uuid.uuid5(uuid.NAMESPACE_URL, key)) for key in keys]
                if self._client is not None and models is not None:
                    client.delete(
                        self._collection,
                        points_selector=models.PointIdsList(points=point_ids),
                        wait=True,
                    )
                elif self._local_store is not None:
                    self._local_store.delete_ids(point_ids)
                for key in keys:
                    del self._chunks[key]
                self._restore_bm25()
            except Exception as exc:
                self._failed = True
                raise RetrievalError(
                    "Delete failed; reopen the retriever before further queries"
                ) from exc
            return len(keys)

    def search(
        self, query: str, *, top_k: int | None = None,
        filters: PayloadFilters | Mapping[str, Any] | None = None,
    ) -> list[SearchResult]:
        """Return reranked candidates; dense-only matches need no lexical overlap."""
        if not query.strip():
            raise ValueError("query cannot be empty")
        limit = self.settings.rerank_top_k if top_k is None else top_k
        if limit < 1 or limit > 100:
            raise ValueError("top_k must be between 1 and 100")
        if filters is not None and not isinstance(filters, PayloadFilters):
            filters = PayloadFilters.model_validate(filters)
        effective_rerank_candidates = max(self.settings.rerank_candidates, limit)
        with self._lock:
            client = self._ready()
            self._hybrid_candidate_ids: list[str] = []
            self._dense_candidate_ids = []
            self._sparse_candidate_ids = []
            self._retrieval_diagnostics: list[dict[str, Any]] = []
            if not self._chunks:
                return []
            q_vec = self._vectors([query])[0]
            if self._client is not None and models is not None:
                hits = client.query_points(
                    self._collection,
                    query=q_vec,
                    limit=max(self.settings.dense_candidates, limit),
                    with_payload=True,
                    query_filter=models.Filter(
                        must=filters.qdrant_conditions() if filters else None,
                        must_not=[
                            models.FieldCondition(
                                key="document_id",
                                match=models.MatchAny(any=sorted(self._pending_documents)),
                            )
                        ] if self._pending_documents else None
                    )
                    if self._pending_documents or filters
                    else None,
                ).points
            elif self._local_store is not None:
                hits = self._local_store.query(
                    q_vec,
                    limit=max(self.settings.dense_candidates, limit),
                    excluded_doc_ids=self._pending_documents,
                    filters=filters,
                )
            else:
                hits = []
            dense = {str(hit.payload["chunk_id"]): float(hit.score) for hit in hits if hit.payload}
            dense = dict(sorted(dense.items(), key=lambda item: (-item[1], item[0])))
            terms = tokenize(query)
            scores = self._bm25.get_scores(terms) if self._bm25 is not None else []
            # Okapi IDF can be zero or negative in tiny corpora; overlap, not score > 0,
            # determines whether the sparse candidate actually matches.
            sparse = (
                {
                    key: float(score)
                    for key, score, tokens in zip(
                        self._ordered_ids, scores, self._token_sets, strict=True
                    )
                    if tokens.intersection(terms) and (not filters or filters.matches(self._chunks[key].metadata))
                }
                if len(scores)
                else {}
            )
            sparse = dict(
                sorted(sparse.items(), key=lambda item: (-item[1], item[0]))[
                    : self.settings.sparse_candidates
                ]
            )
            self._dense_candidate_ids = list(dense)
            self._sparse_candidate_ids = list(sparse)
            sparse_weight = (
                coverage_weight(terms, self._vocabulary, self.settings.sparse_weight)
                if self.settings.sparse_coverage_weighting
                else self.settings.sparse_weight
            )
            fused = reciprocal_rank_fusion(
                {"dense": list(dense), "sparse": list(sparse)},
                weights={"dense": self.settings.dense_weight, "sparse": sparse_weight},
                k=self.settings.rrf_k,
            )
            candidates = list(fused)[:effective_rerank_candidates]
            self._hybrid_candidate_ids = candidates.copy()
            if not candidates:
                return []
            rerank_started = time.perf_counter()
            reranked = self.reranker.score(
                query, [text_with_context(self._chunks[key]) for key in candidates]
            )
            self._last_rerank_ms = (time.perf_counter() - rerank_started) * 1000
            if len(reranked) != len(candidates) or any(
                not math.isfinite(s) or not 0 <= s <= 1 for s in reranked
            ):
                raise RetrievalError("Reranker must return one finite probability per candidate")
            substantive = {key: not heading_only(self._chunks[key]) for key in candidates}
            result = [
                SearchResult(
                    self._chunks[key],
                    fused[key],
                    dense.get(key),
                    sparse.get(key),
                    score,
                    tuple(
                        name
                        for name, mapping in (("dense", dense), ("sparse", sparse))
                        if key in mapping
                    ),
                    self.settings.rerank_rrf_alpha
                    * fused[key]
                    / ((self.settings.dense_weight + sparse_weight) / (self.settings.rrf_k + 1))
                    + (1 - self.settings.rerank_rrf_alpha) * score,
                )
                for key, score in zip(candidates, reranked, strict=True)
                if score >= self.settings.rerank_score_threshold and substantive[key]
            ]
            details = getattr(self.reranker, "diagnostics", [])
            self._retrieval_diagnostics = [
                {
                    "chunk_id": key,
                    "rrf_score": fused[key],
                    "rerank_score": score,
                    "eligible": score >= self.settings.rerank_score_threshold and substantive[key],
                    "heading_only": not substantive[key],
                    **(details[i] if i < len(details) else {}),
                }
                for i, (key, score) in enumerate(zip(candidates, reranked, strict=True))
            ]
            return sorted(
                result,
                key=lambda hit: (-float(hit.final_score or 0), -hit.score, hit.chunk.chunk_id),
            )[:limit]

    def search_timed(
        self, query: str, *, top_k: int | None = None, filters: PayloadFilters | None = None
    ) -> tuple[list[SearchResult], dict[str, float]]:
        """Return per-call timings while holding the index lock across measurement."""
        with self._lock:
            self._last_rerank_ms = 0.0
            started = time.perf_counter()
            results = self.search(query, top_k=top_k, filters=filters)
            elapsed = (time.perf_counter() - started) * 1000
            return results, {
                "search_ms": max(0.0, elapsed - self._last_rerank_ms),
                "rerank_ms": self._last_rerank_ms,
            }

    def search_trace(
        self, query: str, *, top_k: int | None = None, filters: PayloadFilters | None = None
    ) -> tuple[list[SearchResult], dict[str, float], list[str], list[dict[str, Any]]]:
        """Capture pre-rerank candidates from the same retrieval call atomically."""
        with self._lock:
            results, timing = self.search_timed(query, top_k=top_k, filters=filters)
            return (
                results,
                timing,
                self._hybrid_candidate_ids.copy(),
                self._retrieval_diagnostics.copy(),
            )

    def candidate_lists(self) -> dict[str, list[str]]:
        """Ranked single-signal candidates of the last search (for retrieval ablation)."""
        with self._lock:
            return {
                "dense": self._dense_candidate_ids.copy(),
                "sparse": self._sparse_candidate_ids.copy(),
            }

    def close(self) -> None:
        """Release the embedded storage lock; safe to call repeatedly."""
        with self._lock:
            if not self._closed:
                if self._client is not None:
                    self._client.close()
                if self._local_store is not None:
                    self._local_store.close()
            self._closed = True

    def __enter__(self) -> Self:
        self._ready()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
