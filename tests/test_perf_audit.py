"""Performance audit gate, coverage math, and image attempt metrics."""

from __future__ import annotations

import time

import pytest

import llm_pipeline
import perf_audit


def test_gate_prod_disables(monkeypatch):
    monkeypatch.setenv("current_env", "prod")
    assert perf_audit.perf_audit_enabled() is False


def test_gate_dev_enables(monkeypatch):
    monkeypatch.setenv("current_env", "dev")
    assert perf_audit.perf_audit_enabled() is True


def test_gate_staging_enables(monkeypatch):
    monkeypatch.setenv("current_env", "staging")
    assert perf_audit.perf_audit_enabled() is True


def test_gate_missing_enables(monkeypatch):
    monkeypatch.delenv("current_env", raising=False)
    # Not prod → enabled (per product decision).
    assert perf_audit.perf_audit_enabled() is True


def test_miss_rate_null_when_nothing_requested():
    assert perf_audit.miss_rate([], []) is None
    assert perf_audit.miss_rate([], ["x"]) is None


def test_miss_rate_fraction():
    assert perf_audit.miss_rate(["a", "b", "c", "d"], ["b", "d"]) == 0.5
    assert perf_audit.miss_rate(["a"], []) == 0.0
    assert perf_audit.miss_rate(["a"], ["a"]) == 1.0


def test_coverage_snapshot_none_when_disabled(monkeypatch):
    monkeypatch.setenv("current_env", "prod")
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", False)
    assert (
        perf_audit.coverage_snapshot(
            vocab_expected=["a"],
            vocab_missed_first=["a"],
            vocab_missed_after=[],
            phonics_expected=["tion"],
            phonics_missed_first=["tion"],
            phonics_missed_after=[],
        )
        is None
    )


def test_image_two_attempts_second_succeeds(monkeypatch):
    monkeypatch.setenv("current_env", "dev")
    # AI illustrations are paused on main; turn the flag on just for this retry test.
    monkeypatch.setattr(llm_pipeline, "AI_IMAGES_ENABLED", True)
    monkeypatch.setattr(llm_pipeline, "PERF_AUDIT_ENABLED", True)
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", True)
    calls = {"n": 0}

    def flaky(_prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return "img-b64"

    monkeypatch.setattr(llm_pipeline, "generate_image", flaky)
    monkeypatch.setattr(llm_pipeline, "IMAGE_MAX_ATTEMPTS", 2)

    image, entry = llm_pipeline._generate_image_with_attempts("draw a cat")
    assert image == "img-b64"
    assert entry is not None
    assert entry["attempts"] == 2
    assert entry.get("succeeded") is True
    assert calls["n"] == 2


def test_stage_entry_null_when_disabled(monkeypatch):
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", False)
    assert perf_audit.stage_entry({"durationMs": 10, "memPeakKb": 1}) is None


def test_stage_entry_includes_cpu_ms(monkeypatch):
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", True)
    entry = perf_audit.stage_entry(
        {"durationMs": 200, "memPeakKb": 10, "cpuMs": 180}
    )
    assert entry["cpuMs"] == 180
    assert entry["durationMs"] == 200


def test_measure_busy_loop_cpu_near_wall(monkeypatch):
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", True)
    with perf_audit.measure("busy") as metrics:
        end = time.perf_counter() + 0.2
        x = 0
        while time.perf_counter() < end:
            x += 1
        assert x > 0
    assert metrics["durationMs"] >= 150
    assert metrics["cpuMs"] is not None
    # Busy loop: CPU should be in the same ballpark as wall time.
    assert metrics["cpuMs"] >= 100
    assert metrics["cpuMs"] <= metrics["durationMs"] + 50


def test_measure_sleep_cpu_near_zero(monkeypatch):
    monkeypatch.setattr(perf_audit, "PERF_AUDIT_ENABLED", True)
    with perf_audit.measure("sleep") as metrics:
        time.sleep(0.2)
    assert metrics["durationMs"] >= 150
    assert metrics["cpuMs"] is not None
    # Sleeping: almost no CPU on this thread.
    assert metrics["cpuMs"] < 50
    assert metrics["cpuMs"] < metrics["durationMs"] / 2


def test_sum_stage_cpu_ms():
    stages = {
        "initial": {"durationMs": 10, "cpuMs": 3},
        "rewrite": None,
        "questions": {"durationMs": 20, "cpuMs": 4},
        "pdf": {"durationMs": 5, "cpuMs": None},
    }
    assert perf_audit.sum_stage_cpu_ms(stages) == 7
    assert perf_audit.sum_stage_duration_ms(stages) == 35


def test_no_rewrite_stage_null_in_audit_shape():
    """Document expected stageMetrics shape when rewrite did not run."""
    stages = {"initial": {"durationMs": 1, "memPeakKb": 1}, "rewrite": None}
    assert stages["rewrite"] is None


def test_ai_images_paused_makes_no_picture_call(monkeypatch):
    monkeypatch.setattr(llm_pipeline, "AI_IMAGES_ENABLED", False)
    calls = {"n": 0}

    def should_not_run(_prompt):
        calls["n"] += 1
        return "img-b64"

    monkeypatch.setattr(llm_pipeline, "generate_image", should_not_run)

    assert llm_pipeline._generate_image_with_attempts("draw a cat") == (None, None)
    assert calls["n"] == 0
