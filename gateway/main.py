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


def create_app(
    settings: Settings | None = None, *, upstream_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        await init_db(settings.db_path)
        tls = ssl.create_default_context()
        if settings.gauge_cv_ca_file:
            tls.load_verify_locations(cafile=settings.gauge_cv_ca_file)
        state = application.state
        state.store = IncidentStore(settings.db_path)
        state.sessions = auth.Sessions(settings)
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
        response = await call_next(request)
        request.app.state.http_requests[response.status_code] += 1
        return response

    application.add_middleware(
        CORSMiddleware, allow_origins=list(settings.cors_origins), allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"], allow_headers=["Content-Type"],
    )
    return application


app = create_app()
