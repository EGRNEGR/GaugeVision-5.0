"""
GaugeVision 5.0 (T-10) — Сборщик трудных кропов (кольцевой буфер на диске с ротацией и ZIP-экспортом).

Автоматически сохраняет кроп (JPEG) и JSON-метаданные при:
  - CAMERA_SHIFTED (сдвиг или поворот камеры);
  - REJECTED_RATE (отсеянный выброс скорости изменения);
  - расхождении OpenCV vs NN выше порога;
  - низкой уверенности (confidence < low_conf_threshold).
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import math
import os
import re
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from . import config as app_config

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _utcnow_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_gauge_id(gauge_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(gauge_id).strip()).strip("_")
    return cleaned[:48] or "gauge"


@dataclass(frozen=True)
class HardCaseMetadata:
    """Метаданные одного сохранённого трудного случая."""

    case_id: str
    timestamp: str
    gauge_id: str
    reason: str
    confidence: float | None
    opencv_val: float | None
    nn_val: float | None
    image_file: str
    meta_file: str
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HardCaseCollector:
    """Потокобезопасный кольцевой буфер трудных кропов на диске."""

    def __init__(
        self,
        storage_dir: Path | str | None = None,
        *,
        max_items: int | None = None,
        low_conf_threshold: float | None = None,
        disagree_pct: float | None = None,
        jpeg_quality: int = 85,
    ) -> None:
        self.storage_dir = Path(storage_dir) if storage_dir is not None else app_config.get_hard_cases_dir()
        self.max_items = max(1, int(max_items if max_items is not None else app_config.HARD_CASES_MAX_ITEMS))
        self.low_conf_threshold = float(
            low_conf_threshold if low_conf_threshold is not None else app_config.HARD_CASES_LOW_CONF_THRESHOLD
        )
        self.disagree_pct = float(
            disagree_pct if disagree_pct is not None else app_config.HARD_CASES_DISAGREE_PCT
        )
        self.jpeg_quality = max(30, min(100, int(jpeg_quality)))
        self._lock = threading.RLock()
        self._seq = 0

    def should_collect(
        self,
        *,
        confidence: float | None = None,
        opencv_val: float | None = None,
        nn_val: float | None = None,
        scale_span: float | None = None,
        event_type: str | None = None,
        invalid_reason: str | None = None,
    ) -> str | None:
        """Возвращает причину сохранения или None, если случай штатный."""
        if event_type == "CAMERA_SHIFTED" or invalid_reason == "camera_shifted":
            return "CAMERA_SHIFTED"
        if event_type == "REJECTED_RATE" or invalid_reason == "rejected_rate":
            return "REJECTED_RATE"
        if (
            opencv_val is not None
            and nn_val is not None
            and math.isfinite(opencv_val)
            and math.isfinite(nn_val)
        ):
            span = abs(float(scale_span)) if (scale_span is not None and scale_span > 1e-6) else 10.0
            diff_pct = abs(float(opencv_val) - float(nn_val)) / span * 100.0
            if diff_pct > self.disagree_pct:
                return "opencv_nn_disagreement"
        if confidence is not None and math.isfinite(confidence) and float(confidence) < self.low_conf_threshold:
            return "low_confidence"
        return None

    def _encode_jpeg(self, crop_bgr: np.ndarray | bytes) -> bytes:
        if isinstance(crop_bgr, (bytes, bytearray)):
            return bytes(crop_bgr)
        if not isinstance(crop_bgr, np.ndarray) or crop_bgr.size == 0:
            raise ValueError("crop_bgr must be a non-empty numpy array or JPEG bytes")
        ok, buf = cv2.imencode(".jpg", crop_bgr, [cv2.IMWRITE_JPEG_QUALITY, self.jpeg_quality])
        if not ok:
            raise RuntimeError("Failed to encode hard case crop to JPEG")
        return bytes(buf)

    def _atomic_write_bytes(self, target: Path, data: bytes) -> None:
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)

    def _rotate_locked(self) -> None:
        if not self.storage_dir.is_dir():
            return
        meta_files = sorted(self.storage_dir.glob("*.json"), key=lambda p: p.stem)
        while len(meta_files) > self.max_items:
            oldest = meta_files.pop(0)
            img = self.storage_dir / f"{oldest.stem}.jpg"
            oldest.unlink(missing_ok=True)
            img.unlink(missing_ok=True)
        valid_stems = {p.stem for p in meta_files}
        for jpg in self.storage_dir.glob("*.jpg"):
            if jpg.stem not in valid_stems:
                jpg.unlink(missing_ok=True)

    def save(
        self,
        crop_bgr: np.ndarray | bytes,
        *,
        gauge_id: str,
        reason: str,
        confidence: float | None = None,
        opencv_val: float | None = None,
        nn_val: float | None = None,
        timestamp: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> HardCaseMetadata:
        """Сохраняет кроп + JSON-метаданные и выполняет ротацию буфера."""
        jpg_bytes = self._encode_jpeg(crop_bgr)
        ts = timestamp or _utcnow_iso()
        with self._lock:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            self._seq += 1
            case_id = f"{time.time_ns():020d}_{self._seq:06d}_{_safe_gauge_id(gauge_id)}"
            img_name = f"{case_id}.jpg"
            meta_name = f"{case_id}.json"
            meta = HardCaseMetadata(
                case_id=case_id,
                timestamp=ts,
                gauge_id=str(gauge_id),
                reason=str(reason),
                confidence=round(float(confidence), 4)
                if (confidence is not None and math.isfinite(confidence))
                else None,
                opencv_val=round(float(opencv_val), 4)
                if (opencv_val is not None and math.isfinite(opencv_val))
                else None,
                nn_val=round(float(nn_val), 4)
                if (nn_val is not None and math.isfinite(nn_val))
                else None,
                image_file=img_name,
                meta_file=meta_name,
                extra=dict(extra or {}),
            )
            self._atomic_write_bytes(self.storage_dir / img_name, jpg_bytes)
            meta_bytes = json.dumps(meta.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            self._atomic_write_bytes(self.storage_dir / meta_name, meta_bytes)
            self._rotate_locked()
            return meta

    def maybe_collect(
        self,
        crop_bgr: np.ndarray | bytes,
        *,
        gauge_id: str,
        confidence: float | None = None,
        opencv_val: float | None = None,
        nn_val: float | None = None,
        scale_span: float | None = None,
        event_type: str | None = None,
        invalid_reason: str | None = None,
        timestamp: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> HardCaseMetadata | None:
        """Проверяет триггеры и сохраняет трудный случай при срабатывании."""
        reason = self.should_collect(
            confidence=confidence,
            opencv_val=opencv_val,
            nn_val=nn_val,
            scale_span=scale_span,
            event_type=event_type,
            invalid_reason=invalid_reason,
        )
        if reason is None:
            return None
        return self.save(
            crop_bgr,
            gauge_id=gauge_id,
            reason=reason,
            confidence=confidence,
            opencv_val=opencv_val,
            nn_val=nn_val,
            timestamp=timestamp,
            extra=extra,
        )

    def count(self) -> int:
        with self._lock:
            if not self.storage_dir.is_dir():
                return 0
            return sum(1 for _ in self.storage_dir.glob("*.json"))

    def list_cases(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Возвращает список метаданных от новых к старым."""
        with self._lock:
            if not self.storage_dir.is_dir():
                return []
            meta_files = sorted(self.storage_dir.glob("*.json"), key=lambda p: p.stem, reverse=True)
            if limit is not None and limit >= 0:
                meta_files = meta_files[:limit]
            items: list[dict[str, Any]] = []
            for path in meta_files:
                try:
                    items.append(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
            return items

    def export_zip_bytes(self, *, max_total_bytes: int | None = None) -> bytes:
        """Собирает все накопленные кропы и метаданные в один ZIP-архив в памяти с проверкой путей и размера."""
        limit = int(max_total_bytes if max_total_bytes is not None else app_config.HARD_CASES_MAX_ZIP_BYTES)
        with self._lock:
            root = self.storage_dir.resolve()
            buf = io.BytesIO()
            items = self.list_cases()
            manifest = {
                "exported_at": _utcnow_iso(),
                "count": len(items),
                "max_items": self.max_items,
                "items": items,
            }
            total_bytes = 0
            with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                total_bytes += len(manifest_bytes)
                zf.writestr("manifest.json", manifest_bytes)
                for item in items:
                    case_id = str(item.get("case_id") or "").strip()
                    if not case_id or "/" in case_id or "\\" in case_id or ".." in case_id or "\x00" in case_id:
                        continue
                    for path in ((root / f"{case_id}.jpg").resolve(), (root / f"{case_id}.json").resolve()):
                        if not path.is_relative_to(root) or not path.is_file():
                            continue
                        size = path.stat().st_size
                        if total_bytes + size > limit:
                            raise ValueError(f"ZIP export exceeds limit of {limit} bytes")
                        total_bytes += size
                        zf.write(path, arcname=path.name)
            return buf.getvalue()
