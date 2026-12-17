"""GaugeVision AI — онлайн-резервирование и восстановление SQLite БД (ENG-ER-04).

Поддерживает обе БД сервиса (основную `gaugevision.db` и буфер `store_forward.db`):
  • онлайн-копия через `sqlite3.Connection.backup` (безопасно при активном режиме WAL и записи);
  • проверка `PRAGMA integrity_check` до и после операции;
  • манифест SHA-256 (`manifest.json`) и отказ при несовпадении контрольных сумм;
  • ненулевой код возврата при любой ошибке.

Примеры:
  python scripts/backup_db.py backup --out-dir data/backups/snap-01
  python scripts/backup_db.py restore --backup-dir data/backups/snap-01
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import hmac
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, db_migrations  # noqa: E402

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = "gv.db_backup_manifest/1"


class BackupError(RuntimeError):
    """Ошибка создания или восстановления резервной копии БД."""


def _utc_compact() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _integrity_check_conn(conn: sqlite3.Connection, label: str) -> str:
    rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
    if rows != ["ok"]:
        raise BackupError(f"{label}: PRAGMA integrity_check вернула ошибку: {'; '.join(rows[:5])}")
    return "ok"


def _verify_file_integrity(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise BackupError(f"{label}: файл БД не найден: {path}")
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        ic = _integrity_check_conn(conn, label)
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        return {"integrity_check": ic, "foreign_key_violations": len(fk), "user_version": ver}
    finally:
        conn.close()


def _backup_single_db(src_path: Path, dst_path: Path, role: str) -> dict[str, Any]:
    src_path = Path(src_path)
    dst_path = Path(dst_path)
    if not src_path.is_file():
        raise BackupError(f"{role}: исходный файл БД не найден: {src_path}")
    if dst_path.exists():
        raise BackupError(f"{role}: целевой файл копии уже существует: {dst_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.name}.tmp-{os.getpid()}")
    if tmp_path.exists():
        tmp_path.unlink()

    src_conn = sqlite3.connect(str(src_path), timeout=30.0)
    try:
        src_conn.execute("PRAGMA busy_timeout = 30000")
        src_conn.execute("PRAGMA query_only = ON")
        journal_mode = str(src_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        user_version = int(src_conn.execute("PRAGMA user_version").fetchone()[0])
        src_ic = _integrity_check_conn(src_conn, f"{role} (до копирования)")

        dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    try:
        after = _verify_file_integrity(tmp_path, f"{role} (после копирования)")
        os.replace(tmp_path, dst_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    digest = _sha256_file(dst_path)
    return {
        "role": role,
        "source_path": str(src_path.resolve()),
        "backup_filename": dst_path.name,
        "size_bytes": dst_path.stat().st_size,
        "sha256": digest,
        "journal_mode_source": journal_mode,
        "user_version": user_version,
        "source_integrity_check": src_ic,
        "backup_integrity_check": after["integrity_check"],
        "foreign_key_violations": after["foreign_key_violations"],
    }


def run_backup(
    *,
    main_db: Path,
    sf_db: Path,
    out_dir: Path | None = None,
    backup_root: Path | None = None,
) -> dict[str, Any]:
    """Выполняет онлайн-резервирование обеих SQLite БД и записывает SHA-256 манифест."""
    if out_dir is not None:
        target_dir = Path(out_dir)
    else:
        root = Path(backup_root) if backup_root is not None else (Path(main_db).resolve().parent / "backups")
        target_dir = root / f"gv-backup-{_utc_compact()}"

    manifest_path = target_dir / MANIFEST_NAME
    if manifest_path.exists():
        raise BackupError(f"Каталог уже содержит манифест резервной копии: {manifest_path}")

    target_dir.mkdir(parents=True, exist_ok=True)
    main_meta = _backup_single_db(main_db, target_dir / "gaugevision.db", "main")
    sf_meta = _backup_single_db(sf_db, target_dir / "store_forward.db", "store_forward")

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "created_at_utc": _utc_iso(),
        "backup_dir": str(target_dir.resolve()),
        "databases": {
            "main": main_meta,
            "store_forward": sf_meta,
        },
    }
    tmp_manifest = manifest_path.with_name(f".{MANIFEST_NAME}.tmp-{os.getpid()}")
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)
    return {**manifest, "manifest_path": str(manifest_path.resolve())}


def _resolve_manifest_path(backup_dir: Path | None, manifest_arg: Path | None) -> Path:
    if manifest_arg is not None:
        return Path(manifest_arg)
    if backup_dir is not None:
        return Path(backup_dir) / MANIFEST_NAME
    raise BackupError("Укажите --backup-dir или --manifest для восстановления")


def run_restore(
    *,
    backup_dir: Path | None = None,
    manifest_path: Path | None = None,
    main_db: Path,
    sf_db: Path,
) -> dict[str, Any]:
    """Проверяет SHA-256 и целостность копий, затем восстанавливает обе БД."""
    mpath = _resolve_manifest_path(backup_dir, manifest_path)
    if not mpath.is_file():
        raise BackupError(f"Манифест резервной копии не найден: {mpath}")
    bdir = mpath.resolve().parent
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError(f"Не удалось прочитать манифест {mpath}: {exc}") from exc

    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise BackupError(f"Неподдерживаемая схема манифеста: {manifest.get('schema')!r}")

    dbs = manifest.get("databases")
    if not isinstance(dbs, dict) or "main" not in dbs or "store_forward" not in dbs:
        raise BackupError("Манифест не содержит обеих обязательных записей: main и store_forward")

    targets = {"main": Path(main_db), "store_forward": Path(sf_db)}
    verified: list[tuple[str, Path, Path, str]] = []

    # Этап 1: до изменения рабочих БД проверяем все файлы копий по SHA-256 и PRAGMA integrity_check
    for role in ("main", "store_forward"):
        entry = dbs[role]
        fname = str(entry.get("backup_filename") or "")
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        if not fname or not expected_sha:
            raise BackupError(f"{role}: некорректная запись в манифесте")
        bak_file = (bdir / fname).resolve()
        if not bak_file.is_relative_to(bdir) or not bak_file.is_file():
            raise BackupError(f"{role}: файл резервной копии отсутствует или вне каталога копии: {fname}")
        actual_sha = _sha256_file(bak_file)
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise BackupError(
                f"{role}: не совпадает SHA-256 копии {fname} (ожидалось {expected_sha[:12]}, получено {actual_sha[:12]})"
            )
        _verify_file_integrity(bak_file, f"{role} (копия до восстановления)")
        verified.append((role, bak_file, targets[role], actual_sha))

    # Этап 2: восстановление с единым откатным суффиксом `.before-restore-<stamp>` и проверкой после
    restored: dict[str, Any] = {}
    for role, bak_file, dst_db, expected_sha in verified:
        dst_db.parent.mkdir(parents=True, exist_ok=True)
        try:
            db_migrations.restore_backup(bak_file, dst_db)
        except Exception as exc:
            raise BackupError(f"{role}: ошибка восстановления в {dst_db}: {exc}") from exc
        after = _verify_file_integrity(dst_db, f"{role} (после восстановления)")
        restored_sha = _sha256_file(dst_db)
        if not hmac.compare_digest(restored_sha, expected_sha):
            raise BackupError(f"{role}: SHA-256 восстановленного файла не совпал с эталоном")
        restored[role] = {
            "target_path": str(dst_db.resolve()),
            "backup_file": str(bak_file),
            "sha256": restored_sha,
            **after,
        }

    return {"ok": True, "manifest_path": str(mpath.resolve()), "restored": restored}


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Онлайн-резервирование и восстановление БД GaugeVision AI")
    sub = ap.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Создать согласованную онлайн-копию gaugevision.db и store_forward.db")
    p_bak.add_argument("--main-db", type=Path, default=None, help="Путь к основной БД (по умолчанию из config)")
    p_bak.add_argument("--sf-db", type=Path, default=None, help="Путь к БД Store-and-Forward (по умолчанию из config)")
    p_bak.add_argument("--out-dir", type=Path, default=None, help="Точный каталог для сохранения копии и manifest.json")
    p_bak.add_argument("--backup-root", type=Path, default=None, help="Корневой каталог для подкаталогов gv-backup-*")
    p_bak.add_argument("--json", action="store_true", help="Вывести результат в JSON")

    p_res = sub.add_parser("restore", help="Проверить SHA-256/целостность и восстановить обе БД из копии")
    p_res.add_argument("--backup-dir", type=Path, default=None, help="Каталог резервной копии с manifest.json")
    p_res.add_argument("--manifest", type=Path, default=None, help="Путь к manifest.json")
    p_res.add_argument("--main-db", type=Path, default=None, help="Целевой путь основной БД (по умолчанию из config)")
    p_res.add_argument("--sf-db", type=Path, default=None, help="Целевой путь БД Store-and-Forward (по умолчанию из config)")
    p_res.add_argument("--json", action="store_true", help="Вывести результат в JSON")
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = _build_parser().parse_args(argv)
    main_db = args.main_db or config.get_db_path()
    sf_db = args.sf_db or config.get_sf_db_path()
    try:
        if args.command == "backup":
            res = run_backup(main_db=main_db, sf_db=sf_db, out_dir=args.out_dir, backup_root=args.backup_root)
        else:
            res = run_restore(
                backup_dir=args.backup_dir,
                manifest_path=args.manifest,
                main_db=main_db,
                sf_db=sf_db,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "backup":
        dbs = res["databases"]
        print(f"OK backup: {res['backup_dir']} "
              f"(main={dbs['main']['size_bytes']} B, sf={dbs['store_forward']['size_bytes']} B)")
    else:
        print(f"OK restore: {res['manifest_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
