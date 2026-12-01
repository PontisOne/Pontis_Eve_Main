from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text


@dataclass(frozen=True)
class NotificationRouteDependencies:
    session_local: Callable[[], Any]
    authorize_candidate: Callable[[str, str | None], None]
    get_candidate_row: Callable[[str], Any]
    verify_eve_token: Callable[[str], None] | None = None
    create_recruiter_interest: Callable[[Any], Any] | None = None
    create_candidate_notification: Callable[[Any], Any] | None = None
    candidate_response_model: Any = None
    persist_candidate_response: Callable[[Any], Any] | None = None
    attempt_delivery: Callable[[str], Any] | None = None


class RecruiterInterestRequest(BaseModel):
    adam_event_id: str
    candidate_id: str
    job_id: str
    agency_id: str
    recruiter_user_id: str | None = None
    recruiter_message: str | None = None


class CandidateNotificationRequest(BaseModel):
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


def create_notification_router(dependencies: NotificationRouteDependencies) -> APIRouter:
    router = APIRouter()

    if dependencies.verify_eve_token and getattr(dependencies, "create_candidate_notification", None):
        @router.post("/internal/candidate-notification", status_code=201)
        async def internal_candidate_notification(
            body: CandidateNotificationRequest,
            authorization: str | None = Header(default=None),
        ):
            dependencies.verify_eve_token(authorization or "")
            result = await dependencies.create_candidate_notification(body)
            if result.get("status") == "duplicate":
                return JSONResponse(status_code=409, content=result)
            return result

    if dependencies.verify_eve_token and dependencies.create_recruiter_interest:
        @router.post("/internal/recruiter-interest", status_code=201)
        async def internal_recruiter_interest(
            body: RecruiterInterestRequest,
            authorization: str | None = Header(default=None),
        ):
            dependencies.verify_eve_token(authorization or "")
            return await dependencies.create_recruiter_interest(body)

    if dependencies.verify_eve_token and dependencies.candidate_response_model and dependencies.persist_candidate_response and dependencies.attempt_delivery:
        async def internal_candidate_response(
            body: BaseModel,
            authorization: str | None = Header(default=None),
        ):
            dependencies.verify_eve_token(authorization or "")
            result = await dependencies.persist_candidate_response(body)
            if result.get("status") == "duplicate":
                return result
            await dependencies.attempt_delivery(body.eve_event_id)
            return result

        # The request model is supplied by the application composition root
        # for compatibility with the server's public schema.  Bind the
        # concrete model before FastAPI inspects the endpoint so Pydantic does
        # not see a postponed ``dependencies.candidate_response_model``
        # forward reference.
        if not isinstance(dependencies.candidate_response_model, type):
            raise TypeError("candidate_response_model must be a model class")
        internal_candidate_response.__annotations__["body"] = (
            dependencies.candidate_response_model
        )
        router.add_api_route(
            "/internal/candidate-response",
            internal_candidate_response,
            methods=["POST"],
            status_code=200,
        )

    @router.get("/candidate/{candidate_id}/notifications")
    async def get_candidate_notifications(
        candidate_id: str, authorization: str | None = Header(default=None)
    ):
        dependencies.authorize_candidate(candidate_id, authorization)
        await dependencies.get_candidate_row(candidate_id)
        async with dependencies.session_local() as db:
            rows = await db.execute(text("""
                SELECT id, activity_type, title, description,
                       metadata, is_read, event_id, created_at
                FROM candidate_activity_feed
                WHERE candidate_id = :cid
                ORDER BY created_at DESC
            """), {"cid": candidate_id})
            results = rows.mappings().fetchall()
        return [
            {
                "id": str(row["id"]),
                "activity_type": row["activity_type"],
                "title": row["title"],
                "description": row["description"],
                "metadata": row["metadata"] or {},
                "is_read": row["is_read"],
                "event_id": str(row["event_id"]) if row["event_id"] else None,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            }
            for row in results
        ]

    @router.post("/candidate/{candidate_id}/notifications/{notif_id}/read")
    async def mark_notification_read(
        candidate_id: str, notif_id: str, authorization: str | None = Header(default=None)
    ):
        dependencies.authorize_candidate(candidate_id, authorization)
        await dependencies.get_candidate_row(candidate_id)
        async with dependencies.session_local() as db:
            result = await db.execute(text(
                "SELECT id FROM candidate_activity_feed WHERE id = :nid "
                "AND candidate_id = :cid LIMIT 1"
            ), {"nid": notif_id, "cid": candidate_id})
            if not result.fetchone():
                raise HTTPException(status_code=404, detail="notification not found")
            await db.execute(text(
                "UPDATE candidate_activity_feed SET is_read = TRUE WHERE id = :nid "
                "AND candidate_id = :cid"
            ), {"nid": notif_id, "cid": candidate_id})
            await db.commit()
        return {"status": "ok"}

    return router
