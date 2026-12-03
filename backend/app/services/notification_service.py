from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import text


def build_support_email_text(message: str) -> str:
    return message.strip()


async def send_support_email(
    subject: str,
    message: str,
    candidate_email: str = "",
    *,
    provider: Any,
    support_email_to: str,
    http_exception: Callable[..., Exception],
    http_exception_type: type[Exception] | None = None,
    logger: logging.Logger,
) -> None:
    """Deliver a candidate support request through the configured email provider."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_email = os.environ.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        raise http_exception(status_code=503, detail="Support email is not configured.")
    if provider is None or not hasattr(provider, "Emails"):
        raise http_exception(status_code=503, detail="Support email is unavailable.")

    params: dict[str, Any] = {
        "from": from_email,
        "to": [support_email_to],
        "subject": subject.strip(),
        "text": build_support_email_text(message),
    }
    if candidate_email.strip():
        params["reply_to"] = candidate_email.strip()

    def deliver() -> Any:
        provider.api_key = api_key
        return provider.Emails.send(params)

    try:
        await asyncio.to_thread(deliver)
    except Exception as exc:
        if http_exception_type is not None and isinstance(exc, http_exception_type):
            raise
        logger.exception("Failed to send candidate help email via Resend: %s", exc)
        raise http_exception(status_code=502, detail="Failed to send support email.") from exc


@dataclass(frozen=True)
class NotificationDependencies:
    session_local: Callable[[], Any]
    http_client: Callable[..., Any]
    adam_url: Callable[[], str]
    adam_internal_token: Callable[[], str]
    retry_delays: Callable[[], list[int]]
    max_attempts: Callable[[], int]
    logger: logging.Logger
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep


@dataclass(frozen=True)
class RecruiterInterestDependencies:
    session_local: Callable[[], Any]
    new_id: Callable[[], str]
    logger: logging.Logger
    http_exception: Callable[..., Exception]


@dataclass(frozen=True)
class CandidateNotificationDependencies:
    session_local: Callable[[], Any]
    new_id: Callable[[], str]
    logger: logging.Logger
    http_exception: Callable[..., Exception]


@dataclass(frozen=True)
class CandidateResponseDependencies:
    session_local: Callable[[], Any]
    http_exception: Callable[..., Exception]


async def persist_candidate_response(body: Any, dependencies: CandidateResponseDependencies) -> dict:
    """Persist an idempotent outbound candidate response before delivery."""
    async with dependencies.session_local() as db:
        existing = await db.execute(text("SELECT id, status FROM eve_outbound_events WHERE eve_event_id = :eid LIMIT 1"), {"eid": body.eve_event_id})
        row = existing.mappings().fetchone()
        if row:
            return {"status": "duplicate", "delivery_status": row["status"]}
        cand = await db.execute(text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"), {"cid": body.candidate_id})
        if not cand.fetchone():
            raise dependencies.http_exception(status_code=404, detail="candidate not found")
        job = await db.execute(text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"), {"jid": body.job_id})
        job_row = job.mappings().fetchone()
        if not job_row:
            raise dependencies.http_exception(status_code=404, detail="job not found")
        agency = await db.execute(text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"), {"aid": body.agency_id})
        if not agency.fetchone():
            raise dependencies.http_exception(status_code=404, detail="agency not found")
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise dependencies.http_exception(status_code=422, detail="job does not belong to agency")
        await db.execute(text("""
            INSERT INTO eve_outbound_events
                (eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                 response, status, attempt_count, next_retry_at, created_at)
            VALUES (:eid, :aeid, :cid, :jid, :aid, :resp, 'pending', 0, now(), now())
        """), {"eid": body.eve_event_id, "aeid": body.adam_event_id, "cid": body.candidate_id, "jid": body.job_id, "aid": body.agency_id, "resp": body.response})
        await db.commit()
    return {"status": "accepted"}


async def create_candidate_notification(body: Any, dependencies: CandidateNotificationDependencies) -> dict:
    """Validate and persist an idempotent candidate activity notification."""
    async with dependencies.session_local() as db:
        existing = await db.execute(
            text("SELECT id FROM candidate_activity_feed WHERE event_id = :eid LIMIT 1"),
            {"eid": body.event_id},
        )
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "notification_id": str(row[0])}
        candidate = await db.execute(text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"), {"cid": body.candidate_id})
        if not candidate.fetchone():
            raise dependencies.http_exception(status_code=404, detail="candidate not found")
        job = await db.execute(text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"), {"jid": body.job_id})
        job_row = job.mappings().fetchone()
        if not job_row:
            raise dependencies.http_exception(status_code=404, detail="job not found")
        agency = await db.execute(text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"), {"aid": body.agency_id})
        if not agency.fetchone():
            raise dependencies.http_exception(status_code=404, detail="agency not found")
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise dependencies.http_exception(status_code=422, detail="job does not belong to agency")
        if body.notification_type == "interview_slot_booking":
            metadata = {k: v for k, v in {"booking_url": body.booking_url, "expires_at": body.expires_at}.items() if v is not None}
        else:
            metadata = {k: v for k, v in {"round_name": body.round_name, "scheduled_at": body.scheduled_at, "meeting_url": body.meeting_url, "location": body.location, "instructions": body.instructions}.items() if v is not None}
        notification_id = dependencies.new_id()
        await db.execute(text("""
            INSERT INTO candidate_activity_feed
                (id, candidate_id, activity_type, title, description,
                 metadata, is_read, event_id, created_at)
            VALUES
                (:id, :cid, :atype, :title, :desc,
                 CAST(:meta AS jsonb), FALSE, :eid, now())
        """), {"id": notification_id, "cid": body.candidate_id, "atype": body.notification_type, "title": body.title, "desc": body.message, "meta": json.dumps(metadata), "eid": body.event_id})
        await db.commit()
    dependencies.logger.info("[internal] candidate-notification created id=%s type=%s", notification_id, body.notification_type)
    return {"status": "created", "notification_id": notification_id}


async def create_recruiter_interest(body: Any, dependencies: RecruiterInterestDependencies) -> dict:
    """Validate and persist one idempotent recruiter-interest request."""
    async with dependencies.session_local() as db:
        existing = await db.execute(
            text("SELECT id FROM recruiter_interest_requests WHERE adam_event_id = :eid LIMIT 1"),
            {"eid": body.adam_event_id},
        )
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "rir_id": str(row[0])}

        candidate = await db.execute(
            text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": body.candidate_id},
        )
        if not candidate.fetchone():
            raise dependencies.http_exception(status_code=404, detail="candidate not found")

        job = await db.execute(
            text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"),
            {"jid": body.job_id},
        )
        job_row = job.mappings().fetchone()
        if not job_row:
            raise dependencies.http_exception(status_code=404, detail="job not found")

        agency = await db.execute(
            text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"),
            {"aid": body.agency_id},
        )
        if not agency.fetchone():
            raise dependencies.http_exception(status_code=404, detail="agency not found")
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise dependencies.http_exception(status_code=422, detail="job does not belong to agency")

        rir_id = dependencies.new_id()
        await db.execute(
            text("""
                INSERT INTO recruiter_interest_requests
                    (id, candidate_id, job_id, agency_id, recruiter_user_id,
                     recruiter_message, request_status, adam_event_id,
                     recruiter_requested_at, created_at, updated_at)
                VALUES
                    (:id, :cid, :jid, :aid, :ruid,
                     :msg, 'pending', :eid, now(), now(), now())
            """),
            {"id": rir_id, "cid": body.candidate_id, "jid": body.job_id,
             "aid": body.agency_id, "ruid": body.recruiter_user_id,
             "msg": body.recruiter_message, "eid": body.adam_event_id},
        )
        await db.commit()
    dependencies.logger.info("[internal] recruiter-interest created rir_id=%s adam_event_id=%s", rir_id, body.adam_event_id)
    return {"status": "created", "rir_id": rir_id}


async def attempt_delivery(
    eve_event_id: str, dependencies: NotificationDependencies
) -> bool:
    adam_url = dependencies.adam_url()
    token = dependencies.adam_internal_token()
    if not adam_url or not token:
        dependencies.logger.warning("[retry] ADAM_URL or ADAM_INTERNAL_TOKEN not configured")
        return False

    async with dependencies.session_local() as db:
        result = await db.execute(text("""
            SELECT eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                   response, attempt_count
            FROM eve_outbound_events
            WHERE eve_event_id = :eid LIMIT 1
        """), {"eid": eve_event_id})
        event = result.mappings().fetchone()
    if not event:
        return False

    payload = {
        "eve_event_id": str(event["eve_event_id"]),
        "adam_event_id": str(event["adam_event_id"]),
        "candidate_id": str(event["candidate_id"]),
        "job_id": str(event["job_id"]),
        "agency_id": str(event["agency_id"]),
        "response": event["response"],
    }
    headers = {"Authorization": f"Bearer {token}"}
    new_attempt = event["attempt_count"] + 1
    try:
        async with dependencies.http_client(timeout=10) as client:
            response = await client.post(
                f"{adam_url}/api/internal/candidate-response",
                json=payload,
                headers=headers,
            )
        if response.status_code in (200, 201, 409):
            async with dependencies.session_local() as db:
                await db.execute(text("""
                    UPDATE eve_outbound_events
                    SET status = 'delivered', attempt_count = :ac,
                        delivered_at = now(), last_error = NULL
                    WHERE eve_event_id = :eid
                """), {"ac": new_attempt, "eid": eve_event_id})
                await db.commit()
            dependencies.logger.info(
                "[delivery] delivered eve_event_id=%s attempt=%d",
                eve_event_id, new_attempt,
            )
            return True
        error = f"HTTP {response.status_code}"
    except Exception as exc:
        error = str(exc)

    max_attempts = dependencies.max_attempts()
    if new_attempt >= max_attempts:
        async with dependencies.session_local() as db:
            await db.execute(text("""
                UPDATE eve_outbound_events
                SET status = 'failed', attempt_count = :ac, last_error = :err
                WHERE eve_event_id = :eid
            """), {"ac": new_attempt, "err": error, "eid": eve_event_id})
            await db.commit()
        dependencies.logger.error(
            "[delivery] permanently failed eve_event_id=%s after %d attempts: %s",
            eve_event_id, new_attempt, error,
        )
    else:
        delays = dependencies.retry_delays()
        delay = delays[new_attempt - 1] if new_attempt - 1 < len(delays) else delays[-1]
        async with dependencies.session_local() as db:
            await db.execute(text("""
                UPDATE eve_outbound_events
                SET attempt_count = :ac, last_error = :err,
                    next_retry_at = now() + :delay * interval '1 second'
                WHERE eve_event_id = :eid
            """), {"ac": new_attempt, "err": error, "delay": delay, "eid": eve_event_id})
            await db.commit()
        dependencies.logger.warning(
            "[delivery] failed eve_event_id=%s attempt=%d next_retry_in=%ds error=%s",
            eve_event_id, new_attempt, delay, error,
        )
    return False


async def retry_worker(dependencies: NotificationDependencies) -> None:
    dependencies.logger.info("[retry] worker started")
    while True:
        try:
            async with dependencies.session_local() as db:
                result = await db.execute(text("""
                    SELECT eve_event_id FROM eve_outbound_events
                    WHERE status = 'pending'
                      AND next_retry_at <= now()
                      AND attempt_count < :max_attempts
                    ORDER BY next_retry_at LIMIT 50
                """), {"max_attempts": dependencies.max_attempts()})
                due = [str(row[0]) for row in result.fetchall()]
            for event_id in due:
                await attempt_delivery(event_id, dependencies)
        except Exception as exc:
            dependencies.logger.warning("[retry] worker error: %s", exc)
        await dependencies.sleep(5)
