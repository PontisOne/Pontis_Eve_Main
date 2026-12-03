from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from fastapi import APIRouter, Header, Response
from pydantic import BaseModel, Field

from app.services import candidate_recommendation_service, job_match_improvement_service


class JobMatchImprovementRequest(BaseModel):
    """Edits to the uploaded resume's canonical representation."""

    profile_updates: dict[str, Any] = Field(default_factory=dict)
    fix_credit_claim_id: str | None = None
    confirmed_skills: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class MatchingRouteDependencies:
    recommendations: candidate_recommendation_service.CandidateRecommendationDependencies
    improvement: job_match_improvement_service.JobMatchImprovementDependencies
    authorize_candidate: Callable[[str, str | None], None]


def create_matching_router(deps: MatchingRouteDependencies) -> APIRouter:
    router = APIRouter()

    @router.get("/candidate/{candidate_id}/jobs")
    async def get_candidate_jobs(
        candidate_id: str,
        request_more: bool = False,
        type: str | None = None,
        response: Response = None,
        authorization: str | None = Header(default=None),
    ):
        del type  # Opportunity type is resolved from the canonical candidate profile.
        deps.authorize_candidate(candidate_id, authorization)
        candidate = await deps.improvement.get_candidate(candidate_id)
        return await candidate_recommendation_service.retrieve_candidate_jobs_for_candidate(
            candidate_id,
            candidate,
            request_more,
            response,
            deps.recommendations,
        )

    @router.get("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
    async def get_job_match_improvement(
        candidate_id: str,
        rec_id: str,
        authorization: str | None = Header(default=None),
    ):
        deps.authorize_candidate(candidate_id, authorization)
        return await job_match_improvement_service.get_job_match_improvement(
            candidate_id, rec_id, deps.improvement
        )

    @router.post("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
    async def improve_job_match(
        candidate_id: str,
        rec_id: str,
        request: JobMatchImprovementRequest,
        authorization: str | None = Header(default=None),
    ):
        deps.authorize_candidate(candidate_id, authorization)
        return await job_match_improvement_service.improve_job_match(
            candidate_id,
            rec_id,
            request.profile_updates,
            request.confirmed_skills,
            request.fix_credit_claim_id,
            deps.improvement,
            authorization,
        )

    return router
