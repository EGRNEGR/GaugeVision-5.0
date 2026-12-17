from __future__ import annotations

import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

FRONTEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = FRONTEND_DIR.parent
CONTRACTS_PATH = REPO_ROOT / "CONTRACTS.md"


class _AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "link" and attr_map.get("href"):
            self.refs.append(attr_map["href"])
        elif tag == "script" and attr_map.get("src"):
            self.refs.append(attr_map["src"])


def _read(rel_path: str) -> str:
    return (FRONTEND_DIR / rel_path).read_text(encoding="utf-8")


class TestFrontendAssets(unittest.TestCase):
    def test_required_files_exist_and_no_node_modules(self) -> None:
        expected = [
            "index.html",
            "README.md",
            "css/tokens.css",
            "css/layout.css",
            "css/components.css",
            "js/app.js",
            "js/config.js",
            "js/utils.js",
            "js/demo_data.js",
            "js/api.js",
            "js/router.js",
            "js/docx_export.js",
            "js/views/login_view.js",
            "js/views/operator_view.js",
            "js/views/supervisor_view.js",
            "js/views/sup_cameras.js",
            "js/views/sup_incidents.js",
            "js/views/sup_rag.js",
        ]
        for rel in expected:
            path = FRONTEND_DIR / rel
            self.assertTrue(path.is_file(), f"Missing frontend file: {rel}")
            self.assertGreater(path.stat().st_size, 0, f"Empty frontend file: {rel}")

        self.assertFalse((FRONTEND_DIR / "node_modules").exists(), "node_modules must not exist")
        self.assertFalse((FRONTEND_DIR / "package.json").exists(), "package.json must not exist")

    def test_html_links_and_es6_imports_resolve(self) -> None:
        parser = _AssetParser()
        parser.feed(_read("index.html"))
        self.assertGreaterEqual(len(parser.refs), 4)
        for ref in parser.refs:
            target = (FRONTEND_DIR / ref).resolve()
            self.assertTrue(target.is_file(), f"Broken HTML reference: {ref}")

        import_re = re.compile(r"""import\s+[\s\S]*?from\s+["'](\.[^"']+)["']""")
        js_files = list((FRONTEND_DIR / "js").rglob("*.js"))
        self.assertGreaterEqual(len(js_files), 12)
        for js_file in js_files:
            content = js_file.read_text(encoding="utf-8")
            for imp in import_re.findall(content):
                resolved = (js_file.parent / imp).resolve()
                self.assertTrue(
                    resolved.is_file(),
                    f"Broken ES6 import '{imp}' in {js_file.relative_to(FRONTEND_DIR)}",
                )

    def test_no_forbidden_middle_dot_in_ui_files(self) -> None:
        for folder in ("index.html", "css", "js"):
            target = FRONTEND_DIR / folder
            files = [target] if target.is_file() else list(target.rglob("*"))
            for f in files:
                if f.is_file():
                    text = f.read_text(encoding="utf-8")
                    self.assertNotIn(
                        "\u00b7",
                        text,
                        f"Forbidden middle dot (U+00B7) found in {f.relative_to(FRONTEND_DIR)}",
                    )

    def test_endpoints_match_contracts_and_gateway(self) -> None:
        contracts = CONTRACTS_PATH.read_text(encoding="utf-8")
        config_js = _read("js/config.js")
        gateway_files = "\n".join(
            p.read_text(encoding="utf-8")
            for p in (REPO_ROOT / "gateway").glob("*.py")
            if p.is_file()
        )

        expected_gateway_paths = [
            "/health",
            "/api/v1/auth/login",
            "/api/v1/auth/logout",
            "/api/v1/auth/me",
            "/api/v1/gauges",
            "/api/v1/incidents",
            "/api/v1/safety/cameras",
            "/api/v1/safety/events",
            "/api/v1/rag/query",
            "/api/v1/rag/summarize-multi",
            "/api/v1/rag/generate-report",
            "/api/v1/webrtc/streams",
            "/ws/operator",
            "/ws/incidents",
        ]
        for ep in expected_gateway_paths:
            self.assertIn(ep, config_js, f"Missing endpoint in config.js: {ep}")
            contract_needle = ep.removeprefix("/api/v1") if ep.startswith("/api/v1") else ep
            self.assertIn(contract_needle, contracts, f"Missing in CONTRACTS.md: {ep}")

        # Verify parameterized routes
        self.assertIn("/api/v1/gauges/${encodeURIComponent(instrumentId)}/history", config_js)
        self.assertIn("/api/v1/incidents/${encodeURIComponent(eventId)}/crop", config_js)
        self.assertIn("/api/v1/incidents/${encodeURIComponent(eventId)}/status", config_js)
        self.assertIn("/api/v1/incidents/${encodeURIComponent(eventId)}/comments", config_js)
        self.assertIn("/api/v1/webrtc/${encodeURIComponent(cameraId)}/offer", config_js)

        # Verify gateway has comments route too
        self.assertIn("/{event_id}/comments", gateway_files)

        # Direct gauge_cv links (explicitly separated from gateway)
        self.assertIn("/reduced", config_js)
        self.assertIn("/api/v1/hard-cases/export.zip", config_js)

    def test_ptt_uses_gateway_lock_and_handles_conflicts(self) -> None:
        config_js = _read("js/config.js")
        api_js = _read("js/api.js")
        cameras_js = _read("js/views/sup_cameras.js")
        gateway_proxy = (REPO_ROOT / "gateway" / "proxy.py").read_text(encoding="utf-8")

        self.assertIn('/api/v1/webrtc/${encodeURIComponent(cameraId)}/ptt', config_js)
        self.assertIn('@router.post("/webrtc/{camera_id}/ptt")', gateway_proxy)
        self.assertIn('requestPttLock(cameraId, "lock")', api_js)
        self.assertIn('requestPttLock(cameraId, "unlock")', api_js)
        self.assertRegex(
            api_js,
            r'apiFetch\(ENDPOINTS\.webrtcPtt\(cameraId\),\s*\{\s*method: "POST",\s*body: JSON\.stringify\(\{ action \}\)',
        )
        self.assertRegex(api_js, r'if \(response\.status === 409\) return \{ status: 409 \}')

        self.assertIn('acquirePttLock(cam.camera_id)', cameras_js)
        self.assertIn('releasePttLock(ptt.cameraId)', cameras_js)
        self.assertIn('result.status === 409 ? "Канал занят другим оператором"', cameras_js)
        self.assertIn('const demo = result.offline === true', cameras_js)
        self.assertIn('"Демо-режим"', cameras_js)

    def test_required_domain_elements_present(self) -> None:
        router_js = _read("js/router.js")
        for route in ("/login", "/operator", "/supervisor"):
            self.assertIn(route, router_js)

        utils_js = _read("js/utils.js")
        for status in ("VALID", "STALE", "CAMERA_SHIFTED", "REJECTED_RATE", "OCCLUDED"):
            self.assertIn(status, utils_js)

        config_js = _read("js/config.js")
        for phrase in ("Наденьте каску!", "Покиньте опасную зону!", "Проверка поста"):
            self.assertIn(phrase, config_js)

        docx_js = _read("js/docx_export.js")
        self.assertIn("[Content_Types].xml", docx_js)
        self.assertIn("word/document.xml", docx_js)


if __name__ == "__main__":
    unittest.main()
