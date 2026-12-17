"""
Строит фикстуру «БД, созданная кодом GaugeVision AI 3.1» (baseline 142f540) из исходников 3.1.

Фикстура создаётся НАСТОЯЩИМ кодом 3.1 (`app/db.py` baseline), а не воспроизводит схему вручную: так проверяется
миграция именно с того, что 3.1 записывает на диск. Данные синтетические (не снятые на объекте): три источника,
дополнительный прибор Multi-Gauge, перекалибровка, кратковременное превышение уставки, события и паспорт.

Запуск (только для пересоздания фикстуры; тесты используют готовый файл):
  git -c safe.directory=* archive 142f540 app | tar -x -C <каталог-baseline>
  python tests/fixtures/build_db31_fixture.py <каталог-baseline> <выходной.db>
Результат детерминирован с точностью до UUID идентификаторов; SHA-256 записывается в README фикстуры.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
from pathlib import Path

baseline, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
sys.path.insert(0, str(baseline))
os.environ["GAUGEVISION_DB"] = str(out)
os.environ["GAUGEVISION_DEMO"] = "0"
if out.exists():
    raise SystemExit(f"{out} уже существует; удалите вручную, фикстура не перезаписывается")
out.parent.mkdir(parents=True, exist_ok=True)

from app import db  # noqa: E402  (это baseline 3.1)

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 8, 1, 0, 0, 0, tzinfo=UTC)   # фиксированный «сегодня» фикстуры


def iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="milliseconds")


async def main() -> None:
    await db.init_db()
    cam_a = await db.create_camera(name="Манометр К-1", type="phone_ws", gauge_type="pressure", unit="МПа",
                                   calibration={"v_min": 0.0, "v_max": 16.0, "theta_min": 135.0, "theta_max": 45.0,
                                                "direction": "cw"},
                                   thresholds={"h_warn": 12.0, "hh_alert": 14.0}, cam_id="cam-a")
    cam_b = await db.create_camera(name="Термометр Т-2", type="device", gauge_type="temperature", unit="°C",
                                   calibration={"v_min": 0.0, "v_max": 600.0}, thresholds={"h_warn": 555.0},
                                   cam_id="cam-b")
    await db.create_camera(name="Тягонапоромер", type="video_file", gauge_type="draft", unit="Па", cam_id="cam-c")
    await db.create_instrument(source_id="cam-a", name="Второй манометр щита", roi={"cx": 0.7, "cy": 0.5, "r": 0.2},
                               instrument_id="inst-a2", unit="МПа",
                               calibration={"v_min": 0.0, "v_max": 10.0}, thresholds={"hh_alert": 9.0})

    rows = []
    # cam-a: 120 суток по одному отсчёту в час + кратковременное превышение HH в одну минуту на 100-е сутки
    for h in range(0, 120 * 24):
        t = T0 - dt.timedelta(hours=h)
        v = 8.0 + 0.5 * ((h % 24) / 24.0)
        rows.append(("cam-a", iso(t), v, 90.0 + (h % 7), "normal", "МПа", None, "cam-a", 0))
    spike = T0 - dt.timedelta(days=100, hours=3)
    for k in range(6):
        rows.append(("cam-a", iso(spike + dt.timedelta(seconds=10 * k)), 14.6, 40.0, "alert", "МПа", None, "cam-a", 0))
    # cam-b: перекалибровка на 30-е сутки (ревизия 0 → 1), отсчёты по обе стороны
    for h in range(0, 60 * 24, 2):
        t = T0 - dt.timedelta(hours=h)
        rev = 1 if t >= T0 - dt.timedelta(days=30) else 0
        rows.append(("cam-b", iso(t), 480.0 + (h % 50), 100.0, "normal", "°C", None, "cam-b", rev))
    # дополнительный прибор
    for h in range(0, 10 * 24):
        t = T0 - dt.timedelta(hours=h)
        rows.append(("cam-a", iso(t), 5.0 + (h % 5) * 0.1, 60.0, "normal", "МПа", None, "inst-a2", 0))
    await db.insert_readings(rows)
    await db.update_instrument("cam-b", {"calibration": {"v_min": 0.0, "v_max": 650.0, "theta_min": 135.0,
                                                           "theta_max": 45.0, "direction": "cw"}})
    await db.save_event({"id": 1, "ts": iso(T0 - dt.timedelta(days=100, hours=3)), "kind": "alarm", "cam_id": "cam-a",
                         "cam_name": "Манометр К-1", "level": "alert", "prev_level": "normal", "value": 14.6,
                         "unit": "МПа", "setpoint": "HH", "setpoint_value": 14.0, "text": "", "has_frame": False,
                         "acked": True, "acked_ts": None, "acked_by": "operator", "ref_event_id": None,
                         "ref_ts": None, "ref_level": None, "duration_s": 60.0, "instrument_id": "cam-a",
                         "source_id": "cam-a"})
    await db.close_db()


asyncio.run(main())
print("fixture:", out, out.stat().st_size, "bytes")
