"""Admin-facing performance audit queries and chart wiring.

Aggregate SQL is intentionally stubbed (TODO) — fill in for graphs.
List/detail helpers read the nullable audit columns when present.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

import db
from perf_audit import PERF_AUDIT_ENABLED


def list_events_with_timing(*, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    """Events rows for an admin table (includes durationMs / memPeakKb)."""
    with db.engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT eventid, eventType, teacherid, pilotid, eventTime,
                       entity, entityid, statusCode, errorMessage, success,
                       durationMs, memPeakKb
                FROM Events
                ORDER BY eventTime DESC, eventid DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            {"limit": int(limit), "offset": int(offset)},
        ).mappings().all()
    return [dict(row) for row in rows]


def version_perf_detail(version_id: int) -> dict[str, Any] | None:
    """One version's audit fields for an admin detail pane."""
    with db.engine.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT v.versionid, v.generationid, v.source, v.trueLevel,
                       v.initialLevel, v.rewriteApplied, v.vocabMissRate,
                       v.phonicsMissRate, v.stageMetrics, v.coverageDetail,
                       w.expectedLevel, w.phonics, w.title
                FROM versions v
                JOIN worksheets w ON w.sheetid = v.sheetid
                WHERE v.versionid = :version_id
                """
            ),
            {"version_id": int(version_id)},
        ).mappings().first()
    if row is None:
        return None
    detail = dict(row)
    for key in ("stageMetrics", "coverageDetail"):
        val = detail.get(key)
        if isinstance(val, str):
            import json

            try:
                detail[key] = json.loads(val)
            except Exception:
                pass
    return detail


def stage_duration_percentiles(
    *,
    stage: str,
    date_from: str | None = None,
    date_to: str | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Per-stage duration p50/p95 for admin charts.

    TODO: Implement aggregate SQL over versions.stageMetrics->>'$.{stage}.durationMs'
    filtered by versions.createdAt / sessions.appVersion. Return
    {"stage": stage, "p50_ms": …, "p95_ms": …, "n": …}.
    """
    del date_from, date_to, app_version
    return {
        "stage": stage,
        "p50_ms": None,
        "p95_ms": None,
        "n": 0,
        "todo": "Write percentile SQL over versions.stageMetrics JSON paths.",
    }


def rewrite_rate(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Share of versions with rewriteApplied = true.

    TODO: COUNT/AVG over versions.rewriteApplied with date + app version filters.
    """
    del date_from, date_to, app_version
    return {
        "rewrite_rate": None,
        "n": 0,
        "todo": "AVG(rewriteApplied) filtered by createdAt / app version.",
    }


def level_hit_rate(
    *,
    tolerance: float = 0.5,
    date_from: str | None = None,
    date_to: str | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Fraction where |trueLevel − expectedLevel| <= tolerance.

    TODO: Join versions to worksheets; compute hit rate. Do not store the
    derived hit flag on the row.
    """
    del date_from, date_to, app_version
    return {
        "tolerance": tolerance,
        "hit_rate": None,
        "n": 0,
        "todo": "AVG(|trueLevel - expectedLevel| <= tolerance) with filters.",
    }


def avg_miss_rates(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    app_version: str | None = None,
) -> dict[str, Any]:
    """Average vocab/phonics miss rates (ignoring NULL = not requested).

    TODO: AVG(vocabMissRate), AVG(phonicsMissRate) where each is NOT NULL.
    """
    del date_from, date_to, app_version
    return {
        "avg_vocab_miss_rate": None,
        "avg_phonics_miss_rate": None,
        "n_vocab": 0,
        "n_phonics": 0,
        "todo": "AVG miss-rate columns excluding NULL.",
    }


def charts_bundle(**filters) -> dict[str, Any]:
    """Payload an admin chart page can consume. Empty when audit is off."""
    if not PERF_AUDIT_ENABLED:
        return {"enabled": False}
    return {
        "enabled": True,
        "stage_duration": {
            stage: stage_duration_percentiles(stage=stage, **filters)
            for stage in ("initial", "rewrite", "image", "pdf")
        },
        "rewrite_rate": rewrite_rate(**filters),
        "level_hit_rate": level_hit_rate(**filters),
        "avg_miss_rates": avg_miss_rates(**filters),
    }
