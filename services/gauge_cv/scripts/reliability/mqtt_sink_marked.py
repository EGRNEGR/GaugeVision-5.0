"""Подписчик MQTT стенда (amqtt, отдельное окружение инструментов) с отметками готовности.

Отличие от `reports/final_integration/evidence/e2e/mqtt_sink.py`: в тот же JSONL пишутся служебные
строки без `payload` — `{"event": "subscribed", "t": ...}` после SUBACK и
`{"event": "disconnected", "t": ...}` при потере связи. По ним стенд узнаёт, что подписка
восстановлена после перезапуска брокера, и только тогда открывает путь приложению. Анализ стенда
читает `payload.seq_id` и служебные строки пропускает.

    python mqtt_sink_marked.py <port> <out.jsonl> [topic_filter] [--reconnect-delay S]
"""
import asyncio
import json
import sys
import time

from amqtt.client import MQTTClient
from amqtt.mqtt.constants import QOS_1


def _mark(out: str, event: str, **extra) -> None:
    with open(out, "a", encoding="utf-8") as f:
        f.write(json.dumps({"event": event, "t": time.time(), **extra}) + "\n")


async def main() -> None:
    args = [a for a in sys.argv[1:]]
    delay = 1.0
    if "--reconnect-delay" in args:
        i = args.index("--reconnect-delay")
        delay = float(args[i + 1])
        del args[i:i + 2]
    port, out = int(args[0]), args[1]
    topic = args[2] if len(args) > 2 else "#"
    while True:
        cli = MQTTClient(config={"auto_reconnect": False})
        try:
            await cli.connect(f"mqtt://127.0.0.1:{port}/")
            await cli.subscribe([(topic, QOS_1)])
            _mark(out, "subscribed", topic=topic)
            print(f"SUBSCRIBED {time.time():.3f}", flush=True)
            with open(out, "a", encoding="utf-8") as f:
                while True:
                    msg = await cli.deliver_message()
                    if msg is None:
                        raise ConnectionError("delivery stopped")
                    pkt = msg.publish_packet
                    try:
                        payload = json.loads(pkt.payload.data.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        payload = {"_bytes": len(pkt.payload.data)}
                    f.write(json.dumps({"rx": time.time(), "topic": pkt.variable_header.topic_name,
                                        "payload": payload}, ensure_ascii=False) + "\n")
                    f.flush()
        except Exception as exc:  # брокер остановлен — переподключение
            _mark(out, "disconnected", error=type(exc).__name__)
            print(f"sink: {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(delay)


asyncio.run(main())
