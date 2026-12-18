"""Map-Reduce multi-report summarization for GaugeVision 5.0 doc_rag."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence

from grounding import claim_anchors
from llm_backend import MockLLMBackend
from prompts import detect_language, load_prompt

_CRITICAL_RE = re.compile(
    r"\b(?:critical|FIRE_SMOKE|FALL_DETECTED|GAUGE_THRESHOLD_BREACH|HH|LL)\b|"
    r"(?:критич|авари|пожар|дым|задымлен|падени|превышен\w*\s+уставк)",
    re.I,
)
_ZONE_RE = re.compile(
    r"\b(?:zone[-_]?[A-Za-z0-9]+|cam[-_]\d+|участок\s*[№#]?\s*[A-Za-zА-Яа-я0-9_-]+|цех\s*[№#]?\s*[A-Za-zА-Яа-я0-9_-]+)\b",
    re.I,
)
_SAFETY_RE = re.compile(
    r"\b(?:NO_HELMET|NO_VEST|ZONE_INTRUSION|DROWSINESS_ALERT|FIRE_SMOKE)\b|"
    r"(?:каск|жилет|СИЗ|опасн\w*\s+зон|нарушен\w*\s+ТБ)",
    re.I,
)
_INSTRUMENT_RE = re.compile(
    r"\b(?:g-\d+|instrument_id=[A-Za-z0-9_-]+|GAUGE_STALE|REJECTED_RATE|OCCLUDED|CAMERA_SHIFTED|GAUGE_THRESHOLD_BREACH)\b|"
    r"(?:манометр\w*\s*[A-Za-z0-9_-]*|прибор\w*\s*[A-Za-z0-9_-]*|устаревш\w*\s+показан|дол\w*\s+брака|перекрыт\w*|сдвиг\w*\s+камер)",
    re.I,
)
_GAUGE_ID_RE = re.compile(r"\b(g-\d+)\b", re.I)
_ZONE_ID_RE = re.compile(r"\b(zone[-_]?[A-Za-z0-9]+|cam[-_]\d+)\b", re.I)
_INCIDENT_ID_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)


_NAMED_ID = re.compile(
    r"\b(?:event_id|incident_id|incident:|инцидент\s+№)\s*[:=#]?\s*([\w-]+)", re.I
)
_NUMBER = re.compile(r"(?<![\w.])[+-]?\d+(?:\.\d+)?(?!\w)")
_MEASUREMENT = re.compile(
    r"(?<![\w.])([+-]?\d+(?:\.\d+)?)\s*(МПа|кПа|Па|MPa|kPa|Pa|bar|бар|°[CС]|%)(?!\w)", re.I
)


def _anchors(text: str) -> set[str]:
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    text = _MEASUREMENT.sub(r"\1 \2", text)
    ids = {value.casefold() for value in _INCIDENT_ID_RE.findall(text) + _NAMED_ID.findall(text)}
    text = _INCIDENT_ID_RE.sub(" ", text)
    measurements = {f"{value} {unit.casefold()}" for value, unit in _MEASUREMENT.findall(text)}
    return ids | measurements | set(claim_anchors(text)) | set(_NUMBER.findall(text))


def check_anchors(text: str, units: Sequence[Mapping[str, Any]], enabled: bool) -> dict[str, Any]:
    """Check the final draft against original evidence, never intermediate summaries."""
    if not enabled:
        return {}
    evidence = set()
    for unit in units:
        meta = unit.get("metadata") or {}
        evidence.update(_anchors(str(unit["text"])))
        for value in (unit.get("incident_id"), meta.get("incident_id"), meta.get("event_id")):
            if value:
                evidence.add(str(value).casefold())
    # Section ordinals and source labels are layout, not measured values.
    draft = re.sub(r"(?m)^#{1,6}\s+[1-4]\.\s+", "", text)
    draft = re.sub(r"\[S\d+\]", "", draft)
    violations = sorted(_anchors(draft) - evidence)
    return {"anchor_guard_passed": not violations, "anchor_violations": violations}


def mark_violations(text: str, guard: Mapping[str, Any]) -> str:
    """Preserve the warning in DOCX and when gateway v1 projects away extra fields."""
    violations = guard.get("anchor_violations")
    if violations:
        return "Требуют сверки с источниками — " + ", ".join(violations) + ".\n\n" + text
    return text


def _split_sentences(text: str) -> list[str]:
    cleaned = re.sub(r"^Документ:[^\n]*\nРаздел:[^\n]*\n", "", text).strip()
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", cleaned) if p.strip()]
    return [p for p in parts if not p.startswith("#")] or parts


def _first_match_sentence(sentences: Sequence[str], pattern: re.Pattern[str]) -> str:
    for sent in sentences:
        if pattern.search(sent):
            return sent.rstrip(".")
    return ""


def _map_unit_mock(unit: Mapping[str, Any]) -> dict[str, Any]:
    sid = str(unit["source_id"])
    text = str(unit.get("text", ""))
    meta = unit.get("metadata") or {}
    sentences = _split_sentences(text)
    inc_id = unit.get("incident_id") or meta.get("incident_id")
    if not inc_id:
        m_inc = _INCIDENT_ID_RE.search(text)
        if m_inc:
            inc_id = m_inc.group(1)

    zones = sorted({m.group(1).lower() for m in _ZONE_ID_RE.finditer(text)})
    if meta.get("camera_id"):
        cam = str(meta["camera_id"]).lower()
        if cam not in zones:
            zones.append(cam)
    payload = meta.get("payload") if isinstance(meta.get("payload"), dict) else {}
    if payload.get("zone_id"):
        z = str(payload["zone_id"]).lower()
        if z not in zones:
            zones.append(z)

    instruments = sorted({m.group(1).lower() for m in _GAUGE_ID_RE.finditer(text)})
    if payload.get("instrument_id"):
        inst = str(payload["instrument_id"]).lower()
        if inst not in instruments:
            instruments.append(inst)

    critical_items: list[str] = []
    if meta.get("severity") == "critical" or _CRITICAL_RE.search(text):
        snippet = _first_match_sentence(sentences, _CRITICAL_RE) or (sentences[0] if sentences else text[:160])
        prefix = f"Инцидент {inc_id}: " if inc_id else ""
        critical_items.append(f"{prefix}{snippet} [{sid}]")

    zone_items: list[str] = []
    if zones or _SAFETY_RE.search(text):
        snippet = _first_match_sentence(sentences, _ZONE_RE) or _first_match_sentence(sentences, _SAFETY_RE)
        if not snippet and sentences:
            snippet = sentences[0]
        if snippet:
            zone_items.append(f"{snippet} [{sid}]")

    instrument_items: list[str] = []
    if instruments or _INSTRUMENT_RE.search(text) or meta.get("source") == "gauge_cv":
        snippet = _first_match_sentence(sentences, _INSTRUMENT_RE) or (sentences[0] if sentences else "")
        if snippet:
            instrument_items.append(f"{snippet} [{sid}]")

    return {
        "source_id": sid,
        "document_id": unit.get("document_id"),
        "incident_id": inc_id,
        "zones": zones,
        "instruments": instruments,
        "critical_items": critical_items,
        "zone_items": zone_items,
        "instrument_items": instrument_items,
        "summary_line": f"{sentences[0]} [{sid}]" if sentences else f"{text[:160]} [{sid}]",
    }


def _reduce_mock(mapped: Sequence[Mapping[str, Any]], lang: str) -> tuple[str, dict[str, list[str]]]:
    critical: list[str] = []
    seen_crit: set[str] = set()
    zone_counts: Counter[str] = Counter()
    zone_sids: dict[str, list[str]] = defaultdict(list)
    zone_notes: dict[str, list[str]] = defaultdict(list)
    inst_counts: Counter[str] = Counter()
    inst_sids: dict[str, list[str]] = defaultdict(list)
    inst_notes: list[str] = []
    seen_inst_notes: set[str] = set()

    for item in mapped:
        sid = str(item["source_id"])
        for c in item.get("critical_items", []):
            if c not in seen_crit:
                seen_crit.add(c)
                critical.append(c)
        for z in item.get("zones", []):
            zone_counts[z] += 1
            if sid not in zone_sids[z]:
                zone_sids[z].append(sid)
        for zn in item.get("zone_items", []):
            for z in item.get("zones", []) or ["general"]:
                if zn not in zone_notes[z]:
                    zone_notes[z].append(zn)
        for inst in item.get("instruments", []):
            inst_counts[inst] += 1
            if sid not in inst_sids[inst]:
                inst_sids[inst].append(sid)
        for inote in item.get("instrument_items", []):
            if inote not in seen_inst_notes:
                seen_inst_notes.add(inote)
                inst_notes.append(inote)

    if not critical and mapped:
        critical.append(str(mapped[0]["summary_line"]))

    recurring_zones: list[str] = []
    for zone, cnt in zone_counts.most_common():
        refs = "".join(f"[{s}]" for s in zone_sids[zone])
        if cnt >= 2:
            recurring_zones.append(
                f"Зона/камера {zone}: повторяющиеся нарушения {refs}."
                if lang == "ru"
                else f"Zone/camera {zone}: recurring violations {refs}."
            )
    if not recurring_zones:
        for zone, notes in zone_notes.items():
            recurring_zones.extend(notes[:2])
    if not recurring_zones and mapped:
        recurring_zones.append(str(mapped[0]["summary_line"]))

    problematic_instruments: list[str] = []
    for inst, cnt in inst_counts.most_common():
        refs = "".join(f"[{s}]" for s in inst_sids[inst])
        matching_note = next((n for n in inst_notes if inst in n.lower()), "")
        if matching_note:
            problematic_instruments.append(
                f"Прибор {inst}: {matching_note}"
                if lang == "ru"
                else f"Instrument {inst}: {matching_note}"
            )
        else:
            problematic_instruments.append(
                f"Прибор {inst}: зафиксированы отклонения {refs}."
                if lang == "ru"
                else f"Instrument {inst}: anomalies recorded {refs}."
            )
    for note in inst_notes:
        if not any(inst in note.lower() for inst in inst_counts):
            problematic_instruments.append(note)
    if not problematic_instruments and mapped:
        problematic_instruments.append(
            f"Нарушений работы приборов КИПиА не зафиксировано [{mapped[0]['source_id']}]."
            if lang == "ru"
            else f"No instrumentation anomalies reported [{mapped[0]['source_id']}]."
        )

    all_refs = "".join(f"[{m['source_id']}]" for m in mapped[:4])
    recommendations: list[str] = []
    if lang == "ru":
        if zone_counts:
            top_zone = zone_counts.most_common(1)[0][0]
            top_refs = "".join(f"[{s}]" for s in zone_sids[top_zone])
            recommendations.append(
                f"Провести внеплановый инструктаж по ОТ и ТБ и усилить контроль СИЗ в зоне {top_zone} {top_refs}."
            )
        if inst_counts:
            inst_list = ", ".join(k for k, _ in inst_counts.most_common(3))
            recommendations.append(
                f"Выполнить диагностику и поверку приборов КИПиА ({inst_list}), проверить уставки и качество видеопотока {all_refs}."
            )
        if critical:
            recommendations.append(
                f"Проверить отработку критичных инцидентов и подтвердить закрытие корректирующих мер до начала следующей смены {all_refs}."
            )
        if not recommendations:
            recommendations.append(f"Продолжить штатный мониторинг КИПиА и ОТ и ТБ {all_refs}.")
    else:
        if zone_counts:
            top_zone = zone_counts.most_common(1)[0][0]
            top_refs = "".join(f"[{s}]" for s in zone_sids[top_zone])
            recommendations.append(
                f"Conduct targeted HSE briefing and enforce PPE compliance in {top_zone} {top_refs}."
            )
        if inst_counts:
            inst_list = ", ".join(k for k, _ in inst_counts.most_common(3))
            recommendations.append(
                f"Inspect and recalibrate instrumentation ({inst_list}) and verify camera alignment {all_refs}."
            )
        if critical:
            recommendations.append(
                f"Verify closure of all critical incidents before next shift handoff {all_refs}."
            )
        if not recommendations:
            recommendations.append(f"Continue routine instrumentation and HSE monitoring {all_refs}.")

    sections = {
        "critical_incidents": critical,
        "recurring_zones": recurring_zones,
        "problematic_instruments": problematic_instruments,
        "recommendations": recommendations,
    }
    if lang == "en":
        headings = [
            ("## 1. Critical Incidents", critical),
            ("## 2. Recurring Violation Zones", recurring_zones),
            ("## 3. Problematic Instruments", problematic_instruments),
            ("## 4. Recommendations for Next Shift", recommendations),
        ]
    else:
        headings = [
            ("## 1. Критичные инциденты", critical),
            ("## 2. Повторяющиеся зоны нарушений", recurring_zones),
            ("## 3. Проблемные приборы КИПиА", problematic_instruments),
            ("## 4. Рекомендации на следующую смену", recommendations),
        ]

    blocks = []
    for title, items in headings:
        bullets = "\n".join(f"- {item}" for item in items)
        blocks.append(f"{title}\n{bullets}")
    return "\n\n".join(blocks), sections


def _parse_markdown_sections(markdown: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {
        "critical_incidents": [],
        "recurring_zones": [],
        "problematic_instruments": [],
        "recommendations": [],
    }
    current_key: str | None = None
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if line.startswith("#"):
            if "критич" in lower or "critical" in lower:
                current_key = "critical_incidents"
            elif "зон" in lower or "zone" in lower:
                current_key = "recurring_zones"
            elif "прибор" in lower or "instrument" in lower:
                current_key = "problematic_instruments"
            elif "рекоменд" in lower or "recommend" in lower:
                current_key = "recommendations"
            continue
        if current_key is not None:
            cleaned = re.sub(r"^[-*•]\s*", "", line)
            if cleaned:
                sections[current_key].append(cleaned)
    return sections


def run_map_reduce_summary(
    units: Sequence[Mapping[str, Any]],
    backend: Any,
    *,
    language: str = "auto",
) -> dict[str, Any]:
    """Execute 2-stage Map-Reduce summarization over 1..10 report/document units."""
    if not units:
        return {
            "summary": "",
            "sections": {
                "critical_incidents": [],
                "recurring_zones": [],
                "problematic_instruments": [],
                "recommendations": [],
            },
            "map_results": [],
            "report_count": 0,
        }

    combined_text = "\n".join(str(u.get("text", "")) for u in units)
    lang = detect_language(combined_text) if language == "auto" else language

    if isinstance(backend, MockLLMBackend):
        mapped = [_map_unit_mock(unit) for unit in units]
        summary_md, sections = _reduce_mock(mapped, lang)
        return {
            "summary": summary_md,
            "sections": sections,
            "map_results": mapped,
            "report_count": len(units),
        }

    sys_prompt = load_prompt("map_reduce_summary", lang)
    map_results: list[dict[str, Any]] = []
    for unit in units:
        sid = str(unit["source_id"])
        map_payload = json.dumps(
            {
                "task": "map",
                "report_id": unit.get("document_id"),
                "source_ids": [sid],
                "sources": {sid: unit},
            },
            ensure_ascii=False,
        )
        reply = backend.complete(sys_prompt, map_payload)
        map_results.append(
            {
                "source_id": sid,
                "document_id": unit.get("document_id"),
                "incident_id": unit.get("incident_id"),
                "summary_text": reply.text.strip(),
            }
        )

    reduce_payload = json.dumps(
        {
            "task": "reduce",
            "source_ids": [str(u["source_id"]) for u in units],
            "mapped_reports": map_results,
        },
        ensure_ascii=False,
    )
    final_reply = backend.complete(sys_prompt, reduce_payload)
    summary_md = final_reply.text.strip()
    sections = _parse_markdown_sections(summary_md)
    return {
        "summary": summary_md,
        "sections": sections,
        "map_results": map_results,
        "report_count": len(units),
    }


__all__ = ["run_map_reduce_summary"]
