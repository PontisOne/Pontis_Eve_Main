"""Durable job mutation events for the Phase 1 ingestion boundary.

This module deliberately stops at indexing confirmation. It does not select
candidates or schedule recommendation refreshes.
"""

import logging
import os
import uuid
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

MEANINGFUL_JOB_FIELDS = frozenset({
    "title", "description", "requirements", "skills_required", "skills",
    "location", "city", "state", "country", "remote", "remote_policy",
    "employment_type", "experience_required", "experience_level", "salary_range",
    "opportunity_type", "is_active", "status", "job_status",
})


def meaningful_changed_fields(before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
    if before is None:
        return sorted(MEANINGFUL_JOB_FIELDS & set(after))
    return sorted(
        field for field in MEANINGFUL_JOB_FIELDS
        if before.get(field) != after.get(field)
    )


def event_type_for_change(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    changed: list[str],
) -> str | None:
    if before is None:
        return "job_created"
    was_active = bool(before.get("is_active")) and str(before.get("status") or "").lower() not in {"closed", "inactive"}
    is_active = bool(after.get("is_active")) and str(after.get("status") or "").lower() not in {"closed", "inactive"}
    if "is_active" in changed or "status" in changed or "job_status" in changed:
        if not was_active and is_active:
            return "job_activated"
        if was_active and not is_active:
            return "job_deactivated"
    return "job_updated" if changed else None


def job_revision(job: dict[str, Any]) -> str:
    from app.job_ingestion.durable_indexing import job_revision as indexing_revision
    return indexing_revision(job)


async def record_job_change(
    db, *, job_id: str, event_type: str, revision: str, changed_fields: list[str]
) -> str:
    event_id = str(uuid.uuid4())
    await db.execute(
        text("""
            INSERT INTO job_change_events
                (event_id, job_id, event_type, job_revision, changed_fields)
            VALUES (CAST(:event_id AS UUID), CAST(:job_id AS UUID), :event_type,
                    :revision, CAST(:changed_fields AS jsonb))
            ON CONFLICT (job_id, job_revision, event_type) DO NOTHING
        """),
        {"event_id": event_id, "job_id": job_id, "event_type": event_type,
         "revision": revision, "changed_fields": _json(changed_fields)},
    )
    return event_id


def _json(value: Any) -> str:
    import json
    return json.dumps(value, default=str)


async def mark_synchronous_indexing_succeeded(db, job_id: str, revision: str) -> None:
    await db.execute(text("""
            UPDATE job_change_events
            SET status = 'ready', updated_at = now()
            WHERE job_id = CAST(:job_id AS UUID) AND job_revision = :revision
              AND status = 'pending_indexing'
        """), {"job_id": job_id, "revision": revision})
    await db.commit()


async def mark_indexing_failed(db, job_id: str, revision: str, error: str) -> None:
    await db.execute(text("""
        UPDATE job_change_events
        SET status = CASE WHEN attempt_count >= 5 THEN 'dead_letter' ELSE 'failed' END,
            attempt_count = attempt_count + 1,
            next_retry_at = now() + interval '30 seconds',
            last_error = :error, updated_at = now()
        WHERE job_id = CAST(:job_id AS UUID) AND job_revision = :revision
          AND status = 'pending_indexing'
    """), {"job_id": job_id, "revision": revision, "error": error[:1000]})
    await db.commit()


async def process_job_change_events(SessionLocal, *, limit: int = 50) -> int:
    """Confirm indexing and complete Phase 1 events; no candidate work is scheduled."""
    durable = os.getenv("JOB_INDEXING_DURABLE_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
    async with SessionLocal() as db:
        if durable:
            result = await db.execute(text("""
                UPDATE job_change_events e
                SET status = 'succeeded', completed_at = now(), updated_at = now()
                WHERE e.status IN ('pending_indexing', 'ready')
                  AND EXISTS (
                      SELECT 1 FROM job_indexing_work w
                      WHERE w.target_job_id = e.job_id
                        AND w.status = 'succeeded'
                        AND w.desired_revision = e.job_revision
                  )
                RETURNING e.event_id
            """))
        else:
            result = await db.execute(text("""
                UPDATE job_change_events
                SET status = 'succeeded', completed_at = now(), updated_at = now()
                WHERE status = 'ready'
                RETURNING event_id
            """))
        await db.commit()
        return len(result.fetchall())


async def requeue_failed_job_change_events(SessionLocal, *, limit: int = 50) -> int:
    """Return retryable event failures to the indexing-gated queue."""
    async with SessionLocal() as db:
        result = await db.execute(text("""
            UPDATE job_change_events
            SET status = 'pending_indexing', attempt_count = attempt_count + 1,
                next_retry_at = now(), last_error = NULL, updated_at = now()
            WHERE event_id IN (
                SELECT event_id FROM job_change_events
                WHERE status = 'failed' AND next_retry_at <= now()
                  AND attempt_count < 5
                ORDER BY next_retry_at
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
            )
            RETURNING event_id
        """), {"limit": limit})
        await db.commit()
        return len(result.fetchall())
