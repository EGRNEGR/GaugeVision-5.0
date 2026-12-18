"""FastAPI entrypoint for GaugeVision 5.0 doc_rag service."""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from zipfile import ZipFile

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from docx_generator import TemplateType
from incident_indexer import IncidentIndexer
from hybrid_retriever import PayloadFilters
from pipeline import PipelineError, RAGPipeline, RAGResponse

logging.basicConfig(level=logging.INFO)


class IngestRequest(BaseModel):
    path: str = Field(min_length=1, description="Path visible to the local service")
    backend: str = Field(default="auto", pattern="^(auto|text|pymupdf|unstructured|docling)$")


class TextIngestRequest(BaseModel):
    text: str = Field(min_length=1)
    source: str = Field(default="api")
    document_id: str | None = None


class FilteredRequest(BaseModel):
    filters: PayloadFilters | None = None

    @model_validator(mode="before")
    @classmethod
    def collect_filters(cls, data: Any) -> Any:
        if isinstance(data, dict):
            fields = {key: data[key] for key in PayloadFilters.model_fields if key in data}
            if fields:
                if data.get("filters") is not None:
                    raise ValueError("Specify filters either at top level or inside filters")
                return {**data, "filters": fields}
        return data


class SummarizeRequest(FilteredRequest):
    document_id: str = Field(min_length=1, max_length=256)


class QueryRequest(FilteredRequest):
    query: str = Field(min_length=1)
    top_k: int = Field(default=8, ge=1, le=100)


class SummarizeMultiRequest(FilteredRequest):
    document_ids: list[str] = Field(default_factory=list)
    reports: list[str | dict[str, Any]] = Field(default_factory=list)
    event_ids: list[str] = Field(default_factory=list)
    language: str = Field(default="auto", pattern="^(ru|en|auto)$")

    @model_validator(mode="after")
    def _validate_inputs(self) -> SummarizeMultiRequest:
        if len(self.document_ids) + len(self.event_ids) + len(self.reports) > 10:
            raise ValueError("Multi-summary accepts at most 10 documents in total")
        if not self.document_ids and not self.reports and not self.event_ids:
            raise ValueError("At least one of document_ids, reports, or event_ids is required")
        return self


class GenerateReportRequest(FilteredRequest):
    document_ids: list[str] = Field(default_factory=list)
    event_ids: list[str] = Field(default_factory=list)
    reports: list[str | dict[str, Any]] = Field(default_factory=list)
    instructions: str = Field(
        default="Сформировать технический отчёт по данным смены",
        min_length=1,
    )
    template_type: TemplateType | None = None
    crop_path: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    language: str = Field(default="auto", pattern="^(ru|en|auto)$")
    response_format: str | None = Field(default=None, pattern="^(json|docx)$")

    @model_validator(mode="after")
    def _validate_inputs(self) -> GenerateReportRequest:
        if len(self.reports) > 10:
            raise ValueError("reports must contain at most 10 items")
        if not self.document_ids and not self.event_ids and not self.reports:
            raise ValueError("At least one of document_ids, event_ids, or reports is required")
        return self


def _build_citations(response: RAGResponse) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for src in response.sources:
        citations.append(
            {
                "source_id": src.source_id,
                "document_id": src.document_id,
                "chunk_id": src.chunk_id,
                "source": src.source,
                "incident_id": src.metadata.get("incident_id"),
                "citation": src.citation,
                "section_path": list(src.section_path),
                "page_start": src.page_start,
                "page_end": src.page_end,
                "text": src.text,
                "score": src.final_score if src.final_score is not None else src.score,
            }
        )
    return citations


def create_app(
    pipeline: RAGPipeline | None = None,
    *,
    incident_indexer: IncidentIndexer | None = None,
) -> FastAPI:
    """Create the doc_rag FastAPI app with GaugeVision 5.0 contracts."""
    rag = pipeline or RAGPipeline.from_environment()
    indexer = incident_indexer
    if indexer is None and rag.settings.incidents_db_path is not None:
        indexer = IncidentIndexer(rag.settings.incidents_db_path, rag, create_if_missing=True)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        poll_task: asyncio.Task[None] | None = None
        if indexer is not None:
            await indexer.async_sync_once()
            poll_task = asyncio.create_task(
                indexer.run_forever(rag.settings.incidents_poll_interval_s, stop_event)
            )
        try:
            yield
        finally:
            stop_event.set()
            if poll_task is not None:
                poll_task.cancel()
                try:
                    await poll_task
                except asyncio.CancelledError:
                    pass
            if pipeline is None:
                rag.close()

    service = FastAPI(
        title="GaugeVision 5.0 doc_rag",
        version="1.0.0",
        lifespan=lifespan,
    )

    @service.middleware("http")
    async def authorize(request: Request, call_next: Any) -> Response:
        if request.url.path != "/health" and rag.settings.requires_api_token:
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not token or not rag.settings.accepts_api_token(token):
                return JSONResponse({"detail": "Invalid API token"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    def health() -> Any:
        try:
            chunks = rag.retriever.size
            docs = len(rag.documents)
        except PipelineError:
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {
            "status": "ok",
            "llm_backend": rag.settings.llm_backend,
            "documents": docs,
            "chunks": chunks,
            "incidents_indexed": indexer.indexed_count if indexer is not None else 0,
        }

    def ingest(request: IngestRequest) -> dict[str, Any]:
        try:
            document = rag.ingest_path(request.path, backend=request.backend)
        except (ValueError, OSError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "document_id": document.document_id,
            "source": document.source,
            "elements": len(document.elements),
            "chunks": len(document.chunks),
        }

    def ingest_text(request: TextIngestRequest) -> dict[str, Any]:
        document = rag.ingest_text(
            request.text, source=request.source, document_id=request.document_id
        )
        return {
            "document_id": document.document_id,
            "elements": len(document.elements),
            "chunks": len(document.chunks),
        }

    def query(request: QueryRequest) -> dict[str, Any]:
        if indexer is not None:
            indexer.sync_once()
        try:
            response = rag.query(request.query, top_k=request.top_k, filters=request.filters)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        payload = response.model_dump(mode="json")
        payload["citations"] = _build_citations(response)
        return payload

    def summarize(request: SummarizeRequest) -> dict[str, Any]:
        if indexer is not None:
            indexer.sync_once()
        try:
            return rag.summarize(request.document_id, filters=request.filters)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def summarize_multi(request: SummarizeMultiRequest) -> dict[str, Any]:
        if indexer is not None:
            indexer.sync_once()
        try:
            result = rag.summarize_multi(
                request.document_ids,
                reports=request.reports,
                event_ids=request.event_ids,
                language=request.language,
                filters=request.filters,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not result["sources"]:
            raise HTTPException(status_code=404, detail="No matching documents found")
        if len({src["document_id"] for src in result["sources"]}) < 3:
            result["warnings"] = ["Для сводки рекомендуется выбрать 3–10 документов."]
        return result

    def generate_report(request: GenerateReportRequest) -> Any:
        if indexer is not None:
            indexer.sync_once()
        effective_template: TemplateType | None = request.template_type
        if request.response_format == "docx" and effective_template is None:
            effective_template = "shift_supervisor_report"
        try:
            result = rag.generate_report(
                request.document_ids,
                request.instructions,
                event_ids=request.event_ids,
                reports=request.reports,
                template_type=effective_template,
                crop_path=request.crop_path,
                metadata=request.metadata,
                language=request.language,
                filters=request.filters,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not result["sources"]:
            raise HTTPException(status_code=404, detail="No matching documents found")
        docx_bytes = result.pop("_docx_bytes", None)
        if request.response_format == "docx":
            if not isinstance(docx_bytes, (bytes, bytearray)):
                raise HTTPException(status_code=422, detail="DOCX generation failed or refused")
            filename = str(result.get("docx_filename") or "report.docx")
            return Response(
                content=bytes(docx_bytes),
                media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "X-Crop-Embedded": str(bool(result.get("crop_embedded"))).lower(),
                },
            )
        if "docx_filename" in result:
            result["download_url"] = f"/api/v1/rag/reports/{result['docx_filename']}"
        return result

    def download_report(filename: str) -> FileResponse:
        if (
            not filename
            or "/" in filename
            or "\\" in filename
            or ".." in filename
            or not filename.endswith(".docx")
        ):
            raise HTTPException(status_code=404, detail="Report not found")
        reports_dir = rag.settings.reports_dir
        target = (reports_dir / filename).resolve()
        if not target.is_relative_to(reports_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="Report not found")
        with ZipFile(target) as report:
            embedded = any(name.startswith("word/media/image") for name in report.namelist())
        return FileResponse(
            path=str(target),
            headers={"X-Crop-Embedded": str(embedded).lower()},
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=target.name,
        )

    def sync_incidents() -> dict[str, int]:
        if indexer is None:
            raise HTTPException(status_code=422, detail="INCIDENTS_DB_PATH is not configured")
        return indexer.sync_once()

    service.add_api_route("/health", health, methods=["GET"])
    service.add_api_route("/ingest", ingest, methods=["POST"])
    service.add_api_route("/ingest/text", ingest_text, methods=["POST"])
    service.add_api_route("/query", query, methods=["POST"])
    service.add_api_route("/api/v1/rag/query", query, methods=["POST"])
    service.add_api_route("/summarize", summarize, methods=["POST"])
    service.add_api_route("/api/v1/rag/summarize", summarize, methods=["POST"])
    service.add_api_route("/summarize/multi", summarize_multi, methods=["POST"])
    service.add_api_route("/reports/generate", generate_report, methods=["POST"])
    service.add_api_route("/api/v1/rag/summarize-multi", summarize_multi, methods=["POST"])
    service.add_api_route("/api/v1/rag/generate-report", generate_report, methods=["POST"])
    service.add_api_route("/api/v1/rag/reports/{filename}", download_report, methods=["GET"])
    service.add_api_route("/api/v1/rag/sync-incidents", sync_incidents, methods=["POST"])
    return service


app = create_app()
