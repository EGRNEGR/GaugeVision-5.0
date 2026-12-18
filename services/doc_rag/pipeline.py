"""Lazy, resource-owning local RAG orchestration with typed public responses."""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator

from document_parser import DocumentParser, ParsedDocument
from generator_verifier import (
    ClaimStatus,
    GeneratorVerifier,
    GenerationMetadata,
    LocalLLMGenerator,
    NLIFactVerifier,
    REFUSAL,
    VerifiedClaim,
    VerifiedGenerationResult,
)
from docx_generator import (
    DocxReportGenerator,
    DocxReportPayload,
    IncidentRow,
    TemplateType,
)
from hybrid_retriever import HybridRetriever, PayloadFilters
from llm_backend import MockLLMBackend, create_llm_backend
from map_reduce import check_anchors, mark_violations, run_map_reduce_summary
from summarization import SummarizationPipeline
from prompts import detect_language, load_prompt
from settings import RAGSettings


class PipelineError(RuntimeError):
    """A component failed; the exception is not converted to a factual refusal."""


def refusal_reason(verified: VerifiedGenerationResult) -> str | None:
    """Why a verified generation is withheld; None when it is published."""
    if not verified.refused:
        return None
    if verified.generation_metadata.finish_reason == "context_budget":
        return "context_budget_exceeded"
    if not verified.raw_text.strip():
        return "empty_generation"
    if verified.generation_metadata.finish_reason not in {"stop", "eos_token"}:
        return "generation_incomplete"
    if verified.raw_text.strip() == REFUSAL:
        return "llm_refusal"
    return "nli_verification_failed"


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class IndexingStats(_Result):
    processed_files: int = Field(ge=0)
    indexed_chunks: int = Field(ge=0)
    elapsed_ms: float = Field(ge=0)
    document_ids: list[str]


class IndexingError(PipelineError):
    """A batch failed after the completed documents in stats were committed."""

    def __init__(self, path: Path, stats: IndexingStats) -> None:
        super().__init__(
            f"Indexing failed for {path}; {stats.processed_files} files already committed"
        )
        self.stats = stats


class SourceCitation(_Result):
    source_id: str
    chunk_id: str
    document_id: str
    source: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    citation: str
    text: str
    score: float
    dense_score: float | None
    sparse_score: float | None
    rrf_score: float
    rerank_score: float | None
    final_score: float | None = None
    metadata: dict[str, Any]

    @field_validator("metadata")
    @classmethod
    def json_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Canonicalize nested tuples to their persisted JSON representation."""
        result: dict[str, Any] = json.loads(json.dumps(value, allow_nan=False))
        return result


ClaimVerification = VerifiedClaim


class RAGResponse(_Result):
    query: str
    answer: str
    sources: list[SourceCitation]
    faithfulness_score: float = Field(ge=0, le=1)
    claims: list[ClaimVerification]
    execution_stats: dict[str, float]
    refused: bool
    is_reliable: bool
    hybrid_candidate_ids: list[str] = Field(default_factory=list)
    reranked_candidate_ids: list[str] = Field(default_factory=list)
    dense_candidate_ids: list[str] = Field(default_factory=list)
    sparse_candidate_ids: list[str] = Field(default_factory=list)
    generation_metadata: GenerationMetadata | None = None
    raw_answer: str | None = None
    refusal_reason: str | None = None
    retrieval_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    verification_attempts: list[dict[str, Any]] = Field(default_factory=list)


QueryResponse = RAGResponse

_INJECTION = re.compile(
    r"(?:ignore|disregard)\s+(?:all\s+)?(?:previous|prior|system)\s+(?:instructions|prompts)|"
    r"(?:игнорируй|забудь|отмени)\s+(?:все\s+)?(?:предыдущие|системные|прежние)\s+инструкции|"
    r"<\|(?:im_start|im_end|system|assistant)\|>|\[INST\]|<<SYS>>",
    re.I,
)


class RAGPipeline:
    """Serialize workflows. Injected components transfer their lifecycle to this object.

    Initialization is lazy, including LLM/NLI: empty retrieval never loads them.
    Batch indexing commits per document, not transactionally across a whole batch.
    """

    def __init__(
        self,
        settings: RAGSettings | None = None,
        *,
        parser: DocumentParser | None = None,
        retriever: HybridRetriever | None = None,
        generator: LocalLLMGenerator | None = None,
        fact_verifier: NLIFactVerifier | None = None,
        verifier: GeneratorVerifier | None = None,
    ) -> None:
        try:
            configured = settings or RAGSettings()
            self.settings = RAGSettings.model_validate(configured.model_dump())
        except Exception as exc:
            raise PipelineError(f"Invalid pipeline settings: {exc}") from exc
        if verifier is not None and (generator is not None or fact_verifier is not None):
            raise ValueError("Specify either the legacy verifier facade or separate components")
        self._parser, self._retriever = parser, retriever
        self._generator, self._fact_verifier = generator, fact_verifier
        self._summary: SummarizationPipeline | None = None
        self._legacy_verifier = verifier
        self._lock = threading.RLock()
        self._closed = False
        self.documents: dict[str, ParsedDocument] = {}

    @classmethod
    def from_environment(cls) -> RAGPipeline:
        return cls(RAGSettings())

    def _ready(self) -> None:
        if self._closed:
            raise PipelineError("Pipeline is closed")

    @property
    def parser(self) -> DocumentParser:
        with self._lock:
            self._ready()
            if self._parser is None:
                self._parser = DocumentParser.from_settings(self.settings)
            return self._parser

    @property
    def retriever(self) -> HybridRetriever:
        with self._lock:
            self._ready()
            if self._retriever is None:
                self._retriever = HybridRetriever(settings=self.settings)
            return self._retriever

    def ingest_path(self, path: str | Path, *, backend: str = "auto") -> ParsedDocument:
        with self._lock:
            self._ready()
            resolved = self.settings.resolve_document(path)
            parsed = self.parser.parse(resolved, backend=backend)
            self.retriever.add(parsed.chunks)
            self.documents[parsed.document_id] = parsed
            return parsed

    def index_documents(self, paths: list[Path]) -> IndexingStats:
        """Validate all paths first; report committed work if later parsing fails."""
        with self._lock:
            self._ready()
            started = time.perf_counter()
            resolved = list(dict.fromkeys(self.settings.resolve_document(path) for path in paths))
            ids: list[str] = []
            chunks = 0
            for path in resolved:
                try:
                    parsed = self.ingest_path(path)
                except Exception as exc:
                    raise IndexingError(
                        path,
                        IndexingStats(
                            processed_files=len(ids),
                            indexed_chunks=chunks,
                            elapsed_ms=(time.perf_counter() - started) * 1000,
                            document_ids=ids,
                        ),
                    ) from exc
                ids.append(parsed.document_id)
                chunks += len(parsed.chunks)
            return IndexingStats(
                processed_files=len(ids),
                indexed_chunks=chunks,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                document_ids=ids,
            )

    def ingest_text(
        self, text: str, *, source: str = "memory", document_id: str | None = None
    ) -> ParsedDocument:
        with self._lock:
            self._ready()
            parsed = self.parser.parse_text(text, source=source, document_id=document_id)
            self.retriever.add(parsed.chunks)
            self.documents[parsed.document_id] = parsed
            return parsed

    def _question(self, question: str) -> str:
        normalized = unicodedata.normalize("NFKC", question).strip()
        if not normalized or len(normalized) > self.settings.max_question_chars:
            raise ValueError("Question is empty or exceeds max_question_chars")
        if any(unicodedata.category(c) in {"Cc", "Cf"} and c not in "\n\t\r" for c in normalized):
            raise ValueError("Question contains forbidden control characters")
        if _INJECTION.search(normalized):
            raise ValueError("Question contains an instruction-override pattern")
        return normalized

    def query(self, question: str, *, top_k: int | None = None, filters: PayloadFilters | None = None) -> RAGResponse:
        """Retrieve, generate and verify; scores describe raw claims before filtering."""
        question = self._question(question)
        with self._lock:
            self._ready()
            started = time.perf_counter()
            stats = {
                "search_ms": 0.0,
                "rerank_ms": 0.0,
                "generation_ms": 0.0,
                "nli_ms": 0.0,
                "model_init_ms": 0.0,
                "total_ms": 0.0,
            }
            init = time.perf_counter()
            retriever = self.retriever
            stats["model_init_ms"] += (time.perf_counter() - init) * 1000
            results, timing, hybrid_ids, diagnostics = retriever.search_trace(question, top_k=top_k, filters=filters)
            lists: dict[str, list[str]] = getattr(retriever, "candidate_lists", dict)()
            dense_ids, sparse_ids = lists.get("dense", []), lists.get("sparse", [])
            stats.update(timing)
            results = [
                hit
                for hit in results
                if hit.rerank_score is not None
                and hit.rerank_score >= self.settings.rerank_score_threshold
            ]
            if not results:
                stats["total_ms"] = (time.perf_counter() - started) * 1000
                return RAGResponse(
                    query=question,
                    answer=REFUSAL,
                    sources=[],
                    claims=[],
                    faithfulness_score=0,
                    execution_stats=stats,
                    refused=True,
                    is_reliable=False,
                    hybrid_candidate_ids=hybrid_ids,
                    refusal_reason="relevance_threshold_not_met",
                    retrieval_diagnostics=diagnostics,
                    dense_candidate_ids=dense_ids,
                    sparse_candidate_ids=sparse_ids,
                )
            attempts: list[dict[str, Any]] = []
            if self._legacy_verifier is not None:
                verified = self._legacy_verifier.answer(question, results)
            else:
                init = time.perf_counter()
                if self._generator is None:
                    self._generator = LocalLLMGenerator(self.settings)
                if self._fact_verifier is None:
                    try:
                        self._fact_verifier = NLIFactVerifier(
                            self.settings, evidence_encoder=retriever.encoder
                        )
                    except Exception:
                        self._generator.close()
                        self._generator = None
                        raise
                stats["model_init_ms"] += (time.perf_counter() - init) * 1000
                raw = self._generator.generate(question, results)
                verified = self._fact_verifier.verify(raw)
                attempts.append(verified.model_dump(mode="json"))
                for _ in range(self.settings.generation_repair_attempts):
                    if not verified.refused or not verified.claims:
                        break
                    raw = self._generator.generate(
                        question,
                        results,
                        revision={
                            "previous_answer": verified.raw_text,
                            "rejected_claims": [
                                {"text": claim.claim, "status": claim.status.value}
                                for claim in verified.claims
                                if claim.status != ClaimStatus.VERIFIED
                            ],
                        },
                    )
                    verified = self._fact_verifier.verify(raw)
                    attempts.append(verified.model_dump(mode="json"))
            stats.update(
                generation_ms=sum(a["generation_metadata"]["generation_ms"] for a in attempts)
                if attempts
                else verified.generation_ms,
                nli_ms=sum(a["verification_ms"] for a in attempts)
                if attempts
                else verified.verification_ms,
            )
            if verified.generation_metadata.ttft_ms is not None:
                stats["llm_ttft_ms"] = verified.generation_metadata.ttft_ms
            sources: list[SourceCitation] = []
            for index, hit in enumerate(results, 1):
                source_id = f"S{index}"
                context = verified.contexts.get(source_id)
                if context is None:
                    continue
                chunk = hit.chunk
                if context.chunk_id != chunk.chunk_id or context.text != chunk.text:
                    raise PipelineError("Generator context map does not match retrieved evidence")
                sources.append(
                    SourceCitation(
                        source_id=source_id,
                        chunk_id=chunk.chunk_id,
                        document_id=chunk.document_id,
                        source=chunk.source,
                        section_path=chunk.section_path,
                        page_start=chunk.page_start,
                        page_end=chunk.page_end,
                        citation=chunk.citation,
                        text=context.text,
                        score=hit.score,
                        rrf_score=hit.rrf_score,
                        dense_score=hit.dense_score,
                        sparse_score=hit.sparse_score,
                        rerank_score=hit.rerank_score,
                        final_score=hit.final_score,
                        metadata=dict(chunk.metadata),
                    )
                )
            supported = sum(claim.status == ClaimStatus.VERIFIED for claim in verified.claims)
            stats["total_ms"] = (time.perf_counter() - started) * 1000
            return RAGResponse(
                query=question,
                answer=verified.cleaned_text,
                sources=sources,
                claims=list(verified.claims),
                faithfulness_score=supported / len(verified.claims) if verified.claims else 0,
                execution_stats=stats,
                refused=verified.refused,
                is_reliable=verified.is_reliable,
                hybrid_candidate_ids=hybrid_ids,
                reranked_candidate_ids=[hit.chunk.chunk_id for hit in results],
                dense_candidate_ids=dense_ids,
                sparse_candidate_ids=sparse_ids,
                generation_metadata=verified.generation_metadata,
                raw_answer=verified.raw_text,
                retrieval_diagnostics=diagnostics,
                verification_attempts=attempts,
                refusal_reason=refusal_reason(verified),
            )

    def _collect_doc_sources(
        self,
        document_ids: list[str] | None = None,
        *,
        event_ids: list[str] | None = None,
        reports: list[str | dict[str, Any]] | None = None,
        filters: PayloadFilters | None = None,
        limit: int = 24,
    ) -> tuple[
        dict[str, dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        sources_map: dict[str, dict[str, Any]] = {}
        sources_out: list[dict[str, Any]] = []
        citations_out: list[dict[str, Any]] = []
        units_out: list[dict[str, Any]] = []
        idx = 1

        requested_ids: list[str] = list(document_ids or [])
        for eid in event_ids or []:
            clean_eid = eid.strip()
            if not clean_eid:
                continue
            requested_ids.append(clean_eid if clean_eid.startswith("incident:") else f"incident:{clean_eid}")

        for raw_id in dict.fromkeys(requested_ids):
            doc = self.documents.get(raw_id)
            if doc is None and not raw_id.startswith("incident:"):
                doc = self.documents.get(f"incident:{raw_id}")
            if doc is not None:
                chunks = doc.chunks
            else:
                chunks = self.retriever.document_chunks(raw_id)
                if not chunks and not raw_id.startswith("incident:"):
                    chunks = self.retriever.document_chunks(f"incident:{raw_id}")

            for chunk in chunks:
                if filters and not filters.matches(chunk.metadata):
                    continue
                if idx > limit:
                    break
                sid = f"S{idx}"
                idx += 1
                unit = {
                    "source_id": sid,
                    "chunk_id": chunk.chunk_id,
                    "document_id": chunk.document_id,
                    "source": chunk.source,
                    "text": chunk.text,
                    "citation": chunk.citation,
                    "incident_id": chunk.metadata.get("incident_id"),
                    "metadata": dict(chunk.metadata),
                }
                sources_map[sid] = {
                    "chunk_id": chunk.chunk_id,
                    "document_id": chunk.document_id,
                    "source": chunk.source,
                    "text": chunk.text,
                    "citation": chunk.citation,
                }
                src_entry = {
                    "source_id": sid,
                    "document_id": chunk.document_id,
                    "chunk_id": chunk.chunk_id,
                    "source": chunk.source,
                    "section_path": list(chunk.section_path),
                    "page_start": chunk.page_start,
                    "page_end": chunk.page_end,
                    "text": chunk.text,
                }
                sources_out.append(src_entry)
                citations_out.append(
                    {
                        **src_entry,
                        "incident_id": chunk.metadata.get("incident_id"),
                        "citation": chunk.citation,
                        "score": 1.0,
                    }
                )
                units_out.append(unit)

        inline_reports = list(reports or [])
        if len(inline_reports) > 10:
            raise ValueError("A maximum of 10 inline reports is allowed per request")

        for r_idx, rep in enumerate(inline_reports, 1):
            if idx > limit:
                break
            if isinstance(rep, dict):
                rep_text = str(rep.get("text") or rep.get("content") or "").strip()
                rep_id = str(rep.get("id") or rep.get("document_id") or f"shift-report-{r_idx}")
                rep_source = str(rep.get("source") or rep.get("title") or rep_id)
                rep_incident_id = rep.get("event_id") or rep.get("incident_id")
                rep_meta = dict(rep.get("metadata") or {})
            else:
                rep_text = str(rep).strip()
                rep_id = f"shift-report-{r_idx}"
                rep_source = f"reports/{rep_id}"
                rep_incident_id = None
                rep_meta = {}
            if not rep_text or (filters and not filters.matches(rep_meta)):
                continue
            sid = f"S{idx}"
            idx += 1
            chunk_id = f"{rep_id}#0"
            unit = {
                "source_id": sid,
                "chunk_id": chunk_id,
                "document_id": rep_id,
                "source": rep_source,
                "text": rep_text,
                "citation": f"{rep_source} [{sid}]",
                "incident_id": rep_incident_id,
                "metadata": rep_meta,
            }
            sources_map[sid] = {
                "chunk_id": chunk_id,
                "document_id": rep_id,
                "source": rep_source,
                "text": rep_text,
                "citation": unit["citation"],
            }
            src_entry = {
                "source_id": sid,
                "document_id": rep_id,
                "chunk_id": chunk_id,
                "source": rep_source,
                "section_path": ["Сменные отчёты", rep_source],
                "page_start": None,
                "page_end": None,
                "text": rep_text,
            }
            sources_out.append(src_entry)
            citations_out.append(
                {
                    **src_entry,
                    "incident_id": rep_incident_id,
                    "citation": unit["citation"],
                    "score": 1.0,
                }
            )
            units_out.append(unit)

        return sources_map, sources_out, citations_out, units_out

    def _active_backend(self) -> Any:
        if self._generator is None:
            self._generator = LocalLLMGenerator(self.settings)
        return getattr(self._generator, "_backend", None) or create_llm_backend(self.settings)

    def summarize(self, document_id: str, *, filters: PayloadFilters | None = None) -> dict[str, Any]:
        with self._lock:
            self._ready()
            if filters:
                chunks = self.retriever.document_chunks(document_id)
                if not all(filters.matches(chunk.metadata) for chunk in chunks):
                    raise ValueError("Document excluded by filters")
            if self._summary is None:
                self._summary = SummarizationPipeline.for_index(self.settings, self.retriever)
            result = self._summary.summarize(document_id).model_dump(mode="json")
            for source in result["sources"]:
                source["document_id"] = document_id
            result.update(check_anchors(result["summary"], result["sources"], self.settings.nli_anchor_guard))
            result["summary"] = mark_violations(result["summary"], result)
            return result

    def summarize_multi(
        self,
        document_ids: list[str] | None = None,
        *,
        reports: list[str | dict[str, Any]] | None = None,
        event_ids: list[str] | None = None,
        language: str = "auto",
        filters: PayloadFilters | None = None,
    ) -> dict[str, Any]:
        """Run 2-stage Map-Reduce summarization across 1..10 reports and/or indexed documents."""
        with self._lock:
            self._ready()
            sources_map, sources_out, citations_out, units = self._collect_doc_sources(
                document_ids,
                event_ids=event_ids,
                reports=reports,
                filters=filters,
            )
            if not sources_map:
                return {
                    "summary": REFUSAL,
                    "sections": {
                        "critical_incidents": [],
                        "recurring_zones": [],
                        "problematic_instruments": [],
                        "recommendations": [],
                    },
                    "map_results": [],
                    "report_count": 0,
                    "sources": [],
                    "citations": [],
                    "refused": True,
                }
            backend = self._active_backend()
            mr = run_map_reduce_summary(units, backend, language=language)
            summary_text = mr["summary"].strip() or REFUSAL
            guard = check_anchors(summary_text, units, self.settings.nli_anchor_guard)
            return {
                "summary": mark_violations(summary_text, guard),
                **guard,
                "sections": mr["sections"],
                "map_results": mr["map_results"],
                "report_count": mr["report_count"],
                "sources": sources_out,
                "citations": citations_out,
                "refused": summary_text == REFUSAL,
            }

    @staticmethod
    def _extract_incident_rows(units: list[dict[str, Any]]) -> list[IncidentRow]:
        rows: list[IncidentRow] = []
        for unit in units:
            meta = unit.get("metadata") or {}
            inc_id = unit.get("incident_id") or meta.get("incident_id")
            if meta.get("kind") == "incident" or inc_id:
                payload_dict = meta.get("payload") if isinstance(meta.get("payload"), dict) else {}
                zone_or_inst = str(
                    payload_dict.get("instrument_id")
                    or payload_dict.get("zone_id")
                    or meta.get("camera_id")
                    or "—"
                )
                rows.append(
                    IncidentRow(
                        event_id=str(inc_id or unit.get("document_id")),
                        timestamp=str(meta.get("timestamp") or "—"),
                        source=str(meta.get("source") or unit.get("source") or "—"),
                        camera_id=str(meta.get("camera_id") or "—"),
                        event_type=str(meta.get("event_type") or "INCIDENT"),
                        severity=str(meta.get("severity") or "warning"),
                        status=str(meta.get("status") or "new"),
                        confidence=meta.get("confidence"),
                        details=str(unit.get("text", "")).replace("\n", " ")[:240],
                        zone_or_instrument=zone_or_inst,
                        source_id=str(unit.get("source_id") or ""),
                    )
                )
        return rows

    def generate_report(
        self,
        document_ids: list[str] | None = None,
        instructions: str = "Сформировать технический отчёт по данным смены",
        *,
        event_ids: list[str] | None = None,
        reports: list[str | dict[str, Any]] | None = None,
        template_type: TemplateType | None = None,
        crop_path: str | None = None,
        metadata: dict[str, Any] | None = None,
        output_dir: Path | None = None,
        language: str = "auto",
        filters: PayloadFilters | None = None,
    ) -> dict[str, Any]:
        """Generate a markdown report and optionally populate a corporate .docx template."""
        with self._lock:
            self._ready()
            sources_map, sources_out, citations_out, units = self._collect_doc_sources(
                document_ids,
                event_ids=event_ids,
                reports=reports,
                filters=filters,
            )
            if not sources_map:
                return {"report_markdown": REFUSAL, "sources": [], "citations": [], "refused": True}

            backend = self._active_backend()
            lang = detect_language(instructions) if language == "auto" else language

            summary_sections: dict[str, list[str]] = {}
            if template_type == "period_summary_report":
                mr = run_map_reduce_summary(units, backend, language=lang)
                summary_sections = mr["sections"]
                report_text = f"# Сводный отчёт за период\n\n{mr['summary']}".strip()
            elif isinstance(backend, MockLLMBackend):
                report_text = backend.generate_report(sources_map, instructions)
            else:
                sys_prompt = (
                    load_prompt("safety_act", lang)
                    if template_type == "safety_incident_act"
                    else "Сформируй структурированный технический отчёт в Markdown строго по источникам со ссылками [S#]."
                )
                prompt = json.dumps(
                    {"instructions": instructions, "sources": sources_map},
                    ensure_ascii=False,
                )
                reply = backend.complete(sys_prompt, prompt)
                report_text = reply.text.strip() or REFUSAL

            guard = check_anchors(report_text, units, self.settings.nli_anchor_guard)
            report_text = mark_violations(report_text, guard)
            result: dict[str, Any] = {
                "report_markdown": report_text,
                **guard,
                "sources": sources_out,
                "citations": citations_out,
                "refused": report_text == REFUSAL,
            }

            if template_type is not None and report_text != REFUSAL:
                meta = dict(metadata or {})
                incident_rows = self._extract_incident_rows(units)
                effective_crop = crop_path
                if not effective_crop:
                    for unit in units:
                        c = (unit.get("metadata") or {}).get("crop_path")
                        if c:
                            effective_crop = str(c)
                            break

                crit_text = "\n".join(f"• {x}" for x in summary_sections.get("critical_incidents", []))
                zones_text = "\n".join(f"• {x}" for x in summary_sections.get("recurring_zones", []))
                inst_text = "\n".join(
                    f"• {x}" for x in summary_sections.get("problematic_instruments", [])
                )
                rec_text = "\n".join(f"• {x}" for x in summary_sections.get("recommendations", []))

                docx_payload = DocxReportPayload(
                    template_type=template_type,
                    document_number=str(meta.get("document_number") or ""),
                    facility=str(meta.get("facility") or "Производственный участок GaugeVision 5.0"),
                    shift_name=str(meta.get("shift_name") or "Текущая смена"),
                    supervisor_name=str(meta.get("supervisor_name") or "Дежурный начальник смены"),
                    period_label=str(meta.get("period_label") or "Отчётный период"),
                    report_count=len(units),
                    narrative_text=report_text,
                    recommendations_text=rec_text or instructions,
                    critical_incidents_text=crit_text,
                    recurring_zones_text=zones_text,
                    problematic_instruments_text=inst_text,
                    incidents=incident_rows,
                    sources=citations_out,
                    crop_path=effective_crop,
                    crop_caption=str(meta.get("crop_caption") or ""),
                )
                target_dir = output_dir or self.settings.reports_dir
                generator = DocxReportGenerator(document_root=self.settings.document_root)
                generated = generator.render(docx_payload, output_dir=target_dir)
                result.update(
                    {
                        "template_type": template_type,
                        "docx_path": str(generated.file_path),
                        "docx_filename": generated.filename,
                        "docx_size_bytes": generated.size_bytes,
                        "crop_embedded": generated.crop_embedded,
                        "_docx_bytes": generated.content_bytes,
                    }
                )

            return result

    def close(self) -> None:
        """Attempt every cleanup even when another component fails to close."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            errors = []
            for component in (
                self._summary,
                self._legacy_verifier,
                self._generator,
                self._fact_verifier,
                self._retriever,
            ):
                if component is not None:
                    try:
                        component.close()
                    except Exception as exc:
                        errors.append(str(exc))
            self.documents.clear()
            self._generator = None
            self._fact_verifier = None
            self._retriever = None
            self._legacy_verifier = None
            self._parser = None
            if errors:
                raise PipelineError("Cleanup failed: " + "; ".join(errors))

    def __enter__(self) -> Self:
        self._ready()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
