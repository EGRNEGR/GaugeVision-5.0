import os
import secrets
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Role(StrEnum):
    OPERATOR = "operator"
    SUPERVISOR = "supervisor"
    ADMIN = "admin"


@dataclass(frozen=True)
class Account:
    role: Role
    password: str


@dataclass(frozen=True)
class Settings:
    db_path: Path
    crop_root: Path
    jwt_secret: str
    session_ttl_s: int
    accounts: dict[str, Account]
    cors_origins: tuple[str, ...]
    gauge_cv_url: str
    gauge_cv_token: str | None
    gauge_cv_ca_file: str | None
    safety_cv_url: str
    doc_rag_url: str
    doc_rag_timeout_s: float
    go2rtc_url: str
    mqtt_host: str | None
    mqtt_port: int
    mqtt_prefix: str
    safety_cv_token: str | None = None
    doc_rag_token: str | None = None
    login_rate_limit_max: int = 10
    login_rate_limit_window_s: float = 60.0
    max_request_body_bytes: int = 16 * 1024 * 1024

    @classmethod
    def from_env(cls) -> "Settings":
        db_path = Path(os.getenv("SQLITE_DB_PATH", str(Path(__file__).parent / "data" / "incidents.db")))
        allow_defaults = os.getenv("GATEWAY_ALLOW_DEFAULT_PASSWORDS", "").strip().lower() in {"1", "true", "yes"}
        accounts = {}
        for role in Role:
            prefix = f"GATEWAY_{role.name}"
            username = os.getenv(f"{prefix}_USERNAME", role.value)
            raw_password = os.getenv(f"{prefix}_PASSWORD")
            password = raw_password if raw_password else (role.value if allow_defaults else None)
            if password is None:
                continue
            if not username.strip() or username in accounts:
                raise ValueError("Gateway accounts require unique usernames and nonempty passwords")
            accounts[username] = Account(role, password)
        secret = os.getenv("JWT_SECRET") or secrets.token_urlsafe(48)
        if len(secret.encode()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 bytes")
        ttl = int(os.getenv("JWT_TTL_SECONDS", "3600"))
        if ttl <= 0:
            raise ValueError("JWT_TTL_SECONDS must be positive")
        login_rate_limit_max = int(os.getenv("GATEWAY_LOGIN_RATE_LIMIT", "10"))
        if login_rate_limit_max <= 0:
            raise ValueError("GATEWAY_LOGIN_RATE_LIMIT must be positive")
        login_rate_limit_window_s = float(os.getenv("GATEWAY_LOGIN_RATE_WINDOW_SECONDS", "60"))
        if login_rate_limit_window_s <= 0:
            raise ValueError("GATEWAY_LOGIN_RATE_WINDOW_SECONDS must be positive")
        max_request_body_bytes = int(os.getenv("GATEWAY_MAX_BODY_BYTES", str(16 * 1024 * 1024)))
        if max_request_body_bytes <= 0:
            raise ValueError("GATEWAY_MAX_BODY_BYTES must be positive")
        origins = tuple(origin.strip().rstrip("/") for origin in os.getenv(
            "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
        ).split(",") if origin.strip())
        if "*" in origins:
            raise ValueError("CORS_ORIGINS must list explicit origins")

        return cls(
            db_path=db_path,
            crop_root=Path(os.getenv("CROP_ROOT", str(db_path.parent / "crops"))),
            jwt_secret=secret,
            session_ttl_s=ttl,
            accounts=accounts,
            cors_origins=origins,
            gauge_cv_url=os.getenv("GAUGE_CV_URL", "https://127.0.0.1:8443"),
            gauge_cv_token=os.getenv("GAUGE_CV_TOKEN") or None,
            gauge_cv_ca_file=os.getenv("GAUGE_CV_CA_FILE") or None,
            safety_cv_url=os.getenv("SAFETY_CV_URL", "http://127.0.0.1:8002"),
            doc_rag_url=os.getenv("DOC_RAG_URL", "http://127.0.0.1:8003"),
            doc_rag_timeout_s=float(os.getenv("DOC_RAG_TIMEOUT_SECONDS", "300")),
            go2rtc_url=os.getenv("GO2RTC_URL", "http://127.0.0.1:1984"),
            mqtt_host=os.getenv("MQTT_HOST") or None,
            mqtt_port=int(os.getenv("MQTT_PORT", "1883")),
            mqtt_prefix=os.getenv("MQTT_TOPIC_PREFIX", "gaugevision/v1").strip("/"),
            safety_cv_token=os.getenv("SAFETY_CV_API_TOKEN") or None,
            doc_rag_token=os.getenv("DOC_RAG_API_TOKEN") or None,
            login_rate_limit_max=login_rate_limit_max,
            login_rate_limit_window_s=login_rate_limit_window_s,
            max_request_body_bytes=max_request_body_bytes,
        )
