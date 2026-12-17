"""Refresh derived acceptance tables from measured evidence, preserving the historical RTMs."""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / "reports" / "comprehensive_improvement"
EVIDENCE = REPORTS / "evidence"
NEW = EVIDENCE / "acceptance_31"


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def read_matrix(name):
    with (REPORTS / f"REQUIREMENTS_TRACEABILITY_MATRIX_{name}.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        last_field = reader.fieldnames[-1]
        rows = list(reader)
        for row in rows:
            # The historical CSV contains unquoted commas in the free-text notes.
            overflow = row.pop(None, [])
            if overflow:
                row[last_field] = ",".join([row[last_field], *overflow])
        return rows


def write_rows(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def compact_soak(data):
    fields = ("commit", "profile", "device_requested", "duration_s", "samples_n", "video_sources",
              "rtsp_configured", "mqtt_enabled", "cpu_pct", "rss_mb", "db_kb", "health_api_ms", "loop_lag_ms",
              "modbus_tcp", "predictive_api", "optimizer_api", "specs_docx_api", "fault_injections_outage",
              "peak_pending_count", "outages", "server_tracebacks", "server_errors")
    short = {key: data[key] for key in fields if key in data}
    if not data:
        return short
    state = data.get("store_forward", {})
    short["store_forward"] = {key: state.get(key) for key in (
        "delivered_total", "last_seq_id", "pending_count", "evicted_total", "rejected_overflow_total", "sync_state",
    )}
    expected = set(data.get("instrument_ids", []))
    patterns = [frozenset((row["id"], row["slot"]) for row in sample["instruments"])
                for sample in data.get("samples", [])]
    short["registered_instruments"] = len(expected)
    if patterns:
        short["stable_slots_samples"] = sum(pattern == patterns[0] and len(pattern) == len(expected) for pattern in patterns)
        short["valid_observations"] = sum(row.get("valid") is True for sample in data["samples"] for row in sample["instruments"])
        short["observations"] = sum(len(sample["instruments"]) for sample in data["samples"])
        streams = defaultdict(list)
        for sample in data["samples"]:
            for row in sample["streams"]:
                streams[row["id"]].append(row)
        short["streams"] = [{
            "samples": len(rows), "online": sum(row["status"] == "online" for row in rows),
            "frames_end": rows[-1]["frames_total"], "last_fps": rows[-1]["fps"],
            "errors_end": rows[-1]["fail_count"],
        } for rows in streams.values()]
    return short


def main():
    NEW.mkdir(parents=True, exist_ok=True)
    soak_source = EVIDENCE / "acceptance_cpu_soak_60min.json"
    soak = compact_soak(load(soak_source))
    gpu = load(EVIDENCE / "acceptance_gpu_bc.json")
    regression = load(NEW / "regression_15_summary.json")
    ignition = load(NEW / "scada_final" / "ignition_recheck.json") or load(NEW / "scada" / "ignition_recheck.json")
    panel_cpu = load(NEW / "cpu_panels.json")
    panel_gpu = load(NEW / "gpu_panels.json")
    hmi = load(NEW / "hmi_verified" / "profiles_browser.json") or load(NEW / "hmi" / "profiles_browser.json")
    cv = load(NEW / "cv" / "v31_detector_comparison.json")
    igvd = load(NEW / "acceptance_31_igvd.json")
    original = read_matrix("ORIGINAL")
    note_col = "Новая приёмка 3.1"
    ev_col = "Новое доказательство"
    status_col = "Статус приёмки 3.1"
    for row in original:
        row[status_col] = row["Статус 3.1 (итог)"]
        row[note_col] = "Исторический статус 3.1. См. исходную строку."
        row[ev_col] = row["Доказательство"]
        if row["ID"] == "REQ-CV-06" and gpu.get("models"):
            row[status_col] = "PASS"
            row[note_col] = "CUDA FP32/FP16 по 24 итерации на размер и пакет. FPS модели, p99 и VRAM в протоколе."
            row[ev_col] = "evidence/acceptance_gpu_bc.json"
        if row["ID"] == "REQ-API-07" and ignition:
            row[status_col] = "PASS" if ignition.get("status") == "PASS" else "PARTIAL"
            row[note_col] = "Повторный прогон действующего локального Ignition на Balanced."
            row[ev_col] = ("evidence/acceptance_31/scada_final/ignition_recheck.json"
                           if (NEW / "scada_final" / "ignition_recheck.json").exists()
                           else "evidence/acceptance_31/scada/ignition_recheck.json")
        if row["ID"] == "REQ-CV-05" and cv:
            row[note_col] = "Ретроспективные результаты на закреплённых данных. Подтверждённая эксплуатационная выборка требуется."
            row[ev_col] = "evidence/acceptance_31/cv/v31_detector_comparison.json"
    write_rows(REPORTS / "RTM_ACCEPTANCE_75.csv", original)

    weights = load(ROOT / "reports" / "final_integration" / "evidence" / "score_final.json")["original_75"]["directions"]
    counters = defaultdict(Counter)
    for row in original:
        counters[row["Направление"]][row[status_col]] += 1
    scores = {name: weights[name]["max"] * (counts["PASS"] + .5 * counts["PARTIAL"]) / sum(counts.values())
              for name, counts in counters.items()}
    result = {
        "scope": "Composite acceptance; original requirements retain prior evidence unless specifically retested",
        "counts_75": Counter(row[status_col] for row in original),
        "points_75": round(sum(scores.values()), 4),
        "points_by_direction": scores,
        "regression": {key: regression.get(key) for key in ("commit", "passed", "total")},
        "soak_60min": soak,
        "ignition": ignition,
        "panel_grid": {"cpu_conditions": len(panel_cpu.get("panels", [])), "cuda_conditions": len(panel_gpu.get("panels", []))},
        "hmi": {"viewports": len(hmi.get("screens", [])), "mobile": hmi.get("mobile"), "issues": hmi.get("issues")},
        "cv_recheck": {"subsets": list(cv.get("subsets", {})), "igvd": bool(igvd)},
        "soak_sha256": hashlib.sha256(soak_source.read_bytes()).hexdigest() if soak_source.exists() else None,
    }
    (NEW / "acceptance_summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    extended = read_matrix("EXTENDED")
    for row in extended:
        row["new_acceptance_status"] = row["v3_1_final_1de2067"]
        row["new_evidence"] = row["evidence"]
        key = row["req_id"]
        if key == "CV31-08" and panel_cpu and panel_gpu:
            row["new_acceptance_status"] = "PARTIAL (laboratory synthetic fixture)"
            row["new_evidence"] = "evidence/acceptance_31/cpu_panels.json; evidence/acceptance_31/gpu_panels.json"
        elif key == "CV31-12" and regression:
            row["new_acceptance_status"] = "PASS" if regression["passed"] == regression["total"] else "FAIL"
            row["new_evidence"] = "evidence/acceptance_31/regression_15_summary.json"
        elif key == "CV31-13":
            row["new_acceptance_status"] = "PARTIAL" if ignition else "NOT VERIFIED"
            if ignition.get("status") == "PASS":
                row["new_acceptance_status"] = "PASS (Ignition subset); PARTIAL (19-step E2E)"
            row["new_evidence"] = next(item[ev_col] for item in original if item["ID"] == "REQ-API-07")
        elif key == "CV31-14":
            row["new_acceptance_status"] = "PARTIAL (60 min without external MQTT/RTSP)" if soak.get("duration_s", 0) >= 3600 else "NOT VERIFIED"
            row["new_evidence"] = "evidence/acceptance_cpu_soak_60min.json"
    write_rows(REPORTS / "RTM_ACCEPTANCE_EXTENDED.csv", extended)

    security = read_matrix("SECURITY")
    for row in security:
        row["new_acceptance_status"] = row["status_after"]
        row["new_evidence"] = row["evidence"]
        if row["sec_id"] in {"SEC-V31-04", "SEC-V31-08"}:
            row["new_evidence"] = "tests/test_security_hardening_v31.py; SUPPLY_CHAIN_RECHECK.md"
        elif row["sec_id"] == "SEC-V31-11":
            row["new_acceptance_status"] = "PARTIAL (published advisories); NOT VERIFIED (full scan)"
            row["new_evidence"] = "SUPPLY_CHAIN_RECHECK.md"
    write_rows(REPORTS / "RTM_ACCEPTANCE_SECURITY.csv", security)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
