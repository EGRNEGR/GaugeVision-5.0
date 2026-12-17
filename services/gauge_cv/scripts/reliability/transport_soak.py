"""Smoke or sustained CPU test using the repository harness and two external transports.

Копия C:/Users/Egoru/Documents/GaugeVision-3.1-Acceptance/tools/transport_soak.py (оригинал не меняется):
вызывает стенд scripts/reliability/run_soak_transport.py этого репозитория и фикстуру rtsp_fixture.py рядом.
"""
from __future__ import annotations
import argparse
import contextlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import psutil


def _probe_imageio_ffmpeg(python_exe: Path) -> str | None:
    if not python_exe.is_file():
        return None
    proc = subprocess.run(
        [str(python_exe), "-B", "-c", "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0:
        cand = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
        if cand and Path(cand).is_file():
            return cand
    return None


def resolve_ffmpeg(explicit: Path | None, protocols_python: Path) -> str:
    if explicit is not None:
        return str(explicit.resolve(strict=True))
    for py in (protocols_python, Path(sys.executable)):
        found = _probe_imageio_ffmpeg(py)
        if found:
            return found
    which = shutil.which("ffmpeg")
    if which:
        return which
    py_root = Path.home() / "AppData" / "Local" / "Programs" / "Python"
    if py_root.is_dir():
        for exe in sorted(py_root.glob("Python*/Lib/site-packages/imageio_ffmpeg/binaries/ffmpeg*.exe"), reverse=True):
            if exe.is_file():
                return str(exe)
        for py in sorted(py_root.glob("Python*/python.exe"), reverse=True):
            found = _probe_imageio_ffmpeg(py)
            if found:
                return found
    raise FileNotFoundError("ffmpeg executable not found; pass --ffmpeg or install imageio-ffmpeg")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--evidence", required=True, type=Path)
    p.add_argument("--protocols", required=True, type=Path)
    p.add_argument("--minutes", required=True, type=float)
    p.add_argument("--profile", default="balanced", choices=("legacy", "eco", "balanced", "precision"))
    p.add_argument("--ffmpeg", type=Path, default=None, help="Optional explicit path to ffmpeg executable")
    args = p.parse_args()
    script = Path(__file__).resolve().with_name("rtsp_fixture.py")
    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=False)
    repo = args.repo.resolve()
    protocols = args.protocols.resolve()
    protocols_python = protocols / "Scripts" / "python.exe"
    ffmpeg = resolve_ffmpeg(args.ffmpeg, protocols_python)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    video = evidence / "rtsp-panel.mp4"
    subprocess.run([sys.executable, "-B", str(repo / "scripts" / "make_panel_video.py"),
                    "--out", str(video), "--gauges", "4", "--seconds", "15", "--seed", "67"], check=True)
    rtsp = f"rtsp://127.0.0.1:{port}/panel"
    env = {**os.environ, "GAUGEVISION_ALLOW_LOOPBACK_STREAMS": "1",
           "OPENCV_FFMPEG_CAPTURE_OPTIONS": "rtsp_transport;tcp",
           "PYTHONUTF8": "1", "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2",
           "OPENBLAS_NUM_THREADS": "2", "OPENCV_FOR_THREADS_NUM": "2"}
    with (evidence / "rtsp-fixture.log").open("w", encoding="utf-8") as rtsp_log:
        process = subprocess.Popen(
            [sys.executable, "-B", str(script), "--video", str(video), "--ffmpeg", ffmpeg,
             "--port", str(port), "--log", str(evidence / "rtsp-fixture.log"),
             "--drop-every", str(80 if args.minutes < 10 else 540)],
            stdout=rtsp_log, stderr=subprocess.STDOUT, env=env,
        )
        try:
            for _ in range(160):
                if process.poll() is not None:
                    raise RuntimeError("RTSP fixture exited before readiness")
                if "READY " in (evidence / "rtsp-fixture.log").read_text(encoding="utf-8"):
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("RTSP fixture did not report readiness")
            with (evidence / "rtsp-probe.log").open("w", encoding="utf-8") as probe:
                subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
                     "-i", rtsp, "-frames:v", "8", "-f", "null", "-"],
                    stdout=probe, stderr=subprocess.STDOUT, check=True, timeout=25,
                )
            print("FFmpeg decoded eight frames over RTSP/TCP", flush=True)
            with (evidence / "run.log").open("w", encoding="utf-8") as log:
                run = subprocess.run(
                    [sys.executable, "-B", str(repo / "scripts" / "reliability" / "run_soak_transport.py"),
                     "--minutes", str(args.minutes), "--profile", args.profile, "--device", "cpu",
                     "--sources", "2", "--calibrate-panels", "--rtsp", rtsp,
                     "--amqtt", str(protocols / "Scripts" / "amqtt.exe"), "--mqtt-tools-python", str(protocols_python),
                     "--rtsp-legend", str(video.with_suffix(".json")), "--broker-outages",
                     "--out", str(evidence / "result.json")],
                    cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT,
                )
            print(f"GaugeVision harness exited {run.returncode}; see {evidence / 'run.log'}", flush=True)
            return run.returncode
        finally:
            with contextlib.suppress(psutil.NoSuchProcess):
                owned = psutil.Process(process.pid)
                for child in reversed(owned.children(recursive=True)):
                    with contextlib.suppress(psutil.NoSuchProcess):
                        child.terminate()
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())


