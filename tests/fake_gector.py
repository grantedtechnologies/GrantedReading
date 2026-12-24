"""Stand-in for gector's reading-level endpoints in unit tests.

Simple, deterministic formulas (not gector's real ones): enough for tests that
need a plausible score and report shape without a running service. Run the
suite with READING_TESTS_USE_GECTOR=1 to use a real gector instead.
"""

import re

_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
_LEVEL_VOCAB = ["observe", "gather", "notice", "explain", "compare", "describe"]


def band(grade):
    if isinstance(grade, bool):
        raise ValueError(f"Invalid grade level: {grade!r}")
    if isinstance(grade, (int, float)):
        number = float(grade)
    else:
        raw = str(grade).strip().lower()
        if raw in ("k", "kg", "kindergarten", "grade_k"):
            number = 0.0
        else:
            match = re.match(r"^(?:grade_)?(\d+)", raw)
            if not match:
                raise ValueError(f"Invalid grade level: {grade!r}")
            number = float(match.group(1))
    if number not in range(13):
        raise ValueError(f"Grade level out of supported range: {grade!r}")
    grade_int = int(number)
    return {
        "label": "grade_k" if grade_int == 0 else f"grade_{grade_int}",
        "display": "Kindergarten" if grade_int == 0 else f"Grade {grade_int}",
        "low": number - 0.5,
        "high": number + 0.5,
        "center": number,
    }


def split(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", str(text).strip()) if s.strip()]


def score(text):
    words = _WORD_RE.findall(text)
    sentences = split(text)
    per_sentence = len(words) / max(1, len(sentences))
    avg_len = sum(map(len, words)) / max(1, len(words))
    grade = max(0.0, min(13.0, 0.4 * per_sentence + 2.5 * (avg_len - 3.5) - 1.0))
    return {
        "estimated_grade": round(grade, 2),
        "confidence": "high" if len(words) >= 50 else "low",
        "mean_log_word_freq": 0.0,
        "mean_sentence_length": round(per_sentence, 2),
        "word_count": len(words),
        "sentence_count": len(sentences),
        "predicted_lexile": 0.0,
    }


def report(text, target_grade):
    b = band(target_grade)
    s = score(text)
    long_words = sorted({w for w in _WORD_RE.findall(text) if len(w) >= 10})
    return {
        **s,
        "target_band": b["display"],
        "target_band_label": b["label"],
        "target_low": b["low"],
        "target_high": b["high"],
        "in_band": b["low"] <= s["estimated_grade"] <= b["high"],
        "below_target": s["estimated_grade"] < b["low"],
        "too_hard": {
            "words": [{"word": w, "reason": "too_hard", "logfreq": 0.0} for w in long_words],
            "sentences": [],
        },
        "too_easy": {"words": [], "sentences": []},
        "level_vocab": list(_LEVEL_VOCAB),
    }


def post(path, payload):
    """Same contract as reading_client._post (ValueError for a bad grade)."""
    if path == "/score":
        target = payload.get("target_grade")
        if target in (None, ""):
            return {"scores": [score(t) for t in payload["texts"]]}
        return {"scores": [report(t, target) for t in payload["texts"]]}
    if path == "/band":
        return band(payload.get("grade"))
    if path == "/vocab":
        limit = payload.get("limit")
        return {"words": _LEVEL_VOCAB[:limit] if limit else list(_LEVEL_VOCAB)}
    if path == "/lexile_to_grade":
        return {"grades": [max(0.0, min(12.0, (float(x) - 100) / 100)) for x in payload["lexiles"]]}
    if path == "/sentences":
        return {"sentences": [split(t) for t in payload["texts"]]}
    raise AssertionError(f"fake gector has no {path}")
