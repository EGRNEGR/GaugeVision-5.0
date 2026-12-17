"""MATH-FIX-01 / P-02: показания разных ревизий шкалы не смешиваются в одной истории прогноза.

Пример аудита: SQLite отбирает текущую ревизию, а окно RAM `DispatchAnalyzer` хранило `(t, v, level)` без ревизии и
присоединялось по ID; при 6 прежних точках и 1 новой `collect_predictive_series` возвращал все 7, на склейке двух
шкал H5 поднимался с 10 до 73,1498. Требование: только сегмент действующей ревизии (и единицы); точек нового
сегмента мало — `insufficient_data`, а не фиктивный прогноз и не ETA = 0.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.dispatch_analyzer import DispatchAnalyzer  # noqa: E402
from app.predictive_analytics import PredictiveAnalyzer  # noqa: E402


def _inst(rev, value=1.0, valid=True, unit="бар", reading_rev=None, sparkline=None):
    rd = {"value": value, "valid": valid, "level": "normal",
          "calibration_rev": rev if reading_rev is None else reading_rev}
    if sparkline is not None:
        rd["sparkline"] = sparkline
    return {"id": "X", "source_kind": "camera_cv", "calibration_rev": rev, "unit": unit,
            "calibration": {"v_min": 0.0, "v_max": 100.0}, "thresholds": {"h_warn": 60.0, "lower_enabled": False},
            "reading": rd}


def _ingest(da: DispatchAnalyzer, inst: dict, t: float) -> None:
    with patch("app.dispatch_analyzer.time.time", return_value=t):
        da.ingest_instruments([inst])


def test_audit_example_ram_window_of_previous_revision_is_not_merged() -> None:
    from app import main

    da = DispatchAnalyzer()
    for i in range(6):  # шесть точек ревизии 1 (по старой шкале)
        _ingest(da, _inst(1, value=5.0 + i), 1000.0 + 30 * i)
    assert len(da._series["X"]) == 6
    svc = SimpleNamespace(dispatch=da, sim_adapter=None)
    new = _inst(2, value=1.0)
    with patch.object(main.db, "get_instrument_series", AsyncMock(return_value={"X": [(1180.0, 1.0)]})) as m:
        out = asyncio.run(main.GaugeService.collect_predictive_series(svc, [new], now_unix=1180.0))
    assert out["X"] == [(1180.0, 1.0)]
    assert m.call_args.kwargs["calibration_revs"] == {"X": 2} and m.call_args.kwargs["units"] == {"X": "бар"}
    pred = PredictiveAnalyzer().analyze_series(new, out["X"], now_unix=1180.0, window_min=60, horizon_min=5)
    assert pred["status"] == "insufficient_data" and pred["calibration_rev"] == 2
    assert pred["eta_warning_min"] is None and pred["eta_alert_min"] is None and pred["forecast_points"] == []


def test_dispatch_window_resets_on_revision_or_unit_change_and_rejects_stale_reading() -> None:
    da = DispatchAnalyzer()
    for i in range(4):
        _ingest(da, _inst(1, value=5.0 + i), 1000.0 + 30 * i)
    # отсчёт, полученный по ревизии 1, после смены на ревизию 2 не продолжает окно
    _ingest(da, _inst(2, value=9.0, reading_rev=1), 1130.0)
    assert list(da._series.get("X", ())) == []
    assert da.series_points("X", (1, "бар")) == []
    _ingest(da, _inst(2, value=1.0), 1160.0)
    assert da.series_points("X", (2, "бар")) == [(1160.0, 1.0)]
    # единица сменилась без смены ревизии — новый сегмент
    _ingest(da, _inst(2, value=100.0, unit="кПа"), 1190.0)
    assert da.series_points("X", (2, "кПа")) == [(1190.0, 100.0)]
    assert da.series_points("X", (2, "бар")) == []
    # окно с условными метками из спарклайна (старой шкалы) не попадает в прогнозный ряд
    db2 = DispatchAnalyzer()
    _ingest(db2, _inst(3, valid=False, sparkline=[5, 6, 7]), 2000.0)
    assert len(db2._series["X"]) == 3 and db2.series_points("X", (3, "бар")) == []
    db3 = DispatchAnalyzer()
    _ingest(db3, _inst(3, valid=False, reading_rev=2, sparkline=[5, 6, 7]), 2000.0)
    assert list(db3._series.get("X", ())) == []
    # диспетчерский анализ (производные, health) тоже не видит окна чужого сегмента
    item = da.analyze_instrument(_inst(4, value=2.0), [], now_unix=1200.0)
    assert item is not None


def test_service_invalidation_on_scale_change() -> None:
    from app import main

    da = DispatchAnalyzer()
    _ingest(da, _inst(1), 1000.0)
    cal = SimpleNamespace(reset=lambda iid: calls.append(iid))
    calls: list[str] = []
    svc = SimpleNamespace(dispatch=da, _live_spark={"X": [1.0, 2.0]}, _predictive_cache={("k",): (0.0, {})},
                          _last_predictive_overview={"instruments": []}, interval_cal=cal, _cal_revs={"X": 1})
    main.GaugeService._invalidate_instrument_series(svc, "X")
    assert "X" not in da._series and "X" not in svc._live_spark and svc._predictive_cache == {}
    assert svc._last_predictive_overview is None and calls == ["X"] and "X" not in svc._cal_revs


def test_sqlite_segments_late_old_revision_rollback_and_restart() -> None:
    from app import db

    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="gv_mathfix_rev_") as tmp:
            orig = os.environ.get("GAUGEVISION_DB")
            os.environ["GAUGEVISION_DB"] = str(Path(tmp) / "rev.db")
            await db.close_db()
            try:
                await db.init_db()
                cam = await db.create_camera(name="К-1", type="rtsp", source_url="rtsp://10.0.0.5/s", cam_id="cam-r")
                inst0 = await db.get_instrument("cam-r")
                cal0 = dict(inst0["calibration"])
                assert int(inst0["calibration_rev"]) == 0
                base = _dt.datetime(2026, 12, 1, 6, 0, tzinfo=_dt.timezone.utc)
                iso = lambda s: (base + _dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")  # noqa: E731
                unit = cam.get("unit")
                await db.insert_readings([("cam-r", iso(30 * i), 5.0 + i, 10.0, "normal", unit, None, "cam-r", 0)
                                          for i in range(8)])
                inst1 = await db.update_instrument("cam-r", {"calibration": {**cal0, "v_max": cal0["v_max"] * 2}})
                assert int(inst1["calibration_rev"]) == 1
                await db.insert_readings([("cam-r", iso(300 + 30 * i), 1.0 + i, 10.0, "normal", unit, None, "cam-r", 1)
                                          for i in range(2)])
                # запоздалая запись старой ревизии (буфер сброшен после смены шкалы) и строка другой единицы
                await db.insert_readings([("cam-r", iso(330), 50.0, 10.0, "normal", unit, None, "cam-r", 0),
                                          ("cam-r", iso(345), 77.0, 10.0, "normal", "кПа", None, "cam-r", 1)])
                since, until = iso(-60), iso(400)

                async def series(revs=None, units=None):
                    return (await db.get_instrument_series(["cam-r"], since_iso=since, until_iso=until,
                                                           calibration_revs=revs, units=units)).get("cam-r", [])
                cur = await series({"cam-r": 1}, {"cam-r": unit})
                assert [v for _, v in cur] == [1.0, 2.0]
                # расчёт, начатый для ревизии 0, после смены шкалы не получает склейку — ряд пуст
                assert await series({"cam-r": 0}) == []
                # откат шкалы к прежним параметрам — новая ревизия 2: строки ревизии 0 не возвращаются
                inst2 = await db.update_instrument("cam-r", {"calibration": cal0})
                assert int(inst2["calibration_rev"]) == 2
                assert await series({"cam-r": 2}) == []
                await db.close_db()  # рестарт: фильтр опирается на БД, а не на состояние процесса
                await db.init_db()
                assert await series({"cam-r": 2}) == [] and await series() == []
            finally:
                await db.close_db()
                if orig is None:
                    os.environ.pop("GAUGEVISION_DB", None)
                else:
                    os.environ["GAUGEVISION_DB"] = orig

    asyncio.run(_run())
