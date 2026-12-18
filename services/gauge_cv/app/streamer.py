"""
GaugeVision AI — менеджер видеопотоков (раздел 2 ТЗ).

• CaptureWorker: выделенный поток захвата для RTSP (CAP_FFMPEG,
  CAP_PROP_BUFFERSIZE=1 — Zero Latency Mode), HTTP/MJPEG и локальных
  устройств (device). Поток читает кадры непрерывно и хранит только самый
  свежий — анализ никогда не работает с «застоявшимся» буфером.
• PhoneWorker: смартфон-нода (phone_ws) — кадры приходят по WSS извне,
  воркер следит за таймаутом и статусом.
• FrameBroker: потокобезопасное хранилище последнего кадра каждой камеры,
  ленивое JPEG-сжатие, оверлей с результатами анализа для MJPEG-раздачи.
• Exponential Backoff Reconnection: 1с, 2с, 4с, 8с, максимум 15с.
• Статусы: online / reconnecting / offline; при обрыве сохраняются последний
  достоверный кадр и показание.

Любой сбой одной камеры изолирован внутри её воркера и не затрагивает
event-loop сервера и другие камеры.
"""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import cv2
import numpy as np

from . import config
from .db import utcnow_iso
from .security import mask_url_credentials, validate_device_source, validate_network_stream_url

logger = logging.getLogger("gaugevision.streamer")

# RTSP поверх TCP (устойчивее UDP в цеховых Wi-Fi), таймаут сокета 5 с
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")

# Предел размера декодируемого кадра (IND-SEC-004): JPEG в 631 байт с заголовком 20000×20000 давал
# cv2.imdecode пик 2,3 ГБ ОЗУ на один WSS-кадр смартфона. Встроенный предел OpenCV
# (OPENCV_IO_MAX_IMAGE_PIXELS) читается только при загрузке библиотеки, поэтому размеры проверяются
# по заголовку до декодирования (decode_frame_bytes), а переменная задаётся в окружении процесса
# при развёртывании (Dockerfile, обёртка службы) как второй рубеж.
MAX_DECODE_PIXELS = max(64 * 64, int(os.environ.get("GAUGEVISION_MAX_DECODE_PIXELS", str(4096 * 4096))))
MAX_DECODE_SIDE = 8192


def image_header_size(data: bytes) -> tuple[str, int, int] | None:
    """(формат, ширина, высота) из заголовка JPEG/PNG/WebP без декодирования; None — формат не распознан."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        return "png", w, h
    if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            return "webp", 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if chunk == b"VP8L" and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return "webp", 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if chunk == b"VP8 ":
            return "webp", int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
        return None
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i, n = 2, len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            if marker == 0xFF:  # заполняющий байт
                i += 1
                continue
            if marker in (0x01,) or 0xD0 <= marker <= 0xD9:
                i += 2
                continue
            seg_len = int.from_bytes(data[i + 2:i + 4], "big")
            if seg_len < 2:
                return None
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 9 > n:
                    return None
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return "jpeg", w, h
            i += 2 + seg_len
        return None
    return None


def decode_frame_bytes(data: bytes, max_pixels: int | None = None) -> np.ndarray | None:
    """Безопасное декодирование кадра извне (WSS смартфона): только JPEG/PNG/WebP с размерами в пределах.

    Возвращает BGR-кадр или None (неизвестный формат, превышение размера, ошибка декодирования)."""
    limit = MAX_DECODE_PIXELS if max_pixels is None else int(max_pixels)
    hdr = image_header_size(data)
    if hdr is None:
        return None
    _, w, h = hdr
    if w <= 0 or h <= 0 or w > MAX_DECODE_SIDE or h > MAX_DECODE_SIDE or w * h > limit:
        return None
    try:
        frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    except cv2.error:
        return None
    if frame is None or not frame.size or frame.shape[0] * frame.shape[1] > limit:
        return None
    return frame

StatusCallback = Callable[[str, str], Awaitable[None]]


# ---------------------------------------------------------------------------
# Брокер кадров
# ---------------------------------------------------------------------------
def encode_jpeg(frame: np.ndarray, quality: int = config.SNAPSHOT_JPEG_QUALITY) -> bytes | None:
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    return buf.tobytes() if ok else None


@dataclass
class FrameSnapshot:
    frame: np.ndarray | None = None       # BGR
    ts: float = 0.0                       # time.monotonic() получения кадра
    frame_no: int = 0
    jpeg: bytes | None = None             # лениво сжатая копия сырого кадра
    overlay_jpeg: bytes | None = None     # кадр с разметкой конвейера зрения
    overlay_no: int = 0


class FrameBroker:
    """Последний кадр каждой камеры (запись из потоков захвата и WS-хендлеров)."""

    def __init__(self) -> None:
        self._snaps: dict[str, FrameSnapshot] = {}
        self._lock = threading.Lock()

    def publish(self, cam_id: str, frame: np.ndarray) -> None:
        with self._lock:
            snap = self._snaps.get(cam_id)
            if snap is None:
                snap = self._snaps[cam_id] = FrameSnapshot()
            snap.frame = frame
            snap.ts = time.monotonic()
            snap.frame_no += 1
            snap.jpeg = None

    def publish_overlay(self, cam_id: str, jpeg: bytes) -> None:
        with self._lock:
            snap = self._snaps.get(cam_id)
            if snap is None:
                snap = self._snaps[cam_id] = FrameSnapshot()
            snap.overlay_jpeg = jpeg
            snap.overlay_no += 1

    def latest_frame(self, cam_id: str) -> tuple[np.ndarray | None, int]:
        with self._lock:
            snap = self._snaps.get(cam_id)
            return (snap.frame, snap.frame_no) if snap else (None, 0)

    def latest_jpeg(self, cam_id: str, overlay: bool = True) -> tuple[bytes | None, int]:
        """JPEG последнего кадра: оверлей (если есть) либо сырой кадр."""
        with self._lock:
            snap = self._snaps.get(cam_id)
            if snap is None:
                return None, 0
            if overlay and snap.overlay_jpeg is not None:
                return snap.overlay_jpeg, snap.overlay_no
            if snap.jpeg is None and snap.frame is not None:
                frame = snap.frame
            else:
                return snap.jpeg, snap.frame_no
        jpeg = encode_jpeg(frame)
        with self._lock:
            snap = self._snaps.get(cam_id)
            if snap is not None and snap.frame is frame:
                snap.jpeg = jpeg
            return jpeg, snap.frame_no if snap else 0

    def age(self, cam_id: str) -> float:
        """Возраст последнего кадра в секундах (inf, если кадров не было)."""
        with self._lock:
            snap = self._snaps.get(cam_id)
            return (time.monotonic() - snap.ts) if snap and snap.ts else float("inf")

    def remove(self, cam_id: str) -> None:
        with self._lock:
            self._snaps.pop(cam_id, None)


# ---------------------------------------------------------------------------
# Базовый воркер
# ---------------------------------------------------------------------------
class BaseWorker(ABC):
    def __init__(self, cam_id: str, cam_type: str, source_url: str | None,
                 broker: FrameBroker, loop: asyncio.AbstractEventLoop,
                 on_status: StatusCallback | None) -> None:
        self.cam_id = cam_id
        self.cam_type = cam_type
        self.source_url = source_url
        self.broker = broker
        self.loop = loop
        self._on_status = on_status
        self.status = "offline"
        self.fail_count = 0
        self.last_error: str | None = None
        self.frames_total = 0
        self.fps = 0.0
        self.online_since: float | None = None   # UNIX-время перехода в «В сети»
        self._fps_t0 = time.monotonic()
        self._fps_n = 0
        self._stop = threading.Event()

    def _count_frame(self) -> None:
        self.frames_total += 1
        self._fps_n += 1
        now = time.monotonic()
        dt = now - self._fps_t0
        if dt >= 2.0:
            self.fps = round(self._fps_n / dt, 1)
            self._fps_t0, self._fps_n = now, 0

    def _set_status(self, status: str) -> None:
        """Потокобезопасная смена статуса с уведомлением event-loop."""
        if self.status == status:
            return
        self.status = status
        self.online_since = time.time() if status == "online" else None
        logger.info("[%s] статус: %s", self.cam_id[:8], status)
        if self._on_status is None:
            return
        if self._stop.is_set():
            # Остановленный воркер (перезапуск/удаление камеры) больше не владеет статусом канала:
            # его финальный «offline» иначе перетирает «online» нового воркера того же cam_id.
            return
        if self.loop.is_closed():
            return  # остановка сервера: уведомлять некого
        coro = self._safe_notify(status)
        try:
            if self._in_loop_thread():
                self.loop.create_task(coro)
            else:
                asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:
            coro.close()  # event-loop закрылся между проверкой и отправкой

    def _in_loop_thread(self) -> bool:
        try:
            return asyncio.get_running_loop() is self.loop
        except RuntimeError:
            return False

    async def _safe_notify(self, status: str) -> None:
        try:
            await self._on_status(self.cam_id, status)  # type: ignore[misc]
        except Exception as exc:
            logger.debug("on_status callback error: %s", exc)

    def info(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "fps": self.fps,
            "frames_total": self.frames_total,
            "fail_count": self.fail_count,
            "last_error": self.last_error,
            "online_since": self.online_since,
            "frame_age": None if self.broker.age(self.cam_id) == float("inf")
            else round(self.broker.age(self.cam_id), 2),
        }

    @abstractmethod
    def start(self) -> None:
        """Запуск захвата (поток OpenCV или сторож смартфон-ноды)."""

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------------------
# RTSP / HTTP-MJPEG / device — поток захвата
# ---------------------------------------------------------------------------
class CaptureWorker(BaseWorker):
    """Выделенный поток OpenCV-захвата с exponential backoff reconnection."""

    READ_FAILS_BEFORE_RECONNECT = 5

    def __init__(self, *args: Any, on_drop: Callable[[], None] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._thread: threading.Thread | None = None
        self._on_drop = on_drop

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"capture-{self.cam_id[:8]}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float = 3.0) -> None:
        if self._thread:
            self._thread.join(timeout)

    # -- открытие источника ---------------------------------------------------
    def _open_capture(self) -> cv2.VideoCapture | None:
        url = (self.source_url or "").strip()
        timeouts: list[int] = []
        if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
            timeouts = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                        cv2.CAP_PROP_READ_TIMEOUT_MSEC, 6000]
        cap: cv2.VideoCapture | None = None
        try:
            if self.cam_type == "device":
                # Строгий allowlist: только числовой индекс устройства или /dev/videoN
                try:
                    safe_dev = validate_device_source(url)
                except ValueError as exc:
                    self.last_error = f"источник устройства отклонён политикой безопасности: {exc}"
                    logger.warning("[%s] %s", self.cam_id[:8], self.last_error)
                    return None
                src: int | str = int(safe_dev) if safe_dev.isdigit() else safe_dev
                backend = cv2.CAP_DSHOW if sys.platform.startswith("win") else (
                    cv2.CAP_V4L2 if sys.platform.startswith("linux") else cv2.CAP_ANY)
                cap = cv2.VideoCapture(src, backend)
                if not cap.isOpened():
                    cap.release()
                    cap = cv2.VideoCapture(src, cv2.CAP_ANY)
            else:
                # Политика SSRF перепроверяется при каждом подключении: записи старых БД,
                # принятые до введения проверки, и смена DNS-ответа после создания камеры
                try:
                    validate_network_stream_url(self.cam_type, url)
                except ValueError as exc:
                    self.last_error = f"источник заблокирован политикой безопасности: {exc}"
                    logger.warning("[%s] %s", self.cam_id[:8], self.last_error)
                    return None
                # rtsp:// и http(s):// MJPEG — бэкенд FFMPEG
                try:
                    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, timeouts) if timeouts \
                        else cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                except TypeError:
                    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            if cap is not None and cap.isOpened():
                # Zero Latency Mode: буфер захвата ограничен 1 кадром
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, config.CAPTURE_BUFFERSIZE)
                except Exception:
                    pass
                return cap
            if cap is not None:
                cap.release()
            self.last_error = "источник не открывается"
        except Exception as exc:
            self.last_error = str(exc)
            logger.debug("open %s failed: %s", mask_url_credentials(url), exc)
        return None

    def _wait_backoff(self, attempt: int) -> bool:
        """Пауза перед повторным подключением. True — если запрошена остановка."""
        seq = config.RECONNECT_BACKOFF
        delay = seq[min(attempt, len(seq) - 1)]
        logger.info("[%s] переподключение через %dс (попытка %d)",
                    self.cam_id[:8], delay, attempt + 1)
        return self._stop.wait(delay)

    # -- основной цикл --------------------------------------------------------
    def _run(self) -> None:
        attempt = 0
        self._set_status("reconnecting")
        while not self._stop.is_set():
            try:
                cap = self._open_capture()
            except Exception as exc:  # страховка: сбой одной камеры не роняет сервер
                cap = None
                self.last_error = str(exc)
            if cap is None:
                self.fail_count += 1
                self._set_status("offline" if self.fail_count >= config.OFFLINE_AFTER_FAILS
                                 else "reconnecting")
                if self._wait_backoff(attempt):
                    break
                attempt += 1
                continue

            logger.info("[%s] поток подключён: %s", self.cam_id[:8], mask_url_credentials(self.source_url))
            got_frame = False
            read_fails = 0
            try:
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None or frame.size == 0:
                        read_fails += 1
                        if self._on_drop is not None:
                            try:
                                self._on_drop()
                            except Exception:
                                pass
                        if read_fails >= self.READ_FAILS_BEFORE_RECONNECT:
                            self.last_error = "поток оборвался"
                            break
                        time.sleep(0.1)
                        continue
                    read_fails = 0
                    if self._stop.is_set():
                        break  # кадр прочитан после stop(): источник уже заменён/удалён
                    if not got_frame:
                        got_frame = True
                        attempt = 0
                        self.fail_count = 0
                        self.last_error = None
                        self._set_status("online")
                    self.broker.publish(self.cam_id, frame)
                    self._count_frame()
                    if self.cam_type == "device":
                        time.sleep(0.01)  # локальная камера — не загружаем CPU впустую
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("[%s] ошибка чтения: %s", self.cam_id[:8], exc)
            finally:
                try:
                    cap.release()
                except Exception:
                    pass

            if self._stop.is_set():
                break
            self.fail_count += 1
            self._set_status("offline" if self.fail_count >= config.OFFLINE_AFTER_FAILS
                             else "reconnecting")
            if self._wait_backoff(attempt):
                break
            attempt += 1

        self._set_status("offline")


# ---------------------------------------------------------------------------
# Смартфон как Wi-Fi камера (phone_ws)
# ---------------------------------------------------------------------------
class PhoneWorker(BaseWorker):
    """Кадры приходят по WSS (push_frame); асинхронный сторож таймаутов."""

    OFFLINE_AFTER = 30.0  # с без кадров -> «Офлайн»

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._task: asyncio.Task | None = None
        self.connected_clients = 0
        self.active_ws: Any = None
        self.client_state: str = "waiting_phone"
        self.client_error: str | None = None
        self.last_frame_utc: str | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = self.loop.create_task(self._watchdog(), name=f"phone-{self.cam_id[:8]}")

    def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()

    def attach_ws(self, ws: Any) -> Any:
        """Привязывает новый WSS-клиент и возвращает прежний (для закрытия без смешивания кадров)."""
        prev = self.active_ws if self.active_ws is not ws else None
        self.active_ws = ws
        self.connected_clients += 1
        self.client_state = "awaiting_permission"
        self.client_error = None
        if self.status == "offline":
            self._set_status("reconnecting")
        return prev

    def detach_ws(self, ws: Any) -> bool:
        """Отвязывает закрытый WSS-клиент; True — если это был активный источник."""
        self.connected_clients = max(0, self.connected_clients - 1)
        if self.active_ws is ws:
            self.active_ws = None
            if self.frames_total == 0:
                self.client_state = "waiting_phone"
            else:
                self.client_state = "disconnected"
            return True
        return False

    def set_client_state(self, ws: Any, state: str, error: str | None = None) -> bool:
        if self.active_ws is not None and ws is not self.active_ws:
            return False
        self.client_state = state
        self.client_error = error
        if error:
            self.last_error = error
        return True

    def push_frame(self, frame: np.ndarray, ws: Any = None) -> bool:
        if ws is not None and self.active_ws is not None and ws is not self.active_ws:
            return False
        if frame is None or frame.ndim < 2 or frame.shape[0] * frame.shape[1] > MAX_DECODE_PIXELS:
            # кадр сверх предела не попадает в конвейер зрения (защита памяти, IND-SEC-004)
            self.client_error = "кадр превышает допустимое разрешение"
            return False
        self.broker.publish(self.cam_id, frame)
        self._count_frame()
        self.last_frame_utc = utcnow_iso()
        self.client_state = "streaming"
        self.client_error = None
        self.fail_count = 0
        self.last_error = None
        self._set_status("online")
        return True

    def client_connected(self) -> None:
        self.connected_clients += 1
        if self.status == "offline":
            self._set_status("reconnecting")

    def client_disconnected(self) -> None:
        self.connected_clients = max(0, self.connected_clients - 1)

    def info(self) -> dict[str, Any]:
        base = super().info()
        base.update({
            "ws_connected": self.active_ws is not None,
            "connected_clients": self.connected_clients,
            "client_state": self.client_state,
            "client_error": self.client_error,
            "last_frame_utc": self.last_frame_utc,
        })
        return base

    async def _watchdog(self) -> None:
        try:
            while not self._stop.is_set():
                await asyncio.sleep(1.0)
                age = self.broker.age(self.cam_id)
                if age <= config.PHONE_TIMEOUT:
                    continue
                if self.status == "online":
                    self.fail_count += 1
                    self.last_error = "нет кадров от смартфона"
                    self._set_status("reconnecting")
                elif self.status == "reconnecting" and age > self.OFFLINE_AFTER \
                        and self.connected_clients == 0:
                    self._set_status("offline")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("[%s] phone watchdog: %s", self.cam_id[:8], exc)


# ---------------------------------------------------------------------------
# Диспетчер воркеров
# ---------------------------------------------------------------------------
class StreamManager:
    """Реестр воркеров всех камер: запуск/остановка/перезапуск/токены смартфонов."""

    def __init__(self, broker: FrameBroker, on_status: StatusCallback | None = None) -> None:
        self.broker = broker
        self._on_status = on_status
        self._workers: dict[str, BaseWorker] = {}
        self._phone_tokens: dict[str, str] = {}   # cam_id -> token

    def start_camera(self, cam_id: str, cam_type: str, source_url: str | None) -> BaseWorker:
        self.stop_camera(cam_id, drop_frames=False)
        loop = asyncio.get_running_loop()
        cls = PhoneWorker if cam_type == "phone_ws" else CaptureWorker
        worker = cls(cam_id, cam_type, source_url, self.broker, loop, self._on_status)
        self._workers[cam_id] = worker
        worker.start()
        return worker

    def stop_camera(self, cam_id: str, drop_frames: bool = True) -> None:
        worker = self._workers.pop(cam_id, None)
        if worker:
            try:
                worker.stop()
            except Exception as exc:
                logger.debug("stop %s: %s", cam_id, exc)
        if drop_frames:
            self.broker.remove(cam_id)

    async def stop_all(self, join_timeout: float = 3.0) -> None:
        workers = list(self._workers.values())
        for cam_id in list(self._workers):
            self.stop_camera(cam_id)
        capture_workers = [w for w in workers if isinstance(w, CaptureWorker)]
        if not capture_workers:
            return
        deadline = time.monotonic() + max(0.0, float(join_timeout))

        def _join_concurrent() -> None:
            threads: list[threading.Thread] = []
            for w in capture_workers:
                rem = max(0.0, deadline - time.monotonic())
                t = threading.Thread(
                    target=w.join,
                    args=(rem,),
                    name=f"join-{w.cam_id[:8]}",
                    daemon=True,
                )
                t.start()
                threads.append(t)
            for t in threads:
                rem = max(0.0, deadline - time.monotonic())
                t.join(rem)

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, _join_concurrent)

    def worker(self, cam_id: str) -> BaseWorker | None:
        return self._workers.get(cam_id)

    def phone_worker(self, cam_id: str) -> PhoneWorker | None:
        w = self._workers.get(cam_id)
        return w if isinstance(w, PhoneWorker) else None

    def status_of(self, cam_id: str) -> str:
        w = self._workers.get(cam_id)
        return w.status if w else "offline"

    def info(self, cam_id: str) -> dict[str, Any]:
        w = self._workers.get(cam_id)
        return w.info() if w else {"status": "offline", "fps": 0.0, "frames_total": 0,
                                   "fail_count": 0, "last_error": None, "online_since": None,
                                   "frame_age": None}

    # -- смартфон-нода: токены сессий ------------------------------------------
    def issue_phone_token(self, cam_id: str) -> str:
        token = secrets.token_urlsafe(24)
        self._phone_tokens[cam_id] = token
        return token

    def get_or_issue_phone_token(self, cam_id: str, regenerate: bool = False) -> tuple[str, bool]:
        existing = self._phone_tokens.get(cam_id)
        if existing and not regenerate:
            return existing, False
        return self.issue_phone_token(cam_id), existing is not None

    def has_phone_token(self, cam_id: str) -> bool:
        return cam_id in self._phone_tokens

    def verify_phone_token(self, cam_id: str, token: str | None) -> bool:
        expected = self._phone_tokens.get(cam_id)
        return bool(expected and token) and secrets.compare_digest(expected, token or "")

    def revoke_phone_token(self, cam_id: str) -> None:
        self._phone_tokens.pop(cam_id, None)
