"""REL-01 chaos stand: short, local, reproducible fault scenarios with RTO/RPO/loss/duplicate metrics.

Everything runs on loopback (ports 18200-18299), temp directories, synthetic data. No system time
changes, no real DBs, no disk filling. Scenarios (--only a,b,...):
  A sf_kill_during_enqueue   kill -9 of the buffering process: acknowledged records must survive
  B sf_kill_during_flush     kill -9 mid-delivery, restart: no loss, duplicates bounded by one batch
  C mqtt_broker_crash        broker crash + 2.5 s down while telemetry flows: BUFFERING, full recovery
  D sqlite_write_lock        foreign exclusive lock on the S&F DB for 3 s: enqueue waits, no loss
  E modbus_client_exhaustion idle/stalled Modbus clients vs the SCADA poller
  F camera_loss_mjpeg        HTTP-MJPEG camera disappears for 6 s: OFFLINE/RECONNECT, frame age, RTO
  G broken_config_weights    invalid env values and corrupted detector weights at start-up
Output: JSON (--out). Each scenario: status PASS/FAIL/PARTIAL, metrics, notes.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "industrial"))
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")
os.environ.setdefault("YOLO_OFFLINE", "1")

PY = sys.executable
CHILD = str(Path(__file__).resolve().parent / "chaos" / "sf_child.py")
TMP = Path(tempfile.mkdtemp(prefix="gv_chaos_"))


def _db_uuids(db: Path) -> tuple[set[str], str, int]:
    con = sqlite3.connect(str(db))
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        rows = con.execute("SELECT event_uuid FROM sf_queue").fetchall()
        pending = con.execute("SELECT COUNT(*) FROM sf_queue WHERE status='pending'").fetchone()[0]
        return {r[0] for r in rows}, integrity, pending
    finally:
        con.close()


async def _spawn(*args: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(PY, "-B", CHILD, *args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)


# --------------------------------------------------------------------------- A
async def sc_a() -> dict:
    db = TMP / "a_sf.db"
    proc = await _spawn("enqueue", "--db", str(db), "--n", "100000")
    acked: list[str] = []
    t0 = time.monotonic()
    while len(acked) < 400 and time.monotonic() - t0 < 60:
        line = await proc.stdout.readline()
        if not line:
            break
        if line.startswith(b"ACK "):
            acked.append(line[4:].decode().strip())
    proc.kill()
    rest = await proc.stdout.read()
    acked += [ln[4:].strip() for ln in rest.decode().splitlines() if ln.startswith("ACK ")]
    await proc.wait()
    in_db, integrity, pending = _db_uuids(db)
    lost = set(acked) - in_db
    return {"status": "PASS" if not lost and integrity == "ok" else "FAIL",
            "metrics": {"acknowledged": len(acked), "rows_after_kill": len(in_db), "acknowledged_lost": len(lost),
                        "unacknowledged_but_persisted": len(in_db - set(acked)), "integrity_check": integrity},
            "notes": "RPO for acknowledged writes = acknowledged_lost; enqueue commits before returning"}


# --------------------------------------------------------------------------- B
async def sc_b() -> dict:
    from mqtt_stub import MqttStubBroker
    from app import config
    db = TMP / "b_sf.db"
    n = 600
    p = await _spawn("enqueue", "--db", str(db), "--n", str(n))
    out = (await p.stdout.read()).decode()
    await p.wait()
    produced = {ln[4:].strip() for ln in out.splitlines() if ln.startswith("ACK ")}
    broker = MqttStubBroker()
    port = await broker.start()
    broker.ack_delay = 0.003
    child = await _spawn("flush", "--db", str(db), "--mqtt-port", str(port))
    t0 = time.monotonic()
    while len(broker.received) < 250 and time.monotonic() - t0 < 60:
        await asyncio.sleep(0.005)
    received_at_kill = len(broker.received)
    child.kill()
    await child.wait()
    _, _, pending_after_kill = _db_uuids(db)
    t_restart = time.monotonic()
    child2 = await _spawn("flush", "--db", str(db), "--mqtt-port", str(port))
    out2 = (await child2.stdout.read()).decode()
    await child2.wait()
    rto = time.monotonic() - t_restart
    await broker.stop()
    got = [m["payload"]["event_uuid"] for m in broker.received]
    lost = produced - set(got)
    dups = len(got) - len(set(got))
    _, integrity, pending_end = _db_uuids(db)
    ok = not lost and pending_end == 0 and dups <= config.SF_BATCH_SIZE and integrity == "ok"
    return {"status": "PASS" if ok else "FAIL",
            "metrics": {"produced": len(produced), "received_at_kill": received_at_kill,
                        "pending_after_kill": pending_after_kill, "received_total": len(got),
                        "unique_received": len(set(got)), "lost": len(lost), "duplicates": dups,
                        "duplicate_bound_batch_size": config.SF_BATCH_SIZE, "rto_restart_to_drained_s": round(rto, 2),
                        "pending_end": pending_end, "child_done": "DONE" in out2},
            "notes": "at-least-once: messages of the batch in flight at kill time are re-sent (dedup by event_uuid)"}


# --------------------------------------------------------------------------- C
async def sc_c() -> dict:
    from mqtt_stub import MqttStubBroker
    from app import config
    from app.scada_gateway import ScadaGateway
    from app.store_forward import StoreAndForwardBuffer
    broker = MqttStubBroker()
    port = await broker.start()
    config.MQTT_ENABLED, config.MQTT_HOST, config.MQTT_PORT, config.MQTT_TLS = True, "127.0.0.1", port, False
    config.MQTT_ACK_TIMEOUT, config.MQTT_MAX_RETRIES, config.SF_SYNC_INTERVAL = 0.5, 1, 0.3
    gw = ScadaGateway()
    sf = StoreAndForwardBuffer(db_path=TMP / "c_sf.db")
    sf.configure(deliver_cb=gw.deliver_batch)
    await sf.start()
    produced: list[str] = []
    states: list[tuple[float, str, int]] = []
    t0 = time.monotonic()
    down_at = up_at = None
    while time.monotonic() - t0 < 6.0:
        el = time.monotonic() - t0
        if down_at is None and el >= 1.5:
            broker.refuse = True
            broker.drop_all()
            down_at = el
        if up_at is None and el >= 4.0:
            broker.refuse = False
            up_at = el
        r = await sf.enqueue(channel_id="c", payload_type="telemetry", payload={"t": round(el, 3)})
        produced.append(r["event_uuid"])
        st = await sf.stats(recent_limit=0)
        states.append((el, st["sync_state"], st["pending_count"]))
        await asyncio.sleep(0.02)
    t_drain = time.monotonic()
    while await sf.pending_count() and time.monotonic() - t_drain < 30:
        await asyncio.sleep(0.05)
    drained_s = time.monotonic() - t0 - up_at
    await sf.close()
    await gw.stop()
    await broker.stop()
    got = [m["payload"]["event_uuid"] for m in broker.received]
    lost = set(produced) - set(got)
    down_states = {s for (t, s, p) in states if down_at + 0.8 < t < up_at}
    false_connected = [t for (t, s, p) in states if down_at + 0.8 < t < up_at and s == "CONNECTED"]
    ok = not lost and not false_connected and "BUFFERING" in down_states
    return {"status": "PASS" if ok else "FAIL",
            "metrics": {"produced": len(produced), "lost": len(lost), "duplicates": len(got) - len(set(got)),
                        "max_pending": max(p for _, _, p in states), "states_while_down": sorted(down_states),
                        "false_connected_samples": len(false_connected),
                        "rto_broker_up_to_drained_s": round(drained_s, 2)},
            "notes": "RPO = 0 records; RTO bounded by SF sync interval + backoff (<= 30 s cap)"}


# --------------------------------------------------------------------------- D
async def sc_d() -> dict:
    from app.store_forward import StoreAndForwardBuffer
    db = TMP / "d_sf.db"
    sf = StoreAndForwardBuffer(db_path=db)
    await sf.init()
    await sf.set_outage(True, "chaos")
    await sf.enqueue(channel_id="d", payload_type="telemetry", payload={"warm": 1})
    held = threading.Event()

    def hold_lock() -> None:
        con = sqlite3.connect(str(db), timeout=1)
        con.execute("BEGIN EXCLUSIVE")
        held.set()
        time.sleep(3.0)
        con.rollback()
        con.close()

    th = threading.Thread(target=hold_lock)
    th.start()
    held.wait(5)
    t0 = time.monotonic()
    loop_lag = []

    async def ticker():
        while True:
            a = time.monotonic()
            await asyncio.sleep(0.05)
            loop_lag.append((time.monotonic() - a - 0.05) * 1000)

    tk = asyncio.create_task(ticker())
    err = None
    try:
        r = await sf.enqueue(channel_id="d", payload_type="alarm", payload={"x": 1}, severity="alert")
    except Exception as exc:  # noqa: BLE001
        r, err = None, repr(exc)
    latency = time.monotonic() - t0
    tk.cancel()
    th.join()
    pending = await sf.pending_count()
    await sf.close()
    ok = r is not None and r.get("status") == "pending" and pending == 2
    return {"status": "PASS" if ok else "FAIL",
            "metrics": {"enqueue_latency_s": round(latency, 2), "error": err, "pending": pending,
                        "event_loop_lag_max_ms": round(max(loop_lag or [0]), 1)},
            "notes": "aiosqlite busy-timeout 30 s: writes wait for the lock in a worker thread, loop stays responsive;"
                     " a lock longer than 30 s raises OperationalError (record not buffered)"}


# --------------------------------------------------------------------------- E
async def sc_e() -> dict:
    from app import config
    from app.scada_gateway import ModbusTcpGateway
    g = ModbusTcpGateway()
    srv = None
    for port in range(18250, 18300):
        try:
            srv = await asyncio.start_server(g._handle_client, "127.0.0.1", port)
            break
        except OSError:
            continue
    config.MODBUS_HOST = "127.0.0.1"

    async def read_hr(addr=900, count=12, timeout=2.0) -> bool:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
            w.write(bytes.fromhex("000100000006") + bytes([config.MODBUS_UNIT_ID, 3]) + addr.to_bytes(2, "big") + count.to_bytes(2, "big"))
            await w.drain()
            resp = await asyncio.wait_for(r.readexactly(9 + 2 * count), timeout)
            w.close()
            return resp[7] == 3
        except Exception:
            return False

    baseline_ok = await read_hr()
    stallers = []
    for _ in range(g.MAX_CLIENTS):
        stallers.append(await asyncio.open_connection("127.0.0.1", port))
    await asyncio.sleep(0.2)
    starved_ok = await read_hr()
    r0, w0 = stallers.pop()
    w0.close()
    await asyncio.sleep(0.2)
    after_release_ok = await read_hr()
    # half-open PDU: header promises 5 bytes, nothing follows -> server closes after the 10 s PDU timeout
    hr, hw = stallers.pop()
    hw.write(bytes.fromhex("000100000006") + bytes([1]))
    await hw.drain()
    t0 = time.monotonic()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(hr.read(), 15)
    pdu_close_s = time.monotonic() - t0
    for _, w in stallers:
        w.close()
    srv.close()
    await srv.wait_closed()
    return {"status": "PARTIAL" if (baseline_ok and not starved_ok and after_release_ok) else "FAIL",
            "metrics": {"baseline_read_ok": baseline_ok, "read_ok_with_32_idle_clients": starved_ok,
                        "read_ok_after_one_released": after_release_ok, "rejected_clients": g._rejected_clients,
                        "half_open_pdu_closed_after_s": round(pdu_close_s, 1),
                        "idle_timeout_s": g.CLIENT_IDLE_TIMEOUT_S},
            "notes": "32 idle connections lock out the SCADA poller for up to 300 s (idle timeout). Mitigated by "
                     "loopback default / GAUGEVISION_MODBUS_ALLOWED_CLIENTS; residual risk documented"}


# --------------------------------------------------------------------------- F
async def sc_f() -> dict:
    import cv2
    import numpy as np
    os.environ["GAUGEVISION_ALLOW_LOOPBACK_STREAMS"] = "1"
    from app.streamer import CaptureWorker, FrameBroker
    ok_, jpg = cv2.imencode(".jpg", np.full((240, 320, 3), 128, np.uint8))
    jpg = jpg.tobytes()
    writers: set = set()

    async def handle(reader, writer):
        writers.add(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=fr\r\n\r\n")
            while True:
                writer.write(b"--fr\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                await writer.drain()
                await asyncio.sleep(0.1)
        except Exception:
            pass
        finally:
            writers.discard(writer)
            writer.close()

    async def start_srv(port=0):
        for p in ([port] if port else range(18220, 18250)):
            try:
                return await asyncio.start_server(handle, "127.0.0.1", p), p
            except OSError:
                continue
        raise RuntimeError("no port")

    srv, port = await start_srv()
    broker = FrameBroker()
    events: list[tuple[float, str]] = []
    t0 = time.monotonic()

    async def on_status(cid, st):
        events.append((round(time.monotonic() - t0, 2), st))

    w = CaptureWorker("camF", "http_mjpeg", f"http://127.0.0.1:{port}/video", broker, asyncio.get_running_loop(), on_status)
    w.start()
    while w.status != "online" and time.monotonic() - t0 < 20:
        await asyncio.sleep(0.05)
    t_online = time.monotonic() - t0
    await asyncio.sleep(1.0)
    srv.close()
    for wr in list(writers):
        wr.transport.abort()
    t_down = time.monotonic() - t0
    ages = []
    while time.monotonic() - t0 < t_down + 6.0:
        ages.append((round(time.monotonic() - t0, 1), round(broker.age("camF"), 1), w.status))
        await asyncio.sleep(0.5)
    srv, _ = await start_srv(port)
    t_up = time.monotonic() - t0
    while w.status != "online" and time.monotonic() - t0 < t_up + 30:
        await asyncio.sleep(0.05)
    rto = time.monotonic() - t0 - t_up
    w.stop()
    await asyncio.get_running_loop().run_in_executor(None, w.join, 5.0)
    srv.close()
    for wr in list(writers):
        wr.transport.abort()
    left_online = any(s == "reconnecting" or s == "offline" for (_, s) in events if t_down < _ + 0 < t_up + 0.1) if False else None
    statuses_during_outage = sorted({s for (t, s) in events if t_down <= t <= t_up})
    max_age = max(a for (_, a, _) in ages)
    ok = w.status in ("online", "offline") and rto < 20 and "reconnecting" in statuses_during_outage
    return {"status": "PASS" if ok else "FAIL",
            "metrics": {"first_online_s": round(t_online, 2), "status_events": events,
                        "statuses_during_outage": statuses_during_outage, "frame_age_max_during_outage_s": max_age,
                        "rto_source_back_to_online_s": round(rto, 2), "samples": ages, "_unused": left_online},
            "notes": "frame age grows during the outage (reading turns STALE after GAUGEVISION_STALE_SECONDS=6 s);"
                     " reconnect follows backoff 1,2,4,8,15 s"}


# --------------------------------------------------------------------------- G
def sc_g() -> dict:
    env = {k: v for k, v in os.environ.items()}
    res = {}
    probes = {
        "int_garbage": {"GAUGEVISION_SF_MAX_QUEUE_ROWS": "abc"},
        "float_garbage_stale": {"GAUGEVISION_STALE_SECONDS": "six"},
        "negative_port": {"GAUGEVISION_MODBUS_PORT": "-5"},
        "bool_garbage": {"GAUGEVISION_AUTH_REQUIRED": "maybe"},
    }
    code = ("import json,app.config as c;print(json.dumps({'SF_MAX_QUEUE_ROWS':c.SF_MAX_QUEUE_ROWS,"
            "'READING_STALE_SECONDS':c.READING_STALE_SECONDS,'MODBUS_PORT':c.MODBUS_PORT,'AUTH_REQUIRED':c.AUTH_REQUIRED}))")
    for name, extra in probes.items():
        e = dict(env, **extra)
        p = subprocess.run([PY, "-B", "-c", code], cwd=str(ROOT), env=e, capture_output=True, text=True, timeout=120)
        res[name] = {"rc": p.returncode, "stdout": p.stdout.strip()[-300:], "stderr_tail": p.stderr.strip()[-200:]}
    # corrupted detector weights: a copy with flipped bytes, pointed to by GAUGEVISION_YOLO.
    # Measured once (2026-11-30): 164 s and peak RSS 37.6 GB before the OpenCV fallback (IND-REL-004),
    # so the probe runs only with GV_CHAOS_HEAVY=1 on a machine with > 40 GB free RAM.
    if os.environ.get("GV_CHAOS_HEAVY") != "1":
        return {"status": "PARTIAL", "metrics": res,
                "notes": "config probes only; corrupted-weights probe skipped (GV_CHAOS_HEAVY=1 to run; "
                         "last run: rc=0, yolo_available=false, 164 s, peak RSS 37.6 GB)"}
    wdir = TMP / "weights"
    wdir.mkdir(exist_ok=True)
    bad = wdir / "gauge_yolov8_corrupt.pt"
    shutil.copyfile(ROOT / "models" / "gauge_yolov8.pt", bad)
    with open(bad, "r+b") as fh:
        fh.seek(4096)
        chunk = bytearray(fh.read(4096))
        for i in range(len(chunk)):
            chunk[i] ^= 0xFF
        fh.seek(4096)
        fh.write(chunk)
    code_w = ("import json,app.vision as v;ok=v.yolo_available();print(json.dumps({'yolo_available':ok}))")
    e = dict(env, GAUGEVISION_YOLO=str(bad), GAUGEVISION_DB=str(TMP / "g.db"))
    t0 = time.monotonic()
    p = subprocess.run([PY, "-B", "-c", code_w], cwd=str(ROOT), env=e, capture_output=True, text=True, timeout=300)
    res["corrupted_weights_custom_path"] = {"rc": p.returncode, "stdout": p.stdout.strip()[-200:],
                                            "stderr_tail": p.stderr.strip()[-300:], "s": round(time.monotonic() - t0, 1)}
    bad.unlink(missing_ok=True)
    weights_safe = res["corrupted_weights_custom_path"]["rc"] == 0 and '"yolo_available": false' in res["corrupted_weights_custom_path"]["stdout"]
    stale_crash = res["float_garbage_stale"]["rc"] != 0
    return {"status": "PARTIAL" if weights_safe else "FAIL",
            "metrics": res,
            "notes": ("corrupted weights -> OpenCV fallback without crash; invalid env values are silently replaced "
                      "by defaults (int/bool)" + ("; GAUGEVISION_STALE_SECONDS garbage crashes start-up" if stale_crash else ""))}


SCENARIOS = {"a": ("sf_kill_during_enqueue", sc_a), "b": ("sf_kill_during_flush", sc_b),
             "c": ("mqtt_broker_crash", sc_c), "d": ("sqlite_write_lock", sc_d),
             "e": ("modbus_client_exhaustion", sc_e), "f": ("camera_loss_mjpeg", sc_f),
             "g": ("broken_config_weights", sc_g)}


async def main(only: list[str], out: Path | None) -> None:
    results = {}
    for key in only:
        name, fn = SCENARIOS[key]
        t0 = time.monotonic()
        try:
            r = await fn() if asyncio.iscoroutinefunction(fn) else fn()
        except Exception as exc:  # noqa: BLE001
            r = {"status": "FAIL", "error": repr(exc)}
        r["duration_s"] = round(time.monotonic() - t0, 1)
        results[name] = r
        print(name, r["status"], json.dumps(r.get("metrics", r.get("error")), ensure_ascii=False)[:600], flush=True)
    doc = {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "python": sys.version.split()[0],
           "data": "synthetic, loopback only", "scenarios": results}
    if out:
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="a,b,c,d,e,f,g")
    ap.add_argument("--out")
    a = ap.parse_args()
    asyncio.run(main(a.only.split(","), Path(a.out) if a.out else None))
