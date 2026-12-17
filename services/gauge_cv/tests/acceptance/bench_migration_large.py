"""
Стоимость миграции большой БД 3.1 (DATA-01): строится БД схемы 3.1 кодом baseline (каталог `--baseline`),
заполняется напрямую, затем мигрируется текущим кодом с замером времени, копии и проверок.

  python tests/acceptance/bench_migration_large.py --baseline <каталог app 3.1> --rows 2000000 --out result.json
Работает только на временной копии; исходные базы не затрагиваются. Тяжёлый прогон — замок cpu-heavy.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def build_31_schema(baseline: Path, db_file: Path) -> None:
    code = ("import asyncio,sys;sys.path.insert(0,sys.argv[1]);from app import db;"
            "asyncio.run(db.init_db());asyncio.run(db.close_db())")
    env = {**os.environ, "GAUGEVISION_DB": str(db_file), "GAUGEVISION_DEMO": "0"}
    subprocess.run([sys.executable, "-c", code, str(baseline)], env=env, check=True, cwd=str(baseline))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--rows", type=int, default=2_000_000)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="gv_bench_mig_"))
    dbf = tmp / "gaugevision.db"
    build_31_schema(Path(args.baseline), dbf)
    con = sqlite3.connect(dbf)
    con.execute("INSERT INTO cameras (id, name, type, created_at) VALUES ('c1','A','phone_ws','2026-01-01T00:00:00.000+00:00')")
    con.execute("INSERT INTO instruments (id, source_id, is_primary, name, modbus_slot, created_at, updated_at) "
                "VALUES ('c1','c1',1,'A',0,'2026-01-01T00:00:00.000+00:00','2026-01-01T00:00:00.000+00:00')")
    t0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    batch = []
    for s in range(args.rows):
        batch.append(("c1", (t0 + dt.timedelta(seconds=s)).isoformat(timespec="milliseconds"), 5.0 + (s % 100) / 100,
                      90.0, "normal", "c1", 0))
        if len(batch) == 50000:
            con.executemany("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, "
                            "instrument_id, calibration_rev) VALUES (?,?,?,?,?,?,?)", batch)
            batch.clear()
    if batch:
        con.executemany("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, "
                        "instrument_id, calibration_rev) VALUES (?,?,?,?,?,?,?)", batch)
    con.commit()
    con.close()
    size_before = dbf.stat().st_size

    sys.path.insert(0, str(ROOT))
    os.environ["GAUGEVISION_DB"] = str(dbf)
    os.environ["GAUGEVISION_DEMO"] = "0"
    from app import db, db_migrations  # noqa: E402

    t = time.perf_counter()
    await db.init_db()
    total_s = time.perf_counter() - t
    info = await db.get_schema_info()
    problems = await db.check_consistency()
    await db.close_db()
    backups = sorted((tmp / "backups").glob("*.db"))
    res = {"rows": args.rows, "db_mb_before": round(size_before / 1e6, 1), "migrate_total_s": round(total_s, 2),
           "user_version": info["user_version"], "backup_mb": round(backups[0].stat().st_size / 1e6, 1) if backups else None,
           "backup_integrity": db_migrations.verify_database_file(backups[0])["integrity_check"] if backups else None,
           "readings_after": info["table_counts"]["readings"], "consistency_problems": problems}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
