import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .auth import COOKIE, Session, Sessions
from .config import Role

router = APIRouter()
INCIDENTS = "incidents"
OPERATOR = "operator"
Message = dict[str, Any]


@dataclass(eq=False)
class Subscriber:
    session: Session
    messages: asyncio.Queue[Message | None] = field(default_factory=lambda: asyncio.Queue(maxsize=128))


class Hub:
    def __init__(self) -> None:
        self.channels: dict[str, set[Subscriber]] = {INCIDENTS: set(), OPERATOR: set()}

    def publish(self, channel: str, message: Message, *, operators_only: bool = False, recipient: str | None = None) -> None:
        for subscriber in tuple(self.channels[channel]):
            if operators_only and subscriber.session.role != Role.OPERATOR:
                continue
            if recipient is not None and subscriber.session.username != recipient:
                continue
            if subscriber.messages.full():
                # Force resynchronization when a client cannot keep up.
                while not subscriber.messages.empty():
                    subscriber.messages.get_nowait()
                subscriber.messages.put_nowait(None)
                continue
            subscriber.messages.put_nowait(message)


async def _receive_until_disconnect(socket: WebSocket) -> None:
    while (await socket.receive())["type"] != "websocket.disconnect":
        pass


async def _send_messages(socket: WebSocket, subscriber: Subscriber, sessions: Sessions) -> None:
    try:
        while sessions.is_active(subscriber.session):
            try:
                message = await asyncio.wait_for(subscriber.messages.get(), timeout=0.5)
            except TimeoutError:
                continue
            if not sessions.is_active(subscriber.session):
                break
            if message is None:
                await socket.close(code=1013)
                return
            await socket.send_json(message)
        await socket.close(code=4401)
    except (WebSocketDisconnect, OSError, RuntimeError):
        return


async def _serve(socket: WebSocket, channel: str) -> None:
    state = socket.app.state
    scheme = "https" if socket.url.scheme == "wss" else "http"
    allowed = {*state.settings.cors_origins, f"{scheme}://{socket.url.netloc}"}
    if socket.headers.get("origin") not in allowed:
        await socket.close(code=4403)
        return
    sessions: Sessions = state.sessions
    session = sessions.resolve(socket.cookies.get(COOKIE))
    if session is None:
        await socket.close(code=4401)
        return

    subscriber = Subscriber(session)
    channel_members = state.hub.channels[channel]
    channel_members.add(subscriber)
    tasks: set[asyncio.Task] = set()
    try:
        await socket.accept()
        tasks = {
            asyncio.create_task(_receive_until_disconnect(socket)),
            asyncio.create_task(_send_messages(socket, subscriber, sessions)),
        }
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (WebSocketDisconnect, OSError, RuntimeError):
        pass
    finally:
        channel_members.discard(subscriber)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/ws/incidents")
async def incident_updates(socket: WebSocket) -> None:
    await _serve(socket, INCIDENTS)


@router.websocket("/ws/operator")
async def operator_updates(socket: WebSocket) -> None:
    await _serve(socket, OPERATOR)
