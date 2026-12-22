"""Shared fixtures: fake Redis so auth/session tests never need a live server."""
from __future__ import annotations

import fakeredis
import pytest

from tests.conftest_auth import install_fake_redis


@pytest.fixture(autouse=True)
def _fake_redis_for_app_tests(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    install_fake_redis(monkeypatch, client)
    yield client


@pytest.fixture(scope="session")
def fixture_text():
    """Load a reading_level fixture passage (shipped in the granted-shared package)."""
    from reading_level import score as rl_score

    def _load(name):
        return (rl_score.FIXTURES_DIR / f"{name}.txt").read_text(encoding="utf-8").strip()

    return _load
