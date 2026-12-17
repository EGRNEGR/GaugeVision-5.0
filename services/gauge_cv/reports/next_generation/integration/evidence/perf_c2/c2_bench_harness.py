"""
Цикл интеграции 2, IND-PERF-003: обвязка исходного сервисного бенчмарка Industrial (`scripts/industrial/perf_scale_bench.py`).

Исходные `make_videos` и `run_n` используются БЕЗ изменений (копия файла в `<repo>/scripts/industrial/`, SHA-256 пишется
в результат); обвязка только добавляет измерения: число вызовов cv2.HoughCircles за окно, p50/p95/p99 `process_ms`,
длину очереди vision-executor, долю пропущенных кадров, медианное показание и долю достоверных по каждой камере.

  python c2_bench_harness.py --repo <каталог кода> --label v31 --profile legacy --cams 1,4,8,16,32 --out out.json
Только CPU, БД и видео — во временном каталоге (gv_perf_*), репозиторий не изменяется (кроме data/.ultralytics при загрузке YOLO).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--repo", required=True)
ap.add_argument("--label", required=True)
ap.add_argument("--profile", default="legacy")
ap.add_argument("--cams", default="1,4,8,16,32")
ap.add_argument("--warmup", type=float, default=12.0)
ap.add_argument("--window", type=float, default=30.0)
ap.add_argument("--stop-after-unstable", action="store_true")
ap.add_argument("--out", required=True)
a = ap.parse_args()

repo = Path(a.repo).resolve()
sys.path.insert(0, str(repo))
sys.path.insert(0, str(repo / "scripts" / "industrial"))
os.environ["GAUGEVISION_VISION_PROFILE"] = a.profile

import perf_scale_bench as pb  # noqa: E402  (устанавливает окружение и временные каталоги)

import cv2  # noqa: E402

hough = {"n": 0}
_orig_hough = cv2.HoughCircles


def _counted(*args, **kw):
    hough["n"] += 1
    return _orig_hough(*args, **kw)


cv2.HoughCircles = _counted

from fastapi.testclient import TestClient  # noqa: E402

from app import main as m, vision  # noqa: E402

events: list[tuple[float, str, float, bool, float | None]] = []
_orig_on_reading = m.service._on_reading


def _wrapped(cam_id, cam, r, snap=None, source_id=None):
    events.append((time.time(), cam_id, float(r.process_ms), bool(r.valid),
                   None if r.ema_value is None else float(r.ema_value)))
    return _orig_on_reading(cam_id, cam, r, snap, source_id)


m.service._on_reading = _wrapped


def pct(vals, q):
    s = sorted(vals)
    return round(s[min(len(s) - 1, int(q * (len(s) - 1)))], 1) if s else None


def step(client, n, names):
    events.clear()
    samples: list[tuple[float, int, int]] = []
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            q = getattr(m.service.executor, "_work_queue", None)
            samples.append((time.time(), hough["n"], q.qsize() if q is not None else -1))
            time.sleep(0.25)

    t_start = time.time()
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    res = pb.run_n(client, m.service, n, names, a.warmup, a.window)
    stop.set()
    th.join(1.0)
    t_end = time.time()
    w1 = t_end - 1.0                    # run_n удаляет камеры и ждёт 1 с после окна
    w0 = w1 - a.window
    ev = [e for e in events if w0 <= e[0] <= w1]
    pm = [e[2] for e in ev]
    hs = [s for s in samples if w0 <= s[0] <= w1]
    per_cam: dict[str, dict] = {}
    names_by_id = {cid: c["name"] for cid, c in m.service.cameras.items()}
    for _, cid, _, ok, val in ev:
        d = per_cam.setdefault(cid, {"n": 0, "valid": 0, "values": []})
        d["n"] += 1
        d["valid"] += int(ok)
        if ok and val is not None:
            d["values"].append(val)
    pc = {}
    for cid, d in per_cam.items():
        pc[cid[:8]] = {"n": d["n"], "valid_share": round(d["valid"] / d["n"], 3) if d["n"] else None,
                       "median_value": round(statistics.median(d["values"]), 4) if d["values"] else None}
    expected_frames = n * 10.0 * a.window
    res.update({
        "extra": {
            "readings_in_window": len(ev),
            "skipped_frame_share": round(max(0.0, 1.0 - len(ev) / expected_frames), 3),
            "process_ms": {"p50": pct(pm, 0.5), "p95": pct(pm, 0.95), "p99": pct(pm, 0.99)},
            "hough_calls_in_window": (hs[-1][1] - hs[0][1]) if len(hs) > 1 else None,
            "hough_per_reading": round((hs[-1][1] - hs[0][1]) / len(ev), 2) if len(hs) > 1 and ev else None,
            "executor_queue": {"mean": round(statistics.fmean(s[2] for s in hs), 2) if hs else None,
                               "max": max((s[2] for s in hs), default=None)},
            "per_camera_sorted_by_name": [pc[k] for k in sorted(pc, key=lambda x: x)],
        }})
    return res


out = {"label": a.label, "repo": str(repo), "profile": vision.get_vision_profile(),
       "bench_script_sha256": hashlib.sha256((repo / "scripts/industrial/perf_scale_bench.py").read_bytes()).hexdigest(),
       "python": sys.version.split()[0], "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "runs": []}
ns = [int(x) for x in a.cams.split(",")]
names = pb.make_videos(max(ns))
with TestClient(m.app) as client:
    out["yolo"] = vision.yolo_available()
    out["yolo_device"] = vision.yolo_device()
    for n in ns:
        r = step(client, n, names)
        out["runs"].append(r)
        print(json.dumps({k: r[k] for k in ("cameras", "throughput_readings_per_s", "valid_share", "reading_age_s",
                                             "cpu_pct_of_one_core", "rss_max_mb")} | {"hough": r["extra"]["hough_calls_in_window"],
                                                                                       "proc": r["extra"]["process_ms"]},
                         ensure_ascii=False), flush=True)
        if a.stop_after_unstable and (r["reading_age_s"]["p95"] > 6.0 or r["readings_per_cam_per_s"]["min"] < 0.05):
            out["stopped_after_unstable_step"] = n
            break
Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print("saved", a.out)
