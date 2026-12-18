"""
GaugeVision 5.0 (T-09) — Менеджер блокировки Push-to-Talk (PTT) и хелперы go2rtc.

Обеспечивает:
  1. Потокобезопасную эксклюзивную блокировку Push-to-Talk на камеру с авто-освобождением по TTL.
  2. Генератор безопасных ffmpeg-команд и URL-запросов для быстрых голосовых предупреждений (TTS/пресеты).
  3. Формирование WebRTC / MSE / Browser Ingest URL для фронтенда и gateway (/api/v1/webrtc/*).
"""
from __future__ import annotations

import posixpath
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote, urlparse

DEFAULT_PTT_TTL_S: float = 30.0
_CAMERA_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ALLOWED_AUDIO_EXTS = frozenset({".wav", ".mp3", ".ogg"})

ALERT_PRESETS: dict[str, str] = {
    "no_helmet": "no_helmet.wav",
    "no_vest": "no_vest.wav",
    "zone_intrusion": "zone_intrusion.wav",
}

_CODEC_ARGS: dict[str, tuple[str, str, str]] = {
    "opus": ("libopus", "48000", "1"),
    "pcmu": ("pcm_mulaw", "8000", "1"),
    "pcma": ("pcm_alaw", "8000", "1"),
}


def validate_camera_id(camera_id: str) -> str:
    """Проверяет camera_id по контракту CONTRACTS.md (^[A-Za-z0-9_-]+$)."""
    if not isinstance(camera_id, str) or not _CAMERA_ID_RE.fullmatch(camera_id):
        raise ValueError(f"Некорректный camera_id: {camera_id!r}")
    return camera_id


@dataclass(frozen=True)
class PTTLock:
    """Активная блокировка Push-to-Talk для конкретной камеры."""

    camera_id: str
    holder_id: str
    acquired_at: float
    expires_at: float

    def remaining_s(self, now: float) -> float:
        return max(0.0, self.expires_at - now)


@dataclass(frozen=True)
class PTTAcquireResult:
    """Результат запроса на захват или продление PTT-блокировки."""

    granted: bool
    camera_id: str
    holder_id: str
    expires_at: float
    remaining_s: float
    reason: str | None = None


class PTTManager:
    """Потокобезопасный менеджер эксклюзивной блокировки Push-to-Talk с TTL."""

    def __init__(
        self,
        default_ttl_s: float = DEFAULT_PTT_TTL_S,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if default_ttl_s <= 0:
            raise ValueError("default_ttl_s должен быть > 0")
        self._default_ttl_s = float(default_ttl_s)
        self._clock = clock
        self._lock = threading.RLock()
        self._locks: dict[str, PTTLock] = {}

    def _purge_expired_locked(self, now: float) -> None:
        expired = [cid for cid, lk in self._locks.items() if lk.expires_at <= now]
        for cid in expired:
            del self._locks[cid]

    def acquire(
        self,
        camera_id: str,
        user_id: str,
        ttl_s: float | None = None,
    ) -> PTTAcquireResult:
        """Захватывает PTT на камеру. Повторный запрос того же пользователя продлевает TTL."""
        cid = validate_camera_id(camera_id)
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id не может быть пустым")
        ttl = self._default_ttl_s if ttl_s is None else float(ttl_s)
        if ttl <= 0:
            raise ValueError("ttl_s должен быть > 0")

        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            current = self._locks.get(cid)
            if current is not None and current.holder_id != user_id:
                return PTTAcquireResult(
                    granted=False,
                    camera_id=cid,
                    holder_id=current.holder_id,
                    expires_at=current.expires_at,
                    remaining_s=current.remaining_s(now),
                    reason="camera_busy",
                )
            acquired_at = current.acquired_at if current is not None else now
            new_lock = PTTLock(
                camera_id=cid,
                holder_id=user_id,
                acquired_at=acquired_at,
                expires_at=now + ttl,
            )
            self._locks[cid] = new_lock
            return PTTAcquireResult(
                granted=True,
                camera_id=cid,
                holder_id=user_id,
                expires_at=new_lock.expires_at,
                remaining_s=ttl,
                reason="renewed" if current is not None else None,
            )

    def renew(
        self,
        camera_id: str,
        user_id: str,
        ttl_s: float | None = None,
    ) -> PTTAcquireResult:
        """Продлевает активную блокировку, только если она принадлежит user_id."""
        cid = validate_camera_id(camera_id)
        ttl = self._default_ttl_s if ttl_s is None else float(ttl_s)
        if ttl <= 0:
            raise ValueError("ttl_s должен быть > 0")

        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            current = self._locks.get(cid)
            if current is None:
                return PTTAcquireResult(
                    granted=False,
                    camera_id=cid,
                    holder_id="",
                    expires_at=now,
                    remaining_s=0.0,
                    reason="not_locked",
                )
            if current.holder_id != user_id:
                return PTTAcquireResult(
                    granted=False,
                    camera_id=cid,
                    holder_id=current.holder_id,
                    expires_at=current.expires_at,
                    remaining_s=current.remaining_s(now),
                    reason="camera_busy",
                )
            updated = PTTLock(
                camera_id=cid,
                holder_id=user_id,
                acquired_at=current.acquired_at,
                expires_at=now + ttl,
            )
            self._locks[cid] = updated
            return PTTAcquireResult(
                granted=True,
                camera_id=cid,
                holder_id=user_id,
                expires_at=updated.expires_at,
                remaining_s=ttl,
                reason="renewed",
            )

    def release(self, camera_id: str, user_id: str, *, force: bool = False) -> bool:
        """Освобождает PTT-блокировку, если её держит user_id (или при force=True)."""
        cid = validate_camera_id(camera_id)
        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            current = self._locks.get(cid)
            if current is None:
                return False
            if not force and current.holder_id != user_id:
                return False
            del self._locks[cid]
            return True

    def release_by_holder(self, user_id: str) -> list[str]:
        """Освобождает все активные PTT-блокировки указанного пользователя и возвращает список camera_id."""
        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            released = [cid for cid, lk in self._locks.items() if lk.holder_id == user_id]
            for cid in released:
                del self._locks[cid]
            return released

    def status(self, camera_id: str) -> PTTLock | None:
        """Возвращает текущую активную блокировку камеры или None."""
        cid = validate_camera_id(camera_id)
        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            return self._locks.get(cid)

    def active_locks(self) -> dict[str, PTTLock]:
        """Возвращает снимок всех активных блокировок."""
        with self._lock:
            now = float(self._clock())
            self._purge_expired_locked(now)
            return dict(self._locks)


def _validate_safe_arg(value: str, name: str, *, allow_leading_dash: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} не может быть пустым")
    if any(ord(c) < 32 or c in {"#", "\0"} for c in value):
        raise ValueError(f"Небезопасное значение {name}: {value!r}")
    cleaned = value.strip()
    if not allow_leading_dash and cleaned.startswith("-"):
        raise ValueError(f"{name} не может начинаться с '-': {value!r}")
    return cleaned


def _resolve_audio_path(audio_source: str, alerts_dir: str = "/config/alerts") -> str:
    if not isinstance(audio_source, str) or not audio_source.strip():
        raise ValueError("audio_source не может быть пустым")
    if any(ord(c) < 32 or c in {"#", "\\", "\0"} for c in audio_source):
        raise ValueError(f"Небезопасный путь к аудиофайлу: {audio_source!r}")
    if not isinstance(alerts_dir, str) or not alerts_dir.strip():
        raise ValueError("alerts_dir не может быть пустым")
    if any(ord(c) < 32 or c in {"#", "\\", "\0"} for c in alerts_dir):
        raise ValueError(f"Небезопасный путь alerts_dir: {alerts_dir!r}")

    key = audio_source.strip()
    base_norm = PurePosixPath(posixpath.normpath(alerts_dir.strip()))
    if key in ALERT_PRESETS:
        return str(base_norm / ALERT_PRESETS[key])

    candidate = PurePosixPath(key)
    if not candidate.parts or ".." in candidate.parts:
        raise ValueError(f"Небезопасный путь к аудиофайлу: {audio_source!r}")
    if any(part.startswith("-") for part in candidate.parts):
        raise ValueError(f"Небезопасный путь к аудиофайлу (ведущий '-'): {audio_source!r}")
    if candidate.suffix.lower() not in _ALLOWED_AUDIO_EXTS:
        raise ValueError(f"Неподдерживаемое расширение аудио: {candidate.suffix!r}")

    if candidate.is_absolute():
        resolved = PurePosixPath(posixpath.normpath(str(candidate)))
    else:
        resolved = PurePosixPath(posixpath.normpath(str(base_norm / candidate)))

    if not resolved.is_relative_to(base_norm) or resolved == base_norm:
        raise ValueError(f"Путь к аудиофайлу выходит за пределы alerts_dir: {audio_source!r}")
    if any(part.startswith("-") for part in resolved.parts):
        raise ValueError(f"Небезопасный путь к аудиофайлу (ведущий '-'): {audio_source!r}")
    return str(resolved)


def build_tts_ffmpeg_command(
    camera_id: str,
    audio_source: str,
    *,
    go2rtc_rtsp_base: str = "rtsp://127.0.0.1:8554",
    alerts_dir: str = "/config/alerts",
    codec: str = "opus",
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Собирает argv-команду ffmpeg для отправки голосового предупреждения в backchannel камеры."""
    cid = validate_camera_id(camera_id)
    safe_ffmpeg = _validate_safe_arg(ffmpeg_bin, "ffmpeg_bin", allow_leading_dash=False)
    safe_rtsp_base = _validate_safe_arg(go2rtc_rtsp_base, "go2rtc_rtsp_base")
    codec_key = codec.strip().lower()
    if codec_key not in _CODEC_ARGS:
        raise ValueError(f"Неподдерживаемый аудиокодек: {codec!r}")
    enc, sample_rate, channels = _CODEC_ARGS[codec_key]
    src_path = _resolve_audio_path(audio_source, alerts_dir=alerts_dir)
    target_url = f"{safe_rtsp_base.rstrip('/')}/{cid}"
    return [
        safe_ffmpeg,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-re",
        "-i",
        src_path,
        "-vn",
        "-c:a",
        enc,
        "-ar",
        sample_rate,
        "-ac",
        channels,
        "-rtsp_transport",
        "tcp",
        "-f",
        "rtsp",
        target_url,
    ]


def build_go2rtc_backchannel_post_url(
    camera_id: str,
    audio_source: str,
    *,
    go2rtc_api_base: str = "http://go2rtc:1984",
    alerts_dir: str = "/config/alerts",
) -> str:
    """Формирует URL `POST /api/streams` go2rtc для проигрывания пресета в backchannel."""
    cid = validate_camera_id(camera_id)
    safe_api_base = _validate_safe_arg(go2rtc_api_base, "go2rtc_api_base")
    src_path = _resolve_audio_path(audio_source, alerts_dir=alerts_dir)
    src_expr = f"ffmpeg:{src_path}#audio=opus#audio=pcmu"
    base = safe_api_base.rstrip("/")
    return f"{base}/api/streams?dst={quote(cid, safe='')}&src={quote(src_expr, safe='')}"


def build_stream_urls(
    camera_id: str,
    *,
    gateway_base: str = "",
    go2rtc_base: str = "http://127.0.0.1:1984",
    rtsp_port: int = 8554,
    enable_backchannel: bool = True,
) -> dict[str, str]:
    """Возвращает набор URL для WebRTC/MSE, Browser Ingest и backchannel на фронтенде."""
    cid = validate_camera_id(camera_id)
    gw = gateway_base.rstrip("/")
    rtc = go2rtc_base.rstrip("/")
    parsed = urlparse(rtc)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    netloc = parsed.netloc or "127.0.0.1:1984"
    host = parsed.hostname or "127.0.0.1"
    ws_base = f"{ws_scheme}://{netloc}"

    media = "video+audio+microphone" if enable_backchannel else "video+audio"
    return {
        "gateway_offer": f"{gw}/api/v1/webrtc/{cid}/offer",
        "gateway_streams": f"{gw}/api/v1/webrtc/streams",
        "go2rtc_webrtc": f"{rtc}/api/webrtc?src={cid}",
        "go2rtc_ws": f"{ws_base}/api/ws?src={cid}",
        "go2rtc_mse": f"{rtc}/api/stream.mp4?src={cid}",
        "go2rtc_hls": f"{rtc}/api/stream.m3u8?src={cid}",
        "browser_ingest": f"{rtc}/webrtc.html?src={cid}&mode=webrtc&media={media}",
        "rtsp_backchannel": f"rtsp://{host}:{int(rtsp_port)}/{cid}?backchannel=1",
    }


__all__ = [
    "ALERT_PRESETS",
    "DEFAULT_PTT_TTL_S",
    "PTTAcquireResult",
    "PTTLock",
    "PTTManager",
    "build_go2rtc_backchannel_post_url",
    "build_stream_urls",
    "build_tts_ffmpeg_command",
    "validate_camera_id",
]
