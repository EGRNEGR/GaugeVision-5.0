"""DEP-01: environment diagnostics flags the misconfigurations found by chaos scenario G."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("diagnose_env", ROOT / "scripts" / "diagnose_env.py")
diag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(diag)  # type: ignore[union-attr]


def _run_env(monkeypatch, env: dict[str, str], profile: str = "industrial"):
    for k in list(os.environ):
        if k.startswith(("GAUGEVISION_", "VISION_")) or k == "OPENCV_IO_MAX_IMAGE_PIXELS":
            monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    r = diag.Report()
    diag.check_env(r, diag._env_schema())
    diag.check_security(r, profile)
    return r


def test_schema_knows_core_and_vision_variables():
    schema = diag._env_schema()
    assert schema["GAUGEVISION_STALE_SECONDS"] == "float"
    assert schema["GAUGEVISION_SF_MAX_QUEUE_ROWS"] == "int"
    assert schema["GAUGEVISION_AUTH_REQUIRED"] == "bool"
    assert "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE" in schema
    assert schema["VISION_EXECUTOR_WORKERS"] == "int"
    assert schema["VISION_OPENCV_THREADS"] == "int"
    assert schema["VISION_TORCH_INTRA_THREADS"] == "int"
    assert schema["VISION_TORCH_INTER_THREADS"] == "int"
    assert "GAUGEVISION_MODEL_REGISTRY_SHA256" in schema


def test_broken_values_and_typos_reported(monkeypatch):
    r = _run_env(monkeypatch, {"GAUGEVISION_STALE_SECONDS": "six", "GAUGEVISION_MODBUS_PORT": "-5",
                               "GAUGEVISION_SF_MAX_QUEU_ROWS": "10", "GAUGEVISION_AUTH_REQUIRED": "0"})
    msgs = [(i["level"], i["check"], i["message"]) for i in r.items]
    assert any(l == "ERROR" and "STALE_SECONDS" in m for l, _, m in msgs)
    assert any(l == "ERROR" and "MODBUS_PORT" in m for l, _, m in msgs)
    assert any(l == "WARN" and "SF_MAX_QUEU_ROWS" in m for l, _, m in msgs)
    assert any(l == "ERROR" and c == "auth" for l, c, _ in msgs)


def test_hardened_industrial_profile_has_no_security_errors(monkeypatch):
    r = _run_env(monkeypatch, {
        "GAUGEVISION_HOST": "10.20.0.5", "GAUGEVISION_SECRET_KEY": "k" * 48,
        "GAUGEVISION_ALLOWED_STREAM_CIDRS": "10.20.0.0/16", "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE": "1",
        "OPENCV_IO_MAX_IMAGE_PIXELS": "16777216", "GAUGEVISION_AUTH_REQUIRED": "1",
    })
    assert not [i for i in r.items if i["level"] == "ERROR"], r.items


def test_malformed_and_empty_exclusive_cidrs_are_errors(monkeypatch, tmp_path):
    """ENG-NEW-01: синтаксически ошибочный и пустой allowlist при EXCLUSIVE=1 дают ERROR."""
    for profile, env in (
        ("industrial", {"GAUGEVISION_HOST": "10.20.0.5", "GAUGEVISION_SECRET_KEY": "k" * 48,
                        "OPENCV_IO_MAX_IMAGE_PIXELS": "16777216", "GAUGEVISION_AUTH_REQUIRED": "1",
                        "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE": "1",
                        "GAUGEVISION_ALLOWED_STREAM_CIDRS": "not-a-cidr, 999.999.999.999/24"}),
        ("edge", {"GAUGEVISION_HOST": "10.20.0.5", "GAUGEVISION_SECRET_KEY": "k" * 48,
                  "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE": "1", "GAUGEVISION_ALLOWED_STREAM_CIDRS": ""}),
    ):
        r = _run_env(monkeypatch, env, profile=profile)
        errs = [i for i in r.items if i["level"] == "ERROR" and i["check"] == "stream_allowlist"]
        assert errs, (profile, env, r.items)

    # CLI --strict с невалидным CIDR обязан возвращать ненулевой код возврата
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("GAUGEVISION_", "VISION_"))}
    clean_env.update({
        "GAUGEVISION_DEMO": "0", "GAUGEVISION_HOST": "10.20.0.5", "GAUGEVISION_SECRET_KEY": "k" * 48,
        "GAUGEVISION_DB": str(tmp_path / "gv.db"), "OPENCV_IO_MAX_IMAGE_PIXELS": "16777216",
        "GAUGEVISION_AUTH_REQUIRED": "1", "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE": "1",
        "GAUGEVISION_ALLOWED_STREAM_CIDRS": "not-a-cidr",
    })
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "diagnose_env.py"), "--profile", "industrial", "--strict", "--skip-device"],
        cwd=ROOT, env=clean_env, capture_output=True, text=True,
    )
    assert proc.returncode != 0


def test_vision_vars_validation_bounds_and_typo_detection(monkeypatch):
    """ER-05 / ER-06: VISION_* проверяются по типу, диапазонам и опечаткам."""
    r = _run_env(monkeypatch, {
        "GAUGEVISION_HOST": "10.20.0.5", "GAUGEVISION_SECRET_KEY": "k" * 48,
        "GAUGEVISION_ALLOWED_STREAM_CIDRS": "10.20.0.0/16", "GAUGEVISION_STREAM_CIDRS_EXCLUSIVE": "1",
        "OPENCV_IO_MAX_IMAGE_PIXELS": "16777216", "GAUGEVISION_AUTH_REQUIRED": "1",
        "VISION_EXECUTOR_WORKERS": "garbage_value",
        "VISION_OPENCV_THREADS": "1_6",
        "VISION_TORCH_INTRA_THREADS": " 4 ",
        "VISION_TORCH_INTER_THREADS": "99",
        "VISION_EXECUTR_WORKRS": "16",
    })
    errs = [i["message"] for i in r.items if i["level"] == "ERROR" and i["check"] == "env"]
    warns = [i["message"] for i in r.items if i["level"] == "WARN" and i["check"] == "env"]
    assert any("VISION_EXECUTOR_WORKERS" in m for m in errs)
    assert any("VISION_OPENCV_THREADS" in m for m in errs)
    assert any("VISION_TORCH_INTRA_THREADS" in m for m in errs)
    assert any("VISION_TORCH_INTER_THREADS" in m for m in errs)
    assert any("VISION_EXECUTR_WORKRS" in m and "VISION_EXECUTOR_WORKERS" in m for m in warns)


def test_model_registry_pin_and_windows_acl_checks(monkeypatch, tmp_path):
    """ENG-MOD-01: проверка GAUGEVISION_MODEL_REGISTRY_SHA256 и ACL каталога models/."""
    for k in list(os.environ):
        if k.startswith(("GAUGEVISION_", "VISION_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GAUGEVISION_DEMO", "0")

    # Без GAUGEVISION_MODEL_REGISTRY_SHA256 при profile=industrial -> ERROR
    r_missing = diag.Report()
    diag.check_models(r_missing, profile="industrial", strict=True)
    assert any(i["level"] == "ERROR" and i["check"] == "models_registry" for i in r_missing.items)

    # Несовпадающий pin -> ERROR
    monkeypatch.setenv("GAUGEVISION_MODEL_REGISTRY_SHA256", "0" * 64)
    r_bad = diag.Report()
    diag.check_models(r_bad, profile="industrial", strict=True)
    assert any(i["level"] == "ERROR" and i["check"] == "models_registry" for i in r_bad.items)

    # Верный pin для models/registry.json -> OK на models_registry
    reg_sha = hashlib.sha256((ROOT / "models" / "registry.json").read_bytes()).hexdigest()
    monkeypatch.setenv("GAUGEVISION_MODEL_REGISTRY_SHA256", reg_sha)
    r_ok = diag.Report()
    diag.check_models(r_ok, profile="industrial", strict=True)
    assert any(i["level"] == "OK" and i["check"] == "models_registry" for i in r_ok.items)

    # Проверка Windows ACL (с имитацией icacls: путь с пробелами + небезопасный и безопасный ACL)
    models_dir = tmp_path / "GaugeVision AI" / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "registry.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(diag.os, "name", "nt")

    def fake_icacls_bad(cmd, **_kw):
        tgt = cmd[1]
        out = (
            f"{tgt} NT AUTHORITY\\СИСТЕМА:(I)(OI)(CI)(F)\r\n"
            f"     BUILTIN\\Администраторы:(I)(OI)(CI)(F)\r\n"
            f"     BUILTIN\\Пользователи:(I)(OI)(CI)(M)\r\n"
            "Successfully processed 1 files; Failed processing 0 files\r\n"
        ).encode("oem", errors="replace")
        return SimpleNamespace(returncode=0, stdout=out, stderr=b"")

    monkeypatch.setattr(diag.subprocess, "run", fake_icacls_bad)
    r_acl_bad = diag.Report()
    diag.check_models_acl(r_acl_bad, models_dir, profile="industrial", strict=True)
    assert any(i["level"] == "ERROR" and i["check"] == "models_acl" for i in r_acl_bad.items)

    def fake_icacls_good(cmd, **_kw):
        tgt = cmd[1]
        out = (
            f"{tgt} NT AUTHORITY\\СИСТЕМА:(I)(OI)(CI)(F)\r\n"
            f"     BUILTIN\\Администраторы:(I)(OI)(CI)(F)\r\n"
            f"     BUILTIN\\Пользователи:(I)(OI)(CI)(RX)\r\n"
            f"     NT SERVICE\\GaugeVisionAI:(I)(OI)(CI)(RX)\r\n"
            "Successfully processed 1 files; Failed processing 0 files\r\n"
        ).encode("oem", errors="replace")
        return SimpleNamespace(returncode=0, stdout=out, stderr=b"")

    monkeypatch.setattr(diag.subprocess, "run", fake_icacls_good)
    r_acl_good = diag.Report()
    diag.check_models_acl(r_acl_good, models_dir, profile="industrial", strict=True)
    assert any(i["level"] == "OK" and i["check"] == "models_acl" for i in r_acl_good.items)
    assert not [i for i in r_acl_good.items if i["level"] != "OK"]


def test_env_templates_document_vision_and_registry_pin():
    for rel in (".env.example", "deploy/profiles/demo.env", "deploy/profiles/edge.env", "deploy/profiles/industrial.env"):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        for key in ("VISION_EXECUTOR_WORKERS", "VISION_OPENCV_THREADS", "VISION_TORCH_INTRA_THREADS",
                    "VISION_TORCH_INTER_THREADS", "GAUGEVISION_MODEL_REGISTRY_SHA256"):
            assert key in txt, (rel, key)
        assert "ЭКСПЕРИМЕНТАЛЬН" in txt, rel
