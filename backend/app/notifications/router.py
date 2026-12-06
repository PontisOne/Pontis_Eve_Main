"""HTTP routes for candidate-facing notifications."""

import json
import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from . import service

router = APIRouter()
SessionLocal = None
_authorize_candidate = None
_verify_candidate_session_token = None
_get_bearer_token = None
_get_candidate_row = None
_verify_eve_token = None
_send_support_email = None
logger = logging.getLogger(__name__)


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)
    service.configure_dependencies(dependencies)


class CandidateHelpRequest(BaseModel):
    candidate_id: str
    subject: str
    message: str


class CandidateNotificationIn(BaseModel):
    event_id: str
    candidate_id: str
    job_id: str
    agency_id: str
    notification_type: Literal["interview_slot_booking", "second_round_invite"]
    title: str
    message: str
    booking_url: str | None = None
    expires_at: str | None = None
    round_name: str | None = None
    scheduled_at: str | None = None
    meeting_url: str | None = None
    location: str | None = None
    instructions: str | None = None


@router.post("/candidate/{candidate_id}/help")
async def candidate_help(candidate_id: str, body: CandidateHelpRequest, authorization: str | None = Header(default=None)):
    _verify_candidate_session_token(_get_bearer_token(authorization), candidate_id)
    candidate = await _get_candidate_row(candidate_id)
    subject = body.subject.strip()
    message = body.message.strip()
    if len(subject) < 3:
        raise HTTPException(status_code=400, detail="Subject is required.")
    if len(message) < 5:
        raise HTTPException(status_code=400, detail="Message is required.")
    if len(subject) > 180:
        raise HTTPException(status_code=400, detail="Subject is too long.")
    if len(message) > 5000:
        raise HTTPException(status_code=400, detail="Message is too long.")
    await _send_support_email(subject, message, str(candidate.get("email") or ""))
    return {"status": "sent"}


@router.post("/internal/candidate-notification", status_code=201)
async def internal_candidate_notification(body: CandidateNotificationIn, authorization: str | None = Header(default=None)):
    _verify_eve_token(authorization or "")
    async with SessionLocal() as db:
        existing = await db.execute(text("SELECT id FROM candidate_activity_feed WHERE event_id = :eid LIMIT 1"), {"eid": body.event_id})
        row = existing.fetchone()
        if row:
            return {"status": "duplicate", "notification_id": str(row[0])}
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
        if body.notification_type == "interview_slot_booking":
            metadata = {k: v for k, v in {"booking_url": body.booking_url, "expires_at": body.expires_at}.items() if v is not None}
        else:
            metadata = {k: v for k, v in {"round_name": body.round_name, "scheduled_at": body.scheduled_at, "meeting_url": body.meeting_url, "location": body.location, "instructions": body.instructions}.items() if v is not None}
        notif_id = str(uuid.uuid4())
        await db.execute(text("""
            INSERT INTO candidate_activity_feed
                (id, candidate_id, activity_type, title, description, metadata, is_read, event_id, created_at)
            VALUES (:id, :cid, :atype, :title, :desc, CAST(:meta AS jsonb), FALSE, :eid, now())
        """), {"id": notif_id, "cid": body.candidate_id, "atype": body.notification_type, "title": body.title, "desc": body.message, "meta": json.dumps(metadata), "eid": body.event_id})
        await db.commit()
    logger.info("[internal] candidate-notification created id=%s type=%s", notif_id, body.notification_type)
    return {"status": "created", "notification_id": notif_id}


@router.get("/candidate/{candidate_id}/notifications")
async def get_candidate_notifications(candidate_id: str, authorization: str | None = Header(default=None)):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        rows = await db.execute(text("""
            SELECT id, activity_type, title, description, metadata, is_read, event_id, created_at
            FROM candidate_activity_feed WHERE candidate_id = :cid ORDER BY created_at DESC
        """), {"cid": candidate_id})
        results = rows.mappings().fetchall()
    return [{"id": str(r["id"]), "activity_type": r["activity_type"], "title": r["title"], "description": r["description"], "metadata": r["metadata"] or {}, "is_read": r["is_read"], "event_id": str(r["event_id"]) if r["event_id"] else None, "created_at": r["created_at"].isoformat() if r["created_at"] else None} for r in results]


@router.post("/candidate/{candidate_id}/notifications/{notif_id}/read")
async def mark_notification_read(candidate_id: str, notif_id: str, authorization: str | None = Header(default=None)):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        result = await db.execute(text("SELECT id FROM candidate_activity_feed WHERE id = :nid AND candidate_id = :cid LIMIT 1"), {"nid": notif_id, "cid": candidate_id})
        if not result.fetchone():
            raise HTTPException(status_code=404, detail="notification not found")
        await db.execute(text("UPDATE candidate_activity_feed SET is_read = TRUE WHERE id = :nid AND candidate_id = :cid"), {"nid": notif_id, "cid": candidate_id})
        await db.commit()
    return {"status": "ok"}
