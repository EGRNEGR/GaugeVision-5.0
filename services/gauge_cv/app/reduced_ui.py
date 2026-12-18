"""
GaugeVision 5.0 (T-11) — Аварийный Reduced UI (`GET /reduced`).

Лёгкая автономная HTML-страница без внешних ресурсов и JS-фреймворков:
  - работает при слабой сети и отключённом JavaScript;
  - отображает показания приборов, статусы (VALID / STALE / CAMERA_SHIFTED / REJECTED_RATE / OCCLUDED)
    и диагностические коды;
  - содержит прямую кнопку скачивания ZIP-архива трудных кропов.
"""
from __future__ import annotations

import html
from typing import Any

DIAGNOSTIC_LEGEND: tuple[tuple[str, str, str], ...] = (
    ("VALID", "OK", "Достоверное показание"),
    ("STALE", "E-STALE", "Нет свежих достоверных показаний"),
    ("CAMERA_SHIFTED", "E-SHIFT", "Сдвиг или поворот камеры выше допуска"),
    ("REJECTED_RATE", "E-RATE", "Отсеян выброс скорости изменения показания"),
    ("OCCLUDED", "E-OCCL", "Перекрытие циферблата или шкалы"),
)

_STATUS_BADGE_CLASS: dict[str, str] = {
    "VALID": "ok",
    "STALE": "warn",
    "CAMERA_SHIFTED": "crit",
    "REJECTED_RATE": "warn",
    "OCCLUDED": "crit",
}


def classify_diagnostic_status(instrument: dict[str, Any]) -> tuple[str, str, str]:
    """Определяет (status, diag_code, explanation_ru) по снимку прибора."""
    rd = instrument.get("reading")
    if not isinstance(rd, dict):
        return ("STALE", "E-STALE", "Нет свежих достоверных показаний")

    event_type = str(rd.get("event_type") or "").upper()
    reason = str(rd.get("invalid_reason") or instrument.get("invalid_reason") or "").lower()
    valid = bool(rd.get("valid"))
    level = str(rd.get("level") or "").lower()
    meas_state = str(instrument.get("meas_state") or rd.get("meas_state") or "").lower()
    has_fresh = (
        instrument.get("has_fresh_reading")
        if "has_fresh_reading" in instrument
        else rd.get("has_fresh_reading")
    )

    if event_type == "CAMERA_SHIFTED" or reason == "camera_shifted":
        return ("CAMERA_SHIFTED", "E-SHIFT", "Сдвиг или поворот камеры выше допуска")
    if event_type == "REJECTED_RATE" or reason == "rejected_rate":
        return ("REJECTED_RATE", "E-RATE", "Отсеян выброс скорости изменения показания")
    if (
        event_type == "OCCLUDED"
        or reason in {"partial_occlusion", "occluded", "severe_glare", "unreadable_dial", "scale_not_visible"}
    ):
        return ("OCCLUDED", "E-OCCL", "Перекрытие циферблата или шкалы")
    if (
        meas_state in {"no_fresh_data", "no_data"}
        or not valid
        or level == "stale"
        or rd.get("value") is None
        or (has_fresh is False and meas_state != "hold")
    ):
        detail = f" ({reason or meas_state})" if (reason or meas_state) else ""
        return ("STALE", "E-STALE", f"Нет свежих достоверных показаний{detail}")
    return ("VALID", "OK", "Достоверное показание")


def apply_freshness_contract(
    inst_meta: dict[str, Any],
    states: dict[str, Any],
    rd: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Гарантирует контракт свежести: при STALE (`no_fresh_data`/`no_data`) обнуляет value и выставляет valid=False."""
    meas_state = str(states.get("meas_state") or "")
    if rd is None:
        return None, "STALE", meas_state or "no_data"

    updated = {**rd, **states}
    if meas_state in ("no_fresh_data", "no_data"):
        if updated.get("last_valid_value") is None and updated.get("value") is not None:
            updated["last_valid_value"] = updated["value"]
        updated["value"] = None
        updated["raw_value"] = None
        updated["valid"] = False
        updated["level"] = "stale"
        updated["invalid_reason"] = updated.get("invalid_reason") or meas_state
        updated["diagnostic_status"] = "STALE"
    else:
        diag_status, _, _ = classify_diagnostic_status({**inst_meta, **states, "reading": updated})
        updated["diagnostic_status"] = diag_status
        updated.setdefault("invalid_reason", None)
    return updated, str(updated["diagnostic_status"]), updated.get("invalid_reason")


def render_reduced_html(
    instruments: list[dict[str, Any]],
    *,
    hard_cases_count: int,
    hard_cases_max: int,
    fps: float,
    mqtt_queue_depth: int,
    generated_at: str,
) -> str:
    """Формирует компактный автономный HTML5-документ аварийного пульта."""
    rows_html: list[str] = []
    for inst in instruments:
        code = html.escape(str(inst.get("code") or inst.get("id") or "—"))
        name = html.escape(str(inst.get("name") or "Прибор"))
        unit = html.escape(str(inst.get("unit") or ""))
        rd = inst.get("reading") if isinstance(inst.get("reading"), dict) else {}
        val = rd.get("value")
        val_str = f"{val} {unit}".strip() if val is not None else "—"
        conf = rd.get("confidence")
        conf_str = f"{float(conf):.2f}" if conf is not None else "—"
        status, diag_code, explanation = classify_diagnostic_status(inst)
        badge_cls = _STATUS_BADGE_CLASS.get(status, "warn")
        rows_html.append(
            "<tr>"
            f"<td><code>{code}</code></td>"
            f"<td>{name}</td>"
            f"<td class=\"num\">{html.escape(val_str)}</td>"
            f"<td class=\"num\">{html.escape(conf_str)}</td>"
            f"<td><span class=\"badge {badge_cls}\">{html.escape(status)}</span></td>"
            f"<td><code>{html.escape(diag_code)}</code> — {html.escape(explanation)}</td>"
            "</tr>"
        )

    if not rows_html:
        rows_html.append(
            '<tr><td colspan="6" class="empty">Активные приборы не зарегистрированы</td></tr>'
        )

    legend_items = "".join(
        f"<li><span class=\"badge {_STATUS_BADGE_CLASS[st]}\">{html.escape(st)}</span> "
        f"<code>{html.escape(dc)}</code> — {html.escape(desc)}</li>"
        for st, dc, desc in DIAGNOSTIC_LEGEND
    )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5">
<title>GaugeVision 5.0 — Аварийный пульт (Reduced UI)</title>
<style>
:root{{color-scheme:dark;}}
body{{margin:0;padding:16px;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#0f172a;color:#e2e8f0;}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;border-bottom:1px solid #334155;padding-bottom:12px;margin-bottom:14px;}}
h1{{margin:0;font-size:18px;font-weight:600;color:#f8fafc;}}
.meta{{font-size:12px;color:#94a3b8;}}
.actions{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}}
.btn{{display:inline-block;padding:8px 14px;border-radius:6px;background:#0284c7;color:#fff;text-decoration:none;font-weight:600;font-size:13px;}}
.btn.sec{{background:#1e293b;border:1px solid #475569;color:#e2e8f0;}}
.stats{{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:14px;}}
.stat{{background:#1e293b;border:1px solid #334155;border-radius:6px;padding:8px 12px;min-width:140px;}}
.stat .k{{font-size:11px;color:#94a3b8;text-transform:uppercase;}}
.stat .v{{font-size:16px;font-weight:600;color:#f8fafc;}}
table{{width:100%;border-collapse:collapse;background:#1e293b;border:1px solid #334155;}}
th,td{{padding:8px 10px;border-bottom:1px solid #334155;text-align:left;vertical-align:middle;}}
th{{background:#0f172a;color:#cbd5e1;font-size:12px;text-transform:uppercase;}}
td.num{{font-variant-numeric:tabular-nums;font-weight:600;}}
td.empty{{text-align:center;color:#94a3b8;padding:18px;}}
.badge{{display:inline-block;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:700;}}
.badge.ok{{background:#14532d;color:#86efac;}}
.badge.warn{{background:#78350f;color:#fde68a;}}
.badge.crit{{background:#7f1d1d;color:#fca5a5;}}
.legend{{margin-top:16px;padding:12px;background:#1e293b;border:1px solid #334155;border-radius:6px;}}
.legend h2{{margin:0 0 8px 0;font-size:13px;color:#cbd5e1;}}
.legend ul{{margin:0;padding-left:18px;display:grid;gap:6px;}}
code{{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#bae6fd;}}
</style>
</head>
<body>
<header>
  <div>
    <h1>GaugeVision 5.0 — Аварийный Reduced UI</h1>
    <div class="meta">Обновление каждые 5 с | Снимок: {html.escape(generated_at)}</div>
  </div>
  <div class="actions">
    <a class="btn" href="/api/v1/hard-cases/export.zip" download="hard_cases.zip">Скачать трудные кропы (ZIP)</a>
    <a class="btn sec" href="/metrics">Prometheus /metrics</a>
  </div>
</header>
<section class="stats">
  <div class="stat"><div class="k">Приборов</div><div class="v">{len(instruments)}</div></div>
  <div class="stat"><div class="k">Средний FPS</div><div class="v">{fps:.2f}</div></div>
  <div class="stat"><div class="k">Очередь MQTT</div><div class="v">{mqtt_queue_depth}</div></div>
  <div class="stat"><div class="k">Трудные кропы</div><div class="v">{hard_cases_count} / {hard_cases_max}</div></div>
</section>
<table>
  <thead>
    <tr>
      <th>Код</th>
      <th>Прибор</th>
      <th>Показание</th>
      <th>Уверенность</th>
      <th>Статус</th>
      <th>Диагностика</th>
    </tr>
  </thead>
  <tbody>
    {"".join(rows_html)}
  </tbody>
</table>
<section class="legend">
  <h2>Коды диагностики</h2>
  <ul>{legend_items}</ul>
</section>
</body>
</html>
"""
