"""TCP-прокси MQTT 3.1.1 для стенда: шлюз «приложение → брокер» и журнал PUBLISH/PUBACK на проводе.

Зачем: при перезапуске внешнего брокера без постоянных сессий публикация, принятая брокером (PUBACK)
до повторной подписки подписчика стенда, отбрасывается брокером — по семантике MQTT это не потеря
приложения, но стенд засчитывал её как пропуск. Прокси позволяет:
  * держать путь приложения закрытым (`close()`), пока подписчик стенда не восстановил подписку,
    и открыть его (`open()`) после — приложение при этом видит обычный отказ брокера;
  * записать время каждого PUBLISH (seq_id, packet id, DUP) и PUBACK — стадии «отправка MQTT-клиентом»
    и «подтверждение QoS 1» сквозного учёта.

Продукт не меняется: приложение подключается к порту прокси вместо порта брокера.
"""
from __future__ import annotations

import json
import socket
import struct
import threading
import time
from typing import Any


class MqttStreamParser:
    """Инкрементальный разбор потока MQTT 3.1.1 на пакеты (fixed header + remaining length)."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf += data
        out: list[tuple[int, bytes]] = []
        while True:
            if len(self._buf) < 2:
                return out
            mult, length, pos = 1, 0, 1
            while True:
                if pos >= len(self._buf):
                    return out
                byte = self._buf[pos]
                length += (byte & 0x7F) * mult
                mult *= 128
                pos += 1
                if not byte & 0x80:
                    break
                if pos > 4:
                    raise ValueError("malformed MQTT remaining length")
            if len(self._buf) < pos + length:
                return out
            out.append((self._buf[0], bytes(self._buf[pos:pos + length])))
            del self._buf[:pos + length]


def decode_publish(header: int, body: bytes) -> dict[str, Any]:
    qos = (header >> 1) & 0x03
    tlen = struct.unpack(">H", body[:2])[0]
    topic = body[2:2 + tlen].decode("utf-8", "replace")
    pos = 2 + tlen
    pid = None
    if qos:
        pid = struct.unpack(">H", body[pos:pos + 2])[0]
        pos += 2
    seq = None
    try:
        seq = json.loads(body[pos:].decode("utf-8")).get("seq_id")
    except (ValueError, UnicodeDecodeError, AttributeError):
        pass
    return {"topic": topic, "qos": qos, "pid": pid, "dup": bool(header & 0x08), "seq_id": seq}


class MqttGateProxy:
    """Многопоточный TCP-прокси; `events` — журнал (время epoch) подключений, PUBLISH и PUBACK."""

    def __init__(self, upstream_port: int, listen_port: int = 0, host: str = "127.0.0.1",
                 upstream_timeout: float = 5.0) -> None:
        self.host, self.upstream_port, self.upstream_timeout = host, upstream_port, upstream_timeout
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.bind((host, listen_port))
        self._srv.listen(64)
        self.port = int(self._srv.getsockname()[1])
        self._open = threading.Event()
        self._open.set()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._conns: list[tuple[socket.socket, socket.socket]] = []
        self._conn_seq = 0
        self.events: list[dict[str, Any]] = []
        self._thread = threading.Thread(target=self._accept_loop, name="mqtt-gate-accept", daemon=True)

    # --- управление ---
    def start(self) -> "MqttGateProxy":
        self._thread.start()
        return self

    def is_open(self) -> bool:
        return self._open.is_set()

    def close(self) -> None:
        """Закрыть путь: разорвать текущие соединения, новые принимать и сразу закрывать."""
        self._open.clear()
        self._log("gate_closed")
        with self._lock:
            conns, self._conns = self._conns, []
        for pair in conns:
            for s in pair:
                _shutdown(s)

    def open(self) -> None:
        self._open.set()
        self._log("gate_open")

    def stop(self) -> None:
        self._stop.set()
        self.close()
        _shutdown(self._srv)
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    # --- внутреннее ---
    def _log(self, kind: str, **fields: Any) -> None:
        with self._lock:
            self.events.append({"t": time.time(), "event": kind, **fields})

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            if not self._open.is_set():
                self._log("rejected_gate_closed")
                _shutdown(client)
                continue
            threading.Thread(target=self._bridge, args=(client,), daemon=True).start()

    def _bridge(self, client: socket.socket) -> None:
        try:
            upstream = socket.create_connection((self.host, self.upstream_port), timeout=self.upstream_timeout)
            upstream.settimeout(None)
        except OSError as exc:
            self._log("upstream_refused", error=type(exc).__name__)
            _shutdown(client)
            return
        if not self._open.is_set():  # путь закрыли, пока шло подключение к брокеру
            self._log("rejected_gate_closed")
            _shutdown(client)
            _shutdown(upstream)
            return
        with self._lock:
            self._conn_seq += 1
            cid = self._conn_seq
            self._conns.append((client, upstream))
        self._log("connected", conn=cid)
        t_up = threading.Thread(target=self._pump, args=(client, upstream, cid, "c2b"), daemon=True)
        t_up.start()
        self._pump(upstream, client, cid, "b2c")
        t_up.join(timeout=5)
        with self._lock:
            if (client, upstream) in self._conns:
                self._conns.remove((client, upstream))
        self._log("disconnected", conn=cid)

    def _pump(self, src: socket.socket, dst: socket.socket, cid: int, direction: str) -> None:
        parser = MqttStreamParser()
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                # Сначала журнал, потом пересылка: PUBLISH записывается раньше, чем брокер может ответить
                # PUBACK, — иначе поток обратного направления иногда пишет PUBACK первым и пара теряется
                try:
                    packets = parser.feed(data)
                except ValueError:
                    packets = []
                for header, body in packets:
                    ptype = header >> 4
                    if direction == "c2b" and ptype == 3:
                        self._log("publish", conn=cid, **decode_publish(header, body))
                    elif direction == "b2c" and ptype == 4 and len(body) >= 2:
                        self._log("puback", conn=cid, pid=struct.unpack(">H", body[:2])[0])
                    elif direction == "c2b" and ptype == 1:
                        self._log("mqtt_connect", conn=cid)
                dst.sendall(data)
        except OSError:
            pass
        finally:
            _shutdown(src)
            _shutdown(dst)

    def wire_stages(self) -> dict[int, dict[str, Any]]:
        """seq_id -> первая/последняя отправка, число отправок, время PUBACK (по packet id соединения)."""
        out: dict[int, dict[str, Any]] = {}
        last_pub: dict[tuple[int, int], int] = {}
        with self._lock:
            events = list(self.events)
        for ev in events:
            if ev["event"] == "publish" and isinstance(ev.get("seq_id"), int):
                row = out.setdefault(ev["seq_id"], {"first_publish": ev["t"], "publishes": 0, "dup_publishes": 0,
                                                     "puback": None})
                row["publishes"] += 1
                row["dup_publishes"] += int(ev["dup"])
                row["last_publish"] = ev["t"]
                if ev.get("pid") is not None:
                    last_pub[(ev["conn"], ev["pid"])] = ev["seq_id"]
            elif ev["event"] == "puback":
                seq = last_pub.pop((ev["conn"], ev["pid"]), None)
                if seq is not None and out[seq]["puback"] is None:
                    out[seq]["puback"] = ev["t"]
        return out


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass
