"""Сводка результатов c2_bench_harness: таблицы по шагам и вариантам, отношения к базе 3.1, согласованность показаний."""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

out = Path(__file__).parent / "out"
series = sys.argv[1:]  # теги серий, например legacy r2 ... -> файлы <tag>_<variant>.json
variants = ["v31", "afa50ae", "candidate"]


def load(tag, v):
    p = out / f"{tag}_{v}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def row(run):
    e = run["extra"]
    return {"cams": run["cameras"], "thr": run["throughput_readings_per_s"], "valid": run["valid_share"],
            "age50": run["reading_age_s"]["p50"], "age95": run["reading_age_s"]["p95"],
            "p50": e["process_ms"]["p50"], "p95": e["process_ms"]["p95"], "p99": e["process_ms"]["p99"],
            "cpu": run["cpu_pct_of_one_core"], "rss": run["rss_max_mb"], "hough": e["hough_calls_in_window"],
            "hpr": e["hough_per_reading"], "q": e["executor_queue"]["max"], "skip": e["skipped_frame_share"],
            "lag95": run["loop_lag_ms"]["p95"] if isinstance(run["loop_lag_ms"], dict) else None}


lines = []
for tag in series:
    data = {v: load(tag, v) for v in variants}
    lines.append(f"### Серия `{tag}`")
    lines.append("")
    lines.append("| Камеры | Вариант | Отсчётов/с | Достоверных | Возраст p50/p95, с | process_ms p50/p95/p99 | CPU, % ядра | RSS, МБ | Hough в окне (на отсчёт) | Очередь max | Пропущено кадров |")
    lines.append("|---:|---|---:|---:|---|---|---:|---:|---|---:|---:|")
    for cams in (1, 4, 8, 16, 32):
        for v in variants:
            d = data[v]
            if not d:
                continue
            r = next((x for x in d["runs"] if x["cameras"] == cams), None)
            if not r:
                continue
            x = row(r)
            lines.append(f"| {cams} | {v} | {x['thr']} | {x['valid']} | {x['age50']}/{x['age95']} | {x['p50']}/{x['p95']}/{x['p99']} | "
                         f"{x['cpu']} | {x['rss']} | {x['hough']} ({x['hpr']}) | {x['q']} | {x['skip']} |")
    lines.append("")
# отношение пропускной способности к 3.1 по шагам: среднее по сериям
lines.append("### Отношение пропускной способности к 3.1 (среднее по сериям одного профиля)")
lines.append("")
lines.append("| Камеры | afa50ae / 3.1 | кандидат / 3.1 | кандидат / afa50ae |")
lines.append("|---:|---:|---:|---:|")
for cams in (1, 4, 8, 16, 32):
    acc = {v: [] for v in variants}
    for tag in series:
        for v in variants:
            d = load(tag, v)
            if d:
                r = next((x for x in d["runs"] if x["cameras"] == cams), None)
                if r:
                    acc[v].append(r["throughput_readings_per_s"])
    m = {v: (statistics.fmean(a) if a else None) for v, a in acc.items()}
    def ratio(a, b):
        return f"{m[a] / m[b]:.2f}" if m[a] and m[b] else "—"
    lines.append(f"| {cams} | {ratio('afa50ae', 'v31')} | {ratio('candidate', 'v31')} | {ratio('candidate', 'afa50ae')} |")
print("\n".join(lines))
