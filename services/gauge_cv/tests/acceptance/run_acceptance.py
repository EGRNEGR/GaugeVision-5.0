"""
Запуск Master Acceptance Suite: выполняет случаи матрицы выбранных уровней и пишет ACCEPTANCE_RESULTS.json.

  python tests/acceptance/run_acceptance.py --tiers standard --out reports/next_generation/architecture/ACCEPTANCE_RESULTS.json

Статусы: PASS / FAIL / NO_EVIDENCE (цель без результатов pytest) / BLOCKED (ресурс недоступен) / NOT_RUN (уровень не выбран или протокол ручной).
Непроверяемое НЕ получает PASS. Окружение принудительно CPU (`CUDA_VISIBLE_DEVICES=""`, `GAUGEVISION_DEVICE=cpu`).
Возможности стенда сообщаются переменными `GV_ACCEPT_<NAME>=1`: camera_usb, camera_rtsp, gpu, ignition, mqtt_broker,
sealed_independent_dataset, cpu_heavy_lock. Даже при их наличии ручной протокол без автоматизации остаётся NOT_RUN.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))

from acceptance.experiments import collect_environment  # noqa: E402
from acceptance.junit_map import evaluate, parse_junit  # noqa: E402
from acceptance.matrix import AREAS, CASES, INCLUSIVE, TIERS, Case  # noqa: E402


def capability(name: str) -> bool:
    if name == "torch":
        try:
            import torch  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False
    return os.environ.get(f"GV_ACCEPT_{name.upper()}", "") in ("1", "true", "yes")


def selected_tiers(arg: str) -> set[str]:
    out: set[str] = set()
    for t in [x.strip() for x in arg.split(",") if x.strip()]:
        if t not in TIERS:
            raise SystemExit(f"неизвестный уровень {t}")
        out.update(INCLUSIVE.get(t, (t,)))
    return out


def run_pytest(cases: list[Case], logdir: Path, env: dict[str, str]) -> dict[str, dict]:
    """Один вызов pytest на все выбранные цели; результаты по узлам из junit-xml."""
    import xml.etree.ElementTree as ET

    out: dict[str, dict] = {}
    if not cases:
        return out
    junit = logdir / "pytest_junit.xml"
    log = logdir / "pytest.log"
    targets = sorted({c.target for c in cases})
    t0 = time.perf_counter()
    proc = subprocess.run([sys.executable, "-m", "pytest", *targets, "-q", f"--junitxml={junit}", "--timeout=600"],
                          cwd=ROOT, env=env, capture_output=True, text=True)
    log.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
    dur = time.perf_counter() - t0
    results = parse_junit(junit, ROOT) if junit.is_file() else {}
    for c in cases:
        r = evaluate(c.target, results)
        if r["status"] == "NO_EVIDENCE":
            r["reason"] += f" (код возврата pytest {proc.returncode}, junit {'есть' if junit.is_file() else 'отсутствует'})"
        out[c.id] = {**r, "log": str(log), "duration_s": round(dur, 1)}
    return out


def run_script(c: Case, logdir: Path, env: dict[str, str]) -> dict:
    log = logdir / f"{c.id}.log"
    t0 = time.perf_counter()
    try:
        proc = subprocess.run([sys.executable, "-B", c.target], cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=c.timeout_s)
        text = proc.stdout + "\n" + proc.stderr
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        text, rc = f"TIMEOUT {c.timeout_s}s\n{exc.stdout or ''}", -1
    log.write_text(text, encoding="utf-8", errors="replace")
    subs = re.findall(r"^\[(PASS|FAIL)\]\s+(\S+)", text, flags=re.M)
    res = {"status": "PASS" if rc == 0 else "FAIL", "exit_code": rc, "log": str(log),
           "duration_s": round(time.perf_counter() - t0, 1),
           "subcases": {name: st for st, name in subs}}
    if rc != 0 and subs and any(st == "PASS" for st, _ in subs):
        res["status"] = "FAIL"
        res["failed_subcases"] = [n for st, n in subs if st == "FAIL"]
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tiers", default="standard")
    ap.add_argument("--out", default=str(ROOT / "reports/next_generation/architecture/ACCEPTANCE_RESULTS.json"))
    ap.add_argument("--logdir", default=None)
    ap.add_argument("--only", default=None, help="список id случаев через запятую")
    args = ap.parse_args()

    tiers = selected_tiers(args.tiers)
    logdir = Path(args.logdir or (ROOT.parent / "_logs" / f"acceptance_{dt.datetime.now():%Y%m%d_%H%M%S}"))
    logdir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8"}
    only = set(args.only.split(",")) if args.only else None
    results: dict[str, dict] = {}
    runnable_pytest: list[Case] = []
    runnable_scripts: list[Case] = []
    for c in CASES:
        if only and c.id not in only:
            continue
        if c.tier not in tiers:
            results[c.id] = {"status": "NOT_RUN", "reason": f"уровень {c.tier} не выбран"}
            continue
        if c.optional and not (ROOT / c.target.partition("::")[0]).exists():
            results[c.id] = {"status": "NOT_RUN", "reason": "цель отсутствует в этой ветке (принимается в интеграции)"}
            continue
        missing = [r for r in c.requires if not capability(r)]
        if missing:
            results[c.id] = {"status": "BLOCKED", "reason": "недоступно: " + ", ".join(missing) +
                             (f". {c.notes}" if c.notes else "")}
            continue
        if c.kind == "manual":
            results[c.id] = {"status": "NOT_RUN", "reason": f"ручной протокол ({c.target}); автоматизации нет"}
            continue
        (runnable_pytest if c.kind == "pytest" else runnable_scripts).append(c)

    results.update(run_pytest(runnable_pytest, logdir, env))
    script_cache: dict[str, dict] = {}
    for c in runnable_scripts:
        if c.target not in script_cache:
            script_cache[c.target] = run_script(c, logdir, env)
        r = dict(script_cache[c.target])
        if c.subcases:  # случай отвечает только за свои подслучаи, а не за весь файл
            subs = r.get("subcases", {})
            wanted = {n: subs.get(n, "FAIL") for n in c.subcases}
            r["status"] = "PASS" if all(v == "PASS" for v in wanted.values()) else "FAIL"
            r["subcases"] = wanted
        results[c.id] = r

    by_id = {c.id: c for c in CASES}
    rows = []
    for cid, r in results.items():
        c = by_id[cid]
        rows.append({"id": cid, "area": c.area, "tier": c.tier, "kind": c.kind, "requirement": c.requirement,
                     "target": c.target, **r})
    area_status: dict[str, str] = {}
    for a in AREAS:
        sts = {r["status"] for r in rows if r["area"] == a}
        if not sts:
            area_status[a] = "NOT_RUN"
        elif "FAIL" in sts:
            area_status[a] = "FAIL"
        elif "NO_EVIDENCE" in sts:
            area_status[a] = "NO_EVIDENCE"
        elif sts == {"PASS"}:
            area_status[a] = "PASS"
        elif "PASS" in sts or "PARTIAL" in sts:
            area_status[a] = "PARTIAL"          # часть проверена, часть BLOCKED/NOT_RUN: целиком PASS нельзя
        elif "BLOCKED" in sts:
            area_status[a] = "BLOCKED"
        else:
            area_status[a] = "NOT_RUN"
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    payload = {
        "schema": "gv.acceptance_results/1",
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "tiers_requested": sorted(tiers), "command": " ".join(sys.argv),
        "environment": collect_environment(ROOT), "forced_env": {"CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu"},
        "independent_audit": False,
        "note": "Результаты получены автором изменений (chief-architect); это не независимый аудит собственных изменений.",
        "summary": counts, "area_status": area_status, "cases": rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"summary": counts, "area_status": area_status}, ensure_ascii=False))
    return 0 if counts.get("FAIL", 0) == 0 and counts.get("NO_EVIDENCE", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
