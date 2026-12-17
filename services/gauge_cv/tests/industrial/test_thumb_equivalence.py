"""PERF-01 / IND-PERF-001: the fast motion thumbnail must not change wake-up decisions.

Compares THUMB_MODE "exact" (previous INTER_AREA of the full frame) with "fast"
(INTER_NEAREST grid 3x + integer INTER_AREA) on distinct synthetic gauge frames with
sensor noise: needle moves of 0.5..30 % of scale, signal faults (scene changes) and
noise-only sequences at four resolutions. Every decision must be identical.
FrameQualityAnalyzer.analyze() deliberately stays on the exact path (see stream_manager).
"""
from __future__ import annotations

import numpy as np
import pytest

from app import stream_manager as sm

RES = [(640, 480), (1280, 720), (1920, 1080), (2560, 1440)]


def _render(value, w, h, rng, fault=None):
    f = sm.render_gauge_frame(code="P", name="p", unit="MPa", value=value, v_min=0.0, v_max=16.0, width=w, height=h)
    f = np.clip(f.astype(np.int16) + rng.integers(-3, 4, f.shape, dtype=np.int16), 0, 255).astype(np.uint8)
    return sm.apply_signal_fault(f, fault)


def _sequence(w, h, seed):
    rng = np.random.default_rng(seed)
    seq, v = [], float(rng.uniform(2, 14))
    for _ in range(6):
        seq.append(_render(v, w, h, rng))
    for jump_pct in (0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0):
        v = (v + 16.0 * jump_pct / 100.0) % 16.0
        seq += [_render(v, w, h, rng), _render(v, w, h, rng)]
    for fault in ("low_light", None, "partial_occlusion", None, "glare", None, "steam", None):
        seq.append(_render(v, w, h, rng, fault))
    return seq


def _decisions(mode, seq, monkeypatch):
    monkeypatch.setattr(sm, "THUMB_MODE", mode)
    ad = sm.AdaptiveFpsController()
    return [ad.check_motion_wakeup(f) for f in seq]


@pytest.mark.parametrize("w,h", RES)
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_motion_wakeup_decisions_identical(w, h, seed, monkeypatch):
    seq = _sequence(w, h, seed)
    ex = _decisions("exact", seq, monkeypatch)
    fa = _decisions("fast", seq, monkeypatch)
    assert ex == fa
    assert not any(fa[:6]), "sensor noise must not wake the channel"
    assert any(fa[-8:]), "a scene change (light/occlusion) must wake the channel"


def test_quality_analyzer_not_affected_by_thumb_mode(monkeypatch):
    rng = np.random.default_rng(5)
    frames = [_render(5.0, 1280, 720, rng, "steam") for _ in range(4)]
    out = {}
    for mode in ("exact", "fast"):
        monkeypatch.setattr(sm, "THUMB_MODE", mode)
        qa = sm.FrameQualityAnalyzer()
        out[mode] = [{k: v for k, v in qa.analyze(f).to_dict().items() if k != "updated_at"} for f in frames]
    assert out["exact"] == out["fast"]
