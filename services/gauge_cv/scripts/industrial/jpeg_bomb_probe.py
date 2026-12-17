"""SEC-01 probe: memory/time of cv2.imdecode for a tiny JPEG that declares huge dimensions.

Runs the decode in a fresh subprocess (so the OpenCV pixel limit env var is read at first use)
and reports peak RSS. Usage: python jpeg_bomb_probe.py [--with-limit] [--side 20000]
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import subprocess
import sys
import time


def make_bomb(side: int) -> bytes:
    import cv2
    import numpy as np
    ok, buf = cv2.imencode(".jpg", np.zeros((8, 8, 3), np.uint8))
    data = bytearray(buf.tobytes())
    i = 2
    while i < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            struct.pack_into(">HH", data, i + 5, side, side)  # height, width
            return bytes(data)
        i += 2 + seg_len
    raise RuntimeError("SOF marker not found")


def child(side: int, with_limit: bool) -> None:
    if with_limit:
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
        import app.streamer  # noqa: F401  (sets OpenCV decode limits on import)
    import cv2
    import numpy as np
    import psutil
    bomb = make_bomb(side)
    proc = psutil.Process()
    rss0 = proc.memory_info().rss
    t0 = time.perf_counter()
    img = cv2.imdecode(np.frombuffer(bomb, np.uint8), cv2.IMREAD_COLOR)
    dt = time.perf_counter() - t0
    peak = getattr(proc.memory_info(), "peak_wset", proc.memory_info().rss)
    print(json.dumps({"side": side, "bytes": len(bomb), "with_limit": with_limit,
                      "decoded": img is not None, "shape": None if img is None else list(img.shape),
                      "decode_s": round(dt, 3), "rss_before_mb": round(rss0 / 2**20, 1),
                      "peak_mb": round(peak / 2**20, 1),
                      "env": os.environ.get("OPENCV_IO_MAX_IMAGE_PIXELS")}))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--side", type=int, default=20000)
    ap.add_argument("--with-limit", action="store_true")
    ap.add_argument("--child", action="store_true")
    a = ap.parse_args()
    if a.child:
        child(a.side, a.with_limit)
    else:
        args = [sys.executable, "-I", __file__, "--child", "--side", str(a.side)] + (["--with-limit"] if a.with_limit else [])
        env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCV_IO_")}
        print(subprocess.run(args, capture_output=True, text=True, env=env, timeout=300).stdout.strip())
