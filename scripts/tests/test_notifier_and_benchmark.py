import base64
import json
import math
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from scripts.notifier import NotifierOutbox, default_crop_root, flush_outbox, notify
from shared.schemas import EventEnvelope

SCRIPTS = Path(__file__).resolve().parents[1]
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN1sAAAAASUVORK5CYII=")


@pytest.fixture
def work():
    with TemporaryDirectory(prefix=".test-t24-", dir=SCRIPTS) as directory:
        yield Path(directory)


def _event(crop_path: str | None = None) -> EventEnvelope:
    return EventEnvelope(
        event_id="72ad7f27-f3d4-4a15-baf5-7a1bfd733b6e", timestamp="2026-12-17T08:15:02Z",
        source="gauge_cv", camera_id="cam-01", event_type="GAUGE_STALE", severity="warning",
        status="new", confidence=None, crop_path=crop_path,
        payload={"instrument_id": "g-07", "last_valid_ts": None},
    )


def test_telegram_retries_with_crop_and_webhook_json(work: Path, caplog):
    crops = work / "crops"
    crops.mkdir()
    (crops / "gauge.png").write_bytes(PNG)
    event = _event("crops/gauge.png")
    telegram_calls, webhook_calls, delays = [], [], []
    token = "1234:mock-token"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        if request.url.host == "hooks.test":
            webhook_calls.append(request)
            assert request.headers["Idempotency-Key"] == event.event_id
            assert json.loads(request.content) == event.model_dump(mode="json")
            return httpx.Response(204)
        telegram_calls.append(request)
        assert request.url.path.endswith("/sendPhoto")
        assert request.headers["Content-Type"].startswith("multipart/form-data;")
        assert b'name="photo"; filename="gauge.png"' in request.content
        assert b"Content-Type: image/png" in request.content
        assert PNG in request.content
        if len(telegram_calls) == 1:
            raise httpx.ConnectError("simulated outage", request=request)
        if len(telegram_calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "1"},
                                  json={"ok": False, "parameters": {"retry_after": 2}})
        return httpx.Response(200, json={"ok": True})

    results = notify(event, telegram_token=token, telegram_chat_id="123", webhook_url="https://hooks.test/events",
                     crop_root=work, transport=httpx.MockTransport(handler), sleep=delays.append)
    assert results["telegram"].status == "delivered" and results["telegram"].attempts == 3
    assert results["webhook"].status == "delivered" and len(webhook_calls) == 1
    assert delays == [0.5, 2.0]
    assert token not in caplog.text


def test_webhook_retries_5xx_but_stops_on_4xx():
    statuses = iter([503, 502, 403])
    delays = []
    transport = httpx.MockTransport(lambda request: httpx.Response(next(statuses)))
    result = notify(_event(), webhook_url="https://hooks.test/events", transport=transport,
                    attempts=5, sleep=delays.append)["webhook"]
    assert result.status == "failed" and result.attempts == 3
    assert delays == [0.5, 1.0]


def test_telegram_without_crop_and_dry_run():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/sendMessage")
        assert json.loads(request.content)["chat_id"] == "123"
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    empty = notify(_event(), transport=transport, dry_run=True)
    assert empty["dry_run"].attempts == 0
    result = notify(_event(), telegram_token="1234:mock", telegram_chat_id="123", transport=transport)
    assert result["telegram"].status == "delivered"


def test_benchmark_offline_cli(work: Path):
    output = work / "benchmark.json"
    completed = subprocess.run(
        [sys.executable, str(SCRIPTS / "benchmark_5_0.py"), "--mode", "offline", "--samples", "6",
         "--output", str(output)],
        cwd=SCRIPTS.parent, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=75,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "offline" and report["samples_per_metric"] == 6
    metrics = report["metrics"]
    for key in ("fps", "p95_ms", "incident_write_ms", "incident_read_ms", "incident_round_trip_ms", "rag_ms"):
        assert math.isfinite(metrics[key]) and metrics[key] > 0
    assert metrics["cv_complete_samples"] == metrics["cv_valid_samples"] == 6
    assert "| Metric | Result | Unit |" in completed.stdout
    assert "| FactRAG mock response median |" in completed.stdout
    print(completed.stdout)


def test_notifier_outbox_persists_and_flushes_and_default_crop_root(work: Path, monkeypatch):
    monkeypatch.delenv("CROP_ROOT", raising=False)
    assert default_crop_root() == Path("data/crops")

    outbox_db = work / "notifier_outbox.db"
    failing_transport = httpx.MockTransport(lambda request: httpx.Response(503))
    res = notify(
        _event(),
        webhook_url="https://hooks.test/events",
        outbox_db=outbox_db,
        transport=failing_transport,
        attempts=2,
        sleep=lambda _: None,
    )
    assert res["webhook"].status == "failed"
    outbox = NotifierOutbox(outbox_db)
    assert outbox.count() == 1

    ok_transport = httpx.MockTransport(lambda request: httpx.Response(204))
    summary = flush_outbox(
        outbox_db,
        webhook_url="https://hooks.test/events",
        transport=ok_transport,
        attempts=2,
        sleep=lambda _: None,
    )
    assert summary == {"delivered": 1, "failed": 0, "remaining": 0}
    assert outbox.count() == 0
