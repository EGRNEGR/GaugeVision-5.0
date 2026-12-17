"""Регрессионные тесты корректного и ограниченного по времени завершения (CVP-04 / ENG-H03)."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest


@pytest.mark.asyncio
async def test_stream_manager_stop_all_16_blocked_workers_bounded():
    from app.streamer import CaptureWorker, FrameBroker, StreamManager

    sm = StreamManager(FrameBroker())
    loop = asyncio.get_running_loop()
    release = threading.Event()
    threads: list[threading.Thread] = []
    workers: list[CaptureWorker] = []

    try:
        for i in range(16):
            w = CaptureWorker(f"cam-{i:02d}", "rtsp", "rtsp://127.0.0.1/stream", sm.broker, loop, None)
            t = threading.Thread(target=release.wait, name=f"blk-{i:02d}", daemon=True)
            t.start()
            w._thread = t
            threads.append(t)
            workers.append(w)
            sm._workers[w.cam_id] = w

        t0 = time.monotonic()
        await sm.stop_all()
        elapsed = time.monotonic() - t0

        assert all(w._stop.is_set() for w in workers)
        assert not sm._workers
        assert elapsed <= 3.5, f"stop_all с 16 блокированными воркерами занял {elapsed:.2f}с > 3.5с"
    finally:
        release.set()
        for t in threads:
            t.join(timeout=1.0)


@pytest.mark.asyncio
async def test_stream_manager_stop_all_fast_when_workers_exit_on_stop():
    from app.streamer import CaptureWorker, FrameBroker, StreamManager

    sm = StreamManager(FrameBroker())
    loop = asyncio.get_running_loop()

    for i in range(16):
        w = CaptureWorker(f"fast-{i:02d}", "rtsp", "rtsp://127.0.0.1/stream", sm.broker, loop, None)
        t = threading.Thread(target=w._stop.wait, name=f"fast-{i:02d}", daemon=True)
        t.start()
        w._thread = t
        sm._workers[w.cam_id] = w

    t0 = time.monotonic()
    await sm.stop_all()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8


def test_multigauge_shutdown_pool_recreates_on_next_use():
    from app import multigauge

    pool1 = multigauge.get_pool()
    assert pool1.submit(lambda: 7).result(timeout=2.0) == 7
    multigauge.shutdown_pool()
    assert pool1._shutdown is True
    assert multigauge._POOL is None

    pool2 = multigauge.get_pool()
    assert pool2 is not pool1
    assert pool2._shutdown is False
    assert pool2.submit(lambda: 11).result(timeout=2.0) == 11


@pytest.mark.asyncio
async def test_gauge_service_stop_shuts_down_executors_and_allows_restart(tmp_path, monkeypatch):
    from app import config, main, multigauge, vision

    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "svc.db"))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(tmp_path / "sf.db"))
    monkeypatch.setenv("GAUGEVISION_INCIDENTS_DIR", str(tmp_path / "incidents"))
    monkeypatch.setenv("GAUGEVISION_AUTO_SPECS_DIR", str(tmp_path / "auto_specs"))
    monkeypatch.setenv("GAUGEVISION_VIDEOS_DIR", str(tmp_path / "videos"))
    monkeypatch.setenv("GAUGEVISION_MODBUS_ENABLED", "0")
    monkeypatch.setenv("GAUGEVISION_MQTT_ENABLED", "0")
    monkeypatch.setattr(vision, "yolo_available", lambda: False)

    svc = main.GaugeService()
    block_evt = threading.Event()
    await svc.start()
    try:
        old_exec = svc.executor
        old_analytics = svc.analytics_executor
        old_mg = multigauge.get_pool()

        max_w = getattr(old_exec, "_max_workers", config.VISION_EXECUTOR_WORKERS)
        busy_futs = [old_exec.submit(block_evt.wait, 5.0) for _ in range(max_w)]
        queued_fut = old_exec.submit(lambda: 123)
        assert old_analytics.submit(lambda: "ok").result(timeout=2.0) == "ok"
        assert old_mg.submit(lambda: "mg").result(timeout=2.0) == "mg"

        t0 = time.monotonic()
        await svc.stop()
        elapsed = time.monotonic() - t0

        assert elapsed < 3.5, f"GaugeService.stop() завис: {elapsed:.2f}с"
        assert old_exec._shutdown is True
        assert old_analytics._shutdown is True
        assert old_mg._shutdown is True
        assert queued_fut.cancelled() is True
    finally:
        block_evt.set()
        for f in locals().get("busy_futs", []):
            with pytest.MonkeyPatch.context():
                try:
                    f.result(timeout=1.0)
                except Exception:
                    pass

    # Повторный старт на том же экземпляре GaugeService после stop() должен работать штатно
    await svc.start()
    try:
        assert svc.executor.submit(lambda: 99).result(timeout=2.0) == 99
        assert svc.analytics_executor.submit(lambda: 88).result(timeout=2.0) == 88
        assert multigauge.get_pool().submit(lambda: 77).result(timeout=2.0) == 77
    finally:
        await svc.stop()
