"""Регрессия причины «пропусков» MQTT в коротких soak-прогонах цикла 2 (MQTT_DELIVERY_FORENSICS.md).

Настоящий код доставки (StoreAndForwardBuffer + ScadaGateway/MqttAsyncAdapter) против минимального
брокера MQTT 3.1.1 в процессе (без сохранения сессий, как amqtt после kill) и подписчика стенда:

* без шлюза: после перезапуска брокера приложение подключается раньше подписчика, брокер
  подтверждает (PUBACK) и отбрасывает хвост — записи честно помечены `sent`, подписчик их не видел.
  Это свойство MQTT/стенда, а не потеря приложения: тест фиксирует механизм;
* со шлюзом стенда (`MqttGateProxy`, путь приложения открывается после повторной подписки):
  подписчик получает каждый id ровно один раз — исправленная процедура стенда.
"""
from __future__ import annotations

import asyncio
import json
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "reliability"))

from mqtt_gate_proxy import MqttGateProxy, MqttStreamParser, decode_publish  # noqa: E402

from app import config, scada_gateway, store_forward  # noqa: E402


def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    hdr = (await reader.readexactly(1))[0]
    mult, length = 1, 0
    while True:
        b = (await reader.readexactly(1))[0]
        length += (b & 0x7F) * mult
        mult *= 128
        if not b & 0x80:
            break
    return hdr, await reader.readexactly(length)


class TinyBroker:
    """MQTT 3.1.1: CONNECT/PUBLISH QoS1/SUBSCRIBE '#'/PINGREQ; состояние только в памяти."""

    def __init__(self) -> None:
        self.port = 0
        self._server: asyncio.base_events.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._subs: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for w in list(self._writers):
            w.close()
        await self._server.wait_closed()
        self._writers.clear()
        self._subs.clear()  # нет постоянных сессий: подписки теряются вместе с процессом брокера

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            while True:
                hdr, body = await _read_packet(reader)
                ptype = hdr >> 4
                if ptype == 1:
                    writer.write(b"\x20\x02\x00\x00")
                elif ptype == 3:
                    qos = (hdr >> 1) & 3
                    tlen = struct.unpack(">H", body[:2])[0]
                    pos = 2 + tlen
                    if qos:
                        writer.write(b"\x40\x02" + body[pos:pos + 2])
                        pos += 2
                    out = bytes([0x30]) + _enc_len(2 + tlen + len(body) - pos) + body[:2 + tlen] + body[pos:]
                    for sub in list(self._subs):
                        sub.write(out)
                elif ptype == 8:
                    writer.write(b"\x90\x03" + body[:2] + b"\x00")
                    self._subs.add(writer)
                elif ptype == 12:
                    writer.write(b"\xd0\x00")
                elif ptype == 14:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            self._subs.discard(writer)
            writer.close()


class Subscriber:
    """Подписчик стенда: переподключается с задержкой, отмечает моменты восстановления подписки."""

    def __init__(self, port_fn, reconnect_delay: float) -> None:
        self.port_fn, self.delay = port_fn, reconnect_delay
        self.received: list[int] = []
        self.subscribed = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        assert self._task is not None
        self._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await self._task

    async def _run(self) -> None:
        while True:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", self.port_fn())
                cid = b"bench-sink"
                var = b"\x00\x04MQTT\x04\x02\x00\x3c"
                payload = struct.pack(">H", len(cid)) + cid
                writer.write(b"\x10" + _enc_len(len(var) + len(payload)) + var + payload)
                await _read_packet(reader)
                sub = b"\x00\x01" + struct.pack(">H", 1) + b"#" + b"\x01"
                writer.write(b"\x82" + _enc_len(len(sub)) + sub)
                await writer.drain()
                await _read_packet(reader)  # SUBACK
                self.subscribed.set()
                while True:
                    hdr, body = await _read_packet(reader)
                    if hdr >> 4 == 3:
                        seq = decode_publish(hdr, body)["seq_id"]
                        if isinstance(seq, int):
                            self.received.append(seq)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                self.subscribed.clear()
                await asyncio.sleep(self.delay)


@pytest.fixture
def mqtt_on(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MQTT_ENABLED", True)
    monkeypatch.setattr(config, "MQTT_TLS", False)
    monkeypatch.setattr(config, "MQTT_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "MQTT_QOS", 1)
    monkeypatch.setattr(config, "MQTT_ACK_TIMEOUT", 1.0)
    monkeypatch.setattr(config, "MQTT_MAX_RETRIES", 1)
    return tmp_path


async def _scenario(tmp_path: Path, monkeypatch, *, gated: bool) -> tuple[list[int], list[int], set[int]]:
    broker = TinyBroker()
    await broker.start()
    proxy = MqttGateProxy(broker.port, upstream_timeout=1.0).start()
    monkeypatch.setattr(config, "MQTT_PORT", proxy.port)
    sink = Subscriber(lambda: broker.port, reconnect_delay=2.0)
    sink.start()
    await asyncio.wait_for(sink.subscribed.wait(), 5)
    gw = scada_gateway.ScadaGateway()
    sf = store_forward.StoreAndForwardBuffer(tmp_path / "sf.db")
    sf.configure(deliver_cb=gw.deliver_batch)
    await sf.init()
    created: list[int] = []
    try:
        for i in range(3):  # штатная живая доставка
            created.append((await sf.enqueue(channel_id="c", payload_type="telemetry", payload={"i": i}))["seq_id"])
        await broker.stop()  # отключение брокера: хвост копится в очереди
        for i in range(3, 13):
            created.append((await sf.enqueue(channel_id="c", payload_type="telemetry", payload={"i": i}))["seq_id"])
        assert await sf.pending_count() == 10
        if gated:
            proxy.close()
        await broker.start()  # тот же порт, пустое состояние
        if gated:
            # приложение пытается досылать, пока путь закрыт: записи остаются pending, не теряются
            await sf.flush_pending()
            assert await sf.pending_count() == 10
            await asyncio.wait_for(sink.subscribed.wait(), 5)
            proxy.open()
        await sf.flush_pending()  # досылка хвоста сразу после перезапуска брокера
        assert await sf.pending_count() == 0
        await asyncio.wait_for(sink.subscribed.wait(), 5)
        for i in range(13, 15):
            created.append((await sf.enqueue(channel_id="c", payload_type="telemetry", payload={"i": i}))["seq_id"])
        await asyncio.sleep(0.3)
        import sqlite3
        with sqlite3.connect(tmp_path / "sf.db") as con:
            sent = {r[0] for r in con.execute("SELECT seq_id FROM sf_queue WHERE status='sent'")}
        return created, list(sink.received), sent
    finally:
        await gw.mqtt.close()
        await sf.close()
        await sink.stop()
        proxy.stop()
        await broker.stop()


async def test_ungated_restart_loses_backlog_at_broker_not_in_app(mqtt_on, monkeypatch):
    created, received, sent = await _scenario(mqtt_on, monkeypatch, gated=False)
    assert sent == set(created), "приложение пометило sent только подтверждённые PUBACK записи — все"
    missing = [s for s in created if s not in received]
    assert missing == created[3:13], "теряется ровно хвост, подтверждённый брокером до повторной подписки"
    assert len(received) == len(set(received))


async def test_subscriber_gated_restart_delivers_every_id_once(mqtt_on, monkeypatch):
    created, received, sent = await _scenario(mqtt_on, monkeypatch, gated=True)
    assert sent == set(created)
    assert sorted(received) == created
    assert len(received) == len(set(received))


def test_stream_parser_and_wire_stages_pair_publish_with_puback():
    parser = MqttStreamParser()
    payload = json.dumps({"seq_id": 7}).encode()
    pub = bytes([0x32]) + _enc_len(2 + 3 + 2 + len(payload)) + b"\x00\x03a/b" + b"\x00\x05" + payload
    assert parser.feed(pub[:3]) == []
    packets = parser.feed(pub[3:] + b"\xc0\x00")
    assert [h >> 4 for h, _ in packets] == [3, 12]
    info = decode_publish(*packets[0])
    assert info == {"topic": "a/b", "qos": 1, "pid": 5, "dup": False, "seq_id": 7}
    proxy = MqttGateProxy(1)
    try:
        proxy.events = [
            {"t": 1.0, "event": "publish", "conn": 1, **info},
            {"t": 1.5, "event": "puback", "conn": 1, "pid": 5},
        ]
        stages = proxy.wire_stages()
        assert stages[7]["puback"] == 1.5 and stages[7]["publishes"] == 1
    finally:
        proxy.stop()
