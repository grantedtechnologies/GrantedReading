"""Shared fixtures: fake Redis and a fake gector scorer, so tests never need live services."""
from __future__ import annotations

import os
from pathlib import Path

# app.py refuses to start without SECRET_KEY. Tests may import the app before
# a local .env is present.
os.environ.setdefault("SECRET_KEY", "test-secret-key")

import fakeredis
import pytest

import reading_client
from tests import fake_gector

from tests.conftest_auth import install_fake_redis


@pytest.fixture(autouse=True)
def _fake_redis_for_app_tests(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    install_fake_redis(monkeypatch, client)
    yield client


@pytest.fixture(autouse=True)
def _fake_gector_scoring(monkeypatch):
    """reading_client talks to the stand-in unless READING_TESTS_USE_GECTOR=1.

    READING_TESTS_GECTOR_URL points that run at a specific gector (e.g. a local
    one); otherwise the app's .env gector_endpoint is used.
    """
    reading_client.clear_caches()
    if os.getenv("READING_TESTS_USE_GECTOR") != "1":
        monkeypatch.setattr(reading_client, "_post", fake_gector.post)
    elif os.getenv("READING_TESTS_GECTOR_URL"):
        monkeypatch.setenv("gector_endpoint", os.environ["READING_TESTS_GECTOR_URL"])
    yield
    reading_client.clear_caches()


@pytest.fixture(scope="session")
def fixture_text():
    """Load a sample passage from tests/fixtures/passages/."""
    folder = Path(__file__).parent / "fixtures" / "passages"

    def _load(name):
        return (folder / f"{name}.txt").read_text(encoding="utf-8").strip()

    return _load
