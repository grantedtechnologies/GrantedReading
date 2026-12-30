"""Client for the rewrite microservice (the gector repo on Railway).

One call levels a draft: the service pulls word vectors from Cosmos, splits
long sentences, swaps hard words, and runs GECToR grammar repair.

.env:
  gector_endpoint      base URL, e.g. https://<service>.up.railway.app
                       (ADJUST_SERVICE_URL also works)
  ADJUST_API_KEY       optional shared secret (must match the service's ADJUST_API_KEY)
  ADJUST_TIMEOUT_S     optional request timeout (default 120)

Never raises: on any failure the draft comes back unchanged with stats["error"].
"""

from __future__ import annotations

import logging
import os
import threading

import requests

logger = logging.getLogger(__name__)


def _base_url() -> str:
    # Accepts "gector-production.up.railway.app", a full https URL, or one
    # ending in /adjust or /fix_grammar; all become the service root.
    url = (os.getenv("gector_endpoint") or os.getenv("ADJUST_SERVICE_URL") or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    for suffix in ("/adjust", "/fix_grammar", "/health", "/warmup"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url


def _headers() -> dict:
    key = (os.getenv("ADJUST_API_KEY") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def enabled() -> bool:
    if not _base_url():
        return False
    try:
        from ai_fixtures import mock_ai_enabled

        # Mock/e2e runs must never hit the real service (it writes to Cosmos).
        return not mock_ai_enabled()
    except Exception:
        return True


def adjust(text: str, reading_level, protected_terms=None, run_id=None) -> tuple[str, dict]:
    """Send the draft to /adjust. Returns (text, stats)."""
    if not enabled():
        return text, {"skipped": "gector_endpoint not set" if not _base_url() else "mock AI"}
    try:
        resp = requests.post(
            f"{_base_url()}/adjust",
            json={
                "text": text,
                "reading_level": str(reading_level),
                "protected_terms": list(protected_terms or []),
                "run_id": run_id,
            },
            headers=_headers(),
            timeout=float(os.getenv("ADJUST_TIMEOUT_S") or 240),
        )
        resp.raise_for_status()
        data = resp.json()
        new_text = (data.get("text") or "").strip()
        return (new_text or text), data.get("stats") or {}
    except Exception as exc:
        logger.exception("Adjustment service call failed; keeping the draft")
        return text, {"error": str(exc)}


def warm_async() -> None:
    """Fire-and-forget /warmup: loads the service's models and wakes Qwen."""
    if not enabled():
        return

    def _run():
        try:
            requests.post(f"{_base_url()}/warmup", headers=_headers(), timeout=10)
        except Exception:
            logger.exception("Adjustment service warm-up failed")

    threading.Thread(target=_run, daemon=True).start()
