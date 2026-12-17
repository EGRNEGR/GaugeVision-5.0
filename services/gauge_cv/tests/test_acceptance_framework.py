"""Проверки каркаса приёмки (QA-01): матрица, реестры экспериментов и наборов данных, правило «непроверяемое не PASS»."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from acceptance import experiments as ex  # noqa: E402
from acceptance.matrix import AREAS, CASES, TIERS  # noqa: E402

pytestmark = pytest.mark.fast

REQUIRED_AREAS = {"startup", "cpu_mode", "cameras", "calibration", "multigauge", "cv_profiles", "history",
                  "diagnostics", "forecast", "optimization", "documents", "modbus", "mqtt", "roles", "restart",
                  "no_llm"}


def _test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_matrix_is_consistent_and_targets_exist():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids))
    assert REQUIRED_AREAS <= {c.area for c in CASES} and {c.area for c in CASES} <= set(AREAS)
    for c in CASES:
        assert c.tier in TIERS, c.id
        file_part, _, node = c.target.partition("::")
        path = ROOT / file_part
        if c.optional and not path.exists():
            continue
        assert path.exists(), f"{c.id}: нет {c.target}"
        if c.kind == "pytest" and node:
            assert node in _test_names(path), f"{c.id}: нет теста {node}"
        if c.kind == "manual":
            assert c.requires, f"{c.id}: ручной протокол без требуемого ресурса не может быть PASS"


def test_every_area_has_an_automated_case_or_is_declared_blocked():
    for area in REQUIRED_AREAS:
        cs = [c for c in CASES if c.area == area]
        assert any(c.kind != "manual" and c.tier in ("fast", "standard", "extended") for c in cs), area


def test_runner_never_passes_unverifiable_cases(tmp_path):
    out = tmp_path / "res.json"
    proc = subprocess.run([sys.executable, str(ROOT / "tests/acceptance/run_acceptance.py"), "--tiers",
                           "hardware,industrial,long,independent", "--out", str(out), "--logdir", str(tmp_path)],
                          capture_output=True, text=True, env={**__import__("os").environ, "GV_ACCEPT_X": ""})
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    hw = [r for r in data["cases"] if r["tier"] in ("hardware", "industrial", "long", "independent")]
    assert hw and all(r["status"] in ("BLOCKED", "NOT_RUN") for r in hw), [(r["id"], r["status"]) for r in hw]
    assert all(r["status"] == "NOT_RUN" for r in data["cases"] if r["tier"] in ("fast", "standard", "extended"))
    assert data["independent_audit"] is False and "не независимый аудит" in data["note"]
    assert not any(v == "PASS" for k, v in data["area_status"].items() if k in ("cameras", "cv_profiles"))


def _good_record(**over):
    rec = ex.new_record("EXP-T-001", "гипотеза", "pytest -q", baseline="base@142f540", seed=0,
                        dataset=ex.DatasetRef("ds", "1", "a" * 64, "dev"), repo=ROOT)
    rec.git_dirty = False
    rec.git_sha = rec.git_sha or "0" * 40
    for k, v in over.items():
        setattr(rec, k, v)
    return rec


def test_experiment_record_validation_rules():
    assert ex.validate(_good_record()) == []
    assert any("не чистое" in e for e in ex.validate(_good_record(git_dirty=True)))
    assert any("seed" in e for e in ex.validate(_good_record(seed=None)))
    no_manifest = _good_record(dataset=ex.DatasetRef("ds", "1", None, "dev"))
    assert any("манифеста" in e for e in ex.validate(no_manifest))
    used_independent = _good_record(dataset=ex.DatasetRef("ds", "1", "a" * 64, "independent", used_for_tuning=True))
    assert any("независимым" in e for e in ex.validate(used_independent))
    assert any("сырым результатам" in e for e in ex.validate(_good_record(status="PASS")))
    assert any("вне допустимого" in e for e in ex.validate(_good_record(status="MAYBE")))


def test_experiment_record_is_immutable_and_checksummed(tmp_path):
    model = tmp_path / "w.pt"
    model.write_bytes(b"weights")
    raw = tmp_path / "raw.json"
    raw.write_text("{}", encoding="utf-8")
    rec = _good_record(status="PASS", raw_results_path=str(raw), raw_results_sha256=ex.sha256_file(raw))
    rec.model_checksums = {"w.pt": ex.sha256_file(model)}
    path = ex.write_record(rec, tmp_path / "exp")
    assert json.loads(path.read_text(encoding="utf-8"))["model_checksums"]["w.pt"] == ex.sha256_file(model)
    with pytest.raises(FileExistsError):
        ex.write_record(rec, tmp_path / "exp")
    bad = _good_record(status="PASS")      # PASS без сырых результатов не принимается
    bad.experiment_id = "EXP-T-002"
    with pytest.raises(ValueError):
        ex.write_record(bad, tmp_path / "exp")


def test_comparability_requires_same_manifest_baseline_and_seed():
    a, b = _good_record().to_dict(), _good_record().to_dict()
    assert ex.comparability(a, b) == (True, [])
    b["dataset"]["manifest_sha256"] = "b" * 64
    ok, why = ex.comparability(a, b)
    assert not ok and "манифесты наборов различаются" in why
    b["dataset"]["manifest_sha256"], b["baseline"] = "a" * 64, "other"
    assert not ex.comparability(a, b)[0]


def test_dataset_registry_independent_rules(tmp_path):
    reg = ex.DatasetRegistry(tmp_path / "reg.json")
    with pytest.raises(ValueError):
        reg.register("ind", "1", "c" * 64, "independent")                     # не запечатан, нет хранителя
    reg.register("ind", "1", "c" * 64, "independent", sealed=True, custodian="custodian-1")
    assert reg.is_independent("ind@1")
    assert reg.record_use("ind@1", "EXP-1", "eval", candidate_sha="s1") == "independent"
    with pytest.raises(PermissionError):
        reg.record_use("ind@1", "EXP-2", "eval", candidate_sha="s1")         # одноразовая оценка
    assert reg.record_use("ind@1", "EXP-3", "eval", candidate_sha="s2") == "independent"
    assert reg.record_use("ind@1", "EXP-4", "tune") == "historical"           # использован для настройки
    assert not reg.is_independent("ind@1")
    reg.save()
    assert ex.DatasetRegistry(tmp_path / "reg.json").data["datasets"]["ind@1"]["role"] == "historical"


def test_traceability_references_existing_cases_and_computes_results(tmp_path):
    from acceptance.build_traceability import build, combine
    from acceptance.matrix import by_id
    from acceptance.requirements import REQUIREMENTS

    ids = by_id()
    for rid, _req, _comp, _chg, cases, _ev in REQUIREMENTS:
        assert cases and all(c in ids for c in cases), rid
    assert combine(["PASS", "PASS"]) == "PASS" and combine(["PASS", "BLOCKED"]) == "PARTIAL"
    assert combine(["BLOCKED"]) == "BLOCKED" and combine(["PASS", "FAIL"]) == "FAIL" and combine([]) == "NOT_RUN"
    res = tmp_path / "r.json"
    res.write_text(json.dumps({"cases": [{"id": "CON-01", "status": "PASS"}]}), encoding="utf-8")
    rows = build(res, tmp_path / "t.csv")
    by = {r["id"]: r for r in rows}
    assert by["REQ-ARC-01"]["result"] == "PASS" and by["REQ-FUN-01"]["result"] == "NOT_RUN"
