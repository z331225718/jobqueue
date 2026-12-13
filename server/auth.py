"""Authentication, PBKDF2 password hashing, session cookies, and API token RBAC."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any

from fastapi import HTTPException, Request

SESSION_COOKIE_NAME = "jq_session"
SESSION_TTL_SEC = 7 * 86400
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,32}$")
PBKDF2_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    """Hash password with PBKDF2-HMAC-SHA256 and random 16-byte salt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify password against stored PBKDF2 hash in constant time."""
    try:
        scheme, iters_s, salt_hex, dk_hex = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except Exception:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return hmac.compare_digest(computed, expected)


def generate_api_token() -> str:
    """Generate a personal CLI Bearer API token prefixed with jq_."""
    return f"jq_{secrets.token_urlsafe(24)}"


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_session_token() -> tuple[str, str]:
    """Return (raw_session_token, sha256_hash) for HttpOnly cookie storage."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_session_token(raw)


def _extract_bearer(request: Request) -> str:
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return ""


def get_optional_user(request: Request) -> dict[str, Any] | None:
    """Authenticate caller from Bearer token (API token or session token) or HttpOnly session cookie."""
    from . import db

    bearer = _extract_bearer(request)
    if bearer:
        if bearer.startswith("jq_"):
            return db.get_user_by_api_token(bearer)
        return db.get_user_by_session_hash(hash_session_token(bearer))

    cookie_tok = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if cookie_tok:
        return db.get_user_by_session_hash(hash_session_token(cookie_tok))

    return None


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
