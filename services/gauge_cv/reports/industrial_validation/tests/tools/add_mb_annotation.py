"""add.py qid "x0 y0 x1 y1|full" cvx cvy fvx fvy lvx lvy vmin vmax unit [note] [tags,comma] [direction]
Пересчёт координат вида annot_view.py (поле 34 px, max 900) в пиксели исходного изображения."""
import json
import os
from pathlib import Path
import re
import sys

import cv2

VALIDATION = Path(__file__).resolve().parents[2]
WORKSPACE = VALIDATION.parents[3]
CV_ROOT = Path(os.environ.get("GV_CV_ROOT", WORKSPACE.parent / "gv_cv_validation"))

a = sys.argv[1:]
qid, box = a[0], a[1]
if not re.fullmatch(r"[\w-]+", qid):
    raise SystemExit("Invalid image ID")
matches = sorted((CV_ROOT / "datasets/measurebench/export/img").glob(f"{qid}.*"))
if len(matches) != 1:
    raise SystemExit(f"Expected one image for {qid}, found {len(matches)}")
img = cv2.imread(str(matches[0]))
if img is None:
    raise SystemExit(f"Cannot read {matches[0]}")
h, w = img.shape[:2]
if box == "full":
    x0, y0, x1, y1 = 0, 0, w, h
else:
    x0, y0, x1, y1 = map(int, box.split())
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
k = 900 / max(x1 - x0, y1 - y0)
conv = lambda vx, vy: [round(x0 + (float(vx) - 34) / k, 1), round(y0 + (float(vy) - 34) / k, 1)]
c, f, l = conv(a[2], a[3]), conv(a[4], a[5]), conv(a[6], a[7])
item = dict(center=c, first=f, last=l, v_min=float(a[8]), v_max=float(a[9]), unit=a[10])
if len(a) > 11 and a[11]: item["note"] = a[11]
if len(a) > 12 and a[12]: item["tags"] = a[12].split(",")
if len(a) > 13 and a[13]: item["direction"] = a[13]
p = Path(os.environ.get("GV_CV_CALIBRATION", CV_ROOT / "cvwork/annot/mb_calibration.local.json"))
source = p if p.exists() else VALIDATION / "data/mb_calibration.json"
if p.resolve() == (VALIDATION / "data/mb_calibration.json").resolve():
    raise SystemExit("Use a separate calibration file for new annotations.")
doc = json.loads(source.read_text(encoding="utf-8"))
doc["items"][qid] = item
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(qid, item, len(doc["items"]))
