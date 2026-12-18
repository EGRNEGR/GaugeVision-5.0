import asyncio
import ssl
from collections import Counter
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from infra.go2rtc.ptt_manager import PTTManager
from shared.db import IncidentStore, init_db

from . import auth, incidents, observability, proxy, realtime
from .config import Settings
from .frontend import attach_frontend
from .mqtt import receive_mqtt


class _PayloadTooLarge(Exception):
    pass


class MaxBodySizeMiddleware:
    def __init__(self, app, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    @staticmethod
    async def _send_413(send) -> None:
        body = b'{"detail":"Request body too large"}'
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"x-content-type-options", b"nosniff"),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", ()):
            if name.lower() == b"content-length":
                try:
                    if int(value) > self.max_bytes:
                        await self._send_413(send)
                        return
                except ValueError:
                    pass
                break

        total = 0
        oversized = False
        response_started = False
        sent_413 = False

        async def limited_receive():
            nonlocal total, oversized
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    oversized = True
                    raise _PayloadTooLarge()
            return message

        async def tracked_send(message) -> None:
            nonlocal response_started, sent_413
            if oversized:
                if not sent_413:
                    sent_413 = True
                    await self._send_413(send)
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _PayloadTooLarge:
            if not response_started and not sent_413:
                sent_413 = True
                await self._send_413(send)


def create_app(
    settings: Settings | None = None, *, upstream_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        settings.crop_root.mkdir(parents=True, exist_ok=True)
        await init_db(settings.db_path)
        tls = ssl.create_default_context()
        if settings.gauge_cv_ca_file:
            tls.load_verify_locations(cafile=settings.gauge_cv_ca_file)
        state = application.state
        state.store = IncidentStore(settings.db_path)
        state.sessions = auth.Sessions(settings)
        state.login_limiter = auth.LoginRateLimiter(settings.login_rate_limit_max, settings.login_rate_limit_window_s)
        state.ptt = PTTManager()
        state.hub = realtime.Hub()
        state.feed = incidents.IncidentFeed(state.store, state.hub)
        state.http_requests = Counter()
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=2.0), trust_env=False, verify=tls, transport=upstream_transport,
        ) as client:
            state.http = client
            mqtt_task = None
            if settings.mqtt_host:
                mqtt_task = asyncio.create_task(receive_mqtt(settings, state.feed, state.hub))
            try:
                yield
            finally:
                if mqtt_task is not None:
                    mqtt_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await mqtt_task

    application = FastAPI(title="GaugeVision 5.0 Gateway", version="1.0.0", lifespan=lifespan)
    application.state.settings = settings
    for router in (auth.router, incidents.router, incidents.safety_router, proxy.router):
        application.include_router(router, prefix="/api/v1")
    application.include_router(observability.router)
    application.include_router(realtime.router)
    application.include_router(proxy.pages)
    attach_frontend(application)

    @application.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        detail = ", ".join(
            f'{".".join(map(str, issue["loc"]))}: {issue["msg"]}' for issue in error.errors()
        )
        return JSONResponse({"detail": detail}, status_code=422)

    @application.middleware("http")
    async def count_requests(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            request.app.state.http_requests[500] += 1
            raise
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        request.app.state.http_requests[response.status_code] += 1
        return response

    application.add_middleware(
        CORSMiddleware, allow_origins=list(settings.cors_origins), allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"], allow_headers=["Content-Type"],
    )
    application.add_middleware(MaxBodySizeMiddleware, max_bytes=settings.max_request_body_bytes)
    return application


app = create_app()
