import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from app.job_ingestion.feature_flags import provider_enabled
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL = 25
MAX_LOGGED_JOB_FAILURES = 3
FANTASTIC_MAX_ACCEPTED_JOBS_PER_RUN = 500
FANTASTIC_MAX_ACCEPTED_JOBS_PER_FEED = 250
IST = ZoneInfo("Asia/Kolkata")
# Run at 00:00, 06:00, 12:00, and 18:00 IST.
SYNC_HOURS_IST = "0,6,12,18"
FANTASTIC_SYNC_HOUR_IST = 14
THEIRSTACK_SYNC_HOUR_IST = 6


def _scheduler_enabled() -> bool:
    """Return whether automatic job pulling is enabled.

    The production schedule is enabled by default. Set
    ``JOB_SCHEDULER_ENABLED=false`` only when intentionally pausing ingestion.
    """
    return os.getenv("JOB_SCHEDULER_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


METADATA_RETRY_BATCH_SIZE = 25

_scheduler: AsyncIOScheduler | None = None
_sync_lock: asyncio.Lock | None = None


async def reconcile_missing_ats_jobs(
    db, *, company_registry_id, ats_type: str, current_ats_ids: set[str]
) -> list[str]:
    """Close jobs absent from a *complete successful* current ATS board.

    The registry foreign key scopes this to one configured board, avoiding
    accidental cross-company deactivation where display names collide.
    """
    # These collectors return the complete public board in one response.  Do
    # not add bounded/search-feed providers here: absence from those feeds is
    # not evidence that a stored job closed.
    if ats_type in {
        "ashby",
        "lever",
        "greenhouse",
        "workable",
    } and not provider_enabled(ats_type):
        logger.info(
            "[job-lifecycle] provider=%s reconciliation skipped because "
            "provider is disabled",
            ats_type,
        )
        return []
    if ats_type not in {"ashby", "lever", "greenhouse", "workable"}:
        logger.info(
            "[job-lifecycle] provider=%s snapshot_status=unsupported_for_"
            "reconciliation "
            "pages_fetched=0 jobs_seen=%d jobs_closed=0 jobs_reactivated=0 "
            "jobs_skipped=0 "
            "reason=provider_response_is_not_a_complete_board_snapshot",
            ats_type,
            len(current_ats_ids),
        )
        return []
    stored = await db.execute(
        text("""
        SELECT id, ats_job_id
        FROM job_descriptions
        WHERE company_registry_id = :company_registry_id
          AND LOWER(ats_type) = :ats_type
          AND is_active IS TRUE
    """),
        {"company_registry_id": company_registry_id, "ats_type": ats_type},
    )
    missing = [
        str(row[0])
        for row in stored.fetchall()
        if str(row[1] or "").strip() not in current_ats_ids
    ]
    if not missing:
        logger.info(
            "[job-lifecycle] provider=%s snapshot_status=complete pages_fetched=1 "
            "jobs_seen=%d jobs_closed=0 jobs_reactivated=0 jobs_skipped=0 reason=none",
            ats_type,
            len(current_ats_ids),
        )
        return []
    from app.job_ingestion.durable_indexing import (
        durable_indexing_enabled,
        session_job_advisory_lock,
    )
    from app.job_ingestion.job_change_events import record_job_change

    for job_id in missing:
        if durable_indexing_enabled():
            async with session_job_advisory_lock(db, job_id):
                await db.execute(text("""
                    UPDATE job_descriptions
                    SET is_active = FALSE, status = 'closed', job_status = 'closed', """
                "updated_at = NOW()\n"
                """                    WHERE id = CAST(:job_id AS UUID)
                """), {"job_id": job_id})
                from app.job_ingestion.durable_indexing import enqueue_indexing_work
                await enqueue_indexing_work(
                    db, job_id, operation="delete", lock_held=True
                )
        else:
            await db.execute(text("""
                UPDATE job_descriptions
                SET is_active = FALSE, status = 'closed', job_status = 'closed', """
            "updated_at = NOW()\n"
            """                WHERE id = CAST(:job_id AS UUID)
            """), {"job_id": job_id})
        await record_job_change(
            db,
            job_id=job_id,
            event_type="job_deactivated",
            revision=f"delete:{job_id}",
            changed_fields=["is_active", "status", "job_status"],
        )
    logger.info(
        "[job-lifecycle] provider=%s snapshot_status=complete pages_fetched=1 "
        "jobs_seen=%d jobs_closed=%d jobs_reactivated=0 jobs_skipped=0 "
        "reason=missing_from_complete_board",
        ats_type,
        len(current_ats_ids),
        len(missing),
    )
    # Preserve recommendation/application history while removing it from all
    # candidate-visible paths.
    await db.execute(
        text("""
        UPDATE candidate_job_recommendations
        SET hidden_at = COALESCE(hidden_at, NOW())
        WHERE job_id = ANY(CAST(:job_ids AS uuid[]))
    """),
        {"job_ids": missing},
    )
    return missing


async def _close_confirmed_jobs(
    db, *, ats_type: str, ats_job_ids: set[str]
) -> list[str]:
    """Close only provider-confirmed jobs and preserve their history."""
    if not ats_job_ids:
        return []
    result = await db.execute(
        text("""
        SELECT id, ats_job_id
        FROM job_descriptions
        WHERE LOWER(ats_type) = :ats_type
          AND is_active IS TRUE
          AND ats_job_id = ANY(:ats_job_ids)
    """),
        {"ats_type": ats_type, "ats_job_ids": list(ats_job_ids)},
    )
    db_ids = [str(row[0]) for row in result.fetchall()]
    if not db_ids:
        return []
    from app.job_ingestion.durable_indexing import (
        durable_indexing_enabled,
        session_job_advisory_lock,
    )
    from app.job_ingestion.job_change_events import record_job_change

    for job_id in db_ids:
        if durable_indexing_enabled():
            async with session_job_advisory_lock(db, job_id):
                await db.execute(text("""
                    UPDATE job_descriptions
                    SET is_active = FALSE, status = 'closed', job_status = 'closed', """
                "updated_at = NOW()\n"
                """                    WHERE id = CAST(:job_id AS UUID)
                """), {"job_id": job_id})
                await db.execute(text("""
                    UPDATE candidate_job_recommendations
                    SET hidden_at = COALESCE(hidden_at, NOW())
                    WHERE job_id = CAST(:job_id AS UUID)
                """), {"job_id": job_id})
                from app.job_ingestion.durable_indexing import enqueue_indexing_work
                await enqueue_indexing_work(
                    db, job_id, operation="delete", lock_held=True
                )
        else:
            await db.execute(text("""
                UPDATE job_descriptions
                SET is_active = FALSE, status = 'closed', job_status = 'closed', """
            "updated_at = NOW()\n"
            """                WHERE id = CAST(:job_id AS UUID)
            """), {"job_id": job_id})
            await db.execute(text("""
                UPDATE candidate_job_recommendations
                SET hidden_at = COALESCE(hidden_at, NOW())
                WHERE job_id = CAST(:job_id AS UUID)
            """), {"job_id": job_id})
        await record_job_change(
            db,
            job_id=job_id,
            event_type="job_deactivated",
            revision=f"delete:{job_id}",
            changed_fields=["is_active", "status", "job_status"],
        )
    return db_ids


async def cleanup_fantastic_expired_jobs() -> dict[str, int]:
    """Apply only IDs explicitly returned by Fantastic's expiration feed."""
    from app.job_ingestion.connectors.fantastic import FantasticClient

    checked = confirmed = already_closed = unresolved = 0
    try:
        expired_ids = await FantasticClient().fetch_expired_ats_ids("1d")
        checked = len(expired_ids)
        SessionLocal = _get_session_local()
        async with SessionLocal() as db:
            closed_db_ids = await _close_confirmed_jobs(
                db, ats_type="fantastic", ats_job_ids=set(expired_ids)
            )
            await db.commit()
            confirmed = len(closed_db_ids)
            unresolved = max(0, checked - confirmed)
            for job_id in closed_db_ids:
                try:
                    if os.getenv("JOB_INDEXING_DURABLE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
                        continue
                    from app.job_ingestion.qdrant_service import delete_job_embedding

                    delete_job_embedding(job_id)
                    from app.job_ingestion.job_change_events import (
                        mark_synchronous_indexing_succeeded,
                    )

                    await mark_synchronous_indexing_succeeded(
                        db, job_id, f"delete:{job_id}"
                    )
                except Exception as exc:
                    logger.warning(
                        "[job-lifecycle] provider=fantastic qdrant_cleanup_failed job_id=%s error=%s",
                        job_id,
                        exc,
                    )
    except Exception as exc:
        logger.error(
            "[job-lifecycle] provider=fantastic checked_at=%s jobs_checked=%d jobs_confirmed_closed=0 jobs_already_closed=0 jobs_unresolved=0 errors=1 reason=%s",
            datetime.now(IST).isoformat(),
            checked,
            exc,
        )
        return {
            "jobs_checked": checked,
            "jobs_confirmed_closed": 0,
            "jobs_already_closed": 0,
            "jobs_unresolved": 0,
            "errors": 1,
        }
    logger.info(
        "[job-lifecycle] provider=fantastic checked_at=%s jobs_checked=%d jobs_confirmed_closed=%d jobs_already_closed=0 jobs_unresolved=%d errors=0",
        datetime.now(IST).isoformat(),
        checked,
        confirmed,
        unresolved,
    )
    return {
        "jobs_checked": checked,
        "jobs_confirmed_closed": confirmed,
        "jobs_already_closed": already_closed,
        "jobs_unresolved": unresolved,
        "errors": 0,
    }


async def cleanup_theirstack_closed_jobs() -> dict[str, int]:
    """Batch exact TheirStack ID lookups and close explicit closed_at rows only."""
    from app.job_ingestion.connectors.theirstack import TheirStackClient

    SessionLocal = _get_session_local()
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
            SELECT ats_job_id FROM job_descriptions
            WHERE LOWER(ats_type) = 'theirstack' AND is_active IS TRUE AND ats_job_id IS NOT NULL
        """)
        )
        stored_ids = [
            str(row[0]).strip()
            for row in result.fetchall()
            if str(row[0]).strip().isdigit()
        ]
    checked = confirmed = unresolved = errors = 0
    try:
        client = TheirStackClient()
        for offset in range(0, len(stored_ids), 100):
            batch = stored_ids[offset : offset + 100]
            jobs = await client.fetch_jobs_by_ids(batch)
            checked += len(batch)
            closed_ids = {
                str(job.get("id")).strip()
                for job in jobs
                if job.get("closed_at") is not None
            }
            if closed_ids:
                async with SessionLocal() as db:
                    closed_db_ids = await _close_confirmed_jobs(
                        db, ats_type="theirstack", ats_job_ids=closed_ids
                    )
                    await db.commit()
                    confirmed += len(closed_db_ids)
                    for job_id in closed_db_ids:
                        try:
                            if os.getenv("JOB_INDEXING_DURABLE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
                                continue
                            from app.job_ingestion.qdrant_service import (
                                delete_job_embedding,
                            )

                            delete_job_embedding(job_id)
                            from app.job_ingestion.job_change_events import (
                                mark_synchronous_indexing_succeeded,
                            )

                            await mark_synchronous_indexing_succeeded(
                                db, job_id, f"delete:{job_id}"
                            )
                        except Exception as exc:
                            logger.warning(
                                "[job-lifecycle] provider=theirstack qdrant_cleanup_failed job_id=%s error=%s",
                                job_id,
                                exc,
                            )
            unresolved += len(set(batch) - closed_ids)
    except Exception as exc:
        errors = 1
        logger.error(
            "[job-lifecycle] provider=theirstack checked_at=%s jobs_checked=%d jobs_confirmed_closed=%d jobs_already_closed=0 jobs_unresolved=%d errors=1 reason=%s",
            datetime.now(IST).isoformat(),
            checked,
            confirmed,
            unresolved,
            exc,
        )
    else:
        logger.info(
            "[job-lifecycle] provider=theirstack checked_at=%s jobs_checked=%d jobs_confirmed_closed=%d jobs_already_closed=0 jobs_unresolved=%d errors=0",
            datetime.now(IST).isoformat(),
            checked,
            confirmed,
            unresolved,
        )
    return {
        "jobs_checked": checked,
        "jobs_confirmed_closed": confirmed,
        "jobs_already_closed": 0,
        "jobs_unresolved": unresolved,
        "errors": errors,
    }


def _complete_board_payload(jobs) -> tuple[bool, set[str]]:
    """Reject malformed/incomplete payloads; an empty valid list means no jobs."""
    if not isinstance(jobs, list):
        return False, set()
    ids = set()
    for job in jobs:
        job_id = (
            str(job.get("ats_job_id") or "").strip() if isinstance(job, dict) else ""
        )
        if not job_id:
            return False, set()
        ids.add(job_id)
    return True, ids


def _get_session_local():
    """Return the authoritative application database session factory."""
    from app.db.infrastructure import SessionLocal

    return SessionLocal


async def sync_jobs() -> None:
    """Fetch and upsert jobs for every active company in company_registry."""
    from app.job_ingestion.collect_jobs import JobCollector
    from app.job_ingestion.job_ingestion_service import (
        find_existing_ats_job,
        upsert_ats_job,
    )
    from app.job_ingestion.job_skill_extraction import (
        extract_missing_job_skills,
        has_sufficient_deterministic_metadata,
    )

    SessionLocal = _get_session_local()
    collector = JobCollector()

    logger.info("[job-scheduler] sync started")

    try:
        await retry_pending_metadata_extraction()
    except Exception as exc:
        # Metadata retries are auxiliary to the provider sync; one database or
        # row-level problem must not prevent the normal ATS cycle.
        logger.error(
            "[job-scheduler] pending metadata retry pass failed: %s", exc, exc_info=True
        )

    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                SELECT id, company_name, ats_type, identifier
                FROM company_registry
                WHERE is_active = TRUE
            """)
        )
        companies = result.mappings().fetchall()

    logger.info("[job-scheduler] %d active companies found", len(companies))

    for company in companies:
        company_id = company["id"]
        company_name = company["company_name"]
        ats_type = company["ats_type"]
        identifier = company["identifier"]

        logger.info("[job-scheduler] syncing company=%s ats=%s", company_name, ats_type)

        normalized_ats_type = str(ats_type or "").strip().casefold()
        if not provider_enabled(normalized_ats_type):
            logger.info(
                "[job-scheduler] skipping disabled provider company=%s ats=%s",
                company_name,
                normalized_ats_type,
            )
            continue

        try:
            jobs = collector.collect_company_jobs(ats_type, identifier, company_name)
        except Exception as exc:
            logger.error(
                "[job-scheduler] failed to fetch jobs for company=%s: %s",
                company_name,
                exc,
                exc_info=True,
            )
            continue

        complete, current_ats_ids = _complete_board_payload(jobs)
        if not complete:
            logger.error(
                "[job-scheduler] incomplete ATS payload for company=%s; reconciliation skipped",
                company_name,
            )
            continue

        total = len(jobs)
        logger.info("[job-scheduler] fetched %d jobs for %s", total, company_name)

        inserted = 0
        skipped = 0
        failed = 0
        logged_failures = 0

        async with SessionLocal() as db:
            for job in jobs:
                job_ats_id = str(job.get("ats_job_id") or "")
                try:
                    existing = await find_existing_ats_job(
                        db, str(job.get("ats_type") or ""), job_ats_id
                    )
                    if _existing_ats_job_needs_extraction(
                        job, existing, has_sufficient_deterministic_metadata
                    ):
                        job = await extract_missing_job_skills(job)
                    else:
                        skipped += 1
                    await upsert_ats_job(db, job, existing_job=existing)
                    inserted += 1
                    if inserted % PROGRESS_INTERVAL == 0:
                        logger.info(
                            "[job-scheduler] inserted %d new jobs for %s so far",
                            inserted,
                            company_name,
                        )
                except Exception as exc:
                    failed += 1
                    # A provider-wide schema failure can affect every job on
                    # a board.  Keep enough examples for diagnosis without
                    # exhausting Railway's log-rate allowance.
                    if logged_failures < MAX_LOGGED_JOB_FAILURES:
                        logger.error(
                            "[job-scheduler] failed job id=%s title=%r for company=%s: %s",
                            job_ats_id,
                            job.get("title"),
                            company_name,
                            exc,
                        )
                        logged_failures += 1
                    elif logged_failures == MAX_LOGGED_JOB_FAILURES:
                        logger.error(
                            "[job-scheduler] additional per-job failures for company=%s are suppressed",
                            company_name,
                        )
                        logged_failures += 1
                    try:
                        await db.rollback()
                    except Exception:
                        pass

            synced_at_updated = False
            if failed == 0:
                try:
                    missing_ids = await reconcile_missing_ats_jobs(
                        db,
                        company_registry_id=company_id,
                        ats_type=str(ats_type).lower(),
                        current_ats_ids=current_ats_ids,
                    )
                    await db.execute(
                        text("""
                            UPDATE company_registry
                            SET last_synced_at = NOW()
                            WHERE id = :id
                        """),
                        {"id": company_id},
                    )
                    await db.commit()
                    synced_at_updated = True
                    for job_id in missing_ids:
                        try:
                            if os.getenv("JOB_INDEXING_DURABLE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
                                continue
                            from app.job_ingestion.qdrant_service import (
                                delete_job_embedding,
                            )

                            delete_job_embedding(job_id)
                        except Exception as exc:
                            # DB eligibility and hidden recommendations remain the safety net.
                            logger.warning(
                                "[job-scheduler] Qdrant delete failed for job_id=%s: %s",
                                job_id,
                                exc,
                            )
                except Exception as exc:
                    logger.error(
                        "[job-scheduler] failed to update last_synced_at for company=%s: %s",
                        company_name,
                        exc,
                    )

        logger.info(
            "[job-scheduler] ATS returned %d jobs",
            total,
        )
        logger.info("[job-scheduler] Existing jobs skipped: %d", skipped)
        logger.info("[job-scheduler] New jobs inserted: %d", inserted)
        logger.info("[job-scheduler] Embeddings generated: %d", inserted)
        logger.info(
            "[job-scheduler] company=%s failed=%d last_synced_at_updated=%s",
            company_name,
            failed,
            synced_at_updated,
        )

    logger.info("[job-scheduler] Job sync completed")


def _existing_ats_job_needs_extraction(
    job: dict,
    existing: dict | None,
    sufficient_metadata,
    sufficient_global_provider_metadata=None,
) -> bool:
    """Keep semantic extraction for new, changed, incomplete, or queued jobs."""
    if existing is None:
        return True
    structured = existing.get("structured_data")
    status = (
        structured.get("metadata_extraction_status")
        if isinstance(structured, dict)
        else None
    )
    if status in {"pending", "pending_retry"}:
        return True
    incoming_description = str(job.get("description") or "").strip()
    existing_description = str(existing.get("description") or "").strip()
    if incoming_description != existing_description:
        # A shorter provider response is intentionally not allowed to replace
        # a richer canonical JD. Once it has been processed successfully,
        # however, its fingerprint proves that repeatedly receiving the same
        # lower-quality response is not a new extraction event.
        from app.job_ingestion.job_ingestion_service import description_fingerprint

        processed = (
            structured.get("description_extraction_fingerprint")
            if isinstance(structured, dict)
            else None
        )
        if processed != description_fingerprint(incoming_description):
            return True
    existing_for_check = {
        "ats_type": job.get("ats_type"),
        "skills": existing.get("skills"),
        "skills_required": existing.get("skills_required"),
        "experience_required": existing.get("experience_required"),
        "salary_range": existing.get("salary_range"),
        "employment_type": existing.get("employment_type"),
        # Preserve persisted non-disclosure evidence so this check uses the
        # same validation path as the normal deterministic extraction gate.
        "structured_data": structured,
    }
    # Global feeds require both persisted provider skill arrays even when the
    # prior extraction is marked complete.  This prevents stale status from
    # hiding incomplete skill metadata.
    if job.get("ats_type") in {"fantastic", "theirstack"}:
        return not (
            status == "complete"
            and sufficient_global_provider_metadata is not None
            and sufficient_global_provider_metadata(existing_for_check)
        )
    # A completed semantic pass is also sufficient for an unchanged record,
    # including postings that legitimately disclose no salary or experience.
    return not (status == "complete" or sufficient_metadata(existing_for_check))


def _same_ats_identity(job: dict, existing: dict | None) -> bool:
    """Only a provider-scoped stable ID authorizes reuse of an ATS row."""
    if existing is None:
        return False
    return (
        str(existing.get("ats_type") or "").strip().casefold()
        == str(job.get("ats_type") or "").strip().casefold()
        and str(existing.get("ats_job_id") or "").strip()
        == str(job.get("ats_job_id") or "").strip()
    )


async def _sync_jobs_guarded() -> None:
    """Wrapper that prevents overlapping runs."""
    if not _scheduler_enabled():
        logger.info(
            "[job-scheduler] job_id=job_sync skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return
    if _sync_lock is None:
        logger.warning(
            "[job-scheduler] sync called before scheduler was started — skipping"
        )
        return
    if _sync_lock.locked():
        logger.info(
            "[job-scheduler] previous sync still running — skipping this interval"
        )
        return
    async with _sync_lock:
        logger.info("[job-scheduler] job_id=job_sync started")
        try:
            await sync_jobs()
        except Exception:
            logger.exception("[job-scheduler] job_id=job_sync failed")
            raise
        logger.info("[job-scheduler] job_id=job_sync completed")


async def retry_pending_metadata_extraction() -> int:
    """Retry a small, FIFO batch of jobs whose optional metadata was deferred.

    This deliberately operates only on rows already in ``job_descriptions``.
    A failed/unavailable Groq attempt is not persisted, so the existing
    metadata remains untouched and the row stays eligible for a later cycle.
    """
    from app.job_ingestion.job_ingestion_service import upsert_ats_job
    from app.job_ingestion.job_skill_extraction import extract_missing_job_skills

    SessionLocal = _get_session_local()
    completed = 0
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
            SELECT id, ats_type, ats_job_id, title, company_name, department,
                   location, responsibilities, city, state, country, remote,
                   company_website_url, company_logo_url, industry, valid_through,
                   employment_type, experience_required, salary_range, description,
                   requirements, skills_required, skills, experience_level,
                   structured_data, remote_policy, job_url
            FROM job_descriptions
            WHERE structured_data->>'metadata_extraction_status' = 'pending_retry'
            ORDER BY updated_at NULLS FIRST, id
            LIMIT :batch_size
        """),
            {"batch_size": METADATA_RETRY_BATCH_SIZE},
        )
        rows = result.mappings().all()

        for row in rows:
            ats_type = str(row.get("ats_type") or "").strip().casefold()
            if not provider_enabled(ats_type):
                logger.info(
                    "[job-scheduler] skipping metadata retry for disabled provider=%s job_id=%s",
                    ats_type,
                    row.get("id"),
                )
                continue
            job = dict(row)
            try:
                job = await extract_missing_job_skills(job)
                structured = job.get("structured_data")
                # Do not persist an unavailable/failed attempt.  In
                # particular, this avoids replacing existing metadata with
                # the incomplete retry payload.
                if (
                    not isinstance(structured, dict)
                    or structured.get("metadata_extraction_status") != "complete"
                ):
                    continue
                await upsert_ats_job(db, job)
                completed += 1
            except Exception as exc:
                logger.warning(
                    "[job-scheduler] metadata retry failed id=%s: %s",
                    row.get("id"),
                    exc,
                )
                await db.rollback()
        if completed:
            await db.commit()
    logger.info(
        "[job-scheduler] metadata retries completed=%d batch=%d", completed, len(rows)
    )
    return completed


SKILL_SPLIT_BACKFILL_BATCH_SIZE = int(
    os.getenv("JOB_SKILL_SPLIT_BACKFILL_BATCH_SIZE", "20")
)


async def backfill_job_skill_split(
    batch_size: int | None = None, after_id: str | None = None
) -> tuple[int, int, str | None]:
    """Re-extract must-have skills for active jobs stored before the split.

    Older rows keep preferred and soft skills in ``skills_required``, which
    the matcher treats as mandatory.  Each pass re-runs Sarvam extraction on a
    small batch and persists only successful, marked results.  Returns
    ``(updated, scanned, last_id)``; pass ``last_id`` back as ``after_id`` to
    walk the table once without retrying failures in the same run.
    """
    from app.job_ingestion.job_ingestion_service import upsert_ats_job
    from app.job_ingestion.job_skill_extraction import (
        SKILL_SPLIT_BACKFILL_FLAG,
        SKILL_SPLIT_VERSION,
        extract_missing_job_skills,
    )
    from app.job_ingestion.lifecycle import candidate_visible_where

    SessionLocal = _get_session_local()
    updated = 0
    async with SessionLocal() as db:
        result = await db.execute(
            text(f"""
            SELECT id, ats_type, ats_job_id, title, company_name, department,
                   location, responsibilities, city, state, country, remote,
                   company_website_url, company_logo_url, industry, valid_through,
                   employment_type, experience_required, salary_range, description,
                   requirements, skills_required, skills, experience_level,
                   structured_data, remote_policy, job_url
            FROM job_descriptions
            WHERE {candidate_visible_where("job_descriptions")}
              AND COALESCE(structured_data->>'skill_split_version', '')
                  <> :version
              AND json_array_length(COALESCE(skills_required, '[]'::json)) > 0
              AND COALESCE(description, '') <> ''
              AND (CAST(:after_id AS TEXT) IS NULL OR id::text > :after_id)
            ORDER BY id::text
            LIMIT :batch_size
        """),
            {
                "version": str(SKILL_SPLIT_VERSION),
                "after_id": after_id,
                "batch_size": batch_size or SKILL_SPLIT_BACKFILL_BATCH_SIZE,
            },
        )
        rows = result.mappings().all()
        for row in rows:
            job = dict(row)
            structured = job.get("structured_data")
            structured = dict(structured) if isinstance(structured, dict) else {}
            # Force a real extraction; a stored "complete" status predates
            # the split and must not short-circuit it.
            structured["metadata_extraction_status"] = "pending_retry"
            job["structured_data"] = structured
            job[SKILL_SPLIT_BACKFILL_FLAG] = True
            try:
                job = await extract_missing_job_skills(job)
                result_data = job.get("structured_data") or {}
                if (
                    result_data.get("skill_split_version") != SKILL_SPLIT_VERSION
                    or result_data.get("metadata_extraction_status") != "complete"
                ):
                    continue
                job.pop(SKILL_SPLIT_BACKFILL_FLAG, None)
                await upsert_ats_job(db, job)
                await db.commit()
                updated += 1
            except Exception as exc:
                logger.warning(
                    "[job-scheduler] skill split backfill failed id=%s: %s",
                    row.get("id"),
                    type(exc).__name__,
                )
                await db.rollback()
    last_id = str(rows[-1]["id"]) if rows else None
    logger.info(
        "[job-scheduler] skill split backfill updated=%d scanned=%d",
        updated,
        len(rows),
    )
    return updated, len(rows), last_id


_skill_split_cursor: str | None = None


async def _skill_split_backfill_tick() -> None:
    # Walk forward through the table so a row that keeps failing cannot
    # block the rest; wrap around once the end is reached.
    global _skill_split_cursor
    try:
        _updated, scanned, last_id = await backfill_job_skill_split(
            after_id=_skill_split_cursor
        )
        _skill_split_cursor = last_id if scanned else None
    except Exception:
        logger.exception("[job-scheduler] skill split backfill tick failed")


async def sync_fantastic_jobs() -> dict:
    """Sync both bounded Fantastic active feeds through the shared persistence path."""
    from app.job_ingestion.connectors.fantastic import (
        FantasticClient,
        approved_job_title_category,
    )
    from app.job_ingestion.job_ingestion_service import (
        find_existing_ats_job_by_id_or_url,
        upsert_ats_job,
    )
    from app.job_ingestion.job_skill_extraction import (
        extract_missing_job_skills,
        has_sufficient_deterministic_metadata,
        has_sufficient_global_provider_metadata,
    )

    if not provider_enabled("fantastic"):
        return {"fetched": 0, "inserted": 0, "updated": 0, "skipped": 0, "failed": 0}
    logger.info("[fantastic] starting sync")
    client = FantasticClient()
    countries = getattr(
        getattr(client, "config", None),
        "countries",
        ("India", "United States", "Canada", "Australia"),
    )
    feeds = (
        ("active-ats", client.fetch_active_ats),
        ("active-jb", client.fetch_active_job_boards),
    )
    from app.job_ingestion.normalize import normalize_fantastic
    from location_matching import country_code

    per_feed = {}
    accepted = []
    seen_ids, seen_urls, seen_fingerprints = set(), set(), set()
    budget_exhausted = False
    combined_location = " OR ".join(countries)
    for feed_name, fetch in feeds:
        if len(accepted) >= FANTASTIC_MAX_ACCEPTED_JOBS_PER_RUN:
            budget_exhausted = True
            break
        feed_key = feed_name
        feed_stats = {
            "fetched": 0,
            "accepted_india": 0,
            "accepted_total": 0,
            "rejected_country": 0,
            "rejected_expired": 0,
            "rejected_title": 0,
            "accepted_by_category": {},
            "duplicates": 0,
            "pages_requested": 0,
            "requests_made": 0,
            "budget_exhausted": False,
            "rejected": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
        }
        try:
            raw_jobs = await fetch()
            feed_stats.update(
                {
                    key: value
                    for key, value in getattr(client, "last_fetch_stats", {}).items()
                    if key in {"fetched", "pages_requested", "requests_made"}
                }
            )
        except Exception as exc:
            logger.error("[fantastic] %s fetch failed: %s", feed_name, exc)
            feed_stats["failed"] = 1
            per_feed[feed_key] = feed_stats
            continue
        for raw in raw_jobs:
            if feed_stats["accepted_total"] >= FANTASTIC_MAX_ACCEPTED_JOBS_PER_FEED:
                feed_stats["budget_exhausted"] = True
                break
            title_category = approved_job_title_category(raw.get("title"))
            if title_category is None:
                feed_stats["rejected_title"] += 1
                feed_stats["rejected"] += 1
                continue
            job = normalize_fantastic(raw)
            job.setdefault("structured_data", {})["fantastic_feed"] = feed_name
            if country_code(job.get("country")) not in {"IN", "US", "CA", "AU"}:
                feed_stats["rejected_country"] += 1
                feed_stats["rejected"] += 1
                continue
            valid_through = job.get("valid_through")
            if valid_through is not None and valid_through < datetime.now(
                valid_through.tzinfo or IST
            ):
                feed_stats["rejected_expired"] += 1
                feed_stats["rejected"] += 1
                continue
            identity = (job.get("ats_job_id") or "").strip()
            url = (job.get("job_url") or "").strip().casefold()
            fingerprint = tuple(
                str(job.get(key) or "").strip().casefold()
                for key in ("company_name", "title", "city", "state", "country")
            )
            duplicate = (
                (identity and identity in seen_ids)
                or (url and url in seen_urls)
                or (all(fingerprint) and fingerprint in seen_fingerprints)
            )
            if duplicate:
                feed_stats["duplicates"] += 1
                continue
            if identity:
                seen_ids.add(identity)
            if url:
                seen_urls.add(url)
            if all(fingerprint):
                seen_fingerprints.add(fingerprint)
            feed_stats["accepted_total"] += 1
            categories = feed_stats["accepted_by_category"]
            categories[title_category] = categories.get(title_category, 0) + 1
            if country_code(job.get("country")) == "IN":
                feed_stats["accepted_india"] += 1
            accepted.append((feed_name, job))
            if feed_stats["accepted_total"] >= FANTASTIC_MAX_ACCEPTED_JOBS_PER_FEED:
                feed_stats["budget_exhausted"] = True
            if len(accepted) >= FANTASTIC_MAX_ACCEPTED_JOBS_PER_RUN:
                budget_exhausted = True
                break
        per_feed[feed_key] = feed_stats

    country_stats = {}

    stats: dict[str, Any] = {
        "fetched": sum(s["fetched"] for s in per_feed.values()),
        "accepted": sum(s["accepted_india"] for s in per_feed.values()),
        "accepted_india": sum(s["accepted_india"] for s in per_feed.values()),
        "accepted_total": sum(s["accepted_total"] for s in per_feed.values()),
        "rejected": sum(s["rejected_country"] for s in per_feed.values()),
        "rejected_title": sum(s["rejected_title"] for s in per_feed.values()),
        "duplicates": sum(s["duplicates"] for s in per_feed.values()),
        "inserted": 0,
        "updated": 0,
        "skipped": 0,
        "failed": sum(s.get("failed", 0) for s in per_feed.values()),
        "pages_requested": sum(s["pages_requested"] for s in per_feed.values()),
        "requests_made": sum(s["requests_made"] for s in per_feed.values()),
        "accepted_budget": FANTASTIC_MAX_ACCEPTED_JOBS_PER_RUN,
        "accepted_budget_exhausted": budget_exhausted,
        "location_filter": combined_location,
    }
    SessionLocal = _get_session_local()
    async with SessionLocal() as db:
        for feed_name, job in accepted:
            if not job["ats_job_id"] or not job["title"] or not job["job_url"]:
                stats["skipped"] += 1
                per_feed[feed_name]["skipped"] = per_feed[feed_name].get("skipped", 0) + 1
                continue
            try:
                existing_job = await find_existing_ats_job_by_id_or_url(
                    db, "fantastic", job["ats_job_id"], job["job_url"]
                )
                if existing_job and not _same_ats_identity(job, existing_job):
                    stats["duplicates"] += 1
                    per_feed[feed_name]["duplicates"] += 1
                    continue
                if _existing_ats_job_needs_extraction(
                    job,
                    existing_job,
                    has_sufficient_deterministic_metadata,
                    has_sufficient_global_provider_metadata,
                ):
                    job = await extract_missing_job_skills(job)
                else:
                    stats["skipped"] += 1
                await upsert_ats_job(db, job, existing_job=existing_job)
                operation = "updated" if existing_job else "inserted"
                stats[operation] += 1
                per_feed[feed_name][operation] += 1
            except Exception as exc:
                stats["failed"] += 1
                per_feed[feed_name]["failed"] += 1
                _log_fantastic_upsert_error(exc, job)
                await db.rollback()
    for feed_name, feed_stats in per_feed.items():
        logger.info("[fantastic] feed=%s stats=%s", feed_name, feed_stats)
    logger.info(
        "[job-lifecycle] provider=fantastic snapshot_status=bounded_non_snapshot "
        "pages_fetched=%d jobs_seen=%d jobs_closed=0 jobs_reactivated=0 jobs_skipped=%d "
        "reason=bounded_active_feed_absence_is_not_safe_to_reconcile",
        stats["pages_requested"],
        stats["fetched"],
        stats["skipped"],
    )
    logger.info("[fantastic] sync completed stats=%s", stats)
    logger.info(
        "[fantastic] combined accepted=%d/%d feeds=%s",
        stats["accepted_total"],
        FANTASTIC_MAX_ACCEPTED_JOBS_PER_RUN,
        per_feed,
    )
    stats["feeds"] = per_feed
    return stats


async def sync_theirstack_jobs() -> dict[str, int]:
    from app.job_ingestion.connectors.theirstack import TheirStackClient
    from app.job_ingestion.connectors.theirstack import is_it_job_title
    from app.job_ingestion.job_ingestion_service import (
        find_existing_ats_job_by_id_or_url,
        upsert_ats_job,
    )
    from app.job_ingestion.job_skill_extraction import (
        extract_missing_job_skills,
        has_sufficient_deterministic_metadata,
        has_sufficient_global_provider_metadata,
    )
    from app.job_ingestion.normalize import normalize_theirstack

    if not provider_enabled("theirstack"):
        return {"fetched": 0, "inserted": 0, "updated": 0, "skipped": 0, "failed": 0}
    try:
        raw_jobs = await TheirStackClient().fetch_jobs()
    except Exception as exc:
        logger.error("[theirstack] sync fetch failed: %s", exc)
        return {"fetched": 0, "inserted": 0, "updated": 0, "skipped": 0, "failed": 1}
    stats = {
        "fetched": len(raw_jobs),
        "inserted": 0,
        "updated": 0,
        "skipped": 0,
        "failed": 0,
    }
    SessionLocal = _get_session_local()
    async with SessionLocal() as db:
        for raw in raw_jobs:
            job = normalize_theirstack(raw)
            if (
                not job["ats_job_id"]
                or not job["title"]
                or not job["job_url"]
                or str(job.get("country") or "").casefold() not in {"india", "in"}
                or not is_it_job_title(job["title"])
            ):
                stats["skipped"] += 1
                continue
            try:
                existing_job = await find_existing_ats_job_by_id_or_url(
                    db, "theirstack", job["ats_job_id"], job["job_url"]
                )
                # A URL is only a collision guard.  It must never select a
                # row for a different TheirStack stable ID (or provider).
                if existing_job and not _same_ats_identity(job, existing_job):
                    stats["skipped"] += 1
                    continue
                if _existing_ats_job_needs_extraction(
                    job,
                    existing_job,
                    has_sufficient_deterministic_metadata,
                    has_sufficient_global_provider_metadata,
                ):
                    job = await extract_missing_job_skills(job)
                else:
                    stats["skipped"] += 1
                await upsert_ats_job(db, job, existing_job=existing_job)
                stats["updated" if existing_job else "inserted"] += 1
            except Exception as exc:
                stats["failed"] += 1
                logger.warning(
                    "[theirstack] job upsert failed id=%s title=%r: %s",
                    job.get("ats_job_id"),
                    job.get("title"),
                    exc,
                )
                await db.rollback()
    logger.info(
        "[job-lifecycle] provider=theirstack snapshot_status=bounded_search_non_snapshot "
        "pages_fetched=unknown jobs_seen=%d jobs_closed=0 jobs_reactivated=0 jobs_skipped=%d "
        "reason=search_response_is_not_proven_complete",
        stats["fetched"],
        stats["skipped"],
    )
    logger.info("[theirstack] sync completed %s", stats)
    return stats


async def _sync_theirstack_guarded() -> None:
    if not _scheduler_enabled():
        logger.info(
            "[job-scheduler] job_id=theirstack_job_sync skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return
    logger.info("[job-scheduler] job_id=theirstack_job_sync started")
    try:
        await sync_theirstack_jobs()
    except Exception:
        logger.exception("[job-scheduler] job_id=theirstack_job_sync failed")
        raise
    logger.info("[job-scheduler] job_id=theirstack_job_sync completed")


def _log_fantastic_upsert_error(exc: Exception, job: dict) -> None:
    """Log PostgreSQL diagnostics for one Fantastic row without raw payload data.

    SQLAlchemy wraps asyncpg errors in ``DBAPIError``.  The driver exception is
    normally available as ``.orig`` (or as a chained exception), where its
    SQLSTATE and constraint/column diagnostics live.  Keep the record context
    limited to its public identity fields; ``structured_data`` can contain the
    provider's complete response and must never be logged here.
    """
    database_error: Exception | None = exc
    seen: set[int] = set()
    while database_error is not None and id(database_error) not in seen:
        seen.add(id(database_error))
        if any(
            hasattr(database_error, name)
            for name in ("sqlstate", "constraint_name", "column_name")
        ):
            break
        database_error = cast(
            Exception | None,
            getattr(database_error, "orig", None)
            or getattr(database_error, "__cause__", None)
            or getattr(database_error, "__context__", None),
        )

    logger.warning(
        "[fantastic] job upsert failed id=%s title=%r exception_class=%s "
        "exception_message=%s sqlstate=%s constraint=%s column=%s",
        job.get("ats_job_id"),
        job.get("title"),
        type(database_error or exc).__name__,
        str(database_error or exc),
        getattr(database_error, "sqlstate", None),
        getattr(database_error, "constraint_name", None),
        getattr(database_error, "column_name", None),
    )


async def _sync_fantastic_guarded() -> None:
    if not _scheduler_enabled():
        logger.info(
            "[job-scheduler] job_id=fantastic_job_sync skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return
    logger.info("[job-scheduler] job_id=fantastic_job_sync started")
    try:
        await sync_fantastic_jobs()
    except Exception:
        logger.exception("[job-scheduler] job_id=fantastic_job_sync failed")
        raise
    logger.info("[job-scheduler] job_id=fantastic_job_sync completed")


async def _cleanup_fantastic_expired_jobs_guarded() -> None:
    if not _scheduler_enabled():
        logger.info(
            "[job-scheduler] job_id=fantastic_expiration_cleanup skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return
    logger.info("[job-scheduler] job_id=fantastic_expiration_cleanup started")
    try:
        await cleanup_fantastic_expired_jobs()
    except Exception:
        logger.exception("[job-scheduler] job_id=fantastic_expiration_cleanup failed")
        raise
    logger.info("[job-scheduler] job_id=fantastic_expiration_cleanup completed")


async def _cleanup_theirstack_closed_jobs_guarded() -> None:
    if not _scheduler_enabled():
        logger.info(
            "[job-scheduler] job_id=theirstack_expiration_cleanup skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return
    logger.info("[job-scheduler] job_id=theirstack_expiration_cleanup started")
    try:
        await cleanup_theirstack_closed_jobs()
    except Exception:
        logger.exception("[job-scheduler] job_id=theirstack_expiration_cleanup failed")
        raise
    logger.info("[job-scheduler] job_id=theirstack_expiration_cleanup completed")


def _apscheduler_listener(event) -> None:
    if event.exception:
        logger.error(
            "[job-scheduler] job_id=%s execution failed: %s",
            event.job_id,
            event.exception,
        )
    else:
        logger.info("[job-scheduler] job_id=%s execution completed", event.job_id)


def _ats_sync_trigger() -> CronTrigger:
    """Return the deployment-independent ATS sync schedule in IST."""
    return CronTrigger(hour=SYNC_HOURS_IST, minute=0, second=0, timezone=IST)


def _fantastic_sync_trigger() -> CronTrigger:
    """Return the daily Fantastic sync schedule at 14:00 IST."""
    return CronTrigger(hour=FANTASTIC_SYNC_HOUR_IST, minute=0, second=0, timezone=IST)


def _theirstack_sync_trigger() -> CronTrigger:
    """Return the unchanged daily TheirStack sync schedule at 06:00 IST."""
    return CronTrigger(hour=THEIRSTACK_SYNC_HOUR_IST, minute=0, second=0, timezone=IST)


async def _durable_indexing_worker_tick() -> None:
    from app.job_ingestion.durable_indexing import run_worker_once

    await run_worker_once(_get_session_local())


async def _job_change_event_tick() -> None:
    from app.job_ingestion.job_change_events import (
        process_job_change_events,
        requeue_failed_job_change_events,
    )
    await requeue_failed_job_change_events(_get_session_local())
    await process_job_change_events(_get_session_local())


def start_scheduler() -> None:
    """Start the APScheduler. Safe to call from FastAPI startup."""
    global _scheduler, _sync_lock

    from app.job_ingestion.durable_indexing import validate_rollout_configuration

    validate_rollout_configuration(scheduler_enabled=_scheduler_enabled())

    if not _scheduler_enabled():
        # A lifecycle restart can reuse this module in-process. Ensure a
        # previously started instance cannot survive a disabled startup.
        stop_scheduler()
        logger.info(
            "[job-scheduler] scheduler skipped because JOB_SCHEDULER_ENABLED=false"
        )
        return

    if _scheduler is not None and _scheduler.running:
        logger.info(
            "[job-scheduler] scheduler already running in this process; skipping duplicate startup"
        )
        return

    logger.info("[job-scheduler] Starting scheduler")

    _sync_lock = asyncio.Lock()

    _scheduler = AsyncIOScheduler(timezone=IST)
    _scheduler.add_listener(_apscheduler_listener, EVENT_JOB_ERROR | EVENT_JOB_EXECUTED)
    job = _scheduler.add_job(
        _sync_jobs_guarded,
        trigger=_ats_sync_trigger(),
        id="job_sync",
        replace_existing=True,
    )
    try:
        _scheduler.start()
    except Exception:
        logger.exception("[job-scheduler] scheduler startup failed")
        _scheduler = None
        _sync_lock = None
        raise
    from app.job_ingestion.durable_indexing import worker_enabled

    if worker_enabled():
        _scheduler.add_job(
            _durable_indexing_worker_tick,
            trigger="interval",
            seconds=10,
            id="job_indexing_worker",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    if os.getenv("JOB_SKILL_SPLIT_BACKFILL_ENABLED", "true").lower() == "true":
        # Small batches every 10 minutes keep Sarvam usage bounded; the
        # filter stops selecting rows once they carry the split marker.
        _scheduler.add_job(
            _skill_split_backfill_tick,
            trigger="interval",
            minutes=10,
            id="job_skill_split_backfill",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    _scheduler.add_job(
        _job_change_event_tick,
        trigger="interval",
        seconds=10,
        id="job_change_event_processor",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    if provider_enabled("fantastic"):
        fantastic_job = _scheduler.add_job(
            _sync_fantastic_guarded,
            trigger=_fantastic_sync_trigger(),
            id="fantastic_job_sync",
            replace_existing=True,
        )
        logger.info(
            "[fantastic] next sync scheduled for %s", fantastic_job.next_run_time
        )
    if provider_enabled("theirstack"):
        _scheduler.add_job(
            _sync_theirstack_guarded,
            trigger=_theirstack_sync_trigger(),
            id="theirstack_job_sync",
            replace_existing=True,
        )
    if provider_enabled("fantastic"):
        _scheduler.add_job(
            _cleanup_fantastic_expired_jobs_guarded,
            trigger=CronTrigger(hour=12, minute=30, timezone=IST),
            id="fantastic_expiration_cleanup",
            replace_existing=True,
        )
    if provider_enabled("theirstack"):
        _scheduler.add_job(
            _cleanup_theirstack_closed_jobs_guarded,
            trigger=CronTrigger(hour=12, minute=30, timezone=IST),
            id="theirstack_expiration_cleanup",
            replace_existing=True,
        )
    next_run = job.next_run_time
    if next_run is not None:
        logger.info(
            "[job-scheduler] Next ATS job sync scheduled for %s IST",
            next_run.astimezone(IST).strftime("%Y-%m-%d %I:%M:%S %p"),
        )
    for scheduled_job in _scheduler.get_jobs():
        scheduled_next_run = scheduled_job.next_run_time
        logger.info(
            "[job-scheduler] registered job_id=%s next_run_ist=%s",
            scheduled_job.id,
            scheduled_next_run.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S %Z")
            if scheduled_next_run
            else "none",
        )
    logger.info("[job-scheduler] scheduler started successfully timezone=Asia/Kolkata")


def stop_scheduler() -> None:
    """Shut down the APScheduler gracefully."""
    global _scheduler, _sync_lock
    if _scheduler and _scheduler.running:
        # Let an in-flight database operation finish; shutdown prevents any
        # future APScheduler jobs from being dispatched.
        _scheduler.shutdown(wait=True)
        logger.info("[job-scheduler] scheduler shut down")
    _scheduler = None
    _sync_lock = None


def run_sync() -> None:
    """Manual entry point: python -m app.job_ingestion.scheduler"""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    except ImportError:
        pass

    asyncio.run(sync_jobs())


if __name__ == "__main__":
    run_sync()
