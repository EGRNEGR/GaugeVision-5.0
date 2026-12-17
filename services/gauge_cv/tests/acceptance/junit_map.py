"""Сопоставление результатов pytest (junit-xml) с целями случаев приёмки.

Правила (непроверенное не получает PASS):
  * идентификатор узла строится из classname с учётом классов: ``tests.test_x.TestC`` -> ``tests/test_x.py::TestC``;
    граница «модуль/класс» определяется по реально существующему файлу, а не заменой всех точек на «/»;
  * параметризованные случаи (``name[param]``) и подслучаи (``name [msg]``) относятся к цели ``...::name``;
  * статусы узла: PASS, FAIL (failure/error), XFAIL (ожидаемое падение), SKIP (пропущен);
  * итог по цели: FAIL > NO_EVIDENCE > PASS/PARTIAL/NOT_RUN; цель без собранных тестов даёт NO_EVIDENCE, а не PASS.
Строгий XPASS pytest записывает как failure (FAIL); нестрогий XPASS в junit неотличим от PASS.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

PASS, FAIL, SKIP, XFAIL = "PASS", "FAIL", "SKIP", "XFAIL"


def node_id(classname: str, name: str, root: Path) -> str:
    """Идентификатор узла pytest из атрибутов junit testcase."""
    parts = [p for p in classname.split(".") if p]
    for i in range(len(parts), 0, -1):
        rel = "/".join(parts[:i]) + ".py"
        if (root / rel).is_file():
            return "::".join([rel, *parts[i:], name])
    if not parts:  # ошибка сбора модуля: name содержит путь/модуль
        return name.replace("\\", "/")
    return "/".join(parts) + ".py::" + name  # файл не найден: прежнее поведение, узел не совпадёт с целью


def case_status(tc: ET.Element) -> str:
    if tc.find("failure") is not None or tc.find("error") is not None:
        return FAIL
    sk = tc.find("skipped")
    if sk is not None:
        if sk.get("type") == "pytest.xfail" or str(sk.get("message", "")).startswith(("xfail", "expected failure")):
            return XFAIL
        return SKIP
    return PASS


def parse_junit(path: Path, root: Path) -> dict[str, str]:
    """node_id -> худший статус среди записей с этим идентификатором."""
    order = {PASS: 0, XFAIL: 1, SKIP: 2, FAIL: 3}
    out: dict[str, str] = {}
    for tc in ET.parse(path).getroot().iter("testcase"):
        nid = node_id(tc.get("classname", ""), tc.get("name", ""), root)
        st = case_status(tc)
        if nid not in out or order[st] > order[out[nid]]:
            out[nid] = st
    return out


def matches(target: str, node: str) -> bool:
    target = target.replace("\\", "/").rstrip("/")
    if node == target:
        return True
    if "::" not in target and not target.endswith(".py"):
        return node.startswith(target + "/")
    return node.startswith((target + "::", target + "[", target + " ["))


def evaluate(target: str, results: dict[str, str]) -> dict:
    nodes = sorted(n for n in results if matches(target, n))
    if not nodes:
        return {"status": "NO_EVIDENCE", "reason": "нет доказательства: pytest не вернул ни одного результата для цели",
                "tests": 0}
    sts = [results[n] for n in nodes]
    counts = {s: sts.count(s) for s in (PASS, FAIL, SKIP, XFAIL)}
    if counts[FAIL]:
        status = "FAIL"
    elif counts[PASS] and not (counts[SKIP] or counts[XFAIL]):
        status = "PASS"
    elif counts[PASS]:
        status = "PARTIAL"
    else:
        status = "NOT_RUN"
    return {"status": status, "tests": len(nodes), "passed": counts[PASS], "skipped": counts[SKIP],
            "xfailed": counts[XFAIL], "failed": [n for n in nodes if results[n] == FAIL]}
