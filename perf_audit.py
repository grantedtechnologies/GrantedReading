"""Non-prod generation performance / coverage audit helpers.

Enabled when ``current_env`` is anything other than ``prod`` (case-insensitive).
When ``current_env`` is ``prod``, record nothing new, start no tracemalloc, and
callers must omit metrics from API responses and templates.

Memory note: tracemalloc is process-wide and only tracks Python allocations, so
``memPeakKb`` is approximate—especially with concurrent requests in one process.
External work (LLM APIs, Runpod GPU) is not captured in memory; it shows up in
duration.

CPU note: ``cpuMs`` uses ``time.thread_time()`` (this thread only). It excludes
network waits and sleeps. Other threads / C-extension worker threads inside a
stage are not counted unless measured there and added back.
"""

from __future__ import annotations

import logging
import os
import time
import tracemalloc
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger(__name__)


def _current_env() -> str:
    return (os.getenv("current_env") or "").strip().lower()


def perf_audit_enabled() -> bool:
    """True unless current_env is explicitly prod."""
    return _current_env() != "prod"


PERF_AUDIT_ENABLED = perf_audit_enabled()


def ensure_tracemalloc_started() -> None:
    """Start tracemalloc once at app import when audit is enabled."""
    if not PERF_AUDIT_ENABLED:
        return
    if not tracemalloc.is_tracing():
        tracemalloc.start()


def _thread_cpu_ms_delta(t0: float | None) -> int | None:
    """Return elapsed thread CPU ms, or None if timing failed / unavailable."""
    if t0 is None:
        return None
    try:
        return int(round((time.thread_time() - t0) * 1000))
    except Exception:
        logger.exception("thread_time CPU delta failed")
        return None


@contextmanager
def measure(stage: str | None = None) -> Iterator[dict[str, Any]]:
    """Yield a metrics dict filled with durationMs / memPeakKb / cpuMs on exit.

    Duration is always timed cheaply. Memory peak and CPU are only tracked when
    the audit is enabled. Metrics collection never raises out of this manager.
    """
    del stage  # label for call-site clarity; not stored on the dict itself
    out: dict[str, Any] = {"durationMs": 0, "memPeakKb": None, "cpuMs": None}
    t0 = time.perf_counter()
    cpu0: float | None = None
    if PERF_AUDIT_ENABLED:
        try:
            cpu0 = time.thread_time()
        except Exception:
            logger.exception("thread_time start failed")
            cpu0 = None
        try:
            if tracemalloc.is_tracing():
                tracemalloc.reset_peak()
        except Exception:
            logger.exception("tracemalloc reset_peak failed")
    try:
        yield out
    finally:
        try:
            out["durationMs"] = int(round((time.perf_counter() - t0) * 1000))
        except Exception:
            logger.exception("duration timing failed")
            out["durationMs"] = 0
        if PERF_AUDIT_ENABLED:
            out["cpuMs"] = _thread_cpu_ms_delta(cpu0)
            try:
                if tracemalloc.is_tracing():
                    _current, peak = tracemalloc.get_traced_memory()
                    del _current
                    out["memPeakKb"] = int(peak // 1024)
            except Exception:
                logger.exception("tracemalloc peak read failed")


def stage_entry(metrics: dict[str, Any], **extra: Any) -> dict[str, Any] | None:
    """Build a stageMetrics entry, or None when audit is disabled."""
    if not PERF_AUDIT_ENABLED:
        return None
    try:
        entry = {
            "durationMs": int(metrics.get("durationMs") or 0),
            "memPeakKb": metrics.get("memPeakKb"),
            "cpuMs": metrics.get("cpuMs"),
        }
        entry.update(extra)
        return entry
    except Exception:
        logger.exception("stage_entry build failed")
        return None


def sum_stage_cpu_ms(stage_metrics: dict[str, Any] | None) -> int | None:
    """Sum cpuMs across stage entries; None if nothing recorded."""
    if not stage_metrics:
        return None
    total = 0
    saw = False
    for stage in stage_metrics.values():
        if not isinstance(stage, dict):
            continue
        cpu = stage.get("cpuMs")
        if cpu is None:
            continue
        saw = True
        total += int(cpu)
    return total if saw else None


def sum_stage_duration_ms(stage_metrics: dict[str, Any] | None) -> int | None:
    if not stage_metrics:
        return None
    total = 0
    saw = False
    for stage in stage_metrics.values():
        if not isinstance(stage, dict):
            continue
        if stage.get("durationMs") is None:
            continue
        saw = True
        total += int(stage["durationMs"])
    return total if saw else None


def miss_rate(expected: list[str], missed: list[str]) -> float | None:
    """Fraction missed, or None when nothing was requested."""
    if not expected:
        return None
    return round(len(missed) / len(expected), 4)


def coverage_snapshot(
    *,
    vocab_expected: list[str],
    vocab_missed_first: list[str],
    vocab_missed_after: list[str] | None,
    phonics_expected: list[str],
    phonics_missed_first: list[str],
    phonics_missed_after: list[str] | None,
) -> dict[str, Any] | None:
    if not PERF_AUDIT_ENABLED:
        return None
    return {
        "vocab": {
            "expected": list(vocab_expected),
            "missedFirstDraft": list(vocab_missed_first),
            "missedAfterRewrite": (
                None if vocab_missed_after is None else list(vocab_missed_after)
            ),
        },
        "phonics": {
            "expected": list(phonics_expected),
            "missedFirstDraft": list(phonics_missed_first),
            "missedAfterRewrite": (
                None if phonics_missed_after is None else list(phonics_missed_after)
            ),
        },
    }
