import hmac
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import time
from time import time as wall_time
from typing import Annotated
from uuid import uuid4

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .config import Role, Settings

COOKIE = "gv_session"
_ISSUER = "gaugevision-gateway"
_ROLE_LEVEL = {Role.OPERATOR: 1, Role.SUPERVISOR: 2, Role.ADMIN: 3}
router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1024)


class SessionResponse(BaseModel):
    username: str
    role: Role
    expires_at: datetime


@dataclass(frozen=True)
class Session:
    username: str
    role: Role
    expires: int
    session_id: str

    def response(self) -> SessionResponse:
        return SessionResponse(username=self.username, role=self.role, expires_at=datetime.fromtimestamp(self.expires, UTC))


class LoginRateLimiter:
    def __init__(
        self, max_attempts: int = 10, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_s = window_s
        self._clock = clock
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = self._clock()
        cutoff = now - self.window_s
        attempts = self._attempts[key]
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if len(attempts) >= self.max_attempts:
            raise HTTPException(429, "Too many login attempts")
        attempts.append(now)

    def reset(self) -> None:
        self._attempts.clear()


class Sessions:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.active: dict[str, Session] = {}

    def login(self, username: str, password: str) -> tuple[Session, str]:
        account = self.settings.accounts.get(username)
        if account is None or not hmac.compare_digest(account.password.encode(), password.encode()):
            raise HTTPException(401, "Invalid username or password")
        now = int(wall_time())
        self.active = {key: value for key, value in self.active.items() if value.expires > now}
        session = Session(username, account.role, now + self.settings.session_ttl_s, uuid4().hex)
        token = jwt.encode(
            {"iss": _ISSUER, "sub": username, "role": account.role.value,
             "iat": now, "exp": session.expires, "jti": session.session_id},
            self.settings.jwt_secret,
            algorithm="HS256",
        )
        self.active[session.session_id] = session
        return session, token

    def is_active(self, session: Session) -> bool:
        return session.expires > wall_time() and session.session_id in self.active

    def resolve(self, token: str | None) -> Session | None:
        if not token:
            return None
        try:
            claims = jwt.decode(
                token, self.settings.jwt_secret, algorithms=["HS256"], issuer=_ISSUER,
                options={"require": ["iss", "sub", "role", "iat", "exp", "jti"]},
            )
        except jwt.InvalidTokenError:
            return None
        session = self.active.get(claims["jti"])
        if session and self.is_active(session) and claims["sub"] == session.username and claims["role"] == session.role:
            return session
        return None

    def revoke(self, session: Session) -> None:
        self.active.pop(session.session_id, None)


def require_role(minimum: Role):
    async def verify(request: Request) -> Session:
        session = request.app.state.sessions.resolve(request.cookies.get(COOKIE))
        if session is None:
            raise HTTPException(401, "Session missing or expired")
        if _ROLE_LEVEL[session.role] < _ROLE_LEVEL[minimum]:
            raise HTTPException(403, "Insufficient role")
        return session

    return verify


Operator = Annotated[Session, Depends(require_role(Role.OPERATOR))]
Supervisor = Annotated[Session, Depends(require_role(Role.SUPERVISOR))]
Admin = Annotated[Session, Depends(require_role(Role.ADMIN))]


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response) -> SessionResponse:
    client_ip = request.client.host if request.client else "unknown"
    limiter = getattr(request.app.state, "login_limiter", None)
    if limiter is not None:
        limiter.check(client_ip)
    sessions: Sessions = request.app.state.sessions
    session, token = sessions.login(body.username, body.password)
    is_secure = request.url.scheme == "https"
    response.set_cookie(COOKIE, token, max_age=sessions.settings.session_ttl_s, httponly=True, secure=is_secure, samesite="strict")
    return session.response()


@router.get("/me")
async def me(session: Operator) -> SessionResponse:
    return session.response()


@router.post("/logout", status_code=204)
async def logout(request: Request, session: Operator) -> Response:
    request.app.state.sessions.revoke(session)
    ptt = getattr(request.app.state, "ptt", None)
    if ptt is not None:
        if hasattr(ptt, "release_by_holder"):
            ptt.release_by_holder(session.session_id)
        else:
            for camera_id in tuple(ptt.active_locks()):
                ptt.release(camera_id, session.session_id)
    is_secure = request.url.scheme == "https"
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, secure=is_secure, httponly=True, samesite="strict")
    return response
