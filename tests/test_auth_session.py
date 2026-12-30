"""Signed-cookie login session behavior."""
from __future__ import annotations


def test_secret_key_and_cookie_flags():
    import app as app_module

    assert app_module.app.secret_key
    assert app_module.app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app_module.app.config["SESSION_COOKIE_SECURE"] is True
    assert app_module.app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert app_module.app.config["SESSION_REFRESH_EACH_REQUEST"] is True
    assert app_module.app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 1800


def test_flask_login_sets_signed_session_cookie(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module.db, "create_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "set_teacher_password", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "find_teacher_by_email", lambda email: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@x.test",
        "password": "Secret1!",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@x.test",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "blocking_survey_for_teacher", lambda teacher_id: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    response = client.post("/login", json={"email": "ada@x.test", "password": "Secret1!"})
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    cookies = response.headers.getlist("Set-Cookie")
    session_cookie = next(c for c in cookies if c.startswith("session="))
    assert "HttpOnly" in session_cookie
    assert "Secure" in session_cookie
    assert "SameSite=Lax" in session_cookie
    home = client.get("/worksheet")
    assert home.status_code == 200


def test_protected_route_requires_login():
    import app as app_module

    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    api = client.get("/api/classes")
    assert api.status_code == 401
    assert api.get_json()["error"] == "session_expired"
    page = client.get("/worksheet")
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]


def test_logout_clears_session(monkeypatch):
    import app as app_module
    from tests.conftest_auth import login_as

    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 8,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "end_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    login_as(client, 8)
    assert client.get("/worksheet").status_code == 200
    logged_out = client.get("/logout")
    assert logged_out.status_code == 302
    again = client.get("/worksheet")
    assert again.status_code == 302
    assert "/login" in again.headers["Location"]


def test_login_accepts_hashed_password(monkeypatch):
    import app as app_module
    import db

    hashed = db.hash_password("Secret1!")
    monkeypatch.setattr(app_module.db, "create_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "find_teacher_by_email", lambda email: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@x.test",
        "password": hashed,
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "blocking_survey_for_teacher", lambda teacher_id: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    ok = client.post("/login", json={"email": "ada@x.test", "password": "Secret1!"})
    assert ok.status_code == 200
    bad = app_module.app.test_client().post(
        "/login", json={"email": "ada@x.test", "password": "Wrong1!"}
    )
    assert bad.status_code == 401


def test_login_upgrades_plaintext_password(monkeypatch):
    import app as app_module

    saved = []
    monkeypatch.setattr(app_module.db, "create_login_session", lambda *a, **k: None)
    monkeypatch.setattr(
        app_module.db,
        "set_teacher_password",
        lambda teacher_id, password: saved.append((teacher_id, password)),
    )
    monkeypatch.setattr(app_module.db, "find_teacher_by_email", lambda email: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@x.test",
        "password": "Secret1!",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 11,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "blocking_survey_for_teacher", lambda teacher_id: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    response = client.post("/login", json={"email": "ada@x.test", "password": "Secret1!"})
    assert response.status_code == 200
    assert saved == [(11, "Secret1!")]


def test_missing_redis_idle_key_expires_session(monkeypatch, _fake_redis_for_app_tests):
    import app as app_module
    from tests.conftest_auth import login_as

    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 8,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "end_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    login_as(client, 8)
    assert client.get("/worksheet").status_code == 200
    _fake_redis_for_app_tests.delete("session:test-mysql-session")
    expired = client.get("/api/classes")
    assert expired.status_code == 401
    assert expired.get_json()["error"] == "session_expired"


def test_logout_deletes_redis_idle_key(monkeypatch, _fake_redis_for_app_tests):
    import app as app_module
    from tests.conftest_auth import login_as

    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 8,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "end_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    login_as(client, 8)
    assert _fake_redis_for_app_tests.exists("session:test-mysql-session")
    client.get("/logout")
    assert not _fake_redis_for_app_tests.exists("session:test-mysql-session")


def test_redis_outage_falls_back_to_cookie(monkeypatch):
    import app as app_module
    from tests.conftest_auth import login_as

    class DownRedis:
        def expire(self, *args, **kwargs):
            raise RuntimeError("redis down")

        def delete(self, *args, **kwargs):
            raise RuntimeError("redis down")

        def set(self, *args, **kwargs):
            raise RuntimeError("redis down")

    monkeypatch.setattr(app_module.cache, "get_redis", lambda: DownRedis())
    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": 8,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "verified": 1,
    })
    monkeypatch.setattr(app_module.db, "end_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "blocking_survey_for_teacher", lambda teacher_id: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    login_as(client, 8)
    assert client.get("/worksheet").status_code == 200
