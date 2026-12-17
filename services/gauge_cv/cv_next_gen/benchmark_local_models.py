"""Bounded model-only CPU/CUDA benchmark using a local, fixed input."""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
import time

import cv2
import numpy as np
import torch
from ultralytics import YOLO

from app.vision_engine.estimators import _prep_batch
from app.vision_engine.registry import get_registry
from cv_next_gen.models_needle import NeedleKeypointNet, NeedleSegUNet

ROOT = pathlib.Path(__file__).resolve().parent.parent


def synchronized(device):
    if device.type == "cuda":
        torch.cuda.synchronize(device)


def elapsed_ms(start):
    return (time.perf_counter() - start) * 1000


def tensors(output):
    if isinstance(output, torch.Tensor):
        yield output
    elif isinstance(output, (tuple, list)):
        for item in output:
            yield from tensors(item)
    elif isinstance(output, dict):
        for item in output.values():
            yield from tensors(item)


def load_model(model_id, model_class, channels):
    path, error = get_registry().verify_and_resolve(model_id)
    if path is None:
        raise RuntimeError(error)
    if model_class is None:
        return YOLO(str(path)).model.eval(), path
    checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    model = model_class(base_ch=int(checkpoint.get("base_ch", channels)))
    model.load_state_dict(checkpoint["state_dict"])
    return model.eval(), path


def measure(model, device, dtype, prepared, count):
    start = time.perf_counter()
    model.to(device=device, dtype=dtype)
    synchronized(device)
    setup_ms = elapsed_ms(start)
    start = time.perf_counter()
    x = prepared.to(device=device, dtype=dtype)
    synchronized(device)
    transfer_ms = elapsed_ms(start)
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    def infer():
        tick = time.perf_counter()
        output = model(x)
        synchronized(device)
        return output, elapsed_ms(tick)

    output, first = infer()
    for _ in range(3):
        infer()
    samples = [infer()[1] for _ in range(count)]
    percentiles = dict(zip(("p50", "p95", "p99"), map(float, np.percentile(samples, (50, 95, 99)))))
    return {
        "setup_ms": setup_ms, "input_transfer_ms": transfer_ms, "first_forward_ms": first,
        "steady_ms": percentiles, "samples_ms": samples,
        "items_per_second": len(x) * 1000 / percentiles["p50"],
        "peak_torch_allocated_mib": (
            torch.cuda.max_memory_allocated(device) / 2**20 if device.type == "cuda" else None
        ),
    }, [t.detach().float().cpu() for t in tensors(output)]


def compare(reference, actual):
    if len(reference) != len(actual):
        raise ValueError("Output structures differ among backends")
    deltas = [(a - b).abs() for a, b in zip(reference, actual, strict=True)]
    if not all(torch.isfinite(delta).all() for delta in deltas):
        raise ValueError("Non-finite output differences")
    return [{"shape": list(delta.shape), "max_abs": delta.max().item(), "mean_abs": delta.mean().item()}
            for delta in deltas]


@torch.inference_mode()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    parser.add_argument("--samples", type=int, default=12, choices=range(1, 41))
    parser.add_argument("--mode", choices=("compatibility", "benchmark"), default="compatibility")
    args = parser.parse_args()
    torch.set_num_threads(2)
    cv2.setNumThreads(1)
    if not torch.cuda.is_available():
        parser.error("CUDA is unavailable")
    image = cv2.imdecode(np.frombuffer(args.image.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        parser.error("Image cannot be decoded")
    rows = []
    specs = [
        ("gauge_yolov8_legacy", None, 0, 640),
        ("needle_seg_v31_pt", NeedleSegUNet, 20, 160),
        ("needle_keypoint_v31_pt", NeedleKeypointNet, 24, 160),
    ]
    for model_id, model_class, channels, size in specs:
        start = time.perf_counter()
        model, path = load_model(model_id, model_class, channels)
        row = {"model": model_id, "size_bytes": path.stat().st_size, "load_cpu_ms": elapsed_ms(start), "runs": []}
        settings = [(size, 1)] if args.mode == "compatibility" else [(size, 1), (size, 4), (size // 2, 1)]
        for side, batch in settings:
            start = time.perf_counter()
            if model_class is None:
                rgb = cv2.cvtColor(cv2.resize(image, (side, side)), cv2.COLOR_BGR2RGB)
                prepared = torch.from_numpy(rgb.transpose(2, 0, 1).copy()).unsqueeze(0).float() / 255
            else:
                prepared = torch.from_numpy(_prep_batch([image], side))
            prepared = prepared.repeat(batch, 1, 1, 1)
            run = {"input_side": side, "batch": batch, "preprocess_ms": elapsed_ms(start), "backends": {}}
            cpu, reference = measure(model, torch.device("cpu"), torch.float32, prepared, args.samples)
            run["backends"]["cpu_fp32"] = cpu
            cuda, fp32 = measure(model, torch.device("cuda"), torch.float32, prepared, args.samples)
            run["backends"]["cuda_fp32"] = cuda | {"raw_delta_vs_cpu": compare(reference, fp32)}
            if args.mode == "benchmark":
                half, fp16 = measure(model, torch.device("cuda"), torch.float16, prepared, args.samples)
                run["backends"]["cuda_fp16"] = half | {"raw_delta_vs_fp32": compare(fp32, fp16)}
                # Reload FP32 weights for the next input case instead of promoting rounded FP16 weights.
                model, _ = load_model(model_id, model_class, channels)
            row["runs"].append(run)
        rows.append(row)
        print(model_id, "complete", flush=True)
    result = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "mode": args.mode, "image": args.image.name, "image_sha256": hashlib.sha256(args.image.read_bytes()).hexdigest(),
        "torch": torch.__version__, "cuda_runtime": torch.version.cuda, "gpu": torch.cuda.get_device_name(),
        "comparison_scope": "Raw forward tensors on one image, prior to postprocessing or calibration",
        "models": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
