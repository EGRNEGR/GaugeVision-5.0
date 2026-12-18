"""Core tests for GaugeVision 5.0 doc_rag (SQLite auto-indexer, hybrid search, mock LLM, FastAPI)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_DOC_RAG_DIR = Path(__file__).resolve().parents[1]
if str(_DOC_RAG_DIR) not in sys.path:
    sys.path.insert(0, str(_DOC_RAG_DIR))

from api import create_app
from incident_indexer import INCIDENTS_TABLE_SQL, IncidentIndexer
from llm_backend import LocalLLMBackend, MockLLMBackend, OpenAICompatLLMBackend, create_llm_backend
from pipeline import RAGPipeline
from settings import RAGSettings

REGULATION_RU_EN = """# Регламент эксплуатации КИПиА и промышленной безопасности (ТБ)

## 1. Контроль давления манометров (Gauge Threshold Procedure)
При превышении верхней аварийной уставки HH на манометре g-07 (9.0 МПа) оператор обязан немедленно перекрыть задвижку линии подачи и открыть клапан сброса давления (Emergency Pressure Relief Valve).
All critical GAUGE_THRESHOLD_BREACH events on cam-01 require immediate isolation and pressure relief verification.

## 2. Требования промышленной безопасности СИЗ и пожарной сигнализации
Нахождение персонала в цехе без защитной каски (NO_HELMET) запрещено правилами ТБ.
При срабатывании детектора дыма или огня (FIRE_SMOKE) на камерах видеонаблюдения необходимо включить вытяжную вентиляцию и эвакуировать персонал.
"""

INCIDENT_1_ID = "72ad7f27-f3d4-4a15-baf5-7a1bfd733b6e"
INCIDENT_2_ID = "a1b2c3d4-1111-4222-8333-444455556666"
INCIDENT_3_ID = "f9e8d7c6-aaaa-4bbb-8ccc-ddddeeeeffff"


def _seed_incidents_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(INCIDENTS_TABLE_SQL)
        rows = [
            (
                INCIDENT_1_ID,
                "2026-12-17T08:15:02Z",
                "gauge_cv",
                "cam-01",
                "GAUGE_THRESHOLD_BREACH",
                "critical",
                "new",
                0.93,
                "crops/cam-01/72ad7f27.jpg",
                json.dumps(
                    {
                        "instrument_id": "g-07",
                        "value": 9.4,
                        "unit": "МПа",
                        "setpoint": "HH",
                        "setpoint_value": 9.0,
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                INCIDENT_2_ID,
                "2026-12-17T08:20:10Z",
                "safety_cv",
                "cam-02",
                "NO_HELMET",
                "warning",
                "ack",
                0.88,
                "crops/cam-02/a1b2c3d4.jpg",
                json.dumps({"track_id": "trk-14", "shift_id": "D", "zone_id": "zone-B"}, ensure_ascii=False),
            ),
            (
                INCIDENT_3_ID,
                "2026-12-17T08:25:45Z",
                "safety_cv",
                "cam-03",
                "FIRE_SMOKE",
                "critical",
                "new",
                0.95,
                "crops/cam-03/f9e8d7c6.jpg",
                json.dumps({"class": "smoke"}, ensure_ascii=False),
            ),
        ]
        conn.executemany(
            """
            INSERT INTO incidents (
                event_id, timestamp, source, camera_id, event_type, severity,
                status, confidence, crop_path, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()


def _make_pipeline(tmp_path: Path, db_path: Path | None = None) -> RAGPipeline:
    docs_dir = tmp_path / "docs"
    qdrant_dir = tmp_path / "qdrant"
    docs_dir.mkdir(parents=True, exist_ok=True)
    qdrant_dir.mkdir(parents=True, exist_ok=True)
    settings = RAGSettings(
        mode="development",
        allow_fallback=True,
        llm_backend="mock",
        document_root=docs_dir,
        qdrant_path=qdrant_dir,
        incidents_db_path=db_path,
        rerank_score_threshold=0.05,
    )
    return RAGPipeline(settings)


def test_empty_and_new_sqlite_db_auto_indexing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BACKEND", "mock")
    db_path = tmp_path / "empty_incidents.db"
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    try:
        indexer = IncidentIndexer(db_path, pipeline, create_if_missing=True)
        # Newly created / empty DB must initialize gracefully with 0 incidents
        stats_empty = indexer.sync_once()
        assert db_path.is_file()
        assert stats_empty == {"added": 0, "updated": 0, "removed": 0, "total": 0}
        assert indexer.indexed_count == 0

        # Insert 1 incident and re-sync
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                INSERT INTO incidents (event_id, timestamp, source, camera_id, event_type, severity, status, confidence, crop_path, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    INCIDENT_1_ID,
                    "2026-12-17T08:15:02Z",
                    "gauge_cv",
                    "cam-01",
                    "GAUGE_THRESHOLD_BREACH",
                    "critical",
                    "new",
                    0.93,
                    None,
                    '{"instrument_id":"g-07","value":9.4}',
                ),
            )
            conn.commit()
        stats_added = indexer.sync_once()
        assert stats_added == {"added": 1, "updated": 0, "removed": 0, "total": 1}

        # Update status new -> ack and verify incremental update
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE incidents SET status='ack' WHERE event_id=?", (INCIDENT_1_ID,))
            conn.commit()
        stats_updated = indexer.sync_once()
        assert stats_updated == {"added": 0, "updated": 1, "removed": 0, "total": 1}
    finally:
        pipeline.close()


def test_hybrid_search_ru_en_regulation_and_incidents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BACKEND", "mock")
    db_path = tmp_path / "incidents.db"
    _seed_incidents_db(db_path)
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    try:
        reg_file = pipeline.settings.document_root / "reglament_kipia_tb.md"
        reg_file.write_text(REGULATION_RU_EN, encoding="utf-8")
        pipeline.ingest_path("reglament_kipia_tb.md")
        indexer = IncidentIndexer(db_path, pipeline)
        assert indexer.sync_once()["total"] == 3

        # 1) RU incident query -> finds g-07 breach and populates both dense & sparse candidate lists
        hits_ru = pipeline.retriever.search("превышение уставки давления манометр g-07", top_k=4)
        lists_ru = pipeline.retriever.candidate_lists()
        assert hits_ru
        assert lists_ru["dense"]
        assert lists_ru["sparse"]
        assert any(h.chunk.metadata.get("incident_id") == INCIDENT_1_ID for h in hits_ru)

        # 2) EN regulation query -> finds Emergency Pressure Relief Valve regulation
        hits_en = pipeline.retriever.search("Emergency Pressure Relief Valve cam-01", top_k=4)
        assert hits_en
        assert any("reglament_kipia_tb.md" in h.chunk.source for h in hits_en)

        # 3) Safety helmet & smoke queries
        hits_helmet = pipeline.retriever.search("отсутствие защитной каски NO_HELMET cam-02", top_k=4)
        assert any(h.chunk.metadata.get("incident_id") == INCIDENT_2_ID for h in hits_helmet)

        hits_smoke = pipeline.retriever.search("обнаружен дым FIRE_SMOKE cam-03", top_k=4)
        assert any(h.chunk.metadata.get("incident_id") == INCIDENT_3_ID for h in hits_smoke)
    finally:
        pipeline.close()


def test_api_health_and_rag_query_with_citations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BACKEND", "mock")
    monkeypatch.setenv("DOC_RAG_API_TOKEN", "local-test-token")
    db_path = tmp_path / "incidents.db"
    _seed_incidents_db(db_path)
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    reg_file = pipeline.settings.document_root / "reglament_kipia_tb.md"
    reg_file.write_text(REGULATION_RU_EN, encoding="utf-8")
    reg_doc = pipeline.ingest_path("reglament_kipia_tb.md")
    indexer = IncidentIndexer(db_path, pipeline)

    app = create_app(pipeline=pipeline, incident_indexer=indexer)
    with TestClient(app) as client:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health_data = health_resp.json()
        assert health_data["status"] == "ok"
        assert health_data["llm_backend"] == "mock"
        assert health_data["incidents_indexed"] == 3
        assert health_data["chunks"] >= 4

        assert client.get("/docs").status_code == 401
        assert client.post("/query", json={"query": "test"}).status_code == 401
        client.headers["Authorization"] = "Bearer local-test-token"
        single = client.post("/summarize", json={"document_id": reg_doc.document_id})
        assert single.status_code == 200
        assert single.json()["summary"] and single.json()["sources"][0]["document_id"] == reg_doc.document_id
        filters = {
            "shift_id": "D", "zone_id": "zone-B", "contour": "safety_cv",
            "date_from": "2026-12-17", "date_to": "2026-12-17",
        }
        filtered = client.post("/query", json={"query": "Нарушение ТБ", "filters": filters})
        assert filtered.status_code == 200
        for key in ("dense_candidate_ids", "sparse_candidate_ids"):
            assert filtered.json()[key] == [f"incident:{INCIDENT_2_ID}#0"]
        assert client.post("/query", json={
            "query": "Нарушение ТБ", **filters, "date_to": "2026-12-17T08:00:00Z",
        }).json()["sources"] == []

        # Query 1: КИПиА HH pressure breach
        q1 = client.post(
            "/api/v1/rag/query",
            json={"query": "Какое превышение давления зафиксировано на приборе g-07?", "top_k": 5},
        )
        assert q1.status_code == 200
        d1 = q1.json()
        assert d1["refused"] is False
        assert d1["is_reliable"] is False
        assert "[S1]" in d1["answer"]
        assert d1["sources"]
        assert d1["citations"]
        assert any(c.get("incident_id") == INCIDENT_1_ID for c in d1["citations"])

        # Query 2: ТБ NO_HELMET
        q2 = client.post(
            "/api/v1/rag/query",
            json={"query": "Нарушение ТБ отсутствие каски на камере cam-02", "top_k": 5},
        )
        assert q2.status_code == 200
        d2 = q2.json()
        assert d2["refused"] is False
        assert any(c.get("incident_id") == INCIDENT_2_ID for c in d2["citations"])

        # Query 3: Bilingual EN/RU regulation
        q3 = client.post(
            "/api/v1/rag/query",
            json={"query": "Emergency Pressure Relief Valve isolation procedure", "top_k": 5},
        )
        assert q3.status_code == 200
        d3 = q3.json()
        assert d3["refused"] is False
        assert any(c.get("document_id") == reg_doc.document_id for c in d3["citations"])
    pipeline.close()


def test_llm_backend_modes_and_validation(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    qdrant_dir = tmp_path / "qdrant"
    docs_dir.mkdir()
    qdrant_dir.mkdir()

    # mock
    s_mock = RAGSettings(llm_backend="mock", document_root=docs_dir, qdrant_path=qdrant_dir)
    b_mock = create_llm_backend(s_mock)
    assert isinstance(b_mock, MockLLMBackend)
    assert b_mock.is_mock is True

    # openai_compat requires base URL and model
    with pytest.raises(ValueError):
        RAGSettings(llm_backend="openai_compat", document_root=docs_dir, qdrant_path=qdrant_dir)

    s_oai = RAGSettings(
        llm_backend="openai_compat",
        llm_api_base="https://api.example.com/v1",
        llm_api_model="gpt-4o-mini",
        llm_api_key="test-key-123",
        document_root=docs_dir,
        qdrant_path=qdrant_dir,
    )
    b_oai = create_llm_backend(s_oai)
    assert isinstance(b_oai, OpenAICompatLLMBackend)
    assert b_oai.client.headers.get("authorization") == "Bearer test-key-123"
    b_oai.close()

    # local ollama/vllm without .gguf weights
    s_local = RAGSettings(
        llm_backend="local",
        llm_local_provider="ollama",
        llm_api_base="http://127.0.0.1:11434/v1",
        llm_api_model="qwen2.5:7b",
        document_root=docs_dir,
        qdrant_path=qdrant_dir,
    )
    b_local = create_llm_backend(s_local)
    assert isinstance(b_local, LocalLLMBackend)
    assert b_local.backend_name == "local:ollama"
    b_local.close()


def test_summarize_multi_and_generate_report_mock(tmp_path: Path) -> None:
    db_path = tmp_path / "incidents.db"
    _seed_incidents_db(db_path)
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    reg_file = pipeline.settings.document_root / "reglament_kipia_tb.md"
    reg_file.write_text(REGULATION_RU_EN, encoding="utf-8")
    reg_doc = pipeline.ingest_path("reglament_kipia_tb.md")
    indexer = IncidentIndexer(db_path, pipeline)

    app = create_app(pipeline=pipeline, incident_indexer=indexer)
    with TestClient(app) as client:
        doc_ids = [reg_doc.document_id, f"incident:{INCIDENT_1_ID}"]
        s_resp = client.post("/api/v1/rag/summarize-multi", json={"document_ids": doc_ids})
        assert s_resp.status_code == 200
        s_data = s_resp.json()
        assert s_data["refused"] is False
        assert s_data["sources"]
        assert s_data["citations"]

        r_resp = client.post(
            "/api/v1/rag/generate-report",
            json={"document_ids": doc_ids, "instructions": "Сформировать сменный отчёт КИПиА и ТБ"},
        )
        assert r_resp.status_code == 200
        r_data = r_resp.json()
        assert r_data["refused"] is False
        assert "Отчёт" in r_data["report_markdown"]
        assert r_data["citations"]
    pipeline.close()
