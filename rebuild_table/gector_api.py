"""Client for the gector service's /embed, /center and /word_grades endpoints.

The builder never runs DistilBERT, the centering math, or the word-frequency
grade table itself. gector does, with the exact code its swaps use at request
time, so stored sense vectors and grades always match the runtime.

.env (same names as adjust_client.py):
  gector-endpoint   gector base URL (ADJUST_SERVICE_URL also works)
  ADJUST_API_KEY    shared secret, if the service requires one
"""

from __future__ import annotations

import os

import numpy as np
import requests

EMBED_BATCH = 64      # sentences per /embed call (service cap is 256)
CENTER_BATCH = 200    # word groups per /center call (service cap is 1000)
GRADE_BATCH = 2000    # words per /word_grades call (service cap is 5000)
TIMEOUT_S = 300

_grade_cache: dict[str, int | None] = {}
_service_info: dict = {}


def base_url() -> str:
    url = (os.getenv("gector-endpoint") or os.getenv("ADJUST_SERVICE_URL") or "").strip().rstrip("/")
    if not url:
        raise RuntimeError("gector-endpoint (or ADJUST_SERVICE_URL) must be set in the environment")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    for suffix in ("/adjust", "/fix_grammar", "/health", "/warmup"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url


def _post(path: str, payload: dict) -> dict:
    key = (os.getenv("ADJUST_API_KEY") or "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    response = requests.post(f"{base_url()}{path}", json=payload, headers=headers, timeout=TIMEOUT_S)
    if response.status_code != 200:
        raise RuntimeError(f"gector {path} failed ({response.status_code}): {response.text[:300]}")
    return response.json()


def check() -> None:
    """Fail fast, before any building, if gector is unreachable."""
    _service_info.clear()
    service_info()


def service_info() -> dict:
    """gector's /health (cached): includes the embedding model and vector size."""
    if not _service_info:
        try:
            response = requests.get(f"{base_url()}/health", timeout=30)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise RuntimeError(f"gector is not reachable at {base_url()}: {exc}") from exc
        _service_info.update(response.json())
    return _service_info


def embedding_model() -> str:
    """Model gector embeds with; recorded in vectors_meta.json and each Cosmos doc."""
    model = service_info().get("embedding_model")
    if not model:
        raise RuntimeError("gector /health has no embedding_model; deploy the current gector")
    return model


def vector_dim() -> int:
    dim = service_info().get("vector_dim")
    if not dim:
        raise RuntimeError("gector /health has no vector_dim; deploy the current gector")
    return int(dim)


def embed_targets(items):
    """[(sentence, start, end), ...] -> [unit vector (np.ndarray) or None, ...]."""
    out = []
    for i in range(0, len(items), EMBED_BATCH):
        batch = [{"sentence": s, "start": a, "end": b} for s, a, b in items[i:i + EMBED_BATCH]]
        vectors = _post("/embed", {"items": batch})["vectors"]
        out.extend(None if v is None else np.asarray(v, dtype=np.float32) for v in vectors)
    return out


def center_groups(groups):
    """[[vectors of one word], ...] -> [(mean, centered rows), ...], one per group."""
    out = []
    for i in range(0, len(groups), CENTER_BATCH):
        payload = [{"vectors": np.asarray(g, dtype=float).tolist()} for g in groups[i:i + CENTER_BATCH]]
        for group in _post("/center", {"groups": payload})["groups"]:
            out.append((np.asarray(group["mean"], dtype=float), np.asarray(group["centered"], dtype=float)))
    return out


def center(vectors):
    """One word's vectors -> (its mean, centered rows)."""
    return center_groups([vectors])[0]


def center_vector(vector, mean):
    """Center one vector with a known word mean."""
    payload = {"groups": [{"vectors": [np.asarray(vector, dtype=float).tolist()],
                           "mean": np.asarray(mean, dtype=float).tolist()}]}
    return np.asarray(_post("/center", payload)["groups"][0]["centered"][0], dtype=float)


def word_grades(words):
    """{word: grade or None}; cached, so repeat lookups cost nothing."""
    wanted = [w for w in dict.fromkeys(words) if w not in _grade_cache]
    for i in range(0, len(wanted), GRADE_BATCH):
        _grade_cache.update(_post("/word_grades", {"words": wanted[i:i + GRADE_BATCH]})["grades"])
    return {w: _grade_cache.get(w) for w in words}


def grade_for_word(word):
    return word_grades([word])[word]
