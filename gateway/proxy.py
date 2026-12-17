from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from shared.schemas import (
    CameraId, RagCitation, RagGenerateReportRequest, RagGenerateReportResponse,
    RagQueryRequest, RagQueryResponse, RagSummarizeMultiRequest, RagSummarizeMultiResponse,
)

from .auth import Operator, Supervisor

router = APIRouter(tags=["services"])
InstrumentPath = Annotated[str, Path(min_length=1, max_length=200, pattern=r"^[\w-][\w.-]*$")]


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


_objects = TypeAdapter(list[dict[str, Any]])
_safety_cameras = TypeAdapter(list[SafetyCamera])
_stream_map = TypeAdapter(dict[str, dict[str, Any]])


async def _upstream(request: Request, service: str, path: str, **kwargs: Any) -> Any:
    state = request.app.state
    url = getattr(state.settings, f"{service}_url").rstrip("/") + path
    headers = {}
    if service == "gauge_cv" and state.settings.gauge_cv_token:
        headers["Authorization"] = f"Bearer {state.settings.gauge_cv_token}"
    if service == "doc_rag":
        kwargs["timeout"] = httpx.Timeout(state.settings.doc_rag_timeout_s, connect=2.0)
    client: httpx.AsyncClient = state.http
    try:
        outbound = client.build_request(request.method, url, headers=headers, **kwargs)
        # Keep upstream cookies isolated even when services use the same host and different ports.
        outbound.headers.pop("Cookie", None)
        response = await client.send(outbound)
    except httpx.RequestError as exc:
        raise HTTPException(503, f"{service} unavailable") from exc
    if response.is_error or response.is_redirect:
        if response.status_code not in {400, 401, 403, 404, 409, 422, 429}:
            raise HTTPException(503, f"{service} unavailable")
        detail = f"{service} rejected the request"
        try:
            error = response.json()
            if isinstance(error, dict) and isinstance(error.get("detail"), str):
                detail = error["detail"]
        except ValueError:
            pass
        raise HTTPException(response.status_code, detail)
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(503, f"Invalid response from {service}") from exc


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
        projected = {key: data[key] for key in response_type.model_fields}
        projected["sources"] = [
            {key: source[key] for key in RagCitation.model_fields} for source in projected["sources"]
        ]
        return response_type.model_validate(projected)
    except (KeyError, TypeError, ValidationError) as exc:
        raise HTTPException(503, "Invalid response from doc_rag") from exc


@router.post("/rag/query", response_model=RagQueryResponse)
async def rag_query(body: RagQueryRequest, request: Request, _: Operator) -> BaseModel:
    return await _rag(request, "query", body, RagQueryResponse)


@router.post("/rag/summarize-multi", response_model=RagSummarizeMultiResponse)
async def rag_summarize(body: RagSummarizeMultiRequest, request: Request, _: Operator) -> BaseModel:
    return await _rag(request, "summarize-multi", body, RagSummarizeMultiResponse)


@router.post("/rag/generate-report", response_model=RagGenerateReportResponse)
async def rag_report(body: RagGenerateReportRequest, request: Request, _: Supervisor) -> BaseModel:
    return await _rag(request, "generate-report", body, RagGenerateReportResponse)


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
