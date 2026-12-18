import asyncio
import logging
import os
import sqlite3

import aiomqtt
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from shared.schemas import CameraId, EventEnvelope, EventSource, UtcTimestamp

from .config import Settings
from .incidents import IncidentFeed
from .realtime import Hub, OPERATOR

logger = logging.getLogger(__name__)
_camera_id = TypeAdapter(CameraId)


class _Telemetry(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, allow_inf_nan=False)
    timestamp: UtcTimestamp
    data: dict[str, JsonValue]
    source: EventSource | None = None
    camera_id: CameraId | None = None


async def dispatch_message(prefix: str, topic: str, raw: bytes, feed: IncidentFeed, hub: Hub) -> None:
    if not topic.startswith(prefix + "/"):
        return
    kind, source, camera_id = topic.removeprefix(prefix + "/").split("/")
    source = EventSource(source)
    _camera_id.validate_python(camera_id)
    if kind == "events":
        event = EventEnvelope.model_validate_json(raw)
        if event.source != source or event.camera_id != camera_id:
            raise ValueError("Event source or camera does not match the topic")
        await feed.create(event)
    elif kind == "telemetry":
        sample = _Telemetry.model_validate_json(raw)
        if sample.source not in {None, source} or sample.camera_id not in {None, camera_id}:
            raise ValueError("Telemetry source or camera does not match the topic")
        hub.publish(OPERATOR, {"type": "telemetry", "data": {
            "source": source.value, "camera_id": camera_id, "timestamp": sample.timestamp, "reading": sample.data,
        }})


async def receive_mqtt(settings: Settings, feed: IncidentFeed, hub: Hub) -> None:
    client_id = os.getenv("MQTT_CLIENT_ID") or f"gaugevision-gateway-{settings.mqtt_prefix.replace('/', '-')}"
    backoff_s = 1
    while True:
        try:
            async with aiomqtt.Client(
                settings.mqtt_host,
                port=settings.mqtt_port,
                username=os.getenv("MQTT_USERNAME") or None,
                password=os.getenv("MQTT_PASSWORD") or None,
                identifier=client_id,
                max_queued_incoming_messages=1024,
            ) as client:
                await client.subscribe(f"{settings.mqtt_prefix}/events/+/+", qos=1)
                await client.subscribe(f"{settings.mqtt_prefix}/telemetry/+/+", qos=0)
                backoff_s = 1
                async for message in client.messages:
                    if message.retain or not isinstance(message.payload, bytes):
                        continue
                    try:
                        await dispatch_message(settings.mqtt_prefix, str(message.topic), message.payload, feed, hub)
                    except (ValidationError, ValueError, HTTPException):
                        logger.warning("Ignoring invalid MQTT message on %s", message.topic)
                    except sqlite3.Error:
                        logger.exception("Database error while processing MQTT message on %s", message.topic)
                    except Exception:
                        logger.exception("Unexpected error while processing MQTT message on %s", message.topic)
        except asyncio.CancelledError:
            raise
        except aiomqtt.MqttError:
            logger.warning("MQTT broker unavailable, retrying in %ss", backoff_s)
            await asyncio.sleep(backoff_s)
            backoff_s = min(backoff_s * 2, 30)
        except Exception:
            logger.exception("Unexpected MQTT subscriber error, retrying in %ss", backoff_s)
            await asyncio.sleep(backoff_s)
            backoff_s = min(backoff_s * 2, 30)
