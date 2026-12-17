"""Generator script for the 3 corporate GaugeVision 5.0 .docx report templates."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

TEMPLATES_DIR = Path(__file__).resolve().parent

NAVY = RGBColor(0x1B, 0x36, 0x5D)
SLATE = RGBColor(0x47, 0x55, 0x69)
DARK = RGBColor(0x1E, 0x29, 0x3B)

HEADER_FILL = "EEF3F8"
BORDER_COLOR = "CBD5E1"

TEMPLATE_FILENAMES: dict[str, str] = {
    "safety_incident_act": "safety_incident_act.docx",
    "shift_supervisor_report": "shift_supervisor_report.docx",
    "period_summary_report": "period_summary_report.docx",
}


def _set_cell_shading(cell, hex_color: str) -> None:
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_cell_margins(cell, top: int = 80, bottom: int = 80, left: int = 120, right: int = 120) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _set_table_borders(table, color: str = BORDER_COLOR, size: str = "4") -> None:
    tbl_pr = table._tbl.tblPr
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'<w:top w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f'<w:left w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f'<w:bottom w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f'<w:right w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f'<w:insideH w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f'<w:insideV w:val="single" w:sz="{size}" w:space="0" w:color="{color}"/>'
        f"</w:tblBorders>"
    )
    tbl_pr.append(borders)


def _configure_document() -> Document:
    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(1.8)
        section.bottom_margin = Cm(1.8)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(1.6)
        footer_p = section.footer.paragraphs[0]
        footer_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        footer_run = footer_p.add_run("GaugeVision 5.0 — Система промышленного мониторинга КИПиА и ОТ и ТБ")
        footer_run.font.name = "Calibri"
        footer_run.font.size = Pt(8.5)
        footer_run.font.color.rgb = SLATE

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = DARK
    return doc


def _add_header_banner(doc: Document, title: str, subtitle: str) -> None:
    p_org = doc.add_paragraph()
    p_org.paragraph_format.space_after = Pt(2)
    r_org = p_org.add_run("GAUGEVISION 5.0 — ПРОМЫШЛЕННЫЙ МОНИТОРИНГ КИПиА И ОТ И ТБ")
    r_org.bold = True
    r_org.font.name = "Calibri"
    r_org.font.size = Pt(9)
    r_org.font.color.rgb = SLATE

    p_title = doc.add_paragraph()
    p_title.paragraph_format.space_after = Pt(4)
    r_title = p_title.add_run(title)
    r_title.bold = True
    r_title.font.name = "Calibri"
    r_title.font.size = Pt(16)
    r_title.font.color.rgb = NAVY

    p_sub = doc.add_paragraph()
    p_sub.paragraph_format.space_after = Pt(10)
    r_sub = p_sub.add_run(subtitle)
    r_sub.font.name = "Calibri"
    r_sub.font.size = Pt(10)
    r_sub.font.color.rgb = SLATE


def _add_section_heading(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(4)
    run = p.add_run(text)
    run.bold = True
    run.font.name = "Calibri"
    run.font.size = Pt(12)
    run.font.color.rgb = NAVY


def _add_kv_table(doc: Document, rows: Iterable[tuple[str, str]]) -> None:
    items = list(rows)
    table = doc.add_table(rows=len(items), cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(table)
    for row_idx, (label, placeholder) in enumerate(items):
        c0, c1 = table.rows[row_idx].cells
        _set_cell_shading(c0, HEADER_FILL)
        _set_cell_margins(c0)
        _set_cell_margins(c1)
        p0 = c0.paragraphs[0]
        p0.paragraph_format.space_after = Pt(0)
        r0 = p0.add_run(label)
        r0.bold = True
        r0.font.size = Pt(9.5)
        r0.font.color.rgb = NAVY

        p1 = c1.paragraphs[0]
        p1.paragraph_format.space_after = Pt(0)
        r1 = p1.add_run(placeholder)
        r1.font.size = Pt(9.5)
        r1.font.color.rgb = DARK


def _add_header_table(doc: Document, headers: Iterable[str]) -> None:
    cols = list(headers)
    table = doc.add_table(rows=1, cols=len(cols))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(table)
    for idx, heading in enumerate(cols):
        cell = table.rows[0].cells[idx]
        _set_cell_shading(cell, HEADER_FILL)
        _set_cell_margins(cell)
        p = cell.paragraphs[0]
        p.paragraph_format.space_after = Pt(0)
        r = p.add_run(heading)
        r.bold = True
        r.font.size = Pt(9)
        r.font.color.rgb = NAVY


def _add_signatures_table(doc: Document, roles: Iterable[str]) -> None:
    role_list = list(roles)
    table = doc.add_table(rows=len(role_list) + 1, cols=3)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(table)
    headers = ("Должность / Роль", "ФИО", "Подпись / Дата")
    for idx, h in enumerate(headers):
        cell = table.rows[0].cells[idx]
        _set_cell_shading(cell, HEADER_FILL)
        _set_cell_margins(cell)
        p = cell.paragraphs[0]
        p.paragraph_format.space_after = Pt(0)
        r = p.add_run(h)
        r.bold = True
        r.font.size = Pt(9)
        r.font.color.rgb = NAVY
    for row_idx, role in enumerate(role_list, start=1):
        c0, c1, c2 = table.rows[row_idx].cells
        _set_cell_margins(c0)
        _set_cell_margins(c1)
        _set_cell_margins(c2)
        c0.paragraphs[0].add_run(role).font.size = Pt(9.5)
        c1.paragraphs[0].add_run("______________________").font.size = Pt(9.5)
        c2.paragraphs[0].add_run("_____________ / «___» ______ 20__ г.").font.size = Pt(9)


def build_safety_incident_act(path: Path) -> Path:
    """Build `safety_incident_act.docx` — Акт фиксации нарушения требований ОТ и ТБ."""
    doc = _configure_document()
    _add_header_banner(
        doc,
        "АКТ ФИКСАЦИИ НАРУШЕНИЯ ТРЕБОВАНИЙ ОТ И ТБ",
        "Официальный документ регистрации инцидента промышленной безопасности и КИПиА",
    )
    _add_kv_table(
        doc,
        [
            ("Номер документа", "{{DOCUMENT_NUMBER}}"),
            ("Дата и время формирования (UTC)", "{{GENERATED_AT}}"),
            ("Объект / Подразделение", "{{FACILITY}}"),
            ("Смена", "{{SHIFT_NAME}}"),
            ("Основной ID инцидента (event_id)", "{{PRIMARY_INCIDENT_ID}}"),
            ("Камера (camera_id)", "{{CAMERA_ID}}"),
            ("Тип события (event_type)", "{{EVENT_TYPE}}"),
            ("Уровень критичности / Статус", "{{SEVERITY}} / {{STATUS}}"),
            ("Достоверность детектора", "{{CONFIDENCE}}"),
        ],
    )

    _add_section_heading(doc, "1. Таблица зафиксированных нарушений и отклонений")
    _add_header_table(
        doc,
        ["№", "ID инцидента", "Тип нарушения", "Камера / Зона", "Время (UTC)", "Критичность / Статус", "Описание и источник"],
    )

    _add_section_heading(doc, "2. Фотофиксация нарушения (обезличенный кроп с камеры)")
    p_img = doc.add_paragraph("{{CROP_IMAGE}}")
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap = doc.add_paragraph("{{CROP_CAPTION}}")
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if p_cap.runs:
        p_cap.runs[0].font.size = Pt(9)
        p_cap.runs[0].font.color.rgb = SLATE

    _add_section_heading(doc, "3. Выводы и нормативное обоснование")
    doc.add_paragraph("{{ANALYSIS_TEXT}}")

    _add_section_heading(doc, "4. Корректирующие меры и рекомендации")
    doc.add_paragraph("{{RECOMMENDATIONS_TEXT}}")

    _add_section_heading(doc, "5. Подписи ответственных лиц")
    _add_signatures_table(doc, ["Начальник смены", "Инженер по ОТ и ТБ", "Представитель участка"])

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def build_shift_supervisor_report(path: Path) -> Path:
    """Build `shift_supervisor_report.docx` — Сменный рапорт начальника смены."""
    doc = _configure_document()
    _add_header_banner(
        doc,
        "СМЕННЫЙ РАПОРТ НАЧАЛЬНИКА СМЕНЫ",
        "Оперативная сводка по состоянию приборов КИПиА и соблюдению требований ОТ и ТБ",
    )
    _add_kv_table(
        doc,
        [
            ("Номер рапорта", "{{DOCUMENT_NUMBER}}"),
            ("Дата формирования (UTC)", "{{GENERATED_AT}}"),
            ("Объект / Участок", "{{FACILITY}}"),
            ("Смена", "{{SHIFT_NAME}}"),
            ("Начальник смены", "{{SUPERVISOR_NAME}}"),
        ],
    )

    _add_section_heading(doc, "1. Ключевые показатели смены")
    _add_kv_table(
        doc,
        [
            ("Всего инцидентов", "{{TOTAL_INCIDENTS}}"),
            ("Критичные (critical)", "{{CRITICAL_COUNT}}"),
            ("Предупреждения (warning)", "{{WARNING_COUNT}}"),
            ("События КИПиА (gauge_cv)", "{{GAUGE_COUNT}}"),
            ("События ОТ и ТБ (safety_cv)", "{{SAFETY_COUNT}}"),
        ],
    )

    _add_section_heading(doc, "2. Сводка по КИПиА и промышленной безопасности (ТБ)")
    doc.add_paragraph("{{EXECUTIVE_SUMMARY}}")

    _add_section_heading(doc, "3. Реестр инцидентов смены")
    _add_header_table(
        doc,
        ["№", "ID инцидента", "Источник", "Тип события", "Камера / Прибор", "Критичность", "Статус", "Подробности"],
    )

    _add_section_heading(doc, "4. Принятые меры и задачи следующей смене")
    doc.add_paragraph("{{MEASURES_TEXT}}")

    _add_section_heading(doc, "5. Приложение: обезличенный кадр инцидента")
    p_img = doc.add_paragraph("{{CROP_IMAGE}}")
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap = doc.add_paragraph("{{CROP_CAPTION}}")
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if p_cap.runs:
        p_cap.runs[0].font.size = Pt(9)
        p_cap.runs[0].font.color.rgb = SLATE

    _add_section_heading(doc, "6. Приём и передача смены")
    _add_signatures_table(doc, ["Смену сдал (Начальник смены)", "Смену принял"])

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def build_period_summary_report(path: Path) -> Path:
    """Build `period_summary_report.docx` — Сводный отчёт за период."""
    doc = _configure_document()
    _add_header_banner(
        doc,
        "СВОДНЫЙ ОТЧЁТ ЗА ПЕРИОД",
        "Аналитическая агрегация сменных отчётов и инцидентов КИПиА / ОТ и ТБ (Map-Reduce)",
    )
    _add_kv_table(
        doc,
        [
            ("Номер отчёта", "{{DOCUMENT_NUMBER}}"),
            ("Дата формирования (UTC)", "{{GENERATED_AT}}"),
            ("Отчётный период", "{{PERIOD_LABEL}}"),
            ("Объединено сменных отчётов", "{{REPORT_COUNT}}"),
            ("Объект / Подразделение", "{{FACILITY}}"),
        ],
    )

    _add_section_heading(doc, "1. Критичные инциденты")
    doc.add_paragraph("{{CRITICAL_INCIDENTS_TEXT}}")

    _add_section_heading(doc, "2. Повторяющиеся зоны нарушений")
    doc.add_paragraph("{{RECURRING_ZONES_TEXT}}")

    _add_section_heading(doc, "3. Проблемные приборы КИПиА")
    doc.add_paragraph("{{PROBLEMATIC_INSTRUMENTS_TEXT}}")

    _add_section_heading(doc, "4. Рекомендации на следующую смену")
    doc.add_paragraph("{{RECOMMENDATIONS_TEXT}}")

    _add_section_heading(doc, "5. Сводная таблица инцидентов и наблюдений")
    _add_header_table(
        doc,
        ["№", "Категория / Событие", "Объект / Зона / Прибор", "Критичность / Частота", "Детали и цитаты"],
    )

    _add_section_heading(doc, "6. Использованные источники и цитаты")
    _add_header_table(
        doc,
        ["Источник", "Документ / ID инцидента", "Фрагмент"],
    )

    _add_section_heading(doc, "7. Фотофиксация (при наличии)")
    p_img = doc.add_paragraph("{{CROP_IMAGE}}")
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap = doc.add_paragraph("{{CROP_CAPTION}}")
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if p_cap.runs:
        p_cap.runs[0].font.size = Pt(9)
        p_cap.runs[0].font.color.rgb = SLATE

    _add_section_heading(doc, "8. Согласование отчёта")
    _add_signatures_table(doc, ["Составил (Инженер-аналитик)", "Согласовано (Руководитель производства)"])

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def build_all_templates(output_dir: Path | None = None) -> dict[str, Path]:
    """Generate all 3 corporate .docx templates and return their paths."""
    target_dir = output_dir or TEMPLATES_DIR
    return {
        "safety_incident_act": build_safety_incident_act(
            target_dir / TEMPLATE_FILENAMES["safety_incident_act"]
        ),
        "shift_supervisor_report": build_shift_supervisor_report(
            target_dir / TEMPLATE_FILENAMES["shift_supervisor_report"]
        ),
        "period_summary_report": build_period_summary_report(
            target_dir / TEMPLATE_FILENAMES["period_summary_report"]
        ),
    }


def ensure_templates(output_dir: Path | None = None) -> dict[str, Path]:
    """Ensure all 3 .docx templates exist on disk."""
    target_dir = output_dir or TEMPLATES_DIR
    paths = {key: target_dir / name for key, name in TEMPLATE_FILENAMES.items()}
    if not all(p.is_file() for p in paths.values()):
        return build_all_templates(target_dir)
    return paths


if __name__ == "__main__":
    generated = build_all_templates()
    for name, path in generated.items():
        print(f"Generated {name}: {path} ({path.stat().st_size} bytes)")
