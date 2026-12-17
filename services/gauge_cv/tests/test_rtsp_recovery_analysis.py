"""Логика оценки восстановления RTSP приложением (scripts/reliability/rtsp_app_recovery.py) на синтетических
выборках API: отличает настоящее восстановление приложения от «фикстура снова онлайн»."""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "reliability"))

from rtsp_app_recovery import analyze, fixture_windows  # noqa: E402


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).isoformat()


def _sample(t, status, frames, reading_t, meas_state, conn="connected"):
    return {"t": t, "stream": {"status": status, "frames_total": frames, "fail_count": 0},
            "instruments": [{"id": "i1", "code": "RTSP-P1", "camera_id": "c1", "modbus_slot": 3,
                             "meas_state": meas_state, "conn_state": conn,
                             "reading": {"ts": _iso(reading_t), "valid": True, "value": 1.0}}]}


def _run(stale_during: bool, frames_resume: bool, code_after: str = "RTSP-P1"):
    samples, frames = [], 0
    for k in range(0, 120):
        t = 1000.0 + k * 0.5
        if t < 1020:  # до обрыва
            frames += 10
            samples.append(_sample(t, "online", frames, t - 0.3, "valid"))
        elif t < 1035:  # обрыв фикстуры 1020..1035
            state = "valid" if stale_during else ("hold" if t < 1026 else "no_fresh_data")
            samples.append(_sample(t, "reconnecting" if t > 1021 else "online", frames, 1019.7, state,
                                   conn="interrupted" if t > 1021 else "connected"))
        else:
            if frames_resume and t >= 1040:
                frames += 10
                samples.append(_sample(t, "online", frames, t - 0.4, "valid"))
            else:
                samples.append(_sample(t, "reconnecting", frames, 1019.7, "no_fresh_data", conn="interrupted"))
        samples[-1]["instruments"][0]["code"] = code_after if t > 1050 else "RTSP-P1"
    windows = fixture_windows("1020.000 RTSP offline; packet deliveries=5\n1035.000 RTSP online\n")
    return analyze(samples, windows, stale_s=6.0, poll_s=0.5, recovery_limit_s=10.0)


def test_real_recovery_passes_with_timings():
    rep = _run(stale_during=False, frames_resume=True)
    assert rep["pass"] and rep["cycles_n"] == 1
    c = rep["cycles"][0]
    assert c["detected_after_off_s"] == 1.5
    assert c["frames_resumed_after_on_s"] == 5.0
    assert c["first_new_measurement"]["reading_ts_after_on_s"] == 4.6
    assert c["stale_presented_as_current"] == 0


def test_fixture_back_online_without_app_frames_fails():
    rep = _run(stale_during=False, frames_resume=False)
    assert not rep["pass"]
    assert rep["cycles"][0]["frames_resumed_after_on_s"] is None


def test_stale_value_presented_as_current_fails():
    rep = _run(stale_during=True, frames_resume=True)
    assert not rep["pass"] and rep["cycles"][0]["stale_presented_as_current"] > 0


def test_identity_change_fails():
    rep = _run(stale_during=False, frames_resume=True, code_after="OTHER")
    assert not rep["pass"] and rep["identity"]["changes_observed"] > 0
