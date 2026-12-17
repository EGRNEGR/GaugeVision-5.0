"""Короткий контролируемый сценарий: доставка Store-and-Forward → MQTT при перезапусках брокера.

Использует настоящий код доставки выбранного коммита (`<repo>/app/store_forward.py`,
`<repo>/app/scada_gateway.py`: StoreAndForwardBuffer + ScadaGateway.deliver_batch + MqttAsyncAdapter)
без CV и HTTP: генератор ставит измерения в очередь через `enqueue()` (как `app/main.py`), фоновый
цикл досылки и живая доставка работают штатно. Внешние участники — как в soak-стенде: брокер amqtt
(останавливается kill и запускается заново без сохранения сессий) и подписчик amqtt.

Между приложением и брокером — `MqttGateProxy` (журнал PUBLISH/PUBACK на проводе). Режимы `--gate`:
  * `none`       — путь всегда открыт (как в soak-стенде цикла 2): гонка «кто раньше подключится
                   к перезапущенному брокеру — приложение с накопленным хвостом или подписчик»;
  * `subscriber` — после перезапуска путь приложения открывается только когда подписчик прислал
                   отметку `subscribed` (исправленная процедура стенда).
`--sink-reconnect-delay` задерживает переподключение подписчика, делая гонку детерминированной.

Сквозной учёт каждого seq_id: создано генератором → записано в хранилище/очередь (строка sf_queue)
→ первый PUBLISH на проводе → PUBACK → отметка `sent` в БД → получено подписчиком → строка удалена
из очереди (квота). Итог: JSON-сводка и CSV по каждому id.

    python scripts/reliability/mqtt_restart_repro.py --repo <worktree> --amqtt <amqtt.exe>
        --tools-python <python с amqtt> --out <dir> [--gate none|subscriber] [--outages 3]
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from mqtt_gate_proxy import MqttGateProxy  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Broker:
    def __init__(self, exe: pathlib.Path, work: pathlib.Path, port: int) -> None:
        self.exe, self.port = exe, port
        self.cfg = work / "amqtt.yaml"
        self.cfg.write_text("listeners:\n  default:\n    type: tcp\n    bind: 127.0.0.1:%d\n"
                            "plugins:\n  amqtt.plugins.authentication.AnonymousAuthPlugin:\n"
                            "    allow_anonymous: true\n" % port, encoding="utf-8")
        self.log = work / "amqtt.log"
        self.proc: subprocess.Popen | None = None
        self.binds: list[float] = []

    def start(self) -> None:
        self.proc = subprocess.Popen([str(self.exe), "-c", str(self.cfg)], stdout=open(self.log, "a"),
                                     stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.5).close()
                self.binds.append(time.time())
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("amqtt did not open its port")

    def stop(self) -> None:
        if self.proc:
            self.proc.kill()
            self.proc.wait(10)
            self.proc = None


def sink_markers(path: pathlib.Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "event" in m:
            out.append(m)
    return out


def sink_receipts(path: pathlib.Path) -> tuple[dict[int, float], int]:
    rx: dict[int, float] = {}
    dup = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        seq = (m.get("payload") or {}).get("seq_id")
        if isinstance(seq, int):
            dup += seq in rx
            rx.setdefault(seq, float(m["rx"]))
    return rx, dup


async def wait_subscribed_after(path: pathlib.Path, after: float, timeout: float) -> float | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for m in sink_markers(path):
            if m["event"] == "subscribed" and m["t"] >= after:
                return float(m["t"])
        await asyncio.sleep(0.05)
    return None


def per_outage(stops: list[float], per_id: list[dict], proxy_events: list[dict],
               subscribed: list[float]) -> list[dict]:
    """Итоги по каждому отключению (все времена — секунды от старта генератора).

    Границы отключений — моменты остановки брокера (момент bind по пробному подключению запаздывает).
    Кто первым вернулся в новую «жизнь» брокера: приложение (первое подключение через прокси после
    остановки) или подписчик (первая отметка `subscribed` после остановки)."""
    out = []
    for i, stop in enumerate(stops):
        nxt = stops[i + 1] if i + 1 < len(stops) else float("inf")
        app_conn = next((e["t"] for e in proxy_events if e["event"] == "connected" and stop < e["t"] < nxt), None)
        sub = next((t for t in subscribed if stop < t < nxt), None)
        acks = [r["puback"] for r in per_id
                if r["puback"] is not None and (app_conn if app_conn is not None else stop) <= r["puback"] < nxt]
        lost = [r["seq_id"] for r in per_id if r["class"] == "acked_while_subscriber_absent"
                and r["puback"] is not None and stop <= r["puback"] < nxt]
        out.append({
            "outage": i + 1, "broker_stop_s": round(stop, 3),
            "app_reconnect_s": None if app_conn is None else round(app_conn, 3),
            "app_first_puback_s": round(min(acks), 3) if acks else None,
            "subscriber_subscribed_s": None if sub is None else round(sub, 3),
            "first_back": None if app_conn is None or sub is None else ("app" if app_conn < sub else "subscriber"),
            "lost_n": len(lost), "first_lost": min(lost) if lost else None, "last_lost": max(lost) if lost else None,
        })
    return out


def reanalyze(out: pathlib.Path) -> dict:
    """Пересчёт итогов по отключениям из сохранённых файлов прогона (per_id.csv, proxy_events.jsonl)."""
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    with (out / "per_id.csv").open(encoding="utf-8") as f:
        rows = [{"seq_id": int(r["seq_id"]), "class": r["class"],
                 "puback": float(r["puback"]) if r["puback"] else None} for r in csv.DictReader(f)]
    events = [json.loads(line) for line in (out / "proxy_events.jsonl").read_text(encoding="utf-8").splitlines() if line]
    summary["lost_ranges_by_outage"] = per_outage([o["stop"] for o in summary["outages"]], rows, events,
                                                  summary["subscriber_subscribed_s"])
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


async def run(args: argparse.Namespace) -> dict:
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    work = pathlib.Path(tempfile.mkdtemp(prefix="gv_mqtt_repro_"))
    broker_port = free_port()
    broker = Broker(args.amqtt.resolve(strict=True), work, broker_port)
    proxy = MqttGateProxy(broker_port).start()
    os.environ.update({
        "GAUGEVISION_MQTT_ENABLED": "1", "GAUGEVISION_MQTT_HOST": "127.0.0.1",
        "GAUGEVISION_MQTT_PORT": str(proxy.port), "GAUGEVISION_SF_DB": str(work / "sf.db"),
        "GAUGEVISION_DB": str(work / "gv.db"),
    })
    sys.path.insert(0, str(args.repo.resolve()))
    from app import scada_gateway, store_forward  # код проверяемого коммита
    commit = subprocess.check_output(["git", "-c", "safe.directory=*", "rev-parse", "HEAD"],
                                     cwd=args.repo, text=True).strip()
    rx_path = out / "sink.jsonl"
    sink_log = (out / "sink.log").open("w", encoding="utf-8")
    sink_env = os.environ.copy()
    sink_env.pop("PYTHONPATH", None)
    broker.start()
    sink = subprocess.Popen([str(args.tools_python), "-B", str(HERE / "mqtt_sink_marked.py"), str(broker_port),
                             str(rx_path), "#", "--reconnect-delay", str(args.sink_reconnect_delay)],
                            env=sink_env, stdout=sink_log, stderr=subprocess.STDOUT)
    if await wait_subscribed_after(rx_path, 0, 30) is None:
        raise RuntimeError("subscriber did not subscribe")

    gateway = scada_gateway.ScadaGateway()
    sf = store_forward.StoreAndForwardBuffer(work / "sf.db")
    sf.configure(deliver_cb=gateway.deliver_batch)
    await gateway.mqtt.connect()
    await gateway.mqtt.start_keepalive()
    await sf.start()

    created: dict[int, float] = {}
    stop_gen = asyncio.Event()

    async def generator() -> None:
        n = 0
        while not stop_gen.is_set():
            for _ in range(args.burst):
                n += 1
                t = time.time()
                res = await sf.enqueue(channel_id=f"cam-{n % 4}", payload_type="telemetry",
                                       payload={"measurement_id": n, "measured_at": t, "value": round(n * 0.01, 3)})
                if res.get("seq_id") is not None:
                    created[int(res["seq_id"])] = t
            await asyncio.sleep(args.interval)

    t0 = time.time()
    gen_task = asyncio.create_task(generator())
    outages = []
    try:
        await asyncio.sleep(args.warmup)
        for _ in range(args.outages):
            o = {"stop": time.time() - t0}
            await asyncio.to_thread(broker.stop)
            await asyncio.sleep(args.outage_s)
            if args.gate == "subscriber":
                proxy.close()
            await asyncio.to_thread(broker.start)
            o["bind"] = broker.binds[-1] - t0
            if args.gate == "subscriber":
                sub_t = await wait_subscribed_after(rx_path, broker.binds[-1] - 0.5, 30)
                o["subscriber_ready"] = None if sub_t is None else sub_t - t0
                proxy.open()
                o["gate_open"] = time.time() - t0
            outages.append(o)
            await asyncio.sleep(args.between_s)
        stop_gen.set()
        await gen_task
        drain_deadline = time.monotonic() + args.drain_timeout
        while await sf.pending_count() and time.monotonic() < drain_deadline:
            await asyncio.sleep(0.5)
        pending_end = await sf.pending_count()
        # дать подписчику принять хвост: ждём, пока не придут все отправленные id или 5 с тишины
        last_seq = max(created) if created else 0
        quiet_deadline = time.monotonic() + 5
        last_n = -1
        while time.monotonic() < quiet_deadline:
            rx, _ = sink_receipts(rx_path) if rx_path.is_file() else ({}, 0)
            if last_seq in rx and len(rx) >= len(created):
                break
            if len(rx) != last_n:
                last_n, quiet_deadline = len(rx), time.monotonic() + 5
            await asyncio.sleep(0.2)
    finally:
        stop_gen.set()
        await sf.close()
        await gateway.mqtt.close()
        sink.terminate()
        sink.wait(10)
        sink_log.close()
        broker.stop()
        proxy.stop()

    rx, dup = sink_receipts(rx_path)
    wire = proxy.wire_stages()
    with sqlite3.connect(work / "sf.db") as con:
        rows = {r[0]: r for r in con.execute(
            "SELECT seq_id, created_at, status, sent_at, batch_id, retry_count FROM sf_queue")}
    markers = sink_markers(rx_path)
    subscribed_at = sorted(m["t"] for m in markers if m["event"] == "subscribed")

    def subscriber_ready_at(t: float) -> bool:
        """Была ли действующая подписка в момент t (последняя отметка до t — subscribed)."""
        state = False
        for m in sorted(markers, key=lambda m: m["t"]):
            if m["t"] > t:
                break
            state = m["event"] == "subscribed"
        return state

    per_id = []
    classes = {"received": 0, "acked_while_subscriber_absent": 0, "acked_while_subscribed_not_received": 0,
               "not_acked_pending": 0, "missing_row": 0}
    for seq in sorted(created):
        row = rows.get(seq)
        w = wire.get(seq, {})
        sent_at = dt.datetime.fromisoformat(row[3]).timestamp() if row and row[3] else None
        puback = w.get("puback")
        rec = {
            "seq_id": seq, "created": created[seq],
            "stored_queued": dt.datetime.fromisoformat(row[1]).timestamp() if row else None,
            "first_publish": w.get("first_publish"), "publishes": w.get("publishes", 0),
            "dup_publishes": w.get("dup_publishes", 0), "puback": puback,
            "marked_sent": sent_at, "status": row[2] if row else "deleted", "retry_count": row[5] if row else None,
            "received": rx.get(seq),
        }
        if seq in rx:
            cls = "received"
        elif row is None:
            cls = "missing_row"
        elif row[2] != "sent":
            cls = "not_acked_pending"
        elif puback is not None and not subscriber_ready_at(puback):
            cls = "acked_while_subscriber_absent"
        else:
            cls = "acked_while_subscribed_not_received"
        rec["class"] = cls
        classes[cls] += 1
        per_id.append(rec)
    with (out / "per_id.csv").open("w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=list(per_id[0].keys()) if per_id else ["seq_id"])
        wr.writeheader()
        for rec in per_id:
            wr.writerow({k: (round(v - t0, 4) if isinstance(v, float) and v > 1e9 else v) for k, v in rec.items()})
    ack_before_sent = sum(1 for r in per_id if r["marked_sent"] and r["puback"] and r["marked_sent"] + 0.005 < r["puback"])
    summary = {
        "commit": commit, "repo": str(args.repo), "gate": args.gate,
        "sink_reconnect_delay_s": args.sink_reconnect_delay, "outage_s": args.outage_s, "outages": outages,
        "broker_binds_s": [round(b - t0, 3) for b in broker.binds],
        "subscriber_subscribed_s": [round(t - t0, 3) for t in subscribed_at],
        "stages": {
            "created": len(created),
            "stored_queued": sum(1 for r in per_id if r["stored_queued"] is not None),
            "published_on_wire": sum(1 for r in per_id if r["first_publish"] is not None),
            "puback": sum(1 for r in per_id if r["puback"] is not None),
            "marked_sent": sum(1 for r in per_id if r["status"] == "sent"),
            "received_unique": sum(1 for r in per_id if r["received"] is not None),
            "received_duplicates": dup,
            "rows_deleted_from_queue": sum(1 for r in per_id if r["status"] == "deleted"),
            "pending_at_end": pending_end,
            "republished_ids": sum(1 for r in per_id if r["publishes"] > 1),
            "marked_sent_before_puback": ack_before_sent,
        },
        "classes": classes,
        "lost_ranges_by_outage": [],
        "work_dir": str(work),
    }
    summary["t0_epoch"] = t0
    summary["lost_ranges_by_outage"] = per_outage(
        [o["stop"] for o in outages],
        [{"seq_id": r["seq_id"], "class": r["class"], "puback": None if r["puback"] is None else r["puback"] - t0}
         for r in per_id],
        [{**e, "t": e["t"] - t0} for e in proxy.events],
        [t - t0 for t in subscribed_at])
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "proxy_events.jsonl").write_text(
        "\n".join(json.dumps({**e, "t": round(e["t"] - t0, 4)}) for e in proxy.events), encoding="utf-8")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reanalyze", type=pathlib.Path, help="только пересчитать итоги сохранённого прогона")
    ap.add_argument("--repo", type=pathlib.Path)
    ap.add_argument("--amqtt", type=pathlib.Path)
    ap.add_argument("--tools-python", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path)
    ap.add_argument("--gate", choices=("none", "subscriber"), default="none")
    ap.add_argument("--sink-reconnect-delay", type=float, default=1.0)
    ap.add_argument("--outages", type=int, default=3)
    ap.add_argument("--outage-s", type=float, default=20.0)
    ap.add_argument("--between-s", type=float, default=15.0)
    ap.add_argument("--warmup", type=float, default=8.0)
    ap.add_argument("--burst", type=int, default=8)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--drain-timeout", type=float, default=60.0)
    args = ap.parse_args()
    if args.reanalyze:
        summary = reanalyze(args.reanalyze)
    else:
        if not (args.repo and args.amqtt and args.tools_python and args.out):
            ap.error("--repo, --amqtt, --tools-python and --out are required")
        summary = asyncio.run(run(args))
    print(json.dumps({k: summary[k] for k in ("commit", "gate", "stages", "classes", "lost_ranges_by_outage")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
