from collections import Counter
from sqlite3 import Error as SQLiteError

import aiosqlite
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from shared.schemas import EventSource, IncidentListQuery, IncidentStatus

from .auth import Admin

router = APIRouter(tags=["observability"])


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    try:
        await request.app.state.store.list(IncidentListQuery(limit=1))
    except SQLiteError:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})


@router.get("/metrics", response_class=Response)
async def metrics(request: Request, _: Admin) -> Response:
    state = request.app.state
    # The shared public list is capped. Count the full persisted set directly.
    try:
        async with aiosqlite.connect(state.settings.db_path, timeout=2) as conn:
            rows = await conn.execute_fetchall("SELECT status, source, COUNT(*) FROM incidents GROUP BY status, source")
    except SQLiteError as exc:
        raise HTTPException(503, "Incident database unavailable") from exc
    counts = {(status, source): count for status, source, count in rows}
    requests: Counter[int] = state.http_requests
    lines = [
        "# HELP gaugevision_http_requests_total Completed gateway HTTP requests.",
        "# TYPE gaugevision_http_requests_total counter",
        *(f'gaugevision_http_requests_total{{status="{status}"}} {count}' for status, count in sorted(requests.items())),
        "# HELP gaugevision_ws_connections Active WebSocket connections.",
        "# TYPE gaugevision_ws_connections gauge",
        *(f'gaugevision_ws_connections{{channel="{name}"}} {len(members)}'
          for name, members in state.hub.channels.items()),
        "# HELP gaugevision_incidents Persisted incidents by status and source.",
        "# TYPE gaugevision_incidents gauge",
        *(f'gaugevision_incidents{{status="{status}",source="{source}"}} {counts.get((status, source), 0)}'
          for status in IncidentStatus for source in EventSource),
    ]
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
