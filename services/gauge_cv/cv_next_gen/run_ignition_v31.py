"""Recheck a real Ignition lab through the existing local Modbus/Historian configuration."""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

import httpx

from cv_next_gen.run_soak_v31 import free_port, read_modbus_regs, register_panel

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=pathlib.Path, required=True)
    parser.add_argument("--video", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    parser.add_argument("--pw", help="Playwright package for Perspective evidence")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    args.gateway = args.gateway.resolve(strict=True)
    project = ROOT / "reports" / "final_integration" / "evidence"
    spec = importlib.util.spec_from_file_location("gaugevision_e2e", project / "e2e" / "run_e2e.py")
    e2e = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(e2e)
    hist_path = args.gateway / "data" / "local" / "quickstart" / "samplequickstart.db"
    historian = e2e.Historian(hist_path.as_posix())
    lab_url = "http://127.0.0.1:8088"
    secret = uuid4().hex
    started = int(time.time() * 1000)
    data = {"profile": "balanced", "modbus": "127.0.0.1:15020", "started_ms": started, "checks": {}}
    data["commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    checks = data["checks"]

    def gateway_up():
        return httpx.get(lab_url, timeout=3).status_code < 500

    with tempfile.TemporaryDirectory(prefix="gv31_ignition_") as tmp:
        work = pathlib.Path(tmp)
        videos = work / "videos"
        videos.mkdir()
        video = pathlib.Path(shutil.copy2(args.video, videos))
        port = free_port()
        env = {
            **os.environ, "CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu", "YOLO_OFFLINE": "1",
            "PYTHONIOENCODING": "utf-8", "GAUGEVISION_AUTH_REQUIRED": "1", "GAUGEVISION_DEMO": "0",
            "GAUGEVISION_LAN_IP": "127.0.0.1", "GAUGEVISION_VISION_PROFILE": "balanced",
            "GAUGEVISION_ADMIN_PASS": secret, "GAUGEVISION_MODBUS_ENABLED": "1",
            "GAUGEVISION_MODBUS_HOST": "127.0.0.1", "GAUGEVISION_MODBUS_PORT": "15020",
            "GAUGEVISION_MQTT_ENABLED": "0", "GAUGEVISION_ALLOW_FAULT_INJECTION": "1",
            "GAUGEVISION_DB": str(work / "gv.db"), "GAUGEVISION_SF_DB": str(work / "sf.db"),
            "GAUGEVISION_AUTO_SPECS_DIR": str(work / "specs"), "GAUGEVISION_VIDEOS_DIR": str(videos),
            "GAUGEVISION_INCIDENTS_DIR": str(work / "incidents"), "YOLO_CONFIG_DIR": str(work / "yolo"),
            "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2",
        }
        server = e2e.Server(work, env, port)
        gateway = None
        try:
            with (args.out / "ignition_start.log").open("w", encoding="utf-8") as log:
                if not e2e.wait_for(gateway_up, 3):
                    gateway = subprocess.Popen(
                        [str(args.gateway / "IgnitionGateway.exe"), "-c", "data/ignition.conf"],
                        cwd=args.gateway, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if not e2e.wait_for(gateway_up, 120, 2):
                        raise RuntimeError("Ignition did not open the local gateway on 8088")
            checks["ignition_http"] = True
            server.start()
            with httpx.Client(base_url=f"https://127.0.0.1:{port}", verify=False, timeout=30) as client:
                def authorize():
                    response = client.post("/api/auth/login", json={"username": "admin", "password": secret})
                    response.raise_for_status()
                    return {"Authorization": f"Bearer {response.json()['token']}"}

                headers = authorize()

                def get(route):
                    response = client.get(route, headers=headers)
                    response.raise_for_status()
                    return response.json()

                def post(route, fields=None):
                    return client.post(route, headers=headers, json=fields)

                vision = get("/api/vision/status")
                checks["active_profile"] = vision["profile"]
                cam = post("/api/cameras", {"name": "Синтетический щит Ignition", "type": "video_file", "source_url": video.name})
                cam.raise_for_status()
                source = cam.json()["id"]
                ids = register_panel(client, headers, source, args.video.with_suffix(".json"), "SCADA")

                def instruments():
                    return {row["id"]: row for row in get("/api/instruments") if row["id"] in ids}

                def valid():
                    values = instruments()
                    return values if len(values) == len(ids) and all((x.get("reading") or {}).get("valid") for x in values.values()) else None

                first = e2e.wait_for(valid, 90, 1)
                checks["valid_readings"] = len(first or {})
                slots = {i: row["modbus_slot"] for i, row in instruments().items()}
                checks["slots"] = sorted(slots.values())
                relevant = {i: e2e.tag_folder(slot) for i, slot in slots.items()}

                def historian_rows():
                    rows = {}
                    for i, folder in relevant.items():
                        points = historian.series(f"GaugeVision/Instruments/{folder}/Value", started)
                        rows[i] = [v for _, v, q in points if v is not None and q >= 192]
                    return rows if rows and all(rows.values()) else None

                hist = e2e.wait_for(historian_rows, 75, 3) or {}
                checks["ignition_rows"] = {str(slots[i]): len(points) for i, points in hist.items()}
                checks["heartbeat_points"] = len(historian.series("GaugeVision/System/Heartbeat", started))
                by_slot = {row["modbus_slot"]: row for row in instruments().values()}
                regs = read_modbus_regs("127.0.0.1", 15020, 0, 32)
                data["modbus_values"] = {}
                for slot in sorted(by_slot):
                    value = e2e.f32(*regs[slot * 4:slot * 4 + 2])
                    data["modbus_values"][str(slot)] = value if math.isfinite(value) else None

                checks["predictive_http"] = client.get("/api/predictive/overview", headers=headers).status_code
                plan = post("/api/optimizer/solve", {"budget_rub": 450000, "objective": "max_risk_reduction"})
                checks["optimizer_http"] = plan.status_code
                for ext in ("docx", "md"):
                    doc = post("/api/specs/generate", {"period": "12h", "format": ext})
                    checks[ext + "_http"] = doc.status_code
                    if doc.is_success:
                        (args.out / ("ignition_bench_spec." + ext)).write_bytes(doc.content)
                if args.pw:
                    perspective = lab_url + "/data/perspective/client/GaugeVisionLab"
                    checks["perspective_http"] = httpx.get(perspective, timeout=15, follow_redirects=True).status_code
                    snap = subprocess.run(
                        ["node", str(project / "scada" / "ignition_screens.mjs")], cwd=ROOT, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=80,
                        env={**os.environ, "PW": args.pw, "OUT": str((args.out / "perspective.png").resolve())},
                    )
                    checks["perspective_snapshot_exit"] = snap.returncode
                    (args.out / "perspective.log").write_text(snap.stdout + snap.stderr, encoding="utf-8")
                old_history = {
                    i: len(get(f"/api/instruments/{i}/history?limit=1000")) for i in ids
                }
                stopped = time.time()
                server.stop()
                time.sleep(10)
                server.start()
                headers = authorize()
                after = e2e.wait_for(valid, 75, 1)
                checks["ids_slots_restored"] = {i: row["modbus_slot"] for i, row in (after or {}).items()} == slots
                new_history = {i: len(get(f"/api/instruments/{i}/history?limit=1000")) for i in ids}
                checks["history_preserved"] = all(new_history[i] >= old_history[i] > 0 for i in ids)
                time.sleep(6)
                link = historian.series("GaugeVision/System/LinkConnected", int(stopped * 1000) - 500)
                lost = next((t for t, value, _ in link if value == 0), None)
                back = next((t for t, value, _ in link if value == 1 and lost is not None and t > lost), None)
                checks["ignition_link"] = {
                    "samples": len(link), "lost": lost is not None, "restored": back is not None,
                    "lost_after_s": round(lost / 1000 - stopped, 2) if lost is not None else None,
                    "restored_after_s": round(back / 1000 - stopped, 2) if back is not None else None,
                }
                # The Historian may commit the partition asynchronously after the server restart.
                rows = e2e.wait_for(historian_rows, 25, 2) or hist
                checks["ignition_rows"] = {str(slots[i]): len(points) for i, points in rows.items()}
                checks["heartbeat_points"] = len(historian.series("GaugeVision/System/Heartbeat", started))
        except Exception as exc:
            data["error"] = str(exc)
        finally:
            server.stop()
            if server.log.exists():
                shutil.copy2(server.log, args.out / "gaugevision_server.log")
            if gateway and gateway.poll() is None:
                gateway.terminate()
                try:
                    gateway.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    gateway.kill()
                    gateway.wait()
    data["status"] = "PASS" if (not data.get("error") and len(checks.get("ignition_rows", {})) == 8
        and checks.get("valid_readings") == 8
        and checks.get("ids_slots_restored") and checks.get("history_preserved")
        and checks.get("ignition_link", {}).get("restored")) else "PARTIAL"
    target = args.out / "ignition_recheck.json"
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return int(data["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
