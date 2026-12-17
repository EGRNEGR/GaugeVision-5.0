"""INT-01: Ignition tag export (integrations/ignition/tags) vs the Modbus register map in code.

Static reconciliation, no Ignition needed:
  * every OPC tag of every instrument points to the register the gateway writes
    (base block idx*4, extended block 2000+idx*8), with the data type the gateway encodes
    (HRF = IEEE-754 float32 ABCD, HRUS = uint16, HRUI = uint32 hi-word first);
  * system tags match SYSTEM_BASE offsets; all tags are read-only;
  * IND-INT-001: instrument value/status tags must not present frozen registers as live data:
    when the heartbeat stops (System/DataStale) IsNoData/StatusLabel/DisplayValue must flip.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.scada_gateway import ModbusTcpGateway as G

TAGS = Path(__file__).resolve().parents[2] / "integrations" / "ignition" / "tags" / "gaugevision_tags.json"
OPC_RE = re.compile(r"^ns=1;s=\[GaugeVisionModbus\]1\.(HRF|HRUS|HRUI|HRS|HRI)(\d+)$")


def _folders(node, path=""):
    if isinstance(node, dict):
        p = f"{path}/{node.get('name', '')}"
        if node.get("tagType") == "Folder":
            yield p, node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _folders(v, p)
    elif isinstance(node, list):
        for x in node:
            yield from _folders(x, path)


@pytest.fixture(scope="module")
def tree():
    return json.loads(TAGS.read_text(encoding="utf-8"))


def _instrument_folders(tree):
    return [(p, f) for p, f in _folders(tree) if "/Instruments/" in p and any(
        t.get("name") == "RegisterIndex" for t in f.get("tags", []))]


def _tag(folder, name):
    for t in folder.get("tags", []):
        if t.get("name") == name:
            return t
    raise KeyError(name)


def _opc(tag):
    m = OPC_RE.match(tag.get("opcItemPath") or "")
    assert m, tag.get("opcItemPath")
    return m.group(1), int(m.group(2))


def test_instrument_tags_match_register_layout(tree):
    folders = _instrument_folders(tree)
    assert len(folders) == 36
    seen_idx = set()
    for path, f in folders:
        idx = int(_tag(f, "RegisterIndex")["value"])
        assert 0 <= idx < G.MAX_SLOTS and idx not in seen_idx, path
        seen_idx.add(idx)
        base, ext = idx * 4, G.EXTENDED_BASE + idx * G.EXTENDED_STRIDE
        expected = {
            "Value": ("HRF", base), "Status": ("HRUS", base + 2), "HealthRaw": ("HRUS", base + 3),
            "ReadingAgeSec": ("HRUS", ext + 0), "ConfidenceRaw": ("HRUS", ext + 1),
            "StateFlags": ("HRUS", ext + 2), "LastValidUnix": ("HRUI", ext + 3),
            "LastValidValue": ("HRF", ext + 5),
        }
        for name, exp in expected.items():
            assert _opc(_tag(f, name)) == exp, (path, name)


def test_system_tags_match_system_block(tree):
    sysf = next(f for p, f in _folders(tree) if p.endswith("/System"))
    sb = G.SYSTEM_BASE
    expected = {
        "InstrumentsTotal": ("HRUS", sb + 0), "ActiveCritical": ("HRUS", sb + 1),
        "ActiveWarning": ("HRUS", sb + 2), "StaleChannels": ("HRUS", sb + 3),
        "SfQueuePending": ("HRUS", sb + 4), "OutageFlag": ("HRUS", sb + 5),
        "Heartbeat": ("HRUS", sb + 6), "LastSyncUnix": ("HRUI", sb + 7),
        "RegisterMapVersion": ("HRUS", sb + 9), "ExtendedBaseAddr": ("HRUS", sb + 10),
        "ExtendedStride": ("HRUS", sb + 11),
    }
    for name, exp in expected.items():
        assert _opc(_tag(sysf, name)) == exp, name


def test_all_opc_tags_read_only_and_in_range(tree):
    n = 0
    for _, f in _folders(tree):
        for t in f.get("tags", []):
            if t.get("valueSource") == "opc":
                kind, addr = _opc(t)
                width = 2 if kind in ("HRF", "HRUI", "HRI") else 1
                assert addr + width <= G.MAX_REGISTERS
                assert t.get("readOnly") is True, t.get("name")
                n += 1
    assert n > 36 * 8


def test_frozen_heartbeat_invalidates_instrument_display(tree):
    """IND-INT-001: without the DataStale term, frozen registers are shown as live 'НОРМА' values."""
    for path, f in _instrument_folders(tree):
        for name in ("IsNoData", "StatusLabel", "DisplayValue"):
            expr = _tag(f, name).get("expression") or ""
            assert "GaugeVision/System/DataStale" in expr, (path, name)
