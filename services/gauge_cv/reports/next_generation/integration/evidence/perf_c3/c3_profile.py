"""Цикл 3, IND-PERF-003, диагностика (только измерение, код приложения не меняется):
стоимость и происхождение вызовов cv2.HoughCircles в сервисном сценарии.
  python c3_profile.py --repo <код> --cams 16 --cv-threads 0|N --warmup 12 --window 30 --out x.json
Для каждого вызова: wall-время, CPU-время потока, вызывающая цепочка (3 кадра), размер входа; для detect_dial: время и
был ли найден bbox YOLO; доля вызовов _locate, запускающих детекцию.
"""
import argparse, json, os, sys, threading, time, statistics, collections
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--repo", required=True); ap.add_argument("--cams", type=int, default=16)
ap.add_argument("--cv-threads", type=int, default=0); ap.add_argument("--warmup", type=float, default=12.0)
ap.add_argument("--window", type=float, default=30.0); ap.add_argument("--profile", default="legacy")
ap.add_argument("--out", required=True)
a = ap.parse_args()
repo = Path(a.repo).resolve()
sys.path.insert(0, str(repo)); sys.path.insert(0, str(repo / "scripts" / "industrial"))
os.environ["GAUGEVISION_VISION_PROFILE"] = a.profile
import perf_scale_bench as pb
import cv2
if a.cv_threads:
    cv2.setNumThreads(a.cv_threads)
rec = {"hough": [], "detect": [], "locate": []}
lock = threading.Lock()
active = {"t": 0}
_orig = cv2.HoughCircles
def hc(img, *args, **kw):
    f = sys._getframe(1); chain = []
    for _ in range(3):
        if f is None: break
        chain.append(f.f_code.co_name); f = f.f_back
    t0, c0 = time.perf_counter(), time.thread_time()
    r = _orig(img, *args, **kw)
    d = (time.perf_counter() - t0, time.thread_time() - c0)
    with lock:
        rec["hough"].append((time.time(), d[0], d[1], "<".join(chain), tuple(img.shape)))
    return r
cv2.HoughCircles = hc
from fastapi.testclient import TestClient
from app import main as m, vision
_od = vision.detect_dial
def dd(frame):
    t0 = time.perf_counter(); bb = vision._yolo_gauge_bbox(frame); t1 = time.perf_counter()
    r = _od(frame); t2 = time.perf_counter()
    with lock:
        rec["detect"].append((time.time(), t2 - t0, t1 - t0, bb is not None, None if r is None else r.source))
    return r
vision.detect_dial = dd
_ol = vision.GaugePipeline._locate
def loc(self, frame, calib):
    n0 = len(rec["detect"]); mk = self._miss_streak; t0 = time.perf_counter()
    r = _ol(self, frame, calib)
    with lock:
        rec["locate"].append((time.time(), time.perf_counter() - t0, len(rec["detect"]) > n0, mk))
    return r
vision.GaugePipeline._locate = loc
names = pb.make_videos(a.cams)
info = {"cv2": cv2.__version__, "cv2_threads_before_run": cv2.getNumThreads(), "cv2_cpus": cv2.getNumberOfCPUs(),
        "env": {k: v for k, v in os.environ.items() if k.startswith(("OPENCV", "OMP", "MKL", "TORCH", "NUMEXPR"))},
        "parallel_line": [l.strip() for l in cv2.getBuildInformation().splitlines() if "Parallel framework" in l or "Parallel" in l][:3]}
try:
    import torch; info["torch_threads"] = torch.get_num_threads(); info["torch"] = torch.__version__
except Exception as e:
    info["torch_err"] = str(e)
with TestClient(m.app) as client:
    t_run0 = time.time()
    res = pb.run_n(client, m.service, a.cams, names, a.warmup, a.window)
    t_end = time.time(); w1 = t_end - 1.0; w0 = w1 - a.window
info["vision_workers"] = m.config.VISION_EXECUTOR_WORKERS
def inw(rows): return [r for r in rows if w0 <= r[0] <= w1]
H, D, L = inw(rec["hough"]), inw(rec["detect"]), inw(rec["locate"])
def q(v, p): s = sorted(v); return round(s[min(len(s) - 1, int(p * (len(s) - 1)))], 3) if s else None
chains = collections.Counter(h[3] for h in H)
out = {"args": vars(a), "info": info, "bench": res,
       "hough": {"n": len(H), "wall_s": {"mean": round(statistics.fmean([h[1] for h in H]), 3) if H else None, "p50": q([h[1] for h in H], .5), "p95": q([h[1] for h in H], .95), "sum": round(sum(h[1] for h in H), 1)},
                 "thread_cpu_s": {"mean": round(statistics.fmean([h[2] for h in H]), 3) if H else None, "p50": q([h[2] for h in H], .5), "sum": round(sum(h[2] for h in H), 1)},
                 "callers": chains.most_common(), "shapes": collections.Counter(str(h[4]) for h in H).most_common(3)},
       "detect": {"n": len(D), "wall_s_sum": round(sum(x[1] for x in D), 1), "yolo_s_sum": round(sum(x[2] for x in D), 1),
                  "yolo_bbox_found": sum(1 for x in D if x[3]), "sources": collections.Counter(str(x[4]) for x in D).most_common(),
                  "yolo_wall_p50": q([x[2] for x in D], .5)},
       "locate": {"n": len(L), "triggered_detect": sum(1 for x in L if x[2]), "triggered_with_miss_streak_ge3": sum(1 for x in L if x[2] and x[3] >= 3),
                  "wall_s_sum": round(sum(x[1] for x in L), 1)},
       "window_s": a.window, "vision_thread_capacity_s": a.window * info["vision_workers"]}
Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print(json.dumps({k: out[k] for k in ("hough", "detect", "locate")}, ensure_ascii=False))
print(json.dumps({k: res[k] for k in ("cameras", "throughput_readings_per_s", "valid_share")}))
