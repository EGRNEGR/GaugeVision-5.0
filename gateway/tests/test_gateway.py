import json
import sqlite3
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from gateway.config import Settings
from gateway.main import create_app
from gateway.mqtt import dispatch_message


AUTH = "/api/v1/auth"
INCIDENTS = "/api/v1/incidents"
ORIGIN = {"Origin": "https://testserver"}
INCIDENT_PATCH = "/status"


def _event(**overrides):
    return {
        "event_id": str(uuid4()),
        "timestamp": "2026-12-17T08:15:02Z",
        "source": "safety_cv",
        "camera_id": "cam-01",
        "event_type": "NO_HELMET",
        "severity": "warning",
        "status": "new",
        "confidence": 0.92,
        "crop_path": None,
        "payload": {"track_id": "track-8"},
        **overrides,
    }


def _settings(tmp_path):
    return replace(
        Settings.from_env(),
        db_path=tmp_path / "incidents.db",
        crop_root=tmp_path,
        jwt_secret="gateway-test-signing-key-with-more-than-32-bytes",
        mqtt_host=None,
        gauge_cv_url="https://gauge.test",
        gauge_cv_token="internal-gauge-token",
        safety_cv_url="http://safety.test",
        doc_rag_url="http://rag.test",
        go2rtc_url="http://video.test",
        cors_origins=("http://localhost:5173",),
    )


def _unavailable(request):
    raise httpx.ConnectError("connection refused", request=request)


@pytest.fixture
def client(tmp_path):
    app = create_app(_settings(tmp_path), upstream_transport=httpx.MockTransport(_unavailable))
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


def _login(client, role):
    response = client.post(f"{AUTH}/login", json={"username": role, "password": role})
    assert response.status_code == 200, response.text
    assert response.json()["role"] == role
    return response


def test_login_logout_and_rbac(client):
    assert client.get(f"{AUTH}/me").status_code == 401
    assert client.post(f"{AUTH}/login", json={"username": "operator", "password": "wrong"}).status_code == 401
    _login(client, "supervisor")
    event = _event()
    url = f"{INCIDENTS}/{event['event_id']}"
    assert client.post(INCIDENTS, json=event).status_code == 201

    login = _login(client, "operator")
    cookie = login.headers["set-cookie"].lower()
    assert all(part in cookie for part in ("gv_session=", "httponly", "secure", "samesite=strict"))
    assert client.get(f"{AUTH}/me").json() == login.json()
    assert client.get(url).status_code == 200
    assert client.patch(url + INCIDENT_PATCH, json={"status": "resolved"}).status_code == 403
    assert client.patch(url + INCIDENT_PATCH, json={"status": "ack"}).status_code == 403
    assert client.post(url + "/comments", json={"body": "Проверьте камеру"}).status_code == 403
    assert client.post("/api/v1/rag/generate-report", json={"document_ids": ["doc-1"], "instructions": "Отчёт"}).status_code == 403
    assert client.patch("/api/v1/gauges/g-1", json={"enabled": False}).status_code == 403
    assert client.get("/metrics").status_code == 403
    token = client.cookies.get("gv_session")
    assert client.post(f"{AUTH}/logout").status_code == 204
    assert client.get(f"{AUTH}/me", headers={"Cookie": f"gv_session={token}"}).status_code == 401

    _login(client, "supervisor")
    assert client.patch(url + INCIDENT_PATCH, json={"status": "resolved"}).status_code == 200
    assert client.get("/metrics").status_code == 403


def test_incident_lifecycle_filters_and_crop(client, tmp_path):
    _login(client, "supervisor")
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(b"\xff\xd8\xff\xd9")
    event = _event(crop_path="crop.jpg")
    event_id = event["event_id"]
    url = f"{INCIDENTS}/{event_id}"
    assert client.post(INCIDENTS, json=event).json() == event
    assert client.get(url).json() == event
    frame = client.get(url + "/crop")
    assert frame.headers["content-type"] == "image/jpeg"
    assert frame.content == crop.read_bytes()
    assert client.get(INCIDENTS, params={"source": "gauge_cv"}).json() == []
    filters = {"source": "safety_cv", "status": "new", "camera_id": "cam-01", "limit": 1}
    assert client.get(INCIDENTS, params=filters).json() == [event]
    assert client.get("/api/v1/safety/events", params={"camera_id": "cam-01"}).json() == [event]
    assert client.get(INCIDENTS, params={"limit": 501}).status_code == 422
    assert client.patch(url + INCIDENT_PATCH, json={"status": "false_positive"}).status_code == 422

    ack = client.patch(url + INCIDENT_PATCH, json={"status": "ack"})
    assert ack.json() == {**event, "status": "ack"}
    duplicate = client.post(INCIDENTS, json=event)
    assert duplicate.status_code == 200
    assert duplicate.json() == ack.json()
    assert client.patch(url + INCIDENT_PATCH, json={"status": "ack"}).json() == ack.json()
    reason = "Проверено"
    resolved = client.patch(url + INCIDENT_PATCH, json={"status": "resolved", "reason": reason})
    assert resolved.json() == {**event, "status": "resolved"}
    assert client.patch(url + INCIDENT_PATCH, json={"status": "ack"}).status_code == 409
    assert client.get(f"{INCIDENTS}/{uuid4()}").status_code == 404

    note = client.post(url + "/comments", json={"body": "Связаться с мастером"})
    assert note.status_code == 201
    assert note.json()["author"] == "supervisor"
    with sqlite3.connect(tmp_path / "incidents.db") as database:
        assert database.execute(
            "SELECT status, body FROM operator_notes WHERE event_id = ? ORDER BY note_id", (event_id,)
        ).fetchall() == [("ack", None), ("resolved", reason), (None, "Связаться с мастером")]


def test_incident_websocket_and_metrics(client):
    _login(client, "admin")
    event = _event()
    with client.websocket_connect("wss://testserver/ws/incidents", headers=ORIGIN) as socket:
        assert client.post(INCIDENTS, json=event).status_code == 201
        assert socket.receive_json() == {"type": "incident.created", "data": event}
        result = client.patch(f"{INCIDENTS}/{event['event_id']}/status", json={
            "status": "false_positive", "reason": "Отражение",
        })
        assert result.status_code == 200
        assert socket.receive_json() == {"type": "incident.updated", "data": result.json()}
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
        assert '# TYPE gaugevision_http_requests_total counter\n' in response.text
        assert '# TYPE gaugevision_ws_connections gauge\n' in response.text
        assert 'gaugevision_ws_connections{channel="incidents"} 1\n' in response.text
        assert 'gaugevision_incidents{status="false_positive",source="safety_cv"} 1\n' in response.text


def test_operator_tasks_telemetry_and_origin(client):
    _login(client, "operator")
    token = client.cookies.get("gv_session")
    _login(client, "supervisor")
    event = _event()
    assert client.post(INCIDENTS, json=event).status_code == 201

    with pytest.raises(WebSocketDisconnect) as denied:
        with client.websocket_connect("wss://testserver/ws/operator", headers={"Origin": "https://wrong.test"}):
            pass
    assert denied.value.code == 4403

    headers = {**ORIGIN, "Cookie": f"gv_session={token}"}
    with client.websocket_connect("wss://testserver/ws/operator", headers=headers) as socket:
        task = client.post(f"{INCIDENTS}/{event['event_id']}/comments", json={
            "kind": "task", "body": "Проверьте камеру", "operator": "operator",
        })
        assert task.status_code == 201
        assert socket.receive_json() == {"type": "operator.task", "data": task.json()}
        state = client.app.state
        message = {"timestamp": event["timestamp"], "data": {"online": True, "fps": 24, "inference_ms": None}}
        client.portal.call(
            dispatch_message, "gaugevision/v1", "gaugevision/v1/telemetry/safety_cv/cam-01",
            json.dumps(message).encode(), state.feed, state.hub,
        )
        assert socket.receive_json() == {"type": "telemetry", "data": {
            "source": "safety_cv", "camera_id": "cam-01", "timestamp": event["timestamp"], "reading": message["data"],
        }}


def test_health_cors_and_unavailable_services(client):
    assert client.get("/health").json() == {"status": "ok"}
    cors = client.options(f"{AUTH}/login", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
    })
    assert cors.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert cors.headers["access-control-allow-credentials"] == "true"
    _login(client, "supervisor")
    cases = [
        ("GET", "/gauges", None),
        ("GET", "/safety/cameras", None),
        ("GET", "/webrtc/streams", None),
        ("POST", "/rag/query", {"query": "Проверка"}),
    ]
    for method, path, body in cases:
        result = client.request(method, "/api/v1" + path, json=body)
        assert result.status_code == 503
        assert isinstance(result.json()["detail"], str)
    assert client.get("/health").status_code == 200


def test_upstream_adapters(tmp_path):
    source = {"source_id": "S1", "document_id": "d1", "chunk_id": "c1", "source": "manual",
              "section_path": [], "page_start": None, "page_end": None, "text": "Text", "score": 0.8}

    def handler(request):
        assert "cookie" not in request.headers
        if request.url.host == "gauge.test":
            assert request.headers["authorization"] == "Bearer internal-gauge-token"
            assert request.url.path == "/api/instruments"
            return httpx.Response(200, json=[{
                "id": "g-1", "source_id": "cam-01", "name": "Манометр", "gauge_type": "pressure", "unit": "МПа",
            }])
        assert "authorization" not in request.headers
        if request.url.host == "rag.test":
            assert request.url.path == "/api/v1/rag/generate-report"
            assert json.loads(request.content)["document_ids"] == ["d1"]
            return httpx.Response(200, json={
                "report_markdown": "# Отчёт", "sources": [source], "refused": False, "raw_answer": "debug",
            })
        if request.url.host == "safety.test":
            assert request.url.path == "/api/v1/safety/cameras"
            return httpx.Response(200, json=[{"camera_id": "cam-01", "online": True, "fps": 25, "inference_ms": 21}])
        assert request.url.host == "video.test"
        assert request.url.path == "/api/webrtc"
        assert request.url.params["src"] == "cam-01"
        assert json.loads(request.content) == {"type": "offer", "sdp": "v=0"}
        return httpx.Response(200, json={"type": "answer", "sdp": "v=0"})

    app = create_app(_settings(tmp_path), upstream_transport=httpx.MockTransport(handler))
    with TestClient(app, base_url="https://testserver") as client:
        _login(client, "supervisor")
        gauge = client.get("/api/v1/gauges/g-1")
        assert gauge.status_code == 200
        assert gauge.json()["camera_id"] == "cam-01"
        assert "source_id" not in gauge.json()
        result = client.post("/api/v1/rag/generate-report", json={"document_ids": ["d1"], "instructions": "Отчёт"})
        assert result.status_code == 200
        assert result.json()["report_markdown"] == "# Отчёт"
        assert "score" not in result.json()["sources"][0]
        assert "raw_answer" not in result.json()
        assert client.get("/api/v1/safety/cameras").json()[0]["online"] is True
        offer = client.post("/api/v1/webrtc/cam-01/offer", json={"type": "offer", "sdp": "v=0"})
        assert offer.json() == {"type": "answer", "sdp": "v=0"}


def test_frontend_and_download_proxies(tmp_path):
    def handler(request):
        assert "cookie" not in request.headers
        if request.url.host == "rag.test":
            assert request.url.path == "/api/v1/rag/reports/shift-1.docx"
            return httpx.Response(200, content=b"docx", headers={
                "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "Content-Disposition": 'attachment; filename="shift-1.docx"',
            })
        assert request.url.host == "gauge.test"
        if request.url.path == "/reduced":
            return httpx.Response(200, text="<h1>Reduced UI</h1>", headers={"Content-Type": "text/html"})
        if request.url.path == "/api/v1/hard-cases":
            assert request.url.params["limit"] == "7"
            return httpx.Response(200, json={"count": 0, "items": []})
        assert request.url.path == "/api/v1/hard-cases/export.zip"
        return httpx.Response(200, content=b"zip", headers={
            "Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="hard_cases.zip"',
        })

    app = create_app(_settings(tmp_path), upstream_transport=httpx.MockTransport(handler))
    with TestClient(app, base_url="https://testserver") as client:
        for path in ("/", "/login", "/operator", "/supervisor"):
            page = client.get(path)
            assert page.status_code == 200 and "gv-shell" in page.text and "location.origin" in page.text
        assert client.get("/css/tokens.css").headers["content-type"].startswith("text/css")
        assert client.get("/js/app.js").status_code == 200
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/api/v1/missing").status_code == 404
        assert client.get("/ws/missing").status_code == 404
        assert client.get("/metrics").status_code == 401
        assert client.get("/reduced").text == "<h1>Reduced UI</h1>"
        report_url = "/api/v1/rag/reports/shift-1.docx"
        assert client.get(report_url).status_code == 401
        _login(client, "supervisor")
        assert client.get("/api/v1/hard-cases?limit=7").json()["count"] == 0
        cases = client.get("/api/v1/hard-cases/export.zip")
        assert cases.content == b"zip" and "hard_cases.zip" in cases.headers["content-disposition"]
        report = client.get(report_url)
        assert report.content == b"docx" and "shift-1.docx" in report.headers["content-disposition"]
        assert client.get("/api/v1/rag/reports/..%5Csecret.docx").status_code == 404
