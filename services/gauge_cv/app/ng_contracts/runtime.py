"""
ModelRegistry / RuntimeProfile — контракт моделей и профилей Vision Engine.

Контракт ЗЕРКАЛИТ факты кода и не импортирует `app.vision*` (владелец — Sol, read-only): адаптеры принимают
любые объекты и словари с нужными атрибутами/ключами (duck typing). Профили `legacy | eco | balanced |
precision` сохраняются без изменений; неизвестное имя нормализуется в `legacy` (как `get_profile_config`).

Источники фактов:
  • `app/vision_engine/profiles.py` — `VisionProfileConfig`, `VISION_PROFILES`;
  • `app/vision_engine/registry.py` — `ModelRecord`, `ModelRegistry.list_models()`, `verify_and_resolve()`;
  • `models/registry.json` — манифест (`schema = "gv.model_registry/1"`);
  • запись `gv.reading/1` — поля `vision_engine` и `vision_profile`.

Подключение Vision Engine ветки Sol (`next-gen/vision-v4`) выполняется ТОЛЬКО через этот контракт:
`RuntimeStamp` в измерении + `ModelRecordContract` в реестре. Поля, которых Sol не вычисляет, остаются `None`.
"""
from __future__ import annotations

from typing import Any, Literal

from .common import NgModel, OptFloat

VisionProfileName = Literal["legacy", "eco", "balanced", "precision"]
VISION_PROFILE_NAMES: tuple[str, ...] = ("legacy", "eco", "balanced", "precision")
DEFAULT_PROFILE: VisionProfileName = "legacy"


def normalize_profile_name(name: str | None) -> VisionProfileName:
    """Имя профиля в нижнем регистре; неизвестное и пустое → `legacy` (поведение `get_profile_config`)."""
    key = (name or DEFAULT_PROFILE).strip().lower()
    return key if key in VISION_PROFILE_NAMES else DEFAULT_PROFILE  # type: ignore[return-value]


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class RuntimeProfile(NgModel):
    """Описание профиля (статическая конфигурация). Зеркало `VisionProfileConfig`."""

    name: VisionProfileName
    label: str | None = None
    description: str | None = None
    detector: str | None = None
    needle_mode: str | None = None
    use_keypoint: bool | None = None
    use_seg: bool | None = None
    use_opencv_check: bool | None = None
    use_onnx_if_available: bool | None = None
    imgsz: int | None = None
    redetect_every_n: int | None = None
    fusion_max_disagree_deg: OptFloat = None
    min_neural_conf: OptFloat = None

    @classmethod
    def from_vision_profile(cls, cfg: Any) -> "RuntimeProfile":
        """Из `VisionProfileConfig` или словаря с теми же ключами. Отсутствующие поля → `None`."""
        keys = ("label", "description", "detector", "needle_mode", "use_keypoint", "use_seg", "use_opencv_check",
                "use_onnx_if_available", "imgsz", "redetect_every_n", "fusion_max_disagree_deg", "min_neural_conf")
        data = {k: _attr(cfg, k) for k in keys}
        return cls(name=normalize_profile_name(_attr(cfg, "name")), **data)


class ModelRecordContract(NgModel):
    """Запись реестра моделей. Зеркало `ModelRecord` + проверяемые runtime-признаки."""

    model_id: str
    architecture: str | None = None
    task: str | None = None
    version: str | None = None
    filename: str | None = None
    format: str | None = None
    sha256: str | None = None
    """SHA-256 из манифеста (ожидаемый). 64 hex-символа в нижнем регистре, иначе модель считается непроверяемой."""
    input_size: int | None = None
    classes: list[str] | None = None
    license: str | None = None
    backends: list[str] | None = None
    trained_date: str | None = None
    data_sources: str | None = None
    notes: str | None = None
    available: bool | None = None
    """Файл существует. `None` — наличие не проверялось."""
    size_bytes: int | None = None
    verified: bool | None = None
    """Результат сверки SHA-256 файла с манифестом. `None` — сверка не выполнялась (а не «успешна»)."""

    @property
    def has_valid_sha256(self) -> bool:
        s = self.sha256 or ""
        return len(s) == 64 and all(c in "0123456789abcdef" for c in s)

    @classmethod
    def from_record(cls, rec: Any, **extra: Any) -> "ModelRecordContract":
        keys = ("model_id", "architecture", "task", "version", "filename", "format", "sha256", "input_size",
                "classes", "license", "backends", "trained_date", "data_sources", "notes", "available", "size_bytes")
        data = {k: _attr(rec, k) for k in keys}
        if data.get("sha256"):
            data["sha256"] = str(data["sha256"]).lower()
        data.update(extra)
        return cls(**data)


class ModelRegistryContract(NgModel):
    """Манифест реестра (`models/registry.json`)."""

    schema_: str = "gv.model_registry/1"
    models: list[ModelRecordContract]

    @classmethod
    def from_manifest(cls, raw: dict[str, Any]) -> "ModelRegistryContract":
        return cls(schema_=str(raw.get("schema") or "gv.model_registry/1"),
                   models=[ModelRecordContract.from_record(m) for m in raw.get("models", [])])

    def to_manifest(self) -> dict[str, Any]:
        return {"schema": self.schema_, "models": [m.to_wire(exclude_none=True) for m in self.models]}

    def find(self, model_id: str) -> ModelRecordContract | None:
        return next((m for m in self.models if m.model_id == model_id), None)


class RuntimeStamp(NgModel):
    """Штамп среды выполнения, которым получено измерение (воспроизводимость и трассировка).

    Все поля необязательны: ветка без Vision Engine 3.1 (или симуляция) оставляет их `None`.
    """

    vision_engine: str | None = None
    """Версия движка (`config.VISION_ENGINE_VERSION`, например `3.1.0`)."""
    profile: VisionProfileName | None = None
    """Профиль, указанный в записи измерения (поле `vision_profile`: `debug["vision_profile"]` или активный)."""
    requested_profile: VisionProfileName | None = None
    """Профиль, выбранный оператором, если он отличается от отработавшего; `None` — не известно/не отличается."""
    device: str | None = None
    """`cpu`, `cuda:0`, … — фактическое устройство инференса."""
    fallback_reason: str | None = None
    """Почему эффективный профиль/бэкенд отличается от запрошенного; `None` — отката не было или неизвестно."""
    model_ids: list[str] | None = None
    """`model_id` моделей, участвовавших в измерении."""
    model_sha256: dict[str, str] | None = None
    """`model_id` → SHA-256 фактически загруженных весов (для сопоставимости экспериментов)."""
    needle_method: str | None = None
    dial_source: str | None = None
    process_ms: OptFloat = None
    # --- CV-02 (запрос Sol): происхождение геометрии и оценщика стрелки; все поля необязательны ---
    geometry_method: str | None = None
    """Метод локализации геометрии (классическая/экспериментальная); `None` — штатный конвейер без пометки."""
    geometry_model_rev: str | None = None
    """Ревизия модели геометрии (идентификатор/хэш); `None` — геометрия не модельная или не известна."""
    needle_estimator_revs: dict[str, str] | None = None
    """Ревизии оценщиков стрелки: имя оценщика → ревизия/SHA."""
    geometry_state_id: str | None = None
    """Идентификатор состояния геометрии. Область действия: источник, прибор, ревизия калибровки и размеры кадра;
    при смене любого элемента области идентификатор меняется (состояние не переносится между областями)."""

    @classmethod
    def from_reading(cls, reading: dict[str, Any]) -> "RuntimeStamp":
        prof = reading.get("vision_profile")
        norm = normalize_profile_name(prof) if prof else None
        return cls(
            vision_engine=reading.get("vision_engine"),
            profile=norm,
            needle_method=reading.get("method"),
            dial_source=reading.get("dial_source"),
            process_ms=reading.get("process_ms"),
        )


__all__ = [
    "DEFAULT_PROFILE", "ModelRecordContract", "ModelRegistryContract", "RuntimeProfile", "RuntimeStamp",
    "VISION_PROFILE_NAMES", "VisionProfileName", "normalize_profile_name",
]
