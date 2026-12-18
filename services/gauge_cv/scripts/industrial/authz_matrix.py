"""SEC-01: authn/authz matrix of every HTTP/WebSocket/Mount route of app.main (local TestClient, synthetic data).

For each route (APIRoute, Route, APIWebSocketRoute, WebSocketRoute, Mount) the probe sends
a request with dummy path parameters as: anonymous, operator, engineer, admin. It records the
status codes and classifies the route:
  public      — anonymous gets something other than 401/403 (expected only for the allowlist);
  operator+ / engineer+ / admin — the lowest role that is not answered with 401/403;
  phone_token — WebSocket endpoint requiring a dedicated per-camera phone token.
  device_token — ESP32 frame endpoint requiring X-Device-Token.
Output: JSON to stdout (or --out file). Never touches real DBs: GAUGEVISION_DB -> temp dir.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

STREAMING = {"/api/cameras/{cam_id}/mjpeg", "/api/events/stream"}

PUBLIC_ALLOWLIST = {
    ("GET", "/"), ("GET", "/index.html"), ("GET", "/capture"), ("GET", "/capture.html"),
    ("GET", "/favicon.ico"), ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"),
    ("GET", "/api/auth/me"), ("GET", "/api/meta"), ("GET", "/api/health"), ("GET", "/api/cert.pem"),
    ("GET", "/api/docs"), ("GET", "/openapi.json"), ("GET", "/docs/oauth2-redirect"),
    ("GET", "/static"),
}


def _env() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="gv_authz_"))
    os.environ.update({
        "GAUGEVISION_DB": str(tmp / "gv.db"), "GAUGEVISION_DEMO": "0", "GAUGEVISION_AUTH_REQUIRED": "1",
        "CUDA_VISIBLE_DEVICES": "", "GAUGEVISION_DEVICE": "cpu", "YOLO_OFFLINE": "1",
        "GAUGEVISION_MODBUS_ENABLED": "0", "GAUGEVISION_MQTT_ENABLED": "0",
        "GAUGEVISION_ESP32_DEVICE_TOKEN": secrets.token_hex(32),
        "GAUGEVISION_ADMIN_PASS": "t-admin-9f3k", "GAUGEVISION_ENGINEER_PASS": "t-eng-7d2q",
        "GAUGEVISION_OPERATOR_PASS": "t-op-5m1z", "GAUGEVISION_ALLOW_FAULT_INJECTION": "0",
    })
    return tmp


def _probe_http(c: Any, method: str, raw_path: str, route_type: str, tokens: dict[str, str]) -> dict[str, Any]:
    path = re.sub(r"\{[^}]+\}", "nonexistent-0", raw_path)
    rec: dict[str, Any] = {"method": method, "path": raw_path, "route_type": route_type}
    for who in ("anonymous", "operator", "engineer", "admin"):
        if who != "anonymous" and raw_path == "/api/auth/logout":
            rec[who] = "skipped"  # would revoke the probe's own session
            continue
        if who != "anonymous" and raw_path in STREAMING:
            rec[who] = "stream"  # endless MJPEG/SSE body; anonymous 401 is still checked
            continue
        hdr = {} if who == "anonymous" else {"Authorization": f"Bearer {tokens[who]}"}
        try:
            # empty JSON body: validation (422) comes after auth dependencies in FastAPI
            r = c.request(method, path, headers=hdr, json={} if method in ("POST", "PUT", "PATCH") else None)
            rec[who] = r.status_code
        except Exception as exc:  # pragma: no cover - diagnostic only
            rec[who] = f"exc:{type(exc).__name__}"
    if isinstance(rec["anonymous"], int) and rec["anonymous"] not in (401, 403):
        rec["class"] = "public"
    elif rec["anonymous"] in (401, 403) and raw_path in STREAMING:
        rec["class"] = "stream"
    elif (method, raw_path) == ("POST", "/api/v1/edge/esp32/frame"):
        # An authenticated empty frame must reach image validation, never ingestion.
        token = os.environ.get("GAUGEVISION_ESP32_DEVICE_TOKEN", "")
        rec["invalid_device"] = c.post(path, headers={"X-Device-Token": "invalid"}).status_code
        rec["device"] = c.post(path, headers={"X-Device-Token": token}).status_code
        denied = all(rec[who] == 401 for who in ("anonymous", "operator", "engineer", "admin", "invalid_device"))
        rec["class"] = "device_token" if token and denied and rec["device"] == 400 else None
    elif rec["anonymous"] in (401, 403):
        rec["class"] = next(
            (
                f"{w}+" if w != "admin" else "admin"
                for w in ("operator", "engineer", "admin")
                if isinstance(rec[w], int) and rec[w] not in (401, 403)
            ),
            None,
        )
    else:
        rec["class"] = None
    rec["public_allowed"] = (method, raw_path) in PUBLIC_ALLOWLIST
    return rec


def _probe_ws(c: Any, raw_path: str, route_type: str, tokens: dict[str, str]) -> dict[str, Any]:
    from starlette.websockets import WebSocketDisconnect

    path = re.sub(r"\{[^}]+\}", "nonexistent-0", raw_path)
    rec: dict[str, Any] = {"method": "WS", "path": raw_path, "route_type": route_type}
    for who in ("anonymous", "operator", "engineer", "admin"):
        ws_path = path if who == "anonymous" else f"{path}?token={tokens[who]}"
        try:
            with c.websocket_connect(ws_path):
                rec[who] = "accepted"
        except WebSocketDisconnect as exc:
            rec[who] = f"disconnect:{exc.code}"
        except Exception as exc:  # pragma: no cover - diagnostic only
            rec[who] = f"exc:{type(exc).__name__}"
    if rec["anonymous"] == "accepted":
        rec["class"] = "public"
    elif rec["operator"] == "accepted":
        rec["class"] = "operator+"
    elif rec["engineer"] == "accepted":
        rec["class"] = "engineer+"
    elif rec["admin"] == "accepted":
        rec["class"] = "admin"
    elif raw_path == "/ws/phone/{cam_id}" and all(
        rec[who] == "disconnect:4401" for who in ("anonymous", "operator", "engineer", "admin")
    ):
        rec["class"] = "phone_token"
    else:
        rec["class"] = None
    rec["public_allowed"] = ("WS", raw_path) in PUBLIC_ALLOWLIST
    return rec


def _mount_probe_target(mount: Any) -> str:
    app_dir = getattr(getattr(mount, "app", None), "directory", None)
    if app_dir:
        d = Path(app_dir)
        if d.is_dir():
            for child in sorted(d.rglob("*")):
                if child.is_file():
                    return child.relative_to(d).as_posix()
    return "nonexistent-0"


def audit_routes(c: Any, app_obj: Any, tokens: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
    from fastapi.routing import APIRoute, APIWebSocketRoute
    from starlette.routing import Mount, Route, WebSocketRoute

    rows: list[dict[str, Any]] = []
    top_routes_audited = 0

    def _walk(routes: list[Any], prefix: str = "", *, is_top: bool = False) -> None:
        nonlocal top_routes_audited
        for route in routes:
            if is_top:
                top_routes_audited += 1
            if isinstance(route, (APIRoute, Route)):
                raw_path = f"{prefix}{route.path}"
                methods = sorted((route.methods or {"GET"}) - {"HEAD", "OPTIONS"})
                if not methods:
                    rows.append({
                        "method": "NONE",
                        "path": raw_path,
                        "route_type": type(route).__name__,
                        "class": None,
                        "public_allowed": False,
                    })
                    continue
                for method in methods:
                    rows.append(_probe_http(c, method, raw_path, type(route).__name__, tokens))
            elif isinstance(route, (APIWebSocketRoute, WebSocketRoute)):
                rows.append(_probe_ws(c, f"{prefix}{route.path}", type(route).__name__, tokens))
            elif isinstance(route, Mount):
                sub_routes = getattr(route, "routes", None)
                if sub_routes:
                    _walk(list(sub_routes), prefix=f"{prefix}{route.path}", is_top=False)
                else:
                    mount_path = f"{prefix}{route.path}"
                    probe_sub = _mount_probe_target(route)
                    probe_url = f"{mount_path.rstrip('/')}/{probe_sub.lstrip('/')}"
                    rec = _probe_http(c, "GET", probe_url, type(route).__name__, tokens)
                    rec["path"] = mount_path
                    rec["probe_path"] = probe_url
                    rec["public_allowed"] = ("GET", mount_path) in PUBLIC_ALLOWLIST
                    rows.append(rec)
            else:
                rows.append({
                    "method": "UNKNOWN",
                    "path": f"{prefix}{getattr(route, 'path', repr(route))}",
                    "route_type": type(route).__name__,
                    "class": None,
                    "public_allowed": False,
                })

    _walk(list(app_obj.routes), is_top=True)
    return rows, top_routes_audited


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    a = ap.parse_args()
    _env()
    from fastapi.testclient import TestClient

    from app import main as m

    creds = {"operator": ("operator", "t-op-5m1z"), "engineer": ("engineer", "t-eng-7d2q"),
             "admin": ("admin", "t-admin-9f3k")}
    with TestClient(m.app, base_url="https://testserver") as c:
        tokens = {}
        for role, (u, p) in creds.items():
            r = c.post("/api/auth/login", json={"username": u, "password": p})
            assert r.status_code == 200, (role, r.status_code, r.text[:200])
            tokens[role] = r.json()["token"]
        c.cookies.clear()
        rows, top_routes_audited = audit_routes(c, m.app, tokens)
        docs_exposed: list[dict[str, Any]] = []
        if os.environ.get("GAUGEVISION_DEMO", "0") == "0" and os.environ.get("GAUGEVISION_ENABLE_API_DOCS", "") != "1":
            for doc_path in ("/openapi.json", "/api/docs", "/docs/oauth2-redirect"):
                st = c.get(doc_path).status_code
                if st not in (401, 404):
                    docs_exposed.append({"path": doc_path, "status": st})

    unexpected_public = [r for r in rows if r["class"] == "public" and not r["public_allowed"]]
    unclassified = [r for r in rows if not r.get("class")]
    coverage_gap = top_routes_audited != len(m.app.routes)
    out = {
        "routes": len(rows),
        "app_routes": len(m.app.routes),
        "top_routes_audited": top_routes_audited,
        "unexpected_public": unexpected_public,
        "unclassified": unclassified,
        "docs_exposed": docs_exposed,
        "matrix": rows,
    }
    txt = json.dumps(out, ensure_ascii=False, indent=1)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")
    print(json.dumps({
        "routes": len(rows),
        "app_routes": len(m.app.routes),
        "unexpected_public": len(unexpected_public),
        "unclassified": len(unclassified),
        "docs_exposed": len(docs_exposed),
    }))
    for r in unexpected_public:
        print("UNEXPECTED_PUBLIC", r["method"], r["path"], r["anonymous"])
    for r in unclassified:
        print("UNCLASSIFIED", r["method"], r["path"], r["route_type"])
    for d in docs_exposed:
        print("DOCS_EXPOSED", d["path"], d["status"])
    if unexpected_public or unclassified or docs_exposed or coverage_gap:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
