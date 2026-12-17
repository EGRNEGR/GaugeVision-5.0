from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
from sqlite3 import Row

import aiosqlite

from .schemas import EventEnvelope, EventId, IncidentListQuery, IncidentStatus, IncidentStatusUpdate


_INIT_SQL = Path(__file__).with_name("migrations") / "001_init.sql"
_STATUS_TRANSITIONS = {
    IncidentStatus.NEW: {IncidentStatus.ACK, IncidentStatus.RESOLVED, IncidentStatus.FALSE_POSITIVE},
    IncidentStatus.ACK: {IncidentStatus.RESOLVED, IncidentStatus.FALSE_POSITIVE},
}


class IncidentNotFound(LookupError):
    """The incident ID is unknown."""


class InvalidStatusTransition(ValueError):
    """The incident cannot move to the requested status."""


@asynccontextmanager
async def _connect(db_path: str | Path) -> AsyncIterator[aiosqlite.Connection]:
    async with aiosqlite.connect(db_path, timeout=10, isolation_level=None) as conn:
        conn.row_factory = Row
        async with conn.execute("PRAGMA foreign_keys = ON"):
            pass
        yield conn


@asynccontextmanager
async def _write_transaction(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    async with _connect(db_path) as conn:
        async with conn.execute("BEGIN IMMEDIATE"):
            pass
        yield conn
        await conn.commit()


async def init_db(db_path: str | Path) -> None:
    """Apply the initial incident migration. Safe to call at each startup."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with _connect(path) as conn:
        async with conn.execute("PRAGMA journal_mode = WAL") as cursor:
            await cursor.fetchone()
        async with conn.executescript(_INIT_SQL.read_text(encoding="utf-8")):
            pass


def _decode_event(row: Row) -> EventEnvelope:
    record = dict(row)
    record["payload"] = json.loads(record["payload"])
    return EventEnvelope.model_validate(record)


async def _find_incident(conn: aiosqlite.Connection, event_id: str) -> EventEnvelope | None:
    async with conn.execute("SELECT * FROM incidents WHERE event_id = ?", (event_id.lower(),)) as cursor:
        row = await cursor.fetchone()
    return None if row is None else _decode_event(row)


async def _insert_note(
    conn: aiosqlite.Connection, event_id: str, author: str, body: str | None, status: IncidentStatus | None = None
) -> None:
    if not author.strip():
        raise ValueError("A note must have an author")
    timestamp = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    async with conn.execute(
        "INSERT INTO operator_notes (event_id, author, timestamp, status, body) VALUES (?, ?, ?, ?, ?)",
        (event_id, author, timestamp, status, body),
    ):
        pass


class IncidentStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    async def create(self, event: EventEnvelope) -> EventEnvelope:
        """Insert a new occurrence or return the current row after duplicate delivery."""
        if event.status != IncidentStatus.NEW:
            raise ValueError("A new incident must arrive with status new")
        record = event.model_dump(mode="json")
        record["payload"] = json.dumps(event.payload, ensure_ascii=False, allow_nan=False)
        async with _write_transaction(self.db_path) as conn:
            async with conn.execute(
                """
                INSERT INTO incidents (
                    event_id, timestamp, source, camera_id, event_type,
                    severity, status, confidence, crop_path, payload
                ) VALUES (
                    :event_id, :timestamp, :source, :camera_id, :event_type,
                    :severity, :status, :confidence, :crop_path, :payload
                ) ON CONFLICT(event_id) DO NOTHING
                """,
                record,
            ):
                pass
            stored = await _find_incident(conn, event.event_id)
        assert stored is not None
        return stored

    async def get(self, event_id: EventId) -> EventEnvelope | None:
        async with _connect(self.db_path) as conn:
            return await _find_incident(conn, event_id)

    async def list(self, query: IncidentListQuery | None = None) -> list[EventEnvelope]:
        query = query if query is not None else IncidentListQuery()
        filters = query.model_dump(mode="json", exclude_none=True, exclude={"limit"})
        where = " WHERE " + " AND ".join(f"{name} = ?" for name in filters) if filters else ""
        async with _connect(self.db_path) as conn:
            # Removing the trailing Z makes a whole second sort before its fractional parts.
            rows = await conn.execute_fetchall(
                f"SELECT * FROM incidents{where} ORDER BY rtrim(timestamp, 'Z') DESC, event_id DESC LIMIT ?",
                (*filters.values(), query.limit),
            )
        return [_decode_event(row) for row in rows]

    async def update_status(self, event_id: EventId, change: IncidentStatusUpdate, *, author: str) -> EventEnvelope:
        async with _write_transaction(self.db_path) as conn:
            incident = await _find_incident(conn, event_id)
            if incident is None:
                raise IncidentNotFound(event_id)
            if incident.status == change.status:
                return incident
            if change.status not in _STATUS_TRANSITIONS.get(incident.status, ()):
                raise InvalidStatusTransition(f"{incident.status} → {change.status}")
            async with conn.execute(
                "UPDATE incidents SET status = ? WHERE event_id = ?",
                (change.status, incident.event_id),
            ):
                pass
            await _insert_note(conn, incident.event_id, author, change.reason, change.status)
        return incident.model_copy(update={"status": change.status})

    async def add_note(self, event_id: EventId, *, author: str, body: str) -> None:
        if not body.strip():
            raise ValueError("An operator note must have non-blank text")
        async with _write_transaction(self.db_path) as conn:
            if await _find_incident(conn, event_id) is None:
                raise IncidentNotFound(event_id)
            await _insert_note(conn, event_id.lower(), author, body)

    async def delete(self, event_id: EventId) -> bool:
        """Remove the incident and its notes as a storage operation."""
        async with _connect(self.db_path) as conn:
            async with conn.execute("DELETE FROM incidents WHERE event_id = ?", (event_id.lower(),)) as cursor:
                return cursor.rowcount == 1
