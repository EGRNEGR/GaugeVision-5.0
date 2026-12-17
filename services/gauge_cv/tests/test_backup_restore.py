"""ENG-ER-04 / ER-08 / ER-06: онлайн-резервирование, восстановление под конкурентной записью, StoreAndForward(str), _env_int."""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from app import config, db
from app.store_forward import StoreAndForwardBuffer

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "backup_db.py"


async def test_store_forward_accepts_str_path(tmp_path):
    """ER-08: StoreAndForwardBuffer принимает строковый путь без AttributeError в init()."""
    sf_str = str(tmp_path / "nested" / "sf.db")
    sf = StoreAndForwardBuffer(sf_str)
    await sf.init()
    try:
        await sf.set_outage(True, "test-buffer")
        res = await sf.enqueue(channel_id="cam-1", payload_type="telemetry", severity="info", payload={"val": 1.23})
        assert res["seq_id"] == 1
        st = await sf.stats()
        assert st["wal_mode"] is True
        assert st["pending_count"] == 1
    finally:
        await sf.close()


def test_env_int_rejects_whitespace_underscores_and_non_ascii(monkeypatch):
    """ER-06: _env_int принимает только строгое целое по [+-]?[0-9]+."""
    before = len(config._env_problems)
    for bad in (" 16 ", "1_6", "16\n", "+ 1", "١٦", "1.0", "abc", ""):
        monkeypatch.setenv("VISION_EXECUTOR_WORKERS", bad)
        assert config._env_int("VISION_EXECUTOR_WORKERS", 2, lo=1, hi=32) == 2
    assert len(config._env_problems) - before == 8

    for good, exp in (("16", 16), ("+8", 8), ("1", 1), ("32", 32)):
        monkeypatch.setenv("VISION_EXECUTOR_WORKERS", good)
        assert config._env_int("VISION_EXECUTOR_WORKERS", 2, lo=1, hi=32) == exp


async def test_backup_and_restore_both_wal_dbs_under_concurrent_writes(tmp_path, monkeypatch):
    """ENG-ER-04: backup_db.py делает согласованную онлайн-копию обеих БД в WAL при конкурентной записи и корректно откатывает."""
    main_db = tmp_path / "gaugevision.db"
    sf_db = tmp_path / "store_forward.db"
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setenv("GAUGEVISION_DB", str(main_db))
    monkeypatch.setenv("GAUGEVISION_SF_DB", str(sf_db))
    monkeypatch.setattr(config, "DB_PATH", main_db)
    monkeypatch.setattr(config, "SF_DB_PATH", sf_db)

    sf = StoreAndForwardBuffer(str(sf_db))
    try:
        await db.init_db()
        await db.create_camera(
            name="Бойлер К-1", type="rtsp", gauge_type="pressure", unit="МПа",
            source_url="rtsp://10.20.0.10:554/stream",
        )
        await sf.init()
        for i in range(5):
            await sf.enqueue(channel_id="cam-1", payload_type="telemetry", severity="info", payload={"step": i})
    finally:
        # Закрываем aiosqlite-подключения перед запуском многопоточного sync-писателя (для чистоты WAL)
        await sf.close()
        await db.close_db()

    # Фоновый поток непрерывно пишет в обе БД в режиме WAL, пока работает backup_db.py
    stop_ev = threading.Event()
    writer_errors: list[str] = []
    written = {"main": 0, "sf": 0}

    def writer_loop():
        c_main = sqlite3.connect(str(main_db), timeout=30.0, check_same_thread=False)
        c_sf = sqlite3.connect(str(sf_db), timeout=30.0, check_same_thread=False)
        try:
            c_main.execute("PRAGMA journal_mode=WAL")
            c_main.execute("PRAGMA synchronous=NORMAL")
            c_sf.execute("PRAGMA journal_mode=WAL")
            c_sf.execute("PRAGMA synchronous=NORMAL")
            idx = 0
            while not stop_ev.is_set():
                idx += 1
                c_main.execute(
                    "INSERT INTO events (ts, kind, cam_id, cam_name, level, value, unit, text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("2026-12-02T00:00:00Z", "reading", "cam-1", "Бойлер К-1", "normal", float(idx), "МПа", f"w{idx}"),
                )
                c_main.commit()
                written["main"] += 1
                c_sf.execute(
                    "INSERT INTO sf_queue (event_uuid, edge_node, created_at, channel_id, payload_type, severity, payload_json, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')",
                    (f"ev-{idx}", "edge-test", "2026-12-02T00:00:00Z", "cam-1", "telemetry", "info", json.dumps({"idx": idx})),
                )
                c_sf.commit()
                written["sf"] += 1
                time.sleep(0.01)
        except Exception as exc:  # pragma: no cover
            writer_errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            c_main.close()
            c_sf.close()

    t = threading.Thread(target=writer_loop, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 10.0
        while (written["main"] < 3 or written["sf"] < 3) and not writer_errors and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not writer_errors, writer_errors
        assert written["main"] >= 3 and written["sf"] >= 3, written
        bak_dir = tmp_path / "snap-01"
        proc_bak = subprocess.run(
            [
                sys.executable, str(BACKUP_SCRIPT), "backup",
                "--main-db", str(main_db), "--sf-db", str(sf_db), "--out-dir", str(bak_dir), "--json",
            ],
            cwd=ROOT, capture_output=True, text=True,
        )
        assert proc_bak.returncode == 0, (proc_bak.stdout, proc_bak.stderr)
        bak_res = json.loads(proc_bak.stdout)
    finally:
        stop_ev.set()
        t.join(timeout=5.0)

    assert not writer_errors, writer_errors
    manifest = json.loads((bak_dir / "manifest.json").read_text(encoding="utf-8"))
    for role, fname in (("main", "gaugevision.db"), ("store_forward", "store_forward.db")):
        entry = manifest["databases"][role]
        assert entry["source_integrity_check"] == "ok"
        assert entry["backup_integrity_check"] == "ok"
        assert entry["journal_mode_source"] == "wal"
        assert entry["sha256"] == hashlib.sha256((bak_dir / fname).read_bytes()).hexdigest()

    # Повторный backup в тот же --out-dir обязан завершаться с ошибкой (не затирает)
    dup = subprocess.run(
        [sys.executable, str(BACKUP_SCRIPT), "backup",
         "--main-db", str(main_db), "--sf-db", str(sf_db), "--out-dir", str(bak_dir)],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert dup.returncode != 0

    # Запоминаем точное число строк внутри снапшота
    with contextlib.closing(sqlite3.connect(bak_dir / "gaugevision.db")) as c:
        snap_events = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    with contextlib.closing(sqlite3.connect(bak_dir / "store_forward.db")) as c:
        snap_sf = c.execute("SELECT COUNT(*) FROM sf_queue").fetchone()[0]

    # После копии вносим изменения в рабочие БД (которые должны откатиться при restore)
    with contextlib.closing(sqlite3.connect(main_db)) as c:
        c.execute("DELETE FROM cameras")
        c.execute("DELETE FROM events")
        c.commit()
    with contextlib.closing(sqlite3.connect(sf_db)) as c:
        c.execute("DELETE FROM sf_queue")
        c.commit()

    # При подмене файла копии restore обязан отказать до модификации рабочих БД
    tampered_dir = tmp_path / "snap-tampered"
    tampered_dir.mkdir()
    for p in bak_dir.iterdir():
        (tampered_dir / p.name).write_bytes(p.read_bytes())
    (tampered_dir / "store_forward.db").write_bytes(b"corrupted-not-sqlite")
    bad_res = subprocess.run(
        [sys.executable, str(BACKUP_SCRIPT), "restore",
         "--backup-dir", str(tampered_dir), "--main-db", str(main_db), "--sf-db", str(sf_db)],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert bad_res.returncode != 0

    # Штатное восстановление из валидной копии
    proc_res = subprocess.run(
        [
            sys.executable, str(BACKUP_SCRIPT), "restore",
            "--backup-dir", str(bak_dir), "--main-db", str(main_db), "--sf-db", str(sf_db), "--json",
        ],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc_res.returncode == 0, (proc_res.stdout, proc_res.stderr)
    res_json = json.loads(proc_res.stdout)
    assert res_json["ok"] is True
    assert res_json["restored"]["main"]["integrity_check"] == "ok"
    assert res_json["restored"]["store_forward"]["integrity_check"] == "ok"

    with contextlib.closing(sqlite3.connect(main_db)) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT COUNT(*) FROM cameras").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == snap_events
    with contextlib.closing(sqlite3.connect(sf_db)) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT COUNT(*) FROM sf_queue").fetchone()[0] == snap_sf
    assert bak_res["databases"]["main"]["size_bytes"] > 0


def test_backup_missing_db_exits_nonzero(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(BACKUP_SCRIPT), "backup",
         "--main-db", str(tmp_path / "missing1.db"), "--sf-db", str(tmp_path / "missing2.db"),
         "--out-dir", str(tmp_path / "out")],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode != 0
