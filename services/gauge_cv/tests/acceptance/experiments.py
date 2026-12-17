"""
Регистрация экспериментов (QA-01): формат записи, проверка полноты, сопоставимость, реестр наборов данных.

Запись эксперимента неизменяема (файл не перезаписывается); результат дополняется новой записью с `supersedes`.
Набор данных, использованный для обучения или настройки, НЕ может считаться независимым: `DatasetRegistry.record_use`
переводит такой набор в роль `historical`, а повторная оценка запечатанного набора одним и тем же кандидатом запрещена
(одноразовая оценка).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import platform
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXPERIMENT_STATUSES = ("PLANNED", "RUNNING", "PASS", "FAIL", "PARTIAL", "BLOCKED", "NOT_RUN", "EXPERIMENTAL",
                       "ACCEPTED", "REJECTED")
SPLIT_ROLES = ("train", "dev", "val", "historical", "independent")
USE_PURPOSES = ("train", "tune", "eval")


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git(args: list[str], cwd: Path | None = None) -> str | None:
    try:
        out = subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=cwd, capture_output=True, text=True,
                             timeout=20)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def collect_environment(repo: Path | None = None) -> dict[str, Any]:
    """Снимок среды: git sha и чистота дерева, версии библиотек, железо. Недоступное — None, не выдумывается."""
    repo = repo or Path(__file__).resolve().parents[2]
    libs: dict[str, str | None] = {}
    for name in ("numpy", "scipy", "pandas", "sklearn", "cv2", "fastapi", "pydantic", "aiosqlite", "pytest", "torch",
                 "ultralytics", "onnxruntime"):
        try:
            mod = __import__(name)
            libs[name] = getattr(mod, "__version__", "unknown")
        except Exception:  # noqa: BLE001
            libs[name] = None
    status = _git(["status", "--porcelain"], repo)
    hw: dict[str, Any] = {"machine": platform.platform(), "processor": platform.processor() or None,
                          "cpu_count": __import__("os").cpu_count(), "gpu": None, "ram_gb": None}
    try:
        import psutil  # type: ignore

        hw["ram_gb"] = round(psutil.virtual_memory().total / 1e9, 1)
    except Exception:  # noqa: BLE001
        pass
    return {"git_sha": _git(["rev-parse", "HEAD"], repo), "git_branch": _git(["branch", "--show-current"], repo),
            "git_dirty": None if status is None else bool(status), "python": sys.version.split()[0],
            "libraries": libs, "hardware": hw}


@dataclass
class DatasetRef:
    name: str
    version: str
    manifest_sha256: str | None
    split: str
    """Роль набора в ЭТОМ эксперименте: train/dev/val/historical/independent."""
    n_items: int | None = None
    used_for_tuning: bool = False
    """Использовался ли набор для обучения/настройки хотя бы в одном эксперименте (в том числе этом)."""


@dataclass
class ExperimentRecord:
    experiment_id: str
    created_utc: str
    hypothesis: str
    baseline: str | None
    """Идентификатор/sha базового метода сравнения. None допустим только для первичного воспроизведения baseline."""
    command: str
    seed: int | None
    dataset: DatasetRef | None = None
    git_sha: str | None = None
    git_dirty: bool | None = None
    libraries: dict[str, str | None] = field(default_factory=dict)
    hardware: dict[str, Any] = field(default_factory=dict)
    model_checksums: dict[str, str] = field(default_factory=dict)
    """Относительный путь файла весов → SHA-256."""
    raw_results_path: str | None = None
    raw_results_sha256: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)
    status: str = "PLANNED"
    supersedes: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def new_record(experiment_id: str, hypothesis: str, command: str, *, baseline: str | None, seed: int | None,
               dataset: DatasetRef | None = None, model_files: list[str | Path] | None = None,
               repo: Path | None = None, **kw: Any) -> ExperimentRecord:
    env = collect_environment(repo)
    rec = ExperimentRecord(
        experiment_id=experiment_id,
        created_utc=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        hypothesis=hypothesis, baseline=baseline, command=command, seed=seed, dataset=dataset,
        git_sha=env["git_sha"], git_dirty=env["git_dirty"], libraries=env["libraries"], hardware=env["hardware"],
        model_checksums={str(p): sha256_file(p) for p in (model_files or [])}, **kw)
    return rec


def validate(rec: ExperimentRecord | dict[str, Any]) -> list[str]:
    """Список нарушений формата; пустой — запись пригодна для сравнения и трассировки."""
    d = rec.to_dict() if isinstance(rec, ExperimentRecord) else rec
    errs: list[str] = []
    for k in ("experiment_id", "created_utc", "hypothesis", "command", "git_sha", "status"):
        if not d.get(k):
            errs.append(f"нет обязательного поля {k}")
    if d.get("status") not in EXPERIMENT_STATUSES:
        errs.append(f"статус {d.get('status')!r} вне допустимого списка")
    if d.get("git_dirty"):
        errs.append("рабочее дерево не чистое: результат не воспроизводим по git sha")
    if d.get("seed") is None:
        errs.append("не указан seed (для детерминированного метода укажите 0 и пометьте в notes)")
    if not d.get("libraries"):
        errs.append("нет версий библиотек")
    if not d.get("hardware"):
        errs.append("нет сведений о железе")
    ds = d.get("dataset")
    if ds:
        if ds.get("split") not in SPLIT_ROLES:
            errs.append(f"роль набора {ds.get('split')!r} вне {SPLIT_ROLES}")
        if not ds.get("manifest_sha256"):
            errs.append("у набора нет SHA-256 манифеста (версия данных не зафиксирована)")
        if ds.get("split") == "independent" and ds.get("used_for_tuning"):
            errs.append("набор использован для настройки и не может быть независимым")
    if d.get("status") in ("PASS", "ACCEPTED", "PARTIAL", "FAIL", "REJECTED") and not d.get("raw_results_path"):
        errs.append("завершённый эксперимент без пути к сырым результатам")
    if d.get("raw_results_path") and not d.get("raw_results_sha256"):
        errs.append("нет SHA-256 сырых результатов")
    if d.get("baseline") is None and d.get("status") in ("ACCEPTED",):
        errs.append("принятие без базового метода сравнения")
    return errs


def comparability(a: dict[str, Any], b: dict[str, Any]) -> tuple[bool, list[str]]:
    """Сопоставимы ли два эксперимента: тот же набор (SHA манифеста) и роль, тот же базовый метод, свои seed
    не обязаны совпадать, но должны быть указаны. Причины несопоставимости возвращаются списком."""
    why: list[str] = []
    da, db_ = a.get("dataset") or {}, b.get("dataset") or {}
    if not da or not db_:
        why.append("у одного из экспериментов нет набора данных")
    else:
        if da.get("manifest_sha256") != db_.get("manifest_sha256"):
            why.append("манифесты наборов различаются")
        if da.get("split") != db_.get("split"):
            why.append("разные роли набора")
    if a.get("baseline") != b.get("baseline"):
        why.append("разные базовые методы")
    if a.get("seed") is None or b.get("seed") is None:
        why.append("не указан seed")
    return (not why), why


def write_record(rec: ExperimentRecord, directory: str | Path) -> Path:
    """Неизменяемая запись: существующий файл не перезаписывается."""
    errs = [e for e in validate(rec) if "не чистое" not in e or rec.status not in ("PLANNED", "RUNNING")]
    if rec.status in ("PASS", "ACCEPTED") and errs:
        raise ValueError("запись не принята: " + "; ".join(errs))
    path = Path(directory) / f"{rec.experiment_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"{path} уже существует; создайте запись с supersedes")
    path.write_text(json.dumps(rec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class DatasetRegistry:
    """Реестр наборов: роль, манифест, журнал использований. Хранится одним JSON-файлом."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {"schema": "gv.dataset_registry/1", "datasets": {}}
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))

    def register(self, name: str, version: str, manifest_sha256: str, role: str, *, sealed: bool = False,
                 custodian: str | None = None, n_items: int | None = None, notes: str = "") -> None:
        if role not in SPLIT_ROLES:
            raise ValueError(f"роль {role!r}")
        if role == "independent" and not (sealed and custodian):
            raise ValueError("независимый набор должен быть запечатан и иметь назначенного хранителя данных")
        key = f"{name}@{version}"
        if key in self.data["datasets"]:
            raise ValueError(f"набор {key} уже зарегистрирован")
        self.data["datasets"][key] = {"name": name, "version": version, "manifest_sha256": manifest_sha256,
                                      "role": role, "sealed": sealed, "custodian": custodian, "n_items": n_items,
                                      "uses": [], "notes": notes}

    def record_use(self, key: str, experiment_id: str, purpose: str, candidate_sha: str | None = None) -> str:
        """Фиксирует использование. Возвращает актуальную роль набора после записи."""
        if purpose not in USE_PURPOSES:
            raise ValueError(f"назначение {purpose!r}")
        ds = self.data["datasets"][key]
        if ds["role"] == "independent":
            if purpose in ("train", "tune"):
                ds["role"] = "historical"
                ds["notes"] = (ds.get("notes", "") + " Роль понижена: использован для настройки.").strip()
            elif purpose == "eval":
                if not candidate_sha:
                    raise ValueError("оценка независимого набора требует зафиксированного sha кандидата")
                if any(u["purpose"] == "eval" and u.get("candidate_sha") == candidate_sha for u in ds["uses"]):
                    raise PermissionError("одноразовая оценка уже выполнена для этого кандидата")
        elif ds["role"] in ("train", "dev", "val") and purpose == "eval" and ds["role"] == "train":
            pass
        ds["uses"].append({"experiment_id": experiment_id, "purpose": purpose, "candidate_sha": candidate_sha,
                           "utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
        return ds["role"]

    def is_independent(self, key: str) -> bool:
        ds = self.data["datasets"][key]
        return ds["role"] == "independent" and ds["sealed"] and bool(ds["custodian"]) and not any(
            u["purpose"] in ("train", "tune") for u in ds["uses"])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
