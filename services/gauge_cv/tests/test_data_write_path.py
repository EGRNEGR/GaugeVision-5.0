"""
Путь записи телеметрии сервиса (DATA-01): повтор пачки при сбое SQLite без дублей и фиксация интервалов
недостоверности из `GaugeService._on_reading`. Сервис не запускается целиком (без камер и фоновых задач).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.standard


@pytest_asyncio.fixture
async def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("GAUGEVISION_DB", str(tmp_path / "w.db"))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    from app import db
    from app.main import GaugeService

    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1")
    s = GaugeService()
    s.cameras["c1"] = {"id": "c1", "name": "A", "unit": "МПа", "thresholds": {}}
    yield s, db
    await db.close_db()


def _row(ts: str, key: str, v: float = 1.0):
    return ("c1", ts, v, 10.0, "normal", "МПа", None, "c1", 0, "ok", 0.9, None, key, "3.1.0", "legacy")


async def test_flush_retries_failed_batch_without_duplicates(svc, monkeypatch):
    s, db = svc
    s._db_buffer = [_row("2026-11-30T10:00:00.000+00:00", "k1"), _row("2026-11-30T10:00:01.000+00:00", "k2")]
    real = db.insert_readings

    async def boom(rows):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "insert_readings", boom)
    await s._flush_db()
    assert len(s._db_buffer) == 2 and s.db_flush_dropped_rows == 0          # строки не потеряны
    monkeypatch.setattr(db, "insert_readings", real)
    await s._flush_db()
    assert s._db_buffer == []
    # повторная доставка той же пачки (например, после частичного успеха) не создаёт дублей
    s._db_buffer = [_row("2026-11-30T10:00:00.000+00:00", "k1"), _row("2026-11-30T10:00:02.000+00:00", "k3")]
    await s._flush_db()
    hist = await db.get_history("c1", 10)
    assert len(hist) == 3                                                    # k1, k2, k3: k1 не задвоен


async def test_flush_retry_buffer_is_bounded(svc, monkeypatch):
    s, db = svc
    from app import config

    monkeypatch.setattr(config, "DB_FLUSH_RETRY_MAX_ROWS", 3)

    async def boom(rows):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "insert_readings", boom)
    s._db_buffer = [_row(f"2026-11-30T10:00:0{i}.000+00:00", f"k{i}") for i in range(5)]
    await s._flush_db()
    assert len(s._db_buffer) == 3 and s.db_flush_dropped_rows == 2
    assert [r[12] for r in s._db_buffer] == ["k2", "k3", "k4"]               # потеряны самые старые, счётчик ведётся


async def test_on_reading_records_invalid_intervals_with_reason(svc):
    s, db = svc
    from app import vision

    cam = {"id": "c1", "name": "A", "unit": "МПа", "thresholds": {}, "calibration_rev": 0, "type": "phone_ws",
           "status": "online"}
    bad = vision.GaugeReading(valid=False)
    bad.debug["invalid_reason"] = "dial_not_found"
    good = vision.GaugeReading(valid=True, value=2.0, ema_value=2.0, needle_confidence=0.9, angle=90.0)
    s._on_reading("c1", cam, bad)
    s._on_reading("c1", cam, bad)
    s._on_reading("c1", cam, good)
    assert [q["closed"] for q in s._quality_buffer] == [False, True]
    await s._flush_db()
    (iv,) = await db.list_quality_intervals("c1")
    assert iv["reason"] == "dial_not_found" and iv["reason_class"] == "geometry" and iv["closed"] == 1
    assert iv["n_samples"] == 2 and iv["start_ts"] <= iv["end_ts"]
    # в readings попал только достоверный отсчёт; недостоверные периоды описаны интервалом, а не строками
    hist = await db.get_history("c1", 10)
    assert len(hist) == 1 and hist[0]["value"] == 2.0


async def test_write_is_not_blocked_by_long_running_read(svc):
    """Пока читающее соединение занято долгим запросом, запись телеметрии проходит без ожидания его конца."""
    import asyncio
    import time

    s, db = svc
    started = asyncio.Event()

    async def long_read():
        async with db._reader() as conn:
            started.set()
            cur = await conn.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 15000000) "
                "SELECT COUNT(*) FROM c")
            return (await cur.fetchone())[0]

    task = asyncio.create_task(long_read())
    await started.wait()
    await asyncio.sleep(0.3)
    assert not task.done(), "читающий запрос должен ещё выполняться"
    t0 = time.perf_counter()
    n = await db.insert_readings([_row("2026-11-30T11:00:00.000+00:00", "kw")])
    write_s = time.perf_counter() - t0
    reader_running = not task.done()
    assert n == 1 and write_s < 1.0 and reader_running, (write_s, reader_running)
    assert await task == 15000000
