"""Run the operator HMI acceptance drivers on an isolated 3.1 instance."""
from __future__ import annotations

import argparse
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

import httpx
import psutil

from cv_next_gen.run_soak_v31 import free_port, register_panel

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pw", required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    parser.add_argument("--video", type=pathlib.Path, required=True, help="Generated test video with sibling .json")
    parser.add_argument("--profiles-only", action="store_true")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    driver_root = ROOT / "reports" / "final_integration" / "evidence"
    spec = importlib.util.spec_from_file_location("gaugevision_e2e", driver_root / "e2e" / "run_e2e.py")
    e2e = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(e2e)
    with tempfile.TemporaryDirectory(prefix="gv31_hmi_", ignore_cleanup_errors=True) as directory:
        work = pathlib.Path(directory)
        videos = work / "videos"
        videos.mkdir()
        video = pathlib.Path(shutil.copy2(args.video, videos))
        port = free_port()
        secret = uuid4().hex
        env = {
            **os.environ, "CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu", "YOLO_OFFLINE": "1",
            "PYTHONIOENCODING": "utf-8", "GAUGEVISION_AUTH_REQUIRED": "1", "GAUGEVISION_DEMO": "1",
            "GAUGEVISION_LAN_IP": "127.0.0.1", "GAUGEVISION_VISION_PROFILE": "balanced",
            "GAUGEVISION_ADMIN_PASS": secret, "GAUGEVISION_MODBUS_ENABLED": "0", "GAUGEVISION_MQTT_ENABLED": "0",
            "GAUGEVISION_DB": str(work / "test.db"), "GAUGEVISION_SF_DB": str(work / "sf.db"),
            "GAUGEVISION_AUTO_SPECS_DIR": str(work / "specs"), "GAUGEVISION_VIDEOS_DIR": str(videos),
            "GAUGEVISION_INCIDENTS_DIR": str(work / "incidents"), "YOLO_CONFIG_DIR": str(work / "yolo"),
            "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2",
        }
        base = f"https://127.0.0.1:{port}"
        with (args.out / "server.log").open("w", encoding="utf-8") as log:
            proc = subprocess.Popen([sys.executable, "-B", "run.py", "--host", "127.0.0.1", "--port", str(port)],
                                    cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                if not e2e.wait_for(lambda: httpx.get(f"{base}/api/health", verify=False, timeout=2).status_code == 200, 90):
                    raise RuntimeError("The isolated HMI server did not start")
                with httpx.Client(base_url=base, verify=False, timeout=30) as client:
                    auth = client.post("/api/auth/login", json={"username": "admin", "password": secret})
                    auth.raise_for_status()
                    headers = {"Authorization": f"Bearer {auth.json()['token']}"}
                    camera = client.post("/api/cameras", headers=headers, json={
                        "name": "Щит КИП, синтетическое видео", "type": "video_file", "source_url": video.name,
                    })
                    camera.raise_for_status()
                    source_id = camera.json()["id"]
                    registered = register_panel(client, headers, source_id, args.video.with_suffix(".json"), "HMI")
                    print(f"Calibrated test instruments: {len(registered)}", flush=True)
                    environment = {**os.environ, "PW": args.pw, "HMI_URL": base + "/",
                                   "HMI_COOKIE": client.cookies["gv_session"], "HMI_OUT": str(args.out),
                                   "HMI_SOURCE": source_id}
                    drivers = [ROOT / "cv_next_gen" / "hmi_profiles.mjs"]
                    if not args.profiles_only:
                        drivers.append(driver_root / "hmi" / "hmi_check.mjs")
                    codes = [subprocess.run(["node", str(driver)], cwd=ROOT, env=environment, timeout=900).returncode
                             for driver in drivers]
                    return int(any(codes))
            finally:
                children = psutil.Process(proc.pid).children(recursive=True) if proc.poll() is None else []
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                _, active = psutil.wait_procs(children, timeout=5)
                for child in active:
                    child.kill()
                psutil.wait_procs(active, timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
