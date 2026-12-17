"""GaugeVision AI — диагностика окружения перед запуском (DEP-01).

Проверяет интерпретатор, зависимости (сверка с requirements.lock), веса моделей (SHA-256 по
models/registry.json), переменные окружения GAUGEVISION_* (тип, диапазон, опечатки в именах),
профиль безопасности (пароли, ключ шифрования, сетевые адреса, Modbus/MQTT/LLM), каталоги данных,
свободное место, сертификат HTTPS, SQLite WAL и устройство инференса.

Для каждой проблемы выводится причина и способ исправления. Сеть не используется, система не
изменяется (только чтение; проверка записи — во временный файл в каталоге данных).

Запуск:  python scripts/diagnose_env.py [--profile demo|edge|industrial] [--json out.json] [--strict]
Код выхода: 0 — ошибок нет, 1 — есть ошибки (ERROR), 2 — только предупреждения при --strict.
"""
from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import hmac
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PY = ROOT / "app" / "config.py"

KNOWN_DEFAULT_PASSWORDS = {"GaugeAdmin!2026", "GaugeEng!2026", "GaugeOp!2026"}
FALSY = {"0", "false", "no", "off"}
TRUTHY = {"1", "true", "yes", "on"}
PROFILES = {
    # профиль: требования, которые для него являются ошибкой (а не предупреждением)
    "demo": set(),
    "edge": {"auth", "secret_key", "passwords"},
    "industrial": {"auth", "secret_key", "passwords", "bind_host", "exclusive_cidrs", "decode_limit"},
}


class Report:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def add(self, level: str, check: str, message: str, fix: str = "") -> None:
        self.items.append({"level": level, "check": check, "message": message, "fix": fix})

    def ok(self, check: str, message: str) -> None:
        self.add("OK", check, message)

    def counts(self) -> dict[str, int]:
        out = {"OK": 0, "WARN": 0, "ERROR": 0}
        for it in self.items:
            out[it["level"]] += 1
        return out


def _env_schema() -> dict[str, str]:
    """Имя переменной -> тип (int/float/bool/str) из исходника app/config.py и модулей app/."""
    schema: dict[str, str] = {}
    var_pat = r"(?:GAUGEVISION|VISION)_[A-Z0-9_]+"
    pats = [
        (re.compile(rf'_env_int\("({var_pat})"'), "int"),
        (re.compile(rf'_env_float\("({var_pat})"'), "float"),
        (re.compile(rf'_env_bool\("({var_pat})"'), "bool"),
        (re.compile(rf'int\(os\.environ\.get\("({var_pat})"'), "int"),
        (re.compile(rf'float\(os\.environ\.get\("({var_pat})"'), "float"),
        (re.compile(rf'(?:os\.environ\.get|os\.getenv|_env_on|_env_flag)\("({var_pat})"'), "str"),
        (re.compile(rf'os\.environ\["({var_pat})"\]'), "str"),
    ]
    for py in list((ROOT / "app").rglob("*.py")) + [ROOT / "run.py"]:
        try:
            src = py.read_text(encoding="utf-8")
        except OSError:
            continue
        for rx, typ in pats:
            for name in rx.findall(src):
                if schema.get(name, "str") == "str":
                    schema[name] = typ
    return schema


_INT_RANGES: dict[str, tuple[int, int]] = {
    "GAUGEVISION_PORT": (1, 65535),
    "GAUGEVISION_MODBUS_PORT": (1, 65535),
    "GAUGEVISION_MQTT_PORT": (1, 65535),
    "VISION_EXECUTOR_WORKERS": (1, 32),
    "VISION_OPENCV_THREADS": (0, 64),
    "VISION_TORCH_INTRA_THREADS": (0, 64),
    "VISION_TORCH_INTER_THREADS": (0, 64),
}


def _builtin_model_pins() -> dict[str, str]:
    reg_py = ROOT / "app" / "vision_engine" / "registry.py"
    try:
        tree = ast.parse(reg_py.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "BUILTIN_SHA256_PINS":
            if node.value is not None:
                val = ast.literal_eval(node.value)
                if isinstance(val, dict):
                    return {str(k): str(v).lower() for k, v in val.items()}
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "BUILTIN_SHA256_PINS":
                    val = ast.literal_eval(node.value)
                    if isinstance(val, dict):
                        return {str(k): str(v).lower() for k, v in val.items()}
    return {}


def check_python(r: Report) -> None:
    v = sys.version_info
    if (v.major, v.minor) != (3, 12):
        r.add("WARN", "python", f"Python {platform.python_version()}; испытания и requirements.lock — для 3.12",
              "Создайте окружение: py -3.12 -m venv .venv")
    else:
        r.ok("python", f"Python {platform.python_version()} ({sys.executable})")
    if sys.prefix == sys.base_prefix:
        r.add("WARN", "venv", "Интерпретатор не из виртуального окружения",
              "Используйте отдельное окружение (.venv), чтобы не смешивать пакеты системы и сервиса")


def check_packages(r: Report) -> None:
    lock = ROOT / "requirements.lock"
    if not lock.is_file():
        r.add("ERROR", "requirements.lock", "Файл requirements.lock не найден", "Восстановите файл из поставки")
        return
    mismatched, missing = [], []
    for line in lock.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or "==" not in line:
            continue
        name, ver = line.split("==", 1)
        try:
            inst = metadata.version(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
            continue
        if inst.split("+")[0] != ver.split("+")[0]:
            mismatched.append(f"{name} {inst} (lock {ver})")
    if missing:
        crit = [m for m in missing if m.lower() in {"fastapi", "uvicorn", "aiosqlite", "opencv-python-headless",
                                                     "numpy", "cryptography", "starlette", "pydantic"}]
        r.add("ERROR" if crit else "WARN", "packages", f"Не установлены: {', '.join(missing)}",
              "pip install --no-index --find-links=wheels -r requirements.lock (scripts/install_offline.ps1)")
    if mismatched:
        r.add("WARN", "packages", f"Версии отличаются от requirements.lock: {'; '.join(mismatched[:12])}",
              "Переустановите из wheelhouse поставки, чтобы версия совпадала с испытанной")
    if not missing and not mismatched:
        r.ok("packages", "Все пакеты requirements.lock установлены в закреплённых версиях")


_PRIVILEGED_WIN_PRINCIPALS = {
    "nt authority\\system",
    "nt authority\\система",
    "builtin\\administrators",
    "builtin\\администраторы",
    "nt service\\trustedinstaller",
    "creator owner",
    "создатель-владелец",
}
_BROAD_OR_SERVICE_WIN_PRINCIPALS = (
    "builtin\\users",
    "builtin\\пользователи",
    "nt authority\\authenticated users",
    "nt authority\\прошедшие проверку",
    "everyone",
    "все",
    "nt service\\",
)
_WIN_WRITE_PERM_TOKENS = {"F", "M", "W", "WD", "AD", "WA", "WEA", "DC"}


def _parse_icacls_writable_principals(output: str, target_path: Path | None = None) -> list[tuple[str, list[str]]]:
    """Извлекает субъектов без прав администратора, которым разрешена запись в каталог."""
    offenders: list[tuple[str, list[str]]] = []
    target_strs = []
    if target_path is not None:
        target_strs = [str(target_path), target_path.name]
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        low_line = line.lower()
        if low_line.startswith(("successfully processed", "успешно обработано")):
            continue
        for tstr in target_strs:
            if tstr and low_line.startswith(tstr.lower() + " "):
                line = line[len(tstr):].strip()
                break
        else:
            if not raw_line[:1].isspace() and target_path is not None:
                marker = f"{target_path.name} "
                pos = line.lower().find(marker.lower())
                if pos != -1:
                    line = line[pos + len(marker):].strip()
        idx = line.rfind(":")
        if idx <= 0:
            continue
        prefix, rest = line[:idx], line[idx + 1:]
        if not rest.startswith("("):
            continue
        principal = prefix.strip()
        tokens = [t.strip().upper() for grp in re.findall(r"\(([^)]+)\)", rest) for t in grp.split(",")]
        if "DENY" in tokens:
            continue
        write_perms = [t for t in tokens if t in _WIN_WRITE_PERM_TOKENS]
        if not write_perms:
            continue
        if principal.lower() in _PRIVILEGED_WIN_PRINCIPALS:
            continue
        offenders.append((principal, write_perms))
    return offenders


def check_models_acl(r: Report, models_dir: Path, profile: str = "edge", *, strict: bool = False) -> None:
    """Проверяет, что каталог models/ доступен только для чтения непривилегированным/сервисным учётным записям."""
    demo = os.environ.get("GAUGEVISION_DEMO", "").strip().lower() in TRUTHY
    strict_integrity = os.environ.get("GAUGEVISION_STRICT_MODEL_INTEGRITY", "").strip().lower() not in ({"", *FALSY})
    enforce_error = (not demo) and (profile == "industrial" or strict_integrity)
    if not models_dir.exists():
        r.add("WARN", "models_acl", f"Каталог моделей не найден: {models_dir}")
        return
    if os.name != "nt":
        mode = stat.S_IMODE(models_dir.stat().st_mode)
        if mode & 0o022:
            r.add("ERROR" if enforce_error else "WARN", "models_acl",
                  f"Каталог {models_dir} открыт на запись группе/всем (mode={oct(mode)})",
                  f"Ограничьте права: chmod -R a-w,u+rwX,go+rX {models_dir}")
        else:
            r.ok("models_acl", f"Права на {models_dir} не допускают запись непривилегированными ({oct(mode)})")
        return

    targets = [models_dir]
    manifest = models_dir / "registry.json"
    if manifest.is_file():
        targets.append(manifest)
    risky_entries: list[str] = []
    had_broad = False
    for tgt in targets:
        try:
            proc = subprocess.run(["icacls", str(tgt)], capture_output=True, check=False, timeout=10)
        except OSError as exc:
            r.add("WARN", "models_acl", f"Не удалось проверить ACL {tgt}: {exc}",
                  "Проверьте права вручную командой icacls models")
            return
        text = proc.stdout.decode("oem", errors="replace")
        if proc.returncode != 0:
            err_txt = proc.stderr.decode("oem", errors="replace").strip() or text.strip()
            r.add("WARN", "models_acl", f"icacls для {tgt} завершился с кодом {proc.returncode}: {err_txt}",
                  "Проверьте права вручную командой icacls models")
            return
        for principal, perms in _parse_icacls_writable_principals(text, target_path=tgt):
            plow = principal.lower()
            if any(plow == p or plow.startswith(p) for p in _BROAD_OR_SERVICE_WIN_PRINCIPALS):
                had_broad = True
            risky_entries.append(f"{tgt.name}:{principal}({','.join(perms)})")
    if risky_entries:
        lvl = "ERROR" if (enforce_error and had_broad) else "WARN"
        r.add(
            lvl,
            "models_acl",
            f"Каталог моделей {models_dir} доступен на запись: {'; '.join(risky_entries[:6])}",
            "Ограничьте ACL на models/ только чтением для пользователей и службы: "
            "icacls models /inheritance:r /grant:r \"NT AUTHORITY\\SYSTEM:(OI)(CI)F\" "
            "\"BUILTIN\\Administrators:(OI)(CI)F\" \"BUILTIN\\Users:(OI)(CI)RX\"",
        )
    else:
        r.ok("models_acl", f"Windows ACL на {models_dir} разрешает запись только администраторам/SYSTEM")


def check_models(r: Report, profile: str = "edge", *, strict: bool = False) -> None:
    models_dir = ROOT / "models"
    reg = models_dir / "registry.json"
    demo = os.environ.get("GAUGEVISION_DEMO", "").strip().lower() in TRUTHY
    strict_integrity = os.environ.get("GAUGEVISION_STRICT_MODEL_INTEGRITY", "").strip().lower() not in ({"", *FALSY})
    require_pin = (not demo) and (strict_integrity or profile == "industrial" or strict)
    if not reg.is_file():
        r.add("ERROR" if require_pin else "WARN", "models",
              "models/registry.json не найден — целостность весов не проверяется",
              "Восстановите реестр моделей из поставки")
        check_models_acl(r, models_dir, profile=profile, strict=strict)
        return

    blob = reg.read_bytes()
    actual_reg_sha = hashlib.sha256(blob).hexdigest()
    reg_pin = os.environ.get("GAUGEVISION_MODEL_REGISTRY_SHA256", "").strip().lower()
    pin_valid = False
    if reg_pin:
        if not re.fullmatch(r"[0-9a-f]{64}", reg_pin):
            r.add("ERROR", "models_registry",
                  "GAUGEVISION_MODEL_REGISTRY_SHA256 имеет неверный формат (ожидается 64 hex-символа)",
                  f"Задайте GAUGEVISION_MODEL_REGISTRY_SHA256={actual_reg_sha}")
        elif not hmac.compare_digest(actual_reg_sha, reg_pin):
            r.add("ERROR", "models_registry",
                  f"SHA-256 models/registry.json ({actual_reg_sha[:12]}…) не совпадает с GAUGEVISION_MODEL_REGISTRY_SHA256",
                  "Манифест моделей изменён: восстановите models/registry.json из поставки или обновите закрепление")
        else:
            pin_valid = True
            r.ok("models_registry", "SHA-256 models/registry.json совпадает с GAUGEVISION_MODEL_REGISTRY_SHA256")
    elif require_pin:
        r.add("ERROR", "models_registry",
              f"GAUGEVISION_MODEL_REGISTRY_SHA256 не задан при GAUGEVISION_DEMO=0 (эталон: {actual_reg_sha})",
              f"Задайте GAUGEVISION_MODEL_REGISTRY_SHA256={actual_reg_sha} и GAUGEVISION_STRICT_MODEL_INTEGRITY=1")
    elif not demo:
        r.add("WARN", "models_registry",
              "GAUGEVISION_MODEL_REGISTRY_SHA256 не задан — новые model_id в registry.json не защищены подписью",
              f"Задайте GAUGEVISION_MODEL_REGISTRY_SHA256={actual_reg_sha}")

    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        r.add("ERROR", "models_registry", f"Повреждён JSON в models/registry.json: {exc}",
              "Восстановите models/registry.json из поставки")
        check_models_acl(r, models_dir, profile=profile, strict=strict)
        return

    builtin_pins = _builtin_model_pins()
    for m in data.get("models", []):
        mid = str(m.get("model_id", ""))
        rec_sha = str(m.get("sha256", "")).lower()
        if mid in builtin_pins and rec_sha != builtin_pins[mid]:
            r.add("ERROR", "models", f"{mid}: SHA-256 в registry.json не совпадает со встроенным якорем кода",
                  "Восстановите models/registry.json из поставки")
        elif mid not in builtin_pins and not demo and not pin_valid:
            r.add("ERROR" if require_pin else "WARN", "models",
                  f"{mid}: незакреплённый model_id в registry.json без валидного GAUGEVISION_MODEL_REGISTRY_SHA256",
                  f"Закрепите манифест через GAUGEVISION_MODEL_REGISTRY_SHA256={actual_reg_sha}")
        p = models_dir / str(m.get("filename", ""))
        if not p.resolve().is_relative_to(models_dir.resolve()):
            r.add("ERROR", "models", f"{mid}: путь вне каталога models/", "Исправьте registry.json")
            continue
        if not p.is_file():
            r.add("WARN", "models", f"{mid}: нет файла {p.name}",
                  "Без весов используется резервный конвейер OpenCV; скопируйте веса из поставки")
            continue
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        if h != rec_sha:
            r.add("ERROR", "models", f"{mid}: SHA-256 не совпадает ({h[:12]}…)",
                  "Файл повреждён или подменён: восстановите веса из поставки; не загружайте .pt из недоверенных источников")
        else:
            r.ok("models", f"{mid}: SHA-256 совпадает")
    custom = os.environ.get("GAUGEVISION_YOLO")
    if custom and Path(custom).resolve() != (models_dir / "gauge_yolov8.pt").resolve():
        pin = os.environ.get("GAUGEVISION_YOLO_SHA256", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", pin):
            r.add("WARN", "models", f"GAUGEVISION_YOLO={custom}: веса вне реестра без GAUGEVISION_YOLO_SHA256 — "
                  "YOLO будет отключён, работает OpenCV",
                  "Закрепите SHA-256 от поставщика (только .pt) или используйте веса из models/")
    check_models_acl(r, models_dir, profile=profile, strict=strict)


def check_env(r: Report, schema: dict[str, str]) -> None:
    for name, raw in sorted(os.environ.items()):
        if not name.startswith(("GAUGEVISION_", "VISION_")):
            continue
        typ = schema.get(name)
        if typ is None:
            prefix = "VISION_" if name.startswith("VISION_") else "GAUGEVISION_"
            same_pref = sorted(k for k in schema if k.startswith(prefix))
            close = difflib.get_close_matches(name, same_pref, n=1, cutoff=0.72)
            if not close:
                close = difflib.get_close_matches(name, sorted(schema), n=1, cutoff=0.72)
            r.add("WARN", "env", f"{name} не используется кодом" + (f" (возможно, {close[0]})" if close else ""),
                  "Проверьте имя переменной: опечатка означает, что действует значение по умолчанию")
            continue
        val = raw.strip()
        try:
            if typ == "int":
                if not re.fullmatch(r"[+-]?[0-9]+", raw):
                    raise ValueError
                iv = int(raw)
                if name in _INT_RANGES:
                    lo, hi = _INT_RANGES[name]
                    if not lo <= iv <= hi:
                        r.add("ERROR", "env", f"{name}={iv}: вне диапазона {lo}–{hi}",
                              f"Задайте целое число от {lo} до {hi}")
            elif typ == "float":
                float(val)
            elif typ == "bool" and val.lower() not in FALSY | TRUTHY:
                raise ValueError
        except ValueError:
            r.add("ERROR", "env", f"{name}={raw!r}: ожидается {typ}",
                  "Исправьте значение; для int/bool сервис молча подставит значение по умолчанию, "
                  "для части float — не запустится")
        if name == "GAUGEVISION_MODEL_REGISTRY_SHA256" and val and not re.fullmatch(r"[0-9a-fA-F]{64}", val):
            r.add("ERROR", "env", f"{name}={raw!r}: ожидается SHA-256 (64 hex-символа)",
                  "Укажите корректный 64-символьный SHA-256 файла models/registry.json")


def _similar(a: str, b: str) -> bool:
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.72


def check_security(r: Report, profile: str) -> None:
    strict = PROFILES[profile]
    demo = os.environ.get("GAUGEVISION_DEMO", "").strip().lower() in TRUTHY
    auth_raw = os.environ.get("GAUGEVISION_AUTH_REQUIRED")
    if auth_raw is not None and auth_raw.strip().lower() in FALSY:
        r.add("ERROR" if "auth" in strict else "WARN", "auth", "Аутентификация отключена (GAUGEVISION_AUTH_REQUIRED=0)",
              "Удалите переменную или задайте 1: вход обязателен вне стенда")
    elif auth_raw is not None and auth_raw.strip().lower() not in TRUTHY:
        r.add("WARN", "auth", f"GAUGEVISION_AUTH_REQUIRED={auth_raw!r} не распознано — вход включён",
              "Задайте 1 (или 0 только на стенде)")
    else:
        r.ok("auth", "Аутентификация включена")
    if not os.environ.get("GAUGEVISION_SECRET_KEY"):
        r.add("ERROR" if "secret_key" in strict else "WARN", "secret_key",
              "GAUGEVISION_SECRET_KEY не задан: ключ шифрования учётных данных RTSP хранится файлом рядом с БД",
              "Задайте длинный случайный ключ в защищённом окружении службы (не в репозитории)")
    weak = [n for n in ("GAUGEVISION_ADMIN_PASS", "GAUGEVISION_ENGINEER_PASS", "GAUGEVISION_OPERATOR_PASS")
            if os.environ.get(n) in KNOWN_DEFAULT_PASSWORDS]
    if weak and not demo:
        r.add("ERROR" if "passwords" in strict else "WARN", "passwords",
              f"Стендовые пароли в {', '.join(weak)}: вне деморежима они отклоняются и заменяются случайными",
              "Задайте собственные пароли или удалите переменные (пароли первичного запуска — в initial_credentials.txt)")
    host = os.environ.get("GAUGEVISION_HOST", "0.0.0.0")
    if host in ("0.0.0.0", "::", ""):
        r.add("ERROR" if "bind_host" in strict else "WARN", "bind_host",
              "Веб-сервер слушает все интерфейсы", "Задайте GAUGEVISION_HOST — адрес технологического VLAN")
    if os.environ.get("GAUGEVISION_MODBUS_ENABLED", "").lower() in TRUTHY:
        mh = os.environ.get("GAUGEVISION_MODBUS_HOST", "127.0.0.1")
        if mh not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("GAUGEVISION_MODBUS_ALLOWED_CLIENTS"):
            r.add("ERROR", "modbus", f"Modbus на {mh} без GAUGEVISION_MODBUS_ALLOWED_CLIENTS — шлюз не запустится",
                  "Укажите IP SCADA-сервера (в docker — и адрес шлюза моста)")
    if os.environ.get("GAUGEVISION_MQTT_ENABLED", "").lower() in TRUTHY:
        mh = os.environ.get("GAUGEVISION_MQTT_HOST", "127.0.0.1")
        tls = os.environ.get("GAUGEVISION_MQTT_TLS", "").lower() in TRUTHY
        if mh not in ("127.0.0.1", "localhost", "::1") and not tls and \
                os.environ.get("GAUGEVISION_MQTT_ALLOW_PLAINTEXT", "").lower() not in TRUTHY:
            r.add("ERROR", "mqtt", f"MQTT без TLS к {mh} запрещён политикой — доставка не начнётся",
                  "GAUGEVISION_MQTT_TLS=1 и GAUGEVISION_MQTT_CA_FILE=<корневой сертификат>")
    raw_cidrs = os.environ.get("GAUGEVISION_ALLOWED_STREAM_CIDRS", "")
    valid_cidrs: list[str] = []
    bad_cidrs: list[str] = []
    for tok in raw_cidrs.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            ipaddress.ip_network(tok, strict=False)
            valid_cidrs.append(tok)
        except ValueError:
            bad_cidrs.append(tok)
    excl_raw = os.environ.get("GAUGEVISION_STREAM_CIDRS_EXCLUSIVE")
    excl_low = (excl_raw or "").strip().lower()
    excl_on = bool(excl_low) and excl_low not in FALSY
    if excl_raw is not None and excl_low and excl_low not in (FALSY | TRUTHY):
        r.add("ERROR", "stream_allowlist",
              f"GAUGEVISION_STREAM_CIDRS_EXCLUSIVE={excl_raw!r}: ожидается bool (1/0)",
              "Задайте 1 (включить исключительный список) или 0")
    if bad_cidrs:
        r.add("ERROR", "stream_allowlist",
              f"Некорректный синтаксис CIDR в GAUGEVISION_ALLOWED_STREAM_CIDRS: {', '.join(bad_cidrs)}",
              "Исправьте подсети в формате CIDR (например 192.168.10.0/24,10.20.0.0/16)")
    elif excl_on and not valid_cidrs:
        r.add("ERROR", "stream_allowlist",
              "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE=1 при пустом GAUGEVISION_ALLOWED_STREAM_CIDRS блокирует все сетевые потоки (fail-closed)",
              "Укажите допустимые подсети камер в GAUGEVISION_ALLOWED_STREAM_CIDRS")
    elif not (excl_on and valid_cidrs):
        r.add("ERROR" if "exclusive_cidrs" in strict else "WARN", "stream_allowlist",
              "Источники камер разрешены во всех частных сетях (RFC 1918)",
              "Задайте сети камер объекта: GAUGEVISION_ALLOWED_STREAM_CIDRS=… и GAUGEVISION_STREAM_CIDRS_EXCLUSIVE=1")
    else:
        r.ok("stream_allowlist", f"Исключительный allowlist камер: {', '.join(valid_cidrs)}")
    if not os.environ.get("OPENCV_IO_MAX_IMAGE_PIXELS"):
        r.add("ERROR" if "decode_limit" in strict else "WARN", "decode_limit",
              "OPENCV_IO_MAX_IMAGE_PIXELS не задан в окружении процесса",
              "Задайте OPENCV_IO_MAX_IMAGE_PIXELS=16777216 в окружении службы (второй рубеж против JPEG-бомб)")
    llm = os.environ.get("GAUGEVISION_LLM_BASE_URL")
    if llm:
        r.add("WARN", "llm", f"Подключён внешний LLM: {llm}",
              "Убедитесь, что адрес внутри контура; LLM получает только факты ТЗ и не управляет оборудованием")


def check_storage(r: Report) -> None:
    db = Path(os.environ.get("GAUGEVISION_DB", ROOT / "data" / "gaugevision.db"))
    if not db.is_absolute():
        db = ROOT / db
    d = db.parent
    try:
        d.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=d, delete=True) as fh:
            fh.write(b"x")
        r.ok("data_dir", f"Каталог данных доступен на запись: {d}")
    except OSError as exc:
        r.add("ERROR", "data_dir", f"Нет записи в {d}: {exc}", "Выдайте учётной записи службы права на каталог данных")
        return
    free_mb = shutil.disk_usage(d).free / 2**20
    need = float(os.environ.get("GAUGEVISION_SF_MIN_DISK_FREE_MB", "500") or 500)
    if free_mb < need * 4:
        r.add("WARN" if free_mb >= need else "ERROR", "disk", f"Свободно {free_mb:.0f} МБ (порог буфера {need:.0f} МБ)",
              "Освободите место: при нехватке буфер Store-and-Forward отклоняет телеметрию")
    else:
        r.ok("disk", f"Свободно {free_mb / 1024:.1f} ГБ")
    con = sqlite3.connect(":memory:")
    ver = con.execute("select sqlite_version()").fetchone()[0]
    con.close()
    with tempfile.TemporaryDirectory(dir=d) as td:
        c2 = sqlite3.connect(str(Path(td) / "wal.db"))
        mode = c2.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        c2.close()
    if mode.lower() != "wal":
        r.add("ERROR", "sqlite", f"WAL недоступен в {d} (journal_mode={mode})",
              "Разместите данные на локальном диске (не сетевой ресурс)")
    else:
        r.ok("sqlite", f"SQLite {ver}, WAL поддерживается")


def check_cert(r: Report) -> None:
    cert = ROOT / "certs" / "cert.pem"
    if not cert.is_file():
        r.add("WARN", "cert", "Сертификат HTTPS ещё не создан", "Будет создан при первом запуске (run.py)")
        return
    try:
        from cryptography import x509
        c = x509.load_pem_x509_certificate(cert.read_bytes())
        import datetime as dt
        left = (c.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)).days
        if left < 30:
            r.add("WARN" if left > 0 else "ERROR", "cert", f"Сертификат истекает через {left} дн.",
                  "Удалите certs/ для перевыпуска или установите сертификат УЦ предприятия")
        else:
            r.ok("cert", f"Сертификат действителен ещё {left} дн.")
    except Exception as exc:  # noqa: BLE001
        r.add("ERROR", "cert", f"Сертификат не читается: {exc}", "Удалите certs/ для перевыпуска")


def check_ports(r: Report) -> None:
    host = os.environ.get("GAUGEVISION_HOST", "0.0.0.0")
    for name, default in (("GAUGEVISION_PORT", 8443), ("GAUGEVISION_MODBUS_PORT", 15020)):
        try:
            port = int(os.environ.get(name, default))
        except ValueError:
            continue
        if not 1 <= port <= 65535:
            continue  # диапазон уже отмечен в check_env
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1" if host in ("0.0.0.0", "") else host, port))
            r.ok("ports", f"{name}={port} свободен")
        except OSError as exc:
            r.add("WARN", "ports", f"{name}={port} занят или недоступен: {exc}",
                  "Остановите другой экземпляр или задайте другой порт")
        finally:
            s.close()


def check_device(r: Report) -> None:
    dev = os.environ.get("GAUGEVISION_DEVICE", "auto")
    try:
        import torch  # noqa: F401
        cuda = torch.cuda.is_available()
    except Exception as exc:  # noqa: BLE001
        r.add("WARN", "device", f"PyTorch недоступен ({type(exc).__name__}) — детектор YOLO отключён, работает OpenCV",
              "Установите torch из wheelhouse поставки (CPU или +cu130)")
        return
    if dev.startswith("cuda") and not cuda:
        r.add("ERROR", "device", f"GAUGEVISION_DEVICE={dev}, но CUDA недоступна",
              "Установите сборку torch с CUDA и драйвер либо задайте GAUGEVISION_DEVICE=cpu")
    else:
        r.ok("device", f"GAUGEVISION_DEVICE={dev}, CUDA {'доступна' if cuda else 'нет'}")
    if os.environ.get("YOLO_OFFLINE", "") != "1":
        r.add("WARN", "air_gap", "YOLO_OFFLINE не равен 1 в окружении процесса",
              "Сервис задаёт его сам при загрузке весов; для сторонних утилит ultralytics задайте YOLO_OFFLINE=1")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", choices=sorted(PROFILES), default="edge")
    ap.add_argument("--json")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--skip-device", action="store_true", help="не импортировать torch (быстрее)")
    a = ap.parse_args()
    # консоль cp1251/cp866 у службы: непредставимые символы заменяются, а не роняют диагностику
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    r = Report()
    check_python(r)
    check_packages(r)
    check_models(r, a.profile, strict=a.strict)
    check_env(r, _env_schema())
    check_security(r, a.profile)
    check_storage(r)
    check_cert(r)
    check_ports(r)
    if not a.skip_device:
        check_device(r)
    counts = r.counts()
    for it in r.items:
        line = f"[{it['level']:<5}] {it['check']}: {it['message']}"
        if it["fix"] and it["level"] != "OK":
            line += f"\n         → {it['fix']}"
        print(line)
    print(f"Итог ({a.profile}): OK {counts['OK']}, WARN {counts['WARN']}, ERROR {counts['ERROR']}")
    if a.json:
        Path(a.json).write_text(json.dumps({"profile": a.profile, "counts": counts, "items": r.items},
                                           ensure_ascii=False, indent=1), encoding="utf-8")
    if counts["ERROR"]:
        return 1
    if a.strict and counts["WARN"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
