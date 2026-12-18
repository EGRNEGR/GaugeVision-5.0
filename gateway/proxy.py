from datetime import UTC, datetime
import logging
import re
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Body, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator
from starlette.background import BackgroundTask

from shared.schemas import (
    CameraId, EventId, NonEmptyString, RagCitation, RagGenerateReportResponse,
    RagQueryRequest, RagQueryResponse, RagSummarizeMultiResponse,
)

from .auth import Operator, Supervisor

router = APIRouter(tags=["services"])
pages = APIRouter()
logger = logging.getLogger(__name__)
InstrumentPath = Annotated[str, Path(min_length=1, max_length=200, pattern=r"^[\w-][\w.-]*$")]
REPORT_PATH = r"/api/v1/rag/reports/([\w-]+\.docx)"
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class Gauge(BaseModel):
    instrument_id: str
    camera_id: str
    name: str
    gauge_type: str
    unit: str | None
    enabled: bool
    calibration: dict[str, Any] | None
    thresholds: dict[str, Any] | None
    reading: dict[str, Any] | None


class GaugeHistoryEntry(BaseModel):
    timestamp: datetime
    value: float | None
    unit: str | None
    level: str | None
    calibration_rev: int | None


class GaugePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    enabled: bool | None = None
    unit: str | None = Field(default=None, min_length=1, max_length=24)
    gauge_type: str | None = Field(default=None, min_length=1, max_length=32)
    calibration: dict[str, Any] | None = None
    thresholds: dict[str, Any] | None = None


class CameraState(BaseModel):
    camera_id: CameraId
    online: bool


class SafetyCamera(CameraState):
    fps: float | None
    inference_ms: float | None


class WebRtcOffer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["offer"]
    sdp: str = Field(min_length=1)


class WebRtcAnswer(BaseModel):
    type: Literal["answer"]
    sdp: str = Field(min_length=1)


class PushToTalkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["lock", "unlock"]


class ShiftReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: NonEmptyString | None = None
    title: NonEmptyString | None = None
    text: NonEmptyString
    event_id: EventId | None = None


class ReportInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    document_ids: list[NonEmptyString] = Field(default_factory=list)
    event_ids: list[EventId] = Field(default_factory=list)
    reports: list[NonEmptyString | ShiftReport] = Field(default_factory=list, max_length=10)
    language: Literal["auto", "ru", "en"] = "auto"

    @model_validator(mode="after")
    def require_sources(self):
        if not (self.document_ids or self.event_ids or self.reports):
            raise ValueError("At least one document, report or event ID is required")
        return self


class GenerateReport(ReportInputs):
    instructions: NonEmptyString
    crop_path: NonEmptyString | None = None
    response_format: Literal["json", "docx"] = "json"
    template_type: Literal["shift_supervisor_report", "safety_incident_act", "period_summary_report"] = "shift_supervisor_report"

    @field_validator("crop_path")
    @classmethod
    def relative_crop(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = value.strip().replace("\\", "/")
        if ":" in path or "\0" in path or any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError("crop_path must be relative to CROP_ROOT")
        return path


class GeneratedReport(RagGenerateReportResponse):
    download_url: str | None = None


_objects = TypeAdapter(list[dict[str, Any]])
_safety_cameras = TypeAdapter(list[SafetyCamera])
_stream_map = TypeAdapter(dict[str, dict[str, Any]])


async def _upstream_response(
    request: Request, service: str, path: str, *, stream: bool = False, **kwargs: Any,
) -> httpx.Response:
    state = request.app.state
    url = getattr(state.settings, f"{service}_url").rstrip("/") + path
    headers = {}
    token = {
        "gauge_cv": state.settings.gauge_cv_token,
        "safety_cv": state.settings.safety_cv_token,
        "doc_rag": state.settings.doc_rag_token,
    }.get(service)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if service == "doc_rag":
        kwargs["timeout"] = httpx.Timeout(state.settings.doc_rag_timeout_s, connect=2.0)
    client: httpx.AsyncClient = state.http
    try:
        outbound = client.build_request(request.method, url, headers=headers, **kwargs)
        # Keep upstream cookies isolated even when services use the same host and different ports.
        outbound.headers.pop("Cookie", None)
        response = await client.send(outbound, stream=stream)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, f"{service} timed out") from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, f"{service} unavailable") from exc
    if response.is_error or response.is_redirect:
        try:
            if response.status_code not in {400, 401, 403, 404, 409, 422, 429}:
                raise HTTPException(503, f"{service} unavailable")
            detail = f"{service} rejected the request"
            try:
                await response.aread()
                error = response.json()
                if isinstance(error, dict) and isinstance(error.get("detail"), str):
                    detail = error["detail"]
            except (ValueError, httpx.RequestError):
                pass
            raise HTTPException(response.status_code, detail)
        finally:
            await response.aclose()
    return response


async def _upstream(request: Request, service: str, path: str, **kwargs: Any) -> Any:
    response = await _upstream_response(request, service, path, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(503, f"Invalid response from {service}") from exc


async def _stream(request: Request, service: str, path: str, media_type: str, **kwargs: Any) -> StreamingResponse:
    upstream = await _upstream_response(request, service, path, stream=True, **kwargs)
    if upstream.headers.get("content-type", "").split(";", 1)[0].lower() != media_type:
        await upstream.aclose()
        raise HTTPException(503, f"Invalid response from {service}")
    headers = {name: upstream.headers[name] for name in (
        "content-type", "content-disposition", "content-security-policy", "x-content-type-options",
        "x-crop-embedded",
    ) if name in upstream.headers}
    headers["Cache-Control"] = "no-store"

    async def _iter_upstream():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        except httpx.HTTPError as exc:
            logger.warning("Upstream stream error from %s: %s", service, exc)
        finally:
            await upstream.aclose()

    return StreamingResponse(_iter_upstream(), status_code=upstream.status_code, headers=headers,
                             background=BackgroundTask(upstream.aclose))


@pages.get("/reduced", include_in_schema=False)
async def reduced(request: Request, _: Operator) -> StreamingResponse:
    return await _stream(request, "gauge_cv", "/reduced", "text/html")


@router.get("/hard-cases")
async def hard_cases(request: Request, _: Supervisor,
                     limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> Any:
    return await _upstream(request, "gauge_cv", "/api/v1/hard-cases", params={"limit": limit})


@router.get("/hard-cases/export.zip", response_class=StreamingResponse)
async def export_hard_cases(request: Request, _: Operator) -> StreamingResponse:
    return await _stream(request, "gauge_cv", "/api/v1/hard-cases/export.zip", "application/zip")


@router.post("/gauge/calibration/auto")
@router.post("/gauge/calibration/ocr-suggest")
async def gauge_scale_preview(request: Request, _: Operator, body: dict[str, Any]) -> Any:
    return await _upstream(request, "gauge_cv", "/api/v1/calibration/ocr-suggest",
                           json=body, timeout=httpx.Timeout(8.0, connect=2.0))


@router.post("/gauge/alignment/test")
async def gauge_alignment_test(
    request: Request, _: Operator, body: dict[str, Any] | None = Body(default=None),
) -> Any:
    kwargs: dict[str, Any] = {"params": dict(request.query_params)}
    if body is not None:
        kwargs["json"] = body
    return await _upstream(request, "gauge_cv", "/api/v1/alignment/test", **kwargs)


def _gauge_entry(row: dict[str, Any]) -> Gauge:
    instrument_id = row.get("instrument_id") or row.get("id")
    return Gauge(
        instrument_id=instrument_id, camera_id=row.get("camera_id") or row.get("source_id") or instrument_id,
        name=row.get("name") or row.get("short_name"), gauge_type=row.get("gauge_type"), unit=row.get("unit"),
        enabled=row.get("enabled", True), calibration=row.get("calibration"),
        thresholds=row.get("thresholds"), reading=row.get("reading"),
    )


async def _gauges(request: Request) -> list[Gauge]:
    data = await _upstream(request, "gauge_cv", "/api/instruments")
    try:
        return [_gauge_entry(row) for row in _objects.validate_python(data)]
    except ValidationError as exc:
        raise HTTPException(503, "Invalid response from gauge_cv") from exc


@router.get("/gauges")
async def list_gauges(request: Request, _: Operator) -> list[Gauge]:
    return await _gauges(request)


@router.get("/gauges/{instrument_id}")
async def get_gauge(instrument_id: InstrumentPath, request: Request, _: Operator) -> Gauge:
    for gauge in await _gauges(request):
        if gauge.instrument_id == instrument_id:
            return gauge
    raise HTTPException(404, "Instrument not found")


@router.get("/gauges/{instrument_id}/history")
async def gauge_history(
    instrument_id: InstrumentPath, request: Request, _: Operator,
    limit: Annotated[int, Query(ge=1, le=5000)] = 120,
) -> list[GaugeHistoryEntry]:
    data = await _upstream(
        request, "gauge_cv", f"/api/instruments/{quote(instrument_id, safe='')}/history", params={"limit": limit}
    )
    try:
        return [
            GaugeHistoryEntry(
                timestamp=datetime.fromisoformat(row["timestamp_iso8601"]).astimezone(UTC),
                value=row.get("value"), unit=row.get("unit"), level=row.get("status_level"),
                calibration_rev=row.get("calibration_rev"),
            ) for row in _objects.validate_python(data)
        ]
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(503, "Invalid response from gauge_cv") from exc


@router.patch("/gauges/{instrument_id}")
async def update_gauge(instrument_id: InstrumentPath, patch: GaugePatch, request: Request, _: Supervisor) -> Gauge:
    data = await _upstream(
        request, "gauge_cv", f"/api/instruments/{quote(instrument_id, safe='')}", json=patch.model_dump(exclude_unset=True)
    )
    try:
        return _gauge_entry(data)
    except (AttributeError, ValidationError) as exc:
        raise HTTPException(503, "Invalid response from gauge_cv") from exc


@router.get("/safety/cameras")
async def safety_cameras(request: Request, _: Operator) -> list[SafetyCamera]:
    data = await _upstream(request, "safety_cv", "/api/v1/safety/cameras")
    try:
        return _safety_cameras.validate_python(data)
    except ValidationError as exc:
        raise HTTPException(503, "Invalid response from safety_cv") from exc


async def _rag(request: Request, action: str, body: BaseModel, response_type: type[BaseModel]) -> BaseModel:
    data = await _upstream(request, "doc_rag", f"/api/v1/rag/{action}", json=body.model_dump(mode="json"))
    try:
        # Project onto v1 fields. The upstream also returns raw drafts and debug metadata.
        projected = {key: data[key] for key in response_type.model_fields if key in data}
        projected["sources"] = [
            {key: source[key] for key in RagCitation.model_fields} for source in projected["sources"]
        ]
        if response_type is GeneratedReport and "download_url" in projected:
            url = projected["download_url"]
            if not isinstance(url, str) or re.fullmatch(REPORT_PATH, url, flags=re.ASCII) is None:
                raise ValueError("Invalid report download URL")
        return response_type.model_validate(projected)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(503, "Invalid response from doc_rag") from exc


@router.post("/rag/query", response_model=RagQueryResponse)
async def rag_query(body: RagQueryRequest, request: Request, _: Operator) -> BaseModel:
    return await _rag(request, "query", body, RagQueryResponse)


@router.post("/rag/summarize-multi", response_model=RagSummarizeMultiResponse)
async def rag_summarize(body: ReportInputs, request: Request, _: Operator) -> BaseModel:
    return await _rag(request, "summarize-multi", body, RagSummarizeMultiResponse)


@router.post("/rag/summarize")
async def rag_summarize_doc(body: dict[str, Any], request: Request, _: Operator) -> Any:
    return await _upstream(request, "doc_rag", "/summarize", json=body)


@router.post("/rag/generate-report", response_model=GeneratedReport, response_model_exclude_none=True)
async def rag_report(body: GenerateReport, request: Request, _: Supervisor) -> BaseModel | StreamingResponse:
    if body.response_format == "docx":
        return await _stream(request, "doc_rag", "/api/v1/rag/generate-report", DOCX_TYPE,
                             json=body.model_dump(mode="json"))
    return await _rag(request, "generate-report", body, GeneratedReport)


@router.get("/rag/reports/{filename}", response_class=StreamingResponse)
async def download_report(filename: str, request: Request, _: Supervisor) -> StreamingResponse:
    path = f"/api/v1/rag/reports/{filename}"
    if re.fullmatch(REPORT_PATH, path, flags=re.ASCII) is None or len(filename) > 200:
        raise HTTPException(404, "Report not found")
    return await _stream(request, "doc_rag", path, DOCX_TYPE)


@router.get("/webrtc/streams")
async def webrtc_streams(request: Request, _: Operator) -> list[CameraState]:
    data = await _upstream(request, "go2rtc", "/api/streams")
    try:
        return [
            CameraState(camera_id=camera, online=any(isinstance(p, dict) and bool(p.get("medias") or p.get("id"))
                                                     for p in (stream.get("producers") or [])))
            for camera, stream in _stream_map.validate_python(data).items()
        ]
    except (TypeError, ValidationError) as exc:
        raise HTTPException(503, "Invalid response from go2rtc") from exc


@router.post("/webrtc/{camera_id}/offer")
async def webrtc_offer(camera_id: CameraId, offer: WebRtcOffer, request: Request, _: Operator) -> WebRtcAnswer:
    data = await _upstream(request, "go2rtc", "/api/webrtc", params={"src": camera_id}, json=offer.model_dump())
    try:
        return WebRtcAnswer.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(503, "Invalid response from go2rtc") from exc


@router.post("/webrtc/{camera_id}/ptt")
async def push_to_talk(camera_id: CameraId, body: PushToTalkRequest, request: Request, session: Supervisor) -> dict:
    manager = request.app.state.ptt
    if body.action == "unlock":
        if not manager.release(camera_id, session.session_id):
            raise HTTPException(409, "PTT lock is absent or owned by another session")
        return {"camera_id": camera_id, "locked": False, "remaining_s": 0}
    result = manager.acquire(camera_id, session.session_id)
    if not result.granted:
        raise HTTPException(409, "Camera PTT is busy")
    return {"camera_id": camera_id, "locked": True, "remaining_s": result.remaining_s}
