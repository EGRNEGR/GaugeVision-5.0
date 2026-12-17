"""Child process for store-and-forward chaos scenarios (killed with TerminateProcess/SIGKILL by the runner).

  enqueue --db PATH --n N [--pace S]      buffer N telemetry records (outage on), print "ACK <uuid>" per
                                          record only after enqueue() returned (commit done)
  flush   --db PATH --mqtt-port P         deliver everything pending to the local MQTT broker, print
                                          "DONE <flushed>" when the queue is empty
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")

from app import config  # noqa: E402
from app.scada_gateway import ScadaGateway  # noqa: E402
from app.store_forward import StoreAndForwardBuffer  # noqa: E402


async def enqueue(db: Path, n: int, pace: float) -> None:
    sf = StoreAndForwardBuffer(db_path=db)
    await sf.init()
    await sf.set_outage(True, "chaos: uplink down")
    for i in range(n):
        r = await sf.enqueue(channel_id="chaos", payload_type="telemetry", payload={"i": i})
        print(f"ACK {r['event_uuid']}", flush=True)
        if pace:
            await asyncio.sleep(pace)
    await sf.close()


async def flush(db: Path, port: int) -> None:
    config.MQTT_ENABLED = True
    config.MQTT_HOST = "127.0.0.1"
    config.MQTT_PORT = port
    config.MQTT_TLS = False
    config.MQTT_ACK_TIMEOUT = 2.0
    config.SF_BATCH_DELAY_S = 0.0
    gw = ScadaGateway()
    sf = StoreAndForwardBuffer(db_path=db)
    sf.configure(deliver_cb=gw.deliver_batch)
    await sf.init()
    total = 0
    for _ in range(500):
        res = await sf.flush_pending(max_batches=5)
        total += res.get("flushed", 0)
        print(f"FLUSHED {total}", flush=True)
        if await sf.pending_count() == 0:
            break
        if not res.get("flushed"):
            await asyncio.sleep(0.2)
    print(f"DONE {total}", flush=True)
    await sf.close()
    await gw.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("enqueue", "flush"))
    ap.add_argument("--db", required=True)
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--pace", type=float, default=0.0)
    ap.add_argument("--mqtt-port", type=int, default=0)
    a = ap.parse_args()
    if a.mode == "enqueue":
        asyncio.run(enqueue(Path(a.db), a.n, a.pace))
    else:
        asyncio.run(flush(Path(a.db), a.mqtt_port))
