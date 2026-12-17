"""
GaugeVision AI 3.1 — Реестр локальных моделей (ModelRegistry).

Обеспечивает:
  • проверку целостности весов по SHA-256 до загрузки;
  • защиту от path traversal (загрузка только из MODELS_DIR);
  • полностью автономную работу без обращений в интернет;
  • метаданные архитектуры, лицензии, версии, формата и совместимых бэкендов.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import config

logger = logging.getLogger("gaugevision.vision_engine.registry")

# Загрузчики есть только для этих форматов; расширение файла обязано совпадать с полем `format`.
_ALLOWED_FORMATS = frozenset({"pt", "onnx"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

# Доверенный якорь в коде (F-4): SHA-256 штатных весов. Запись реестра с другим хешем для этих model_id
# отключается, поэтому подмена файла весов вместе с `models/registry.json` требует ещё и правки кода.
# Обновление штатных весов — новая версия кода (или новый model_id), а не только правка манифеста.
BUILTIN_SHA256_PINS: dict[str, str] = {
    "gauge_yolov8_legacy": "0bcc644b40023ec281464c9a1d5d0431718708d9caa4fc2ed677d1b470ea9e68",
    "needle_keypoint_v31_pt": "1ab9e7e0540604f9b5fd871bdfe5ebb6c53959b75b2127463a092a8e671192fe",
    "needle_seg_v31_pt": "ca570bd622507c0e9e92875bb1f417f4df5a162e18b1af82ab679c73ecd605ba",
}


def is_strict_model_integrity() -> bool:
    """Строгий контроль целостности реестра моделей: активен при GAUGEVISION_DEMO=0 и GAUGEVISION_STRICT_MODEL_INTEGRITY=1."""
    if config.is_demo_mode():
        return False
    raw = os.environ.get("GAUGEVISION_STRICT_MODEL_INTEGRITY")
    if raw is None:
        return False
    low = raw.strip().lower()
    if not low or low in ("0", "false", "no", "off"):
        return False
    return True


@dataclass(frozen=True)
class ModelRecord:
    model_id: str
    architecture: str
    task: str                  # "detect" | "needle_keypoint" | "needle_seg" | "pose"
    version: str
    filename: str
    format: str                # "pt" | "onnx"
    sha256: str
    input_size: int
    classes: list[str]
    license: str
    backends: list[str]
    trained_date: str = ""
    data_sources: str = ""
    notes: str = ""

    def resolved_path(self, models_dir: Path | None = None) -> Path:
        base = (models_dir or config.MODELS_DIR).resolve()
        candidate = (base / self.filename).resolve()
        if not candidate.is_relative_to(base):
            raise ValueError(f"Недопустимый путь модели вне MODELS_DIR: {self.filename}")
        return candidate


class ModelRegistry:
    """Потокобезопасный реестр весов моделей с проверкой SHA-256."""

    def __init__(self, models_dir: Path | None = None, manifest_path: Path | None = None) -> None:
        self.models_dir = (models_dir or config.MODELS_DIR).resolve()
        self.manifest_path = manifest_path or (self.models_dir / "registry.json")
        self._lock = threading.Lock()
        self._records: dict[str, ModelRecord] = {}
        self.reload()

    def reload(self) -> None:
        """Перечитать манифест целиком: при любой ошибке или несовпадении закрепления реестр пуст (fail-closed)."""
        with self._lock:
            self._records.clear()
            if not self.manifest_path.is_file():
                return
            try:
                blob = self.manifest_path.read_bytes()
                strict = is_strict_model_integrity()
                pin = os.environ.get("GAUGEVISION_MODEL_REGISTRY_SHA256", "").strip().lower()
                if strict and not pin:
                    raise ValueError(
                        "GAUGEVISION_MODEL_REGISTRY_SHA256 обязателен при GAUGEVISION_DEMO=0 "
                        "и GAUGEVISION_STRICT_MODEL_INTEGRITY=1"
                    )
                if pin and not (_SHA256_RE.fullmatch(pin)
                                and hmac.compare_digest(hashlib.sha256(blob).hexdigest(), pin)):
                    raise ValueError("SHA-256 манифеста не совпадает с GAUGEVISION_MODEL_REGISTRY_SHA256")
                raw = json.loads(blob.decode("utf-8"))
                records: dict[str, ModelRecord] = {}
                for item in raw.get("models", []):
                    rec = ModelRecord(
                        model_id=str(item["model_id"]),
                        architecture=str(item["architecture"]),
                        task=str(item["task"]),
                        version=str(item["version"]),
                        filename=str(item["filename"]),
                        format=str(item["format"]),
                        sha256=str(item.get("sha256", "")).lower(),
                        input_size=int(item.get("input_size", 640)),
                        classes=list(item.get("classes", [])),
                        license=str(item.get("license", "unknown")),
                        backends=list(item.get("backends", ["pytorch"])),
                        trained_date=str(item.get("trained_date", "")),
                        data_sources=str(item.get("data_sources", "")),
                        notes=str(item.get("notes", "")),
                    )
                    if rec.model_id in records:
                        raise ValueError(f"повтор model_id {rec.model_id}")
                    pinned = BUILTIN_SHA256_PINS.get(rec.model_id)
                    if pinned is not None and rec.sha256 != pinned:
                        logger.error("SHA-256 штатной модели %s в реестре не совпадает с закреплённым в коде — "
                                     "модель отключена", rec.model_id)
                        rec = replace(rec, sha256="")
                    records[rec.model_id] = rec
                self._records.update(records)
            except Exception as exc:
                logger.error("Не удалось загрузить реестр моделей %s: %s — реестр пуст", self.manifest_path, exc)

    def list_models(self) -> list[dict[str, Any]]:
        with self._lock:
            out = []
            for rec in self._records.values():
                p = rec.resolved_path(self.models_dir)
                exists = p.is_file()
                out.append({
                    "model_id": rec.model_id,
                    "architecture": rec.architecture,
                    "task": rec.task,
                    "version": rec.version,
                    "filename": rec.filename,
                    "format": rec.format,
                    "sha256": rec.sha256,
                    "input_size": rec.input_size,
                    "classes": rec.classes,
                    "license": rec.license,
                    "backends": rec.backends,
                    "trained_date": rec.trained_date,
                    "available": exists,
                    "size_bytes": p.stat().st_size if exists else 0,
                })
            return out

    def get(self, model_id: str) -> ModelRecord | None:
        with self._lock:
            return self._records.get(model_id)

    def verify_and_resolve(self, model_id: str) -> tuple[Path | None, str | None]:
        """Возвращает (path, error_reason). При несовпадении SHA-256 возвращает (None, reason).

        Путь повторно читается загрузчиком (окно TOCTOU); код приложения использует `verify_and_read`."""
        rec, p, err = self._checked(model_id)
        if err is not None:
            return None, err
        _data, err = self._read_verified(rec, p)
        return (p, None) if err is None else (None, err)

    def verify_and_read(self, model_id: str) -> tuple[bytes | None, str | None]:
        """Возвращает (байты, error_reason): загрузчик получает ровно те байты, чей SHA-256 сверен (без TOCTOU)."""
        rec, p, err = self._checked(model_id)
        if err is not None:
            return None, err
        return self._read_verified(rec, p)

    def _checked(self, model_id: str) -> tuple[ModelRecord | None, Path | None, str | None]:
        rec = self.get(model_id)
        if rec is None:
            return None, None, f"model_not_registered:{model_id}"
        try:
            p = rec.resolved_path(self.models_dir)
        except ValueError as exc:
            return None, None, f"unsafe_model_path:{exc}"
        if rec.format.lower() not in _ALLOWED_FORMATS or p.suffix.lower() != f".{rec.format.lower()}":
            logger.error("Формат модели %s не совпадает с расширением файла %s", rec.model_id, rec.filename)
            return None, None, f"model_format_mismatch:{rec.model_id}"
        if not p.is_file():
            return None, None, f"model_file_missing:{rec.filename}"
        if not _SHA256_RE.fullmatch(rec.sha256):
            logger.error("Отсутствует или некорректен SHA-256 в реестре для модели %s", rec.model_id)
            return None, None, f"model_sha256_missing:{rec.model_id}"
        return rec, p, None

    @staticmethod
    def _read_verified(rec: ModelRecord, p: Path) -> tuple[bytes | None, str | None]:
        """Прочитать файл не больше `MODEL_MAX_WEIGHTS_BYTES` и сверить SHA-256 прочитанных байт."""
        limit = config.MODEL_MAX_WEIGHTS_BYTES
        try:
            with p.open("rb") as fh:
                if os.fstat(fh.fileno()).st_size > limit:
                    return None, f"model_too_large:{rec.model_id}"
                data = fh.read(limit + 1)
        except OSError as exc:
            return None, f"model_read_error:{rec.model_id}:{exc.__class__.__name__}"
        if len(data) > limit:
            return None, f"model_too_large:{rec.model_id}"
        actual = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(actual, rec.sha256):
            logger.error("Нарушена целостность весов %s: ожидался SHA-256 %s, получен %s",
                         rec.filename, rec.sha256[:12], actual[:12])
            return None, f"model_sha256_mismatch:{rec.model_id}"
        return data, None


_REGISTRY: ModelRegistry | None = None
_REG_LOCK = threading.Lock()


def get_registry() -> ModelRegistry:
    global _REGISTRY
    with _REG_LOCK:
        if _REGISTRY is None:
            _REGISTRY = ModelRegistry()
        return _REGISTRY
