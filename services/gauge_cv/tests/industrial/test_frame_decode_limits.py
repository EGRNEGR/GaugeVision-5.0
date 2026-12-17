"""SEC-01: decompression-bomb protection for frames received from the phone WSS (IND-SEC-004).

Baseline (cv2.imdecode directly, as app.main._decode_image does): a 631-byte JPEG
that declares 20000x20000 decodes into a 1.2 GB array, peak RSS ~2.3 GB
(scripts/industrial/jpeg_bomb_probe.py). decode_frame_bytes() must reject it
from the header, before any allocation, and keep decoding real phone frames.
"""
from __future__ import annotations

import asyncio
import struct
import time

import cv2
import numpy as np
import psutil
import pytest

from app import streamer
from app.streamer import FrameBroker, PhoneWorker, decode_frame_bytes, image_header_size


def _encode(ext: str, w: int, h: int) -> bytes:
    img = np.random.default_rng(0).integers(0, 255, (h, w, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(ext, img)
    assert ok
    return buf.tobytes()


def _bomb(side: int) -> bytes:
    data = bytearray(_encode(".jpg", 8, 8))
    i = 2
    while i < len(data):
        marker = data[i + 1]
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            struct.pack_into(">HH", data, i + 5, side, side)
            return bytes(data)
        i += 2 + seg_len
    raise AssertionError("no SOF")


@pytest.mark.parametrize("ext,fmt", [(".jpg", "jpeg"), (".png", "png"), (".webp", "webp")])
@pytest.mark.parametrize("w,h", [(640, 480), (1920, 1080), (1080, 1920), (33, 17)])
def test_header_parser_matches_real_images(ext, fmt, w, h):
    data = _encode(ext, w, h)
    assert image_header_size(data) == (fmt, w, h)
    frame = decode_frame_bytes(data)
    assert frame is not None and frame.shape[:2] == (h, w)


def test_bomb_rejected_without_allocation():
    bomb = _bomb(20000)
    assert len(bomb) < 1024
    proc = psutil.Process()
    rss0 = proc.memory_info().rss
    t0 = time.perf_counter()
    assert decode_frame_bytes(bomb) is None
    dt = time.perf_counter() - t0
    grown_mb = (proc.memory_info().rss - rss0) / 2**20
    assert dt < 0.05, dt
    assert grown_mb < 50, grown_mb


@pytest.mark.parametrize("payload", [b"", b"\xff\xd8", b"GIF89a....", b"BM" + b"\x00" * 64,
                                     b"\x89PNG\r\n\x1a\n" + b"\x00" * 4])
def test_unknown_or_truncated_payloads_rejected(payload):
    assert decode_frame_bytes(payload) is None


@pytest.mark.asyncio
async def test_phone_worker_rejects_oversized_frame():
    broker = FrameBroker()
    w = PhoneWorker("cam-p", "phone_ws", None, broker, asyncio.get_running_loop(), None)
    big = np.zeros((streamer.MAX_DECODE_SIDE, streamer.MAX_DECODE_PIXELS // streamer.MAX_DECODE_SIDE + 8, 3), np.uint8)
    assert w.push_frame(big) is False
    assert broker.latest_frame("cam-p")[0] is None
    assert w.push_frame(np.zeros((480, 640, 3), np.uint8)) is True
