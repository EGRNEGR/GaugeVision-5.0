"""
Бенчмарк конкурентного доступа к SQLite (DATA-01): задержка записи телеметрии, пока выполняется тяжёлый
аналитический запрос (`get_period_reading_stats` по большой истории).

Запуск (CPU, временная БД, исходные базы не затрагиваются):
  python tests/acceptance/bench_db_concurrency.py --rows 2000000 --out <каталог>/bench.json
Результат — JSON: размеры, время тяжёлого запроса, перцентили задержки записи с нагрузкой и без неё.
Тяжёлый прогон (> 2 млн строк): брать замок cpu-heavy (RESOURCE_SCHEDULE.md).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def pct(vals: list[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, int(q * (len(s) - 1)))] if s else float("nan")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=2_000_000)
    ap.add_argument("--instruments", type=int, default=4)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="gv_bench_db_"))
    os.environ["GAUGEVISION_DB"] = str(tmp / "bench.db")
    os.environ["GAUGEVISION_DEMO"] = "0"
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    from app import db  # noqa: E402

    await db.init_db()
    for k in range(args.instruments):
        await db.create_camera(name=f"I{k}", type="phone_ws", gauge_type="pressure", cam_id=f"i{k}")
    await db.close_db()

    # прямое заполнение (быстрее, чем через API): 1 отсчёт в секунду на прибор подряд
    t0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    per = args.rows // args.instruments
    con = sqlite3.connect(tmp / "bench.db")
    con.execute("PRAGMA synchronous=OFF")
    gen_t = time.perf_counter()
    for k in range(args.instruments):
        iid = f"i{k}"
        batch = []
        for s in range(per):
            ts = (t0 + dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")
            v = 5.0 + (s % 600) / 600.0 + k
            lvl = "alert" if s % 100000 == 99999 else "normal"
            batch.append((iid, ts, v, 90.0, lvl, "МПа", iid, 0))
            if len(batch) == 50000:
                con.executemany("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, unit, "
                                "instrument_id, calibration_rev) VALUES (?,?,?,?,?,?,?,?)", batch)
                batch.clear()
        if batch:
            con.executemany("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, unit, "
                            "instrument_id, calibration_rev) VALUES (?,?,?,?,?,?,?,?)", batch)
    con.commit()
    con.close()
    gen_s = time.perf_counter() - gen_t

    await db.init_db()
    since = t0.isoformat(timespec="milliseconds")

    async def writer(stop: asyncio.Event, out: list[float]) -> None:
        n = 0
        while not stop.is_set():
            ts = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=n)).isoformat(timespec="milliseconds")
            t = time.perf_counter()
            await db.insert_readings([(f"i{n % args.instruments}", ts, 1.0, 1.0, "normal", "МПа", None,
                                       f"i{n % args.instruments}", 0)])
            out.append((time.perf_counter() - t) * 1000.0)
            n += 1
            await asyncio.sleep(0.02)

    async def measure(with_heavy: bool) -> dict:
        lat: list[float] = []
        stop = asyncio.Event()
        task = asyncio.create_task(writer(stop, lat))
        await asyncio.sleep(0.5)
        heavy_s = None
        if with_heavy:
            t = time.perf_counter()
            stats = await db.get_period_reading_stats(since)
            heavy_s = time.perf_counter() - t
            assert stats, "пустая статистика"
        else:
            await asyncio.sleep(2.0)
        stop.set()
        await task
        return {"writes": len(lat), "write_ms_p50": round(pct(lat, 0.5), 2), "write_ms_p95": round(pct(lat, 0.95), 2),
                "write_ms_p99": round(pct(lat, 0.99), 2), "write_ms_max": round(max(lat), 2),
                "heavy_query_s": None if heavy_s is None else round(heavy_s, 2)}

    idle = await measure(False)
    loaded = await measure(True)
    sz = (tmp / "bench.db").stat().st_size
    await db.close_db()
    result = {"rows": per * args.instruments, "instruments": args.instruments, "db_mb": round(sz / 1e6, 1),
              "generate_s": round(gen_s, 1), "idle": idle, "during_heavy_read": loaded,
              "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "machine": platform.platform()}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
