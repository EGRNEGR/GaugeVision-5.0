"""Tests for GaugeVision 5.0 doc_rag prompts, Map-Reduce summarization, and .docx report generation."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

_DOC_RAG_DIR = Path(__file__).resolve().parents[1]
if str(_DOC_RAG_DIR) not in sys.path:
    sys.path.insert(0, str(_DOC_RAG_DIR))

from api import create_app
from incident_indexer import INCIDENTS_TABLE_SQL, IncidentIndexer
from llm_backend import ChatReply
from map_reduce import run_map_reduce_summary
from pipeline import RAGPipeline
from prompts import AVAILABLE_PROMPTS, detect_language, load_prompt
from settings import RAGSettings

INCIDENT_1_ID = "72ad7f27-f3d4-4a15-baf5-7a1bfd733b6e"
INCIDENT_2_ID = "a1b2c3d4-1111-4222-8333-444455556666"
INCIDENT_3_ID = "f9e8d7c6-aaaa-4bbb-8ccc-ddddeeeeffff"

SHIFT_REPORTS_RU_EN = [
    {
        "id": "shift-1",
        "title": "Смена 1 (День)",
        "text": (
            "Отчёт смены 1: в zone-B (камера cam-02) зафиксировано 2 нарушения NO_HELMET. "
            "На манометре g-07 зафиксировано превышение уставки HH (9.4 МПа при норме 9.0 МПа)."
        ),
    },
    {
        "id": "shift-2",
        "title": "Shift 2 (Night)",
        "text": (
            "Shift 2 report: repeated PPE violation NO_VEST in zone-B (camera cam-02). "
            "Instrumentation gauge g-12 reported GAUGE_STALE and high REJECTED_RATE (0.28)."
        ),
    },
    {
        "id": "shift-3",
        "title": "Смена 3 (День)",
        "text": (
            "Отчёт смены 3: критический инцидент FIRE_SMOKE в зоне zone-B (cam-03), персонал эвакуирован. "
            "Манометр g-12 повторно перешёл в статус REJECTED_RATE."
        ),
    },
    {
        "id": "shift-4",
        "title": "Shift 4 (Night)",
        "text": (
            "Shift 4 report: camera cam-01 detected OCCLUDED on gauge g-07. "
            "Safety team checked zone-B and confirmed PPE compliance after briefing."
        ),
    },
]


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
                json.dumps({"zone_id": "zone-B", "track_id": "trk-14"}, ensure_ascii=False),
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
                json.dumps({"class": "smoke", "zone_id": "zone-B"}, ensure_ascii=False),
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


def _create_dummy_crop_png(path: Path) -> Path:
    img = Image.new("RGB", (320, 200), color=(30, 41, 59))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 30, 280, 170), outline=(239, 68, 68), width=4)
    draw.text((55, 90), "ANONYMIZED CROP", fill=(248, 250, 252))
    img.save(path, format="PNG")
    return path


def _extract_docx_all_text(doc: Document) -> str:
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    parts.append(cell.text.strip())
    return "\n".join(parts)


def test_prompts_ru_en_load_and_language_detection() -> None:
    assert detect_language("Превышение уставки манометра g-07") == "ru"
    assert detect_language("Safety helmet violation on cam-02") == "en"

    for name in AVAILABLE_PROMPTS:
        ru_prompt = load_prompt(name, "ru")
        en_prompt = load_prompt(name, "en")
        assert "[S" in ru_prompt
        assert "[S" in en_prompt
        assert "event_id" in ru_prompt or "incident_id" in ru_prompt
        assert "event_id" in en_prompt or "incident_id" in en_prompt


def test_summarize_multi_map_reduce_4_reports_mock_and_http_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_BACKEND", "mock")
    db_path = tmp_path / "incidents.db"
    _seed_incidents_db(db_path)
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    indexer = IncidentIndexer(db_path, pipeline)
    app = create_app(pipeline=pipeline, incident_indexer=indexer)

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/rag/summarize-multi",
            json={
                "reports": SHIFT_REPORTS_RU_EN,
                "event_ids": [INCIDENT_1_ID],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["refused"] is False
        assert data["anchor_guard_passed"], data["anchor_violations"]
        assert data["report_count"] == 5
        assert len(data["sources"]) == 5
        assert len(data["citations"]) == 5

        summary = data["summary"]
        assert "Критичные инциденты" in summary
        assert "Повторяющиеся зоны нарушений" in summary
        assert "Проблемные приборы КИПиА" in summary
        assert "Рекомендации на следующую смену" in summary
        assert "[S1]" in summary

        sections = data["sections"]
        assert sections["critical_incidents"]
        assert sections["recurring_zones"]
        assert sections["problematic_instruments"]
        assert sections["recommendations"]
        assert any("zone-b" in line.lower() for line in sections["recurring_zones"])
        assert any(
            ("g-07" in line.lower() or "g-12" in line.lower())
            for line in sections["problematic_instruments"]
        )

    # Verify non-mock backend receives explicit map + reduce calls with system prompt
    calls: list[dict[str, str]] = []

    class _FakeLLMBackend:
        backend_name = "openai_compat"
        is_mock = False

        def complete(self, system_prompt: str, prompt: str) -> ChatReply:
            payload = json.loads(prompt)
            calls.append({"task": payload["task"], "system_prompt": system_prompt})
            if payload["task"] == "map":
                sid = payload["source_ids"][0]
                return ChatReply(text=f"- Выжимка по отчёту [{sid}]", finish_reason="stop")
            return ChatReply(
                text=(
                    "## 1. Критичные инциденты\n- FIRE_SMOKE [S3]\n\n"
                    "## 2. Повторяющиеся зоны нарушений\n- zone-B [S1][S2]\n\n"
                    "## 3. Проблемные приборы КИПиА\n- g-12 REJECTED_RATE [S2][S3]\n\n"
                    "## 4. Рекомендации на следующую смену\n- Проверить zone-B и g-12 [S1][S2][S3]"
                ),
                finish_reason="stop",
            )

    units = [
        {"source_id": f"S{i}", "document_id": r["id"], "text": r["text"], "metadata": {}}
        for i, r in enumerate(SHIFT_REPORTS_RU_EN, 1)
    ]
    mr_out = run_map_reduce_summary(units, _FakeLLMBackend())
    assert [c["task"] for c in calls] == ["map", "map", "map", "map", "reduce"]
    assert all("Map-Reduce" in c["system_prompt"] for c in calls)
    assert mr_out["report_count"] == 4
    assert len(mr_out["sections"]["critical_incidents"]) == 1
    assert len(mr_out["sections"]["recommendations"]) == 1
    pipeline.close()


def test_generate_all_3_docx_templates_with_crop_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_BACKEND", "mock")
    db_path = tmp_path / "incidents.db"
    _seed_incidents_db(db_path)
    pipeline = _make_pipeline(tmp_path, db_path=db_path)
    reg_file = pipeline.settings.document_root / "reglament_tb.md"
    reg_file.write_text(
        "# Регламент ОТ и ТБ\nНахождение без защитной каски (NO_HELMET) запрещено. "
        "При FIRE_SMOKE включить вентиляцию.",
        encoding="utf-8",
    )
    reg_doc = pipeline.ingest_path("reglament_tb.md")
    crop_dir = pipeline.settings.document_root / "crops"
    crop_dir.mkdir()
    monkeypatch.setenv("CROP_ROOT", str(crop_dir))
    crop_png = _create_dummy_crop_png(crop_dir / "anonymized_crop.png")

    indexer = IncidentIndexer(db_path, pipeline)
    app = create_app(pipeline=pipeline, incident_indexer=indexer)

    with TestClient(app) as client:
        # 1) safety_incident_act with PNG crop and binary docx response
        act_resp = client.post(
            "/api/v1/rag/generate-report",
            json={
                "document_ids": [reg_doc.document_id],
                "event_ids": [INCIDENT_2_ID, INCIDENT_3_ID],
                "instructions": "Оформить акт нарушения ОТ и ТБ по инцидентам смены",
                "template_type": "safety_incident_act",
                "crop_path": str(crop_png),
                "response_format": "docx",
                "metadata": {"facility": "Цех №2", "shift_name": "Смена А"},
            },
        )
        assert act_resp.status_code == 200
        assert (
            act_resp.headers["content-type"]
            == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        assert act_resp.headers.get("x-crop-embedded") == "true"

        act_doc = Document(io.BytesIO(act_resp.content))
        act_text = _extract_docx_all_text(act_doc)
        assert "АКТ ФИКСАЦИИ НАРУШЕНИЯ ТРЕБОВАНИЙ ОТ И ТБ" in act_text
        assert INCIDENT_2_ID in act_text
        assert "{{" not in act_text
        assert len(act_doc.inline_shapes) >= 1
        assert len(act_doc.tables[1].rows) >= 3  # header + 2 incidents

        with zipfile.ZipFile(io.BytesIO(act_resp.content)) as zf:
            media_files = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert media_files

        # 2) shift_supervisor_report (JSON + GET download)
        shift_resp = client.post(
            "/api/v1/rag/generate-report",
            json={
                "event_ids": [INCIDENT_1_ID, INCIDENT_2_ID],
                "instructions": "Сменный рапорт начальника смены",
                "template_type": "shift_supervisor_report",
            },
        )
        assert shift_resp.status_code == 200
        shift_data = shift_resp.json()
        assert shift_data["refused"] is False
        assert shift_data["template_type"] == "shift_supervisor_report"
        assert shift_data["anchor_guard_passed"], shift_data["anchor_violations"]
        assert Path(shift_data["docx_path"]).is_file()
        assert not Path(shift_data["docx_path"]).is_relative_to(pipeline.settings.document_root)
        assert client.post("/ingest", json={"path": shift_data["docx_path"]}).status_code == 422
        assert shift_data["download_url"].startswith("/api/v1/rag/reports/")

        dl_resp = client.get(shift_data["download_url"])
        assert dl_resp.status_code == 200
        shift_doc = Document(io.BytesIO(dl_resp.content))
        shift_text = _extract_docx_all_text(shift_doc)
        assert "СМЕННЫЙ РАПОРТ НАЧАЛЬНИКА СМЕНЫ" in shift_text
        assert INCIDENT_1_ID in shift_text
        assert "{{" not in shift_text
        assert len(shift_doc.tables[2].rows) >= 3  # header + 2 incidents

        # 3) period_summary_report from 4 shift reports (binary docx)
        period_resp = client.post(
            "/api/v1/rag/generate-report",
            json={
                "reports": SHIFT_REPORTS_RU_EN,
                "instructions": "Сформировать сводный отчёт за период",
                "template_type": "period_summary_report",
                "response_format": "docx",
                "metadata": {"period_label": "14–17 декабря 2026"},
            },
        )
        assert period_resp.status_code == 200
        period_doc = Document(io.BytesIO(period_resp.content))
        period_text = _extract_docx_all_text(period_doc)
        assert "СВОДНЫЙ ОТЧЁТ ЗА ПЕРИОД" in period_text
        assert "zone-b" in period_text.lower()
        assert "g-12" in period_text.lower()
        assert "{{" not in period_text
        assert len(period_doc.tables[1].rows) >= 5  # header + 4 sources/rows
        assert len(period_doc.tables[2].rows) >= 5  # sources citation table

    pipeline.close()


def test_anchor_guard_on_final_drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import map_reduce
    from llm_backend import MockLLMBackend

    reports = [{"text": "Манометр g-07 показал 1.2 МПа.", "event_id": INCIDENT_1_ID}]
    bad = f"Инцидент {INCIDENT_2_ID}, давление 12 МПа [S1]"
    with _make_pipeline(tmp_path) as pipeline:
        assert pipeline.summarize_multi(reports=reports)["anchor_guard_passed"]
        monkeypatch.setattr(map_reduce, "_reduce_mock", lambda *args: (bad, {}))
        monkeypatch.setattr(MockLLMBackend, "generate_report", lambda *args: bad)
        for result in (pipeline.summarize_multi(reports=reports), pipeline.generate_report(reports=reports)):
            assert result["anchor_guard_passed"] is False
            assert {"12", INCIDENT_2_ID} <= set(result["anchor_violations"])
    monkeypatch.setenv("RAG_NLI_ANCHOR_GUARD", "false")
    with _make_pipeline(tmp_path) as pipeline:
        assert "anchor_guard_passed" not in pipeline.summarize_multi(reports=reports)


def test_relative_sqlite_crop_and_path_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docx_generator import DocxReportGenerator

    db = tmp_path / "incidents.db"
    _seed_incidents_db(db)
    root = tmp_path / "camera_storage"
    monkeypatch.setenv("CROP_ROOT", str(root))
    crop = root / "cam-02" / "a1b2c3d4.jpg"
    crop.parent.mkdir(parents=True)
    Image.new("RGB", (120, 80)).save(crop)
    outside = _create_dummy_crop_png(tmp_path / "other.png")
    generator = DocxReportGenerator()
    for path in (str(outside), "../other.png", "crops/../other.png", "cam-02/file.txt"):
        with pytest.raises(ValueError):
            generator.resolve_crop_path(path)
    assert generator.resolve_crop_path("cam-02/a1b2c3d4.jpg") == crop
    assert generator.resolve_crop_path("crops/cam-02/a1b2c3d4.jpg") == crop
    with _make_pipeline(tmp_path, db) as pipeline, TestClient(create_app(pipeline)) as client:
        result = client.post("/reports/generate", json={
            "event_ids": [INCIDENT_2_ID], "template_type": "safety_incident_act",
            "response_format": "docx",
        })
        assert result.status_code == 200
        assert result.headers["X-Crop-Embedded"] == "true"
        assert len(Document(io.BytesIO(result.content)).inline_shapes) == 1
