"""Run bounded RTX 5060 tests with Windows hardware monitoring."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import subprocess
import sys
import time

import psutil

ROOT = pathlib.Path(__file__).resolve().parent.parent
WHEA_QUERY = """
$when = [DateTimeOffset]::Parse($env:GV_WHEA_SINCE).LocalDateTime
$events = @(Get-WinEvent -FilterHashtable @{
    LogName='System'; ProviderName='Microsoft-Windows-WHEA-Logger'; StartTime=$when
} -ErrorAction SilentlyContinue -ErrorVariable gvEventsError)
if ($gvEventsError | Where-Object FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') {
    exit 2
}
$events | Select-Object TimeCreated,Id,LevelDisplayName | ConvertTo-Json -Compress
"""


def whea(since):
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WHEA_QUERY],
                          text=True, capture_output=True, check=True,
                          env={**os.environ, "GV_WHEA_SINCE": since}, timeout=10)
    return json.loads(proc.stdout) if proc.stdout.strip() else []


def gpu_sample():
    numbers = subprocess.check_output(
        ["nvidia-smi", "--id=0", "--query-gpu=temperature.gpu,memory.used,memory.free,utilization.gpu",
         "--format=csv,noheader,nounits"], text=True, timeout=5,
    )
    temp, used, available, load = map(int, numbers.strip().split(","))
    return {"temperature_c": temp, "vram_used_mib": used, "vram_free_mib": available, "utilization_pct": load}


def stop(proc):
    if proc.poll() is not None:
        return
    processes = psutil.Process(proc.pid).children(recursive=True)
    for child in reversed(processes):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    proc.kill()
    proc.wait(timeout=10)


def monitor(name, module, arguments, out):
    begin = datetime.datetime.now(datetime.timezone.utc).isoformat()
    samples = []
    events = []
    reason = None
    t0 = time.monotonic()
    with (out / f"{name}.log").open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", module, *arguments, "--out", str(out / f"{name}.json")],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while proc.poll() is None:
                row = gpu_sample()
                row["elapsed_s"] = round(time.monotonic() - t0, 1)
                samples.append(row)
                events = whea(begin)
                if events:
                    reason = "New WHEA event"
                elif row["temperature_c"] >= 86:
                    reason = "GPU reached 86 C"
                elif time.monotonic() - t0 >= 420:
                    reason = "Stage reached the time limit"
                if reason:
                    break
                time.sleep(2)
            if not reason:
                events = whea(begin)
                if events:
                    reason = "New WHEA event"
                elif proc.returncode != 0:
                    reason = f"Process exited with code {proc.returncode}"
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            reason = f"Monitoring failed: {error}"
        finally:
            stop(proc)
            summary = {
                "started": begin, "test": name, "reason_stopped": reason, "exit_code": proc.returncode,
                "samples": samples, "whea": events,
            }
            (out / f"{name}.hardware.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if reason:
        raise RuntimeError(f"{name}: {reason}")
    print(f"{name}: complete, {len(samples)} hardware samples", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=pathlib.Path, required=True)
    parser.add_argument("--only", choices=("panels", "application"))
    args = parser.parse_args()
    out = args.out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("YOLO_OFFLINE", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    if args.only != "application":
        monitor("gpu_panels", "cv_next_gen.benchmark_local_panels", ["--device", "cuda:0", "--frames", "8"], out)
    if args.only != "panels":
        monitor("gpu_application", "cv_next_gen.run_soak_v31",
                ["--minutes", "2.5", "--device", "cuda:0", "--sources", "2", "--calibrate-panels"], out)


if __name__ == "__main__":
    main()
