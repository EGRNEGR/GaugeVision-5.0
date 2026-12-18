"""Deliver an EventEnvelope over Telegram and/or an HTTP webhook."""

from __future__ import annotations

import argparse
import json
import logging
import math
import mimetypes
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.schemas import EventEnvelope

LOG = logging.getLogger(__name__)
TELEGRAM_API = "https://api.telegram.org"
MAX_PHOTO_BYTES = 10_000_000
DEFAULT_CROP_ROOT = Path("data/crops")

_OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifier_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    event_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(event_id, channel)
);
"""


def default_crop_root() -> Path:
    return Path(os.getenv("CROP_ROOT", str(DEFAULT_CROP_ROOT)))


class NotifierOutbox:
    """Persistent SQLite WAL outbox for notifications that exhausted in-memory retries."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_OUTBOX_SCHEMA)
        return conn

    def enqueue(self, event: EventEnvelope, channel: str, detail: str | None) -> None:
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        payload = event.model_dump_json()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """INSERT INTO notifier_outbox (event_id, channel, event_json, attempts, last_error, created_at, updated_at)
                   VALUES (?, ?, ?, 1, ?, ?, ?)
                   ON CONFLICT(event_id, channel) DO UPDATE SET
                       attempts = notifier_outbox.attempts + 1,
                       last_error = excluded.last_error,
                       updated_at = excluded.updated_at""",
                (event.event_id, channel, payload, detail, now, now),
            )

    def pending(self, *, limit: int = 100) -> list[dict[str, object]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, event_id, channel, event_json, attempts, last_error, created_at, updated_at "
                "FROM notifier_outbox ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def remove(self, row_id: int) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM notifier_outbox WHERE id = ?", (row_id,))

    def record_attempt(self, row_id: int, detail: str | None) -> None:
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE notifier_outbox SET attempts = attempts + 1, last_error = ?, updated_at = ? WHERE id = ?",
                (detail, now, row_id),
            )

    def count(self) -> int:
        if not self.db_path.exists():
            return 0
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM notifier_outbox").fetchone()
            return int(row["n"] if row else 0)


@dataclass(frozen=True)
class Delivery:
    status: str
    attempts: int
    detail: str | None = None


def _retry_after(value: object) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            return 0.0
        try:
            seconds = (parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return max(seconds, 0.0) if math.isfinite(seconds) else 0.0


def _send(
    transport: httpx.BaseTransport,
    channel: str,
    request: Callable[[], httpx.Request],
    event_id: str,
    attempts: int,
    backoff_s: float,
    sleep: Callable[[float], None],
) -> Delivery:
    for attempt in range(1, attempts + 1):
        wait = 0.0
        try:
            response = transport.handle_request(request())
            try:
                code = response.status_code
                wait = _retry_after(response.headers.get("Retry-After"))
                success = response.is_success
                if channel == "telegram" and (success or code == 429):
                    try:
                        body = json.loads(response.read())
                    except ValueError:
                        body = None
                    if isinstance(body, dict):
                        success = success and body.get("ok") is True
                        if not success and response.is_success and type(body.get("error_code")) is int:
                            code = body["error_code"]
                        parameters = body.get("parameters")
                        if code == 429 and isinstance(parameters, dict):
                            wait = max(wait, _retry_after(parameters.get("retry_after")))
                    else:
                        success = False
            finally:
                response.close()
            if success:
                LOG.info("event=%s channel=%s delivered attempt=%d", event_id, channel, attempt)
                return Delivery("delivered", attempt)
            retryable = code == 429 or 500 <= code < 600
            detail = f"HTTP/API {code}" if not 200 <= code < 300 else "invalid Telegram response"
        except httpx.TransportError as exc:
            retryable, detail = True, type(exc).__name__
        if not retryable or attempt == attempts:
            LOG.error("event=%s channel=%s failed attempt=%d (%s)", event_id, channel, attempt, detail)
            return Delivery("failed", attempt, detail)
        wait = max(wait, backoff_s * 2 ** (attempt - 1))
        LOG.warning("event=%s channel=%s attempt=%d (%s), retry in %.2fs", event_id, channel, attempt, detail, wait)
        sleep(wait)
    raise AssertionError("attempts must be positive")


def _load_crop(event: EventEnvelope, crop_root: Path) -> tuple[str, bytes, str] | None:
    if event.crop_path is None:
        return None
    try:
        root = crop_root.resolve()
        path = (root / event.crop_path.replace("\\", "/")).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("crop outside storage or missing")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if not content_type.startswith("image/"):
            raise ValueError("invalid photo type")
        with path.open("rb") as crop:
            content = crop.read(MAX_PHOTO_BYTES + 1)
        if not 0 < len(content) <= MAX_PHOTO_BYTES:
            raise ValueError("invalid photo size")
        return path.name, content, content_type
    except (OSError, ValueError, RuntimeError):
        LOG.warning("event=%s crop unavailable, sending text", event.event_id)
        return None


def notify(
    event: EventEnvelope,
    *,
    telegram_token: str | None = None,
    telegram_chat_id: str | None = None,
    webhook_url: str | None = None,
    crop_root: Path | None = None,
    outbox_db: Path | None = None,
    dry_run: bool = False,
    transport: httpx.BaseTransport | None = None,
    attempts: int = 3,
    backoff_s: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Delivery]:
    """Return one result per destination. An injected transport is owned by its caller."""
    if crop_root is None:
        crop_root = default_crop_root()
    if attempts < 1 or not math.isfinite(backoff_s) or backoff_s < 0:
        raise ValueError("attempts must be positive and backoff non-negative")
    if not dry_run and bool(telegram_token) != bool(telegram_chat_id):
        raise ValueError("Telegram requires both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    channels = []
    if telegram_token or telegram_chat_id:
        channels.append("telegram")
    if webhook_url:
        channels.append("webhook")
    if dry_run:
        LOG.info("event=%s dry run destinations=%s", event.event_id, ",".join(channels) or "none")
        return {channel: Delivery("dry_run", 0) for channel in channels or ["dry_run"]}
    if not channels:
        raise ValueError("Set a Telegram destination or WEBHOOK_URL, or use --dry-run")

    requests: dict[str, Callable[[], httpx.Request]] = {}
    timeout = {phase: 10.0 for phase in ("connect", "read", "write", "pool")}
    if telegram_token:
        if not re.fullmatch(r"[\w:-]+", telegram_token, flags=re.ASCII):
            raise ValueError("Invalid Telegram bot token format")
        photo = _load_crop(event, crop_root)
        text = (f"{event.severity.upper()} {event.event_type}\n{event.source}/{event.camera_id}\n"
                f"{event.timestamp}\n{event.event_id}")
        method = "sendPhoto" if photo else "sendMessage"
        url = f"{TELEGRAM_API}/bot{telegram_token}/{method}"

        def telegram_request() -> httpx.Request:
            if photo:
                return httpx.Request("POST", url, data={"chat_id": telegram_chat_id, "caption": text[:1024]},
                                     files={"photo": photo}, extensions={"timeout": timeout})
            return httpx.Request("POST", url, json={"chat_id": telegram_chat_id, "text": text[:4096]},
                                 extensions={"timeout": timeout})

        requests["telegram"] = telegram_request
    if webhook_url:
        try:
            webhook = httpx.URL(webhook_url)
        except httpx.InvalidURL:
            raise ValueError("Invalid WEBHOOK_URL") from None
        if webhook.scheme not in {"http", "https"} or not webhook.host or webhook.userinfo:
            raise ValueError("WEBHOOK_URL must be HTTP(S) without URL credentials")
        envelope = event.model_dump(mode="json")

        def webhook_request() -> httpx.Request:
            return httpx.Request("POST", webhook, json=envelope, headers={"Idempotency-Key": event.event_id},
                                 extensions={"timeout": timeout})

        requests["webhook"] = webhook_request

    # Sending directly through the transport keeps token-bearing Telegram URLs out of HTTP logs.
    def deliver(active: httpx.BaseTransport) -> dict[str, Delivery]:
        return {channel: _send(active, channel, build, event.event_id, attempts, backoff_s, sleep)
                for channel, build in requests.items()}

    if transport is not None:
        results = deliver(transport)
    else:
        with httpx.HTTPTransport() as default_transport:
            results = deliver(default_transport)

    if outbox_db is not None:
        outbox = NotifierOutbox(outbox_db)
        for channel, result in results.items():
            if result.status == "failed":
                outbox.enqueue(event, channel, result.detail)
    return results


def flush_outbox(
    outbox_db: Path,
    *,
    telegram_token: str | None = None,
    telegram_chat_id: str | None = None,
    webhook_url: str | None = None,
    crop_root: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    attempts: int = 3,
    backoff_s: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    limit: int = 100,
) -> dict[str, int]:
    """Retry persisted undelivered notifications from SQLite outbox."""
    outbox = NotifierOutbox(outbox_db)
    rows = outbox.pending(limit=limit)
    delivered = 0
    failed = 0
    for row in rows:
        channel = str(row["channel"])
        event = EventEnvelope.model_validate_json(str(row["event_json"]))
        res = notify(
            event,
            telegram_token=telegram_token if channel == "telegram" else None,
            telegram_chat_id=telegram_chat_id if channel == "telegram" else None,
            webhook_url=webhook_url if channel == "webhook" else None,
            crop_root=crop_root,
            outbox_db=None,
            transport=transport,
            attempts=attempts,
            backoff_s=backoff_s,
            sleep=sleep,
        )
        delivery = res.get(channel)
        if delivery and delivery.status == "delivered":
            outbox.remove(int(row["id"]))
            delivered += 1
        else:
            outbox.record_attempt(int(row["id"]), delivery.detail if delivery else "missing channel config")
            failed += 1
    return {"delivered": delivered, "failed": failed, "remaining": outbox.count()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", nargs="?", default="-", help="EventEnvelope JSON file or - for stdin")
    parser.add_argument("--crop-root", type=Path, default=default_crop_root())
    parser.add_argument("--outbox-db", type=Path, default=Path(os.getenv("NOTIFIER_OUTBOX_DB", "data/notifier_outbox.db")))
    parser.add_argument("--flush-outbox", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.flush_outbox:
            summary = flush_outbox(
                args.outbox_db,
                telegram_token=os.getenv("TELEGRAM_BOT_TOKEN"),
                telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID"),
                webhook_url=os.getenv("WEBHOOK_URL"),
                crop_root=args.crop_root,
            )
            print(json.dumps(summary))
            return int(summary["failed"] > 0)
        content = sys.stdin.buffer.read() if args.event == "-" else Path(args.event).read_bytes()
        event = EventEnvelope.model_validate_json(content)
        results = notify(event, telegram_token=os.getenv("TELEGRAM_BOT_TOKEN"),
                         telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID"), webhook_url=os.getenv("WEBHOOK_URL"),
                         crop_root=args.crop_root, outbox_db=None if args.dry_run else args.outbox_db,
                         dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps({key: asdict(delivery) for key, delivery in results.items()}))
    return int(any(delivery.status == "failed" for delivery in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
