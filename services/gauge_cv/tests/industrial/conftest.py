"""Shared setup for industrial-engineering regression tests (CPU only, isolated temp data)."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("GAUGEVISION_DEVICE", "cpu")
os.environ.setdefault("YOLO_OFFLINE", "1")
_TMP = Path(tempfile.mkdtemp(prefix="gv_ind_tests_"))
os.environ.setdefault("GAUGEVISION_DB", str(_TMP / "gv_test.db"))
