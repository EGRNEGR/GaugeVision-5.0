"""
Версионируемые миграции основной БД GaugeVision AI (DATA-01).

Принципы:
  • версия схемы — `PRAGMA user_version` (атомарно с файлом БД) + журнал `schema_migrations`;
  • версия 1 — «базовая схема 3.1»: всё, что создаёт `db.SCHEMA` и прежние `ALTER`-и `db.init_db`;
    база 3.1 без `user_version` (0) получает отметку 1 без изменений данных;
  • каждая следующая миграция — только аддитивная (новые таблицы/столбцы/индексы), выполняется в одной
    транзакции `BEGIN IMMEDIATE`, проверяется внутри транзакции и откатывается `ROLLBACK` при любой ошибке
    или нарушении инвариантов (счётчики строк прежних таблиц не изменились, `foreign_key_check` пуст);
  • перед применением миграций к НЕПУСТОЙ базе делается резервная копия через онлайн-API SQLite
    (`Connection.backup`, согласованно с WAL), копия проверяется `PRAGMA integrity_check`;
  • откат на 3.1 = восстановление копии (`restore_backup`) либо запуск кода 3.1 на мигрированной базе
    (миграции аддитивны, 3.1 новые столбцы/таблицы не читает — проверено тестом);
  • долговечность не ослабляется: режимы WAL/synchronous задаёт `db._get_conn`, здесь они не меняются.

Миграции не удаляют и не переписывают данные: поля `readings.value`, `timestamp`, `status_level` остаются.
"""
from __future__ import annotations

import datetime as _dt
import logging
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import aiosqlite

logger = logging.getLogger("gaugevision.db_migrations")

BASELINE_VERSION = 1  # схема 3.1


class MigrationError(RuntimeError):
    """Миграция не применена; данные не изменены (транзакция откачена) либо восстановлены из копии."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[aiosqlite.Connection], Awaitable[None]]
    description: str = ""


@dataclass
class MigrationReport:
    db_file: str
    from_version: int
    to_version: int
    applied: list[int] = field(default_factory=list)
    backup_path: str | None = None
    backup_verified: bool | None = None
    duration_ms: float = 0.0
    row_counts_before: dict[str, int] = field(default_factory=dict)
    row_counts_after: dict[str, int] = field(default_factory=dict)
    integrity_check: str | None = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


# ---------------------------------------------------------------------------
# Вспомогательные
# ---------------------------------------------------------------------------
async def _columns(conn: aiosqlite.Connection, table: str) -> set[str]:
    cur = await conn.execute(f"PRAGMA table_info({table})")
    return {r[1] for r in await cur.fetchall()}


async def _add_column(conn: aiosqlite.Connection, table: str, column: str, ddl_type: str) -> None:
    if column not in await _columns(conn, table):
        await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


async def user_tables(conn: aiosqlite.Connection) -> list[str]:
    cur = await conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
    return [r[0] for r in await cur.fetchall()]


async def table_counts(conn: aiosqlite.Connection, tables: list[str] | None = None) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tables if tables is not None else await user_tables(conn):
        cur = await conn.execute(f'SELECT COUNT(*) FROM "{t}"')
        out[t] = int((await cur.fetchone())[0])
    return out


async def get_user_version(conn: aiosqlite.Connection) -> int:
    cur = await conn.execute("PRAGMA user_version")
    return int((await cur.fetchone())[0])


# ---------------------------------------------------------------------------
# Миграции
# ---------------------------------------------------------------------------
async def _m0001_baseline_31(conn: aiosqlite.Connection) -> None:
    """Отметка базовой схемы 3.1: данные и структура не меняются."""
    return None


async def _m0002_measurement_provenance(conn: aiosqlite.Connection) -> None:
    """Происхождение отсчёта: качество, уверенность, время источника, ключ идемпотентности, среда выполнения.

    Все столбцы NULL у существующих строк («не известно»), значения не домысливаются. `measurement_key`
    защищён частичным UNIQUE-индексом: повторная вставка того же логического измерения — не дубль.
    """
    for col, typ in (("quality", "TEXT"), ("confidence", "REAL"), ("source_ts", "TEXT"),
                     ("measurement_key", "TEXT"), ("vision_engine", "TEXT"), ("vision_profile", "TEXT")):
        await _add_column(conn, "readings", col, typ)
    await conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_readings_measurement_key ON readings (measurement_key) "
        "WHERE measurement_key IS NOT NULL")


async def _m0003_calibration_history(conn: aiosqlite.Connection) -> None:
    """Неизменяемая история ревизий калибровки: смена шкалы не переписывает прошлые ревизии.

    Без AUTOINCREMENT: он добавляет строки в `sqlite_sequence`, а инвариантом миграции является неизменность
    всего прежнего содержимого базы."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS calibration_history (
            id               INTEGER PRIMARY KEY,
            instrument_id    TEXT NOT NULL,
            rev              INTEGER NOT NULL,
            calibration      TEXT NOT NULL,
            calibration_meta TEXT NOT NULL DEFAULT '{}',
            thresholds       TEXT,
            effective_from   TEXT,
            recorded_at      TEXT NOT NULL,
            origin           TEXT NOT NULL CHECK (origin IN ('backfill','runtime')),
            UNIQUE (instrument_id, rev)
        )""")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_calibration_history_inst ON calibration_history (instrument_id, rev)")
    # Заполнение: текущая ревизия каждого прибора. Время начала действия неизвестно (NULL), а не подставлено.
    await conn.execute("""
        INSERT OR IGNORE INTO calibration_history
            (instrument_id, rev, calibration, calibration_meta, thresholds, effective_from, recorded_at, origin)
        SELECT id, COALESCE(calibration_rev, 0), calibration, COALESCE(calibration_meta, '{}'), thresholds,
               NULL, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'), 'backfill'
        FROM instruments""")


async def _m0004_quality_and_rollups(conn: aiosqlite.Connection) -> None:
    """Интервалы недостоверности и почасовые агрегаты (downsampling без потери экстремумов и доли брака)."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS quality_intervals (
            id             INTEGER PRIMARY KEY,
            instrument_id  TEXT NOT NULL,
            start_ts       TEXT NOT NULL,
            end_ts         TEXT NOT NULL,
            quality_state  TEXT,
            reason         TEXT,
            reason_class   TEXT,
            calibration_rev INTEGER,
            n_samples      INTEGER NOT NULL DEFAULT 1,
            closed         INTEGER NOT NULL DEFAULT 0,
            UNIQUE (instrument_id, start_ts)
        )""")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quality_intervals_inst_ts ON quality_intervals (instrument_id, start_ts)")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS reading_rollups (
            instrument_id   TEXT NOT NULL,
            bucket_start    TEXT NOT NULL,
            bucket_s        INTEGER NOT NULL,
            calibration_rev INTEGER NOT NULL DEFAULT -1,
            n               INTEGER NOT NULL,
            vmin            REAL,
            vmax            REAL,
            vsum            REAL,
            n_warning       INTEGER NOT NULL DEFAULT 0,
            n_alert         INTEGER NOT NULL DEFAULT 0,
            first_ts        TEXT,
            last_ts         TEXT,
            invalid_s       REAL,
            PRIMARY KEY (instrument_id, bucket_s, bucket_start, calibration_rev)
        ) WITHOUT ROWID""")


async def _m0005_app_state_and_equipment(conn: aiosqlite.Connection) -> None:
    """Хранилище состояния подсистем (калибратор интервалов прогноза, эталоны нормы) и привязка прибора к агрегату."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS app_state (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT NOT NULL
        ) WITHOUT ROWID""")
    await _add_column(conn, "instrument_passports", "equipment_id", "TEXT")
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_passports_equipment ON instrument_passports (equipment_id)")


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline_31", _m0001_baseline_31, "Схема 3.1 (db.SCHEMA + прежние ALTER)"),
    Migration(2, "measurement_provenance", _m0002_measurement_provenance,
              "readings: quality, confidence, source_ts, measurement_key (UNIQUE), vision_engine, vision_profile"),
    Migration(3, "calibration_history", _m0003_calibration_history,
              "calibration_history: неизменяемые ревизии калибровки + заполнение текущих"),
    Migration(4, "quality_intervals_and_rollups", _m0004_quality_and_rollups,
              "quality_intervals, reading_rollups (почасовые агрегаты min/max/count/sum/доля недостоверных)"),
    Migration(5, "app_state_and_equipment", _m0005_app_state_and_equipment,
              "app_state (ключ-значение для состояния подсистем), instrument_passports.equipment_id (агрегат)"),
)
LATEST_VERSION = MIGRATIONS[-1].version

_JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version      INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    applied_at   TEXT NOT NULL,
    duration_ms  REAL,
    backup_path  TEXT
)"""


def _utc_now_compact() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------
# Резервное копирование, проверка, восстановление
# ---------------------------------------------------------------------------
def verify_database_file(path: Path) -> dict:
    """Проверка файла БД отдельным соединением только для чтения: integrity_check, foreign_key_check, user_version."""
    uri = f"file:{Path(path).as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        version = con.execute("PRAGMA user_version").fetchone()[0]
        return {"integrity_check": "ok" if integrity == ["ok"] else "; ".join(integrity[:5]),
                "foreign_key_violations": len(fk), "user_version": int(version)}
    finally:
        con.close()


async def backup_database(conn: aiosqlite.Connection, target: Path) -> Path:
    """Согласованная копия действующей БД через онлайн-API SQLite (WAL-безопасно). Существующий файл не затирается."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise MigrationError(f"файл резервной копии уже существует: {target}")
    dst = sqlite3.connect(str(target), check_same_thread=False)
    try:
        await conn.backup(dst)
    finally:
        dst.close()
    return target


def restore_backup(backup: Path, db_file: Path) -> None:
    """Восстановление: копия кладётся на место БД (соединения должны быть закрыты). Текущая БД сохраняется рядом
    с суффиксом `.before-restore-<время>`, ничего не удаляется."""
    backup, db_file = Path(backup), Path(db_file)
    if not backup.is_file():
        raise MigrationError(f"копия не найдена: {backup}")
    info = verify_database_file(backup)
    if info["integrity_check"] != "ok":
        raise MigrationError(f"копия повреждена: {info['integrity_check']}")
    stamp = _utc_now_compact()
    if db_file.exists():
        db_file.rename(db_file.with_name(f"{db_file.name}.before-restore-{stamp}"))
    for suffix in ("-wal", "-shm"):
        side = Path(str(db_file) + suffix)
        if side.exists():
            side.rename(side.with_name(f"{side.name}.before-restore-{stamp}"))
    shutil.copy2(backup, db_file)


def default_backup_path(db_file: Path, from_version: int) -> Path:
    return Path(db_file).parent / "backups" / f"{Path(db_file).stem}-v{from_version}-{_utc_now_compact()}.db"


# ---------------------------------------------------------------------------
# Применение
# ---------------------------------------------------------------------------
async def pending_migrations(conn: aiosqlite.Connection) -> list[Migration]:
    cur_v = await get_user_version(conn)
    return [m for m in MIGRATIONS if m.version > cur_v]


async def apply_pending(conn: aiosqlite.Connection, db_file: Path, *, backup: bool = True,
                        backup_path: Path | None = None) -> MigrationReport:
    """Применяет недостающие миграции. Вызывать после создания базовой схемы 3.1 (`db.init_db`).

    Исключений для успешного пути нет; при `MigrationError` БД осталась в состоянии до неудавшейся миграции
    (применённые ранее миграции сохранены), копия — на диске.
    """
    t0 = time.perf_counter()
    await conn.commit()
    start_version = await get_user_version(conn)
    todo = [m for m in MIGRATIONS if m.version > start_version]
    report = MigrationReport(db_file=str(db_file), from_version=start_version, to_version=start_version)
    if not todo:
        return report

    counts_before = await table_counts(conn)
    report.row_counts_before = counts_before
    has_data = any(n > 0 for t, n in counts_before.items() if t != "schema_migrations")
    # Копия нужна, если есть что терять и есть изменения помимо отметки базовой схемы
    needs_backup = backup and has_data and any(m.version > BASELINE_VERSION for m in todo)
    if needs_backup:
        target = backup_path or default_backup_path(db_file, start_version)
        await conn.commit()
        await backup_database(conn, target)
        info = verify_database_file(target)
        report.backup_path = str(target)
        report.backup_verified = info["integrity_check"] == "ok"
        if not report.backup_verified:
            raise MigrationError(f"резервная копия не прошла проверку: {info['integrity_check']}")

    await conn.execute(_JOURNAL_DDL)   # после копии: копия отражает состояние ровно до миграции
    await conn.commit()
    for mig in todo:
        t1 = time.perf_counter()
        await conn.execute("BEGIN IMMEDIATE")
        try:
            before = await table_counts(conn, [t for t in counts_before if t != "schema_migrations"])
            await mig.apply(conn)
            after = await table_counts(conn, list(before))
            if after != before:
                raise MigrationError(f"миграция {mig.version} изменила число строк прежних таблиц: {before} -> {after}")
            cur = await conn.execute("PRAGMA foreign_key_check")
            if await cur.fetchall():
                raise MigrationError(f"миграция {mig.version}: нарушены внешние ключи")
            await conn.execute(
                "INSERT OR REPLACE INTO schema_migrations (version, name, applied_at, duration_ms, backup_path) "
                "VALUES (?,?,?,?,?)",
                (mig.version, mig.name, _utc_iso(), (time.perf_counter() - t1) * 1000.0, report.backup_path))
            await conn.execute(f"PRAGMA user_version = {int(mig.version)}")
            await conn.commit()
        except BaseException as exc:
            await conn.rollback()
            logger.error("Миграция %s (%s) откатена: %s", mig.version, mig.name, exc)
            if isinstance(exc, MigrationError):
                raise
            raise MigrationError(f"миграция {mig.version} ({mig.name}) не применена: {exc}") from exc
        report.applied.append(mig.version)
        report.to_version = mig.version

    report.row_counts_after = await table_counts(conn)
    cur = await conn.execute("PRAGMA integrity_check")
    res = [r[0] for r in await cur.fetchall()]
    report.integrity_check = "ok" if res == ["ok"] else "; ".join(res[:5])
    if report.integrity_check != "ok":
        raise MigrationError(f"integrity_check после миграции: {report.integrity_check}")
    report.duration_ms = (time.perf_counter() - t0) * 1000.0
    logger.info("Миграции БД применены: %s -> %s (%d), копия: %s", report.from_version, report.to_version,
                len(report.applied), report.backup_path)
    return report


__all__ = [
    "BASELINE_VERSION", "LATEST_VERSION", "MIGRATIONS", "Migration", "MigrationError", "MigrationReport",
    "apply_pending", "backup_database", "default_backup_path", "get_user_version", "pending_migrations",
    "restore_backup", "table_counts", "user_tables", "verify_database_file",
]
