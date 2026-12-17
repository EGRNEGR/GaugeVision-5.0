"""Сводная таблица «три варианта в одном»: среднее по сериям профиля (legacy: 2 серии; precision: 1 серия)."""
import json
import statistics
import sys
from pathlib import Path

out = Path(__file__).parent / "out"
PROFILES = {"legacy": ["legacy", "legacy_r2"], "precision": ["precision_r1"]}
VARS = [("v31", "3.1 (142f540)"), ("afa50ae", "afa50ae"), ("candidate", "кандидат")]


def runs(tag, v, cams):
    p = out / f"{tag}_{v}.json"
    if not p.exists():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    return next((r for r in d["runs"] if r["cameras"] == cams), None)


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.fmean(xs) if xs else None


def f(x, nd=1):
    return "—" if x is None else f"{x:.{nd}f}"


print("| Профиль | Камеры | Вариант | Отсчётов/с | Достоверных | Возраст p50 / p95, с | process_ms p50 / p95 / p99 | CPU, % ядра | RSS, МБ | Hough на отсчёт | Очередь max | Прогонов |")
print("|---|---:|---|---:|---:|---|---|---:|---:|---:|---:|---:|")
ratios = {}
for prof, tags in PROFILES.items():
    for cams in (1, 4, 8, 16, 32):
        for v, label in VARS:
            rs = [runs(t, v, cams) for t in tags]
            rs = [r for r in rs if r]
            if not rs:
                continue
            thr = mean([r["throughput_readings_per_s"] for r in rs])
            ratios[(prof, cams, v)] = thr
            print(f"| {prof} | {cams} | {label} | {f(thr)} | {f(mean([r['valid_share'] for r in rs]), 2)} | "
                  f"{f(mean([r['reading_age_s']['p50'] for r in rs]), 2)} / {f(mean([r['reading_age_s']['p95'] for r in rs]), 1)} | "
                  f"{f(mean([r['extra']['process_ms']['p50'] for r in rs]), 0)} / {f(mean([r['extra']['process_ms']['p95'] for r in rs]), 0)} / "
                  f"{f(mean([r['extra']['process_ms']['p99'] for r in rs]), 0)} | {f(mean([r['cpu_pct_of_one_core'] for r in rs]), 0)} | "
                  f"{f(mean([r['rss_max_mb'] for r in rs]), 0)} | {f(mean([r['extra']['hough_per_reading'] for r in rs]), 2)} | "
                  f"{f(mean([r['extra']['executor_queue']['max'] for r in rs]), 0)} | {len(rs)} |")
print()
print("| Профиль | Камеры | кандидат / 3.1 | кандидат / afa50ae | afa50ae / 3.1 |")
print("|---|---:|---:|---:|---:|")
for prof in PROFILES:
    for cams in (1, 4, 8, 16, 32):
        a, b, c = (ratios.get((prof, cams, v)) for v in ("v31", "afa50ae", "candidate"))
        def r(x, y):
            return f"{x / y:.2f}" if x and y else "—"
        print(f"| {prof} | {cams} | {r(c, a)} | {r(c, b)} | {r(b, a)} |")
