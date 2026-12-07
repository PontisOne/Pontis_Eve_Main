"""Recruiter-interest workflow owned by the Jobs domain."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import text


class RecruiterInterestIn(BaseModel):
    adam_event_id: str
    candidate_id: str
    job_id: str
    agency_id: str
    recruiter_user_id: str | None = None
    recruiter_message: str | None = None


@dataclass(frozen=True)
class RecruiterInterestDependencies:
    session_local: Any
    verify_eve_token: Callable[[str], None]
    logger: logging.Logger


_dependencies: RecruiterInterestDependencies | None = None


def configure_dependencies(dependencies: RecruiterInterestDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> RecruiterInterestDependencies:
    if _dependencies is None:
        raise RuntimeError("Recruiter-interest dependencies are not configured")
    return _dependencies


async def internal_recruiter_interest(
    body: RecruiterInterestIn,
    authorization: str | None = Header(default=None),
):
    """Create an idempotent recruiter-interest request for a candidate."""
    deps = _deps()
    deps.verify_eve_token(authorization or "")

    async with deps.session_local() as db:
        existing = await db.execute(
            text(
                "SELECT id FROM recruiter_interest_requests WHERE adam_event_id = "
                ":eid LIMIT 1"
            ),
            {"eid": body.adam_event_id},
        )
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "rir_id": str(row[0])}

        cand = await db.execute(
            text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": body.candidate_id},
        )
        if not cand.fetchone():
            raise HTTPException(status_code=404, detail="candidate not found")

        job = await db.execute(
            text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"),
            {"jid": body.job_id},
        )
        job_row = job.mappings().fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="job not found")

        agency = await db.execute(
            text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"),
            {"aid": body.agency_id},
        )
        if not agency.fetchone():
            raise HTTPException(status_code=404, detail="agency not found")

        if str(job_row["agency_id"]) != str(body.agency_id):
            raise HTTPException(status_code=422, detail="job does not belong to agency")

        rir_id = str(uuid.uuid4())
        await db.execute(
            text(
                """
                INSERT INTO recruiter_interest_requests
                    (id, candidate_id, job_id, agency_id, recruiter_user_id,
                     recruiter_message, request_status, adam_event_id,
                     recruiter_requested_at, created_at, updated_at)
                VALUES
                    (:id, :cid, :jid, :aid, :ruid,
                     :msg, 'pending', :eid,
                     now(), now(), now())
                """
            ),
            {
                "id": rir_id,
                "cid": body.candidate_id,
                "jid": body.job_id,
                "aid": body.agency_id,
                "ruid": body.recruiter_user_id,
                "msg": body.recruiter_message,
                "eid": body.adam_event_id,
            },
        )
        await db.commit()

    deps.logger.info(
        "[internal] recruiter-interest created rir_id=%s adam_event_id=%s",
        rir_id,
        body.adam_event_id,
    )
    return {"status": "created", "rir_id": rir_id}
