"""Проверка восстановления RTSP на уровне приложения (а не фикстуры).

Фикстура `rtsp_fixture.py` периодически обрывает поток (закрывает зрителей и отвечает 503) и пишет в
журнал моменты `offline`/`online` — это только опорные времена. Все проверяемые величины берутся из
API запущенного приложения (`run.py`, процесс отдельно), опрос каждые `--poll` с:
  * `/api/architecture/streams` — статус канала, `frames_total` (счётчик кадров CaptureWorker
    приложения), `fail_count`, `last_error`;
  * `/api/instruments` — приборы RTSP-источника: id, код, привязка к камере, слот Modbus, отсчёт
    (`reading.ts`, `valid`, `value`), `meas_state`, `conn_state`, возраст кадра/отсчёта.

Для каждого обрыва считается: обнаружение обрыва приложением; публикация отсчёта как текущего во время
обрыва (`meas_state` не из `no_fresh_data`/`no_data` при достоверном значении — нарушение после
`READING_STALE_SECONDS` + шаг опроса); возобновление кадров (рост `frames_total` после `online`
фикстуры); время до статуса `online`; первый новый отсчёт (`reading.ts` позже `online`): задержка
и возраст при первом наблюдении; сохранение идентичности приборов; корректность статуса источника.

    python scripts/reliability/rtsp_app_recovery.py --protocols <venv с imageio_ffmpeg> --out <dir>
        [--minutes 3.0] [--drop-every 45] [--drop-for 15]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import uuid4

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
STALE_STATES = {"no_fresh_data", "no_data"}


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    t = dt.datetime.fromisoformat(value)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def fixture_windows(log_text: str) -> list[dict[str, float]]:
    """Окна обрыва по журналу фикстуры: [{'off': t, 'on': t|None}]."""
    windows: list[dict[str, Any]] = []
    for line in log_text.splitlines():
        parts = line.split(" ", 2)
        if len(parts) < 3 or not parts[1] == "RTSP":
            continue
        try:
            t = float(parts[0])
        except ValueError:
            continue
        if parts[2].startswith("offline"):
            windows.append({"off": t, "on": None})
        elif parts[2].startswith("online") and windows and windows[-1]["on"] is None:
            windows[-1]["on"] = t
    return windows


def presented_as_current(inst: dict[str, Any]) -> bool:
    """Приложение выдаёт отсчёт как текущий (та же логика, что demo.reading_is_live)."""
    rd = inst.get("reading") or {}
    return bool(rd.get("valid")) and rd.get("value") is not None and inst.get("meas_state") not in STALE_STATES


def analyze(samples: list[dict[str, Any]], windows: list[dict[str, float]], *, stale_s: float,
            poll_s: float, recovery_limit_s: float) -> dict[str, Any]:
    """samples: [{'t', 'stream': {...}, 'instruments': [{...}]}] в порядке времени."""
    cycles = []
    identity0 = None
    identity_changes = 0
    for s in samples:
        ident = sorted((i["id"], i.get("code"), i.get("camera_id"), i.get("modbus_slot")) for i in s["instruments"])
        if identity0 is None and ident:
            identity0 = ident
        elif ident and ident != identity0:
            identity_changes += 1
    t_first = samples[0]["t"] if samples else 0.0
    t_last = samples[-1]["t"] if samples else 0.0
    skipped = []
    for w in windows:
        off, on = w["off"], w["on"]
        # Окно засчитывается, только если целиком попало в период наблюдения (после калибровки) и после
        # него осталось время на восстановление; иначе — неполное (не PASS и не FAIL)
        if on is None or off < t_first + poll_s or on + recovery_limit_s + stale_s > t_last:
            skipped.append({"off": off, "on": on})
            continue
        nxt = min((x["off"] for x in windows if x["off"] > on), default=float("inf"))
        during = [s for s in samples if off <= s["t"] < on]
        after = [s for s in samples if on <= s["t"] < nxt]
        detect = next((s["t"] - off for s in during if s["stream"].get("status") != "online"), None)
        guard = off + stale_s + 2 * poll_s
        violations = [
            {"t_after_off_s": round(s["t"] - off, 2), "id": i["id"], "meas_state": i.get("meas_state"),
             "reading_ts_after_off_s": None if _ts((i.get("reading") or {}).get("ts")) is None
             else round(_ts(i["reading"]["ts"]) - off, 2)}
            for s in during if s["t"] >= guard for i in s["instruments"] if presented_as_current(i)
        ]
        bad_status = [round(s["t"] - off, 2) for s in during if s["t"] >= guard
                      and (s["stream"].get("status") == "online" or any(
                          i.get("conn_state") == "connected" for i in s["instruments"]))]
        frames_at_on = max((s["stream"].get("frames_total") or 0 for s in samples if s["t"] <= on), default=0)
        resumed = next((s for s in after if (s["stream"].get("frames_total") or 0) > frames_at_on), None)
        online = next((s for s in after if s["stream"].get("status") == "online"), None)
        first_new = None
        for s in after:
            fresh = [i for i in s["instruments"]
                     if presented_as_current(i) and (_ts((i.get("reading") or {}).get("ts")) or 0) > on]
            if fresh:
                r_ts = max(_ts(i["reading"]["ts"]) for i in fresh)
                first_new = {"observed_after_on_s": round(s["t"] - on, 2),
                             "reading_ts_after_on_s": round(r_ts - on, 2),
                             "age_at_observation_s": round(s["t"] - r_ts, 2),
                             "instruments_fresh": len(fresh), "instruments_total": len(s["instruments"])}
                break
        all_fresh = next((round(s["t"] - on, 2) for s in after if s["instruments"] and all(
            presented_as_current(i) and (_ts((i.get("reading") or {}).get("ts")) or 0) > on
            for i in s["instruments"])), None)
        frames_resumed_s = None if resumed is None else round(resumed["t"] - on, 2)
        cyc = {
            "off_s": round(off, 3), "on_s": round(on, 3), "outage_s": round(on - off, 2),
            "detected_after_off_s": None if detect is None else round(detect, 2),
            "stale_presented_as_current": len(violations), "stale_examples": violations[:5],
            "status_online_during_outage_samples": bad_status[:10],
            "frames_resumed_after_on_s": frames_resumed_s,
            "status_online_after_on_s": None if online is None else round(online["t"] - on, 2),
            "first_new_measurement": first_new, "all_instruments_fresh_after_on_s": all_fresh,
            "fail_count_max_during": max((s["stream"].get("fail_count") or 0 for s in during), default=0),
        }
        cyc["pass"] = bool(
            detect is not None and not violations and not bad_status and frames_resumed_s is not None
            and frames_resumed_s <= recovery_limit_s and first_new is not None
            and first_new["reading_ts_after_on_s"] <= recovery_limit_s + stale_s
        )
        cycles.append(cyc)
    return {
        "cycles": cycles, "cycles_n": len(cycles), "windows_outside_observation": len(skipped),
        "identity": {"initial": identity0, "changes_observed": identity_changes},
        "pass": bool(cycles) and all(c["pass"] for c in cycles) and identity_changes == 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--protocols", type=pathlib.Path, required=True, help="venv с imageio_ffmpeg (ffmpeg)")
    ap.add_argument("--out", type=pathlib.Path, required=True)
    ap.add_argument("--minutes", type=float, default=3.0, help="период наблюдения после калибровки, мин")
    ap.add_argument("--drop-every", type=float, default=45.0)
    ap.add_argument("--drop-for", type=float, default=15.0)
    ap.add_argument("--poll", type=float, default=0.5)
    ap.add_argument("--recovery-limit", type=float, default=30.0,
                    help="предел возобновления кадров после online фикстуры, с (бэкофф 1-2-4-8-15 с + открытие 6 с)")
    args = ap.parse_args()

    import httpx
    sys.path.insert(0, str(HERE))
    from run_soak_transport import free_port, register_panel  # тот же порядок калибровки, что в soak

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    work = pathlib.Path(tempfile.mkdtemp(prefix="gv_rtsp_app_"))
    ffmpeg = subprocess.check_output([str(args.protocols / "Scripts" / "python.exe"), "-B", "-c",
                                      "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"],
                                     text=True).strip()
    video = out / "rtsp-panel.mp4"
    subprocess.run([sys.executable, "-B", str(REPO_ROOT / "scripts" / "make_panel_video.py"), "--out", str(video),
                    "--gauges", "4", "--seconds", "15", "--seed", "67"], check=True)
    rtsp_port, http_port, mb_port = free_port(), free_port(), free_port()
    rtsp = f"rtsp://127.0.0.1:{rtsp_port}/panel"
    fixture_log = out / "rtsp-fixture.log"
    env = {**os.environ, "GAUGEVISION_ALLOW_LOOPBACK_STREAMS": "1", "OPENCV_FFMPEG_CAPTURE_OPTIONS": "rtsp_transport;tcp",
           "PYTHONUTF8": "1", "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2",
           "OPENCV_FOR_THREADS_NUM": "2", "CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu",
           "GAUGEVISION_LAN_IP": "127.0.0.1", "YOLO_OFFLINE": "1", "YOLO_CONFIG_DIR": str(work / "ultralytics_cfg"),
           "GAUGEVISION_HOST": "127.0.0.1", "GAUGEVISION_PORT": str(http_port),
           "GAUGEVISION_DB": str(work / "gv.db"), "GAUGEVISION_SF_DB": str(work / "sf.db"),
           "GAUGEVISION_VIDEOS_DIR": str(work / "videos"), "GAUGEVISION_INCIDENTS_DIR": str(work / "incidents"),
           "GAUGEVISION_AUTO_SPECS_DIR": str(work / "auto_specs"), "GAUGEVISION_DEMO": "1",
           "GAUGEVISION_AUTH_REQUIRED": "1", "GAUGEVISION_MODBUS_ENABLED": "1",
           "GAUGEVISION_MODBUS_HOST": "127.0.0.1", "GAUGEVISION_MODBUS_PORT": str(mb_port),
           "GAUGEVISION_VISION_PROFILE": "balanced", "GAUGEVISION_ADMIN_PASS": uuid4().hex,
           "GAUGEVISION_MQTT_ENABLED": "0"}
    (work / "videos").mkdir(parents=True, exist_ok=True)
    fixture = subprocess.Popen([sys.executable, "-B", str(HERE / "rtsp_fixture.py"), "--video", str(video),
                                "--ffmpeg", ffmpeg, "--port", str(rtsp_port), "--log", str(fixture_log),
                                "--drop-every", str(args.drop_every), "--drop-for", str(args.drop_for)],
                               stdout=fixture_log.open("w", encoding="utf-8"), stderr=subprocess.STDOUT, env=env)
    server_log = (out / "server.log").open("w", encoding="utf-8")
    app = subprocess.Popen([sys.executable, "-B", str(REPO_ROOT / "run.py")], cwd=str(REPO_ROOT), env=env,
                           stdout=server_log, stderr=subprocess.STDOUT)
    samples: list[dict[str, Any]] = []
    try:
        deadline = time.monotonic() + 20
        while "READY " not in fixture_log.read_text(encoding="utf-8"):
            if time.monotonic() > deadline or fixture.poll() is not None:
                raise RuntimeError("RTSP fixture not ready")
            time.sleep(0.1)
        client = httpx.Client(base_url=f"https://127.0.0.1:{http_port}", timeout=15.0, verify=False)
        for _ in range(120):
            try:
                if client.get("/api/health").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("server did not start")
        sys.path.insert(0, str(REPO_ROOT))
        from app import config as app_config
        tok = client.post("/api/auth/login", json={"username": app_config.ADMIN_USERNAME,
                                                   "password": env["GAUGEVISION_ADMIN_PASS"]}).json()["token"]
        hdr = {"Authorization": f"Bearer {tok}"}
        cam = client.post("/api/cameras", headers=hdr, json={"name": "RTSP fixture", "type": "rtsp", "source_url": rtsp,
                                                             "gauge_type": "pressure", "unit": "МПа"})
        cam.raise_for_status()
        cam_id = cam.json()["id"]
        inst_ids = register_panel(client, hdr, cam_id, video.with_suffix(".json"), "RTSP")
        print(f"registered camera {cam_id}, instruments {len(inst_ids)}", flush=True)
        t_end = time.time() + args.minutes * 60
        with (out / "samples.jsonl").open("w", encoding="utf-8") as sf:
            while time.time() < t_end:
                t = time.time()
                try:
                    streams = client.get("/api/architecture/streams", headers=hdr).json()
                    insts = client.get("/api/instruments", headers=hdr).json()
                except (httpx.HTTPError, ValueError) as exc:
                    print(f"poll error: {exc}", flush=True)
                    time.sleep(args.poll)
                    continue
                stream = next((s for s in streams if s.get("id") == cam_id), {})
                rows = [{k: i.get(k) for k in ("id", "code", "camera_id", "modbus_slot", "meas_state", "conn_state",
                                                "frame_age_s", "reading_age_s", "has_fresh_reading")}
                        | {"reading": {k: (i.get("reading") or {}).get(k) for k in ("ts", "last_valid_ts", "valid", "value")}}
                        for i in insts if i.get("id") in inst_ids]
                sample = {"t": t, "stream": {k: stream.get(k) for k in ("status", "frames_total", "fail_count",
                                                                       "last_error", "value", "level")},
                          "instruments": rows}
                samples.append(sample)
                sf.write(json.dumps(sample, ensure_ascii=False) + "\n")
                time.sleep(max(0.0, args.poll - (time.time() - t)))
    finally:
        for p in (app, fixture):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(15)
                except subprocess.TimeoutExpired:
                    p.kill()
        server_log.close()
    windows = fixture_windows(fixture_log.read_text(encoding="utf-8"))
    report = analyze(samples, windows, stale_s=6.0, poll_s=args.poll, recovery_limit_s=args.recovery_limit)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("pass", "cycles_n", "identity")}, ensure_ascii=False), flush=True)
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
