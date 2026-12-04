from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from fastapi import APIRouter, Header
from pydantic import BaseModel

from app.services import opportunity_service


class OpportunityResponseIn(BaseModel):
    response: Literal["interested", "not_interested"]


@dataclass(frozen=True)
class OpportunityRouteDependencies:
    service: opportunity_service.OpportunityDependencies
    authorize_candidate: Callable[[str, str | None], None]
    get_candidate_row: Callable[[str], Awaitable[dict]]

class JobDismissRequest(BaseModel):
    reason: str | None = None


def create_opportunity_router(deps: OpportunityRouteDependencies) -> APIRouter:
    router = APIRouter()

    async def get_opportunities(
        candidate_id: str,
        authorization: str | None,
        route_dependencies: OpportunityRouteDependencies,
    ):
        route_dependencies.authorize_candidate(candidate_id, authorization)
        candidate = await route_dependencies.get_candidate_row(candidate_id)
        return await opportunity_service.list_opportunities(
            candidate_id, candidate, route_dependencies.service
        )

    @router.get("/candidate/{candidate_id}/opportunities")
    async def registered_get_opportunities(
        candidate_id: str,
        authorization: str | None = Header(default=None),
    ):
        return await get_opportunities(candidate_id, authorization, deps)

    @router.post("/candidate/{candidate_id}/opportunities/{rec_id}/respond")
    async def respond_to_opportunity(
        candidate_id: str,
        rec_id: str,
        body: OpportunityResponseIn,
        authorization: str | None = Header(default=None),
    ):
        deps.authorize_candidate(candidate_id, authorization)
        await deps.get_candidate_row(candidate_id)
        return await opportunity_service.respond_to_opportunity(
            candidate_id, rec_id, body.response, deps.service
        )

    async def job_action(candidate_id, rec_id, authorization, action, reason=None):
        deps.authorize_candidate(candidate_id, authorization)
        candidate = await deps.get_candidate_row(candidate_id)
        if action == "list":
            return await opportunity_service.list_tracked_jobs(candidate_id, candidate, deps.service)
        if action == "apply":
            return await opportunity_service.apply_job(candidate_id, rec_id, deps.service)
        return await opportunity_service.update_job_state(candidate_id, rec_id, action, reason, deps.service)

    @router.get("/candidate/{candidate_id}/tracked-jobs")
    async def tracked_jobs(candidate_id: str, authorization: str | None = Header(default=None)):
        return await job_action(candidate_id, "", authorization, "list")

    @router.post("/candidate/{candidate_id}/jobs/{rec_id}/track")
    async def track_job(candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)):
        return await job_action(candidate_id, rec_id, authorization, "track")

    @router.delete("/candidate/{candidate_id}/jobs/{rec_id}/track")
    async def untrack_job(candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)):
        return await job_action(candidate_id, rec_id, authorization, "untrack")

    @router.post("/candidate/{candidate_id}/jobs/{rec_id}/view")
    async def view_job(candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)):
        return await job_action(candidate_id, rec_id, authorization, "view")

    @router.post("/candidate/{candidate_id}/jobs/{rec_id}/dismiss")
    async def dismiss_job(candidate_id: str, rec_id: str, body: JobDismissRequest | None = None, authorization: str | None = Header(default=None)):
        reason = deps.service.clean_text(body.reason) if body and deps.service.clean_text else (body.reason if body else None)
        return await job_action(candidate_id, rec_id, authorization, "dismiss", reason)

    @router.post("/candidate/{candidate_id}/jobs/{rec_id}/apply")
    async def apply_job_route(candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)):
        return await job_action(candidate_id, rec_id, authorization, "apply")

    return router
