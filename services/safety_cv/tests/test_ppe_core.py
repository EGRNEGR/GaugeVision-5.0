import asyncio
import builtins
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx
import numpy as np
import pytest
from pydantic import ValidationError

from services.safety_cv.connector import EventConnector, GatewayTransport, make_event
from services.safety_cv.core.consolidator import EventConsolidatorV3
from services.safety_cv.core.models import (
    BoundingBox, CameraProfile, Detection, FrameDetections, MockDetector, TrackedPerson, YoloDetector,
)
from services.safety_cv.core.ppe_binding import MotionSampler, bind_ppe
from shared.schemas import EventEnvelope, EventSource, EventType, IncidentStatus, Severity


@pytest.fixture
def outbox_path():
    safety_root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(dir=safety_root) as directory:
        yield Path(directory) / "outbox.sqlite3"


def _frame(timestamp_s, *, helmet=True, vest=True, camera_id="cam-02", track_id="trk-14"):
    detector = MockDetector(helmet=helmet, vest=vest, track_id=track_id)
    image = np.zeros((120, 160, 3), dtype=np.uint8)
    return detector.detect(image, camera_id=camera_id, timestamp_s=timestamp_s)


def test_ppe_binds_helmet_to_head_and_vest_to_torso():
    full_ppe, = bind_ppe(_frame(0))
    assert full_ppe.helmet.label == "hardhat"
    assert full_ppe.vest.label == "vest"
    missing_helmet, = bind_ppe(_frame(0, helmet=False))
    assert missing_helmet.helmet is None
    assert missing_helmet.vest.label == "vest"

    first = TrackedPerson("a", BoundingBox(0, 0, 100, 100))
    second = TrackedPerson("b", BoundingBox(25, 0, 125, 100))
    head = Detection("head", BoundingBox(40, 0, 60, 25), 0.9)
    helmet = Detection("hardhat", BoundingBox(44, 0, 56, 15), 0.9)
    misplaced_vest = Detection("vest", BoundingBox(20, 82, 80, 98), 0.9)
    frame = FrameDetections("cam-02", 0, detections=(head, helmet, misplaced_vest), people=(first, second))
    bindings = bind_ppe(frame)
    assert bindings[0].helmet is helmet
    assert bindings[1].helmet is None
    assert all(binding.vest is None for binding in bindings)


def test_fast_pass_confirms_once_per_camera_and_track_during_cooldown():
    consolidator = EventConsolidatorV3()
    for index in range(4):
        assert consolidator.update(_frame(index * 0.5, helmet=False)) == []
    event, = consolidator.update(_frame(2.0, helmet=False))
    assert (event.event_type, event.camera_id, event.track_id, event.timestamp_s) == (
        EventType.NO_HELMET, "cam-02", "trk-14", 2.0,
    )

    for index in range(5, 124):
        assert consolidator.update(_frame(index * 0.5, helmet=False)) == []
        if index <= 9:
            other_camera = consolidator.update(_frame(index * 0.5, helmet=False, camera_id="cam-03"))
            assert [event.camera_id for event in other_camera] == (["cam-03"] if index == 9 else [])
    renewed, = consolidator.update(_frame(62.0, helmet=False))
    assert renewed.event_type == EventType.NO_HELMET

    next_track = EventConsolidatorV3()
    for index in range(5):
        next_track.update(_frame(index * 0.5, helmet=False))
    for index in range(5, 10):
        confirmed = next_track.update(_frame(index * 0.5, helmet=False, track_id="trk-next"))
    assert [event.track_id for event in confirmed] == ["trk-next"]


@pytest.mark.parametrize(("helmet_by_frame", "event_type"), [
    ([True, True, False, False, False], EventType.NO_HELMET),
    ([True, True, False, True, False], None),
    ([True, True, True, True, True], None),
])
def test_sixty_percent_confirmation_and_compliant_frames(helmet_by_frame, event_type):
    consolidator = EventConsolidatorV3()
    events = []
    for index, helmet in enumerate(helmet_by_frame):
        events.extend(consolidator.update(_frame(index * 0.5, helmet=helmet)))
    assert [event.event_type for event in events] == ([event_type] if event_type else [])


def test_motion_sampler_skips_static_frames_and_resamples_them_periodically():
    sampler = MotionSampler(max_skip_s=0.5)
    static = np.zeros((100, 100, 3), dtype=np.uint8)
    moved = static.copy()
    moved[10:60, 20:60] = 255
    assert sampler.should_sample(static, 0.0)
    assert not sampler.should_sample(static, 0.1)
    assert sampler.should_sample(moved, 0.2)
    assert not sampler.should_sample(moved, 0.3)
    assert sampler.should_sample(moved, 0.8)


def test_yolo_without_local_weights_never_imports_ultralytics(outbox_path, monkeypatch):
    import_module = builtins.__import__

    def reject_ultralytics(name, *args, **kwargs):
        assert name != "ultralytics"
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_ultralytics)
    detector = YoloDetector(outbox_path.with_suffix(".pt"))
    frame = detector.detect(np.zeros((64, 64, 3), dtype=np.uint8), camera_id="cam-02", timestamp_s=1,
                            profile=CameraProfile.PROFILE_B_CLOSEUP)
    assert frame.profile == CameraProfile.PROFILE_B_CLOSEUP
    assert frame.available is False
    assert frame.detections == frame.people == ()
    consolidator = EventConsolidatorV3()
    consolidator.update(_frame(0, helmet=False))
    assert consolidator.update(frame) == []
    assert consolidator.update(_frame(2, helmet=False)) == []


@pytest.mark.parametrize(("event_type", "payload", "severity"), [
    (EventType.NO_HELMET, {"track_id": "trk-14"}, Severity.WARNING),
    (EventType.NO_VEST, {"track_id": "trk-14"}, Severity.WARNING),
    (EventType.FALL_DETECTED, {"track_id": None}, Severity.CRITICAL),
    (EventType.ZONE_INTRUSION, {"track_id": "trk-14", "zone_id": "zone-B"}, Severity.WARNING),
    (EventType.DROWSINESS_ALERT, {"track_id": "trk-14"}, Severity.CRITICAL),
    (EventType.FIRE_SMOKE, {"class": "both"}, Severity.CRITICAL),
    (EventType.LOW_LIGHT_DEGRADED, {"reason": "mean_luma_below_threshold"}, Severity.INFO),
])
def test_builds_and_serializes_all_safety_event_types(event_type, payload, severity):
    local_time = datetime(2026, 12, 17, 11, 20, tzinfo=timezone(timedelta(hours=3)))
    event = make_event(event_type, "cam-02", payload, timestamp=local_time, confidence=0.88)
    assert EventEnvelope.model_validate_json(event.model_dump_json()) == event
    assert UUID(event.event_id).version == 4
    assert event.source == EventSource.SAFETY_CV
    assert event.status == IncidentStatus.NEW
    assert event.timestamp == "2026-12-17T08:20:00Z"
    assert event.payload == payload
    assert event.severity == severity


def test_rejects_incorrect_payload_crop_and_event_source():
    with pytest.raises(ValidationError):
        make_event(EventType.FIRE_SMOKE, "cam-02", {"class": "steam"})
    with pytest.raises(ValidationError):
        make_event(EventType.NO_HELMET, "cam-02", {"track_id": "trk-14"}, crop_path="../camera.jpg")
    with pytest.raises(ValidationError):
        make_event(EventType.CAMERA_SHIFTED, "cam-02", {"reason": "shifted"})


class _MockBroker:
    def __init__(self, *, unavailable=False):
        self.unavailable = unavailable
        self.messages = []

    async def publish(self, topic, payload, *, qos, retain):
        if self.unavailable:
            raise ConnectionError("Broker offline")
        self.messages.append((topic, EventEnvelope.model_validate_json(payload), qos, retain))


def test_gateway_login_and_outbox_replay_after_network_failure(outbox_path, monkeypatch):
    monkeypatch.delenv("MQTT_TOPIC_PREFIX", raising=False)
    event = make_event(EventType.NO_HELMET, "cam-02", {"track_id": "trk-14"})
    posted = []
    broker = _MockBroker()

    def handler(request):
        assert request.method == "POST"
        if request.url.path == "/api/v1/auth/login":
            assert json.loads(request.content) == {"username": "shift-lead", "password": "test-password"}
            return httpx.Response(200, headers={"Set-Cookie": "gv_session=local; Path=/; Secure; HttpOnly"})
        assert request.url.path == "/api/v1/incidents"
        assert request.headers["cookie"] == "gv_session=local"
        posted.append(EventEnvelope.model_validate_json(request.content))
        if len(posted) == 1:
            raise httpx.ConnectError("Gateway offline", request=request)
        return httpx.Response(201)

    async def scenario():
        for attempt in range(2):
            async with httpx.AsyncClient(base_url="https://gateway.test", transport=httpx.MockTransport(handler)) as http:
                connector = EventConnector(outbox_path, GatewayTransport(http, credentials=("shift-lead", "test-password")),
                                           mqtt=broker)
                if attempt == 0:
                    assert not await connector.publish(event)
                else:
                    assert await connector.flush() == 1
                    assert await connector.flush() == 0

    asyncio.run(scenario())
    assert posted == [event, event]
    assert broker.messages == [("gaugevision/v1/events/safety_cv/cam-02", event, 1, False)]


def test_outbox_retries_mqtt_only_after_gateway_ack(outbox_path):
    event = make_event(EventType.FIRE_SMOKE, "cam-03", {"class": "smoke"})
    posted = []
    broker = _MockBroker(unavailable=True)

    def handler(request):
        assert request.url.path == "/api/v1/incidents"
        posted.append(EventEnvelope.model_validate_json(request.content))
        return httpx.Response(200)

    async def scenario():
        async with httpx.AsyncClient(base_url="https://gateway.test", transport=httpx.MockTransport(handler)) as http:
            connector = EventConnector(outbox_path, GatewayTransport(http), mqtt=broker, mqtt_prefix="gaugevision/v5")
            assert not await connector.publish(event)
            broker.unavailable = False
            assert await connector.flush() == 1
            assert await connector.flush() == 0

    asyncio.run(scenario())
    assert posted == [event]
    assert broker.messages == [("gaugevision/v5/events/safety_cv/cam-03", event, 1, False)]
