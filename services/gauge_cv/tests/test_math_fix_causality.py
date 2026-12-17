"""MATH-FIX-01 / P-01: причинность прогнозной подсистемы.

Свойство: прогноз, сформированный на момент `now`, зависит только от отсчётов с меткой t ≤ now, доступных к этому
моменту. Добавление «будущих» отсчётов (в том числе в ту же корзину усреднения, при конкурентном поступлении в
RAM или архив) не меняет ранее сформированный прогноз. Пример аудита: при одном `now` точка (now+55 с, 50) меняла
H5 с 10,0000 до 10,9167 и сдвигала начало траектории в будущее.
"""
from __future__ import annotations

import asyncio
import random
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402

NOW = 1_700_000_000.0
PAST = [(NOW + t, 5 + t / 60) for t in (-80, -64, -48, -32, -16, 0)]
VOLATILE = ("future_samples_dropped",)


def _inst(threshold: float = 9.0, value: float = 5.0) -> dict:
    return dict(id="fixture", source_kind="camera_cv", calibration=dict(v_min=0.0, v_max=100.0),
                thresholds=dict(h_warn=threshold, lower_enabled=False), reading=dict(value=value, valid=True))


def _run(pts, *, now=NOW, h=5.0, threshold=9.0, window=60.0):
    r = PredictiveAnalyzer().analyze_series(_inst(threshold), pts, now_unix=now, window_min=window, horizon_min=h)
    return {k: v for k, v in r.items() if k not in VOLATILE}


def test_audit_example_future_point_does_not_change_forecast() -> None:
    base = _run(PAST)
    assert base["forecast_at_horizon"]["yhat"] == 10.0
    for future in ([(NOW + 55, 50.0)], [(NOW + 0.5, 99.0)], [(NOW + 1e-3, -40.0), (NOW + 3600, 7.0)]):
        got = _run(PAST + future)
        assert got == base, future
        raw = PredictiveAnalyzer().analyze_series(_inst(), PAST + future, now_unix=NOW, window_min=60, horizon_min=5)
        assert raw["future_samples_dropped"] == len(future)
    # начало траектории — последний доступный отсчёт, не позже момента расчёта
    assert base["forecast_points"][0]["ts"] == "2023-11-14T22:13:20+00:00" == base["data_as_of"]


def test_point_at_now_is_available_and_eta_cap_uses_causal_span() -> None:
    # отсчёт ровно в момент расчёта доступен; будущий отсчёт не расширяет охват и предел ETA 4×охват
    with_now = _run(PAST, threshold=13.0, h=60)
    with_future = _run(PAST + [(NOW + 50.0, 5.9)], threshold=13.0, h=60)
    assert with_now == with_future
    assert with_now["actual_span_min"] == 1.33
    eta = (with_now["thresholds_eta"].get("H") or {}).get("eta_median_min")
    assert eta is None or eta <= 4 * 80 / 60 + 1e-9


def test_order_duplicates_and_bad_timestamps_do_not_matter() -> None:
    base = _run(PAST)
    rnd = random.Random(7)
    shuffled = PAST[:]
    rnd.shuffle(shuffled)
    assert _run(shuffled) == base
    junk = [(float("nan"), 1.0), (float("inf"), 2.0), (NOW - 30, float("nan")), ("bad", 1.0)]
    assert _run(shuffled + junk[:3]) == base
    # дубликаты метки усредняются: порядок поступления дублей не влияет на результат
    dup_a = PAST + [(PAST[2][0], PAST[2][1] + 0.2), (PAST[2][0], PAST[2][1] - 0.2)]
    dup_b = list(reversed(dup_a))
    assert _run(dup_a) == _run(dup_b)


def test_empty_short_and_future_only_series_are_insufficient_not_eta_zero() -> None:
    for pts in ([], PAST[:3], [(NOW + 10 * k, 50.0) for k in range(1, 20)]):
        r = _run(pts)
        assert r["status"] == "insufficient_data"
        assert r["eta_warning_min"] is None and r["eta_alert_min"] is None and r["forecast_points"] == []


def test_rolling_origin_prefix_invariance_on_irregular_series() -> None:
    """Прогноз на момент t_k по полному ряду совпадает с прогнозом по ряду, обрезанному на t_k."""
    rnd = random.Random(20261201)
    t, pts = NOW - 3000.0, []
    for _ in range(80):
        t += rnd.choice((3.0, 7.0, 15.0, 31.0, 64.0))
        pts.append((t, 20 + 0.01 * (t - NOW) + rnd.gauss(0, 0.3)))
    for k in range(10, len(pts), 7):
        origin = pts[k][0] + rnd.choice((0.0, 0.4, 2.5))
        full = _run(pts, now=origin, h=30, threshold=60.0)
        prefix = _run([p for p in pts if p[0] <= origin], now=origin, h=30, threshold=60.0)
        assert full == prefix, k


def _svc(ram: dict) -> SimpleNamespace:
    return SimpleNamespace(dispatch=SimpleNamespace(_series=ram), sim_adapter=None)


def _db_honouring_until(rows: dict):
    """Подмена архива, которая, как SQLite, отдаёт строки в [since, until]."""
    import datetime as _dt

    async def fake(ids, *, since_iso, until_iso=None, max_per_instrument=360, **kw):
        lo = _dt.datetime.fromisoformat(since_iso).timestamp()
        hi = _dt.datetime.fromisoformat(until_iso).timestamp() if until_iso else float("inf")
        return {k: [p for p in v if lo <= p[0] <= hi] for k, v in rows.items() if k in ids}
    return fake


def test_collect_series_is_as_of_before_binning_and_ignores_concurrent_arrivals() -> None:
    from app import main

    inst = dict(id="X", source_kind="camera_cv", calibration_rev=0)
    now = 1180.0
    archive = {"X": [(1000.0 + 30 * i, 5.0 + i) for i in range(6)] + [(now, 1.0)]}

    async def collect(rows, ram):
        with patch.object(main.db, "get_instrument_series", AsyncMock(side_effect=_db_honouring_until(rows))) as m:
            out = await main.GaugeService.collect_predictive_series(_svc(ram), [inst], now_unix=now)
        return out["X"], m.call_args.kwargs["until_iso"]

    base, until = asyncio.run(collect(archive, {}))
    assert until == "1970-01-01T00:19:40.000+00:00"  # ровно now, без запаса «+10 с»
    # будущий отсчёт в той же 30-секундной корзине, в архиве и в RAM (конкурентное поступление)
    late = {"X": archive["X"] + [(now + 4.0, 100.0)]}
    got_db, _ = asyncio.run(collect(late, {}))
    got_ram, _ = asyncio.run(collect(archive, {"X": [(now + 4.0, 100.0, "normal")]}))
    assert got_db == base and got_ram == base
    assert max(t for t, _ in base) <= now

    # подмена архива, игнорирующая until (ошибка формата метки), не протаскивает будущую точку
    async def leaky(ids, **kw):
        return {"X": [(now, 1.0), (now + 4.0, 100.0)]}
    with patch.object(main.db, "get_instrument_series", AsyncMock(side_effect=leaky)):
        out = asyncio.run(main.GaugeService.collect_predictive_series(_svc({}), [inst], now_unix=now))
    assert out["X"] == [(now, 1.0)]
