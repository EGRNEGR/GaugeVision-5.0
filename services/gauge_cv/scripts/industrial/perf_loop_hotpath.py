"""PERF-01: cost of the per-frame work that app.main runs *inside the asyncio event loop*.

_process_loop calls FrameQualityAnalyzer.analyze() on every processed frame and
_sleep_with_motion_wakeup calls AdaptiveFpsController.check_motion_wakeup() ~8 Hz per camera
in eco_idle, both on the loop thread (not in the executor). Their latency multiplied by
the number of cameras is event-loop time unavailable to Modbus/MQTT/WS/HTTP.

Frames: distinct synthetic gauge renders (stream_manager.render_gauge_frame) with sensor noise,
one per iteration (no repeated frame). Usage: python perf_loop_hotpath.py [--n 300] [--json out]
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from app.stream_manager import AdaptiveFpsController, FrameQualityAnalyzer, render_gauge_frame  # noqa: E402


def _pct(xs, q):
    return float(np.percentile(np.asarray(xs), q)) if xs else None


def _frames(n, w, h, seed=0):
    rng = np.random.default_rng(seed)
    base = [render_gauge_frame(code="P", name="p", unit="MPa", value=float(v), v_min=0, v_max=16,
                               width=w, height=h) for v in np.linspace(1, 15, 12)]
    out = []
    for i in range(n):
        f = base[i % len(base)].astype(np.int16) + rng.integers(-3, 4, (h, w, 3), dtype=np.int16)
        out.append(np.clip(f, 0, 255).astype(np.uint8))
    return out


def bench(n, w, h):
    frames = _frames(n, w, h)
    qa = FrameQualityAnalyzer()
    ad = AdaptiveFpsController()
    t_qa, t_mo = [], []
    reports = []
    for f in frames:
        t0 = time.perf_counter()
        rep = qa.analyze(f, stream_online=True)
        t_qa.append((time.perf_counter() - t0) * 1000)
        reports.append(rep.to_dict())
        t0 = time.perf_counter()
        ad.check_motion_wakeup(f)
        t_mo.append((time.perf_counter() - t0) * 1000)
    return {
        "frame": f"{w}x{h}", "n": n,
        "quality_analyze_ms": {"p50": _pct(t_qa, 50), "p95": _pct(t_qa, 95), "p99": _pct(t_qa, 99)},
        "motion_wakeup_ms": {"p50": _pct(t_mo, 50), "p95": _pct(t_mo, 95), "p99": _pct(t_mo, 99)},
        "health_counts": {s: sum(1 for r in reports if r["health_status"] == s) for s in ("ONLINE", "DEGRADED", "OFFLINE")},
        "flags_digest": [(r["frozen"], r["low_light"], r["glare"], r["steam_occlusion"], r["partial_occlusion"],
                          round(r["mean_luma"], 1), round(r["sharpness"], 0)) for r in reports[:5]],
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--json")
    a = ap.parse_args()
    cv2.setNumThreads(cv2.getNumThreads())
    res = {"host": platform.processor(), "cpu_count": os.cpu_count(), "cv2": cv2.__version__,
           "cv2_threads": cv2.getNumThreads(), "results": [bench(a.n, w, h) for (w, h) in
                                                          ((640, 480), (1280, 720), (1920, 1080))]}
    txt = json.dumps(res, ensure_ascii=False, indent=1)
    if a.json:
        Path(a.json).write_text(txt, encoding="utf-8")
    print(txt)
