"""POST /api/warmup: auth, 202, per-user + global throttle, never raises."""

from __future__ import annotations

import pytest


@pytest.fixture
def warmup(monkeypatch):
    import app as app_module

    sent = []
    # Run the "background" warm-up inline so the test can count calls.
    class InlineThread:
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(app_module.threading, "Thread", InlineThread)
    monkeypatch.setattr(app_module.image_gen, "warm_image_generator", lambda: sent.append(1))
    monkeypatch.setattr(app_module.adjust_client, "warm_async", lambda: None)
    monkeypatch.setattr(app_module, "_warmup_last_by_teacher", {})
    monkeypatch.setattr(app_module, "_warmup_last_global", 0.0)

    teacher = {"id": 1}
    monkeypatch.setattr(app_module.db, "find_teacher_by_id", lambda teacher_id: {
        "teacher_id": int(teacher_id),
        "first_name": "A",
        "last_name": "B",
        "verified": True,
    })
    monkeypatch.setattr(app_module.db, "touch_login_session", lambda *a, **k: None)
    monkeypatch.setattr(
        app_module, "_require_teacher_id", lambda: (teacher["id"], None)
    )
    now = {"t": 1000.0}
    monkeypatch.setattr(app_module.time, "monotonic", lambda: now["t"])
    from tests.conftest_auth import login_as

    client = app_module.app.test_client()
    login_as(client, 1)
    return app_module, client, sent, teacher, now


def test_requires_login(monkeypatch):
    import app as app_module

    monkeypatch.setattr(
        app_module,
        "_require_teacher_id",
        lambda: (None, (app_module.jsonify({"error": "session_expired"}), 401)),
    )
    with app_module.app.test_client() as client:
        assert client.post("/api/warmup").status_code == 401


def test_throttles_per_user_and_globally(warmup):
    _, client, sent, teacher, now = warmup

    assert client.post("/api/warmup").status_code == 202
    assert len(sent) == 1

    # Same user again right away: 202, nothing sent.
    assert client.post("/api/warmup").status_code == 202
    assert len(sent) == 1

    # Different user within 60s: global throttle, nothing sent.
    teacher["id"] = 2
    now["t"] += 30
    assert client.post("/api/warmup").status_code == 202
    assert len(sent) == 1

    # Different user after 60s: sent.
    now["t"] += 31
    assert client.post("/api/warmup").status_code == 202
    assert len(sent) == 2

    # First user again after 61s total: still inside their 5-minute window.
    teacher["id"] = 1
    now["t"] += 61
    client.post("/api/warmup")
    assert len(sent) == 2

    # First user after 5 minutes: sent.
    now["t"] = 1000.0 + 301
    client.post("/api/warmup")
    assert len(sent) == 3


def test_warm_image_generator_never_raises(monkeypatch):
    import image_gen

    monkeypatch.setattr("ai_fixtures.mock_ai_enabled", lambda: False)

    def boom():
        raise RuntimeError("RunPod down")

    monkeypatch.setattr(image_gen.runpod_flux, "submit_warmup_job", boom)
    monkeypatch.setattr(image_gen, "_last_warmup_sent_at", 0.0)
    image_gen.warm_image_generator()  # must not raise
    # A failed warm-up must not count as "recent" in the latency log.
    assert not image_gen.warmup_sent_recently()
