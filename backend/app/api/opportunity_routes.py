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

    return router
