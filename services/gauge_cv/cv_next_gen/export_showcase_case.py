"""Export frames and actual model annotations for a documented MeterFL case."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import subprocess

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"
os.environ.setdefault("YOLO_OFFLINE", "1")

import cv2
import numpy as np
import torch

from app import config, vision
from app.vision_engine.detector import detect_dial_v31
from app.vision_engine.estimators import (
    FusionNeedleEstimator, NeuralKeypointEstimator, NeuralSegEstimator, _prep_batch,
)
from cv_next_gen.eval_compare import MANIFEST_PATH, _gt_value, _img_path
from cv_next_gen.eval_v31_detector import _eval_one_roi
from cv_next_gen.models_needle import NeedleSegUNet
from app.vision_engine.registry import get_registry


def export_jpeg(path, frame):
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 93])
    if not ok:
        raise RuntimeError(f"Could not encode {path}")
    path.write_bytes(data.tobytes())


def overlay_angle(dial, angle, color):
    result = dial.copy()
    if angle is not None:
        mid = (result.shape[1] // 2, result.shape[0] // 2)
        radius = min(mid) * 0.81
        theta = math.radians(angle)
        tip = (round(mid[0] + radius * math.cos(theta)), round(mid[1] + radius * math.sin(theta)))
        cv2.arrowedLine(result, mid, tip, color, 3, cv2.LINE_AA, tipLength=0.12)
        cv2.circle(result, mid, 6, color, -1, cv2.LINE_AA)
    return result


@torch.inference_mode()
def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", default="voc_new_425.jpg")
    ap.add_argument("--out", type=pathlib.Path, required=True)
    args = ap.parse_args()
    torch.set_num_threads(2)
    cv2.setNumThreads(1)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    record = next(row for row in manifest["items"]
                  if row["file"] == args.file and row["source"] == "MeterFL" and row.get("legacy_primary"))
    source = _img_path(record)
    image = cv2.imdecode(np.frombuffer(source.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    h, w = image.shape[:2]
    scale = min(1.0, config.MAX_PROCESS_WIDTH / w)
    frame = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    segmenter, keypoints = NeuralSegEstimator(), NeuralKeypointEstimator()
    fusion = FusionNeedleEstimator(kpt=keypoints, seg=segmenter, max_disagree_deg=12.0, min_neural_conf=0.50)
    old_roi = vision.detect_dial(frame) or vision.frame_roi(frame)
    new_roi = detect_dial_v31(frame, seg_est=segmenter) or vision.frame_roi(frame)
    old_loc, old_cal, old_dial, old_ok, _, old_arc, old_scale = _eval_one_roi(frame, record, scale, old_roi, vision, config)
    new_loc, new_cal, new_dial, new_ok, _, new_arc, _ = _eval_one_roi(frame, record, scale, new_roi, vision, config)
    old = vision.estimate_needle(old_dial, old_arc) if old_ok and old_scale else None
    new = fusion.estimate(new_dial, new_arc, use_kpt=True, use_seg=True, use_opencv=True) if new_ok else None
    old_angle = None
    if old and old.confidence >= config.MIN_NEEDLE_CONFIDENCE and not (old.method.startswith("moment/") and old.confidence < 0.45):
        old_angle = old.angle_deg
    new_angle = new.angle_deg if new and new.valid else None
    old_value = vision.angle_to_value(old_angle, old_cal) if old_angle is not None else None
    new_value = vision.angle_to_value(new_angle, new_cal) if new_angle is not None else None

    weights, error = get_registry().verify_and_resolve("needle_seg_v31_pt")
    if weights is None:
        raise RuntimeError(error)
    checkpoint = torch.load(weights, map_location="cpu", weights_only=True)
    model = NeedleSegUNet(base_ch=checkpoint.get("base_ch", 20)).eval()
    model.load_state_dict(checkpoint["state_dict"])
    logits, _ = model(torch.from_numpy(_prep_batch([new_dial], 160)))
    labels = cv2.resize(logits[0].argmax(0).numpy().astype(np.uint8),
                        (new_dial.shape[1], new_dial.shape[0]), interpolation=cv2.INTER_NEAREST)
    mask = new_dial.copy()
    for label, color in [(1, (226, 170, 55)), (2, (102, 231, 116))]:
        mask[labels == label] = mask[labels == label] * .24 + np.array(color) * .76
    kp = keypoints.estimate(new_dial)
    for pt in (kp.center_px, kp.tip_px):
        if pt is not None:
            cv2.circle(mask, tuple(map(round, pt)), 7, (200, 50, 210), 2, cv2.LINE_AA)
    marked = frame.copy()
    cv2.ellipse(marked, tuple(map(round, new_roi.center)), tuple(map(round, new_roi.axes)),
                new_roi.angle_deg, 0, 360, (102, 231, 116), 3, cv2.LINE_AA)
    args.out.mkdir(parents=True, exist_ok=True)
    export_jpeg(args.out / "frame.jpg", frame)
    export_jpeg(args.out / "roi.jpg", marked)
    export_jpeg(args.out / "legacy.jpg", overlay_angle(old_dial, old_angle, (48, 69, 232)))
    export_jpeg(args.out / "mask.jpg", mask)
    export_jpeg(args.out / "engine.jpg", overlay_angle(new_dial, new_angle, (102, 231, 116)))
    kind, truth = _gt_value(record)
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "file": record["file"], "dataset": "MeterFL", "license": "CC BY-SA 4.0",
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "benchmark": "historical Primary, exploratory per-frame evaluation",
        "reference": {"kind": kind, "value": truth}, "scale": [old_cal["v_min"], old_cal["v_max"]],
        "legacy": {"value": old_value, "angle": old_angle, "localized": old_loc},
        "engine": {"value": new_value, "angle": new_angle, "localized": new_loc,
                   "confidence": new.confidence if new else None, "method": new.method if new else None},
    }
    (args.out / "case.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
