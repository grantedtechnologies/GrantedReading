"""Reading-level scoring for the app. Every number comes from the gector service.

Same names the app used from the old reading_level package (score_text,
analyze_passage, target_band, vocab_for_level, ...). The formulas, grade bands
and word-frequency table live only in gector; this module calls its
/score, /band, /vocab, /lexile_to_grade and /sentences endpoints.

.env (same names as adjust_client.py):
  gector_endpoint     gector base URL (ADJUST_SERVICE_URL also works)
  ADJUST_API_KEY      shared secret, if the service requires one
  READING_TIMEOUT_S   optional per-call timeout in seconds (default 30)

Errors: an invalid grade raises ValueError, as before. If gector is not set,
unreachable, or can't score, ReadingLevelError (reason "scoring_unavailable"
unless gector gave a reason).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from functools import lru_cache
from typing import Any

import requests

import adjust_client

LEVEL_VOCAB_PROMPT_LIMIT = 180
# Question stems are short; allow a wider band when scoring them.
QUESTION_BAND_TOLERANCE = 1.5
MAX_TEXTS = 100  # gector's per-call cap for /score and /sentences


class ReadingLevelError(Exception):
    """Raised when leveling cannot finish (scoring unavailable, rewrite unavailable, etc.)."""

    def __init__(self, message, *, reason=None, score=None, band=None):
        super().__init__(message)
        self.reason = reason
        self.score = score
        self.band = band


@dataclass(frozen=True)
class Band:
    label: str
    display: str
    low: float
    high: float

    @property
    def center(self) -> float:
        return (self.low + self.high) / 2.0


@dataclass(frozen=True)
class ReadingLevelScore:
    estimated_grade: float
    confidence: str  # "high" or "low"
    mean_log_word_freq: float
    mean_sentence_length: float
    word_count: int
    sentence_count: int
    predicted_lexile: float


_SCORE_FIELDS = tuple(f.name for f in fields(ReadingLevelScore))


def _post(path: str, payload: dict) -> dict:
    url = adjust_client._base_url()
    if not url:
        raise ReadingLevelError(
            "gector_endpoint is not set, so reading-level scoring is unavailable",
            reason="scoring_unavailable",
        )
    try:
        response = requests.post(
            f"{url}{path}",
            json=payload,
            headers=adjust_client._headers(),
            timeout=float(os.getenv("READING_TIMEOUT_S") or 30),
        )
    except requests.RequestException as exc:
        raise ReadingLevelError(
            f"Reading-level service is unreachable: {exc}", reason="scoring_unavailable"
        ) from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code == 200:
        return data
    if data.get("error_type") == "invalid_grade":
        raise ValueError(data.get("error") or "Invalid grade level")
    raise ReadingLevelError(
        f"Reading-level service error ({response.status_code}): "
        f"{data.get('error') or response.text[:200]}",
        reason=data.get("reason") or "scoring_unavailable",
    )


def _score_from(data: dict) -> ReadingLevelScore:
    return ReadingLevelScore(**{name: data[name] for name in _SCORE_FIELDS})


def _band_from(data: dict) -> Band:
    return Band(label=data["label"], display=data["display"], low=data["low"], high=data["high"])


def score_texts(texts: list[str]) -> list[ReadingLevelScore]:
    """Score many texts in as few calls as possible."""
    texts = [str(t) for t in texts]
    out = []
    for i in range(0, len(texts), MAX_TEXTS):
        data = _post("/score", {"texts": texts[i:i + MAX_TEXTS]})
        out.extend(_score_from(s) for s in data["scores"])
    return out


def score_text(text: str) -> ReadingLevelScore:
    return score_texts([text])[0]


def analyze_passage(text: str, target_grade: int | float | str) -> dict[str, Any]:
    """Full report for the rewriter: score, band, offenders, level vocab.

    Same keys as gector's report, plus "score" and "band" objects.
    """
    report = dict(_post("/score", {"texts": [str(text)], "target_grade": target_grade})["scores"][0])
    report["score"] = _score_from(report)
    report["band"] = Band(
        label=report["target_band_label"],
        display=report["target_band"],
        low=report["target_low"],
        high=report["target_high"],
    )
    return report


def report_as_json(report: dict[str, Any]) -> dict[str, Any]:
    skip = {"score", "band"}
    return {k: v for k, v in report.items() if k not in skip}


@lru_cache(maxsize=64)
def _band(grade_level) -> Band:
    return _band_from(_post("/band", {"grade": grade_level}))


def target_band(grade_level: int | str) -> Band:
    if isinstance(grade_level, bool):
        raise ValueError(f"Invalid grade level: {grade_level!r}")
    return _band(grade_level)


def in_band(score, band: Band) -> bool:
    return band.low <= score.estimated_grade <= band.high


def widen(band: Band, tolerance: float) -> Band:
    return Band(
        label=band.label,
        display=band.display,
        low=band.low - tolerance,
        high=band.high + tolerance,
    )


@lru_cache(maxsize=64)
def _vocab(grade: float, limit: int | None) -> tuple[str, ...]:
    return tuple(_post("/vocab", {"grade": grade, "limit": limit})["words"])


def vocab_for_level(grade: float, *, limit: int | None = None) -> list[str]:
    """Words that sit at a grade (gector's default limit when limit is None)."""
    return list(_vocab(float(grade), limit))


@lru_cache(maxsize=256)
def lexile_to_grade(lexile: float) -> float:
    return _post("/lexile_to_grade", {"lexiles": [float(lexile)]})["grades"][0]


@lru_cache(maxsize=256)
def _sentences(text: str) -> tuple[str, ...]:
    return tuple(_post("/sentences", {"texts": [text]})["sentences"][0])


def split_sentences(text: str) -> list[str]:
    """Sentences the way gector's scorer counts them."""
    return list(_sentences(str(text)))


def clear_caches() -> None:
    for cached in (_band, _vocab, lexile_to_grade, _sentences):
        cached.cache_clear()
