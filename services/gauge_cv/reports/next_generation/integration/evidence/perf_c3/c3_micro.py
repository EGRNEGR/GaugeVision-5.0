"""Цикл 3: последовательный (без конкуренции) замер detect_dial на кадрах сервисного бенчмарка. Код приложения не меняется."""
import json, os, sys, time, collections
from pathlib import Path
repo = Path(sys.argv[1]).resolve(); out = sys.argv[2]
sys.path.insert(0, str(repo)); sys.path.insert(0, str(repo / "scripts" / "industrial"))
import perf_scale_bench as pb
import cv2
from app import vision
names = pb.make_videos(16)
vision.yolo_available()
rows = []
calls = []
_o = cv2.HoughCircles
def hc(img, *a, **k):
    t = time.perf_counter(); r = _o(img, *a, **k); calls.append(time.perf_counter() - t); return r
cv2.HoughCircles = hc
for nm in names:
    cap = cv2.VideoCapture(str(pb.TMP / "videos" / nm)); ok, fr = cap.read(); cap.release()
    gray = vision._prep_gray(fr)
    t0 = time.perf_counter(); ell = vision._select_dial_ellipse(vision._ellipse_candidates(gray)); t_ell = time.perf_counter() - t0
    t0 = time.perf_counter(); bb = vision._yolo_gauge_bbox(fr); t_y = time.perf_counter() - t0
    n0 = len(calls); t0 = time.perf_counter(); roi = vision.detect_dial(fr); t_d = time.perf_counter() - t0
    rows.append({"cam": nm, "ellipse_found": ell is not None, "yolo_bbox": bb is not None, "detect_s": round(t_d, 3),
                 "hough_calls": len(calls) - n0, "hough_s": round(sum(calls[n0:]), 3), "ellipse_cand_s": round(t_ell, 3),
                 "yolo_s": round(t_y, 3), "source": None if roi is None else roi.source})
print(json.dumps({"threads": cv2.getNumThreads(), "rows": rows,
  "summary": {"n": len(rows), "ellipse_found": sum(r["ellipse_found"] for r in rows), "yolo_bbox": sum(r["yolo_bbox"] for r in rows),
              "hough_calls": sum(r["hough_calls"] for r in rows), "hough_s_total": round(sum(r["hough_s"] for r in rows), 1),
              "detect_s_total": round(sum(r["detect_s"] for r in rows), 1),
              "sources": collections.Counter(str(r["source"]) for r in rows).most_common()}}, ensure_ascii=False, indent=1), file=open(out, "w", encoding="utf-8"))
print(open(out, encoding="utf-8").read()[-700:])
