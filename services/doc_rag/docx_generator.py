"""Corporate .docx report generator for GaugeVision 5.0 doc_rag."""

from __future__ import annotations

import io
import re
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from templates.build_templates import TEMPLATE_FILENAMES, TEMPLATES_DIR, ensure_templates

TemplateType = Literal[
    "safety_incident_act",
    "shift_supervisor_report",
    "period_summary_report",
]

_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
_BORDER_COLOR = "CBD5E1"


class IncidentRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: str
    timestamp: str = ""
    source: str = ""
    camera_id: str = ""
    event_type: str = ""
    severity: str = ""
    status: str = ""
    confidence: float | None = None
    details: str = ""
    zone_or_instrument: str = ""
    source_id: str = ""


class DocxReportPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    template_type: TemplateType
    document_number: str = ""
    generated_at: str = ""
    facility: str = "Производственный участок GaugeVision 5.0"
    shift_name: str = "Текущая смена"
    supervisor_name: str = "Дежурный начальник смены"
    period_label: str = "Отчётный период"
    report_count: int = 1
    narrative_text: str = ""
    recommendations_text: str = ""
    critical_incidents_text: str = ""
    recurring_zones_text: str = ""
    problematic_instruments_text: str = ""
    incidents: list[IncidentRow] = Field(default_factory=list)
    sources: list[dict[str, Any]] = Field(default_factory=list)
    crop_path: str | None = None
    crop_caption: str = ""


class GeneratedDocxReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_type: TemplateType
    file_path: Path
    filename: str
    size_bytes: int
    crop_embedded: bool
    content_bytes: bytes


def _set_cell_margins(cell, top: int = 60, bottom: int = 60, left: int = 100, right: int = 100) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _set_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        return
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'<w:top w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f'<w:left w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f'<w:bottom w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f'<w:right w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="{_BORDER_COLOR}"/>'
        f"</w:tblBorders>"
    )
    tbl_pr.append(borders)


def _replace_paragraph_tokens(paragraph, mapping: dict[str, str]) -> None:
    text = paragraph.text
    if "{{" not in text:
        return
    replaced = text
    for key, val in mapping.items():
        token = f"{{{{{key}}}}}"
        if token in replaced:
            replaced = replaced.replace(token, val)
    replaced = _PLACEHOLDER_RE.sub("", replaced)
    if replaced == text:
        return
    if paragraph.runs:
        paragraph.runs[0].text = replaced
        for extra in paragraph.runs[1:]:
            extra.text = ""
    else:
        paragraph.add_run(replaced)


def _append_table_rows(table, rows: list[list[str]]) -> None:
    _set_table_borders(table)
    for values in rows:
        row_cells = table.add_row().cells
        for idx, value in enumerate(values[: len(row_cells)]):
            cell = row_cells[idx]
            _set_cell_margins(cell)
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            run = p.add_run(value)
            run.font.name = "Calibri"
            run.font.size = Pt(9)


def _iter_all_paragraphs(doc: Document):
    yield from doc.paragraphs
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from cell.paragraphs


class DocxReportGenerator:
    """Renders populated .docx reports from the 3 corporate templates."""

    def __init__(
        self,
        *,
        templates_dir: Path | None = None,
        document_root: Path | None = None,
    ) -> None:
        self.templates_dir = templates_dir or TEMPLATES_DIR
        self.document_root = document_root or Path(os.getenv("RAG_DOCUMENT_ROOT") or "data/documents")
        self.crop_root = Path(os.getenv("CROP_ROOT") or self.document_root / "crops").resolve()

    def resolve_crop_path(self, crop_path: str | None) -> Path | None:
        """Accept gateway paths and legacy crops/... only inside the configured root."""
        if not crop_path or not crop_path.strip():
            return None
        candidate = Path(crop_path.strip())
        if ".." in candidate.parts:
            raise ValueError("Parent segments are forbidden in crop_path")
        if not candidate.is_absolute() and candidate.parts[:1] == ("crops",):
            candidate = Path(*candidate.parts[1:])
        path = self.crop_root / candidate
        if not path.is_relative_to(self.crop_root):
            raise ValueError("crop_path escapes CROP_ROOT")
        resolved = path.resolve()
        if not resolved.is_relative_to(self.crop_root):
            raise ValueError("crop_path escapes CROP_ROOT")
        if resolved.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            raise ValueError("Expected a JPEG or PNG crop")
        return resolved if resolved.is_file() else None

    @staticmethod
    def _is_valid_image(path: Path) -> bool:
        try:
            with Image.open(path) as img:
                img.verify()
            return True
        except Exception:
            return False

    def _embed_crop_image(
        self,
        doc: Document,
        crop_path: str | None,
        caption: str,
    ) -> bool:
        resolved = self.resolve_crop_path(crop_path)
        valid = resolved is not None and self._is_valid_image(resolved)
        embedded = False
        for paragraph in _iter_all_paragraphs(doc):
            if "{{CROP_IMAGE}}" in paragraph.text:
                for run in paragraph.runs:
                    run.text = ""
                if valid and resolved is not None:
                    run = paragraph.runs[0] if paragraph.runs else paragraph.add_run()
                    run.add_picture(str(resolved), width=Inches(4.8))
                    embedded = True
                else:
                    msg = "Фотофиксация не приложена."
                    if paragraph.runs:
                        paragraph.runs[0].text = msg
                    else:
                        paragraph.add_run(msg)
            elif "{{CROP_CAPTION}}" in paragraph.text:
                cap_text = (
                    caption
                    if caption
                    else (
                        f"Обезличенный кадр: {resolved.name}"
                        if valid and resolved is not None
                        else "Кадр с камеры не передан."
                    )
                )
                _replace_paragraph_tokens(paragraph, {"CROP_CAPTION": cap_text})
        return embedded

    def _build_token_map(self, payload: DocxReportPayload) -> dict[str, str]:
        now_utc = payload.generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc_num = payload.document_number or f"GV-{uuid4().hex[:8].upper()}"
        primary = payload.incidents[0] if payload.incidents else None
        total_inc = len(payload.incidents)
        critical_cnt = sum(1 for i in payload.incidents if i.severity.lower() == "critical")
        warning_cnt = sum(1 for i in payload.incidents if i.severity.lower() == "warning")
        gauge_cnt = sum(1 for i in payload.incidents if i.source == "gauge_cv")
        safety_cnt = sum(1 for i in payload.incidents if i.source == "safety_cv")

        conf_str = (
            f"{primary.confidence:.2f}"
            if primary is not None and primary.confidence is not None
            else "—"
        )
        return {
            "DOCUMENT_NUMBER": doc_num,
            "GENERATED_AT": now_utc,
            "FACILITY": payload.facility,
            "SHIFT_NAME": payload.shift_name,
            "SUPERVISOR_NAME": payload.supervisor_name,
            "PERIOD_LABEL": payload.period_label,
            "REPORT_COUNT": str(payload.report_count),
            "PRIMARY_INCIDENT_ID": primary.event_id if primary else "Не указан",
            "CAMERA_ID": primary.camera_id if primary else "—",
            "EVENT_TYPE": primary.event_type if primary else "—",
            "SEVERITY": primary.severity if primary else "—",
            "STATUS": primary.status if primary else "—",
            "CONFIDENCE": conf_str,
            "TOTAL_INCIDENTS": str(total_inc),
            "CRITICAL_COUNT": str(critical_cnt),
            "WARNING_COUNT": str(warning_cnt),
            "GAUGE_COUNT": str(gauge_cnt),
            "SAFETY_COUNT": str(safety_cnt),
            "ANALYSIS_TEXT": payload.narrative_text or "Данные анализа сформированы по источникам.",
            "EXECUTIVE_SUMMARY": payload.narrative_text or "Сводка сформирована по данным смены.",
            "MEASURES_TEXT": payload.recommendations_text or "Продолжить штатный контроль параметров.",
            "RECOMMENDATIONS_TEXT": payload.recommendations_text or "Усилить контроль критичных зон и приборов.",
            "CRITICAL_INCIDENTS_TEXT": payload.critical_incidents_text or "Критичные инциденты не зафиксированы.",
            "RECURRING_ZONES_TEXT": payload.recurring_zones_text or "Повторяющиеся зоны нарушений не выявлены.",
            "PROBLEMATIC_INSTRUMENTS_TEXT": payload.problematic_instruments_text or "Проблемные приборы КИПиА не выявлены.",
        }

    def _populate_tables(self, doc: Document, payload: DocxReportPayload) -> None:
        incident_rows: list[IncidentRow] = list(payload.incidents)
        if not incident_rows and payload.sources:
            for idx, src in enumerate(payload.sources, 1):
                incident_rows.append(
                    IncidentRow(
                        event_id=str(src.get("incident_id") or src.get("document_id") or f"doc-{idx}"),
                        timestamp="—",
                        source=str(src.get("source") or "doc_rag"),
                        camera_id="—",
                        event_type="ДОКУМЕНТ / ФАКТ",
                        severity="info",
                        status="active",
                        details=str(src.get("text", ""))[:220],
                        zone_or_instrument="—",
                        source_id=str(src.get("source_id") or f"S{idx}"),
                    )
                )

        for table in doc.tables:
            headers = [cell.text.strip() for cell in table.rows[0].cells]
            if not headers:
                continue

            # 1) safety_incident_act violations table
            if "ID инцидента" in headers and "Тип нарушения" in headers:
                rows_to_add = [
                    [
                        str(idx),
                        inc.event_id,
                        inc.event_type or "—",
                        f"{inc.camera_id} / {inc.zone_or_instrument or '—'}",
                        inc.timestamp or "—",
                        f"{inc.severity} / {inc.status}",
                        f"{inc.details} [{inc.source_id}]".strip() if inc.source_id else inc.details,
                    ]
                    for idx, inc in enumerate(incident_rows, 1)
                ]
                _append_table_rows(table, rows_to_add)

            # 2) shift_supervisor_report incidents table
            elif "ID инцидента" in headers and "Источник" in headers:
                rows_to_add = [
                    [
                        str(idx),
                        inc.event_id,
                        inc.source or "—",
                        inc.event_type or "—",
                        inc.zone_or_instrument or inc.camera_id or "—",
                        inc.severity or "—",
                        inc.status or "—",
                        inc.details,
                    ]
                    for idx, inc in enumerate(incident_rows, 1)
                ]
                _append_table_rows(table, rows_to_add)

            # 3) period_summary_report findings table
            elif "Категория / Событие" in headers:
                rows_to_add = [
                    [
                        str(idx),
                        inc.event_type or "Событие смены",
                        inc.zone_or_instrument or inc.camera_id or "—",
                        inc.severity or "—",
                        f"{inc.event_id}: {inc.details}",
                    ]
                    for idx, inc in enumerate(incident_rows, 1)
                ]
                _append_table_rows(table, rows_to_add)

            # 4) period_summary_report sources table
            elif "Документ / ID инцидента" in headers:
                rows_to_add = [
                    [
                        str(src.get("source_id") or f"S{idx}"),
                        str(src.get("incident_id") or src.get("document_id") or src.get("source") or "—"),
                        str(src.get("text", "")).replace("\n", " ")[:200],
                    ]
                    for idx, src in enumerate(payload.sources, 1)
                ]
                _append_table_rows(table, rows_to_add)

    def render(
        self,
        payload: DocxReportPayload,
        *,
        output_dir: Path,
        filename: str | None = None,
    ) -> GeneratedDocxReport:
        """Render the selected .docx template, save to output_dir, and return bytes + metadata."""
        template_map = ensure_templates(self.templates_dir)
        template_path = template_map.get(payload.template_type)
        if template_path is None or not template_path.is_file():
            raise ValueError(f"Unknown or missing template_type: {payload.template_type}")

        doc = Document(str(template_path))
        crop_embedded = self._embed_crop_image(doc, payload.crop_path, payload.crop_caption)
        tokens = self._build_token_map(payload)

        for paragraph in _iter_all_paragraphs(doc):
            _replace_paragraph_tokens(paragraph, tokens)

        self._populate_tables(doc, payload)

        output_dir.mkdir(parents=True, exist_ok=True)
        out_name = filename or f"{payload.template_type}_{uuid4().hex[:8]}.docx"
        if not out_name.endswith(".docx"):
            out_name += ".docx"
        out_path = output_dir / out_name

        buffer = io.BytesIO()
        doc.save(buffer)
        content_bytes = buffer.getvalue()
        out_path.write_bytes(content_bytes)

        return GeneratedDocxReport(
            template_type=payload.template_type,
            file_path=out_path,
            filename=out_name,
            size_bytes=len(content_bytes),
            crop_embedded=crop_embedded,
            content_bytes=content_bytes,
        )


__all__ = [
    "DocxReportGenerator",
    "DocxReportPayload",
    "GeneratedDocxReport",
    "IncidentRow",
    "TEMPLATE_FILENAMES",
    "TemplateType",
]
