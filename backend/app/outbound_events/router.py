"""HTTP routes for outbound candidate responses."""

import logging
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from . import service

router = APIRouter()
SessionLocal = None
_verify_eve_token = None
_attempt_delivery = None
logger = logging.getLogger(__name__)


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)
    service.configure_dependencies(dependencies)


class CandidateResponseIn(BaseModel):
    eve_event_id: str
    adam_event_id: str
    candidate_id: str
    job_id: str
    agency_id: str
    response: Literal["interested", "not_interested"]


@router.post("/internal/candidate-response", status_code=200)
async def internal_candidate_response(body: CandidateResponseIn, authorization: str | None = Header(default=None)):
    _verify_eve_token(authorization or "")
    async with SessionLocal() as db:
        existing = await db.execute(text("SELECT id, status FROM eve_outbound_events WHERE eve_event_id = :eid LIMIT 1"), {"eid": body.eve_event_id})
        row = existing.mappings().fetchone()
        if row:
            return {"status": "duplicate", "delivery_status": row["status"]}
        cand = await db.execute(text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"), {"cid": body.candidate_id})
        if not cand.fetchone():
            raise HTTPException(status_code=404, detail="candidate not found")
        job = await db.execute(text("SELECT id, agency_id FROM job_descriptions WHERE id = :jid LIMIT 1"), {"jid": body.job_id})
        job_row = job.mappings().fetchone()
        if not job_row:
            raise HTTPException(status_code=404, detail="job not found")
        agency = await db.execute(text("SELECT id FROM agencies WHERE id = :aid LIMIT 1"), {"aid": body.agency_id})
        if not agency.fetchone():
            raise HTTPException(status_code=404, detail="agency not found")
        if str(job_row["agency_id"]) != str(body.agency_id):
            raise HTTPException(status_code=422, detail="job does not belong to agency")
        await db.execute(text("""
            INSERT INTO eve_outbound_events
                (eve_event_id, adam_event_id, candidate_id, job_id, agency_id, response, status, attempt_count, next_retry_at, created_at)
            VALUES (:eid, :aeid, :cid, :jid, :aid, :resp, 'pending', 0, now(), now())
        """), {"eid": body.eve_event_id, "aeid": body.adam_event_id, "cid": body.candidate_id, "jid": body.job_id, "aid": body.agency_id, "resp": body.response})
        await db.commit()
    await _attempt_delivery(body.eve_event_id)
    return {"status": "accepted"}
