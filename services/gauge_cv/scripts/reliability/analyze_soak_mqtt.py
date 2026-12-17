"""Сквозной учёт MQTT-доставки по сохранённым сырьевым данным soak-прогона.

Источники (все создаёт стенд `cv_next_gen/run_soak_v31.py`, ничего не меняется):
  * `<evidence>/result.json`        — итог стенда, окна отключений, `work_dir`;
  * `<evidence>/result-mqtt.jsonl`  — что получил подписчик (время `rx`, `seq_id`);
  * `<work_dir>/soak_sf.db`         — очередь Store-and-Forward: `created_at` (запись в хранилище и
    постановка в очередь — одна транзакция INSERT ... 'pending'), `sent_at`/`batch_id` (отметка
    `sent` ставится только после PUBACK брокера), `retry_count`;
  * `<work_dir>/amqtt.log`          — запуски брокера (bind) и входящие TCP-подключения.

Для каждого перезапуска брокера определяется: момент bind, первое подтверждение (PUBACK) записи
приложением после bind, первое получение подписчиком после bind. Пропущенный id классифицируется:
  * `acked_before_subscriber_ready` — PUBACK получен приложением в новой «жизни» брокера раньше, чем
    подписчик вновь получил хоть одно сообщение (подписка ещё не восстановлена: брокер без
    постоянных сессий отбрасывает публикацию без подписчиков — это поведение MQTT, а не потеря
    приложения);
  * `acked_with_subscriber` — PUBACK получен, когда подписчик уже принимал сообщения (реальная
    потеря на участке брокер → подписчик или ошибка учёта);
  * `boundary_batch` — PUBACK пачки завершён после первого получения подписчиком, но пачка начата
    до него: подписка восстановилась посреди пачки (в БД хранится только время завершения пачки);
  * `not_sent` — запись не помечена `sent` (не дошла до PUBACK; обычно создана после итогового
    снимка стенда, когда подписчик уже остановлен).

    python scripts/reliability/analyze_soak_mqtt.py <evidence_dir> [--json out.json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sqlite3
import sys

LOG_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3})\] :: \w+ - (.*)$")


def _iso(ts: str | None) -> float | None:
    return dt.datetime.fromisoformat(ts).timestamp() if ts else None


def _log_ts(text: str) -> float:
    # amqtt пишет локальное время хоста без зоны — тот же хост, что и анализ
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f").timestamp()


def broker_epochs(log_path: pathlib.Path) -> list[dict]:
    epochs: list[dict] = []
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LOG_RE.match(line)
        if not m:
            continue
        t, msg = _log_ts(m.group(1)), m.group(2)
        if "bind to" in msg:
            epochs.append({"bind": t, "connections": [], "probe_like": 0})
        elif epochs and msg.startswith("Connection from"):
            epochs[-1]["connections"].append(t)
        elif epochs and "No data to decode MQTT packet fixed header" in msg and msg.startswith("No data"):
            epochs[-1]["probe_like"] += 1
    return epochs


def analyze(evidence: pathlib.Path) -> dict:
    result = json.loads((evidence / "result.json").read_text(encoding="utf-8"))
    work = pathlib.Path(result["work_dir"])
    t0 = float(result["started_at_epoch"])
    rx: dict[int, float] = {}
    dup = 0
    for line in (evidence / "result-mqtt.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        seq = (msg.get("payload") or {}).get("seq_id")
        if isinstance(seq, int):
            if seq in rx:
                dup += 1
            rx.setdefault(seq, float(msg["rx"]))
    with sqlite3.connect(work / "soak_sf.db") as con:
        rows = con.execute(
            "SELECT seq_id, created_at, sent_at, batch_id, retry_count, status FROM sf_queue ORDER BY seq_id"
        ).fetchall()
        max_seq = con.execute("SELECT seq FROM sqlite_sequence WHERE name='sf_queue'").fetchone()
        batch_start = {b: _iso(s) for b, s in con.execute("SELECT batch_id, started_at FROM sf_batches")}
    queue = {r[0]: {"created": _iso(r[1]), "acked": _iso(r[2]), "batch": r[3], "retries": r[4], "status": r[5]}
             for r in rows}
    last_seq = int(max_seq[0]) if max_seq else (max(queue) if queue else 0)
    epochs = broker_epochs(work / "amqtt.log")
    rx_times = sorted(rx.values())
    for i, ep in enumerate(epochs):
        end = epochs[i + 1]["bind"] if i + 1 < len(epochs) else float("inf")
        ep["end"] = end
        ep["first_rx"] = next((t for t in rx_times if ep["bind"] <= t < end), None)
        acks = [q["acked"] for q in queue.values() if q["acked"] and ep["bind"] <= q["acked"] < end]
        ep["first_app_ack"] = min(acks) if acks else None

    def epoch_of(t: float | None) -> int | None:
        if t is None:
            return None
        for i, ep in enumerate(epochs):
            if ep["bind"] <= t < ep["end"]:
                return i
        return None

    stages = {
        "created_in_queue": len(queue), "id_range_last": last_seq,
        "absent_from_queue_table": last_seq - len(queue),  # удалены квотой (evict) или не созданы
        "marked_sent_after_puback": sum(1 for q in queue.values() if q["status"] == "sent"),
        "still_pending": sum(1 for q in queue.values() if q["status"] == "pending"),
        "received_unique": len(rx), "received_duplicates": dup,
        "received_not_in_queue": sum(1 for s in rx if s not in queue),
    }
    missing = [s for s, q in queue.items() if s not in rx]
    classes: dict[str, list[int]] = {"acked_before_subscriber_ready": [], "boundary_batch": [],
                                     "acked_with_subscriber": [], "not_sent": []}
    for s in missing:
        q = queue[s]
        if q["status"] != "sent" or q["acked"] is None:
            classes["not_sent"].append(s)
            continue
        e = epoch_of(q["acked"])
        first_rx = epochs[e]["first_rx"] if e is not None else None
        started = batch_start.get(q["batch"])
        if e is not None and e > 0 and (first_rx is None or q["acked"] <= first_rx):
            classes["acked_before_subscriber_ready"].append(s)
        elif e is not None and e > 0 and started is not None and started <= first_rx < q["acked"]:
            # `sent_at` — время завершения пачки (PUBACK последнего сообщения); подписка восстановилась
            # во время этой пачки: точный момент PUBACK отдельного сообщения в БД не хранится.
            classes["boundary_batch"].append(s)
        else:
            classes["acked_with_subscriber"].append(s)

    def ranges(ids: list[int]) -> list[list[int]]:
        out: list[list[int]] = []
        for s in sorted(ids):
            if out and out[-1][1] == s - 1:
                out[-1][1] = s
            else:
                out.append([s, s])
        return out

    restarts = []
    for i, ep in enumerate(epochs[1:], start=1):
        lost = [s for s in classes["acked_before_subscriber_ready"] + classes["boundary_batch"]
                if epoch_of(queue[s]["acked"]) == i]
        app_first = ep["first_app_ack"]
        sub_first = ep["first_rx"]
        restarts.append({
            "epoch": i, "bind_s": round(ep["bind"] - t0, 3),
            "tcp_connections_s": [round(c - t0, 3) for c in ep["connections"]],
            "app_first_puback_s": round(app_first - t0, 3) if app_first else None,
            "subscriber_first_rx_s": round(sub_first - t0, 3) if sub_first else None,
            "app_before_subscriber": bool(app_first and sub_first and app_first < sub_first),
            "lead_s": round(sub_first - app_first, 3) if app_first and sub_first else None,
            "lost_ids": ranges(lost), "lost_n": len(lost),
        })
    return {
        "evidence": str(evidence), "commit": result.get("commit"), "duration_min": result.get("duration_min"),
        "outages": result.get("outages"), "stages": stages, "missing_total": len(missing),
        "missing_by_class": {k: {"n": len(v), "ranges": ranges(v)} for k, v in classes.items()},
        "not_sent_created_s": [round(queue[s]["created"] - t0, 2) for s in classes["not_sent"]],
        "broker_restarts": restarts,
        "harness_summary": result.get("mqtt_subscriber"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("evidence", type=pathlib.Path)
    ap.add_argument("--json", type=pathlib.Path)
    a = ap.parse_args()
    report = analyze(a.evidence)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
