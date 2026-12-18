"""Publish safety events via HTTP and optional MQTT using a durable SQLite outbox."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import aiosqlite
import httpx
from pydantic import JsonValue

from shared.schemas import EventEnvelope, EventSource, EventType, IncidentStatus, Severity


logger = logging.getLogger(__name__)
_DEFAULT_SEVERITY = {
    EventType.NO_HELMET: Severity.WARNING,
    EventType.NO_VEST: Severity.WARNING,
    EventType.FALL_DETECTED: Severity.CRITICAL,
    EventType.ZONE_INTRUSION: Severity.WARNING,
    EventType.DROWSINESS_ALERT: Severity.CRITICAL,
    EventType.FIRE_SMOKE: Severity.CRITICAL,
    EventType.LOW_LIGHT_DEGRADED: Severity.INFO,
}


def make_event(
    event_type: EventType,
    camera_id: str,
    payload: Mapping[str, JsonValue],
    *,
    timestamp: datetime | None = None,
    severity: Severity | None = None,
    confidence: float | None = None,
    crop_path: str | None = None,
) -> EventEnvelope:
    """Assign a UUID once and validate the safety payload using the shared schema."""
    instant = timestamp if timestamp is not None else datetime.now(timezone.utc)
    if instant.utcoffset() is None:
        raise ValueError("Event timestamp must have a timezone")
    return EventEnvelope(
        event_id=str(uuid4()),
        timestamp=instant.astimezone(timezone.utc).isoformat().removesuffix("+00:00") + "Z",
        source=EventSource.SAFETY_CV,
        camera_id=camera_id,
        event_type=event_type,
        severity=severity or _DEFAULT_SEVERITY.get(event_type, Severity.WARNING),
        status=IncidentStatus.NEW,
        confidence=confidence,
        crop_path=crop_path,
        payload=dict(payload),
    )


class DeliveryError(Exception):
    """A transport did not acknowledge an event. The outbox retains it."""


class GatewayTransport:
    """Use a caller-owned HTTP client with an HTTPS base URL for Secure cookies."""

    def __init__(self, client: httpx.AsyncClient, *, credentials: tuple[str, str] | None = None) -> None:
        self.client = client
        self.credentials = credentials

    async def _login(self, credentials: tuple[str, str]) -> None:
        username, password = credentials
        response = await self.client.post("/api/v1/auth/login", json={"username": username, "password": password})
        response.raise_for_status()
        if not response.cookies.get("gv_session"):
            raise DeliveryError("Gateway login response has no gv_session cookie")

    async def send(self, event: EventEnvelope) -> None:
        credentials = self.credentials
        if credentials is not None and not self.client.cookies.get("gv_session"):
            await self._login(credentials)

        body = event.model_dump(mode="json")
        response = await self.client.post("/api/v1/incidents", json=body)
        if response.status_code == 401 and credentials is not None:
            await self._login(credentials)
            response = await self.client.post("/api/v1/incidents", json=body)
        response.raise_for_status()
        if response.status_code not in (200, 201):
            raise DeliveryError(f"Unexpected Gateway response status {response.status_code}")


class MQTTPublisher(Protocol):
    async def publish(self, topic: str, payload: bytes, *, qos: int, retain: bool) -> None: ...


class MQTTTransport:
    """Broker adapter for aiomqtt 2.x. On Windows use a Selector event loop."""

    def __init__(self, host: str, port: int = 1883, *, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    async def publish(self, topic: str, payload: bytes, *, qos: int, retain: bool) -> None:
        try:
            import aiomqtt
        except ImportError as exc:
            raise DeliveryError("Optional aiomqtt dependency is unavailable") from exc
        try:
            async with aiomqtt.Client(
                self.host, port=self.port, timeout=self.timeout,
                username=os.getenv("MQTT_USERNAME") or None,
                password=os.getenv("MQTT_PASSWORD") or None,
            ) as client:
                await client.publish(topic, payload, qos=qos, retain=retain)
        except (aiomqtt.MqttError, OSError) as exc:
            raise DeliveryError("MQTT broker did not acknowledge the event") from exc


_CREATE_OUTBOX = """
CREATE TABLE IF NOT EXISTS safety_outbox (
    event_id TEXT PRIMARY KEY,
    envelope TEXT NOT NULL,
    gateway_pending INTEGER NOT NULL,
    mqtt_pending INTEGER NOT NULL
)
"""


class EventConnector:
    """Run one connector per outbox. Deliver at least once, with a stable event ID.

    The publisher may call flush on demand or run a retry loop during service uptime.
    Each destination is acknowledged separately so a failure leaves only its work pending.
    """

    def __init__(
        self,
        db_path: str | Path,
        gateway: GatewayTransport | None = None,
        *,
        mqtt: MQTTPublisher | None = None,
        mqtt_prefix: str | None = None,
    ) -> None:
        if gateway is None and mqtt is None:
            raise ValueError("EventConnector requires at least one transport (gateway or mqtt)")
        self.db_path = Path(db_path)
        self.gateway = gateway
        self.mqtt = mqtt
        self.mqtt_prefix = (mqtt_prefix or os.getenv("MQTT_TOPIC_PREFIX", "gaugevision/v1")).strip("/")
        if not self.mqtt_prefix or any(char in self.mqtt_prefix for char in "+#\0"):
            raise ValueError("MQTT topic prefix must be a concrete topic path")
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path, timeout=10, isolation_level=None) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute(_CREATE_OUTBOX)
            yield connection

    @staticmethod
    async def _queued_event(connection: aiosqlite.Connection, event_id: str) -> aiosqlite.Row | None:
        async with connection.execute("SELECT * FROM safety_outbox WHERE event_id = ?", (event_id,)) as cursor:
            return await cursor.fetchone()

    async def publish(self, event: EventEnvelope) -> bool:
        """Persist before sending. Return whether both configured destinations acknowledged."""
        event = EventEnvelope.model_validate(event.model_dump())
        if event.source != EventSource.SAFETY_CV or event.status != IncidentStatus.NEW:
            raise ValueError("The outbox only accepts new safety_cv events")
        async with self._lock, self._connect() as connection:
            await connection.execute(
                "INSERT OR IGNORE INTO safety_outbox VALUES (?, ?, ?, ?)",
                (
                    event.event_id,
                    event.model_dump_json(),
                    int(self.gateway is not None),
                    int(self.mqtt is not None),
                ),
            )
            row = await self._queued_event(connection, event.event_id)
            if row is None:
                raise RuntimeError("Event disappeared from the outbox")
            if EventEnvelope.model_validate_json(row["envelope"]) != event:
                raise ValueError("Event ID is already queued with a different envelope")
            return await self._deliver(connection, row, event)

    async def flush(self, *, limit: int = 100) -> int:
        """Retry a batch of queued events and return the number fully delivered."""
        if limit < 1:
            raise ValueError("Flush limit must be positive")
        completed = 0
        async with self._connect() as connection:
            async with connection.execute("SELECT event_id FROM safety_outbox ORDER BY rowid LIMIT ?", (limit,)) as cursor:
                candidates = await cursor.fetchall()
            for candidate in candidates:
                async with self._lock:
                    row = await self._queued_event(connection, candidate["event_id"])
                    if row is None:
                        continue
                    event = EventEnvelope.model_validate_json(row["envelope"])
                    if await self._deliver(connection, row, event):
                        completed += 1
        return completed

    async def run(self, stop: asyncio.Event, *, retry_interval: float = 5.0) -> None:
        """Replay the outbox on startup and periodically until stop is set."""
        if not isfinite(retry_interval) or retry_interval <= 0:
            raise ValueError("Retry interval must be positive and finite")
        while not stop.is_set():
            await self.flush()
            try:
                await asyncio.wait_for(stop.wait(), timeout=retry_interval)
            except TimeoutError:
                continue

    async def _deliver(
        self, connection: aiosqlite.Connection, row: aiosqlite.Row, event: EventEnvelope
    ) -> bool:
        gateway_pending = bool(row["gateway_pending"])
        mqtt_pending = bool(row["mqtt_pending"])
        if gateway_pending and self.gateway is not None:
            try:
                await self.gateway.send(event)
            except (httpx.HTTPError, DeliveryError, OSError) as exc:
                self._log_pending(event, "Gateway", exc)
            else:
                await connection.execute("UPDATE safety_outbox SET gateway_pending = 0 WHERE event_id = ?", (event.event_id,))
                gateway_pending = False

        if mqtt_pending and self.mqtt is not None:
            topic = f"{self.mqtt_prefix}/events/{event.source}/{event.camera_id}"
            try:
                await self.mqtt.publish(topic, row["envelope"].encode("utf-8"), qos=1, retain=False)
            except (DeliveryError, OSError) as exc:
                self._log_pending(event, "MQTT", exc)
            else:
                await connection.execute("UPDATE safety_outbox SET mqtt_pending = 0 WHERE event_id = ?", (event.event_id,))
                mqtt_pending = False

        if gateway_pending or mqtt_pending:
            return False
        await connection.execute("DELETE FROM safety_outbox WHERE event_id = ?", (event.event_id,))
        return True

    @staticmethod
    def _log_pending(event: EventEnvelope, destination: str, error: Exception) -> None:
        reason = type(error).__name__
        if isinstance(error, httpx.HTTPStatusError):
            reason = f"HTTP {error.response.status_code}"
        logger.warning("Safety event %s pending delivery to %s (%s)", event.event_id, destination, reason)
