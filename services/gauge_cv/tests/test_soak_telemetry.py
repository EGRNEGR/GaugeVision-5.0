"""Проверки CLI и телеметрии soak-стенда (scripts/reliability/transport_soak.py, run_soak_transport.py)."""
from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
RELIABILITY_DIR = ROOT / "scripts" / "reliability"


def _load_modules():
    if str(RELIABILITY_DIR) not in sys.path:
        sys.path.insert(0, str(RELIABILITY_DIR))
    import run_soak_transport  # type: ignore
    import transport_soak  # type: ignore

    return transport_soak, run_soak_transport


def test_transport_soak_help_supports_profile_and_ffmpeg():
    proc = subprocess.run(
        [sys.executable, "-B", str(RELIABILITY_DIR / "transport_soak.py"), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--profile" in proc.stdout
    assert "--ffmpeg" in proc.stdout
    assert "precision" in proc.stdout


def test_resolve_ffmpeg_explicit_and_missing(tmp_path):
    transport_soak, _ = _load_modules()
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    assert transport_soak.resolve_ffmpeg(fake_ffmpeg, tmp_path / "missing_python.exe") == str(fake_ffmpeg.resolve())

    with pytest.raises(FileNotFoundError):
        transport_soak.resolve_ffmpeg(tmp_path / "does_not_exist.exe", tmp_path / "missing_python.exe")


def test_soak_telemetry_tracker_counts_and_stale_guard():
    _, run_soak = _load_modules()
    tracker = run_soak.SoakTelemetryTracker(stale_seconds=6.0)
    src_ids = ["cam-1"]
    inst_ids = ["cam-1", "cam-1-g2"]

    # Опрос 1: оба прибора валидны и свежи
    tracker.record_poll(
        instrument_rows=[
            {
                "id": "cam-1", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": True,
                "status": "online", "meas_state": "valid", "quality": "ok",
                "reading_age_s": 0.4, "frame_age_s": 0.2, "has_fresh_reading": True,
                "reading": {"ts": "2026-12-02T09:00:00.000+00:00", "last_valid_ts": "2026-12-02T09:00:00.000+00:00",
                            "valid": True, "value": 4.2, "level": "normal"},
            },
            {
                "id": "cam-1-g2", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": False,
                "status": "online", "meas_state": "hold", "quality": "hold",
                "reading_age_s": 1.8, "frame_age_s": 0.2, "has_fresh_reading": False,
                "reading": {"ts": "2026-12-02T09:00:00.500+00:00", "valid": False, "value": None,
                            "invalid_reason": "partial_occlusion", "level": "normal"},
            },
            # Сторонний stale-симулятор не должен считаться нарушением
            {
                "id": "sim-30", "source_id": None, "camera_id": None,
                "status": "offline", "meas_state": "no_fresh_data", "quality": "no_fresh_data",
                "reading": {"ts": "2026-12-02T08:59:00.000+00:00", "valid": False, "value": None, "level": "stale"},
            },
        ],
        stream_rows=[
            {"id": "cam-1", "status": "online", "health_status": "ONLINE", "value": 4.2, "level": "normal"},
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )

    # Опрос 2: обновление метки времени на cam-1 + честный переход cam-1-g2 в no_fresh_data и stale на stream
    tracker.record_poll(
        instrument_rows=[
            {
                "id": "cam-1", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": True,
                "status": "online", "meas_state": "valid", "quality": "ok",
                "reading_age_s": 0.6, "frame_age_s": 0.3, "has_fresh_reading": True,
                "reading": {"ts": "2026-12-02T09:00:10.000+00:00", "last_valid_ts": "2026-12-02T09:00:10.000+00:00",
                            "valid": True, "value": 4.3, "level": "normal"},
            },
            {
                "id": "cam-1-g2", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": False,
                "status": "offline", "meas_state": "no_fresh_data", "quality": "no_fresh_data",
                "reading_age_s": 11.8, "frame_age_s": 10.2, "has_fresh_reading": False,
                "reading": {"ts": "2026-12-02T09:00:00.500+00:00", "valid": True, "value": 2.1, "level": "normal"},
            },
        ],
        stream_rows=[
            {"id": "cam-1", "status": "offline", "health_status": "OFFLINE", "value": None, "level": "stale"},
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )

    summary = tracker.summary(cameras_count=1, registered_instrument_ids=inst_ids)
    assert summary["cameras_count"] == 1
    assert summary["gauges_count"] == 2
    assert summary["reading_age_s"]["count"] == 4
    assert summary["reading_age_s"]["max"] == 11.8
    assert summary["quality_status_counts"] == {
        "hold": 1,
        "no_fresh_data": 1,
        "partial_occlusion": 1,
        "valid": 2,
    }
    assert summary["unique_readings_count"] == 2
    assert summary["stale_returned_as_live_count"] == 0

    # Имитация ER-02 (stale stream отдаёт числовое value при level='normal') и stale instrument с has_fresh_reading=True
    tracker.record_poll(
        instrument_rows=[
            {
                "id": "cam-1", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": True,
                "status": "offline", "meas_state": "valid", "quality": "ok",
                "reading_age_s": 15.0, "frame_age_s": 15.0, "has_fresh_reading": True,
                "reading": {"ts": "2026-12-02T09:00:10.000+00:00", "valid": True, "value": 4.3, "level": "normal"},
            },
        ],
        stream_rows=[
            {"id": "cam-1", "status": "offline", "health_status": "OFFLINE", "value": 4.3, "level": "normal"},
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )
    bad_summary = tracker.summary(cameras_count=1, registered_instrument_ids=inst_ids)
    assert bad_summary["stale_returned_as_live_count"] == 2
    assert bad_summary["stale_returned_as_live_breakdown"] == {"instruments": 1, "architecture_streams": 1}


def test_soak_telemetry_tracker_er02_stream_schema_and_cross_poll_skew():
    _, run_soak = _load_modules()
    tracker = run_soak.SoakTelemetryTracker(stale_seconds=6.0)
    src_ids = ["cam-1"]
    inst_ids = ["cam-1"]

    # Схема ER-02: при разрыве RTSP stream отдаёт value=None, level='stale', meas_state='no_fresh_data' -> 0 нарушений
    tracker.record_poll(
        instrument_rows=[
            {
                "id": "cam-1", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": True,
                "status": "reconnecting", "meas_state": "no_fresh_data", "quality": "no_fresh_data",
                "reading_age_s": 8.0, "frame_age_s": 7.5, "has_fresh_reading": False,
                "reading": {"ts": "2026-12-02T09:00:00.000+00:00", "valid": True, "value": 4.2, "level": "normal"},
            },
        ],
        stream_rows=[
            {
                "id": "cam-1", "status": "reconnecting", "health_status": "OFFLINE",
                "value": None, "level": "stale", "meas_state": "no_fresh_data",
                "reading_age_s": 8.0, "frame_age_s": 7.5, "has_fresh_reading": False,
            },
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )

    # Рассинхрон между GET /api/architecture/streams (ещё valid) и GET /api/instruments (уже no_fresh_data)
    tracker.record_poll(
        instrument_rows=[
            {
                "id": "cam-1", "source_id": "cam-1", "camera_id": "cam-1", "is_primary": True,
                "status": "reconnecting", "meas_state": "no_fresh_data", "quality": "no_fresh_data",
                "reading_age_s": 6.6, "frame_age_s": 6.6, "has_fresh_reading": False,
                "reading": {"ts": "2026-12-02T09:00:10.000+00:00", "valid": True, "value": 4.2, "level": "normal"},
            },
        ],
        stream_rows=[
            {
                "id": "cam-1", "status": "online", "health_status": "ONLINE",
                "value": 4.2, "level": "normal", "meas_state": "valid",
                "reading_age_s": 5.9, "frame_age_s": 0.2, "has_fresh_reading": True,
            },
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )
    assert tracker.summary(1, inst_ids)["stale_returned_as_live_count"] == 0

    # Регрессия ER-02 при новой схеме: stale stream с has_fresh_reading=True или числовым value
    tracker.record_poll(
        instrument_rows=[],
        stream_rows=[
            {
                "id": "cam-1", "status": "online", "health_status": "ONLINE",
                "value": 4.2, "level": "normal", "meas_state": "no_fresh_data",
                "reading_age_s": 9.0, "frame_age_s": 0.2, "has_fresh_reading": False,
            },
        ],
        source_ids=src_ids,
        instrument_ids=inst_ids,
    )
    assert tracker.summary(1, inst_ids)["stale_returned_as_live_count"] == 1
