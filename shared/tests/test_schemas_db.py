import asyncio
from pathlib import Path
from uuid import uuid4

import aiosqlite
import pytest
from pydantic import ValidationError

from shared.db import IncidentNotFound, IncidentStore, InvalidStatusTransition, init_db
from shared.schemas import (
    EventEnvelope,
    EventType,
    IncidentListQuery,
    IncidentListResponse,
    IncidentStatus,
    IncidentStatusUpdate,
    RagGenerateReportRequest,
    RagGenerateReportResponse,
    RagQueryRequest,
    RagQueryResponse,
    RagSummarizeMultiRequest,
    RagSummarizeMultiResponse,
)


def _event_data(**changes: object) -> dict:
    return {
        "event_id": str(uuid4()),
        "timestamp": "2026-12-17T08:15:02Z",
        "source": "gauge_cv",
        "camera_id": "cam-01",
        "event_type": "GAUGE_STALE",
        "severity": "warning",
        "status": "new",
        "confidence": None,
        "crop_path": None,
        "payload": {"instrument_id": "g-07", "last_valid_ts": None},
        **changes,
    }


@pytest.mark.parametrize(
    ("event_type", "source", "payload"),
    [
        ("GAUGE_THRESHOLD_BREACH", "gauge_cv", {
            "instrument_id": "g-07", "value": 9.4, "unit": "МПа", "setpoint": "HH", "setpoint_value": 9,
        }),
        ("GAUGE_STALE", "gauge_cv", {"instrument_id": "g-07", "last_valid_ts": "2026-12-17T08:15:00Z"}),
        ("CAMERA_SHIFTED", "gauge_cv", {"reason": "offset"}),
        ("REJECTED_RATE", "gauge_cv", {"instrument_id": "g-07", "rejected_rate": 0.3, "window_s": 60}),
        ("OCCLUDED", "gauge_cv", {"instrument_id": "g-07", "reason": "partial_occlusion"}),
        ("NO_HELMET", "safety_cv", {"track_id": "p-8"}),
        ("NO_VEST", "safety_cv", {"track_id": None}),
        ("FALL_DETECTED", "safety_cv", {"track_id": "p-8"}),
        ("ZONE_INTRUSION", "safety_cv", {"zone_id": "z-3", "track_id": None}),
        ("DROWSINESS_ALERT", "safety_cv", {"track_id": "p-8"}),
        ("FIRE_SMOKE", "safety_cv", {"class": "smoke"}),
        ("LOW_LIGHT_DEGRADED", "safety_cv", {"reason": "low_light"}),
    ],
)
def test_event_types(event_type: str, source: str, payload: dict) -> None:
    data = _event_data(event_type=event_type, source=source, payload=payload)
    envelope = EventEnvelope.model_validate(data)
    assert envelope.event_type is EventType(event_type)
    assert EventEnvelope.model_validate_json(envelope.model_dump_json()) == envelope

    other_source = "safety_cv" if source == "gauge_cv" else "gauge_cv"
    with pytest.raises(ValidationError, match="event_type does not belong"):
        EventEnvelope.model_validate({**data, "source": other_source})
    with pytest.raises(ValidationError, match="Field required"):
        EventEnvelope.model_validate({**data, "payload": {}})


@pytest.mark.parametrize(
    "change",
    [
        {"event_id": "123"},
        {"timestamp": "2026-02-31T08:15:02Z"},
        {"timestamp": "2026-12-17T08:15:02+02:00"},
        {"camera_id": "invalid/cam"},
        {"confidence": "0.8"},
        {"confidence": float("nan")},
        {"confidence": True},
        {"confidence": 1.01},
        {"severity": "alert"},
        {"crop_path": "crops/../outside.jpg"},
        {"crop_path": r"crops\..\outside.jpg"},
        {"crop_path": "C:/outside.jpg"},
        {"extra": "field"},
    ],
)
def test_invalid_event_envelope(change: dict) -> None:
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate(_event_data(**change))


def test_rest_models() -> None:
    with pytest.raises(ValidationError):
        IncidentStatusUpdate(status="false_positive", reason="  ")
    with pytest.raises(ValidationError):
        IncidentStatusUpdate(status="new")
    with pytest.raises(ValidationError):
        IncidentListQuery(limit=501)
    assert IncidentListResponse([EventEnvelope.model_validate(_event_data())]).model_dump(mode="json")[0][
        "status"
    ] == "new"

    assert RagQueryRequest(query="Как проверить прибор?").top_k == 8
    with pytest.raises(ValidationError):
        RagQueryRequest(query="test", top_k="8")
    with pytest.raises(ValidationError):
        RagSummarizeMultiRequest(document_ids=[])
    summary = RagSummarizeMultiResponse(summary="Сводка", sources=[], refused=False)
    assert summary.model_dump()["summary"] == "Сводка"
    report = RagGenerateReportRequest(document_ids=["d-1"], instructions="Опиши порядок проверки")
    assert report.document_ids == ["d-1"]
    assert RagGenerateReportResponse(report_markdown="# Отчёт", sources=[], refused=False).refused is False
    response = RagQueryResponse(
        answer="Нет данных", sources=[], claims=[], refused=True, is_reliable=False,
        faithfulness_score=None, refusal_reason="no_sources",
    )
    assert response.model_dump()["is_reliable"] is False


def test_incident_crud_and_status_changes(tmp_path: Path) -> None:
    async def exercise() -> None:
        db_path = tmp_path / "db" / "incidents.db"
        await init_db(db_path)
        store = IncidentStore(db_path)
        gauge = EventEnvelope.model_validate(_event_data())
        safety = EventEnvelope.model_validate(_event_data(
            timestamp="2026-12-17T08:15:02.100Z", camera_id="cam-02", source="safety_cv",
            event_type="NO_HELMET", payload={"track_id": "p-8"},
        ))
        assert await store.create(gauge) == gauge
        await store.create(safety)
        await init_db(db_path)
        assert await store.get(gauge.event_id) == gauge
        assert await store.list() == [safety, gauge]
        assert await store.list(IncidentListQuery(source="gauge_cv", camera_id="cam-01", limit=1)) == [gauge]

        ack = IncidentStatusUpdate(status="ack")
        updates = await asyncio.gather(
            store.update_status(gauge.event_id, ack, author="operator-1"),
            store.update_status(gauge.event_id, ack, author="operator-1"),
        )
        assert all(update.status is IncidentStatus.ACK for update in updates)
        assert await store.create(gauge) == updates[0]
        await store.add_note(gauge.event_id, author="operator-1", body="Камера проверена")

        resolve = IncidentStatusUpdate(status="resolved", reason="Камера восстановлена")
        with pytest.raises(ValueError, match="author"):
            await store.update_status(gauge.event_id, resolve, author="")
        assert await store.get(gauge.event_id) == updates[0]
        resolved = await store.update_status(gauge.event_id, resolve, author="supervisor-1")
        assert resolved.status is IncidentStatus.RESOLVED
        assert resolved.timestamp == gauge.timestamp
        with pytest.raises(InvalidStatusTransition):
            await store.update_status(gauge.event_id, ack, author="operator-1")
        false_positive = await store.update_status(
            safety.event_id, IncidentStatusUpdate(status="false_positive", reason="Отражение"), author="supervisor-1",
        )
        assert false_positive.status is IncidentStatus.FALSE_POSITIVE

        async with aiosqlite.connect(db_path) as conn:
            rows = await conn.execute_fetchall(
                "SELECT author, status, body FROM operator_notes WHERE event_id = ? ORDER BY note_id",
                (gauge.event_id,),
            )
            assert list(rows) == [
                ("operator-1", "ack", None),
                ("operator-1", None, "Камера проверена"),
                ("supervisor-1", "resolved", "Камера восстановлена"),
            ]
            indexes = await conn.execute_fetchall("PRAGMA index_list('incidents')")
            assert {row[1] for row in indexes} >= {
                "incidents_timestamp_idx", "incidents_source_idx", "incidents_status_idx", "incidents_camera_id_idx",
            }

        assert await store.delete(gauge.event_id)
        assert await store.get(gauge.event_id) is None
        assert not await store.delete(gauge.event_id)
        with pytest.raises(IncidentNotFound):
            await store.update_status(gauge.event_id, ack, author="operator-1")
        async with aiosqlite.connect(db_path) as conn:
            rows = await conn.execute_fetchall(
                "SELECT note_id FROM operator_notes WHERE event_id = ?", (gauge.event_id,),
            )
            assert rows == []

    asyncio.run(exercise())
