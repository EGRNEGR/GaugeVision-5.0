"""Строит REQUIREMENTS_TRACEABILITY.csv из requirements.py и ACCEPTANCE_RESULTS.json (результат вычисляется, не вводится)."""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from acceptance.requirements import REQUIREMENTS  # noqa: E402


def combine(statuses: list[str]) -> str:
    s = set(statuses)
    if not s:
        return "NOT_RUN"
    if "FAIL" in s:
        return "FAIL"
    if "NO_EVIDENCE" in s:
        return "NO_EVIDENCE"
    if s == {"PASS"}:
        return "PASS"
    if "PASS" in s or "PARTIAL" in s:
        return "PARTIAL"
    if "BLOCKED" in s:
        return "BLOCKED"
    return "NOT_RUN"


def build(results_path: Path, out_path: Path) -> list[dict]:
    data = json.loads(results_path.read_text(encoding="utf-8"))
    st = {c["id"]: c["status"] for c in data["cases"]}
    rows = []
    for rid, req, comp, change, cases, evidence in REQUIREMENTS:
        sts = [st.get(c, "NOT_RUN") for c in cases]
        rows.append({"id": rid, "requirement": req, "component": comp, "change": change, "tests": ";".join(cases),
                     "evidence": evidence, "case_results": ";".join(f"{c}={s}" for c, s in zip(cases, sts)),
                     "result": combine(sts)})
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return rows


if __name__ == "__main__":
    root = HERE.parents[1] / "reports/next_generation/architecture"
    res = build(root / "ACCEPTANCE_RESULTS.json", root / "REQUIREMENTS_TRACEABILITY.csv")
    print({r["id"]: r["result"] for r in res})
