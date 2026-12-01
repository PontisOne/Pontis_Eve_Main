"""Business logic for candidate recruiter-interest opportunities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable
import uuid

from fastapi import HTTPException
from sqlalchemy import text


@dataclass(frozen=True)
class OpportunityDependencies:
    session_local: Callable[..., Any]
    effective_profile_strength: Callable[[str, dict], Awaitable[float]]
    country_eligible: Callable[[dict, dict], bool]
    schedule_delivery: Callable[[str], Any]


async def list_opportunities(
    candidate_id: str,
    candidate: dict,
    dependencies: OpportunityDependencies,
) -> list[dict]:
    if await dependencies.effective_profile_strength(candidate_id, candidate) < 90:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 90% to view opportunities.",
            },
        )

    async with dependencies.session_local() as db:
        result = await db.execute(
            text("""
                SELECT
                    rir.id,
                    rir.job_id,
                    rir.request_status,
                    rir.recruiter_message,
                    rir.candidate_response,
                    rir.candidate_response_at,
                    rir.created_at,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.city,
                    jd.state,
                    jd.country,
                    jd.remote,
                    jd.description,
                    jd.requirements,
                    jd.skills
                FROM recruiter_interest_requests rir
                LEFT JOIN job_descriptions jd ON jd.id = rir.job_id
                WHERE rir.candidate_id = :cid
                  AND rir.request_status IN ('interested', 'pending')
                ORDER BY rir.created_at DESC
            """),
            {"cid": candidate_id},
        )
        rows = result.mappings().fetchall()

    rows = [row for row in rows if dependencies.country_eligible(candidate, dict(row))]
    return [
        {
            "id": str(row["id"]),
            "job_id": str(row["job_id"]) if row["job_id"] else None,
            "request_status": row["request_status"],
            "recruiter_message": row["recruiter_message"],
            "candidate_response": row["candidate_response"],
            "candidate_response_at": row["candidate_response_at"].isoformat()
            if row["candidate_response_at"]
            else None,
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "job": {
                "title": row["title"],
                "company": row["company_name"],
                "location": row["location"],
                "description": row["description"],
                "requirements": row["requirements"],
                "skills": row["skills"],
            },
        }
        for row in rows
    ]


async def respond_to_opportunity(
    candidate_id: str,
    recommendation_id: str,
    response: str,
    dependencies: OpportunityDependencies,
) -> dict:
    event_id: str | None = None
    async with dependencies.session_local() as db:
        result = await db.execute(
            text("""
                SELECT id, candidate_response, adam_event_id, job_id, agency_id
                FROM recruiter_interest_requests
                WHERE id = :rid AND candidate_id = :cid
                LIMIT 1
            """),
            {"rid": recommendation_id, "cid": candidate_id},
        )
        opportunity = result.mappings().fetchone()
        if not opportunity:
            raise HTTPException(status_code=404, detail="Opportunity not found.")
        if opportunity["candidate_response"] is not None:
            return {
                "status": "already_responded",
                "candidate_response": opportunity["candidate_response"],
            }

        await db.execute(
            text("""
                UPDATE recruiter_interest_requests
                SET candidate_response = :resp,
                    candidate_response_at = now(),
                    updated_at = now()
                WHERE id = :rid AND candidate_id = :cid
            """),
            {"resp": response, "rid": recommendation_id, "cid": candidate_id},
        )
        if response == "interested" and opportunity["job_id"]:
            await db.execute(
                text("""
                    UPDATE candidate_job_recommendations
                    SET tracked_at = now()
                    WHERE candidate_id = :cid
                      AND job_id = :jid
                      AND tracked_at IS NULL
                """),
                {"cid": candidate_id, "jid": str(opportunity["job_id"])},
            )

        if opportunity["adam_event_id"] and opportunity["job_id"] and opportunity["agency_id"]:
            event_id = str(uuid.uuid4())
            await db.execute(
                text("""
                    INSERT INTO eve_outbound_events
                        (eve_event_id, adam_event_id, candidate_id, job_id, agency_id,
                         response, status, attempt_count, next_retry_at, created_at)
                    VALUES
                        (:eid, :aeid, :cid, :jid, :aid,
                         :resp, 'pending', 0, now(), now())
                """),
                {
                    "eid": event_id,
                    "aeid": str(opportunity["adam_event_id"]),
                    "cid": candidate_id,
                    "jid": str(opportunity["job_id"]),
                    "aid": str(opportunity["agency_id"]),
                    "resp": response,
                },
            )
        await db.commit()

    if event_id:
        dependencies.schedule_delivery(event_id)
    return {"status": "ok", "candidate_response": response}
