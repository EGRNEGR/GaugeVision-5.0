"""Автоматические маркеры уровней приёмки из tests/acceptance/matrix.py: `pytest -m fast`, `-m standard` и т. д."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from acceptance.matrix import tier_of_node  # noqa: E402


def pytest_collection_modifyitems(config, items):
    for item in items:
        tier = tier_of_node(item.nodeid.replace("\\", "/"))
        if tier is None:
            tier = "standard"  # непривязанные тесты считаются стандартными
        item.add_marker(getattr(pytest.mark, tier))
        # включение уровней: fast входит в standard и extended, standard — в extended
        if tier == "fast":
            item.add_marker(pytest.mark.standard)
            item.add_marker(pytest.mark.extended)
        elif tier == "standard":
            item.add_marker(pytest.mark.extended)
