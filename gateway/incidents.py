from asyncio import Lock
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from shared.db import IncidentNotFound, IncidentStore, InvalidStatusTransition
from shared.schemas import (
    CameraId, EventEnvelope, EventId, EventSource, EventType, IncidentListQuery,
    IncidentStatus, IncidentStatusUpdate, Severity,
)

from .auth import Operator, Supervisor
from .config import Role
from .realtime import Hub, INCIDENTS, OPERATOR

router = APIRouter(prefix="/incidents", tags=["incidents"])
safety_router = APIRouter(prefix="/safety", tags=["safety"])


class IncidentFeed:
    def __init__(self, store: IncidentStore, hub: Hub) -> None:
        self.store = store
        self.hub = hub
        self.lock = Lock()

    async def create(self, event: EventEnvelope) -> tuple[EventEnvelope, bool]:
        if event.status != IncidentStatus.NEW:
            raise HTTPException(422, "New events must have status new")
        async with self.lock:
            existing = await self.store.get(event.event_id)
            if existing is not None:
                return existing, False
            stored = await self.store.create(event)
            self.hub.publish(INCIDENTS, {"type": "incident.created", "data": stored.model_dump(mode="json")})
            return stored, True

    async def update(self, event_id: str, change: IncidentStatusUpdate, author: str) -> EventEnvelope:
        async with self.lock:
            previous = await self.store.get(event_id)
            try:
                updated = await self.store.update_status(event_id, change, author=author)
            except IncidentNotFound as exc:
                raise HTTPException(404, "Incident not found") from exc
            except InvalidStatusTransition as exc:
                raise HTTPException(409, str(exc)) from exc
            if previous is not None and previous.status != updated.status:
                self.hub.publish(INCIDENTS, {"type": "incident.updated", "data": updated.model_dump(mode="json")})
            return updated


class CommentRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=4000)
    kind: Literal["comment", "task"] = "comment"
    operator: str | None = Field(default=None, min_length=1, max_length=200)


class CommentMessage(CommentRequest):
    event_id: EventId
    author: str
    timestamp: datetime


class SafetyFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: CameraId | None = None
    event_type: EventType | None = None
    severity: Severity | None = None
    status: IncidentStatus | None = None
    limit: int = Field(default=100, ge=1, le=500)


class IncidentFilters(SafetyFilters):
    source: EventSource | None = None


_ALLOWED_CROP_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})
_FORBIDDEN_CROP_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})


async def _get_event(request: Request, event_id: str) -> EventEnvelope:
    try:
        event = await request.app.state.store.get(event_id)
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc
    if event is None:
        raise HTTPException(404, "Incident not found")
    return event


@router.get("")
async def list_incidents(request: Request, filters: Annotated[IncidentFilters, Query()], _: Operator) -> list[EventEnvelope]:
    try:
        return await request.app.state.store.list(IncidentListQuery(**filters.model_dump()))
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc


@safety_router.get("/events")
async def list_safety_events(request: Request, filters: Annotated[SafetyFilters, Query()], _: Operator) -> list[EventEnvelope]:
    query = IncidentListQuery(source=EventSource.SAFETY_CV, **filters.model_dump())
    try:
        return await request.app.state.store.list(query)
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc


@router.post("", status_code=201)
async def create_incident(event: EventEnvelope, request: Request, response: Response, _: Supervisor) -> EventEnvelope:
    try:
        stored, created = await request.app.state.feed.create(event)
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc
    if not created:
        response.status_code = 200
    return stored


@router.get("/{event_id}")
async def get_incident(event_id: EventId, request: Request, _: Operator) -> EventEnvelope:
    return await _get_event(request, event_id)


@router.get("/{event_id}/crop", response_class=FileResponse, responses={200: {"content": {"image/jpeg": {}, "image/png": {}}}})
async def get_crop(event_id: EventId, request: Request, _: Operator) -> FileResponse:
    event = await _get_event(request, event_id)
    if not event.crop_path:
        raise HTTPException(404, "Crop not found")
    root: Path = request.app.state.settings.crop_root.resolve()
    path = (root / event.crop_path.replace("\\", "/")).resolve()
    if path == root or not path.is_relative_to(root):
        raise HTTPException(404, "Crop not found")
    suffix = path.suffix.lower()
    if suffix in _FORBIDDEN_CROP_SUFFIXES or suffix not in _ALLOWED_CROP_SUFFIXES:
        raise HTTPException(403, "Invalid crop file type")
    if not path.is_file():
        raise HTTPException(404, "Crop not found")
    with path.open("rb") as fh:
        header = fh.read(8)
    if header.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif header.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    else:
        raise HTTPException(403, "Invalid crop image format")
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, no-store"})


@router.patch("/{event_id}/status")
async def update_status(event_id: EventId, change: IncidentStatusUpdate, request: Request, session: Operator) -> EventEnvelope:
    if change.status != IncidentStatus.ACK and session.role == Role.OPERATOR:
        raise HTTPException(403, "Insufficient role")
    try:
        return await request.app.state.feed.update(event_id, change, session.username)
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc


@router.post("/{event_id}/comments", status_code=201)
async def add_comment(event_id: EventId, comment: CommentRequest, request: Request, session: Supervisor) -> CommentMessage:
    state = request.app.state
    if comment.operator is not None:
        account = state.settings.accounts.get(comment.operator)
        if account is None or account.role != Role.OPERATOR:
            raise HTTPException(404, "Operator not found")

    message = CommentMessage(
        event_id=event_id, author=session.username, timestamp=datetime.now(UTC), **comment.model_dump()
    )
    # Notes share the existing body column. Preserve delivery metadata for tasks and addressed comments.
    stored_body = message.model_dump_json() if comment.kind == "task" or comment.operator is not None else comment.body
    try:
        await state.store.add_note(event_id, author=session.username, body=stored_body)
    except IncidentNotFound as exc:
        raise HTTPException(404, "Incident not found") from exc
    except sqlite3.Error as exc:
        raise HTTPException(503, "Incident database unavailable") from exc
    state.hub.publish(
        OPERATOR, {"type": f"operator.{comment.kind}", "data": message.model_dump(mode="json")},
        operators_only=True, recipient=comment.operator,
    )
    return message
