"""ENG-MOD-01: строгий режим целостности реестра моделей (GAUGEVISION_DEMO=0 + GAUGEVISION_STRICT_MODEL_INTEGRITY=1)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.vision_engine.registry import BUILTIN_SHA256_PINS, ModelRegistry


def _write_manifest(root: Path, entries: list[dict]) -> Path:
    manifest = root / "registry.json"
    manifest.write_text(
        json.dumps({"schema": "gv.model_registry/1", "models": entries}),
        encoding="utf-8",
    )
    return manifest


def test_strict_industrial_mode_requires_manifest_sha256_and_blocks_unpinned_model(tmp_path, monkeypatch):
    weights = tmp_path / "custom_new.pt"
    weights.write_bytes(b"custom-model-payload")
    sha = hashlib.sha256(weights.read_bytes()).hexdigest()
    manifest = _write_manifest(tmp_path, [{
        "model_id": "new_unpinned_model",
        "architecture": "TestNet",
        "task": "needle_seg",
        "version": "1.0",
        "filename": "custom_new.pt",
        "format": "pt",
        "sha256": sha,
    }])

    monkeypatch.setenv("GAUGEVISION_DEMO", "0")
    monkeypatch.setenv("GAUGEVISION_STRICT_MODEL_INTEGRITY", "1")
    monkeypatch.delenv("GAUGEVISION_MODEL_REGISTRY_SHA256", raising=False)

    # Без GAUGEVISION_MODEL_REGISTRY_SHA256 -> fail closed (новый model_id отклонён)
    reg_no_pin = ModelRegistry(models_dir=tmp_path, manifest_path=manifest)
    assert reg_no_pin.list_models() == []
    blob, err = reg_no_pin.verify_and_read("new_unpinned_model")
    assert blob is None and err == "model_not_registered:new_unpinned_model"

    # Несовпадающий / битый pin -> fail closed
    for bad_pin in ("0" * 64, "not-a-sha256"):
        monkeypatch.setenv("GAUGEVISION_MODEL_REGISTRY_SHA256", bad_pin)
        reg_bad = ModelRegistry(models_dir=tmp_path, manifest_path=manifest)
        assert reg_bad.list_models() == []
        assert reg_bad.verify_and_read("new_unpinned_model")[0] is None

    # Совпадающий pin -> модель загружается, а штатный builtin pin всё равно остаётся принудительным
    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setenv("GAUGEVISION_MODEL_REGISTRY_SHA256", manifest_sha)
    reg_ok = ModelRegistry(models_dir=tmp_path, manifest_path=manifest)
    data, err = reg_ok.verify_and_read("new_unpinned_model")
    assert data == b"custom-model-payload" and err is None

    # Даже при подписанном манифесте подмена штатного builtin model_id блокируется BUILTIN_SHA256_PINS
    tampered = tmp_path / "needle_seg_v31.pt"
    tampered.write_bytes(b"tampered-builtin")
    tampered_sha = hashlib.sha256(tampered.read_bytes()).hexdigest()
    assert tampered_sha != BUILTIN_SHA256_PINS["needle_seg_v31_pt"]
    manifest_builtin = _write_manifest(tmp_path, [{
        "model_id": "needle_seg_v31_pt",
        "architecture": "TestNet",
        "task": "needle_seg",
        "version": "1.0",
        "filename": "needle_seg_v31.pt",
        "format": "pt",
        "sha256": tampered_sha,
    }])
    monkeypatch.setenv("GAUGEVISION_MODEL_REGISTRY_SHA256", hashlib.sha256(manifest_builtin.read_bytes()).hexdigest())
    reg_builtin = ModelRegistry(models_dir=tmp_path, manifest_path=manifest_builtin)
    assert reg_builtin.verify_and_read("needle_seg_v31_pt") == (None, "model_sha256_missing:needle_seg_v31_pt")


def test_demo_mode_keeps_backward_compatibility_without_manifest_pin(tmp_path, monkeypatch):
    weights = tmp_path / "demo_custom.pt"
    weights.write_bytes(b"demo-weights")
    sha = hashlib.sha256(weights.read_bytes()).hexdigest()
    manifest = _write_manifest(tmp_path, [{
        "model_id": "demo_custom",
        "architecture": "TestNet",
        "task": "needle_seg",
        "version": "1.0",
        "filename": "demo_custom.pt",
        "format": "pt",
        "sha256": sha,
    }])

    monkeypatch.setenv("GAUGEVISION_DEMO", "1")
    monkeypatch.setenv("GAUGEVISION_STRICT_MODEL_INTEGRITY", "1")
    monkeypatch.delenv("GAUGEVISION_MODEL_REGISTRY_SHA256", raising=False)

    reg = ModelRegistry(models_dir=tmp_path, manifest_path=manifest)
    data, err = reg.verify_and_read("demo_custom")
    assert data == b"demo-weights" and err is None
