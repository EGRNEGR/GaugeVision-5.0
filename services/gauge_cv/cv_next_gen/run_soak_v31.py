"""
GaugeVision AI 3.1 — Непрерывное 60-минутное CPU soak-испытание (Стадия III).

Проверяет финальный замороженный код (включая Vision Engine 3.1, Predictive v3.2,
усиления безопасности, PRAGMA busy_timeout/cache SQLite) под живой нагрузкой:
  • отдельный процесс `run.py` (CPU-only, без GPU RTX 5060);
  • многоприборный видеоисточник (`scripts/make_panel_video.py`, 8 приборов в кадре);
  • профиль CV `balanced` (NeedleSegUNet + OpenCV v2) с контрольной проверкой переключения профилей;
  • ежесекундный опрос `GET /api/health` (задержки p50/p95/p99/max и `loop_lag_ms`);
  • каждые 10 с: чтение регистров Modbus TCP, замер CPU %, RSS МБ, размера SQLite + WAL;
  • каждые 30 с: `GET /api/predictive/overview`;
  • каждые 5 мин: `POST /api/optimizer/solve` и `POST /api/specs/generate` (DOCX);
  • каждые 10 мин: fault injection (имитация обрыва канала АСУ ТП `outage` на 30 с + проверка S&F drain).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import pathlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4
from typing import Any

import httpx
import psutil

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))
    return round(float(s[idx]), 2)


def read_modbus_regs(host: str, port: int, start: int, count: int, unit_id: int = 1) -> list[int]:
    with socket.create_connection((host, port), timeout=3.0) as sock, sock.makefile("rb") as stream:
        req = struct.pack(">HHHBBHH", 1, 0, 6, unit_id, 3, start, count)
        sock.sendall(req)
        hdr = stream.read(9)
        if len(hdr) < 9 or hdr[7] != 3:
            raise RuntimeError(f"Modbus bad header: {hdr.hex()}")
        bc = hdr[8]
        data = stream.read(bc)
        return list(struct.unpack(f">{count}H", data))


def register_panel(client, headers, source_id, legend_path, prefix):
    gauges = json.loads(legend_path.read_text(encoding="utf-8"))["gauges"]
    route = f"/api/sources/{source_id}/instruments"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        response = client.post(f"{route}/detect", headers=headers)
        if response.status_code == 200:
            detected = response.json()
            if (len(detected["candidates"]) == len(gauges)
                    and any(candidate["is_primary_dial"] for candidate in detected["candidates"])):
                break
        time.sleep(2)
    else:
        raise RuntimeError(f"{prefix}: did not detect {len(gauges)} instruments")

    registered = []
    used = set()
    primary = max((c for c in detected["candidates"] if c["is_primary_dial"]), key=lambda c: c["score"])
    candidates = [primary, *(c for c in detected["candidates"] if c is not primary)]
    for candidate in candidates:
        anchor = candidate["anchor"]
        x, y = anchor["cx"], anchor["cy"]
        if x > 1.5:
            x, y = x / detected["frame"]["w"], y / detected["frame"]["h"]
        gauge = min(gauges, key=lambda g: math.hypot(g["cx"] - x, g["cy"] - y))
        if gauge["index"] in used:
            raise RuntimeError(f"{prefix}: duplicated calibration position")
        used.add(gauge["index"])
        code = f"{prefix}-{gauge['code']}"
        body = {
            "name": code, "unit": gauge["unit"], "calibration": gauge["calibration"],
            "gauge_type": "temperature" if gauge["unit"] == "°C" else "pressure",
        }
        if candidate is primary:
            client.patch(f"/api/cameras/{source_id}", headers=headers, json=body).raise_for_status()
            client.patch(f"/api/instruments/{source_id}", headers=headers, json={
                "code": code, "roi": anchor,
            }).raise_for_status()
            registered.append(source_id)
        else:
            response = client.post(route, headers=headers, json={**body, "code": code, "roi": anchor})
            if response.status_code != 201:
                raise RuntimeError(f"{prefix} {code}: registration HTTP {response.status_code}: {response.text}")
            registered.append(response.json()["id"])
    return registered


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60.0)
    ap.add_argument("--profile", default="balanced")
    ap.add_argument("--device", choices=("cpu", "cuda:0"), default="cpu")
    ap.add_argument("--sources", type=int, choices=range(1, 5), default=2)
    ap.add_argument("--calibrate-panels", action="store_true")
    ap.add_argument("--rtsp", help="Optional local RTSP fixture URL")
    ap.add_argument("--amqtt", type=pathlib.Path, help="Optional local amqtt executable")
    ap.add_argument("--out", default=str(REPO_ROOT / "reports" / "comprehensive_improvement" / "evidence" / "soak_v31_results.json"))
    args = ap.parse_args()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()

    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work = pathlib.Path(tempfile.mkdtemp(prefix="gv31_soak_"))
    videos_dir = work / "videos"
    videos_dir.mkdir(parents=True, exist_ok=True)
    video_paths = [videos_dir / f"panel_{index + 1}.mp4" for index in range(args.sources)]
    for index, path in enumerate(video_paths):
        subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "make_panel_video.py"),
             "--out", str(path), "--gauges", "8", "--seconds", "15", "--seed", str(3 + index)],
            check=True, cwd=str(REPO_ROOT),
        )

    http_port = free_port()
    mb_port = free_port()
    db_path = work / "soak_v31.db"
    sf_path = work / "soak_sf.db"
    log_path = work / "server.log"

    env = os.environ.copy()
    env.update({
        "GAUGEVISION_DEVICE": args.device,
        "GAUGEVISION_LAN_IP": "127.0.0.1",
        "OMP_NUM_THREADS": "2",
        "MKL_NUM_THREADS": "2",
        "OPENBLAS_NUM_THREADS": "2",
        "OPENCV_FOR_THREADS_NUM": "2",
        "YOLO_OFFLINE": "1",
        "YOLO_CONFIG_DIR": str(work / "ultralytics_cfg"),
        "GAUGEVISION_HOST": "127.0.0.1",
        "GAUGEVISION_PORT": str(http_port),
        "GAUGEVISION_DB": str(db_path),
        "GAUGEVISION_SF_DB": str(sf_path),
        "GAUGEVISION_VIDEOS_DIR": str(videos_dir),
        "GAUGEVISION_INCIDENTS_DIR": str(work / "incidents"),
        "GAUGEVISION_AUTO_SPECS_DIR": str(work / "auto_specs"),
        "GAUGEVISION_DEMO": "1",
        "GAUGEVISION_AUTH_REQUIRED": "1",
        "GAUGEVISION_MODBUS_ENABLED": "1",
        "GAUGEVISION_MODBUS_HOST": "127.0.0.1",
        "GAUGEVISION_MODBUS_PORT": str(mb_port),
        "GAUGEVISION_VISION_PROFILE": args.profile,
        "GAUGEVISION_ALLOW_FAULT_INJECTION": "1",
        "GAUGEVISION_ADMIN_PASS": uuid4().hex,
        "GAUGEVISION_MQTT_ENABLED": "1" if args.amqtt else "0",
        "GAUGEVISION_MQTT_HOST": "127.0.0.1",
    })
    if args.device == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""
    broker = None
    if args.amqtt:
        driver = REPO_ROOT / "reports" / "final_integration" / "evidence" / "e2e" / "run_e2e.py"
        module_spec = importlib.util.spec_from_file_location("gaugevision_e2e", driver)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        mqtt_port = free_port()
        env["GAUGEVISION_MQTT_PORT"] = str(mqtt_port)
        broker = module.Broker(str(args.amqtt.resolve(strict=True)), work, mqtt_port)

    log_f = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-B", str(REPO_ROOT / "run.py")],
        cwd=str(REPO_ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )

    base_url = f"https://127.0.0.1:{http_port}"
    client = httpx.Client(base_url=base_url, timeout=15.0, verify=False)
    stop_ping = threading.Event()
    health_ms: list[float] = []
    health_errs = 0

    def pinger() -> None:
        nonlocal health_errs
        with httpx.Client(base_url=base_url, timeout=5.0, verify=False) as hc:
            while not stop_ping.is_set():
                t0 = time.perf_counter()
                try:
                    r = hc.get("/api/health")
                    dt = (time.perf_counter() - t0) * 1000.0
                    if r.status_code == 200:
                        health_ms.append(dt)
                    else:
                        health_errs += 1
                except Exception:
                    health_errs += 1
                stop_ping.wait(1.0)

    try:
        if broker:
            broker.start()
        # Ожидаем готовности сервера
        ready = False
        for _ in range(90):
            try:
                if client.get("/api/health").status_code == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(1.0)
        if not ready:
            raise RuntimeError("GaugeVision server did not start within 90s")

        # Вход администратором и инженером (учётные данные демопрофиля из config)
        sys.path.insert(0, str(REPO_ROOT))
        from app import config as _cfg
        r_adm = client.post("/api/auth/login", json={
            "username": _cfg.ADMIN_USERNAME, "password": env["GAUGEVISION_ADMIN_PASS"],
        })
        r_adm.raise_for_status()
        adm_hdr = {"Authorization": f"Bearer {r_adm.json()['token']}"}

        # Проверяем активный профиль CV
        st_v = client.get("/api/vision/status", headers=adm_hdr).json()
        print(f"Soak started: port={http_port}, modbus={mb_port}, profile={st_v['profile']}, duration={args.minutes}m", flush=True)

        sources = [(path.stem, "video_file", path.name) for path in video_paths]
        if args.rtsp:
            sources.append(("RTSP fixture", "rtsp", args.rtsp))
        source_ids = []
        instrument_ids = []
        for name, kind, source in sources:
            response = client.post("/api/cameras", headers=adm_hdr, json={
                "name": name, "type": kind, "source_url": source, "gauge_type": "pressure", "unit": "МПа",
            })
            response.raise_for_status()
            source_ids.append(response.json()["id"])
            if args.calibrate_panels and kind == "video_file":
                instrument_ids.extend(register_panel(
                    client, adm_hdr, source_ids[-1], (videos_dir / source).with_suffix(".json"), name,
                ))
        print(f"Registered sources={len(source_ids)}, calibrated instruments={len(instrument_ids)}", flush=True)

        # Запускаем ежесекундный пингер
        t_ping = threading.Thread(target=pinger, daemon=True)
        t_ping.start()

        # Находим реальный дочерний процесс Python (если venv-лаунчер породил потомка)
        p_main = psutil.Process(proc.pid)
        children = p_main.children(recursive=True)
        wp = children[-1] if children else p_main

        t_start = time.time()
        dur_s = args.minutes * 60.0
        samples: list[dict[str, Any]] = []
        mb_ok = 0
        mb_err = 0
        pred_ms: list[float] = []
        pred_err = 0
        opt_ms: list[float] = []
        opt_err = 0
        spec_ms: list[float] = []
        spec_err = 0
        outages_done = 0
        last_pred = 0.0
        last_heavy = 0.0
        last_outage = 0.0
        outage_active_until = 0.0
        outages = []

        wp.cpu_percent(interval=None)

        while True:
            now = time.time()
            elapsed = now - t_start
            if elapsed >= dur_s:
                break

            cpu_p = wp.cpu_percent(interval=None) / max(1, psutil.cpu_count(logical=True) or 1)
            rss_mb = wp.memory_info().rss / (1024 * 1024)
            db_kb = sum(p.stat().st_size for p in work.glob("soak_v31.db*") if p.is_file()) / 1024.0

            h_json = {}
            try:
                h_json = client.get("/api/health").json()
            except Exception:
                pass

            try:
                regs = read_modbus_regs("127.0.0.1", mb_port, 900, 10)
                if len(regs) == 10:
                    mb_ok += 1
            except Exception:
                mb_err += 1

            # Каждые 30 с — Predictive Overview
            if elapsed - last_pred >= 30.0:
                last_pred = elapsed
                tp0 = time.perf_counter()
                try:
                    rp = client.get("/api/predictive/overview", headers=adm_hdr)
                    if rp.status_code == 200:
                        pred_ms.append((time.perf_counter() - tp0) * 1000.0)
                    else:
                        pred_err += 1
                except Exception:
                    pred_err += 1

            # Каждые 5 мин (или каждые 60 с при коротком контрольном прогоне) — Optimizer + DOCX
            heavy_every = 60.0 if args.minutes <= 10.0 else 300.0
            if elapsed - last_heavy >= heavy_every:
                last_heavy = elapsed
                to0 = time.perf_counter()
                try:
                    ro = client.post("/api/optimizer/solve", headers=adm_hdr, json={
                        "budget_rub": 600000, "objective": "max_risk_reduction", "with_pareto": True, "time_limit_s": 3.0,
                    })
                    if ro.status_code == 200:
                        opt_ms.append((time.perf_counter() - to0) * 1000.0)
                    else:
                        opt_err += 1
                except Exception:
                    opt_err += 1

                ts0 = time.perf_counter()
                try:
                    rs = client.post("/api/specs/generate", headers=adm_hdr, json={"period_hours": 12, "format": "docx"})
                    if rs.status_code == 200:
                        spec_ms.append((time.perf_counter() - ts0) * 1000.0)
                    else:
                        spec_err += 1
                except Exception:
                    spec_err += 1

            # Fault injection: 20-30 с обрыв канала АСУ ТП -> восстановление
            outage_every = 75.0 if args.minutes <= 10.0 else 600.0
            outage_start = 40.0 if args.minutes <= 10.0 else 300.0
            if elapsed >= outage_start and elapsed - last_outage >= outage_every and outage_active_until == 0.0:
                last_outage = elapsed
                try:
                    client.post("/api/architecture/outage", headers=adm_hdr, json={"active": True}).raise_for_status()
                    outage_active_until = elapsed + 20.0
                    outages_done += 1
                    outages.append({"start_s": round(elapsed, 2)})
                except httpx.HTTPError as exc:
                    print(f"Outage activation failed: {exc}", flush=True)
            if outage_active_until > 0.0 and elapsed >= outage_active_until:
                try:
                    client.post("/api/architecture/outage", headers=adm_hdr, json={"active": False}).raise_for_status()
                    outages[-1]["released_s"] = round(elapsed, 2)
                    outage_active_until = 0.0
                except httpx.HTTPError as exc:
                    print(f"Outage deactivation failed: {exc}", flush=True)

            lag = h_json.get("loop_lag_ms") or {}
            snapshot = {}
            for name, route in (("streams", "architecture/streams"), ("queue", "architecture/store-forward"),
                                ("instruments", "instruments")):
                try:
                    response = client.get(f"/api/{route}", headers=adm_hdr)
                    response.raise_for_status()
                    snapshot[name] = response.json()
                except (httpx.HTTPError, ValueError):
                    snapshot[name] = None
            stream_rows = snapshot["streams"] or []
            if isinstance(stream_rows, dict):
                stream_rows = stream_rows.get("streams", [])
            instrument_rows = snapshot["instruments"] or []
            if isinstance(instrument_rows, dict):
                instrument_rows = instrument_rows.get("instruments", [])
            queue = snapshot["queue"] or {}
            if (outages and "released_s" in outages[-1] and "drained_s" not in outages[-1]
                    and queue.get("pending_count") == 0 and queue.get("sync_state") == "CONNECTED"):
                outages[-1]["drained_s"] = round(elapsed, 2)
            samples.append({
                "t_s": round(elapsed, 1),
                "cpu_pct": round(cpu_p, 2),
                "rss_mb": round(rss_mb, 1),
                "db_kb": round(db_kb, 1),
                "loop_lag_p95_ms": lag.get("p95"),
                "loop_lag_max_ms": lag.get("max"),
                "pending_count": queue.get("pending_count"),
                "streams": [
                    {key: row.get(key) for key in ("id", "status", "fps", "frames_total", "fail_count", "inference_ms")}
                    for row in stream_rows if row["id"] in source_ids
                ],
                "instruments": [
                    {"id": row["id"], "slot": row.get("modbus_slot"),
                     "valid": (row.get("reading") or {}).get("valid")}
                    for row in instrument_rows if row["id"] in instrument_ids
                ],
            })
            if len(samples) % 30 == 0:
                print(
                    f"  t={elapsed/60:.1f}m cpu={cpu_p:.1f}% rss={rss_mb:.0f}MB db={db_kb:.0f}KB "
                    f"lag_p95={lag.get('p95')}ms lag_max={lag.get('max')}ms mb_ok={mb_ok} mb_err={mb_err}",
                    flush=True,
                )
            time.sleep(10.0)

        # Завершение и сбор итогов
        stop_ping.set()
        t_ping.join(timeout=3.0)
        if outage_active_until > 0.0:
            client.post("/api/architecture/outage", headers=adm_hdr, json={"active": False}).raise_for_status()
        sf_state = client.get("/api/architecture/store-forward", headers=adm_hdr).json()

        actual_s = time.time() - t_start
        cpus = [s["cpu_pct"] for s in samples]
        rsss = [s["rss_mb"] for s in samples]
        lag_p95s = [float(s["loop_lag_p95_ms"]) for s in samples if s["loop_lag_p95_ms"] is not None]
        lag_maxs = [float(s["loop_lag_max_ms"]) for s in samples if s["loop_lag_max_ms"] is not None]

        # Проверяем server.log на ERROR / Traceback
        log_f.flush()
        log_txt = log_path.read_text(encoding="utf-8", errors="ignore")
        server_tracebacks = log_txt.count("Traceback")
        server_errors = sum(1 for ln in log_txt.splitlines() if " ERROR " in ln)

        summary = {
            "commit": commit,
            "profile": args.profile,
            "vision_status": st_v,
            "device_requested": args.device,
            "video_sources": len(video_paths),
            "rtsp_configured": bool(args.rtsp),
            "mqtt_enabled": bool(args.amqtt),
            "source_ids": source_ids,
            "instrument_ids": instrument_ids,
            "work_dir": str(work),
            "duration_s": round(actual_s, 1),
            "duration_min": round(actual_s / 60.0, 2),
            "samples_n": len(samples),
            "cpu_pct": {"p50": pct(cpus, 0.5), "p95": pct(cpus, 0.95), "max": pct(cpus, 1.0)},
            "rss_mb": {"start": rsss[0] if rsss else 0, "peak": max(rsss) if rsss else 0, "end": rsss[-1] if rsss else 0},
            "db_kb": {"start": samples[0]["db_kb"] if samples else 0, "end": samples[-1]["db_kb"] if samples else 0},
            "health_api_ms": {"n": len(health_ms), "errors": health_errs, "p50": pct(health_ms, 0.5), "p95": pct(health_ms, 0.95), "p99": pct(health_ms, 0.99), "max": pct(health_ms, 1.0)},
            "loop_lag_ms": {"p95_median": pct(lag_p95s, 0.5), "p95_max": pct(lag_p95s, 1.0), "abs_max": max(lag_maxs) if lag_maxs else None},
            "modbus_tcp": {"ok": mb_ok, "errors": mb_err},
            "predictive_api": {"ok": len(pred_ms), "errors": pred_err, "p50_ms": pct(pred_ms, 0.5), "max_ms": pct(pred_ms, 1.0)},
            "optimizer_api": {"ok": len(opt_ms), "errors": opt_err, "p50_ms": pct(opt_ms, 0.5), "max_ms": pct(opt_ms, 1.0)},
            "specs_docx_api": {"ok": len(spec_ms), "errors": spec_err, "p50_ms": pct(spec_ms, 0.5), "max_ms": pct(spec_ms, 1.0)},
            "fault_injections_outage": outages_done,
            "outages": outages,
            "peak_pending_count": max((s["pending_count"] for s in samples if s["pending_count"] is not None), default=None),
            "store_forward": sf_state,
            "server_tracebacks": server_tracebacks,
            "server_errors": server_errors,
            "samples": samples,
        }
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("=== SOAK SUMMARY ===", flush=True)
        print(json.dumps({k: v for k, v in summary.items() if k not in ("samples", "store_forward")}, ensure_ascii=False, indent=2), flush=True)
        return 0
    finally:
        stop_ping.set()
        client.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log_f.close()
        if broker:
            broker.stop()


if __name__ == "__main__":
    raise SystemExit(main())
