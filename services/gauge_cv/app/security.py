"""
GaugeVision AI — модуль безопасности: маскирование и шифрование учётных данных URL,
защита от Path Traversal и SSRF, санитизация невалидных чисел (DEF-07, DEF-09).
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import math
import os
import re
import secrets
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from . import config

_ENC_PREFIX = "enc:v1:"
_ALLOWED_VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".mov", ".m4v", ".ts", ".webm"}
_FERNET_CACHE: dict[str, Fernet] = {}


def _get_fernet() -> Fernet:
    """Возвращает Fernet-ключ шифрования секретов (из GAUGEVISION_SECRET_KEY или локального файла)."""
    env_secret = os.environ.get("GAUGEVISION_SECRET_KEY") or config.SECRET_KEY
    if env_secret:
        cache_key = f"env:{env_secret[:16]}"
        if cache_key not in _FERNET_CACHE:
            digest = hashlib.sha256(env_secret.encode("utf-8")).digest()
            _FERNET_CACHE[cache_key] = Fernet(base64.urlsafe_b64encode(digest))
        return _FERNET_CACHE[cache_key]

    key_file = config.get_db_path().resolve().parent / ".gv_secret.key"
    cache_key = f"file:{key_file}"
    if cache_key in _FERNET_CACHE:
        return _FERNET_CACHE[cache_key]

    key_file.parent.mkdir(parents=True, exist_ok=True)
    if key_file.is_file():
        raw_key = key_file.read_bytes().strip()
    else:
        raw_key = Fernet.generate_key()
        key_file.write_bytes(raw_key)
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
    f = Fernet(raw_key)
    _FERNET_CACHE[cache_key] = f
    return f


def has_url_credentials(url: str | None) -> bool:
    if not url:
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.username or parts.password)
    except ValueError:
        return "@" in url


def mask_url_credentials(url: str | None) -> str | None:
    """Маскирует логин и пароль в RTSP/HTTP URL для API, UI и журналов."""
    if not url:
        return url
    raw = str(url).strip()
    if raw.startswith(_ENC_PREFIX):
        raw = decrypt_source_url(raw) or ""
    try:
        parts = urlsplit(raw)
        if not parts.scheme or (parts.username is None and parts.password is None):
            return raw
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_s = f":{parts.port}" if parts.port is not None else ""
        masked_netloc = f"***:***@{host}{port_s}"
        return urlunsplit((parts.scheme, masked_netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        return "***"


def encrypt_source_url(url: str | None) -> str | None:
    """Шифрует source_url перед записью в SQLite, если в URL присутствуют учётные данные."""
    if not url:
        return url
    if url.startswith(_ENC_PREFIX):
        return url
    if not has_url_credentials(url):
        return url
    token = _get_fernet().encrypt(url.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_source_url(stored: str | None) -> str | None:
    """Расшифровывает source_url из SQLite для внутреннего использования воркером захвата."""
    if not stored:
        return stored
    if not stored.startswith(_ENC_PREFIX):
        return stored
    token = stored[len(_ENC_PREFIX):].encode("ascii")
    try:
        return _get_fernet().decrypt(token).decode("utf-8")
    except InvalidToken:
        return None


def _parse_allowed_cidrs() -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], list[str]]:
    raw = os.environ.get("GAUGEVISION_ALLOWED_STREAM_CIDRS", config.ALLOWED_STREAM_CIDRS)
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    invalid: list[str] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            nets.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            invalid.append(tok)
    return nets, invalid


def _extra_allowed_cidrs() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    nets, _ = _parse_allowed_cidrs()
    return nets


# Порты промышленных протоколов и служб управления: камера на них RTSP/MJPEG не отдаёт, а «URL камеры»
# с таким портом — это слепой SSRF / сканирование ПЛК из доверенного узла (IND-SEC-001).
_DEFAULT_DENIED_STREAM_PORTS: frozenset[int] = frozenset({
    21, 22, 23, 25, 53, 102, 135, 139, 389, 445, 502, 636, 789, 1433, 1883, 1911, 1962, 2222, 2404,
    3306, 3389, 4840, 4911, 5007, 5432, 5985, 5986, 6379, 8883, 9600, 15020, 18245, 20000, 20547,
    44818, 47808,
})
_METADATA_ADDRS = frozenset({ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")})


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def denied_stream_ports() -> frozenset[int]:
    """Запрещённые порты источников; `GAUGEVISION_DENIED_STREAM_PORTS` заменяет список ("none" — пустой)."""
    raw = os.environ.get("GAUGEVISION_DENIED_STREAM_PORTS")
    if raw is None:
        return _DEFAULT_DENIED_STREAM_PORTS
    if raw.strip().lower() in ("", "none", "off", "0"):
        return frozenset()
    out: set[int] = set()
    for tok in raw.split(","):
        tok = tok.strip()
        if tok.isdigit() and 0 < int(tok) < 65536:
            out.add(int(tok))
    return frozenset(out)


def stream_cidrs_exclusive() -> bool:
    """Список `GAUGEVISION_ALLOWED_STREAM_CIDRS` — исключительный (allowlist объекта), а не дополнение к RFC 1918."""
    raw = os.environ.get("GAUGEVISION_STREAM_CIDRS_EXCLUSIVE")
    if raw is None:
        return False
    low = raw.strip().lower()
    if not low or low in ("0", "false", "no", "off"):
        return False
    return True


def _exclusive_cidr_config_error() -> str | None:
    """В исключительном режиме пустой или содержащий ошибки GAUGEVISION_ALLOWED_STREAM_CIDRS закрывает доступ."""
    if not stream_cidrs_exclusive():
        return None
    nets, invalid = _parse_allowed_cidrs()
    if invalid:
        return (
            f"Некорректный формат CIDR в GAUGEVISION_ALLOWED_STREAM_CIDRS ({', '.join(invalid)}): "
            "в исключительном режиме все сетевые потоки заблокированы (fail-closed)"
        )
    if not nets:
        return (
            "Пустой список GAUGEVISION_ALLOWED_STREAM_CIDRS при GAUGEVISION_STREAM_CIDRS_EXCLUSIVE=1: "
            "все сетевые потоки заблокированы (fail-closed)"
        )
    return None


def _ip_allowed_for_stream(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str]:
    """Проверяет допустимость целевого IP для RTSP / HTTP-MJPEG (защита от SSRF)."""
    # Всегда блокируем cloud metadata / link-local (169.254.0.0/16, fe80::/10), unspecified и multicast
    mapped = getattr(addr, "ipv4_mapped", None)
    if addr.is_link_local or addr in _METADATA_ADDRS or (mapped is not None and mapped in _METADATA_ADDRS):
        return False, f"Адрес {addr} относится к link-local/metadata и запрещён политикой безопасности (SSRF)"
    if addr.is_unspecified or addr.is_multicast:
        return False, f"Адрес {addr} (unspecified/multicast) недопустим для видеопотока"

    cfg_err = _exclusive_cidr_config_error()
    if cfg_err is not None:
        return False, cfg_err

    for net in _extra_allowed_cidrs():
        if addr in net:
            return True, "allowed_cidr"
    if stream_cidrs_exclusive():
        return False, (f"Адрес {addr} не входит в список разрешённых сетей камер объекта "
                       "(GAUGEVISION_ALLOWED_STREAM_CIDRS, исключительный режим)")

    if addr.is_loopback:
        allow_lb = os.environ.get("GAUGEVISION_ALLOW_LOOPBACK_STREAMS", "").strip().lower() in ("1", "true", "yes")
        if allow_lb or config.ALLOW_LOOPBACK_STREAMS:
            return True, "loopback_allowed"
        return False, "Loopback-адреса (127.0.0.0/8, ::1) запрещены для сетевых потоков (установите GAUGEVISION_ALLOW_LOOPBACK_STREAMS=1 для локального стенда)"

    # Разрешаем частные промышленные сети (RFC 1918 / ULA)
    if addr.is_private:
        return True, "private_industrial_lan"

    allow_ext = os.environ.get("GAUGEVISION_ALLOW_EXTERNAL_STREAMS", "").strip().lower() in ("1", "true", "yes")
    if allow_ext or config.ALLOW_EXTERNAL_STREAMS:
        return True, "external_allowed"
    return False, f"Внешний публичный адрес {addr} заблокирован в автономном промышленном контуре (air-gapped)"


def validate_network_stream_url(cam_type: str, url: str) -> str:
    """Строгая валидация RTSP/HTTP-MJPEG URL с защитой от SSRF."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"Некорректный формат URL: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if cam_type == "rtsp" and scheme not in ("rtsp", "rtsps"):
        raise ValueError("RTSP-адрес должен начинаться с rtsp:// или rtsps://")
    if cam_type == "http_mjpeg" and scheme not in ("http", "https"):
        raise ValueError("HTTP/MJPEG-адрес должен начинаться с http:// или https://")

    host = (parts.hostname or "").strip()
    if not host:
        raise ValueError("В адресе потока не указан хост")

    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Некорректный номер порта в адресе потока") from exc
    if port is not None and port in denied_stream_ports():
        raise ValueError(
            f"Порт {port} относится к промышленному протоколу или службе управления и запрещён для "
            "видеопотока (SSRF); при реальной камере на этом порту задайте GAUGEVISION_DENIED_STREAM_PORTS"
        )

    cfg_err = _exclusive_cidr_config_error()
    if cfg_err is not None:
        raise ValueError(cfg_err)

    # Проверка IP-литерала или DNS-разрешения (без блокировки в air-gapped при .local)
    ip_objs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        ip_objs.append(ipaddress.ip_address(host))
    except ValueError:
        low_host = host.lower()
        if low_host in ("localhost", "metadata.google.internal", "metadata"):
            ip_objs.append(ipaddress.ip_address("127.0.0.1" if low_host == "localhost" else "169.254.169.254"))
        else:
            try:
                infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                for info in infos:
                    ip_str = info[4][0].split("%")[0]
                    try:
                        ip_objs.append(ipaddress.ip_address(ip_str))
                    except ValueError:
                        pass
            except OSError:
                # В изолированном контуре DNS может быть недоступен — разрешаем только локальные суффиксы
                if not low_host.endswith((".local", ".lan", ".internal", ".corp")):
                    raise ValueError(f"Хост «{host}» не разрешается в локальном контуре")
                if stream_cidrs_exclusive():
                    raise ValueError(f"Хост «{host}» не разрешается: проверить его по списку сетей камер "
                                     "объекта невозможно (исключительный режим)")

    if not ip_objs and stream_cidrs_exclusive():
        raise ValueError(f"Хост «{host}» не разрешился ни в один IP-адрес (исключительный режим)")

    for ip_obj in ip_objs:
        ok, reason = _ip_allowed_for_stream(ip_obj)
        if not ok:
            raise ValueError(reason)

    return url


_DEVICE_INDEX_RE = re.compile(r"^\d{1,3}$")
_DEVICE_V4L_RE = re.compile(r"^/dev/video\d+$")


def validate_device_source(raw: str | None) -> str:
    """Допускает для cam_type='device' только числовой индекс (0..999) или /dev/videoN (защита от SSRF/Path Traversal)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return "0"
    if "\x00" in cleaned:
        raise ValueError("Источник устройства содержит недопустимый NUL-байт")
    if _DEVICE_INDEX_RE.fullmatch(cleaned) or _DEVICE_V4L_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(
        "Для локального устройства (device) допускается только числовой индекс (например, 0) или /dev/videoN"
    )


def validate_video_file_path(raw_path: str, allowed_root: Path | None = None) -> str:
    """
    Строгая валидация пути видеофайла (DEF-07):
      • запрещает '..', нулевые байты и произвольные абсолютные пути вне data/videos/;
      • проверяет канонический путь через Path.resolve().is_relative_to(allowed_root);
      • ограничивает допустимые расширения видеофайлов.
    Возвращает нормализованный относительный путь внутри allowed_root.
    """
    cleaned = (raw_path or "").strip()
    if not cleaned:
        raise ValueError("Не указан путь к видеофайлу")
    if "\x00" in cleaned or ".." in Path(cleaned).parts:
        raise ValueError("Путь к видеофайлу содержит недопустимые элементы ('..' или NUL)")

    root = (allowed_root or config.get_videos_dir()).resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    p = Path(cleaned)
    if p.is_absolute():
        resolved = p.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Абсолютный путь вне разрешённой директории видео ({root.name}/) запрещён")
    else:
        resolved = (root / p).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("Выход за пределы разрешённой директории видеофайлов запрещён (Path Traversal)")

    if resolved.suffix.lower() not in _ALLOWED_VIDEO_EXTS:
        raise ValueError(
            f"Недопустимое расширение файла «{resolved.suffix or 'нет'}». "
            f"Разрешены: {', '.join(sorted(_ALLOWED_VIDEO_EXTS))}"
        )

    rel = resolved.relative_to(root)
    return str(rel).replace("\\", "/")


_TOKEN_QUERY_RE = re.compile(r"((?:^|[?&])(?:token|access_token|api_key|device_token)=)[^&\s\"']+", re.IGNORECASE)


def redact_secrets_in_text(text: str) -> str:
    """Маскирует токены в строке запроса и учётные данные в URL (для журналов)."""
    text = _TOKEN_QUERY_RE.sub(r"\1***", text)
    return _URL_USERINFO_RE.sub(r"\1***:***@", text)


_URL_USERINFO_RE = re.compile(r"((?:rtsps?|https?)://)[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)


class SecretRedactingFilter(logging.Filter):
    """Фильтр журналов: токены сессии/смартфона из `?token=` и пароли из URL не попадают в логи
    (в том числе в access-лог uvicorn, который пишет полный путь запроса WebSocket)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args:
                record.args = tuple(
                    redact_secrets_in_text(a) if isinstance(a, str) else a
                    for a in (record.args if isinstance(record.args, tuple) else (record.args,))
                )
            if isinstance(record.msg, str):
                record.msg = redact_secrets_in_text(record.msg)
        except Exception:
            pass
        return True


def install_log_redaction() -> None:
    """Подключает маскирование секретов к журналам приложения и uvicorn (идемпотентно)."""
    flt = SecretRedactingFilter()
    for name in ("", "uvicorn", "uvicorn.access", "uvicorn.error", "gaugevision"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, SecretRedactingFilter) for f in lg.filters):
            lg.addFilter(flt)
        for h in lg.handlers:
            if not any(isinstance(f, SecretRedactingFilter) for f in h.filters):
                h.addFilter(flt)


def sanitize_non_finite(obj: Any) -> Any:
    """Рекурсивно заменяет NaN/Infinity и несериализуемые объекты (Exception/Path/bytes) для JSON (DEF-09)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return obj
    if isinstance(obj, dict):
        return {str(k): sanitize_non_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [sanitize_non_finite(v) for v in obj]
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    return str(obj)
