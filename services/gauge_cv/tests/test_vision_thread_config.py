"""Конфигурация потоков CV: значения по умолчанию = поведение C3, окружение читается при загрузке."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("VISION_EXECUTOR_WORKERS", "VISION_OPENCV_THREADS",
         "VISION_TORCH_INTRA_THREADS", "VISION_TORCH_INTER_THREADS")


# Герметичность: app.config читает BASE_DIR/.env; в подпроцессе файл .env «не существует».
_NO_DOTENV = ("import pathlib as _p; _o = _p.Path.is_file; "
              "_p.Path.is_file = lambda s: False if s.name == '.env' else _o(s); ")


def _run(code: str, extra: dict[str, str]) -> str:
    env = {k: v for k, v in os.environ.items() if k not in NAMES}
    env.update(extra)
    return subprocess.run([sys.executable, "-c", _NO_DOTENV + code], cwd=ROOT, env=env,
                          capture_output=True, text=True, check=True).stdout


def _config(extra: dict[str, str]) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in NAMES}
    env.update(extra)
    code = (_NO_DOTENV + "import json; from app import config as c; print(json.dumps([c.VISION_EXECUTOR_WORKERS,"
            "c.VISION_OPENCV_THREADS,c.VISION_TORCH_INTRA_THREADS,c.VISION_TORCH_INTER_THREADS]))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True,
                         text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_defaults_keep_c3_behaviour():
    assert _config({}) == [2, 0, 0, 0]


def test_environment_values_are_applied():
    got = _config({"VISION_EXECUTOR_WORKERS": "12", "VISION_OPENCV_THREADS": "2",
                   "VISION_TORCH_INTRA_THREADS": "4", "VISION_TORCH_INTER_THREADS": "1"})
    assert got == [12, 2, 4, 1]


def test_invalid_values_fall_back_to_defaults():
    got = _config({"VISION_EXECUTOR_WORKERS": "0", "VISION_OPENCV_THREADS": "abc"})
    assert got == [2, 0, 0, 0]


def test_apply_thread_config_sets_only_requested(monkeypatch):
    from app import config, vision
    calls = []
    monkeypatch.setattr(vision.cv2, "setNumThreads", lambda n: calls.append(("cv", n)))
    monkeypatch.setattr(config, "VISION_OPENCV_THREADS", 0)
    monkeypatch.setattr(config, "VISION_TORCH_INTRA_THREADS", 0)
    monkeypatch.setattr(config, "VISION_TORCH_INTER_THREADS", 0)
    vision._apply_thread_config()
    assert calls == []
    monkeypatch.setattr(config, "VISION_OPENCV_THREADS", 3)
    vision._apply_thread_config()
    assert calls == [("cv", 3)]
    info = vision.runtime_threads()
    assert info["vision_workers"] == config.VISION_EXECUTOR_WORKERS


import pytest


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad", ["abc", "", "   ", "-1", "10000", "1.5", "4 threads"])
def test_garbage_zero_negative_huge_empty_use_default(name, bad):
    default = {"VISION_EXECUTOR_WORKERS": 2}.get(name, 0)
    got = dict(zip(NAMES, _config({name: bad})))
    assert got[name] == default
    assert all(v == ({"VISION_EXECUTOR_WORKERS": 2}.get(k, 0)) for k, v in got.items())


def test_workers_upper_bound_is_32():
    assert _config({"VISION_EXECUTOR_WORKERS": "32"})[0] == 32
    assert _config({"VISION_EXECUTOR_WORKERS": "33"})[0] == 2


def test_oversubscription_warning_only_for_explicit_profile(monkeypatch, caplog):
    from app import config, vision
    monkeypatch.setattr(vision.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(vision, "runtime_threads", lambda: {"vision_workers": 16, "opencv": 1,
                                                            "torch_intra": 8, "torch_inter": 1})
    monkeypatch.setattr(config, "VISION_EXECUTOR_WORKERS", 2)
    monkeypatch.setattr(config, "VISION_TORCH_INTRA_THREADS", 0)
    with caplog.at_level("WARNING"):
        vision._warn_thread_oversubscription()
    assert not caplog.records
    monkeypatch.setattr(config, "VISION_EXECUTOR_WORKERS", 16)
    with caplog.at_level("WARNING"):
        vision._warn_thread_oversubscription()
    assert any("логических ядер" in r.getMessage() for r in caplog.records)


def test_zero_is_invalid_for_workers_but_silent_dont_change_for_others():
    code = ("from app import config as c; print(c.VISION_EXECUTOR_WORKERS, c.VISION_OPENCV_THREADS,"
            "c.VISION_TORCH_INTRA_THREADS, c.VISION_TORCH_INTER_THREADS, c._env_problems)")
    out = _run(code, {"VISION_EXECUTOR_WORKERS": "0", "VISION_OPENCV_THREADS": "0",
                      "VISION_TORCH_INTRA_THREADS": "0", "VISION_TORCH_INTER_THREADS": "0"}).strip()
    assert out.startswith("2 0 0 0 [")
    assert "VISION_EXECUTOR_WORKERS" in out
    for name in NAMES[1:]:
        assert name not in out  # явный 0 не даёт предупреждения


def test_thread_config_applied_without_yolo_weights(tmp_path):
    """Нет весов YOLO (OpenCV-fallback): профиль всё равно применяется, строка журнала пишется."""
    code = ("import logging, sys; logging.basicConfig(level=logging.INFO, stream=sys.stdout); "
            "from app import vision; assert vision._load_yolo() is None; "
            "print('RT', vision.runtime_threads())")
    out = _run(code, {"GAUGEVISION_YOLO": str(tmp_path / "nonexistent.pt"),
                      "VISION_EXECUTOR_WORKERS": "4", "VISION_TORCH_INTRA_THREADS": "1",
                      "VISION_OPENCV_THREADS": "2", "GAUGEVISION_DEVICE": "cpu"})
    assert "Потоки (YOLO не загружена)" in out
    rt = [ln for ln in out.splitlines() if ln.startswith("RT ")][-1]
    assert "'torch_intra': 1" in rt and "'opencv': 2" in rt and "'vision_workers': 4" in rt


def test_default_without_yolo_weights_still_logs_threads(tmp_path):
    code = ("import logging, sys; logging.basicConfig(level=logging.INFO, stream=sys.stdout); "
            "from app import vision; assert vision._load_yolo() is None")
    out = _run(code, {"GAUGEVISION_YOLO": str(tmp_path / "nonexistent.pt"), "GAUGEVISION_DEVICE": "cpu"})
    assert "Потоки (YOLO не загружена)" in out


def test_oversubscription_warning_when_torch_unloaded_and_workers_above_2(monkeypatch, caplog):
    from app import config, vision

    monkeypatch.setattr(vision.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(vision, "runtime_threads", lambda: {
        "vision_workers": 16, "opencv": 16, "torch_intra": None, "torch_inter": None,
    })
    monkeypatch.setattr(config, "VISION_EXECUTOR_WORKERS", 16)
    monkeypatch.setattr(config, "VISION_TORCH_INTRA_THREADS", 0)
    with caplog.at_level("WARNING"):
        vision._warn_thread_oversubscription()
    assert any("логических ядер" in r.getMessage() for r in caplog.records)


def test_missing_yolo_w16_ti0_warns_and_caps_lazy_estimators(tmp_path):
    """CVP-03: без весов YOLO + w16 + ti0 пишется WARNING, а ленивые оценщики ограничивают потоки PyTorch."""
    code = (
        "import logging, os, sys, numpy as np; "
        "logging.basicConfig(level=logging.INFO, stream=sys.stdout); "
        "from app import vision; "
        "from app.vision_engine.estimators import NeuralKeypointEstimator, NeuralSegEstimator; "
        "assert vision._load_yolo() is None; "
        "assert 'torch' not in sys.modules; "
        "img = np.zeros((160, 160, 3), np.uint8); "
        "NeuralSegEstimator().estimate(img); "
        "rt_seg = vision.runtime_threads(); "
        "NeuralKeypointEstimator().estimate(img); "
        "rt_kpt = vision.runtime_threads(); "
        "print('RT_SEG', rt_seg); "
        "print('RT_KPT', rt_kpt); "
        "cap = min(8, max(1, (os.cpu_count() or 1) // 16)); "
        "assert rt_seg['torch_intra'] == cap, rt_seg; "
        "assert rt_kpt['torch_intra'] == cap, rt_kpt"
    )
    proc = subprocess.run(
        [sys.executable, "-c", _NO_DOTENV + code],
        cwd=ROOT,
        env={
            **{k: v for k, v in os.environ.items() if k not in NAMES},
            "GAUGEVISION_YOLO": str(tmp_path / "nonexistent.pt"),
            "VISION_EXECUTOR_WORKERS": "16",
            "VISION_TORCH_INTRA_THREADS": "0",
            "GAUGEVISION_DEVICE": "cpu",
            "CUDA_VISIBLE_DEVICES": "",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    combined = proc.stdout + proc.stderr
    assert "Потоки (YOLO не загружена)" in combined
    assert "WARNING" in combined and "логических ядер" in combined
