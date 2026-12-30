"""Helpers for Flask signed-cookie auth in tests."""
from __future__ import annotations

import cache
from stateless import redis_client, sessions


def install_fake_redis(monkeypatch, fake_client):
    monkeypatch.setattr(redis_client, "_client", fake_client)
    monkeypatch.setattr(redis_client, "_pool", object())
    monkeypatch.setattr(redis_client, "get_redis", lambda: fake_client)
    # Bindings imported by name in service modules.
    monkeypatch.setattr(sessions, "get_redis", lambda: fake_client)
    monkeypatch.setattr(cache, "get_redis", lambda: fake_client)


def login_as(client, teacher_id, *, email="t@x.test", name="Test Teacher"):
    """Put a Flask-Login user id in the signed session cookie."""
    del email, name
    with client.session_transaction() as sess:
        sess["_user_id"] = str(int(teacher_id))
        sess["_fresh"] = True
        sess["mysql_session_id"] = "test-mysql-session"
    try:
        import app as app_module

        idle = int(app_module.app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        cache.get_redis().set(
            "session:test-mysql-session",
            str(int(teacher_id)),
            ex=idle,
        )
    except Exception:
        pass
    return str(int(teacher_id))
