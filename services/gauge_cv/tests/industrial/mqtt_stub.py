"""Minimal local MQTT 3.1.1 broker for chaos/reliability tests (loopback only, QoS 0/1).

Fault knobs:
  * fail_after: accept (record + PUBACK) this many PUBLISH packets, then drop the TCP
    connection on the next one without recording it (broker crash before persist);
  * lose_ack_after: record the next PUBLISH but close before PUBACK (ack lost, the
    message *was* received -> an at-least-once duplicate is unavoidable);
  * refuse: close every new connection immediately (broker down);
  * ack_delay: seconds to wait before each PUBACK (slow broker).
"""
from __future__ import annotations

import asyncio
import json
import struct
from typing import Any


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    hdr = await reader.readexactly(1)
    mult, rem = 1, 0
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        rem += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    body = await reader.readexactly(rem) if rem else b""
    return hdr[0], body


class MqttStubBroker:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.connections = 0
        self.fail_after: int | None = None
        self.lose_ack_after: int | None = None
        self.refuse = False
        self.ack_delay = 0.0
        self._writers: set[asyncio.StreamWriter] = set()
        self._accepted = 0
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    async def start(self, port: int = 0) -> int:
        last_exc: Exception | None = None
        candidates = [port] if port else list(range(18200, 18300))
        for p in candidates:
            try:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", p)
                self.port = self._server.sockets[0].getsockname()[1]
                return self.port
            except OSError as exc:
                last_exc = exc
        raise RuntimeError(f"no free port in 18200-18299: {last_exc}")

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def drop_all(self) -> None:
        """Abort every open client connection (broker crash)."""
        for w in list(self._writers):
            w.transport.abort()

    def unique_event_uuids(self, topic_suffix: str | None = None) -> set[str]:
        return {m["payload"].get("event_uuid") for m in self.received
                if m["payload"].get("event_uuid") and (topic_suffix is None or m["topic"].endswith(topic_suffix))}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.add(writer)
        if self.refuse:
            writer.close()
            return
        try:
            while True:
                hdr, body = await _read_packet(reader)
                ptype = hdr >> 4
                if ptype == 1:  # CONNECT
                    writer.write(bytes([0x20, 0x02, 0x00, 0x00]))
                elif ptype == 3:  # PUBLISH
                    qos = (hdr >> 1) & 0x03
                    tlen = struct.unpack(">H", body[:2])[0]
                    topic = body[2:2 + tlen].decode()
                    pos = 2 + tlen
                    pid = None
                    if qos:
                        pid = struct.unpack(">H", body[pos:pos + 2])[0]
                        pos += 2
                    if self.fail_after is not None and self._accepted >= self.fail_after:
                        self.fail_after = None
                        break  # crash before persisting this message
                    payload = json.loads(body[pos:].decode() or "{}")
                    self.received.append({"topic": topic, "payload": payload, "dup": bool(hdr & 0x08)})
                    self._accepted += 1
                    if self.lose_ack_after is not None and self._accepted > self.lose_ack_after:
                        self.lose_ack_after = None
                        break  # message stored, ack lost
                    if self.ack_delay:
                        await asyncio.sleep(self.ack_delay)
                    if qos:
                        writer.write(bytes([0x40, 0x02]) + struct.pack(">H", pid))
                elif ptype == 12:  # PINGREQ
                    writer.write(bytes([0xD0, 0x00]))
                elif ptype == 14:  # DISCONNECT
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
