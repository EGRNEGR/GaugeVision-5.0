"""REL-01: capture worker lifecycle on camera restart.

Regression for IND-REL-001: after `stop()` the old capture thread (blocked in
`cap.read()`) used to publish one more frame and report `offline` to the event
loop *after* the replacement worker had already reported `online`. The service
then stored `offline` in the DB, emitted a false "link offline" event and kept a
stale status while the camera was actually streaming.
"""
from __future__ import annotations

import asyncio
import threading
import time

import numpy as np
import pytest

from app.streamer import CaptureWorker, FrameBroker


class _BlockingCap:
    """Fake cv2.VideoCapture: first read returns a frame, next read blocks until released."""

    def __init__(self, tag: int, release: threading.Event, block_after: int = 1) -> None:
        self.tag = tag
        self.release_evt = release
        self.block_after = block_after
        self.reads = 0

    def read(self):  # noqa: D401 - cv2 API
        self.reads += 1
        if self.reads > self.block_after:
            self.release_evt.wait(5.0)
        time.sleep(0.01)
        return True, np.full((8, 8, 3), self.tag, np.uint8)

    def set(self, *_a):
        return True

    def isOpened(self):  # noqa: N802 - cv2 API
        return True

    def release(self):
        return None


def _make_worker(cam_id, broker, loop, on_status, cap):
    w = CaptureWorker(cam_id, "rtsp", "rtsp://10.0.0.5/stream", broker, loop, on_status)
    w._open_capture = lambda: cap  # type: ignore[method-assign]
    return w


@pytest.mark.asyncio
async def test_stopped_worker_does_not_override_status_of_replacement():
    broker = FrameBroker()
    published: list[tuple[int, float]] = []
    _orig_publish = broker.publish

    def _rec_publish(cam_id, frame):
        published.append((int(frame[0, 0, 0]), time.monotonic()))
        _orig_publish(cam_id, frame)

    broker.publish = _rec_publish  # type: ignore[method-assign]
    loop = asyncio.get_running_loop()
    events: list[tuple[str, str, float]] = []

    async def on_status(cam_id: str, status: str) -> None:
        events.append((cam_id, status, time.monotonic()))

    release_old = threading.Event()
    old_cap = _BlockingCap(tag=11, release=release_old, block_after=1)
    old = _make_worker("cam-1", broker, loop, on_status, old_cap)
    old.start()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if old.status == "online":
            break
    assert old.status == "online"

    # restart: stop old (still blocked in read), start replacement immediately
    old.stop()
    t_stop = time.monotonic()
    never = threading.Event()
    new_cap = _BlockingCap(tag=22, release=never, block_after=10**9)
    new = _make_worker("cam-1", broker, loop, on_status, new_cap)
    new.start()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if new.status == "online":
            break
    assert new.status == "online"
    # the old thread now returns from read() and finishes
    release_old.set()
    old.join(3.0)
    await asyncio.sleep(0.2)
    snapshot = list(events)

    new.stop()
    never.set()
    new.join(3.0)

    statuses_after_restart = [st for (_, st, _) in snapshot[2:]]  # skip old reconnecting/online
    # while the replacement streams, the service must never be told the camera went offline
    assert "offline" not in statuses_after_restart, snapshot
    assert snapshot[-1][1] == "online", snapshot
    # no frame of the old source is published after stop() was requested
    leaked = [t for (tag, t) in published if tag == 11 and t > t_stop]
    assert not leaked, f"{len(leaked)} frame(s) of the stopped source published after restart"
