"""Pending checkout cookies. Login sessions live in Flask's signed cookie.

Redis is still used here for the short-lived pending-checkout token only.
Login session storage was moved off Redis.
"""

from __future__ import annotations

import hashlib
import secrets

from .redis_client import get_redis

PENDING_CHECKOUT_SECONDS = 60 * 60

# Pending checkout still uses its own cookie. Secure is on, matching the session cookie.
SESSION_COOKIE_SECURE = True
PENDING_COOKIE_NAME = "__Host-granted_pending"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _pending_key(token_hash: str) -> str:
    return f"pending_checkout:{token_hash}"


def pending_token_from_request(request) -> str | None:
    raw = (request.cookies.get(PENDING_COOKIE_NAME) or "").strip()
    return raw or None


def create_pending_checkout(teacher_id: int) -> str:
    token = secrets.token_urlsafe(32)
    get_redis().set(
        _pending_key(_hash_token(token)),
        str(int(teacher_id)),
        ex=PENDING_CHECKOUT_SECONDS,
    )
    return token


def load_pending_checkout(token: str | None) -> int | None:
    if not token:
        return None
    raw = get_redis().get(_pending_key(_hash_token(token)))
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def clear_pending_checkout(token: str | None) -> None:
    if not token:
        return
    get_redis().delete(_pending_key(_hash_token(token)))


def attach_pending_cookie(response, token: str) -> None:
    response.set_cookie(
        PENDING_COOKIE_NAME,
        token,
        max_age=PENDING_CHECKOUT_SECONDS,
        httponly=True,
        secure=SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
    )


def clear_pending_cookie(response) -> None:
    response.set_cookie(
        PENDING_COOKIE_NAME,
        "",
        max_age=0,
        expires=0,
        httponly=True,
        secure=SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
    )
