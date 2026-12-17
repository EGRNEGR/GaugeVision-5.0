"""
DATA-01: версионируемые миграции БД, резервная копия, откат, идемпотентность записи, история калибровки,
агрегаты хранения (downsampling без потери экстремумов), интервалы недостоверности.

Миграции проверяются на КОПИИ фикстуры БД, созданной кодом 3.1 (tests/fixtures/db31, baseline 142f540).
Исходный файл фикстуры не изменяется (проверяется по SHA-256). Работает на CPU, секунды (marker: standard).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "db31" / "gaugevision_31.sqlite3"
FIXTURE_SHA256 = "5fa406254023efaa32d58fec97f04b58b08641ee0aa354e4ae5ba67235aae5f9"
T0 = dt.datetime(2026, 8, 1, 0, 0, 0, tzinfo=dt.timezone.utc)  # «сегодня» фикстуры

pytestmark = pytest.mark.standard


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def counts(path: Path, tables: list[str] | None = None) -> dict[str, int]:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        names = tables or [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in names}
    finally:
        con.close()


def table_digest(path: Path, sql: str) -> str:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        h = hashlib.sha256()
        for row in con.execute(sql):
            h.update(repr(row).encode("utf-8"))
        return h.hexdigest()
    finally:
        con.close()


@pytest_asyncio.fixture
async def work(tmp_path, monkeypatch):
    """Рабочий каталог с копией фикстуры 3.1; `db` смотрит на эту копию."""
    assert sha256(FIXTURE) == FIXTURE_SHA256, "фикстура изменена: пересоберите её штатным скриптом"
    dbfile = tmp_path / "gaugevision.db"
    shutil.copy2(FIXTURE, dbfile)
    monkeypatch.setenv("GAUGEVISION_DB", str(dbfile))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    from app import db  # noqa: PLC0415

    yield db, dbfile, tmp_path
    await db.close_db()   # соединение закрывается даже при падении теста: иначе следующий тест зависнет


@pytest_asyncio.fixture
async def empty_db(tmp_path, monkeypatch):
    dbfile = tmp_path / "fresh.db"
    monkeypatch.setenv("GAUGEVISION_DB", str(dbfile))
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    from app import db  # noqa: PLC0415

    yield db, dbfile
    await db.close_db()


# ---------------------------------------------------------------------------------------------- миграция 3.1
async def test_migrate_db31_copy_preserves_data_and_makes_verified_backup(work):
    db, dbfile, tmp = work
    from app import db_migrations as mig

    before_counts = counts(dbfile)
    before_readings = table_digest(dbfile, "SELECT id, camera_id, timestamp, value, raw_angle, status_level, "
                                           "unit, run_id, instrument_id, calibration_rev FROM readings ORDER BY id")
    before_events = table_digest(dbfile, "SELECT * FROM events ORDER BY id")
    before_instruments = table_digest(dbfile, "SELECT id, source_id, calibration, calibration_rev, modbus_slot "
                                              "FROM instruments ORDER BY id")
    before_seq = table_digest(dbfile, "SELECT name, seq FROM sqlite_sequence ORDER BY name")
    assert mig.verify_database_file(dbfile)["user_version"] == 0

    await db.init_db()
    info = await db.get_schema_info()
    await db.close_db()

    assert info["user_version"] == mig.LATEST_VERSION == info["latest_version"]
    assert [a["version"] for a in info["applied"]] == [m.version for m in mig.MIGRATIONS]
    assert info["journal_mode"] == "wal"
    assert info["synchronous"] == 1                       # NORMAL, как в 3.1: долговечность не ослаблена
    after_counts = counts(dbfile)
    assert {t: n for t, n in after_counts.items() if t in before_counts} == before_counts
    # данные прежних таблиц не изменены побайтно (по содержимому)
    assert table_digest(dbfile, "SELECT id, camera_id, timestamp, value, raw_angle, status_level, unit, run_id, "
                                "instrument_id, calibration_rev FROM readings ORDER BY id") == before_readings
    assert table_digest(dbfile, "SELECT * FROM events ORDER BY id") == before_events
    assert table_digest(dbfile, "SELECT name, seq FROM sqlite_sequence ORDER BY name") == before_seq
    assert table_digest(dbfile, "SELECT id, source_id, calibration, calibration_rev, modbus_slot "
                                "FROM instruments ORDER BY id") == before_instruments
    # новые столбцы у старых строк — NULL, а не домысленные значения
    con = sqlite3.connect(dbfile)
    try:
        nulls = con.execute("SELECT COUNT(*) FROM readings WHERE quality IS NOT NULL OR confidence IS NOT NULL "
                            "OR source_ts IS NOT NULL OR measurement_key IS NOT NULL OR vision_engine IS NOT NULL "
                            "OR vision_profile IS NOT NULL").fetchone()[0]
        assert nulls == 0
        # история калибровки: по записи на прибор, время начала не придумано
        hist = con.execute("SELECT instrument_id, rev, origin, effective_from FROM calibration_history "
                           "ORDER BY instrument_id").fetchall()
    finally:
        con.close()
    assert hist == [("cam-a", 0, "backfill", None), ("cam-b", 1, "backfill", None),
                    ("cam-c", 0, "backfill", None), ("inst-a2", 0, "backfill", None)]

    # резервная копия: существует, проверена, соответствует состоянию ДО миграции
    backups = sorted((tmp / "backups").glob("*.db"))
    assert len(backups) == 1 and "-v0-" in backups[0].name
    binfo = mig.verify_database_file(backups[0])
    assert binfo == {"integrity_check": "ok", "foreign_key_violations": 0, "user_version": 0}
    assert counts(backups[0]) == before_counts
    assert sha256(FIXTURE) == FIXTURE_SHA256              # исходная фикстура не тронута


async def test_migration_is_idempotent_and_does_not_backup_again(work):
    from app import db_migrations as mig

    db, dbfile, tmp = work
    await db.init_db()
    await db.close_db()
    n_backups = len(list((tmp / "backups").glob("*.db")))
    snapshot = counts(dbfile)
    await db.init_db()
    info = await db.get_schema_info()
    await db.close_db()
    assert info["applied"] and len(info["applied"]) == len(mig.MIGRATIONS)
    assert len(list((tmp / "backups").glob("*.db"))) == n_backups
    assert counts(dbfile) == snapshot


async def test_fresh_database_reaches_latest_without_backup(empty_db):
    db, dbfile = empty_db
    from app import db_migrations as mig

    await db.init_db()
    info = await db.get_schema_info()
    await db.close_db()
    assert info["user_version"] == mig.LATEST_VERSION
    assert not (dbfile.parent / "backups").exists()       # пустую базу копировать нечего


async def test_db31_code_paths_still_work_on_migrated_db(work):
    """Совместимость назад: запросы кода 3.1 (без новых столбцов) выполняются на мигрированной базе."""
    db, dbfile, _ = work
    await db.init_db()
    await db.close_db()
    con = sqlite3.connect(dbfile)
    try:
        con.execute("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, unit, run_id, "
                    "instrument_id, calibration_rev) VALUES ('cam-a', '2026-08-01T00:00:01.000+00:00', 9.0, 1.0, "
                    "'normal', 'МПа', NULL, 'cam-a', 0)")
        row = con.execute("SELECT id, camera_id, instrument_id, timestamp, value, raw_angle, status_level, unit, "
                          "run_id, calibration_rev FROM readings WHERE instrument_id = 'cam-a' "
                          "ORDER BY timestamp DESC, id DESC LIMIT 1").fetchone()
        con.commit()
    finally:
        con.close()
    assert row[4] == 9.0


async def test_failing_migration_rolls_back_and_keeps_backup(work, monkeypatch):
    db, dbfile, tmp = work
    from app import db_migrations as mig

    await db.init_db()                                    # до LATEST
    await db.close_db()
    snapshot = counts(dbfile)

    async def bad(conn):
        await conn.execute("ALTER TABLE readings ADD COLUMN must_not_survive TEXT")
        await conn.execute("CREATE TABLE must_not_exist (x INTEGER)")
        raise RuntimeError("сбой посреди миграции")

    monkeypatch.setattr(mig, "MIGRATIONS", (*mig.MIGRATIONS, mig.Migration(99, "bad", bad)))
    with pytest.raises(mig.MigrationError):
        await db.init_db()
    await db.close_db()
    con = sqlite3.connect(dbfile)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(readings)")}
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()
    assert "must_not_survive" not in cols and "must_not_exist" not in tables
    assert version == mig.LATEST_VERSION  # версия последней успешной миграции сохранена
    assert counts(dbfile, list(snapshot)) == snapshot
    assert len(list((tmp / "backups").glob(f"*-v{mig.LATEST_VERSION}-*.db"))) == 1   # копия перед неудавшейся миграцией осталась


async def test_migration_that_changes_row_counts_is_rejected(work, monkeypatch):
    db, dbfile, _ = work
    from app import db_migrations as mig

    await db.init_db()
    await db.close_db()
    before = counts(dbfile)

    async def destructive(conn):
        await conn.execute("DELETE FROM readings WHERE id % 2 = 0")

    monkeypatch.setattr(mig, "MIGRATIONS", (*mig.MIGRATIONS, mig.Migration(98, "destructive", destructive)))
    with pytest.raises(mig.MigrationError, match="изменила число строк"):
        await db.init_db()
    await db.close_db()
    assert counts(dbfile, list(before)) == before


async def test_restore_backup_returns_to_31_state(work):
    db, dbfile, tmp = work
    from app import db_migrations as mig

    before = counts(dbfile)
    await db.init_db()
    await db.close_db()
    backup = next((tmp / "backups").glob("*.db"))
    mig.restore_backup(backup, dbfile)
    assert mig.verify_database_file(dbfile)["user_version"] == 0
    assert counts(dbfile) == before
    assert list(tmp.glob("gaugevision.db.before-restore-*"))    # мигрированная база сохранена, не удалена
    with pytest.raises(mig.MigrationError):
        mig.restore_backup(tmp / "нет-такой.db", dbfile)


def test_restore_backup_uses_single_timestamp_for_db_wal_shm(tmp_path, monkeypatch):
    """ER-08: .db, -wal и -shm при откате получают одну и ту же метку времени."""
    import sqlite3
    from app import db_migrations as mig

    dbfile = tmp_path / "gaugevision.db"
    c = sqlite3.connect(dbfile)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(x INT)")
    c.commit()
    c.close()

    bak = tmp_path / "bak.db"
    c = sqlite3.connect(dbfile)
    cb = sqlite3.connect(bak)
    c.backup(cb)
    cb.close()
    c.close()

    Path(f"{dbfile}-wal").write_bytes(b"wal")
    Path(f"{dbfile}-shm").write_bytes(b"shm")

    ticks = iter(["20261202T010101000001Z", "20261202T010101000002Z", "20261202T010101000003Z"])
    monkeypatch.setattr(mig, "_utc_now_compact", lambda: next(ticks))

    mig.restore_backup(bak, dbfile)
    archived = sorted(p.name for p in tmp_path.glob("*.before-restore-*"))
    assert archived == [
        "gaugevision.db-shm.before-restore-20261202T010101000001Z",
        "gaugevision.db-wal.before-restore-20261202T010101000001Z",
        "gaugevision.db.before-restore-20261202T010101000001Z",
    ]
    assert not Path(f"{dbfile}-wal").exists()
    assert not Path(f"{dbfile}-shm").exists()


async def test_online_backup_now_is_consistent_and_never_overwrites(work):
    db, dbfile, tmp = work
    await db.init_db()
    res = await db.backup_now()
    assert res["integrity_check"] == "ok" and res["foreign_key_violations"] == 0
    assert Path(res["path"]).is_file() and Path(res["path"]).parent.name == "backups"
    from app import db_migrations as mig

    with pytest.raises(mig.MigrationError):
        await db.backup_now(res["path"])                       # существующий файл не затирается
    await db.close_db()


# ---------------------------------------------------------------------------------------------- запись
async def test_insert_readings_is_idempotent_by_measurement_key_and_keeps_nulls(empty_db):
    db, _ = empty_db
    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1")
    row = ("c1", "2026-11-30T10:00:00.000+00:00", 1.5, 10.0, "normal", "МПа", None, "c1", 2,
           "ok", 0.9, None, "key-1", "3.1.0", "legacy")
    assert await db.insert_readings([row]) == 1
    assert await db.insert_readings([row, row]) == 0           # повтор пачки: дублей нет
    nan_row = ("c1", "2026-11-30T10:00:01.000+00:00", float("nan"), float("inf"), "normal", "МПа", None, "c1", 2,
               None, None, None, None, None, None)
    assert await db.insert_readings([nan_row, nan_row]) == 2    # без ключа дедупликации нет (legacy-путь)
    hist = await db.get_history("c1", 10)
    assert [h["value"] for h in hist] == [1.5, None, None]     # NaN -> NULL, а не 0 и не потеря строки
    assert hist[1]["raw_angle"] is None
    # старый формат кортежа (5 элементов) по-прежнему принимается
    assert await db.insert_readings([("c1", "2026-11-30T10:00:02.000+00:00", 2.0, 5.0, "normal")]) == 1
    await db.close_db()


async def test_calibration_history_records_each_revision_and_never_rewrites(empty_db):
    db, _ = empty_db
    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1",
                           calibration={"v_min": 0.0, "v_max": 10.0})
    h0 = await db.get_calibration_history("c1")
    assert [h["rev"] for h in h0] == [0] and h0[0]["origin"] == "runtime" and h0[0]["effective_from"]
    await db.update_instrument("c1", {"calibration": {"v_min": 0.0, "v_max": 16.0, "theta_min": 135.0,
                                                       "theta_max": 45.0, "direction": "cw"}})
    await db.update_instrument("c1", {"roi": {"mode": "manual", "cx": 0.5, "cy": 0.5, "r": 0.4}})  # без новой ревизии
    await db.update_instrument("c1", {"calibration": {"v_min": 0.0, "v_max": 20.0, "theta_min": 135.0,
                                                       "theta_max": 45.0, "direction": "cw"}})
    h = await db.get_calibration_history("c1")
    assert [x["rev"] for x in h] == [0, 1, 2]
    assert h[0]["calibration"]["v_max"] == 10.0                  # прошлая ревизия не изменилась
    assert h[1]["calibration"]["v_max"] == 16.0 and h[2]["calibration"]["v_max"] == 20.0
    assert h[1]["calibration_meta"]["rev"] == 1
    inst = await db.get_instrument("c1")
    assert inst["calibration_rev"] == 2
    await db.close_db()


async def test_delete_camera_purges_derived_history_tables(empty_db):
    db, dbfile = empty_db
    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1")
    await db.upsert_quality_intervals([{"instrument_id": "c1", "start_ts": "2026-11-30T10:00:00.000+00:00",
                                        "end_ts": "2026-11-30T10:00:05.000+00:00", "reason": "blur", "closed": True}])
    await db.delete_camera("c1")
    await db.close_db()
    c = counts(dbfile, ["quality_intervals", "reading_rollups", "calibration_history", "readings", "instruments"])
    assert all(v == 0 for v in c.values()), c


# ---------------------------------------------------------------------------------------------- хранение
async def test_rollup_preserves_short_exceedance_and_totals(work):
    db, dbfile, _ = work
    await db.init_db()
    raw_before = counts(dbfile, ["readings"])["readings"]
    con = sqlite3.connect(dbfile)
    cam_a_vals = [r[0] for r in con.execute("SELECT value FROM readings WHERE instrument_id='cam-a' "
                                            "AND value IS NOT NULL")]
    con.close()
    res = await db.rollup_and_prune_readings(90, now=T0, chunk_hours=24)
    assert res["chunks"] >= 2 and res["readings_deleted"] > 0
    rolls = await db.get_rollups("cam-a")
    # короткое превышение (6 отсчётов за минуту, 100 суток назад) не потеряно: max, число alert, окно времени
    spike = [r for r in rolls if r["n_alert"] > 0]
    assert len(spike) == 1
    s = spike[0]
    assert s["vmax"] == 14.6 and s["n_alert"] == 6 and s["n"] >= 6
    assert s["first_ts"] <= s["last_ts"] and s["bucket_s"] == 3600
    # суммарные величины сохранены: n и сумма по агрегатам + остаток сырых = исходные
    con = sqlite3.connect(dbfile)
    rest_n, rest_sum = con.execute("SELECT COUNT(*), COALESCE(SUM(value),0) FROM readings "
                                   "WHERE instrument_id='cam-a'").fetchone()
    con.close()
    assert sum(r["n"] for r in rolls) + rest_n == len(cam_a_vals)
    assert math.isclose(sum(r["vsum"] for r in rolls) + rest_sum, sum(cam_a_vals), rel_tol=1e-9)
    assert max(max(r["vmax"] for r in rolls), 0) == max(cam_a_vals)
    # граница среза выровнена по корзине: в сырых не осталось строк старше среза
    cutoff = (T0 - dt.timedelta(days=90)).isoformat(timespec="milliseconds")  # T0 лежит на границе часа
    con = sqlite3.connect(dbfile)
    older = con.execute("SELECT COUNT(*) FROM readings WHERE timestamp < ?", (cutoff,)).fetchone()[0]
    con.close()
    assert older == 0
    # ревизии калибровки не смешиваются в агрегате
    revs_b = {r["calibration_rev"] for r in await db.get_rollups("cam-b")}
    assert raw_before > counts(dbfile, ["readings"])["readings"]
    assert revs_b <= {0, 1}
    # повторный вызов идемпотентен
    again = await db.rollup_and_prune_readings(90, now=T0)
    assert again["readings_deleted"] == 0 and again["buckets_written"] == 0
    assert [(r["n"], r["vmax"]) for r in await db.get_rollups("cam-a")] == [(r["n"], r["vmax"]) for r in rolls]
    await db.close_db()


async def test_rollup_records_invalid_share_from_quality_intervals(empty_db):
    db, _ = empty_db
    await db.init_db()
    await db.create_camera(name="A", type="phone_ws", gauge_type="pressure", cam_id="c1")
    base = dt.datetime(2026, 1, 10, 12, 0, 0, tzinfo=dt.timezone.utc)
    rows = [("c1", (base + dt.timedelta(seconds=s)).isoformat(timespec="milliseconds"), 1.0 + s / 1000, 5.0,
             "normal", "МПа", None, "c1", 0) for s in range(0, 3000, 60)]       # первые 50 минут часа
    await db.insert_readings(rows)
    # интервал недостоверности 12:50:00 — 13:10:00: в корзину 12:00 попадает 600 с
    await db.upsert_quality_intervals([{"instrument_id": "c1",
                                        "start_ts": "2026-01-10T12:50:00.000+00:00",
                                        "end_ts": "2026-01-10T13:10:00.000+00:00", "quality_state": "no_fresh_data",
                                        "reason": "dial_not_found", "closed": True}])
    await db.rollup_and_prune_readings(1, now=dt.datetime(2026, 1, 20, tzinfo=dt.timezone.utc))
    (r,) = await db.get_rollups("c1")
    assert r["bucket_start"] == "2026-01-10T12:00:00+00:00" and r["n"] == 50
    assert r["invalid_s"] == pytest.approx(600.0)
    ivs = await db.list_quality_intervals("c1")
    assert ivs[0]["reason_class"] is None or ivs[0]["reason"] == "dial_not_found"
    await db.close_db()


# ---------------------------------------------------------------------------------------------- QualityIntervalTracker
def test_quality_interval_tracker_open_heartbeat_close_and_reason_change():
    from app.quality_log import QualityIntervalTracker

    t = QualityIntervalTracker(heartbeat_s=5.0)
    assert t.observe("i", "2026-01-01T00:00:00.000+00:00", True, mono=0.0) == []          # достоверно: ничего
    r = t.observe("i", "2026-01-01T00:00:01.000+00:00", False, state="awaiting_reading", reason="blur", mono=1.0)
    assert len(r) == 1 and r[0]["closed"] is False and r[0]["reason_class"] == "optical" and r[0]["n_samples"] == 1
    assert t.observe("i", "2026-01-01T00:00:02.000+00:00", False, state="awaiting_reading", reason="blur",
                     mono=2.0) == []                                                    # без heartbeat не пишем
    hb = t.observe("i", "2026-01-01T00:00:07.000+00:00", False, state="awaiting_reading", reason="blur", mono=7.0)
    assert len(hb) == 1 and hb[0]["end_ts"] == "2026-01-01T00:00:07.000+00:00" and hb[0]["n_samples"] == 3
    chg = t.observe("i", "2026-01-01T00:00:08.000+00:00", False, state="awaiting_reading", reason="dark", mono=8.0)
    assert [c["closed"] for c in chg] == [True, False]                                  # старый закрыт, новый открыт
    assert chg[0]["end_ts"] == "2026-01-01T00:00:08.000+00:00" and chg[1]["reason"] == "dark"
    close = t.observe("i", "2026-01-01T00:00:20.000+00:00", True, mono=20.0)
    assert len(close) == 1 and close[0]["closed"] is True and close[0]["end_ts"] == "2026-01-01T00:00:20.000+00:00"
    assert t.open_ids() == set() and t.flush_open() == []


async def test_open_intervals_are_closed_on_restart(empty_db):
    db, dbfile = empty_db
    await db.init_db()
    await db.upsert_quality_intervals([{"instrument_id": "x", "start_ts": "2026-11-30T10:00:00.000+00:00",
                                        "end_ts": "2026-11-30T10:00:05.000+00:00", "closed": False}])
    await db.close_db()
    await db.init_db()
    (iv,) = await db.list_quality_intervals("x")
    assert iv["closed"] == 1 and iv["end_ts"] == "2026-11-30T10:00:05.000+00:00"   # конец не выдуман
    await db.close_db()


# ---------------------------------------------------------------------------------------------- целостность
async def test_consistency_check_is_clean_on_migrated_db31_and_detects_injected_faults(work):
    db, dbfile, _ = work
    await db.init_db()
    assert await db.check_consistency() == []
    await db.close_db()
    con = sqlite3.connect(dbfile)
    try:
        con.execute("INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, instrument_id, "
                    "calibration_rev) VALUES ('cam-a', '2026-08-01T00:00:00.500+00:00', 1.0, 1.0, 'normal', "
                    "'ghost', 0)")
        con.execute("UPDATE readings SET calibration_rev = 9 WHERE id = (SELECT MIN(id) FROM readings "
                    "WHERE instrument_id = 'cam-b')")
        con.execute("UPDATE cameras SET calibration = json_set(calibration, '$.v_max', 1234.0) WHERE id = 'cam-a'")
        con.commit()
    finally:
        con.close()
    await db.init_db()
    codes = {p["code"] for p in await db.check_consistency()}
    await db.close_db()
    assert {"reading_without_instrument", "reading_calibration_rev_from_future",
            "primary_instrument_diverged_from_camera"} <= codes
