"""Повтор исторических прогнозных проверок аудита на дереве MATH-FIX-01 (копии checks/replay_legacy.py и
checks/spot_p4_candidate.py; recount_p4.py рядом — копия checks/recount_p4.py; оригиналы аудита не меняются, исходные модули исследования только читаются).

Запуск (окружение analytics, GV_ANALYTICS_CACHE задан):
  python replay_forecast_mathfix.py legacy <дерево> <out.json>   — протокол LOCKED TEST, 82 ряда
  python replay_forecast_mathfix.py p4spot <дерево> <out.json>   — 192 origin holdout P4 против кэша
"""
import json
from pathlib import Path
import sys
import time

AUDIT = Path("C:/Users/Egoru/Documents/GaugeVision-Mathematical-Audit")
KIND, TREE, OUT = sys.argv[1], Path(sys.argv[2]).resolve(), Path(sys.argv[3])
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(TREE), str(AUDIT / "research/research/mathematical"), str(HERE), str(HERE / "audit_checks_copy")]

import numpy as np  # noqa: E402
from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402


def legacy() -> dict:
    import common
    from repro_pa_legacy import _key_metrics
    proto = common.load_legacy_protocol()
    proto.PredictiveAnalyzer = PredictiveAnalyzer
    start = time.perf_counter()
    series = common.cached_series("test", proto)
    results = proto.evaluate_series_collection(series, stress_mode="clean")
    return dict(tree=str(TREE), metrics=_key_metrics(results), n_series=len(series),
                elapsed_s=round(time.perf_counter() - start, 2))


def p4spot() -> dict:
    from recount_p4 import load
    pa = PredictiveAnalyzer()
    series, raw, _ = load("holdout")
    report = {}
    for dataset in np.unique(raw["ds"]):
        rows = np.flatnonzero(raw["valid"] & (raw["ds"] == dataset))
        subset = np.random.default_rng(8648).choice(rows, 48, replace=False)
        centers = widths = labels = 0
        for row in subset:
            s = series[raw["si"][row]]
            j = raw["origin"][row]
            t = s["ts"][j - 60:j + 1]
            y = s["values"][j - 60:j + 1]
            inst = dict(id=s["series_id"], code=s["sensor"], name=s["series_id"], short_name=s["sensor"],
                        group=s["dataset"], gauge_type=s["gauge_type"], unit=s["unit"], decimals=3,
                        source_kind="camera_cv", calibration=dict(v_min=s["v_min"], v_max=s["v_max"]),
                        thresholds=s["thresholds"], reading=dict(value=float(y[-1]), valid=True, level="normal"))
            p5, p30, p60 = [pa.analyze_series(inst, list(zip(t.tolist(), y.tolist())), window_min=65, horizon_min=h,
                                              now_unix=float(t[-1])) for h in (5, 30, 60)]
            have = {p["h_min"]: p for p in p60["forecast_points"]}
            points = [p5["forecast_at_horizon"], have[15], have[30], have[60]]
            centers += sum(int(abs(p["yhat"] - v) > 1e-8) for p, v in zip(points, raw["center"][row]))
            for p, s_cached in zip(points, raw["se"][row]):
                equivalent = max((p["hi95"] - p["lo95"]) / (2 * 1.959964), .001 * raw["scale"][row])
                widths += int(abs(equivalent - s_cached) > 1e-8)
            eta = p30["eta_warning_min"]
            alarm = bool((eta is not None and eta <= 30) or p30["breach_prob_warning_horizon"] >= .5)
            labels += int(alarm != raw["gv_warn30"][row])
        report[str(dataset)] = dict(origins=len(subset), centers_different=centers, widths_different=widths,
                                    points_evaluated=4 * len(subset), alarms_different=labels)
    return dict(tree=str(TREE), report=report)


OUT.write_text(json.dumps({"legacy": legacy, "p4spot": p4spot}[KIND](), indent=2, ensure_ascii=False, default=str),
               encoding="utf-8")
print(OUT)
