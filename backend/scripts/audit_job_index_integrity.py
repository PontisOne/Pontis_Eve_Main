"""Read-only PostgreSQL versus Qdrant job-index integrity audit."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.db.infrastructure import SessionLocal
from app.job_ingestion.lifecycle import candidate_visible_where
from app.job_ingestion.qdrant_service import (
    COLLECTION_NAME,
    EMBEDDING_MODEL_NAME,
    EMBEDDING_VERSION,
    VECTOR_SIZE,
    _point_id,
    create_qdrant_client,
    get_qdrant_config,
)

LOGGER = logging.getLogger(__name__)
PAGE_SIZE = 256
EVENT_CHUNK_SIZE = 250


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _append_example(examples: list[Any], value: Any, limit: int = 25) -> None:
    if len(examples) < limit:
        examples.append(value)


def normalize_point_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def vector_dimension(vector: Any) -> int | None:
    if isinstance(vector, (list, tuple)):
        return len(vector)
    if isinstance(vector, Mapping):
        dimensions = {len(value) for value in vector.values() if isinstance(value, (list, tuple))}
        return next(iter(dimensions)) if len(dimensions) == 1 else None
    return None


def classify_point(point: Any, counters: Counter[str], examples: dict[str, list[Any]]) -> str | None:
    """Validate one point; never retain vectors or sensitive payload fields."""
    payload = point.payload if isinstance(point.payload, Mapping) else {}
    raw_job_id = payload.get("job_id")
    point_id = normalize_point_id(point.id)
    if raw_job_id is None or not isinstance(raw_job_id, str) or not raw_job_id.strip():
        counters["missing_job_id_payloads"] += 1
        _append_example(examples["missing_job_id"], str(point.id))
        return None
    job_id = raw_job_id.strip()
    try:
        UUID(job_id)
    except (ValueError, AttributeError):
        counters["invalid_job_id_formats"] += 1
        _append_example(examples["invalid_job_id"], job_id[:100])
        return None
    expected = _point_id(job_id)
    if point_id is None:
        counters["invalid_point_ids"] += 1
        _append_example(examples["invalid_point_id"], str(point.id))
    elif point_id != expected:
        counters["point_id_payload_mismatches"] += 1
        _append_example(examples["point_id_mismatch"], {"job_id": job_id, "point_id": point_id})
    if payload.get("embedding_version") != EMBEDDING_VERSION:
        counters["incorrect_embedding_versions"] += 1
    if payload.get("embedding_model") != EMBEDDING_MODEL_NAME:
        counters["incorrect_embedding_models"] += 1
    if vector_dimension(point.vector) != VECTOR_SIZE:
        counters["invalid_vector_dimensions"] += 1
    return job_id


def _event_sort_key(event: Mapping[str, Any]) -> tuple[int, datetime, str]:
    value = event.get("updated_at") or event.get("created_at")
    if isinstance(value, datetime):
        return (1, value, str(event.get("event_id") or ""))
    if value:
        try:
            return (1, datetime.fromisoformat(str(value).replace("Z", "+00:00")), str(event.get("event_id") or ""))
        except ValueError:
            pass
    return (0, datetime.min, str(event.get("event_id") or ""))


def classify_event_history(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    ordered = sorted(events, key=_event_sort_key, reverse=True)
    latest = ordered[0] if ordered else None
    latest_summary = dict(latest) if latest else {
        "event_id": None,
        "event_type": None,
        "status": None,
        "attempt_count": None,
        "revision": None,
        "created_at": None,
        "updated_at": None,
        "completed_at": None,
    }
    return {
        "events": [dict(event) for event in ordered],
        "latest": latest_summary,
        "historical_failed_count": sum(event.get("status") == "failed" for event in ordered),
        "historical_dead_letter_count": sum(event.get("status") == "dead_letter" for event in ordered),
    }


def current_job_revision(job: Mapping[str, Any]) -> str | None:
    """Compute the repository-defined revision without generating an embedding."""
    try:
        from app.job_ingestion.durable_indexing import job_revision

        return job_revision(dict(job))
    except (KeyError, TypeError, ValueError):
        return None


async def _postgres_read_only_query(query: str, params: dict[str, Any] | None = None):
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        result = await db.execute(text(query), params or {})
        return result.mappings().all()


async def load_postgres_jobs() -> list[dict[str, Any]]:
    visible_predicate = candidate_visible_where("jd")
    rows = await _postgres_read_only_query(
        f"""SELECT jd.*, ({visible_predicate}) AS candidate_visible,
               (NULLIF(BTRIM(jd.job_url), '') IS NOT NULL
                AND BTRIM(jd.job_url) ~* '^https?://[^[:space:]]+$') AS valid_job_url
        FROM job_descriptions AS jd"""
    )
    return [dict(row) for row in rows]


def scroll_qdrant() -> dict[str, Any]:
    """Inventory Qdrant with scroll only and bounded point metadata."""
    client = create_qdrant_client(get_qdrant_config())
    by_point_id: dict[int, str | None] = {}
    by_payload_id: dict[str, list[int | None]] = defaultdict(list)
    counters: Counter[str] = Counter()
    examples: defaultdict[str, list[Any]] = defaultdict(list)
    offset = None
    while True:
        points, offset = client.scroll(collection_name=COLLECTION_NAME, limit=PAGE_SIZE, offset=offset, with_payload=True, with_vectors=True)
        counters["total_points"] += len(points)
        for point in points:
            point_id = normalize_point_id(point.id)
            valid_id = classify_point(point, counters, examples)
            if point_id is not None:
                by_point_id[point_id] = valid_id
            if valid_id is not None:
                by_payload_id[valid_id].append(point_id)
        if offset is None:
            break
    duplicates = {job_id: ids for job_id, ids in by_payload_id.items() if len(ids) > 1}
    counters["distinct_valid_job_ids"] = len(by_payload_id)
    counters["duplicate_payload_job_ids"] = len(duplicates)
    counters["duplicate_points_beyond_first"] = sum(len(ids) - 1 for ids in duplicates.values())
    return {"counters": dict(counters), "by_point_id": by_point_id, "by_payload_id": dict(by_payload_id), "examples": dict(examples)}


async def load_events(job_ids: set[str]) -> dict[str, list[dict[str, Any]]]:
    events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ids = sorted(job_ids)
    for start in range(0, len(ids), EVENT_CHUNK_SIZE):
        chunk = ids[start:start + EVENT_CHUNK_SIZE]
        params = {f"job_id_{i}": value for i, value in enumerate(chunk)}
        placeholders = ", ".join(f":job_id_{i}" for i in range(len(chunk)))
        rows = await _postgres_read_only_query(
            f"""SELECT event_id::text, job_id::text, event_type, status, attempt_count,
                       job_revision, created_at, updated_at, completed_at
                FROM job_change_events WHERE job_id::text IN ({placeholders})""", params
        )
        for row in rows:
            events[str(row["job_id"])].append({
                "event_id": row["event_id"], "event_type": row["event_type"], "status": row["status"],
                "attempt_count": int(row["attempt_count"] or 0), "revision": row["job_revision"],
                "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"]),
                "completed_at": _iso(row["completed_at"]),
            })
    return events


async def load_indexing_work(job_ids: set[str]) -> tuple[bool, dict[str, list[dict[str, Any]]]]:
    exists = await _postgres_read_only_query("SELECT to_regclass('public.job_indexing_work') AS table_name")
    if not exists or exists[0]["table_name"] is None:
        return False, {}
    if not job_ids:
        return True, {}
    params = {f"job_id_{i}": value for i, value in enumerate(sorted(job_ids))}
    placeholders = ", ".join(f":job_id_{i}" for i in range(len(params)))
    rows = await _postgres_read_only_query(
        f"""SELECT target_job_id::text AS job_id, operation, desired_revision, status,
                   attempt_count, last_succeeded_revision, created_at, updated_at,
                   last_succeeded_at, last_error_at
            FROM job_indexing_work WHERE target_job_id::text IN ({placeholders})""", params
    )
    work: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        work[str(row["job_id"])].append({
            "operation": row["operation"], "desired_revision": row["desired_revision"], "status": row["status"],
            "attempt_count": int(row["attempt_count"] or 0), "last_succeeded_revision": row["last_succeeded_revision"],
            "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"]),
            "last_succeeded_at": _iso(row["last_succeeded_at"]), "last_error_at": _iso(row["last_error_at"]),
        })
    return True, dict(work)


async def run_audit() -> dict[str, Any]:
    jobs = await load_postgres_jobs()
    qdrant = scroll_qdrant()
    by_point_id = qdrant.pop("by_point_id")
    by_payload_id = qdrant.pop("by_payload_id")
    job_by_id = {str(job["id"]): job for job in jobs}
    missing_ids = {job_id for job_id in job_by_id if _point_id(job_id) not in by_point_id}
    events = await load_events(missing_ids)
    work_available, work = await load_indexing_work(missing_ids)
    missing_details = []
    for job_id in sorted(missing_ids):
        job = job_by_id[job_id]
        revision = current_job_revision(job)
        history = classify_event_history(events.get(job_id, []))
        for event in history["events"]:
            event["revision_matches_current_job"] = (
                revision is not None and event.get("revision") == revision
            )
        history["latest"]["revision_matches_current_job"] = (
            revision is not None and history["latest"].get("revision") == revision
        )
        missing_details.append({
            "job_id": job_id, "expected_point_id": _point_id(job_id), "ats_type": job.get("ats_type"),
            "created_at": _iso(job.get("created_at")), "updated_at": _iso(job.get("updated_at")),
            "is_active": job.get("is_active"), "status": job.get("status"), "job_status": job.get("job_status"),
            "valid_job_url": bool(job.get("valid_job_url")), "candidate_visible": bool(job.get("candidate_visible")),
            "same_payload_job_id_point_ids": by_payload_id.get(job_id, []),
            "indexing_work": work.get(job_id, []) if work_available else None,
            "current_revision": revision, "event_history": history,
        })
    visible = {str(job["id"]) for job in jobs if job["candidate_visible"]}
    all_ids = set(job_by_id)
    matched = {job_id for job_id in all_ids if _point_id(job_id) in by_point_id}
    return {
        "safety": {"read_only_transaction": True, "writes_performed": False, "qdrant_mutations_called": False,
                   "embeddings_generated": False, "scheduler_triggered": False, "secrets_printed": False},
        "postgresql": {"total_jobs": len(all_ids), "candidate_visible_jobs": len(visible),
                       "non_visible_jobs": len(all_ids - visible), "jobs_with_matching_deterministic_point": len(matched),
                       "jobs_without_matching_deterministic_point": len(all_ids - matched),
                       "candidate_visible_missing_from_qdrant": len(visible - matched),
                       "non_visible_missing_from_qdrant": len((all_ids - visible) - matched)},
        "qdrant": qdrant,
        "comparison": {"qdrant_valid_payload_ids_absent_from_postgresql": len(set(by_payload_id) - all_ids),
                        "missing_jobs": missing_details},
        "indexing_work": {"table_present": work_available},
        "known_succeeded_event_job": next((item for item in missing_details if item["job_id"] == "b741f1bd-a865-4bbb-b5f5-250e74f18883"), None),
    }


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    try:
        print(json.dumps(asyncio.run(run_audit()), indent=2, default=str))
    except Exception as exc:
        LOGGER.error("Read-only audit aborted: %s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
