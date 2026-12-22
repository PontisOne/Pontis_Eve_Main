"""Durable outbound-event and recommendation-refresh retry worker."""

import asyncio
import logging
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)
SessionLocal = None
_MAX_ATTEMPTS = 5
_attempt_delivery = None
_claim_due_recommendation_refreshes = None
_get_candidate_row = None
_schedule_recommendation_refresh_retry = None
_complete_recommendation_refresh_retry = None
_reschedule_contention_retry = None
_fail_recommendation_refresh_retry = None
_terminate_recommendation_refresh_retry = None
_trigger_matching = None
_resume_stale_eve_runs = None
_reprocess_failed_voice_events = None
_recover_stuck_resumes = None


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


async def retry_worker() -> None:
    """Retry outbound events and durable recommendation refreshes."""
    logger.info("[retry] worker started")
    while True:
        # Outbound delivery and recommendation refresh retries intentionally
        # have independent failure domains. A database/provider failure in one
        # subsystem must not suppress the other subsystem for this iteration.
        try:
            async with SessionLocal() as db:
                rows = await db.execute(
                    text("""
                        SELECT eve_event_id FROM eve_outbound_events
                        WHERE status = 'pending'
                          AND next_retry_at <= now()
                          AND attempt_count < :max_attempts
                        ORDER BY next_retry_at
                        LIMIT 50
                    """),
                    {"max_attempts": _MAX_ATTEMPTS},
                )
                due = [str(r[0]) for r in rows.fetchall()]

            for eid in due:
                await _attempt_delivery(eid)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[retry] outbound event worker error: %s", e)

        try:
            for retry in await _claim_due_recommendation_refreshes():
                candidate_id = str(retry["candidate_id"])
                target_revision = int(retry["target_revision"])
                attempt_count = int(retry["attempt_count"]) + 1
                claim_token = str(retry["claim_token"])
                try:
                    candidate = await _get_candidate_row(candidate_id)
                    if candidate is None:
                        await _terminate_recommendation_refresh_retry(
                            candidate_id,
                            target_revision,
                            claim_token,
                            "candidate_missing",
                        )
                        continue
                    current_revision = int(
                        candidate.get("matching_profile_revision") or 0
                    )
                    if current_revision != target_revision:
                        await _schedule_recommendation_refresh_retry(
                            candidate_id,
                            current_revision,
                            "superseded_by_newer_revision",
                            immediate=True,
                        )
                        await _complete_recommendation_refresh_retry(
                            candidate_id, target_revision, claim_token
                        )
                        continue
                    refreshed = await _trigger_matching(candidate_id)
                    status = getattr(refreshed, "status", None)
                    if isinstance(refreshed, bool):
                        status = "completed" if refreshed else "persistence_failed"
                    if status == "completed":
                        snapshot_revision = getattr(
                            refreshed, "snapshot_revision", target_revision
                        )
                        if snapshot_revision != target_revision:
                            await _schedule_recommendation_refresh_retry(
                                candidate_id,
                                int(snapshot_revision),
                                "superseded_by_newer_revision",
                                immediate=True,
                            )
                            await _complete_recommendation_refresh_retry(
                                candidate_id,
                                target_revision,
                                claim_token,
                                last_error="superseded_by_newer_revision",
                            )
                        else:
                            await _complete_recommendation_refresh_retry(
                                candidate_id, snapshot_revision, claim_token
                            )
                    elif status == "completed_empty":
                        await _complete_recommendation_refresh_retry(
                            candidate_id,
                            target_revision,
                            claim_token,
                            last_error="completed_empty",
                        )
                    elif status == "lease_contention":
                        await _reschedule_contention_retry(
                            candidate_id, target_revision
                        )
                    elif not getattr(refreshed, "retryable", True):
                        await _terminate_recommendation_refresh_retry(
                            candidate_id,
                            target_revision,
                            claim_token,
                            status or "refresh_not_retryable",
                        )
                    else:
                        await _fail_recommendation_refresh_retry(
                            candidate_id,
                            target_revision,
                            attempt_count,
                            claim_token,
                            status or "refresh_not_completed",
                        )
                except Exception as exc:
                    await _fail_recommendation_refresh_retry(
                        candidate_id,
                        target_revision,
                        attempt_count,
                        claim_token,
                        type(exc).__name__,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[retry] recommendation refresh worker error: %s", e)

        # Analyst/writer runs left pending by a stopped process, and Vapi
        # end-of-call reports whose processing failed, are picked up again
        # here so no candidate input is silently lost.
        for label, job in (
            ("eve profile runs", _resume_stale_eve_runs),
            ("voice provider events", _reprocess_failed_voice_events),
            ("stuck resume processing", _recover_stuck_resumes),
        ):
            if job is None:
                continue
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[retry] %s recovery error: %s", label, e)

        await asyncio.sleep(5)
