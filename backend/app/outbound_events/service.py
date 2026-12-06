"""Outbound event delivery implementation."""

import logging
import os
from typing import Any

import httpx
from sqlalchemy import text

SessionLocal = None
ADAM_INTERNAL_TOKEN = ""
ADAM_URL = os.environ.get("ADAM_INTERNAL_URL", os.environ.get("DASHBOARD_INTERNAL_URL", "")).rstrip("/")
_RETRY_DELAYS = [10, 30, 120, 600, 1800]
_MAX_ATTEMPTS = 5
logger = logging.getLogger(__name__)


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


async def _attempt_delivery(eve_event_id: str) -> bool:
    if not ADAM_URL or not ADAM_INTERNAL_TOKEN:
        logger.warning("[retry] ADAM_URL or ADAM_INTERNAL_TOKEN not configured")
        return False
    async with SessionLocal() as db:
        row = await db.execute(text("""
            SELECT eve_event_id, adam_event_id, candidate_id, job_id, agency_id, response, attempt_count
            FROM eve_outbound_events WHERE eve_event_id = :eid LIMIT 1
        """), {"eid": eve_event_id})
        event = row.mappings().fetchone()
        if not event:
            return False
    payload = {"eve_event_id": str(event["eve_event_id"]), "adam_event_id": str(event["adam_event_id"]), "candidate_id": str(event["candidate_id"]), "job_id": str(event["job_id"]), "agency_id": str(event["agency_id"]), "response": event["response"]}
    headers = {"Authorization": f"Bearer {ADAM_INTERNAL_TOKEN}"}
    new_attempt = event["attempt_count"] + 1
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(f"{ADAM_URL}/api/internal/candidate-response", json=payload, headers=headers)
        if response.status_code in (200, 201, 409):
            async with SessionLocal() as db:
                await db.execute(text("""
                    UPDATE eve_outbound_events SET status = 'delivered', attempt_count = :ac,
                        delivered_at = now(), last_error = NULL WHERE eve_event_id = :eid
                """), {"ac": new_attempt, "eid": eve_event_id})
                await db.commit()
            logger.info("[delivery] delivered eve_event_id=%s attempt=%d", eve_event_id, new_attempt)
            return True
        error = f"HTTP {response.status_code}"
    except Exception as exc:
        error = str(exc)
    if new_attempt >= _MAX_ATTEMPTS:
        async with SessionLocal() as db:
            await db.execute(text("""
                UPDATE eve_outbound_events SET status = 'failed', attempt_count = :ac, last_error = :err
                WHERE eve_event_id = :eid
            """), {"ac": new_attempt, "err": error, "eid": eve_event_id})
            await db.commit()
        logger.error("[delivery] permanently failed eve_event_id=%s after %d attempts: %s", eve_event_id, new_attempt, error)
    else:
        delay = _RETRY_DELAYS[new_attempt - 1] if new_attempt - 1 < len(_RETRY_DELAYS) else _RETRY_DELAYS[-1]
        async with SessionLocal() as db:
            await db.execute(text("""
                UPDATE eve_outbound_events SET attempt_count = :ac, last_error = :err,
                    next_retry_at = now() + :delay * interval '1 second' WHERE eve_event_id = :eid
            """), {"ac": new_attempt, "err": error, "delay": delay, "eid": eve_event_id})
            await db.commit()
        logger.warning("[delivery] failed eve_event_id=%s attempt=%d next_retry_in=%ds error=%s", eve_event_id, new_attempt, delay, error)
    return False
