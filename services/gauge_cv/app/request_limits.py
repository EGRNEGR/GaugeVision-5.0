"""Apply the HTTP body limit before route parsing, also on chunked requests."""
from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        query = scope.get("query_string", b"")
        if len(query) > 8192 or query.count(b"&") >= 128:
            await JSONResponse({"detail": "Слишком длинная строка запроса или слишком много параметров"},
                               status_code=414)(scope, receive, send)
            return
        if len(scope.get("headers", ())) > 128:
            await JSONResponse({"detail": "Слишком много заголовков запроса"},
                               status_code=431)(scope, receive, send)
            return

        headers = Headers(scope=scope)
        content_length = headers.get("content-length")
        too_large = JSONResponse({"detail": "Размер тела запроса превышает допустимый лимит (10 МБ)"}, status_code=413)
        if content_length is not None:
            try:
                length = int(content_length)
                if length < 0:
                    raise ValueError
            except ValueError:
                invalid_length = JSONResponse({"detail": "Некорректный заголовок Content-Length"}, status_code=400)
                await invalid_length(scope, receive, send)
                return
            if length > self.max_bytes:
                await too_large(scope, receive, send)
                return

        # HTTP framing is validated by the server. Buffer only requests with an
        # unknown body length and replay them after the whole body passes the limit.
        header_framing = "transfer-encoding" not in headers
        method_without_body = scope["method"] in ("GET", "HEAD", "OPTIONS")
        if header_framing and (content_length is not None or method_without_body):
            await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_bytes:
                await too_large(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        pending: bytes | None = bytes(body)
        del body

        async def replay() -> Message:
            nonlocal pending
            if pending is None:
                return await receive()
            message: Message = {"type": "http.request", "body": pending, "more_body": False}
            pending = None
            return message

        await self.app(scope, replay, send)
