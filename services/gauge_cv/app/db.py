"""
GaugeVision AI — слой данных SQLite (aiosqlite).

Таблицы `cameras` и `readings` строго по разделу 8 ТЗ.
Репозиторий телеметрии: батч-запись отсчётов, история, CSV-экспорт.

Используется одно долгоживущее соединение (WAL-режим) с asyncio.Lock —
это быстрее, чем открывать файл БД на каждый запрос, и безопасно для
конкурентных корутин одного event-loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import datetime as _dt
import io
import json
import math
import uuid
from typing import Any, AsyncIterator, Iterable

import aiosqlite

from . import config, db_migrations
from .security import decrypt_source_url, encrypt_source_url

_lock = asyncio.Lock()
_conn: aiosqlite.Connection | None = None
# Второе соединение только для чтения (WAL: читатель не блокирует писателя и наоборот). Тяжёлые аналитические
# запросы идут через него, поэтому запись телеметрии не ждёт, пока считается статистика за месяц истории.
_rlock = asyncio.Lock()
_rconn: aiosqlite.Connection | None = None


# ---------------------------------------------------------------------------
# Вспомогательные
# ---------------------------------------------------------------------------
def utcnow_iso() -> str:
    """Текущее время UTC в ISO 8601 с миллисекундами."""
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def new_uuid() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# Схема БД
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    type         TEXT NOT NULL CHECK (type IN ('device','rtsp','http_mjpeg','phone_ws','video_file')),
    gauge_type   TEXT NOT NULL DEFAULT 'pressure'
                 CHECK (gauge_type IN ('pressure','temperature','draft','level','electrical','flow')),
    unit         TEXT NOT NULL DEFAULT 'МПа',
    source_url   TEXT,
    calibration  TEXT NOT NULL DEFAULT '{}',
    thresholds   TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('online','reconnecting','offline')),
    created_at   TEXT NOT NULL
);

-- Логические приборы (SHARED_DATA_CONTRACT § 4.1): у источника (cameras) один основной прибор
-- с id = cameras.id и сколько угодно дополнительных (Multi-Gauge).
CREATE TABLE IF NOT EXISTS instruments (
    id               TEXT PRIMARY KEY,
    source_id        TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    is_primary       INTEGER NOT NULL DEFAULT 0,
    name             TEXT NOT NULL,
    code             TEXT,
    tag              TEXT,
    gauge_type       TEXT NOT NULL DEFAULT 'pressure',
    unit             TEXT NOT NULL DEFAULT 'МПа',
    roi              TEXT NOT NULL DEFAULT '{}',
    calibration      TEXT NOT NULL DEFAULT '{}',
    calibration_rev  INTEGER NOT NULL DEFAULT 0,
    calibration_meta TEXT NOT NULL DEFAULT '{}',
    thresholds       TEXT NOT NULL DEFAULT '{}',
    modbus_slot      INTEGER UNIQUE,
    gauge_slot       INTEGER NOT NULL DEFAULT 0,      -- номер циферблата в кадре источника: основной 0
    enabled          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_instruments_primary ON instruments (source_id) WHERE is_primary = 1;
CREATE INDEX IF NOT EXISTS idx_instruments_source ON instruments (source_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_instruments_gauge_slot ON instruments (source_id, gauge_slot);

CREATE TABLE IF NOT EXISTS readings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id    TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    timestamp    TEXT NOT NULL,
    value        REAL,
    raw_angle    REAL,
    status_level TEXT NOT NULL DEFAULT 'normal' CHECK (status_level IN ('normal','warning','alert'))
);

CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings (timestamp);
CREATE INDEX IF NOT EXISTS idx_readings_cam_ts ON readings (camera_id, timestamp);

-- Телеметрия приборов без собственной камеры в реестре cameras (стендовая симуляция,
-- внешние источники). Отдельная таблица: readings ссылается на cameras(id) по FK.
CREATE TABLE IF NOT EXISTS instrument_readings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_id TEXT NOT NULL,
    source_kind   TEXT NOT NULL DEFAULT 'simulated',
    timestamp     TEXT NOT NULL,
    value         REAL,
    status_level  TEXT NOT NULL DEFAULT 'normal' CHECK (status_level IN ('normal','warning','alert')),
    unit          TEXT
);

CREATE INDEX IF NOT EXISTS idx_inst_readings_ts ON instrument_readings (timestamp);
CREATE INDEX IF NOT EXISTS idx_inst_readings_id_ts ON instrument_readings (instrument_id, timestamp);

CREATE TABLE IF NOT EXISTS demo_runs (
    id           TEXT PRIMARY KEY,
    camera_id    TEXT NOT NULL,
    label        TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    ended_at     TEXT,
    unit         TEXT NOT NULL DEFAULT 'МПа',
    calibration  TEXT NOT NULL DEFAULT '{}',
    thresholds   TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_demo_runs_created ON demo_runs (created_at);

CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY,
    ts             TEXT NOT NULL,
    kind           TEXT NOT NULL,
    cam_id         TEXT,
    cam_name       TEXT,
    level          TEXT,
    prev_level     TEXT,
    value          REAL,
    unit           TEXT,
    setpoint       TEXT,
    setpoint_value REAL,
    text           TEXT NOT NULL DEFAULT '',
    has_frame      INTEGER NOT NULL DEFAULT 0,
    acked          INTEGER NOT NULL DEFAULT 0,
    acked_ts       TEXT,
    acked_by       TEXT,
    ref_event_id   INTEGER,
    ref_ts         TEXT,
    ref_level      TEXT,
    duration_s     REAL,
    snapshot_blob  BLOB
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS idx_events_cam_ts ON events (cam_id, ts);

CREATE TABLE IF NOT EXISTS auto_spec_triggers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint       TEXT NOT NULL UNIQUE,
    instrument_id     TEXT NOT NULL,
    code              TEXT NOT NULL,
    name              TEXT NOT NULL DEFAULT '',
    group_name        TEXT NOT NULL DEFAULT '',
    health_score      REAL NOT NULL,
    root_cause        TEXT NOT NULL,
    reason            TEXT NOT NULL,
    triggered_at      TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','completed','failed')),
    attempts          INTEGER NOT NULL DEFAULT 0,
    doc_number        TEXT,
    md_path           TEXT,
    docx_path         TEXT,
    incident_ids_json TEXT NOT NULL DEFAULT '[]',
    error             TEXT,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_auto_spec_inst ON auto_spec_triggers (instrument_id, triggered_at);

CREATE TABLE IF NOT EXISTS users (
    username      TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('operator','engineer','admin')),
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username   TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions (expires_at);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    username    TEXT,
    role        TEXT,
    action      TEXT NOT NULL,
    target      TEXT,
    status_code INTEGER,
    ip          TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts);

-- Инженерные паспорта приборов (согласовано с multi-gauge: instrument_id + camera_id + gauge_slot)
CREATE TABLE IF NOT EXISTS instrument_passports (
    instrument_id             TEXT PRIMARY KEY,
    camera_id                 TEXT,
    gauge_slot                INTEGER,
    code                      TEXT NOT NULL,
    name                      TEXT NOT NULL DEFAULT '',
    group_name                TEXT NOT NULL DEFAULT '',
    gauge_type                TEXT NOT NULL DEFAULT 'pressure',
    unit                      TEXT NOT NULL DEFAULT '',
    criticality_class         INTEGER NOT NULL DEFAULT 2 CHECK (criticality_class IN (1, 2, 3)),
    criticality_weight        REAL NOT NULL DEFAULT 1.15,
    hazardous_zone            INTEGER NOT NULL DEFAULT 0,
    mandatory_regulation      INTEGER NOT NULL DEFAULT 0,
    install_year              INTEGER,
    verification_due_date     TEXT,
    custom_capex_rub          INTEGER,
    custom_downtime_risk_rub_yr INTEGER,
    notes                     TEXT NOT NULL DEFAULT '',
    updated_at                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_passports_cam ON instrument_passports (camera_id, gauge_slot);

-- История прогнозной аналитики (Predictive Analytics snapshots)
CREATE TABLE IF NOT EXISTS predictive_snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument_id     TEXT NOT NULL,
    camera_id         TEXT,
    gauge_slot        INTEGER,
    computed_at       TEXT NOT NULL,
    status            TEXT NOT NULL,
    trend_class       TEXT NOT NULL,
    slope_per_min     REAL,
    eta_warning_min   REAL,
    eta_alert_min     REAL,
    breach_prob_alert REAL NOT NULL DEFAULT 0.0,
    anomaly_score     REAL NOT NULL DEFAULT 0.0,
    confidence        REAL NOT NULL DEFAULT 0.0,
    payload_json      TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_pred_inst_ts ON predictive_snapshots (instrument_id, computed_at);

-- Сохранённые планы оптимизации бюджета модернизации (0-1 ILP)
CREATE TABLE IF NOT EXISTS modernization_plans (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    name                      TEXT NOT NULL,
    created_at                TEXT NOT NULL,
    created_by                TEXT NOT NULL DEFAULT 'system',
    budget_rub                INTEGER NOT NULL,
    objective                 TEXT NOT NULL,
    status                    TEXT NOT NULL,
    selected_count            INTEGER NOT NULL DEFAULT 0,
    total_capex_rub           INTEGER NOT NULL DEFAULT 0,
    total_net_annual_effect_rub INTEGER NOT NULL DEFAULT 0,
    total_risk_reduction      REAL NOT NULL DEFAULT 0.0,
    selected_ids_json         TEXT NOT NULL DEFAULT '[]',
    result_json               TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_mod_plans_created ON modernization_plans (created_at);
"""

DEFAULT_THRESHOLDS: dict[str, float | None] = {
    "ll_alert": None,
    "l_warn": None,
    "h_warn": None,
    "hh_alert": None,
}

# Углы в системе координат изображения (ось Y вниз): 0° — «3 часа», 90° — «6 часов».
# Типовая шкала 270°: минимум на «7:30» (135°), максимум на «4:30» (45°), по часовой.
DEFAULT_CALIBRATION: dict[str, Any] = {
    "v_min": 0.0,
    "theta_min": 135.0,
    "v_max": 10.0,
    "theta_max": 45.0,
    "direction": "cw",
}


async def _get_conn() -> aiosqlite.Connection:
    global _conn
    db_file = config.get_db_path()
    if _conn is None:
        db_file.parent.mkdir(parents=True, exist_ok=True)
        _conn = await aiosqlite.connect(str(db_file), timeout=30)
        _conn.row_factory = aiosqlite.Row
        await _conn.execute("PRAGMA journal_mode=WAL")
        await _conn.execute("PRAGMA synchronous=NORMAL")
        await _conn.execute("PRAGMA foreign_keys=ON")
        await _conn.execute("PRAGMA busy_timeout=5000")
        await _conn.execute("PRAGMA temp_store=MEMORY")
        await _conn.execute("PRAGMA cache_size=-16000")
    return _conn


async def _get_read_conn() -> aiosqlite.Connection | None:
    """Соединение только для чтения (`mode=ro`, `query_only`); `None`, если открыть не удалось."""
    global _rconn
    if _rconn is None:
        await _get_conn()  # гарантирует существование файла БД и режим WAL
        try:
            uri = config.get_db_path().resolve().as_uri() + "?mode=ro"
            conn = await aiosqlite.connect(uri, uri=True, timeout=30)
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA query_only=ON")
            await conn.execute("PRAGMA busy_timeout=5000")
            await conn.execute("PRAGMA temp_store=MEMORY")
            await conn.execute("PRAGMA cache_size=-16000")
            _rconn = conn
        except Exception:  # noqa: BLE001 - читатель необязателен, работаем через основное соединение
            return None
    return _rconn


@contextlib.asynccontextmanager
async def _reader() -> AsyncIterator[aiosqlite.Connection]:
    """Читающее соединение под собственной блокировкой; при недоступности — основное под `_lock` (как раньше)."""
    async with _rlock:
        rconn = await _get_read_conn()
        if rconn is not None:
            yield rconn
            return
    async with _lock:
        yield await _get_conn()


async def init_db() -> None:
    """Создаёт/открывает БД, применяет схему, сбрасывает статусы камер."""
    async with _lock:
        conn = await _get_conn()
        await conn.executescript(SCHEMA)
        # Миграция старой схемы cameras без типа video_file (сохраняем все существующие записи)
        cur_ddl = await conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='cameras'")
        ddl_row = await cur_ddl.fetchone()
        if ddl_row and ddl_row["sql"] and "'video_file'" not in ddl_row["sql"]:
            await conn.execute("PRAGMA foreign_keys=OFF")
            await conn.executescript("""
                CREATE TABLE cameras_new (
                    id           TEXT PRIMARY KEY,
                    name         TEXT NOT NULL,
                    type         TEXT NOT NULL CHECK (type IN ('device','rtsp','http_mjpeg','phone_ws','video_file')),
                    gauge_type   TEXT NOT NULL DEFAULT 'pressure'
                                 CHECK (gauge_type IN ('pressure','temperature','draft','level','electrical','flow')),
                    unit         TEXT NOT NULL DEFAULT 'МПа',
                    source_url   TEXT,
                    calibration  TEXT NOT NULL DEFAULT '{}',
                    thresholds   TEXT NOT NULL DEFAULT '{}',
                    status       TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('online','reconnecting','offline')),
                    created_at   TEXT NOT NULL
                );
                INSERT INTO cameras_new SELECT * FROM cameras;
                DROP TABLE cameras;
                ALTER TABLE cameras_new RENAME TO cameras;
            """)
            await conn.execute("PRAGMA foreign_keys=ON")
        cur = await conn.execute("PRAGMA table_info(readings)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "unit" not in cols:
            await conn.execute("ALTER TABLE readings ADD COLUMN unit TEXT")
        if "run_id" not in cols:
            await conn.execute("ALTER TABLE readings ADD COLUMN run_id TEXT")
        # Multi-Gauge (контракт § 4.2): ключ прибора строки истории
        if "instrument_id" not in cols:
            await conn.execute("ALTER TABLE readings ADD COLUMN instrument_id TEXT")
        if "calibration_rev" not in cols:
            await conn.execute("ALTER TABLE readings ADD COLUMN calibration_rev INTEGER")
        await conn.execute("UPDATE readings SET instrument_id = camera_id WHERE instrument_id IS NULL")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_readings_inst_ts ON readings (instrument_id, timestamp)")
        cur = await conn.execute("PRAGMA table_info(events)")
        ev_cols = {row["name"] for row in await cur.fetchall()}
        if "instrument_id" not in ev_cols:
            await conn.execute("ALTER TABLE events ADD COLUMN instrument_id TEXT")
        if "source_id" not in ev_cols:
            await conn.execute("ALTER TABLE events ADD COLUMN source_id TEXT")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_events_inst_ts ON events (instrument_id, ts)")
        # основной прибор для каждого источника, у которого его ещё нет (старая база)
        cur = await conn.execute(
            """SELECT c.* FROM cameras c LEFT JOIN instruments i ON i.id = c.id
               WHERE i.id IS NULL ORDER BY c.created_at ASC""")
        for cam in await cur.fetchall():
            # история калибровки для таких приборов заполняется миграцией (origin = backfill)
            await _insert_primary_instrument(conn, dict(cam), record_history=False)
        await conn.commit()
        # версионируемые миграции (DATA-01): копия перед изменением непустой базы, откат при ошибке
        await db_migrations.apply_pending(conn, config.get_db_path(), backup=config.DB_BACKUP_BEFORE_MIGRATION)
        # интервалы недостоверности, оставшиеся открытыми при остановке сервера, закрываются по последней отметке
        await conn.execute("UPDATE quality_intervals SET closed = 1 WHERE closed = 0")
        # после перезапуска сервера ни один поток ещё не подключён
        await conn.execute("UPDATE cameras SET status = 'offline'")
        await conn.commit()


async def close_db() -> None:
    global _conn, _lock, _rconn, _rlock
    async with _rlock:
        if _rconn is not None:
            try:
                await _rconn.close()
            finally:
                _rconn = None
    _rlock = asyncio.Lock()
    async with _lock:
        if _conn is not None:
            try:
                await _conn.close()
            finally:
                _conn = None
    # Новый замок для следующего запуска: asyncio.Lock привязывается к event loop
    _lock = asyncio.Lock()


def _row_to_camera(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    if d.get("source_url"):
        d["source_url"] = decrypt_source_url(d["source_url"])
    try:
        calib = json.loads(d.get("calibration") or "{}")
    except json.JSONDecodeError:
        calib = {}
    try:
        thr = json.loads(d.get("thresholds") or "{}")
    except json.JSONDecodeError:
        thr = {}
    d["calibration"] = {**DEFAULT_CALIBRATION, **calib}
    d["thresholds"] = {**DEFAULT_THRESHOLDS, **thr}
    return d


# ---------------------------------------------------------------------------
# Репозиторий: instruments (Multi-Gauge, контракт § 4.1)
# ---------------------------------------------------------------------------
MODBUS_SLOTS = 200


def _json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return v if isinstance(v, dict) else {}


def _row_to_instrument(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    d["roi"] = _json_obj(d.get("roi"))
    d["calibration"] = {**DEFAULT_CALIBRATION, **_json_obj(d.get("calibration"))}
    d["calibration_meta"] = _json_obj(d.get("calibration_meta"))
    d["thresholds"] = {**DEFAULT_THRESHOLDS, **_json_obj(d.get("thresholds"))}
    d["is_primary"] = bool(d["is_primary"])
    d["enabled"] = bool(d["enabled"])
    return d


async def _allocate_modbus_slot(conn: aiosqlite.Connection, instrument_id: str) -> int | None:
    """Постоянный слот Modbus (контракт § 5.3): демо — живой прибор 0, прочие ≥ 36; иначе первый свободный."""
    cur = await conn.execute("SELECT modbus_slot FROM instruments WHERE modbus_slot IS NOT NULL")
    used = {int(r["modbus_slot"]) for r in await cur.fetchall()}
    if config.is_demo_mode():
        if instrument_id == config.DEMO_LIVE_CAM_ID and 0 not in used:
            return 0
        start = config.DEMO_TOTAL_POSITIONS
    else:
        start = 0
    for slot in range(start, MODBUS_SLOTS):
        if slot not in used:
            return slot
    return None


async def _next_gauge_slot(conn: aiosqlite.Connection, source_id: str) -> int:
    """gauge_slot дополнительного прибора: наименьший свободный номер ≥ 1 на источнике (не переиспользуется
    живыми приборами; совпадает с InstrumentIdentity.gauge_slot аналитики)."""
    cur = await conn.execute("SELECT gauge_slot FROM instruments WHERE source_id = ?", (source_id,))
    used = {int(r["gauge_slot"]) for r in await cur.fetchall()}
    k = 1
    while k in used:
        k += 1
    return k


async def _insert_primary_instrument(conn: aiosqlite.Connection, cam: dict[str, Any], *,
                                     record_history: bool = True) -> None:
    now = utcnow_iso()
    calib = _json_obj(cam.get("calibration"))
    thr = _json_obj(cam.get("thresholds"))
    await conn.execute(
        """INSERT OR IGNORE INTO instruments
           (id, source_id, is_primary, name, gauge_type, unit, roi, calibration, calibration_rev,
            calibration_meta, thresholds, modbus_slot, enabled, created_at, updated_at)
           VALUES (?,?,1,?,?,?,?,?,0,?,?,?,1,?,?)""",
        (cam["id"], cam["id"], cam["name"], cam.get("gauge_type") or "pressure", cam.get("unit") or "МПа",
         json.dumps(calib.get("roi") or {}, ensure_ascii=False),
         json.dumps(calib, ensure_ascii=False),
         json.dumps({"source": "legacy", "status": "confirmed", "rev": 0}, ensure_ascii=False),
         json.dumps(thr, ensure_ascii=False),
         await _allocate_modbus_slot(conn, cam["id"]), cam.get("created_at") or now, now),
    )
    if record_history:
        await _record_calibration_revision(conn, cam["id"])


async def list_instruments(source_id: str | None = None) -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        if source_id:
            cur = await conn.execute(
                "SELECT * FROM instruments WHERE source_id = ? ORDER BY is_primary DESC, created_at ASC",
                (source_id,))
        else:
            cur = await conn.execute("SELECT * FROM instruments ORDER BY created_at ASC, is_primary DESC")
        rows = await cur.fetchall()
    return [_row_to_instrument(r) for r in rows]


async def get_instrument(instrument_id: str) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM instruments WHERE id = ?", (instrument_id,))
        row = await cur.fetchone()
    return _row_to_instrument(row) if row else None


async def create_instrument(
    *, source_id: str, name: str, roi: dict[str, Any], gauge_type: str = "pressure", unit: str | None = None,
    code: str | None = None, tag: str | None = None, calibration: dict | None = None,
    thresholds: dict | None = None, calibration_meta: dict | None = None, instrument_id: str | None = None,
) -> dict[str, Any]:
    """Дополнительный прибор источника (основной создаётся вместе с камерой)."""
    iid = instrument_id or new_uuid()
    unit = unit or config.GAUGE_TYPES[gauge_type]["units"][0]
    calib = {**DEFAULT_CALIBRATION, **(calibration or {})}
    thr = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    meta = {"source": "manual", "status": "confirmed", "rev": 0, **(calibration_meta or {})}
    now = utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """INSERT INTO instruments
               (id, source_id, is_primary, name, code, tag, gauge_type, unit, roi, calibration, calibration_rev,
                calibration_meta, thresholds, modbus_slot, gauge_slot, enabled, created_at, updated_at)
               VALUES (?,?,0,?,?,?,?,?,?,?,0,?,?,?,?,1,?,?)""",
            (iid, source_id, name, code, tag, gauge_type, unit, json.dumps(roi, ensure_ascii=False),
             json.dumps(calib, ensure_ascii=False), json.dumps(meta, ensure_ascii=False),
             json.dumps(thr, ensure_ascii=False), await _allocate_modbus_slot(conn, iid),
             await _next_gauge_slot(conn, source_id), now, now),
        )
        await _record_calibration_revision(conn, iid)
        await conn.commit()
    return await get_instrument(iid)  # type: ignore[return-value]


_INSTRUMENT_FIELDS = {"name", "code", "tag", "gauge_type", "unit", "roi", "calibration", "calibration_meta",
                      "thresholds", "enabled"}


def _scale_part(calib: dict[str, Any]) -> dict[str, Any]:
    """Параметры шкалы без ROI: их изменение означает новую ревизию калибровки."""
    full = {**DEFAULT_CALIBRATION, **(calib or {})}
    return {k: v for k, v in full.items() if k != "roi"}


async def _record_calibration_revision(conn: aiosqlite.Connection, instrument_id: str, *,
                                       origin: str = "runtime") -> None:
    """Фиксирует текущую ревизию калибровки прибора в неизменяемой `calibration_history` (INSERT OR IGNORE:
    уже записанная ревизия не перезаписывается — смена шкалы не переписывает прошлое)."""
    cur = await conn.execute(
        "SELECT calibration, calibration_meta, thresholds, calibration_rev FROM instruments WHERE id = ?",
        (instrument_id,))
    row = await cur.fetchone()
    if row is None:
        return
    now = utcnow_iso()
    await conn.execute(
        """INSERT OR IGNORE INTO calibration_history
           (instrument_id, rev, calibration, calibration_meta, thresholds, effective_from, recorded_at, origin)
           VALUES (?,?,?,?,?,?,?,?)""",
        (instrument_id, int(row["calibration_rev"] or 0), row["calibration"], row["calibration_meta"] or "{}",
         row["thresholds"], now, now, origin))


async def _update_instrument_locked(conn: aiosqlite.Connection, instrument_id: str,
                                    patch: dict[str, Any]) -> None:
    cur = await conn.execute(
        "SELECT calibration, calibration_rev, calibration_meta FROM instruments WHERE id = ?", (instrument_id,))
    row = await cur.fetchone()
    if row is None:
        return
    upd: dict[str, Any] = {k: v for k, v in patch.items() if k in _INSTRUMENT_FIELDS}
    if "calibration" in upd and _scale_part(_json_obj(row["calibration"])) != _scale_part(upd["calibration"]):
        rev = int(row["calibration_rev"] or 0) + 1
        upd["calibration_rev"] = rev
        # ручная правка шкалы без сведений об источнике считается подтверждённой инженером
        base = upd.get("calibration_meta") or {"source": "manual", "status": "confirmed"}
        upd["calibration_meta"] = {**_json_obj(row["calibration_meta"]), **base, "rev": rev}
    if not upd:
        return
    for k in ("roi", "calibration", "calibration_meta", "thresholds"):
        if k in upd:
            upd[k] = json.dumps(upd[k] or {}, ensure_ascii=False)
    if "enabled" in upd:
        upd["enabled"] = 1 if upd["enabled"] else 0
    upd["updated_at"] = utcnow_iso()
    await conn.execute(f"UPDATE instruments SET {', '.join(f'{k} = ?' for k in upd)} WHERE id = ?",
                       [*upd.values(), instrument_id])
    if "calibration_rev" in upd:
        await _record_calibration_revision(conn, instrument_id)


async def update_instrument(instrument_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Частичное обновление прибора; смена шкалы увеличивает calibration_rev. Основной прибор
    синхронизируется с камерой (обратная совместимость /api/cameras)."""
    async with _lock:
        conn = await _get_conn()
        await _update_instrument_locked(conn, instrument_id, patch)
        cur = await conn.execute("SELECT is_primary, source_id, roi FROM instruments WHERE id = ?", (instrument_id,))
        row = await cur.fetchone()
        if row is not None and row["is_primary"]:
            cam_patch = {k: patch[k] for k in ("name", "gauge_type", "unit", "thresholds") if k in patch}
            if "calibration" in patch or "roi" in patch:
                cur2 = await conn.execute("SELECT calibration FROM instruments WHERE id = ?", (instrument_id,))
                calib = _json_obj((await cur2.fetchone())["calibration"])
                roi = _json_obj(row["roi"])
                cam_patch["calibration"] = {**calib, "roi": roi} if roi else {k: v for k, v in calib.items()
                                                                              if k != "roi"}
            sets = [f"{k} = ?" for k in cam_patch]
            vals = [json.dumps(v or {}, ensure_ascii=False) if k in ("calibration", "thresholds") else v
                    for k, v in cam_patch.items()]
            if sets:
                await conn.execute(f"UPDATE cameras SET {', '.join(sets)} WHERE id = ?",
                                   [*vals, row["source_id"]])
        await conn.commit()
    return await get_instrument(instrument_id)


_HISTORY_AUX_TABLES = ("reading_rollups", "quality_intervals")


async def _purge_instrument_history(conn: aiosqlite.Connection, instrument_ids: list[str], *,
                                    with_calibration: bool = False) -> None:
    """Удаляет производные от истории данные прибора (агрегаты, интервалы недостоверности) вместе с сырой
    историей. История ревизий калибровки удаляется только вместе с самим прибором."""
    for iid in instrument_ids:
        for tbl in _HISTORY_AUX_TABLES:
            await conn.execute(f"DELETE FROM {tbl} WHERE instrument_id = ?", (iid,))
        if with_calibration:
            await conn.execute("DELETE FROM calibration_history WHERE instrument_id = ?", (iid,))


async def delete_instrument(instrument_id: str) -> bool:
    """Удаляет дополнительный прибор и его историю; основной удаляется только вместе с источником."""
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT is_primary FROM instruments WHERE id = ?", (instrument_id,))
        row = await cur.fetchone()
        if row is None or row["is_primary"]:
            return False
        await conn.execute("DELETE FROM readings WHERE instrument_id = ?", (instrument_id,))
        await _purge_instrument_history(conn, [instrument_id], with_calibration=True)
        await conn.execute("DELETE FROM instruments WHERE id = ?", (instrument_id,))
        await conn.commit()
        return True


# ---------------------------------------------------------------------------
# Репозиторий: cameras
# ---------------------------------------------------------------------------
async def list_cameras() -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM cameras ORDER BY created_at ASC")
        rows = await cur.fetchall()
    return [_row_to_camera(r) for r in rows]


async def get_camera(cam_id: str) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM cameras WHERE id = ?", (cam_id,))
        row = await cur.fetchone()
    return _row_to_camera(row) if row else None


async def create_camera(
    *,
    name: str,
    type: str,
    gauge_type: str = "pressure",
    unit: str | None = None,
    source_url: str | None = None,
    calibration: dict | None = None,
    thresholds: dict | None = None,
    cam_id: str | None = None,
) -> dict[str, Any]:
    cam_id = cam_id or new_uuid()
    unit = unit or config.GAUGE_TYPES[gauge_type]["units"][0]
    calib = {**DEFAULT_CALIBRATION, **(calibration or {})}
    thr = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    stored_url = encrypt_source_url(source_url)
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """INSERT INTO cameras
               (id, name, type, gauge_type, unit, source_url,
                calibration, thresholds, status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                cam_id, name, type, gauge_type, unit, stored_url,
                json.dumps(calib, ensure_ascii=False),
                json.dumps(thr, ensure_ascii=False),
                "offline", utcnow_iso(),
            ),
        )
        await _insert_primary_instrument(conn, {
            "id": cam_id, "name": name, "gauge_type": gauge_type, "unit": unit,
            "calibration": calib, "thresholds": thr,
        })
        await conn.commit()
    return await get_camera(cam_id)  # type: ignore[return-value]


async def update_camera(cam_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Частичное обновление камеры (имя, тип, единицы, калибровка, уставки)."""
    allowed = {
        "name", "type", "gauge_type", "unit", "source_url",
        "calibration", "thresholds", "status",
    }
    sets: list[str] = []
    vals: list[Any] = []
    for k, v in patch.items():
        if k not in allowed:
            continue
        if k == "source_url":
            v = encrypt_source_url(v)
        elif k in ("calibration", "thresholds"):
            v = json.dumps(v or {}, ensure_ascii=False)
        sets.append(f"{k} = ?")
        vals.append(v)
    if not sets:
        return await get_camera(cam_id)
    vals.append(cam_id)
    inst_patch = {k: patch[k] for k in ("name", "gauge_type", "unit", "calibration", "thresholds") if k in patch}
    if "calibration" in inst_patch:
        inst_patch["roi"] = (inst_patch["calibration"] or {}).get("roi") or {}
    async with _lock:
        conn = await _get_conn()
        await conn.execute(f"UPDATE cameras SET {', '.join(sets)} WHERE id = ?", vals)
        if inst_patch:
            await _update_instrument_locked(conn, cam_id, inst_patch)
        await conn.commit()
    return await get_camera(cam_id)


async def set_camera_status(cam_id: str, status: str) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute("UPDATE cameras SET status = ? WHERE id = ?", (status, cam_id))
        await conn.commit()


async def delete_camera(cam_id: str) -> bool:
    async with _lock:
        conn = await _get_conn()
        cur_ids = await conn.execute("SELECT id FROM instruments WHERE source_id = ?", (cam_id,))
        inst_ids = [r["id"] for r in await cur_ids.fetchall()]
        await conn.execute("DELETE FROM readings WHERE camera_id = ?", (cam_id,))
        await _purge_instrument_history(conn, inst_ids or [cam_id], with_calibration=True)
        cur = await conn.execute("DELETE FROM cameras WHERE id = ?", (cam_id,))
        await conn.commit()
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Репозиторий: readings
# ---------------------------------------------------------------------------
async def insert_reading(
    camera_id: str, value: float | None, raw_angle: float | None, status_level: str,
    timestamp: str | None = None, unit: str | None = None, run_id: str | None = None,
) -> None:
    await insert_readings([(camera_id, timestamp or utcnow_iso(), value, raw_angle, status_level, unit, run_id)])


def _clean_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


async def insert_readings(rows: Iterable[tuple[Any, ...]]) -> int:
    """Батч-запись отсчётов: (camera_id, timestamp, value, raw_angle, status_level[, unit, run_id
    [, instrument_id, calibration_rev[, quality, confidence, source_ts, measurement_key, vision_engine,
    vision_profile]]]); без instrument_id отсчёт принадлежит основному прибору.

    Идемпотентность: строка с уже существующим `measurement_key` пропускается (`ON CONFLICT DO NOTHING`),
    повтор той же пачки не создаёт дублей. Возвращает число действительно вставленных строк.
    Несуществующие данные пишутся как NULL, а не как «0»/«normal» (NaN/Inf в value/angle → NULL).
    """
    norm_rows = []
    for r in rows:
        if len(r) == 5:
            cam_id, ts, val, ang, lv = r
            unit, run_id = None, None
        elif len(r) == 6:
            cam_id, ts, val, ang, lv, unit = r
            run_id = None
        else:
            cam_id, ts, val, ang, lv, unit, run_id = r[:7]
        inst_id = r[7] if len(r) > 7 and r[7] else cam_id
        cal_rev = r[8] if len(r) > 8 else None
        extra = tuple(r[9:15]) + (None,) * max(0, 6 - len(r[9:15]))
        quality, conf, source_ts, mkey, ve, vp = extra[:6]
        norm_rows.append((cam_id, ts, _clean_float(val), _clean_float(ang), lv, unit, run_id, inst_id, cal_rev,
                          quality, _clean_float(conf), source_ts, mkey, ve, vp))
    if not norm_rows:
        return 0
    async with _lock:
        conn = await _get_conn()
        before = conn.total_changes
        await conn.executemany(
            """INSERT INTO readings (camera_id, timestamp, value, raw_angle, status_level, unit, run_id,
                                     instrument_id, calibration_rev, quality, confidence, source_ts,
                                     measurement_key, vision_engine, vision_profile)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT DO NOTHING""",
            norm_rows,
        )
        await conn.commit()
        return conn.total_changes - before


async def get_history(camera_id: str, limit: int = config.HISTORY_DEFAULT_LIMIT,
                      *, since: str | None = None, until: str | None = None,
                      run_id: str | None = None) -> list[dict[str, Any]]:
    """Последние `limit` отсчётов прибора (id основного прибора = id камеры) в хронологическом порядке."""
    clauses = ["instrument_id = ?"]
    params: list[Any] = [camera_id]
    if run_id:
        clauses.append("run_id = ?")
        params.append(run_id)
    if since:
        clauses.append("timestamp >= ?")
        params.append(since)
    if until:
        clauses.append("timestamp <= ?")
        params.append(until)
    if run_id or since or until:
        clauses.append("value IS NOT NULL")
    where_sql = " AND ".join(clauses)
    params.append(int(limit))
    async with _reader() as conn:
        cur = await conn.execute(
            f"""SELECT id, camera_id, instrument_id, timestamp, value, raw_angle, status_level, unit, run_id,
                       calibration_rev
                FROM readings WHERE {where_sql}
                ORDER BY timestamp DESC, id DESC LIMIT ?""",
            params,
        )
        rows = await cur.fetchall()
    return [dict(r) for r in reversed(rows)]


async def get_trend(camera_id: str, since: _dt.datetime, step_s: float,
                    until: _dt.datetime | None = None) -> list[dict[str, Any]]:
    """
    Агрегированный тренд с момента `since` (и до `until`, если задано): корзины по `step_s` секунд
    с минимумом, максимумом, средним и худшим уровнем тревоги в корзине.
    """
    # допуск 1e-6 корзины: julianday — double, отсчёт ровно на границе не уходит в прошлую корзину
    since = since.astimezone(_dt.timezone.utc)
    since_iso = since.isoformat(timespec="milliseconds")
    until_iso = until.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds") if until else None
    where_until = " AND timestamp <= :until" if until_iso else ""
    q_params: dict[str, Any] = {"cam": camera_id, "since": since_iso, "step": float(step_s)}
    if until_iso:
        q_params["until"] = until_iso
    async with _reader() as conn:
        cur = await conn.execute(
            f"""SELECT CAST((julianday(timestamp) - julianday(:since)) * 86400.0 / :step + 1e-6 AS INTEGER) AS b,
                       MIN(value) AS vmin, MAX(value) AS vmax, AVG(value) AS vavg, COUNT(*) AS n,
                       MAX(CASE status_level WHEN 'alert' THEN 2 WHEN 'warning' THEN 1 ELSE 0 END) AS lvl
                FROM readings
                WHERE instrument_id = :cam AND timestamp >= :since{where_until} AND value IS NOT NULL
                GROUP BY b ORDER BY b""",
            q_params,
        )
        rows = await cur.fetchall()
    levels = ("normal", "warning", "alert")
    return [{"t": (since + _dt.timedelta(seconds=r["b"] * step_s)).isoformat(timespec="seconds"),
             "min": r["vmin"], "max": r["vmax"], "avg": r["vavg"], "n": r["n"],
             "level": levels[int(r["lvl"] or 0)]} for r in rows]


def _csv_safe_text(val: Any) -> str:
    """Защита строковых ячеек CSV от инъекции формул в табличных редакторах."""
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


async def export_csv(
    camera_id: str,
    limit: int = 1_000_000,
    *,
    since: str | None = None,
    until: str | None = None,
    run_id: str | None = None,
    demo_format: bool = False,
    instrument_id: str | None = None,
    source_kind: str = "phone_cv",
    unit_override: str | None = None,
) -> str:
    """Экспорт истории телеметрии в CSV (временные метки ISO 8601, UTC)."""
    cam = await get_camera(camera_id)
    default_unit = unit_override or (cam["unit"] if cam else "")
    history = await get_history(camera_id, limit, since=since, until=until, run_id=run_id)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    if demo_format:
        inst_code = _csv_safe_text(instrument_id or camera_id)
        src_txt = _csv_safe_text(source_kind)
        writer.writerow([
            "timestamp_iso8601", "instrument_id", "source_kind",
            "value", "unit", "raw_angle_deg", "status_level",
        ])
        for r in history:
            if r["value"] is None:
                continue
            row_unit = _csv_safe_text(r.get("unit") or default_unit)
            writer.writerow([
                r["timestamp"],
                inst_code,
                src_txt,
                f"{r['value']:.4f}",
                row_unit,
                "" if r["raw_angle"] is None else f"{r['raw_angle']:.2f}",
                r["status_level"],
            ])
    else:
        writer.writerow(["timestamp_iso8601", f"value_{_csv_safe_text(default_unit)}", "raw_angle_deg", "status_level"])
        for r in history:
            writer.writerow([
                r["timestamp"],
                "" if r["value"] is None else f"{r['value']:.4f}",
                "" if r["raw_angle"] is None else f"{r['raw_angle']:.2f}",
                r["status_level"],
            ])
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Репозиторий: demo_runs (интервалы показа на защите)
# ---------------------------------------------------------------------------
def _row_to_run(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    for k in ("calibration", "thresholds"):
        try:
            d[k] = json.loads(d.get(k) or "{}")
        except json.JSONDecodeError:
            d[k] = {}
    return d


async def create_demo_run(
    *,
    camera_id: str,
    label: str | None = None,
    unit: str = "МПа",
    calibration: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
    started_at: str | None = None,
) -> dict[str, Any]:
    now = started_at or utcnow_iso()
    run_id = f"run-{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    async with _lock:
        conn = await _get_conn()
        # Завершаем открытые интервалы этой камеры, не удаляя их записи
        await conn.execute(
            "UPDATE demo_runs SET ended_at = ? WHERE camera_id = ? AND ended_at IS NULL",
            (now, camera_id),
        )
        cur = await conn.execute("SELECT COUNT(*) AS cnt FROM demo_runs WHERE camera_id = ?", (camera_id,))
        r_cnt = await cur.fetchone()
        idx = int(r_cnt["cnt"] if r_cnt else 0) + 1
        run_label = label or f"Показ №{idx}"
        await conn.execute(
            """INSERT INTO demo_runs
               (id, camera_id, label, started_at, ended_at, unit, calibration, thresholds, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                run_id, camera_id, run_label, now, None, unit,
                json.dumps(calibration or {}, ensure_ascii=False),
                json.dumps(thresholds or {}, ensure_ascii=False),
                now,
            ),
        )
        await conn.commit()
    return await get_demo_run(run_id)  # type: ignore[return-value]


async def finish_demo_run(run_id: str, ended_at: str | None = None) -> dict[str, Any] | None:
    end_ts = ended_at or utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            "UPDATE demo_runs SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
            (end_ts, run_id),
        )
        await conn.commit()
    return await get_demo_run(run_id)


async def update_demo_run_config(
    run_id: str,
    *,
    unit: str,
    calibration: dict[str, Any],
    thresholds: dict[str, Any],
    reset_start: bool = False,
) -> dict[str, Any] | None:
    now = utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        if reset_start:
            await conn.execute(
                """UPDATE demo_runs
                   SET unit = ?, calibration = ?, thresholds = ?, started_at = ?
                   WHERE id = ?""",
                (
                    unit,
                    json.dumps(calibration, ensure_ascii=False),
                    json.dumps(thresholds, ensure_ascii=False),
                    now,
                    run_id,
                ),
            )
        else:
            await conn.execute(
                """UPDATE demo_runs
                   SET unit = ?, calibration = ?, thresholds = ?
                   WHERE id = ?""",
                (
                    unit,
                    json.dumps(calibration, ensure_ascii=False),
                    json.dumps(thresholds, ensure_ascii=False),
                    run_id,
                ),
            )
        await conn.commit()
    return await get_demo_run(run_id)


async def get_demo_run(run_id: str) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """SELECT r.*,
                      (SELECT COUNT(*) FROM readings rd
                       WHERE rd.instrument_id = r.camera_id
                         AND rd.value IS NOT NULL
                         AND (rd.run_id = r.id OR (rd.run_id IS NULL AND rd.timestamp >= r.started_at
                              AND (r.ended_at IS NULL OR rd.timestamp <= r.ended_at)))) AS readings_count
               FROM demo_runs r WHERE r.id = ?""",
            (run_id,),
        )
        row = await cur.fetchone()
    return _row_to_run(row) if row else None


async def list_demo_runs(camera_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    where = "WHERE r.camera_id = ?" if camera_id else ""
    params: tuple[Any, ...] = (camera_id, int(limit)) if camera_id else (int(limit),)
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            f"""SELECT r.*,
                       (SELECT COUNT(*) FROM readings rd
                        WHERE rd.instrument_id = r.camera_id
                          AND rd.value IS NOT NULL
                          AND (rd.run_id = r.id OR (rd.run_id IS NULL AND rd.timestamp >= r.started_at
                               AND (r.ended_at IS NULL OR rd.timestamp <= r.ended_at)))) AS readings_count
                FROM demo_runs r {where}
                ORDER BY r.created_at DESC LIMIT ?""",
            params,
        )
        rows = await cur.fetchall()
    return [_row_to_run(r) for r in rows]


async def clear_history(camera_id: str) -> None:
    """Очищает историю прибора (для камеры — её основного прибора)."""
    async with _lock:
        conn = await _get_conn()
        await conn.execute("DELETE FROM readings WHERE instrument_id = ?", (camera_id,))
        await _purge_instrument_history(conn, [camera_id])
        await conn.commit()


def _iso_ms(dt: _dt.datetime) -> str:
    return dt.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds")


_ROLLUP_UPSERT = """
INSERT INTO reading_rollups
    (instrument_id, bucket_start, bucket_s, calibration_rev, n, vmin, vmax, vsum, n_warning, n_alert,
     first_ts, last_ts, invalid_s)
SELECT COALESCE(instrument_id, camera_id) AS iid,
       strftime('%Y-%m-%dT%H:%M:%S+00:00', (CAST(strftime('%s', timestamp) AS INTEGER) / :b) * :b, 'unixepoch'),
       :b,
       COALESCE(calibration_rev, -1),
       COUNT(*), MIN(value), MAX(value), SUM(value),
       SUM(CASE status_level WHEN 'warning' THEN 1 ELSE 0 END),
       SUM(CASE status_level WHEN 'alert' THEN 1 ELSE 0 END),
       MIN(timestamp), MAX(timestamp), NULL
FROM readings
WHERE timestamp >= :lo AND timestamp < :hi AND value IS NOT NULL
GROUP BY iid, (CAST(strftime('%s', timestamp) AS INTEGER) / :b), COALESCE(calibration_rev, -1)
ON CONFLICT (instrument_id, bucket_s, bucket_start, calibration_rev) DO UPDATE SET
    n = n + excluded.n,
    vmin = MIN(vmin, excluded.vmin),
    vmax = MAX(vmax, excluded.vmax),
    vsum = vsum + excluded.vsum,
    n_warning = n_warning + excluded.n_warning,
    n_alert = n_alert + excluded.n_alert,
    first_ts = MIN(first_ts, excluded.first_ts),
    last_ts = MAX(last_ts, excluded.last_ts)
"""

_ROLLUP_INVALID_S = """
UPDATE reading_rollups SET invalid_s = (
    SELECT COALESCE(SUM(MAX(0.0,
        MIN(CAST(strftime('%s', q.end_ts) AS REAL), CAST(strftime('%s', reading_rollups.bucket_start) AS REAL) + bucket_s)
        - MAX(CAST(strftime('%s', q.start_ts) AS REAL), CAST(strftime('%s', reading_rollups.bucket_start) AS REAL)))), 0.0)
    FROM quality_intervals q
    WHERE q.instrument_id = reading_rollups.instrument_id
      AND q.end_ts >= reading_rollups.bucket_start AND q.start_ts < strftime('%Y-%m-%dT%H:%M:%S+00:00',
          CAST(strftime('%s', reading_rollups.bucket_start) AS INTEGER) + bucket_s, 'unixepoch'))
WHERE bucket_s = :b AND bucket_start >= :lo_b AND bucket_start < :hi_b
"""


async def rollup_and_prune_readings(keep_days: int, *, bucket_s: int | None = None,
                                    now: _dt.datetime | None = None, chunk_hours: int = 24) -> dict[str, int]:
    """Сворачивает сырые отсчёты старше `keep_days` суток в почасовые агрегаты и удаляет их.

    Агрегат сохраняет n, min, max, сумму (среднее = vsum / n), число отсчётов warning/alert, первую и
    последнюю метки и долю недостоверного времени (`invalid_s` из `quality_intervals`), поэтому кратковременное
    превышение уставки не теряется при удалении сырых строк. Граница среза выравнивается ВНИЗ до границы корзины,
    корзина сворачивается целиком; запись агрегатов и удаление сырых строк — в одной транзакции на фрагмент
    (`chunk_hours`), между фрагментами блокировка БД отпускается, чтобы не останавливать запись телеметрии.
    Повторный вызов идемпотентен (пустой срез); запоздавшие строки старой корзины добавляются к агрегату.
    """
    b = int(bucket_s or config.HISTORY_ROLLUP_BUCKET_S)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    cutoff_dt = now - _dt.timedelta(days=keep_days)
    cutoff_epoch = int(cutoff_dt.timestamp()) // b * b
    cutoff_iso = _iso_ms(_dt.datetime.fromtimestamp(cutoff_epoch, _dt.timezone.utc))
    out = {"readings_deleted": 0, "buckets_written": 0, "chunks": 0}
    chunk_s = max(b, int(chunk_hours * 3600) // b * b)
    while True:
        async with _lock:
            conn = await _get_conn()
            cur = await conn.execute("SELECT MIN(timestamp) FROM readings WHERE timestamp < ?", (cutoff_iso,))
            row = await cur.fetchone()
            if row is None or row[0] is None:
                break
            try:
                first = _dt.datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
                if first.tzinfo is None:
                    first = first.replace(tzinfo=_dt.timezone.utc)
            except ValueError:
                # нечитаемая метка: удаляем строку без агрегата, чтобы не зациклиться (счётчик в отчёте)
                cur = await conn.execute("DELETE FROM readings WHERE timestamp = ?", (row[0],))
                await conn.commit()
                out["readings_deleted"] += cur.rowcount or 0
                continue
            lo_epoch = int(first.timestamp()) // b * b
            hi_epoch = min(cutoff_epoch, lo_epoch + chunk_s)
            lo_iso = _iso_ms(_dt.datetime.fromtimestamp(lo_epoch, _dt.timezone.utc))
            hi_iso = _iso_ms(_dt.datetime.fromtimestamp(hi_epoch, _dt.timezone.utc))
            lo_b = _dt.datetime.fromtimestamp(lo_epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            hi_b = _dt.datetime.fromtimestamp(hi_epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(_ROLLUP_UPSERT, {"b": b, "lo": lo_iso, "hi": hi_iso})
                out["buckets_written"] += cur.rowcount or 0
                await conn.execute(_ROLLUP_INVALID_S, {"b": b, "lo_b": lo_b, "hi_b": hi_b})
                cur = await conn.execute("DELETE FROM readings WHERE timestamp < ?", (hi_iso,))
                out["readings_deleted"] += cur.rowcount or 0
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
            out["chunks"] += 1
        await asyncio.sleep(0)
    return out


async def prune_history(keep_days: int = 90) -> int:
    """Срок хранения сырой истории: сырые отсчёты старше `keep_days` суток сворачиваются в агрегаты
    (`rollup_and_prune_readings`) и удаляются; устаревшие агрегаты, интервалы недостоверности, телеметрия
    вне реестра и снимки прогноза удаляются по своим срокам. Возвращает число удалённых строк."""
    rolled = await rollup_and_prune_readings(keep_days)
    now = _dt.datetime.now(_dt.timezone.utc)
    cutoff = _iso_ms(now - _dt.timedelta(days=keep_days))
    agg_cutoff = _iso_ms(now - _dt.timedelta(days=max(keep_days, config.HISTORY_ROLLUP_KEEP_DAYS)))
    async with _lock:
        conn = await _get_conn()
        cur2 = await conn.execute("DELETE FROM instrument_readings WHERE timestamp < ?", (cutoff,))
        cur3 = await conn.execute("DELETE FROM predictive_snapshots WHERE computed_at < ?", (cutoff,))
        cur4 = await conn.execute("DELETE FROM reading_rollups WHERE bucket_start < ?", (agg_cutoff,))
        cur5 = await conn.execute("DELETE FROM quality_intervals WHERE closed = 1 AND end_ts < ?", (agg_cutoff,))
        await conn.commit()
        return int(rolled["readings_deleted"]) + sum(c.rowcount or 0 for c in (cur2, cur3, cur4, cur5))


async def get_rollups(instrument_id: str, *, since_iso: str | None = None, until_iso: str | None = None,
                      limit: int = 10000) -> list[dict[str, Any]]:
    """Почасовые агрегаты истории прибора (хронологически). `mean = vsum / n`; корзина без достоверных отсчётов
    агрегата не имеет — её недостоверность описана в `quality_intervals`."""
    clauses, params = ["instrument_id = ?"], [instrument_id]
    if since_iso:
        clauses.append("bucket_start >= ?")
        params.append(since_iso)
    if until_iso:
        clauses.append("bucket_start <= ?")
        params.append(until_iso)
    params.append(int(limit))
    async with _reader() as conn:
        cur = await conn.execute(
            f"""SELECT instrument_id, bucket_start, bucket_s, calibration_rev, n, vmin, vmax, vsum, n_warning,
                       n_alert, first_ts, last_ts, invalid_s FROM reading_rollups
                WHERE {' AND '.join(clauses)} ORDER BY bucket_start ASC, calibration_rev ASC LIMIT ?""", params)
        rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["mean"] = (d["vsum"] / d["n"]) if d["n"] and d["vsum"] is not None else None
        out.append(d)
    return out


async def upsert_quality_intervals(rows: Iterable[dict[str, Any]]) -> int:
    """Запись интервалов недостоверности (см. `quality_log.QualityIntervalTracker`). Ключ — (прибор, начало)."""
    data = [(r["instrument_id"], r["start_ts"], r["end_ts"], r.get("quality_state"), r.get("reason"),
             r.get("reason_class"), r.get("calibration_rev"), int(r.get("n_samples") or 1),
             1 if r.get("closed") else 0) for r in rows]
    if not data:
        return 0
    async with _lock:
        conn = await _get_conn()
        await conn.executemany(
            """INSERT INTO quality_intervals
               (instrument_id, start_ts, end_ts, quality_state, reason, reason_class, calibration_rev,
                n_samples, closed)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT (instrument_id, start_ts) DO UPDATE SET
                   end_ts = excluded.end_ts, n_samples = excluded.n_samples, closed = excluded.closed,
                   quality_state = excluded.quality_state, reason = excluded.reason,
                   reason_class = excluded.reason_class""", data)
        await conn.commit()
    return len(data)


async def list_quality_intervals(instrument_id: str, *, since_iso: str | None = None,
                                 until_iso: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
    clauses, params = ["instrument_id = ?"], [instrument_id]
    if since_iso:
        clauses.append("end_ts >= ?")
        params.append(since_iso)
    if until_iso:
        clauses.append("start_ts <= ?")
        params.append(until_iso)
    params.append(int(limit))
    async with _reader() as conn:
        cur = await conn.execute(
            f"SELECT * FROM quality_intervals WHERE {' AND '.join(clauses)} ORDER BY start_ts ASC LIMIT ?", params)
        return [dict(r) for r in await cur.fetchall()]


async def get_calibration_history(instrument_id: str) -> list[dict[str, Any]]:
    """Неизменяемая история ревизий калибровки прибора по возрастанию `rev`. `effective_from = NULL` — время
    начала действия неизвестно (ревизия существовала до введения истории)."""
    async with _reader() as conn:
        cur = await conn.execute(
            "SELECT * FROM calibration_history WHERE instrument_id = ? ORDER BY rev ASC", (instrument_id,))
        rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["calibration"] = _json_obj(d.get("calibration"))
        d["calibration_meta"] = _json_obj(d.get("calibration_meta"))
        d["thresholds"] = _json_obj(d.get("thresholds"))
        out.append(d)
    return out


async def backup_now(target: Any = None) -> dict[str, Any]:
    """Согласованная копия действующей БД (онлайн, без остановки записи) с проверкой `integrity_check`.
    Без `target` — `<каталог БД>/backups/<имя>-manual-<время>.db`. Существующие файлы не затираются."""
    from pathlib import Path

    db_file = config.get_db_path()
    path = Path(target) if target else (db_file.parent / "backups" /
                                        f"{db_file.stem}-manual-{db_migrations._utc_now_compact()}.db")
    async with _lock:
        conn = await _get_conn()
        await conn.commit()
        await db_migrations.backup_database(conn, path)
    info = db_migrations.verify_database_file(path)
    return {"path": str(path), "size_bytes": path.stat().st_size, **info}


async def check_consistency() -> list[dict[str, Any]]:
    """Проверка инвариантов данных (только чтение). Возвращает список нарушений `{code, count, detail}`; пусто — норма.

    Инварианты: у каждого источника есть ровно один основной прибор; калибровка и уставки основного прибора совпадают
    с `cameras` (двойной источник истины, синхронизируется вручную); строки `readings` ссылаются на существующий
    прибор и не имеют `calibration_rev` больше текущей ревизии; слоты Modbus и `gauge_slot` уникальны; ревизия
    прибора имеет запись в `calibration_history`; значения `readings.value` конечны.
    """
    problems: list[dict[str, Any]] = []

    async def q(sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()

    def add(code: str, rows: list[Any], detail: str) -> None:
        if rows:
            problems.append({"code": code, "count": len(rows), "detail": detail, "examples": [str(r[0]) for r in rows[:5]]})

    async with _reader() as conn:
        add("camera_without_primary_instrument",
            await q("SELECT c.id FROM cameras c LEFT JOIN instruments i ON i.id = c.id AND i.is_primary = 1 "
                    "WHERE i.id IS NULL"), "источник без основного прибора")
        add("instrument_without_camera",
            await q("SELECT i.id FROM instruments i LEFT JOIN cameras c ON c.id = i.source_id WHERE c.id IS NULL"),
            "прибор без источника")
        add("reading_without_instrument",
            await q("SELECT DISTINCT COALESCE(instrument_id, camera_id) FROM readings r WHERE NOT EXISTS "
                    "(SELECT 1 FROM instruments i WHERE i.id = COALESCE(r.instrument_id, r.camera_id))"),
            "отсчёты удалённого или неизвестного прибора")
        add("reading_calibration_rev_from_future",
            await q("SELECT DISTINCT r.instrument_id FROM readings r JOIN instruments i ON i.id = r.instrument_id "
                    "WHERE r.calibration_rev IS NOT NULL AND r.calibration_rev > i.calibration_rev"),
            "ревизия калибровки отсчёта больше текущей ревизии прибора")
        add("duplicate_modbus_slot",
            await q("SELECT modbus_slot FROM instruments WHERE modbus_slot IS NOT NULL GROUP BY modbus_slot "
                    "HAVING COUNT(*) > 1"), "повторяющийся слот Modbus")
        add("missing_calibration_history",
            await q("SELECT i.id FROM instruments i LEFT JOIN calibration_history h ON h.instrument_id = i.id "
                    "AND h.rev = i.calibration_rev WHERE h.id IS NULL"),
            "у текущей ревизии нет записи истории калибровки")
        add("non_finite_value",
            await q("SELECT id FROM readings WHERE value IS NOT NULL AND (value != value OR ABS(value) > 1e300)"),
            "нефинитное значение в readings")
        prim = await q("SELECT c.id, c.calibration AS cc, c.thresholds AS ct, i.calibration AS ic, i.thresholds AS it "
                       "FROM cameras c JOIN instruments i ON i.id = c.id AND i.is_primary = 1")
        diverged = []
        for r in prim:
            cc, ic = _json_obj(r["cc"]), _json_obj(r["ic"])
            cc.pop("roi", None)
            ic.pop("roi", None)
            if {**DEFAULT_CALIBRATION, **cc} != {**DEFAULT_CALIBRATION, **ic} or                     {**DEFAULT_THRESHOLDS, **_json_obj(r["ct"])} != {**DEFAULT_THRESHOLDS, **_json_obj(r["it"])}:
                diverged.append((r["id"],))
        add("primary_instrument_diverged_from_camera", diverged,
            "калибровка/уставки основного прибора расходятся с cameras (двойной источник истины)")
    return problems


async def set_state(key: str, value: Any) -> None:
    """Сохраняет состояние подсистемы (JSON) под ключом, например `forecast_calibrator` или `ref:<прибор>:<ревизия>`."""
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            "INSERT INTO app_state (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), utcnow_iso()))
        await conn.commit()


async def get_state(key: str) -> Any | None:
    """Состояние по ключу; `None`, если не сохранено или повреждено (повреждение не бросает исключение)."""
    async with _reader() as conn:
        cur = await conn.execute("SELECT value FROM app_state WHERE key = ?", (key,))
        row = await cur.fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["value"])
    except (TypeError, json.JSONDecodeError):
        return None


async def delete_state(key: str) -> bool:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
        await conn.commit()
        return (cur.rowcount or 0) > 0


async def get_instrument_series_ext(instrument_id: str, *, since_iso: str, until_iso: str | None = None,
                                    limit: int = 5000) -> list[dict[str, Any]]:
    """Достоверные отсчёты прибора с качеством: `{t, value, confidence, quality, calibration_rev}` по возрастанию
    времени, только текущей ревизии калибровки (как `get_instrument_series`). `confidence`/`quality` — `None` у строк
    до миграции 2. Недостоверные периоды (причины) — в `list_quality_intervals`."""
    clauses = ["COALESCE(r.instrument_id, r.camera_id) = ?", "r.timestamp >= ?", "r.value IS NOT NULL"]
    params: list[Any] = [instrument_id, since_iso]
    if until_iso:
        clauses.append("r.timestamp <= ?")
        params.append(until_iso)
    params.append(int(limit))
    async with _reader() as conn:
        cur = await conn.execute(
            f"""SELECT r.timestamp, r.value, r.confidence, r.quality, r.calibration_rev
                FROM readings r LEFT JOIN instruments i ON i.id = COALESCE(r.instrument_id, r.camera_id)
                WHERE {' AND '.join(clauses)}
                  AND (i.id IS NULL OR COALESCE(r.calibration_rev, 0) = i.calibration_rev)
                ORDER BY r.timestamp ASC, r.id ASC LIMIT ?""", params)
        rows = await cur.fetchall()
    out = []
    for r in rows:
        try:
            t = _dt.datetime.fromisoformat(str(r["timestamp"]).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=_dt.timezone.utc)
        except ValueError:
            continue
        out.append({"t": t.timestamp(), "value": r["value"], "confidence": r["confidence"], "quality": r["quality"],
                    "calibration_rev": r["calibration_rev"]})
    return out


async def get_quality_summary(instrument_id: str, *, since_iso: str, until_iso: str,
                              low_confidence: float = 0.5) -> dict[str, Any]:
    """Сводка качества прибора за окно: число достоверных отсчётов, доля низкой уверенности, время недостоверности
    по причинам. Доли — `None`, если знаменатель неизвестен (нет отсчётов с уверенностью / нулевое окно)."""
    t0 = _dt.datetime.fromisoformat(since_iso)
    t1 = _dt.datetime.fromisoformat(until_iso)
    window_s = max(0.0, (t1 - t0).total_seconds())
    async with _reader() as conn:
        cur = await conn.execute(
            """SELECT COUNT(*) AS n, COUNT(confidence) AS n_conf, AVG(confidence) AS mean_conf,
                      SUM(CASE WHEN confidence IS NOT NULL AND confidence < ? THEN 1 ELSE 0 END) AS n_low
               FROM readings WHERE COALESCE(instrument_id, camera_id) = ? AND timestamp >= ? AND timestamp <= ?
                 AND value IS NOT NULL""", (float(low_confidence), instrument_id, since_iso, until_iso))
        r = await cur.fetchone()
        cur = await conn.execute(
            """SELECT reason, start_ts, end_ts FROM quality_intervals
               WHERE instrument_id = ? AND end_ts >= ? AND start_ts <= ?""", (instrument_id, since_iso, until_iso))
        ivs = await cur.fetchall()
    by_reason: dict[str, float] = {}
    for iv in ivs:
        try:
            a = max(t0, _dt.datetime.fromisoformat(iv["start_ts"]))
            b = min(t1, _dt.datetime.fromisoformat(iv["end_ts"]))
        except ValueError:
            continue
        key = iv["reason"] or "unknown"
        by_reason[key] = by_reason.get(key, 0.0) + max(0.0, (b - a).total_seconds())
    invalid_s = sum(by_reason.values())
    n_conf = int(r["n_conf"] or 0)
    return {
        "instrument_id": instrument_id, "window_s": window_s, "n_valid": int(r["n"] or 0), "n_with_confidence": n_conf,
        "mean_confidence": None if not n_conf else float(r["mean_conf"]),
        "low_confidence_share": None if not n_conf else float(r["n_low"] or 0) / n_conf,
        "low_confidence_threshold": float(low_confidence),
        "invalid_s": invalid_s, "invalid_share": None if window_s <= 0 else min(1.0, invalid_s / window_s),
        "invalid_by_reason_s": by_reason,
    }


async def get_schema_info() -> dict[str, Any]:
    """Версия схемы, журнал миграций и число строк таблиц (для диагностики и приёмки)."""
    async with _reader() as conn:
        version = await db_migrations.get_user_version(conn)
        cur = await conn.execute("SELECT version, name, applied_at FROM schema_migrations ORDER BY version")
        applied = [dict(r) for r in await cur.fetchall()]
        counts = await db_migrations.table_counts(conn)
    async with _lock:  # режимы журнала и синхронизации — свойства основного (пишущего) соединения
        wconn = await _get_conn()
        cur = await wconn.execute("PRAGMA journal_mode")
        jm = (await cur.fetchone())[0]
        cur = await wconn.execute("PRAGMA synchronous")
        sync = (await cur.fetchone())[0]
    return {"user_version": version, "latest_version": db_migrations.LATEST_VERSION, "applied": applied,
            "table_counts": counts, "journal_mode": jm, "synchronous": sync}


async def insert_instrument_readings(rows: Iterable[tuple[Any, ...]]) -> int:
    """Пакетная запись телеметрии приборов вне реестра камер.

    Кортеж: (instrument_id, source_kind, timestamp, value, status_level, unit).
    Невалидные значения (None/NaN/Inf) не записываются.
    """
    clean: list[tuple[Any, ...]] = []
    for iid, kind, ts, val, lv, unit in rows:
        v = _clean_float(val)
        if v is None:
            continue
        clean.append((iid, kind, ts, v, lv if lv in ("normal", "warning", "alert") else "normal", unit))
    if not clean:
        return 0
    async with _lock:
        conn = await _get_conn()
        await conn.executemany(
            """INSERT INTO instrument_readings (instrument_id, source_kind, timestamp, value, status_level, unit)
               VALUES (?,?,?,?,?,?)""",
            clean,
        )
        await conn.commit()
    return len(clean)


# ---------------------------------------------------------------------------
# Историческая агрегация по периоду для генератора ТЗ (DEF-03)
# ---------------------------------------------------------------------------
async def get_period_reading_stats(
    since_iso: str,
    until_iso: str | None = None,
    camera_ids: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Возвращает фактическую статистику по таблицам `readings` (камеры) и
    `instrument_readings` (приборы вне реестра камер) за [since_iso, until_iso]:
    число точек, min/max/avg, время пика, охваченный интервал, реальную длительность
    нахождения в зонах warning/alert (мин) и пиковую скорость изменения (ед/мин)
    по последовательным временным меткам.

    Агрегация выполняется в SQLite (оконные функции LAG/FIRST_VALUE), без выгрузки
    строк периода в Python: за 30 суток живая камера даёт ~2,6 млн отсчётов.
    Интервалы между соседними точками длиннее 600 с (разрыв связи/простой) не
    засчитываются ни во время перегрузки, ни в скорость изменения.
    """
    clauses = ["timestamp >= ?", "value IS NOT NULL"]
    params: list[Any] = [since_iso]
    if until_iso:
        clauses.append("timestamp <= ?")
        params.append(until_iso)
    id_clause = ""
    id_params: list[Any] = []
    if camera_ids:
        ph = ",".join("?" for _ in camera_ids)
        id_clause = f" AND {{col}} IN ({ph})"
        id_params = list(camera_ids)
    where_sql = " AND ".join(clauses)
    sql = f"""
        WITH src AS (
            SELECT instrument_id AS cid, timestamp AS ts, value AS v, status_level AS lv, id AS rid, 0 AS tbl
            FROM readings WHERE {where_sql}{id_clause.format(col="instrument_id")}
            UNION ALL
            SELECT instrument_id, timestamp, value, status_level, id, 1
            FROM instrument_readings WHERE {where_sql}{id_clause.format(col="instrument_id")}
        ),
        seq AS (
            SELECT cid, ts, v, lv,
                   (julianday(ts) - julianday(LAG(ts) OVER w)) * 86400.0 AS dt_s,
                   LAG(v) OVER w AS pv,
                   LAG(lv) OVER w AS plv,
                   FIRST_VALUE(ts) OVER (PARTITION BY cid ORDER BY v DESC, ts ASC, tbl ASC, rid ASC) AS peak_ts
            FROM src
            WINDOW w AS (PARTITION BY cid ORDER BY ts ASC, tbl ASC, rid ASC)
        )
        SELECT cid,
               COUNT(*) AS n,
               MIN(v) AS min_val,
               MAX(v) AS max_val,
               AVG(v) AS avg_val,
               MIN(ts) AS first_ts,
               MAX(ts) AS last_ts,
               MAX(peak_ts) AS peak_ts,
               (julianday(MAX(ts)) - julianday(MIN(ts))) * 1440.0 AS cov_min,
               COALESCE(SUM(CASE WHEN plv IN ('warning','alert') AND dt_s > 0.001 AND dt_s <= 600.0
                                 THEN dt_s ELSE 0 END), 0) AS overload_s,
               COALESCE(MAX(CASE WHEN dt_s > 0.001 AND dt_s <= 600.0
                                 THEN ABS(v - pv) / (dt_s / 60.0) END), 0) AS peak_rate,
               SUM(CASE WHEN lv = 'alert' THEN 1 ELSE 0 END) AS alert_samples,
               SUM(CASE WHEN lv = 'warning' THEN 1 ELSE 0 END) AS warning_samples
        FROM seq
        GROUP BY cid
    """
    all_params = params + id_params + params + id_params
    async with _reader() as conn:
        cur = await conn.execute(sql, all_params)
        rows = await cur.fetchall()

    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not r["n"]:
            continue
        peak_rate = _clean_float(r["peak_rate"]) or 0.0
        out[r["cid"]] = {
            "samples_count": int(r["n"]),
            "min_val": round(float(r["min_val"]), 4) if r["min_val"] is not None else None,
            "max_val": round(float(r["max_val"]), 4) if r["max_val"] is not None else None,
            "avg_val": round(float(r["avg_val"]), 4) if r["avg_val"] is not None else None,
            "peak_ts": r["peak_ts"],
            "first_ts": r["first_ts"],
            "last_ts": r["last_ts"],
            "coverage_min": round(max(0.0, _clean_float(r["cov_min"]) or 0.0), 2),
            "overload_min": round((_clean_float(r["overload_s"]) or 0.0) / 60.0, 2),
            "peak_rate_per_min": round(peak_rate, 3),
            "alert_samples": int(r["alert_samples"] or 0),
            "warning_samples": int(r["warning_samples"] or 0),
        }
    return out


# ---------------------------------------------------------------------------
# Персистентный журнал событий (DEF-20)
# ---------------------------------------------------------------------------
async def save_event(ev: dict[str, Any], snapshot_blob: bytes | None = None) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """INSERT OR REPLACE INTO events
               (id, ts, kind, cam_id, cam_name, level, prev_level, value, unit,
                setpoint, setpoint_value, text, has_frame, acked, acked_ts, acked_by,
                ref_event_id, ref_ts, ref_level, duration_s, snapshot_blob, instrument_id, source_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                int(ev["id"]), ev["ts"], ev["kind"], ev.get("cam_id"), ev.get("cam_name"),
                ev.get("level"), ev.get("prev_level"), _clean_float(ev.get("value")), ev.get("unit"),
                ev.get("setpoint"), _clean_float(ev.get("setpoint_value")), ev.get("text") or "",
                1 if (snapshot_blob is not None or ev.get("has_frame")) else 0,
                1 if ev.get("acked") else 0, ev.get("acked_ts"), ev.get("acked_by"),
                ev.get("ref_event_id"), ev.get("ref_ts"), ev.get("ref_level"),
                _clean_float(ev.get("duration_s")), snapshot_blob,
                ev.get("instrument_id"), ev.get("source_id"),
            ),
        )
        await conn.commit()


async def update_events_ack(ev_ids: list[int], acked_ts: str, acked_by: str) -> None:
    if not ev_ids:
        return
    ph = ",".join("?" for _ in ev_ids)
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            f"UPDATE events SET acked = 1, acked_ts = ?, acked_by = ? WHERE id IN ({ph})",
            [acked_ts, acked_by, *ev_ids],
        )
        await conn.commit()


async def load_persisted_events(limit: int = config.EVENTS_MAX) -> tuple[list[dict[str, Any]], dict[int, bytes]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """SELECT id, ts, kind, cam_id, cam_name, level, prev_level, value, unit,
                      setpoint, setpoint_value, text, has_frame, acked, acked_ts, acked_by,
                      ref_event_id, ref_ts, ref_level, duration_s, snapshot_blob, instrument_id, source_id
               FROM events
               ORDER BY id DESC
               LIMIT ?""",
            (int(limit),),
        )
        rows = await cur.fetchall()
    events: list[dict[str, Any]] = []
    snaps: dict[int, bytes] = {}
    for r in reversed(rows):
        d = dict(r)
        blob = d.pop("snapshot_blob", None)
        d["has_frame"] = bool(d["has_frame"] and blob is not None)
        d["acked"] = bool(d["acked"])
        if blob is not None:
            snaps[int(d["id"])] = bytes(blob)
        events.append(d)
    return events, snaps


async def list_events_in_period(
    since_iso: str,
    until_iso: str | None = None,
    cam_id: str | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    clauses = ["ts >= ?"]
    params: list[Any] = [since_iso]
    if until_iso:
        clauses.append("ts <= ?")
        params.append(until_iso)
    if cam_id:
        clauses.append("cam_id = ?")
        params.append(cam_id)
    params.append(int(limit))
    async with _reader() as conn:
        cur = await conn.execute(
            f"""SELECT id, ts, kind, cam_id, cam_name, level, prev_level, value, unit,
                       setpoint, setpoint_value, text, has_frame, acked, acked_ts, acked_by,
                       ref_event_id, ref_ts, ref_level, duration_s, instrument_id, source_id
                FROM events
                WHERE {' AND '.join(clauses)}
                ORDER BY ts DESC, id DESC
                LIMIT ?""",
            params,
        )
        rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["has_frame"] = bool(d["has_frame"])
        d["acked"] = bool(d["acked"])
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Персистентные автотриггеры генерации ТЗ (DEF-20, REQ-DA-09)
# ---------------------------------------------------------------------------
async def create_or_get_auto_spec_trigger(
    *,
    fingerprint: str,
    instrument_id: str,
    code: str,
    name: str,
    group_name: str,
    health_score: float,
    root_cause: str,
    reason: str,
    incident_ids: list[int],
) -> tuple[dict[str, Any], bool]:
    """Идемпотентно создаёт задачу автогенерации ТЗ по fingerprint; возвращает (row, created)."""
    now = utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM auto_spec_triggers WHERE fingerprint = ?", (fingerprint,))
        existing = await cur.fetchone()
        if existing is not None:
            d = dict(existing)
            d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
            return d, False
        cur_ins = await conn.execute(
            """INSERT INTO auto_spec_triggers
               (fingerprint, instrument_id, code, name, group_name, health_score, root_cause,
                reason, triggered_at, status, attempts, incident_ids_json, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,'pending',0,?,?)""",
            (
                fingerprint, instrument_id, code, name, group_name, float(health_score),
                root_cause, reason, now, json.dumps(incident_ids), now,
            ),
        )
        tid = int(cur_ins.lastrowid or 0)
        await conn.commit()
        cur2 = await conn.execute("SELECT * FROM auto_spec_triggers WHERE id = ?", (tid,))
        row = await cur2.fetchone()
    d = dict(row)  # type: ignore[arg-type]
    d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
    return d, True


async def update_auto_spec_trigger(
    trigger_id: int,
    *,
    status: str,
    attempts: int,
    doc_number: str | None = None,
    md_path: str | None = None,
    docx_path: str | None = None,
    error: str | None = None,
) -> dict[str, Any] | None:
    now = utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """UPDATE auto_spec_triggers
               SET status = ?, attempts = ?, doc_number = COALESCE(?, doc_number),
                   md_path = COALESCE(?, md_path), docx_path = COALESCE(?, docx_path),
                   error = ?, updated_at = ?
               WHERE id = ?""",
            (status, int(attempts), doc_number, md_path, docx_path, error, now, int(trigger_id)),
        )
        await conn.commit()
        cur = await conn.execute("SELECT * FROM auto_spec_triggers WHERE id = ?", (int(trigger_id),))
        row = await cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
    return d


async def list_auto_spec_triggers(limit: int = 50) -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            "SELECT * FROM auto_spec_triggers ORDER BY triggered_at DESC, id DESC LIMIT ?",
            (int(limit),),
        )
        rows = await cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
        out.append(d)
    return out


async def get_last_auto_spec_trigger(instrument_id: str, root_cause: str) -> dict[str, Any] | None:
    """Последняя задача автогенерации ТЗ по прибору и первопричине (для подавления дублей между бакетами)."""
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """SELECT * FROM auto_spec_triggers WHERE instrument_id = ? AND root_cause = ?
               ORDER BY triggered_at DESC, id DESC LIMIT 1""",
            (instrument_id, root_cause),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
    return d


async def get_auto_spec_trigger(trigger_id: int) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM auto_spec_triggers WHERE id = ?", (int(trigger_id),))
        row = await cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    d["incident_ids"] = json.loads(d.pop("incident_ids_json", "[]") or "[]")
    return d


# ---------------------------------------------------------------------------
# Пользователи, сессии и аудит-лог (DEF-07)
# ---------------------------------------------------------------------------
async def upsert_user(username: str, password_hash: str, role: str) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """INSERT INTO users (username, password_hash, role, active, created_at)
               VALUES (?,?,?,1,?)
               ON CONFLICT(username) DO NOTHING""",
            (username, password_hash, role, utcnow_iso()),
        )
        await conn.commit()


async def get_user(username: str) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM users WHERE username = ? AND active = 1", (username,))
        row = await cur.fetchone()
    return dict(row) if row else None


async def list_users() -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT username, role, active, created_at FROM users ORDER BY username ASC")
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def create_session(token_hash: str, username: str, role: str, expires_at: str) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            "INSERT OR REPLACE INTO sessions (token_hash, username, role, created_at, expires_at) VALUES (?,?,?,?,?)",
            (token_hash, username, role, utcnow_iso(), expires_at),
        )
        await conn.commit()


async def get_session(token_hash: str) -> dict[str, Any] | None:
    now = utcnow_iso()
    async with _lock:
        conn = await _get_conn()
        # Роль берётся из актуальной учётной записи: отключение пользователя или понижение
        # роли действует сразу, без ожидания истечения ранее выданной сессии.
        cur = await conn.execute(
            """SELECT s.token_hash, s.username, u.role AS role, s.created_at, s.expires_at
               FROM sessions s JOIN users u ON u.username = s.username AND u.active = 1
               WHERE s.token_hash = ? AND s.expires_at > ?""",
            (token_hash, now),
        )
        row = await cur.fetchone()
    return dict(row) if row else None


async def prune_sessions() -> int:
    """Удаляет истёкшие сессии; возвращает число удалённых."""
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utcnow_iso(),))
        await conn.commit()
        return cur.rowcount or 0


async def delete_session(token_hash: str) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        await conn.commit()


async def log_audit(
    *,
    username: str | None,
    role: str | None,
    action: str,
    target: str | None = None,
    status_code: int | None = None,
    ip: str | None = None,
) -> None:
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            "INSERT INTO audit_log (ts, username, role, action, target, status_code, ip) VALUES (?,?,?,?,?,?,?)",
            (utcnow_iso(), username, role, action, target, status_code, ip),
        )
        await conn.commit()


async def list_audit_log(limit: int = 100) -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (int(limit),))
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Унифицированная выгрузка временных рядов (multi-gauge ready) для Predictive Analytics
# ---------------------------------------------------------------------------
def _parse_utc_ts(iso_str: str | None) -> float | None:
    if not iso_str:
        return None
    s = str(iso_str).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


async def get_instrument_series(
    instrument_ids: list[str] | None = None,
    *,
    since_iso: str,
    until_iso: str | None = None,
    max_per_instrument: int = 360,
    calibration_revs: dict[str, int | None] | None = None,
    units: dict[str, str | None] | None = None,
) -> dict[str, list[tuple[float, float]]]:
    """
    Возвращает хронологические временные ряды `(unix_ts, value)` по `instrument_id`
    из объединённого архива `readings` (по `COALESCE(instrument_id, camera_id)`) и
    `instrument_readings` за окно `[since_iso, until_iso]`.

    Для приборов реестра `instruments` берутся только строки текущей ревизии калибровки
    (`readings.calibration_rev`, NULL = ревизия 0): после смены шкалы ряд начинается заново, и прогноз
    не видит ложного скачка. Строки приборов вне реестра (стенд `instrument_readings`, удалённые
    приборы) не фильтруются — калибровки у них нет.

    MATH-FIX-01 (P-02): `calibration_revs[iid]` — ревизия, для которой строится расчёт; строки `readings` другой
    ревизии отбрасываются, даже если ревизия в реестре уже сменилась во время расчёта (тогда ряд пуст — расчёт
    получает «недостаточно данных», а не склейку шкал). `units[iid]` — единица прибора: строки с другой записанной
    единицей (NULL — не известна, не фильтруется) отбрасываются. Фильтры применяются до прореживания.
    """
    since_ts = _parse_utc_ts(since_iso)
    until_ts = _parse_utc_ts(until_iso)

    def _build_where(prefix: str) -> tuple[str, list[Any]]:
        ts_c = f"{prefix}timestamp"
        val_c = f"{prefix}value"
        cls = [
            f"julianday({ts_c}) IS NOT NULL",
            f"(julianday({ts_c}) + 1e-8) >= julianday(?)",
            f"{val_c} IS NOT NULL",
        ]
        prms: list[Any] = [since_iso]
        if until_iso:
            cls.append(f"(julianday({ts_c}) - 1e-8) <= julianday(?)")
            prms.append(until_iso)
        return " AND ".join(cls), prms

    id_clause_r = ""
    id_clause_ir = ""
    id_params: list[Any] = []
    if instrument_ids:
        ph = ",".join("?" for _ in instrument_ids)
        id_clause_r = f" AND COALESCE(r.instrument_id, r.camera_id) IN ({ph})"
        id_clause_ir = f" AND instrument_id IN ({ph})"
        id_params = list(instrument_ids)

    where_sql_r, params_r = _build_where("r.")
    where_sql, params_ir = _build_where("")
    sql = f"""
        SELECT iid, ts, val, rid, rev, unit FROM (
            SELECT COALESCE(r.instrument_id, r.camera_id) AS iid, r.timestamp AS ts, r.value AS val,
                   r.id AS rid, COALESCE(r.calibration_rev, 0) AS rev, r.unit AS unit
            FROM readings r
            LEFT JOIN instruments i ON i.id = COALESCE(r.instrument_id, r.camera_id)
            WHERE {where_sql_r}{id_clause_r}
              AND (i.id IS NULL OR COALESCE(r.calibration_rev, 0) = i.calibration_rev)
            UNION ALL
            SELECT instrument_id AS iid, timestamp AS ts, value AS val, id AS rid, NULL AS rev, unit
            FROM instrument_readings WHERE {where_sql}{id_clause_ir}
        )
        ORDER BY iid ASC, julianday(ts) ASC, rid ASC
    """
    all_params = params_r + id_params + params_ir + id_params
    async with _reader() as conn:
        cur = await conn.execute(sql, all_params)
        rows = await cur.fetchall()

    raw_map: dict[str, list[tuple[float, int, float]]] = {}
    want_rev = calibration_revs or {}
    want_unit = units or {}
    for r in rows:
        val = _clean_float(r["val"])
        if val is None:
            continue
        iid_s = str(r["iid"])
        exp_rev = want_rev.get(iid_s)
        if exp_rev is not None and r["rev"] is not None and int(r["rev"]) != int(exp_rev):
            continue
        exp_unit = want_unit.get(iid_s)
        if exp_unit and r["unit"] and str(r["unit"]) != str(exp_unit):
            continue
        pt_ts = _parse_utc_ts(r["ts"])
        if pt_ts is None:
            continue
        if since_ts is not None and pt_ts < since_ts:
            continue
        if until_ts is not None and pt_ts > until_ts:
            continue
        raw_map.setdefault(iid_s, []).append((pt_ts, int(r["rid"] or 0), val))

    # Равномерное прореживание только при превышении max_per_instrument с сохранением краёв
    lim = max(16, int(max_per_instrument))
    out: dict[str, list[tuple[float, float]]] = {}
    for iid, raw_pts in raw_map.items():
        raw_pts.sort(key=lambda p: (p[0], p[1]))
        pts = [(p[0], p[2]) for p in raw_pts]
        if len(pts) <= lim:
            out[iid] = pts
        else:
            step = (len(pts) - 1) / float(lim - 1)
            out[iid] = [pts[int(round(i * step))] for i in range(lim)]
    return out


# ---------------------------------------------------------------------------
# Инженерные паспорта приборов (`instrument_passports`)
# ---------------------------------------------------------------------------
def _row_to_passport(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    d["hazardous_zone"] = bool(d.get("hazardous_zone"))
    d["mandatory_regulation"] = bool(d.get("mandatory_regulation"))
    return d


async def list_passports() -> dict[str, dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM instrument_passports ORDER BY code ASC")
        rows = await cur.fetchall()
    return {str(r["instrument_id"]): _row_to_passport(r) for r in rows}


async def get_passport(instrument_id: str) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM instrument_passports WHERE instrument_id = ?", (instrument_id,))
        row = await cur.fetchone()
    return _row_to_passport(row) if row else None


async def upsert_passport(passport: dict[str, Any]) -> dict[str, Any]:
    now = utcnow_iso()
    iid = str(passport["instrument_id"])
    async with _lock:
        conn = await _get_conn()
        await conn.execute(
            """INSERT INTO instrument_passports (
                   instrument_id, camera_id, gauge_slot, code, name, group_name, gauge_type, unit,
                   criticality_class, criticality_weight, hazardous_zone, mandatory_regulation,
                   install_year, verification_due_date, custom_capex_rub, custom_downtime_risk_rub_yr,
                   notes, updated_at, equipment_id
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(instrument_id) DO UPDATE SET
                   camera_id = excluded.camera_id,
                   gauge_slot = excluded.gauge_slot,
                   code = excluded.code,
                   name = excluded.name,
                   group_name = excluded.group_name,
                   gauge_type = excluded.gauge_type,
                   unit = excluded.unit,
                   criticality_class = excluded.criticality_class,
                   criticality_weight = excluded.criticality_weight,
                   hazardous_zone = excluded.hazardous_zone,
                   mandatory_regulation = excluded.mandatory_regulation,
                   install_year = excluded.install_year,
                   verification_due_date = excluded.verification_due_date,
                   custom_capex_rub = excluded.custom_capex_rub,
                   custom_downtime_risk_rub_yr = excluded.custom_downtime_risk_rub_yr,
                   notes = excluded.notes,
                   equipment_id = excluded.equipment_id,
                   updated_at = excluded.updated_at""",
            (
                iid,
                passport.get("camera_id"),
                passport.get("gauge_slot"),
                str(passport.get("code") or iid),
                str(passport.get("name") or ""),
                str(passport.get("group_name") or ""),
                str(passport.get("gauge_type") or "pressure"),
                str(passport.get("unit") or ""),
                int(passport.get("criticality_class") or 2),
                float(passport.get("criticality_weight") or 1.15),
                1 if passport.get("hazardous_zone") else 0,
                1 if passport.get("mandatory_regulation") else 0,
                passport.get("install_year"),
                passport.get("verification_due_date"),
                passport.get("custom_capex_rub"),
                passport.get("custom_downtime_risk_rub_yr"),
                str(passport.get("notes") or ""),
                now,
                (str(passport["equipment_id"]).strip() or None) if passport.get("equipment_id") else None,
            ),
        )
        await conn.commit()
    return (await get_passport(iid)) or passport


# ---------------------------------------------------------------------------
# Снапшоты прогнозной аналитики (`predictive_snapshots`)
# ---------------------------------------------------------------------------
async def save_predictive_snapshots(items: list[dict[str, Any]], *, max_keep_per_inst: int = 120) -> int:
    rows: list[tuple[Any, ...]] = []
    for it in items:
        iid = str(it.get("instrument_id") or "")
        if not iid:
            continue
        model = it.get("model") or {}
        compact = {
            "trend_class": it.get("trend_class"),
            "forecast_at_horizon": it.get("forecast_at_horizon"),
            "uncertainty_pct": it.get("uncertainty_pct"),
            "nearest_threshold": it.get("nearest_threshold"),
            "eta_warning_ci": it.get("eta_warning_ci"),
            "eta_alert_ci": it.get("eta_alert_ci"),
            "anomalies_count": len(it.get("anomalies") or []),
        }
        rows.append((
            iid,
            it.get("camera_id"),
            it.get("gauge_slot"),
            str(it.get("computed_at") or utcnow_iso()),
            str(it.get("status") or "ok"),
            str(it.get("trend_class") or "insufficient_data"),
            _clean_float(model.get("slope_per_min")),
            _clean_float(it.get("eta_warning_min")),
            _clean_float(it.get("eta_alert_min")),
            float(_clean_float(it.get("breach_prob_alert_horizon")) or 0.0),
            float(_clean_float(it.get("anomaly_score")) or 0.0),
            float(_clean_float(it.get("forecast_confidence")) or 0.0),
            json.dumps(compact, ensure_ascii=False),
        ))
    if not rows:
        return 0
    async with _lock:
        conn = await _get_conn()
        await conn.executemany(
            """INSERT INTO predictive_snapshots (
                   instrument_id, camera_id, gauge_slot, computed_at, status, trend_class,
                   slope_per_min, eta_warning_min, eta_alert_min, breach_prob_alert,
                   anomaly_score, confidence, payload_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        # Ограничение роста таблицы: храним последние max_keep_per_inst * 64 записей
        await conn.execute(
            """DELETE FROM predictive_snapshots
               WHERE id NOT IN (
                   SELECT id FROM predictive_snapshots ORDER BY id DESC LIMIT ?
               )""",
            (max(500, int(max_keep_per_inst) * 64),),
        )
        await conn.commit()
    return len(rows)


async def list_predictive_snapshots(instrument_id: str, limit: int = 30) -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """SELECT * FROM predictive_snapshots
               WHERE instrument_id = ?
               ORDER BY computed_at DESC, id DESC
               LIMIT ?""",
            (instrument_id, int(limit)),
        )
        rows = await cur.fetchall()
    out: list[dict[str, Any]] = []
    for r in reversed(rows):
        d = dict(r)
        try:
            d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
        except json.JSONDecodeError:
            d["payload"] = {}
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Сохранённые планы оптимизации модернизации (`modernization_plans`)
# ---------------------------------------------------------------------------
def _row_to_plan(row: aiosqlite.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["selected_ids"] = json.loads(d.pop("selected_ids_json", "[]") or "[]")
    except json.JSONDecodeError:
        d["selected_ids"] = []
    try:
        d["result"] = json.loads(d.pop("result_json", "{}") or "{}")
    except json.JSONDecodeError:
        d["result"] = {}
    return d


async def save_modernization_plan(
    *,
    name: str,
    created_by: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    now = utcnow_iso()
    summ = result.get("summary") or {}
    sel_ids = [str(x["instrument_id"]) for x in (result.get("selected") or [])]
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """INSERT INTO modernization_plans (
                   name, created_at, created_by, budget_rub, objective, status,
                   selected_count, total_capex_rub, total_net_annual_effect_rub,
                   total_risk_reduction, selected_ids_json, result_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                name.strip() or f"План модернизации ({now[:10]})",
                now,
                created_by,
                int(result.get("budget_rub") or 0),
                str(result.get("objective") or "weighted_utility"),
                str(result.get("status") or "optimal"),
                len(sel_ids),
                int(summ.get("total_capex_rub") or 0),
                int(summ.get("total_net_annual_effect_rub") or 0),
                float(summ.get("total_risk_reduction") or 0.0),
                json.dumps(sel_ids, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False),
            ),
        )
        pid = int(cur.lastrowid or 0)
        await conn.commit()
        cur2 = await conn.execute("SELECT * FROM modernization_plans WHERE id = ?", (pid,))
        row = await cur2.fetchone()
    return _row_to_plan(row)  # type: ignore[arg-type]


async def list_modernization_plans(limit: int = 30) -> list[dict[str, Any]]:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute(
            """SELECT id, name, created_at, created_by, budget_rub, objective, status,
                      selected_count, total_capex_rub, total_net_annual_effect_rub,
                      total_risk_reduction, selected_ids_json
               FROM modernization_plans
               ORDER BY id DESC LIMIT ?""",
            (int(limit),),
        )
        rows = await cur.fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["selected_ids"] = json.loads(d.pop("selected_ids_json", "[]") or "[]")
        except json.JSONDecodeError:
            d["selected_ids"] = []
        out.append(d)
    return out


async def get_modernization_plan(plan_id: int) -> dict[str, Any] | None:
    async with _lock:
        conn = await _get_conn()
        cur = await conn.execute("SELECT * FROM modernization_plans WHERE id = ?", (int(plan_id),))
        row = await cur.fetchone()
    return _row_to_plan(row) if row else None

