"""MATH-FIX-01, дополнительно к P-01/P-02 (аудит I-01, частично): калибратор интервалов остаётся выключенным по
умолчанию; при включении цель прогноза — объявленная моделью метка `ts` (t_ref + h), а наблюдение другой ревизии
шкалы ожидание не закрывает. Номинальное покрытие не является целью этого исправления."""
from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.forecast_calibration import Z95, IntervalCalibrator  # noqa: E402


def _pred(ts: str | None) -> dict:
    p = dict(h_min=5.0, yhat=0.0, lo95=-Z95, hi95=Z95)
    if ts:
        p["ts"] = ts
    return dict(status="ok", instrument_id="X", forecast_points=[p])


def test_calibration_flag_is_off_by_default() -> None:
    assert config.PREDICTIVE_INTERVAL_CALIBRATION is False


def test_target_is_model_declared_timestamp_not_service_time() -> None:
    origin = 1_700_000_000.0
    ts = "2023-11-14T22:17:20+00:00"  # t_ref + 5 мин, t_ref отстаёт от момента расчёта на 60 с
    model_target = _dt.datetime.fromisoformat(ts).timestamp()
    assert model_target == origin + 240
    c = IntervalCalibrator()
    c.register(_pred(ts), t_origin=origin)
    assert c.observe("X", model_target, 3.0) == 1  # закрывается в объявленный моделью момент
    c2 = IntervalCalibrator()
    c2.register(_pred(None), t_origin=origin)  # без метки — прежнее правило t_origin + h
    assert c2.observe("X", origin + 240, 3.0) == 0 and c2.observe("X", origin + 300, 3.0) == 1


def test_observation_of_other_revision_does_not_update() -> None:
    c = IntervalCalibrator()
    q0 = c.multiplier("X", 5)
    c.register(_pred(None), t_origin=0.0, rev=1)
    assert c.observe("X", 300.0, 50.0, rev=2) == 0
    assert c.multiplier("X", 5) == q0
