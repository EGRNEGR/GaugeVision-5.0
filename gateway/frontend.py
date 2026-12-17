from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
RUNTIME_CONFIG = (
    "<script>window.__GV5_CONFIG__ = {API_BASE: location.origin, GAUGE_CV_BASE: location.origin};</script>"
)


def attach_frontend(app: FastAPI) -> None:
    index = FRONTEND / "index.html"
    if not index.is_file():
        return

    async def page() -> HTMLResponse:
        html = index.read_text(encoding="utf-8").replace("</head>", f"{RUNTIME_CONFIG}\n</head>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    for path in ("/", "/login", "/operator", "/supervisor"):
        app.add_api_route(path, page, methods=["GET", "HEAD"], include_in_schema=False)
    for name in ("css", "js"):
        app.mount(f"/{name}", StaticFiles(directory=FRONTEND / name), name=f"frontend-{name}")
