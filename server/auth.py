"""Authentication, PBKDF2 password hashing, session cookies, and API token RBAC."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

SESSION_COOKIE_NAME = "jq_session"
SESSION_TTL_SEC = 7 * 86400
SESSION_IDLE_SEC = 30 * 60
SESSION_TOUCH_INTERVAL_SEC = 30
SESSION_CONTEXT_HEADER = "x-jq-session-context"
SESSION_ACTIVITY_HEADER = "x-jq-session-activity"
SAFE_HTTP_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
RESULT_DOWNLOAD_ROUTE = "/api/jobs/{job_id}/result.zip"
PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 512
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,32}$")
PBKDF2_ITERATIONS = 600_000
DUMMY_PASSWORD_HASH = f"pbkdf2_sha256${PBKDF2_ITERATIONS}${'00' * 16}${'00' * 32}"


@dataclass(frozen=True)
class Credential:
    kind: Literal["api", "cookie", "session_bearer"]
    value: str = field(repr=False)


def new_password_error(password: str) -> str | None:
    if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH:
        return f"密码长度需为 {PASSWORD_MIN_LENGTH} 至 {PASSWORD_MAX_LENGTH} 位"
    if not password.strip():
        return "密码至少需要一个非空白字符"
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        return "密码包含无效字符"
    return None


def hash_password(password: str) -> str:
    """Hash password with PBKDF2-HMAC-SHA256 and random 16-byte salt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify password against stored PBKDF2 hash in constant time."""
    try:
        if len(password) > PASSWORD_MAX_LENGTH:
            return False
        encoded = password.encode("utf-8")
        scheme, iters_s, salt_hex, dk_hex = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except (AttributeError, TypeError, ValueError):
        return False
    if not 0 < iters <= PBKDF2_ITERATIONS or len(salt) != 16 or len(expected) != 32:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", encoded, salt, iters)
    return hmac.compare_digest(computed, expected)


def generate_api_token() -> str:
    """Generate a personal CLI Bearer API token prefixed with jq_."""
    return f"jq_{secrets.token_urlsafe(24)}"


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_session_token() -> tuple[str, str]:
    """Return (raw_session_token, sha256_hash) for HttpOnly cookie storage."""
    raw = f"jqs_{secrets.token_urlsafe(32)}"
    return raw, hash_session_token(raw)


def session_context(token_hash: str) -> str:
    """Derive a public identifier for binding a browser tab to its cookie."""
    return hashlib.sha256(f"jobqueue-session-context:{token_hash}".encode()).hexdigest()


def secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https" or os.environ.get("JOBQUEUE_SECURE_COOKIE") == "1"


def registration_enabled() -> bool:
    return os.environ.get("JOBQUEUE_ALLOW_REGISTRATION") == "1"


def validate_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is None:
        return
    try:
        source = urlsplit(origin)
        target = urlsplit(str(request.url))
        default_port = 443 if target.scheme == "https" else 80
        source_port = default_port if source.port is None else source.port
        target_port = default_port if target.port is None else target.port
        if (
            source.scheme in {"http", "https"} and source.hostname and source.username is None
            and not (source.path or source.query or source.fragment)
            and (source.scheme, source.hostname, source_port) == (target.scheme, target.hostname, target_port)
        ):
            return
    except ValueError:
        pass
    raise HTTPException(status_code=403, detail="请求来源与当前站点不一致")


def _extract_bearer(request: Request) -> str:
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return ""


def request_credential(request: Request) -> Credential | None:
    bearer = _extract_bearer(request)
    if bearer:
        if bearer.startswith("jq_"):
            return Credential("api", bearer)
        return Credential("session_bearer", hash_session_token(bearer))

    cookie_tok = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return Credential("cookie", hash_session_token(cookie_tok))
    return None


def require_credential(request: Request) -> Credential:
    credential = request_credential(request)
    if credential is None:
        raise HTTPException(status_code=401, detail="请先登录系统")
    return credential


def check_cookie_context(request: Request, credential: Credential) -> None:
    expected = request.headers.getlist(SESSION_CONTEXT_HEADER)
    route_path = getattr(request.scope.get("route"), "path", None)
    if request.method == "GET" and route_path == RESULT_DOWNLOAD_ROUTE:
        expected.extend(request.query_params.getlist("session_context"))
    browser_write = request.method not in SAFE_HTTP_METHODS and (
        "origin" in request.headers or "sec-fetch-site" in request.headers
    )
    actual = session_context(credential.value).encode()
    if (not expected and browser_write) or any(not hmac.compare_digest(value.encode(), actual) for value in expected):
        raise HTTPException(status_code=409, detail="SESSION_CHANGED")
    if browser_write:
        validate_browser_origin(request)


def get_optional_user(request: Request) -> dict[str, Any] | None:
    """Authenticate the selected credential and validate browser session context."""
    from . import db

    credential = request_credential(request)
    if credential is None:
        return None
    refresh_session = credential.kind == "session_bearer"
    if credential.kind == "cookie":
        check_cookie_context(request, credential)
        refresh_session = request.method not in SAFE_HTTP_METHODS or (
            SESSION_CONTEXT_HEADER in request.headers and request.headers.get(SESSION_ACTIVITY_HEADER) == "1"
        )
    return db.authenticate_user(credential, refresh_session=refresh_session)


def require_user(request: Request) -> dict[str, Any]:
    """FastAPI dependency requiring an authenticated active user."""
    user = get_optional_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录系统")
    return user


def require_admin(request: Request) -> dict[str, Any]:
    """FastAPI dependency requiring an authenticated admin user."""
    user = require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
