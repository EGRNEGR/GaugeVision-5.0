"""SQLite shift incident auto-indexer for GaugeVision 5.0 (CONTRACTS.md EventEnvelope)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field

from document_parser import DocumentChunk, DocumentElement, ParsedDocument

if TYPE_CHECKING:
    from pipeline import RAGPipeline

LOGGER = logging.getLogger(__name__)

# Only the gateway migration defines this table. Standalone service images
# without the migration wait for the gateway to initialize the database.
_MIGRATION = Path(__file__).resolve().parent.parent.parent / "shared/migrations/001_init.sql"
_TABLE_START = "CREATE TABLE IF NOT EXISTS incidents ("
INCIDENTS_TABLE_SQL = ""
if _MIGRATION.is_file():
    migration = _MIGRATION.read_text(encoding="utf-8")
    _, marker, remainder = migration.partition(_TABLE_START)
    if marker:
        INCIDENTS_TABLE_SQL = marker + remainder.split(";", 1)[0] + ";"

_COLUMNS = frozenset({
    "event_id", "timestamp", "source", "camera_id", "event_type",
    "severity", "status", "confidence", "crop_path", "payload",
})

_EVENT_TYPE_LABELS: dict[str, str] = {
    "GAUGE_THRESHOLD_BREACH": "Превышение уставки прибора КИПиА / манометра (GAUGE_THRESHOLD_BREACH, gauge threshold breach)",
    "GAUGE_STALE": "Устаревшие показания прибора КИПиА (GAUGE_STALE, stale gauge reading)",
    "CAMERA_SHIFTED": "Сдвиг или смещение камеры (CAMERA_SHIFTED, camera shifted)",
    "REJECTED_RATE": "Высокая доля брака измерений прибора (REJECTED_RATE, rejected measurement rate)",
    "OCCLUDED": "Перекрытие или заслонение прибора (OCCLUDED, gauge occluded)",
    "NO_HELMET": "Нарушение ТБ: отсутствие защитной каски СИЗ (NO_HELMET, safety helmet missing)",
    "NO_VEST": "Нарушение ТБ: отсутствие сигнального жилета СИЗ (NO_VEST, safety vest missing)",
    "FALL_DETECTED": "Нарушение ТБ: обнаружено падение человека (FALL_DETECTED, fall detected)",
    "ZONE_INTRUSION": "Нарушение ТБ: проникновение в опасную зону (ZONE_INTRUSION, dangerous zone intrusion)",
    "DROWSINESS_ALERT": "Нарушение ТБ: признаки усталости или сонливости оператора (DROWSINESS_ALERT, drowsiness alert)",
    "FIRE_SMOKE": "Авария ТБ: обнаружен огонь, возгорание или дым (FIRE_SMOKE, fire or smoke detected)",
    "LOW_LIGHT_DEGRADED": "Деградация видео: низкая освещённость (LOW_LIGHT_DEGRADED, low light degraded)",
}


class IncidentRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str
    timestamp: str
    source: str
    camera_id: str
    event_type: str
    severity: str
    status: str = "new"
    confidence: float | None = None
    crop_path: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


def ensure_incidents_schema(db_path: Path) -> None:
    """Create parent directory and incidents table if they do not exist."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(INCIDENTS_TABLE_SQL)
        conn.commit()


async def async_ensure_incidents_schema(db_path: Path) -> None:
    """Async variant of ensure_incidents_schema using aiosqlite."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(INCIDENTS_TABLE_SQL)
        await conn.commit()


def _parse_payload(raw_payload: Any) -> dict[str, Any]:
    if isinstance(raw_payload, dict):
        return raw_payload
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            decoded = json.loads(raw_payload)
            if isinstance(decoded, dict):
                return decoded
        except ValueError:
            return {"raw": raw_payload}
    return {}


def _format_payload_details(payload: dict[str, Any]) -> str:
    if not payload:
        return "Дополнительные параметры payload отсутствуют."
    parts: list[str] = []
    if "instrument_id" in payload:
        parts.append(f"прибор instrument_id={payload['instrument_id']}")
    if "value" in payload:
        unit = payload.get("unit") or ""
        parts.append(f"значение value={payload['value']} {unit}".strip())
    if "setpoint" in payload or "setpoint_value" in payload:
        sp = payload.get("setpoint", "")
        spv = payload.get("setpoint_value", "")
        parts.append(f"уставка setpoint={sp} ({spv})".strip())
    if "zone_id" in payload:
        parts.append(f"зона zone_id={payload['zone_id']}")
    if "track_id" in payload and payload["track_id"] is not None:
        parts.append(f"трек track_id={payload['track_id']}")
    if "class" in payload:
        parts.append(f"класс class={payload['class']}")
    if "rejected_rate" in payload:
        parts.append(f"доля брака rejected_rate={payload['rejected_rate']}")
    if "reason" in payload:
        parts.append(f"причина={payload['reason']}")
    handled = {
        "instrument_id",
        "value",
        "unit",
        "setpoint",
        "setpoint_value",
        "zone_id",
        "track_id",
        "class",
        "rejected_rate",
        "reason",
    }
    for key, val in sorted(payload.items()):
        if key not in handled:
            parts.append(f"{key}={val}")
    return "Детали инцидента: " + ", ".join(parts) + "."


def format_incident_chunk(record: IncidentRecord) -> DocumentChunk:
    """Convert an EventEnvelope-compatible SQLite row into a searchable DocumentChunk."""
    label = _EVENT_TYPE_LABELS.get(record.event_type, record.event_type)
    conf_str = f"{record.confidence:.2f}" if record.confidence is not None else "null"
    sentence_1 = (
        f"Инцидент {record.event_id} ({label}) зафиксирован в {record.timestamp} "
        f"на камере {record.camera_id} от источника {record.source} "
        f"с уровнем {record.severity}, статусом {record.status} и достоверностью {conf_str}."
    )
    sentence_2 = _format_payload_details(record.payload)
    lines = [sentence_1, sentence_2]
    text = "\n".join(lines)

    doc_id = f"incident:{record.event_id}"
    chunk_id = f"incident:{record.event_id}#0"
    metadata: dict[str, Any] = {
        "kind": "incident",
        "incident_id": record.event_id,
        "event_id": record.event_id,
        "timestamp": record.timestamp,
        "source": record.source,
        "contour": record.payload.get("contour") or record.source,
        "camera_id": record.camera_id,
        "event_type": record.event_type,
        "severity": record.severity,
        "status": record.status,
        "confidence": record.confidence,
        "crop_path": record.crop_path,
        "payload": record.payload,
    }
    return DocumentChunk(
        chunk_id=chunk_id,
        text=text,
        document_id=doc_id,
        source=f"incidents/{record.event_id}",
        section_path=("Инциденты смены", record.source, record.camera_id, record.event_type),
        page_start=None,
        page_end=None,
        element_ids=(f"{chunk_id}:e0",),
        token_count=max(1, len(text.split())),
        metadata=metadata,
    )


def _record_fingerprint(record: IncidentRecord) -> str:
    canonical = json.dumps(record.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _rows_to_records(columns: list[str], rows: list[tuple[Any, ...]]) -> list[IncidentRecord]:
    records: list[IncidentRecord] = []
    for row in rows:
        row_dict = dict(zip(columns, row, strict=True))
        row_dict["payload"] = _parse_payload(row_dict.get("payload"))
        records.append(IncidentRecord.model_validate(row_dict))
    return records


class IncidentIndexer:
    """Incrementally synchronizes SQLite `incidents` rows into RAGPipeline."""

    def __init__(
        self,
        db_path: Path,
        pipeline: RAGPipeline,
        *,
        create_if_missing: bool = True,
    ) -> None:
        self.db_path = db_path
        self.pipeline = pipeline
        self.create_if_missing = create_if_missing
        self._fingerprints: dict[str, str] = {}

    @property
    def indexed_count(self) -> int:
        return len(self._fingerprints)

    def _apply_records(self, records: list[IncidentRecord]) -> dict[str, int]:
        current_ids = {rec.event_id for rec in records}
        removed = 0
        for old_id in list(self._fingerprints):
            if old_id not in current_ids:
                doc_id = f"incident:{old_id}"
                self.pipeline.retriever.delete_document(doc_id)
                self.pipeline.documents.pop(doc_id, None)
                del self._fingerprints[old_id]
                removed += 1

        added = 0
        updated = 0
        to_upsert: list[tuple[IncidentRecord, DocumentChunk, str]] = []
        for rec in records:
            fp = _record_fingerprint(rec)
            prev_fp = self._fingerprints.get(rec.event_id)
            if prev_fp == fp:
                continue
            chunk = format_incident_chunk(rec)
            to_upsert.append((rec, chunk, fp))
            if prev_fp is None:
                added += 1
            else:
                updated += 1

        if to_upsert:
            self.pipeline.retriever.add([chunk for _, chunk, _ in to_upsert])
            for rec, chunk, fp in to_upsert:
                self._fingerprints[rec.event_id] = fp
                doc_id = chunk.document_id
                self.pipeline.documents[doc_id] = ParsedDocument(
                    document_id=doc_id,
                    source=chunk.source,
                    elements=(
                        DocumentElement(
                            element_id=chunk.element_ids[0],
                            kind="paragraph",
                            text=chunk.text,
                            section_path=chunk.section_path,
                            source=chunk.source,
                        ),
                    ),
                    chunks=(chunk,),
                    metadata=dict(chunk.metadata),
                )

        return {
            "added": added,
            "updated": updated,
            "removed": removed,
            "total": len(self._fingerprints),
        }

    def sync_once(self) -> dict[str, int]:
        """Synchronize incidents synchronously using sqlite3."""
        if not self.db_path.is_file():
            if not self.create_if_missing or not INCIDENTS_TABLE_SQL:
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}
            ensure_incidents_schema(self.db_path)

        with sqlite3.connect(self.db_path) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='incidents'"
            ).fetchone()
            if not has_table:
                if self.create_if_missing and INCIDENTS_TABLE_SQL:
                    conn.execute(INCIDENTS_TABLE_SQL)
                    conn.commit()
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}

            pragma_rows = conn.execute("PRAGMA table_info(incidents)").fetchall()
            columns = [row[1] for row in pragma_rows if row[1] in _COLUMNS]
            if "timestamp" not in columns:
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}
            col_sql = ", ".join(f'"{name}"' for name in columns)
            rows = conn.execute(f'SELECT {col_sql} FROM incidents ORDER BY "timestamp" DESC').fetchall()

        records = _rows_to_records(columns, rows)
        return self._apply_records(records)

    async def async_sync_once(self) -> dict[str, int]:
        """Synchronize incidents asynchronously using aiosqlite."""
        if not self.db_path.is_file():
            if not self.create_if_missing or not INCIDENTS_TABLE_SQL:
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}
            await async_ensure_incidents_schema(self.db_path)

        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='incidents'"
            )
            has_table = await cursor.fetchone()
            if not has_table:
                if self.create_if_missing and INCIDENTS_TABLE_SQL:
                    await conn.execute(INCIDENTS_TABLE_SQL)
                    await conn.commit()
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}

            pragma_cursor = await conn.execute("PRAGMA table_info(incidents)")
            pragma_rows = await pragma_cursor.fetchall()
            columns = [row[1] for row in pragma_rows if row[1] in _COLUMNS]
            if "timestamp" not in columns:
                return {"added": 0, "updated": 0, "removed": 0, "total": self.indexed_count}
            col_sql = ", ".join(f'"{name}"' for name in columns)
            data_cursor = await conn.execute(
                f'SELECT {col_sql} FROM incidents ORDER BY "timestamp" DESC'
            )
            rows = await data_cursor.fetchall()

        records = _rows_to_records(columns, list(rows))
        return self._apply_records(records)

    async def run_forever(self, interval_s: float, stop_event: asyncio.Event) -> None:
        """Background polling loop for FastAPI lifespan."""
        while not stop_event.is_set():
            try:
                await self.async_sync_once()
            except Exception as exc:  # pragma: no cover - defensive background loop
                LOGGER.warning("Incident auto-indexer poll failed: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                continue
