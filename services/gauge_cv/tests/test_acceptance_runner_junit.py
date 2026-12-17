"""Тесты раннера приёмки: сопоставление junit-xml с целями, статусы, отрицательные случаи (нет доказательства != PASS)."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from acceptance import run_acceptance as ra  # noqa: E402
from acceptance.junit_map import evaluate, matches, node_id  # noqa: E402
from acceptance.matrix import Case  # noqa: E402

pytestmark = pytest.mark.fast

SAMPLE = '''
import pytest

class TestGroup:
    def test_ok(self):
        assert True

    @pytest.mark.parametrize("x", [1, 2])
    def test_param(self, x):
        assert x

class TestNested:
    class TestInner:
        def test_deep(self):
            assert True

def test_func_ok():
    assert True
'''
BAD = '''
class TestBad:
    def test_good(self):
        assert True

    def test_bad(self):
        assert False

def test_fail_func():
    assert 0
'''
SKIPPED = '''
import pytest

@pytest.mark.skip(reason="r")
def test_skipped():
    pass

class TestS:
    @pytest.mark.skip(reason="r")
    def test_a(self):
        pass
'''
XF = '''
import pytest

class TestX:
    @pytest.mark.xfail(reason="known", strict=True)
    def test_xf(self):
        assert False

    def test_ok(self):
        assert True

@pytest.mark.xfail(reason="known", strict=True)
def test_xpass_strict():
    assert True
'''
EMPTY = "VALUE = 1\n"
TARGETS = [
    "tests/test_sample.py",                                   # C-0
    "tests/test_sample.py::TestGroup::test_param",            # C-1
    "tests/test_sample.py::TestNested::TestInner::test_deep",  # C-2
    "tests/test_sample.py::test_func_ok",                     # C-3
    "tests/test_bad.py",                                      # C-4
    "tests/test_bad.py::TestBad::test_good",                  # C-5
    "tests/test_skipped.py",                                  # C-6
    "tests/test_xf.py",                                       # C-7
    "tests/test_xf.py::TestX::test_xf",                       # C-8
    "tests/test_empty.py",                                    # C-9
    "tests/test_sample.py::TestGroup::test_missing",          # C-10
]


def _case(cid: str, target: str) -> Case:
    return Case(id=cid, area="startup", requirement="r", tier="standard", kind="pytest", target=target)


def _project(root: Path, files: dict[str, str]) -> None:
    (root / "tests").mkdir()
    (root / "tests" / "__init__.py").write_text("")
    for name, src in files.items():
        (root / "tests" / f"{name}.py").write_text(textwrap.dedent(src), encoding="utf-8")
    (root / "log").mkdir()


def _run(root: Path, cases: list[Case]) -> dict[str, dict]:
    mp = pytest.MonkeyPatch()
    mp.setattr(ra, "ROOT", root)
    try:
        return ra.run_pytest(cases, root / "log", {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    root = tmp_path_factory.mktemp("proj")
    _project(root, {"test_sample": SAMPLE, "test_bad": BAD, "test_skipped": SKIPPED, "test_xf": XF, "test_empty": EMPTY})
    return _run(root, [_case(f"C-{i}", t) for i, t in enumerate(TARGETS)])


def test_class_based_tests_are_mapped_and_pass(results):
    assert results["C-0"]["status"] == "PASS" and results["C-0"]["tests"] == 5   # ok, 2 param, deep, func
    assert results["C-1"]["status"] == "PASS" and results["C-1"]["tests"] == 2   # параметризация
    assert results["C-2"]["status"] == "PASS" and results["C-2"]["tests"] == 1   # вложенный класс
    assert results["C-3"]["status"] == "PASS"


def test_failing_test_is_fail_and_listed(results):
    assert results["C-4"]["status"] == "FAIL"
    assert sorted(results["C-4"]["failed"]) == ["tests/test_bad.py::TestBad::test_bad", "tests/test_bad.py::test_fail_func"]
    assert results["C-5"]["status"] == "PASS"   # падение соседнего теста не задевает отдельную цель


def test_skipped_is_not_pass(results):
    assert results["C-6"]["status"] == "NOT_RUN" and results["C-6"]["skipped"] == 2


def test_xfail_is_not_pass_and_strict_xpass_is_fail(results):
    assert results["C-7"]["status"] == "FAIL"    # строгий xpass pytest записывает как failure
    assert results["C-8"]["status"] == "NOT_RUN" and results["C-8"]["xfailed"] == 1


def test_target_without_tests_is_no_evidence_not_pass(results):
    assert results["C-9"]["status"] == "NO_EVIDENCE" and results["C-9"]["tests"] == 0
    assert results["C-10"]["status"] == "NO_EVIDENCE"
    assert "нет доказательства" in results["C-10"]["reason"]


def test_collection_error_never_passes(tmp_path):
    _project(tmp_path, {"test_broken": "def test_x(:\n"})
    out = _run(tmp_path, [_case("B", "tests/test_broken.py")])
    assert out["B"]["status"] in ("FAIL", "NO_EVIDENCE")


def test_node_id_resolution_uses_real_files(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    assert node_id("tests.test_a", "test_x", tmp_path) == "tests/test_a.py::test_x"
    assert node_id("tests.test_a.TestC", "test_x[1-a]", tmp_path) == "tests/test_a.py::TestC::test_x[1-a]"
    assert node_id("tests.test_a.TestC.TestD", "t", tmp_path) == "tests/test_a.py::TestC::TestD::t"
    assert node_id("", "tests.test_a", tmp_path) == "tests.test_a"


def test_matches_rules():
    n = "tests/test_a.py::TestC::test_x[1]"
    assert matches("tests/test_a.py", n) and matches("tests/test_a.py::TestC", n)
    assert matches("tests/test_a.py::TestC::test_x", n) and matches(n, n)
    assert matches("tests/test_a.py::TestC::test_x", "tests/test_a.py::TestC::test_x [subtest 1]")
    assert not matches("tests/test_a.py::TestC::test_x", "tests/test_a.py::TestC::test_xy")
    assert not matches("tests/test_a.py", "tests/test_ab.py::t")
    assert matches("tests/industrial", "tests/industrial/test_q.py::t")
    assert not matches("tests/industrial", "tests/industrial2/t.py::t")


def test_evaluate_aggregation():
    r = {"a.py::t1": "PASS", "a.py::t2": "SKIP", "a.py::t3": "XFAIL"}
    assert evaluate("a.py", r)["status"] == "PARTIAL"
    assert evaluate("a.py", {**r, "a.py::t4": "FAIL"})["status"] == "FAIL"
    assert evaluate("a.py", {"a.py::t": "PASS"})["status"] == "PASS"
    assert evaluate("b.py", r)["status"] == "NO_EVIDENCE"


def test_real_class_based_targets_are_collected_and_match():
    """Цели SEC-YOLO-01/02 и CV-HOUGH-01 (тесты в классах) находятся по тем же идентификаторам, что в junit."""
    targets = ["tests/test_yolo_weight_integrity.py", "tests/test_yolo_weight_bypass.py",
               "tests/test_vision_hough_dispatch.py"]
    proc = subprocess.run([sys.executable, "-m", "pytest", *targets, "--collect-only", "-q", "-p", "no:cacheprovider"],
                          cwd=ROOT, capture_output=True, text=True)
    ids = [ln.strip() for ln in proc.stdout.splitlines() if "::" in ln]
    assert ids, proc.stdout[-500:]
    for t in targets:
        assert any(matches(t, i) for i in ids), t


def test_traceability_combine_no_evidence():
    from acceptance.build_traceability import combine
    assert combine(["PASS", "NO_EVIDENCE"]) == "NO_EVIDENCE" and combine(["FAIL", "NO_EVIDENCE"]) == "FAIL"
