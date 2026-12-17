"""Benchmark the production MultiGaugeProcessor on deterministic calibrated panels."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import time

os.environ.setdefault("YOLO_OFFLINE", "1")


def percentiles(np, values):
    if not values:
        return {}
    return {f"p{p}": round(float(np.percentile(values, p)), 3) for p in (50, 95, 99, 100)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=("cpu", "cuda:0"), required=True)
    parser.add_argument("--frames", type=int, choices=range(6, 31), default=8)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()
    os.environ["GAUGEVISION_DEVICE"] = args.device
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(name, "2")

    import cv2
    import numpy as np
    import psutil
    import torch

    from app import config, multigauge, panel_sim, vision

    torch.set_num_threads(2)
    cv2.setNumThreads(2)
    is_cuda = args.device.startswith("cuda")
    if is_cuda and not torch.cuda.is_available():
        parser.error("CUDA backend unavailable")
    if not vision.yolo_available():
        raise RuntimeError("Local detector did not load")
    device_name = vision.yolo_device()
    if is_cuda and device_name == "CPU":
        raise RuntimeError("Requested CUDA but detector reports CPU")
    rows = []
    process = psutil.Process()
    for count in (1, 2, 4, 8, 16):
        panel = panel_sim.make_panel(count, width=960, height=540, seed=62 + count)
        frames = [panel_sim.render_panel(panel, shift=(min(i, 8) / 1200, 0), noise_sigma=1.5, seed=i)
                  for i in range(args.frames + 2)]
        instruments = [
            {"id": gauge.code, "roi": {"mode": "auto", "cx": gauge.cx, "cy": gauge.cy, "r": gauge.r},
             "calibration": gauge.calibration, "unit": gauge.unit}
            for gauge in panel.gauges
        ]
        for profile in ("legacy", "eco", "balanced", "precision"):
            vision.set_vision_profile(profile)
            processor = multigauge.MultiGaugeProcessor(f"bench-{count}-{profile}")
            for frame, _ in frames[:2]:
                processor.process(frame, instruments, with_overlay=False)
            if is_cuda:
                torch.cuda.synchronize()
                torch.cuda.reset_peak_memory_stats()
            samples, errors, locate_errors = [], [], []
            process.cpu_percent(None)
            rss = process.memory_info().rss
            for i, (frame, truth) in enumerate(frames[2:]):
                if i % 4 == 0:
                    processor.request_redetect()
                tick = time.perf_counter()
                result = processor.process(frame, instruments, with_overlay=False)
                if is_cuda:
                    torch.cuda.synchronize()
                sample_ms = (time.perf_counter() - tick) * 1000
                valid = 0
                for target in truth:
                    value = result.readings[target["code"]]
                    if value.valid and value.value is not None:
                        valid += 1
                        errors.append(abs(value.value - target["value"]) * 100 / target["span"])
                    track = processor.tracker.tracks.get(target["code"])
                    if track and track.roi is not None:
                        h, w = result.frame_shape
                        x = track.roi.center[0] * frame.shape[1] / w
                        y = track.roi.center[1] * frame.shape[0] / h
                        locate_errors.append(float(np.hypot(x - target["cx"], y - target["cy"])) / target["r"])
                rss = max(rss, process.memory_info().rss)
                samples.append({"total_ms": sample_ms, "valid": valid, "redetected": result.detected,
                                "detections": len(result.detections), "detect_info": result.detect_info})
            millis = sum(item["total_ms"] for item in samples)
            row = {
                "profile": profile, "gauges": count, "frames": len(samples), "expected_readings": count * len(samples),
                "valid_readings": len(errors), "readings_per_second": len(errors) * 1000 / millis,
                "fps": len(samples) * 1000 / millis,
                "duration_ms": percentiles(np, [item["total_ms"] for item in samples]),
                "redetection_ms_with_reading": percentiles(np, [item["total_ms"] for item in samples if item["redetected"]]),
                "tracking_ms_with_reading": percentiles(np, [item["total_ms"] for item in samples if not item["redetected"]]),
                "mae_pct_of_span": float(np.mean(errors)) if errors else None,
                "rmse_pct_of_span": float(np.sqrt(np.mean(np.square(errors)))) if errors else None,
                "reading_error_pct_of_span": percentiles(np, errors),
                "gross_error_count": sum(x > 10 for x in errors),
                "loc_center_within_quarter_radius": sum(x <= .25 for x in locate_errors),
                "rss_peak_mib": rss / 2**20,
                "cpu_pct_of_machine": process.cpu_percent(None) / (psutil.cpu_count() or 1),
                "peak_torch_cuda_mib": torch.cuda.max_memory_allocated() / 2**20 if is_cuda else None,
                "samples": samples,
            }
            rows.append(row)
            print(f"{args.device} {profile:9s} n={count:2d} p50={row['duration_ms']['p50']:.1f} "
                  f"valid={len(errors)}/{row['expected_readings']}", flush=True)
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "device": args.device, "detector_device": device_name,
        "scope": "Synthetic moving calibrated fixture; MultiGaugeProcessor including detection, tracking and reading",
        "detector_weights": str(config.YOLO_WEIGHTS.name) if hasattr(config, "YOLO_WEIGHTS") else "gauge_yolov8.pt",
        "torch": torch.__version__, "opencv": cv2.__version__, "panels": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
