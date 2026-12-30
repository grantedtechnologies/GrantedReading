"""Ownership 404s and /create-pdf login gate."""
from __future__ import annotations


def _teacher(teacher_id, verified=1):
    return {
        "teacher_id": teacher_id,
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@x.test",
        "verified": verified,
    }


def _client(monkeypatch, teacher_id=11):
    import app as app_module
    from tests.conftest_auth import login_as

    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda tid: _teacher(int(tid)))
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    monkeypatch.setattr(app_module.db, "blocking_survey_for_teacher", lambda tid: None)
    monkeypatch.setattr(app_module.events, "log_event", lambda *a, **k: None)
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    login_as(client, teacher_id)
    return app_module, client


def test_optional_ids_keep_bad_input_as_400(monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module.db, "student_belongs_to_teacher", lambda *a, **k: False)
    monkeypatch.setattr(app_module.db, "vocab_list_belongs_to_teacher", lambda *a, **k: False)
    with app_module.app.app_context():
        try:
            app_module._optional_student_id(1, "nope")
            assert False, "expected ValueError"
        except ValueError as exc:
            assert str(exc) == "Choose a valid student."
            _, status = app_module._ownership_error(exc)
            assert status == 400
        try:
            app_module._optional_student_id(1, 99)
            assert False, "expected ValueError"
        except ValueError as exc:
            _, status = app_module._ownership_error(exc)
            assert status == 404


def test_class_on_account_message_is_404():
    import app as app_module

    with app_module.app.app_context():
        _, status = app_module._ownership_error(ValueError("Choose a class on your account."))
        assert status == 404


def test_admin_routes_require_login():
    import app as app_module

    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    assert client.get("/api/admin/events").status_code == 401
    assert client.get("/api/admin/versions/1/perf").status_code == 401
    assert client.get("/api/admin/perf/charts").status_code == 401


def test_admin_routes_allow_verified_teacher(monkeypatch):
    app_module, client = _client(monkeypatch, teacher_id=11)
    import admin_metrics

    monkeypatch.setattr(admin_metrics, "list_events_with_timing", lambda limit=100, offset=0: [])
    monkeypatch.setattr(admin_metrics, "version_perf_detail", lambda version_id: None)
    monkeypatch.setattr(admin_metrics, "charts_bundle", lambda **kwargs: {"ok": True})
    assert client.get("/api/admin/events").status_code == 200
    assert client.get("/api/admin/versions/1/perf").status_code == 404
    assert client.get("/api/admin/perf/charts").status_code == 200


def test_create_pdf_requires_login():
    import app as app_module

    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    response = client.post("/create-pdf", json={"title": "T", "story": "S", "questions": {}})
    assert response.status_code == 401
    assert response.get_json()["error"] == "session_expired"
