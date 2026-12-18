"""Measure GaugeVision 5.0 CV, incident storage and mock FactRAG latency."""

from __future__ import annotations

import argparse
import json
import math
import os
import ssl
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from urllib.parse import quote
from uuid import uuid4

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
if __package__ in (None, ""):
    sys.path.insert(0, str(SCRIPT_DIR.parent))

from shared.schemas import EventEnvelope, RagCitation, RagQueryRequest, RagQueryResponse

INCIDENTS = "/api/v1/incidents"
RAG_QUERY = "/api/v1/rag/query"
QUESTION = "What is the maximum operating pressure for gauge PI-101?"
CALIBRATION = {"v_min": 0.0, "theta_min": 135.0, "v_max": 10.0, "theta_max": 45.0, "direction": "cw"}
THRESHOLDS = {"ll_alert": 0.5, "l_warn": 1.0, "h_warn": 7.5, "hh_alert": 9.0, "lower_enabled": True}


def _p95(samples: list[float]) -> float:
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def _json(response: httpx.Response):
    return response.raise_for_status().json()


def _login_gateway(client: httpx.Client, username: str, password: str) -> None:
    response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    response.raise_for_status()
    # HTTP on loopback is supported by Compose, but its Secure cookie still needs HTTPS.
    if client.base_url.scheme == "http":
        client.headers["Cookie"] = f"gv_session={response.cookies['gv_session']}"


def _measure_incidents(client: httpx.Client, count: int, camera_id: str) -> dict[str, float]:
    writes, reads, round_trips = [], [], []
    for index in range(count + 1):
        event = EventEnvelope(
            event_id=str(uuid4()), timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            source="gauge_cv", camera_id=camera_id, event_type="GAUGE_STALE",
            severity="info", status="new", confidence=None, crop_path=None,
            payload={"instrument_id": "benchmark", "last_valid_ts": None},
        )
        body = event.model_dump(mode="json")
        start = perf_counter()
        written = client.post(INCIDENTS, json=body)
        saved = perf_counter()
        read = client.get(f"{INCIDENTS}/{event.event_id}")
        loaded = perf_counter()
        if _json(written) != body or _json(read) != body:
            raise ValueError("Incident round trip returned different data")
        if index:
            writes.append((saved - start) * 1000)
            reads.append((loaded - saved) * 1000)
            round_trips.append((loaded - start) * 1000)
    return {"incident_write_ms": median(writes), "incident_write_p95_ms": _p95(writes),
            "incident_read_ms": median(reads), "incident_round_trip_ms": median(round_trips)}


def _measure_rag(client: httpx.Client, count: int, query: str) -> dict[str, float]:
    body = RagQueryRequest(query=query, top_k=3).model_dump()
    durations = []
    for index in range(count + 1):
        start = perf_counter()
        response = client.post(RAG_QUERY, json=body)
        elapsed = (perf_counter() - start) * 1000
        data = _json(response)
        contract = {key: data[key] for key in RagQueryResponse.model_fields}
        contract["sources"] = [{key: source[key] for key in RagCitation.model_fields} for source in data["sources"]]
        RagQueryResponse.model_validate(contract)
        if index:
            durations.append(elapsed)
    return {"rag_ms": median(durations), "rag_p95_ms": _p95(durations)}


def _offline_apis(work: Path, count: int) -> dict[str, float]:
    from dataclasses import replace
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from gateway.config import Account, Role, Settings
    from gateway.main import create_app
    from services.doc_rag import api

    with patch.dict(os.environ, {"GATEWAY_ALLOW_DEFAULT_PASSWORDS": "1"}):
        base_settings = Settings.from_env()
    settings = replace(
        base_settings, db_path=work / "incidents.sqlite", crop_root=work / "crops",
        mqtt_host=None, gauge_cv_ca_file=None, doc_rag_url="http://doc-rag.test",
        accounts={"benchmark": Account(role=Role.SUPERVISOR, password="benchmark")},
    )
    rag_settings = api.RAGPipeline.from_environment().settings.model_copy(update={
        "mode": "development", "allow_fallback": True, "llm_backend": "mock", "model_device": "cpu",
        "document_root": work, "qdrant_path": work / "rag-index", "incidents_db_path": None,
        "embedding_model_path": work / "no-embedding-model", "reranker_model_path": work / "no-reranker",
        "nli_model_path": work / "no-nli-model", "llm_model_path": work / "no-llm-model",
    })
    with closing(api.RAGPipeline(rag_settings)) as rag:
        rag.ingest_text(
            "Gauge PI-101 monitors the steam header. The maximum operating pressure for gauge PI-101 is 9 MPa. "
            "The shift supervisor must inspect the steam header after an overpressure alarm.",
            source="Synthetic operating manual",
        )
        upstream = httpx.ASGITransport(app=api.create_app(rag))
        gateway = create_app(settings, upstream_transport=upstream)
        with TestClient(gateway, base_url="https://gateway.test") as client:
            _login_gateway(client, "benchmark", "benchmark")
            return {**_measure_incidents(client, count, "benchmark-offline"),
                    **_measure_rag(client, count, QUESTION)}


def _synthetic_frames():
    import cv2

    from services.gauge_cv.app.stream_manager import render_gauge_frame

    reference = render_gauge_frame(code="PI-101", name="Synthetic gauge", unit="MPa", value=4.0,
                                   v_min=0.0, v_max=10.0, width=800, height=600)
    fiducials = [(36, 36, 64, 64), (700, 500, 64, 64)]
    for index, (x, y, w, h) in enumerate(fiducials):
        cv2.rectangle(reference, (x, y), (x + w, y + h), (235, 238, 242), -1)
        cv2.rectangle(reference, (x + 5, y + 6), (x + 26, y + 37), (20, 20, 20), -1)
        cv2.circle(reference, (x + 47, y + 16 + 21 * index), 10, (25, 25, 25), -1)
        cv2.line(reference, (x + 8, y + 53), (x + 48, y + 43), (30, 30, 30), 3)
    frames = []
    for angle, dx, dy in [(2.0, 6, -4), (-2.0, -5, 5), (3.0, 7, 4)]:
        transform = cv2.getRotationMatrix2D((400, 300), angle, 1.0)
        transform[0, 2] += dx
        transform[1, 2] += dy
        frames.append(cv2.warpAffine(reference, transform, (800, 600), borderMode=cv2.BORDER_REPLICATE))
    return reference, frames, fiducials


def _measure_cv(work: Path, reference, frames, fiducials, calibration: dict, thresholds: dict,
                unit: str) -> dict[str, float | int]:
    from services.gauge_cv.app import config, vision

    pipeline = vision.GaugePipeline("benchmark", alignment_enabled=True, postprocess_enabled=True)
    pipeline.set_reference_frame(reference, fiducials=fiducials)
    original_profile, original_weights = vision.get_vision_profile(), config.YOLO_WEIGHTS
    # The comparison uses the same OpenCV profile and no weights in both modes.
    config.YOLO_WEIGHTS = work / "no-yolo-model.pt"
    vision.set_vision_profile("legacy")
    durations = []
    complete = valid = 0
    try:
        pipeline.process(frames[0], calibration, thresholds, unit, with_overlay=False)
        for frame in frames:
            start = perf_counter()
            reading = pipeline.process(frame, calibration, thresholds, unit, with_overlay=False)
            durations.append((perf_counter() - start) * 1000)
            complete += int("alignment" in reading.debug and "postprocess" in reading.debug)
            valid += int(reading.valid)
    finally:
        config.YOLO_WEIGHTS = original_weights
        vision.set_vision_profile(original_profile)
    if not complete:
        raise ValueError("CV never reached postprocess after alignment; check the reference view")
    return {"fps": 1000 * len(durations) / sum(durations), "p95_ms": _p95(durations),
            "cv_complete_samples": complete, "cv_valid_samples": valid}


def _measure_safety_cv(work: Path, count: int) -> dict[str, float]:
    import asyncio
    from unittest.mock import patch

    import numpy as np

    from services.safety_cv.core.models import MockDetector
    from services.safety_cv.pipeline import SafetyPipeline, SafetyPipelineConfig

    frame = np.full((240, 320, 3), 120, dtype=np.uint8)
    with patch.dict(os.environ, {"VLM_BACKEND": "mock"}):
        cfg = SafetyPipelineConfig(detector_mode="mock", device="cpu", crop_root=work / "safety_crops", save_crops=False)
        pipe = SafetyPipeline(cfg, detector=MockDetector(helmet=False, vest=True, track_id="trk-bench"))

    async def _run() -> list[float]:
        durations = []
        await pipe.analyze_frame(frame, camera_id="cam-bench", timestamp_s=0.0)
        for idx in range(count):
            t0 = perf_counter()
            await pipe.analyze_frame(frame, camera_id="cam-bench", timestamp_s=(idx + 1) * 0.5)
            durations.append((perf_counter() - t0) * 1000)
        return durations

    durations = asyncio.run(_run())
    return {
        "safety_cv_fps": 1000 * len(durations) / max(1e-6, sum(durations)),
        "safety_cv_p95_ms": _p95(durations),
    }


def _sample_live_camera(client: httpx.Client, camera_id: str, count: int, window_s: float):
    import cv2
    import numpy as np

    from services.gauge_cv.app.config import MAX_PROCESS_WIDTH

    path = f"/api/cameras/{quote(camera_id, safe='')}"
    metadata = _json(client.get(path))
    if not isinstance(metadata.get("calibration"), dict) or not isinstance(metadata.get("thresholds"), dict):
        raise ValueError(f"Configure calibration and thresholds for camera {camera_id}")
    baseline = (metadata.get("reading") or {}).get("ts")
    last = datetime.fromisoformat(baseline) if baseline else None
    timestamps, durations, frames = [], [], []
    deadline = monotonic() + window_s
    while len(frames) < count and monotonic() < deadline:
        camera = _json(client.get(path))
        reading = camera.get("reading") or {}
        ts = datetime.fromisoformat(reading["ts"]) if reading.get("ts") else None
        duration = reading.get("process_ms")
        if (camera.get("status") == "online" and ts and (last is None or ts > last)
                and isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0):
            jpg = client.get(f"{path}/frame.jpg", params={"overlay": 0}).raise_for_status().content
            frame = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR) if jpg else None
            if frame is None:
                raise ValueError("gauge_cv did not return a decodable frame")
            height, width = frame.shape[:2]
            if width > MAX_PROCESS_WIDTH:
                frame = cv2.resize(frame, (MAX_PROCESS_WIDTH, max(1, height * MAX_PROCESS_WIDTH // width)),
                                   interpolation=cv2.INTER_AREA)
            frames.append(frame)
            timestamps.append(ts)
            durations.append(duration)
            last = ts
        if len(frames) < count:
            sleep(0.05)
    if len(frames) < count:
        raise ValueError(f"Collected {len(frames)}/{count} fresh CV readings from {camera_id}; check the camera or increase --cv-window")
    server_metrics = {"service_fps": (count - 1) / (timestamps[-1] - timestamps[0]).total_seconds(),
                      "service_p95_ms": _p95(durations)}
    return frames, metadata, server_metrics


def _live(work: Path, args: argparse.Namespace, run_id: str) -> tuple[dict, dict]:
    tls = ssl.create_default_context(cafile=args.ca_file) if args.ca_file else True
    gauge_tls = ssl.create_default_context(cafile=args.gauge_ca_file) if args.gauge_ca_file else tls
    timeout = httpx.Timeout(10.0, connect=3.0)
    token = os.getenv("GAUGE_CV_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    rag_token = os.getenv("DOC_RAG_API_TOKEN")
    rag_headers = {"Authorization": f"Bearer {rag_token}"} if rag_token else {}
    with (httpx.Client(base_url=args.gateway_url, verify=tls, timeout=timeout, trust_env=False) as gateway,
          httpx.Client(base_url=args.gauge_cv_url, verify=gauge_tls, timeout=timeout, trust_env=False,
                       headers=headers) as gauge,
          httpx.Client(base_url=args.doc_rag_url, verify=tls, timeout=timeout, trust_env=False,
                       headers=rag_headers) as doc_rag):
        if gateway.base_url.scheme == "http" and gateway.base_url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Use HTTPS for a non-loopback gateway URL")
        if _json(gateway.get("/health")).get("status") != "ok":
            raise ValueError("Gateway is unavailable")
        health = _json(doc_rag.get("/health"))
        if health.get("status") != "ok" or health.get("llm_backend") != "mock":
            raise ValueError("doc_rag must be ready and use the mock backend")
        _login_gateway(gateway, os.getenv("GATEWAY_SUPERVISOR_USERNAME", "supervisor"),
                       os.getenv("GATEWAY_SUPERVISOR_PASSWORD", "supervisor"))
        frames, camera, server_metrics = _sample_live_camera(gauge, args.camera_id, args.samples, args.cv_window)
        cv_metrics = _measure_cv(work, frames[0], frames, None, camera["calibration"], camera["thresholds"], camera["unit"])
        rag_metrics = _measure_rag(doc_rag, args.samples, args.rag_query)
        incident_camera = f"benchmark-{run_id}"
        incidents = _measure_incidents(gateway, args.samples, incident_camera)
    return {**cv_metrics, **server_metrics, **incidents, **rag_metrics}, {
        "cv_input": f"camera {args.camera_id}, JPEG replay on benchmark host",
        "cv_resolution": list(frames[0].shape[1::-1]),
        "service_cv": "latest readings sampled over HTTP; observed FPS is a lower bound",
        "incidents": f"gateway HTTP + SQLite, synthetic camera_id {incident_camera}",
        "rag": "doc_rag HTTP, mock backend",
    }


def _markdown(report: dict) -> str:
    rows = [
        ("CV pipeline throughput (local)", "fps", "frames/s"),
        ("CV pipeline P95 (local)", "p95_ms", "ms"),
        ("gauge_cv observed throughput", "service_fps", "frames/s"),
        ("gauge_cv reported processing P95", "service_p95_ms", "ms"),
        ("safety_cv pipeline throughput (mock)", "safety_cv_fps", "frames/s"),
        ("safety_cv pipeline P95 (mock)", "safety_cv_p95_ms", "ms"),
        ("Incident write median", "incident_write_ms", "ms"),
        ("Incident write P95", "incident_write_p95_ms", "ms"),
        ("Incident read median", "incident_read_ms", "ms"),
        ("Incident round trip median", "incident_round_trip_ms", "ms"),
        ("FactRAG mock response median", "rag_ms", "ms"),
        ("FactRAG mock response P95", "rag_p95_ms", "ms"),
    ]
    metrics = report["metrics"]
    lines = [f"GaugeVision 5.0 ({report['mode']}, {report['samples_per_metric']} samples per metric)", "",
             "| Metric | Result | Unit |", "| --- | ---: | --- |"]
    lines.extend(f"| {name} | {metrics[key]:.3f} | {unit} |" for name, key, unit in rows if key in metrics)
    lines.extend(["", f"CV input: {report['method']['cv_input']}. OpenCV, alignment and physical postprocess enabled.",
                  f"Both stages completed: {metrics['cv_complete_samples']}/{report['samples_per_metric']}. "
                  f"Valid readings: {metrics['cv_valid_samples']}/{report['samples_per_metric']}.",
                  f"Incidents: {report['method']['incidents']}. FactRAG: {report['method']['rag']}."])
    if "service_cv" in report["method"]:
        lines.append(f"Server CV: {report['method']['service_cv']}.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Live mode reads GAUGE_CV_TOKEN and GATEWAY_SUPERVISOR_USERNAME/PASSWORD from env. "
               "It persists one warm-up incident plus --samples incidents under a benchmark-* camera ID.",
    )
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--output", type=Path, default=SCRIPT_DIR / "benchmark_5_0.json")
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--gateway-url", default=os.getenv("GATEWAY_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--gauge-cv-url", default=os.getenv("GAUGE_CV_URL", "https://localhost:8443"))
    parser.add_argument("--doc-rag-url", default=os.getenv("DOC_RAG_URL", "http://127.0.0.1:8003"))
    parser.add_argument("--camera-id", help="Active gauge_cv camera for live sampling")
    parser.add_argument("--cv-window", type=float, default=90.0, help="Maximum live camera sampling window in seconds")
    parser.add_argument("--ca-file", help="Custom CA file for live HTTPS")
    parser.add_argument("--gauge-ca-file", default=os.getenv("GAUGE_CV_CA_FILE"), help="CA file for gauge_cv HTTPS")
    parser.add_argument("--rag-query", default=QUESTION, help="Document query for live mock FactRAG")
    args = parser.parse_args(argv)
    if args.samples < 2 or not math.isfinite(args.cv_window) or args.cv_window <= 0:
        parser.error("--samples must be at least 2 and --cv-window must be positive")
    if args.mode == "live" and not args.camera_id:
        parser.error("--camera-id is required in live mode")

    run_id = uuid4().hex[:12]
    try:
        with TemporaryDirectory(prefix=".bench-", dir=SCRIPT_DIR) as tmp:
            work = Path(tmp)
            if args.mode == "offline":
                ref, synthetic, fiducials = _synthetic_frames()
                frames = [synthetic[index % len(synthetic)] for index in range(args.samples)]
                cv = _measure_cv(work, ref, frames, fiducials, CALIBRATION, THRESHOLDS, "MPa")
                if cv["cv_complete_samples"] != args.samples or not cv["cv_valid_samples"]:
                    raise ValueError("Synthetic CV did not complete alignment and postprocess or yield a valid reading")
                metrics = {**cv, **_measure_safety_cv(work, args.samples), **_offline_apis(work, args.samples)}
                method = {"cv_input": "synthetic gauge with shifted frames", "cv_resolution": [800, 600],
                          "safety_cv": "MockDetector + VLM_BACKEND=mock",
                          "incidents": "gateway TestClient + temporary SQLite", "rag": "gateway TestClient -> doc_rag mock"}
            else:
                metrics, method = _live(work, args, run_id)
        report = {"mode": args.mode, "run_id": run_id, "samples_per_metric": args.samples,
                  "method": method, "metrics": metrics}
        args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (httpx.HTTPError, ImportError, OSError, ValueError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"Benchmark failed: {exc}\n")
    print(_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
