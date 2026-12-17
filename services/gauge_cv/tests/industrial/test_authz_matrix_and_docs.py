"""ENG-AUTH-01: проверка отключения /openapi.json и /api/docs при GAUGEVISION_DEMO=0 и полного покрытия authz_matrix.py."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
AUTHZ_PATH = ROOT / "scripts" / "industrial" / "authz_matrix.py"
_spec = importlib.util.spec_from_file_location("authz_matrix", AUTHZ_PATH)
authz = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(authz)  # type: ignore[union-attr]


def _probe_docs_in_subprocess(tmp_path: Path, env_overrides: dict[str, str]) -> dict[str, int]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GAUGEVISION_", "VISION_"))}
    env.update({
        "CUDA_VISIBLE_DEVICES": "",
        "GAUGEVISION_DEVICE": "cpu",
        "YOLO_OFFLINE": "1",
        "GAUGEVISION_AUTH_REQUIRED": "1",
        "GAUGEVISION_MODBUS_ENABLED": "0",
        "GAUGEVISION_MQTT_ENABLED": "0",
        "GAUGEVISION_DB": str(tmp_path / "gv.db"),
        "GAUGEVISION_SF_DB": str(tmp_path / "sf.db"),
        "GAUGEVISION_VIDEOS_DIR": str(tmp_path / "videos"),
        "GAUGEVISION_INCIDENTS_DIR": str(tmp_path / "incidents"),
        "GAUGEVISION_AUTO_SPECS_DIR": str(tmp_path / "auto_specs"),
    })
    env.update(env_overrides)
    code = (
        "import json; from fastapi.testclient import TestClient; from app import main as m; "
        "c = TestClient(m.app, base_url='https://testserver'); "
        "res = {p: c.get(p).status_code for p in ('/openapi.json', '/api/docs', '/api/redoc', '/docs/oauth2-redirect')}; "
        "print(json.dumps(res))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_api_docs_disabled_in_production_and_enabled_in_demo_or_override(tmp_path):
    prod_codes = _probe_docs_in_subprocess(tmp_path / "prod", {"GAUGEVISION_DEMO": "0"})
    assert prod_codes == {
        "/openapi.json": 404,
        "/api/docs": 404,
        "/api/redoc": 404,
        "/docs/oauth2-redirect": 404,
    }

    demo_codes = _probe_docs_in_subprocess(tmp_path / "demo", {"GAUGEVISION_DEMO": "1"})
    assert demo_codes["/openapi.json"] == 200
    assert demo_codes["/api/docs"] == 200
    assert demo_codes["/api/redoc"] == 404

    override_codes = _probe_docs_in_subprocess(
        tmp_path / "ovr", {"GAUGEVISION_DEMO": "0", "GAUGEVISION_ENABLE_API_DOCS": "1"},
    )
    assert override_codes["/openapi.json"] == 200
    assert override_codes["/api/docs"] == 200


def test_authz_matrix_covers_all_routes_and_fixes_oauth2_allowlist(tmp_path):
    assert ("GET", "/docs/oauth2-redirect") in authz.PUBLIC_ALLOWLIST
    assert ("GET", "/api/docs/oauth2-redirect") not in authz.PUBLIC_ALLOWLIST
    assert ("GET", "/static") in authz.PUBLIC_ALLOWLIST

    out_file = tmp_path / "matrix.json"
    proc = subprocess.run(
        [sys.executable, str(AUTHZ_PATH), "--out", str(out_file)],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["top_routes_audited"] == report["app_routes"]
    assert report["unexpected_public"] == []
    assert report["unclassified"] == []
    assert report["docs_exposed"] == []
    route_types = {row["route_type"] for row in report["matrix"]}
    assert {"APIRoute", "APIWebSocketRoute", "Mount"} <= route_types
    ws_rows = {row["path"]: row for row in report["matrix"] if row["route_type"] == "APIWebSocketRoute"}
    assert ws_rows["/ws/dashboard"]["class"] == "operator+"
    assert ws_rows["/ws/phone/{cam_id}"]["class"] == "phone_token"


def test_audit_routes_detects_unclassified_ws_and_unexpected_public_route():
    mini = FastAPI()

    @mini.get("/public-leak")
    async def public_leak():
        return {"leak": True}

    @mini.websocket("/ws/broken")
    async def ws_broken(ws):
        await ws.close(code=4401)

    with TestClient(mini) as c:
        rows, audited = authz.audit_routes(c, mini, {"operator": "t", "engineer": "t", "admin": "t"})
    assert audited == len(mini.routes)
    by_path = {r["path"]: r for r in rows}
    assert by_path["/public-leak"]["class"] == "public"
    assert by_path["/public-leak"]["public_allowed"] is False
    assert by_path["/ws/broken"]["class"] is None
    assert isinstance(JSONResponse({"ok": True}), JSONResponse)
