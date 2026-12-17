"""Evaluate a small preregistered holdout from previously unused MeasureBench dial photos."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["GAUGEVISION_DEVICE"] = "cpu"
os.environ.setdefault("YOLO_OFFLINE", "1")

import cv2
import torch

from app import config, vision
from app.vision_engine.detector import detect_dial_v31
from app.vision_engine.estimators import FusionNeedleEstimator, NeuralKeypointEstimator, NeuralSegEstimator, OpenCVNeedleV2
from cv_next_gen.eval_compare import MANIFEST_PATH, _img_path, summarize_rows
from cv_next_gen.eval_v31_detector import eval_subset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--annotations", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(2)
    cv2.setNumThreads(2)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    frozen = json.loads(args.annotations.read_text(encoding="utf-8"))
    by_file = {
        row["file"]: row for row in manifest["items"]
        if row["source"] == "MeasureBench_unused" and row["design"] == "dial" and row["split"] == "LOCKED_FINAL_TEST"
    }
    records = []
    for annotation in frozen["included"]:
        entry = by_file[annotation["file"]]
        rec = {**entry, **annotation, "mb_interval": json.loads(entry["evaluator_kwargs"])["interval"]}
        actual = hashlib.sha256(_img_path(rec).read_bytes()).hexdigest()
        if actual != rec["sha256"]:
            raise ValueError(f"Image hash differs from the frozen manifest: {rec['file']}")
        records.append(rec)
    kpt, seg = NeuralKeypointEstimator(), NeuralSegEstimator()
    fusion = FusionNeedleEstimator(kpt=kpt, seg=seg, max_disagree_deg=12.0, min_neural_conf=0.50)
    evaluations = eval_subset(records, vision, config, kpt, seg, fusion, OpenCVNeedleV2(), detect_dial_v31)
    metrics = {}
    for name, rows in evaluations.items():
        valid = sum(row["det_ok"] for row in rows)
        proposed = sum(row["roi_emitted"] for row in rows)
        metrics[name] = summarize_rows(rows) | {
            "localized": valid, "roi_emitted": proposed, "eligible": len(records),
            "single_roi_precision_pct": 100 * valid / proposed if proposed else None,
            "single_roi_recall_pct": 100 * valid / len(records),
        }
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "annotations_sha256": hashlib.sha256(args.annotations.read_bytes()).hexdigest(),
        "scope": "Small holdout, CPU, approximate geometric anchors, interval-aware numeric error",
        "sampled": len(frozen["included"]) + len(frozen["excluded"]),
        "eligible": len(records),
        "metrics": metrics,
        "rows": evaluations,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
