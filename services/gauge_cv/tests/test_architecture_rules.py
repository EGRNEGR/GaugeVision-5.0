"""
Архитектурные правила модульного монолита (ARCH-01): проверяются по AST, без запуска приложения.

Правила закреплены в reports/next_generation/architecture/COMPONENT_OWNERSHIP.md § 3.
Известные нарушения перечислены в KNOWN_VIOLATIONS с идентификатором технического долга; новое нарушение
или исчезновение старого (устранено, но запись не снята) роняет тест, поэтому долг не растёт незаметно.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.fast

APP = Path(__file__).resolve().parent.parent / "app"


def _top(mod_path: Path) -> str:
    rel = mod_path.relative_to(APP).with_suffix("")
    return rel.parts[0]


def build_graph() -> dict[str, set[str]]:
    names = {p.relative_to(APP).with_suffix("").parts[0] for p in APP.rglob("*.py")}
    graph: dict[str, set[str]] = {n: set() for n in names}
    for p in APP.rglob("*.py"):
        src = _top(p)
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom):
                if node.level >= 1:
                    if node.module:
                        targets.append(node.module.split(".")[0])
                    else:
                        targets.extend(a.name for a in node.names)
                    # внутри подпакета `from .x` относится к самому подпакету
                    if node.level == 1 and p.parent != APP:
                        targets = [src] if node.module else targets
                elif node.module and node.module.split(".")[0] == "app":
                    parts = node.module.split(".")
                    targets.append(parts[1] if len(parts) > 1 else "")
            elif isinstance(node, ast.Import):
                targets.extend(a.name.split(".")[1] for a in node.names if a.name.startswith("app."))
            for t in targets:
                if t in names and t != src:
                    graph[src].add(t)
    return graph


GRAPH = build_graph()

# модуль -> запрещённые зависимости (прямые)
FORBIDDEN: dict[str, set[str]] = {
    "ng_contracts": {n for n in GRAPH if n != "ng_contracts"},   # контракты не знают о реализации
    "contracts": {n for n in GRAPH if n != "contracts"},
    "prediction_events": {n for n in GRAPH if n != "prediction_events"},
    "ilp_solver": {n for n in GRAPH if n != "ilp_solver"},
    "predictive_analytics": {"main", "stream_manager", "streamer", "scada_gateway", "store_forward", "vision",
                             "vision_engine", "multigauge", "multigauge_service", "autocal", "spec_generator"},
    "dispatch_analyzer": {"main", "stream_manager", "streamer", "scada_gateway", "store_forward", "vision",
                          "vision_engine", "multigauge", "multigauge_service", "autocal", "spec_generator"},
    "modernization_optimizer": {"main", "stream_manager", "streamer", "scada_gateway", "store_forward", "vision",
                                "vision_engine", "multigauge", "multigauge_service", "autocal"},
    "config": {n for n in GRAPH if n != "config"},
    "security": {n for n in GRAPH if n not in ("security", "config")},
    "db": {n for n in GRAPH if n not in ("db", "config", "security", "db_migrations")},
    "db_migrations": {n for n in GRAPH if n != "db_migrations"},
    "quality_log": {n for n in GRAPH if n not in ("quality_log", "ng_contracts")},
}

# известные нарушения: (источник, цель) -> идентификатор долга в ARCHITECTURE_AUDIT.md
KNOWN_VIOLATIONS: dict[tuple[str, str], str] = {}


def test_forbidden_dependencies_not_introduced():
    found = {(src, dst) for src, bad in FORBIDDEN.items() for dst in GRAPH.get(src, set()) & bad}
    new = found - set(KNOWN_VIOLATIONS)
    assert not new, f"новые запрещённые зависимости: {sorted(new)}"
    stale = set(KNOWN_VIOLATIONS) - found
    assert not stale, f"нарушение устранено, снимите запись из KNOWN_VIOLATIONS: {sorted(stale)}"


def test_only_known_import_cycles():
    reach: dict[str, set[str]] = {}

    def walk(n: str, seen: set[str]) -> None:
        for m in GRAPH.get(n, ()):
            if m not in seen:
                seen.add(m)
                walk(m, seen)

    for n in GRAPH:
        s: set[str] = set()
        walk(n, s)
        reach[n] = s
    cycles = {tuple(sorted((a, b))) for a in GRAPH for b in GRAPH if a < b and b in reach[a] and a in reach[b]}
    # TD-01: vision <-> vision_engine (владелец Sol, ветка read-only)
    assert cycles <= {("vision", "vision_engine")}, f"новые циклы импортов: {sorted(cycles)}"


def test_ng_contracts_is_importable_without_heavy_dependencies():
    """Контракты должны импортироваться без OpenCV/torch/ultralytics (лёгкий слой для всех веток)."""
    heavy = {"cv2", "torch", "ultralytics", "torchvision"}
    for p in (APP / "ng_contracts").glob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            assert not (set(mods) & heavy), f"{p.name} импортирует тяжёлую зависимость {mods}"
