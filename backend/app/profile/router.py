"""HTTP routes for the candidate profile domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from fastapi import APIRouter, Header
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.profile.persistence import ProfilePersistenceDependencies, get_candidate_row, get_candidate_profile_payload
from app.profile.service import ProfileStrengthDependencies, ProfileUpdateDependencies, get_profile_strength, update_profile


class ManualProfileUpdateRequest(BaseModel):
    name: str = ""
    headline: str = ""
    location: str = ""
    experience_years: float | None = None
    availability: str = ""
    salary_expectation: str = ""
    bio: str = ""
    work_experience: list[dict[str, Any]] = Field(default_factory=list)
    education: list[dict[str, Any]] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    preferred_roles: list[str] = Field(default_factory=list)
    primary_target_role: str | None = None
    additional_information: str = ""
    hobbies: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ProfileRouteDependencies:
    persistence: ProfilePersistenceDependencies
    update: ProfileUpdateDependencies
    strength: ProfileStrengthDependencies
    authorize_candidate: Callable[[str, str | None], None]
    pdf_safe_text: Callable[[Any], str]
    pdf_filename: Callable[[str, str], str]
    build_candidate_profile_pdf: Callable[[dict], bytes]


_dependencies: ProfileRouteDependencies | None = None


def configure_dependencies(dependencies: ProfileRouteDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> ProfileRouteDependencies:
    if _dependencies is None:
        raise RuntimeError("Profile route dependencies are not configured")
    return _dependencies


async def get_candidate_profile(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    return await get_candidate_profile_payload(candidate_id, deps.persistence)


async def update_candidate_profile(
    candidate_id: str,
    body: ManualProfileUpdateRequest,
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    return await update_profile(candidate_id, body, deps.update)


async def get_candidate_profile_strength(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    return await get_profile_strength(candidate_id, deps.strength)


async def download_candidate_profile(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    profile = await get_candidate_profile_payload(candidate_id, deps.persistence)
    candidate_row = await get_candidate_row(candidate_id, deps.persistence)
    profile["raw_data"] = deps.persistence.parse_raw_data(candidate_row.get("raw_data"))
    candidate_name = deps.pdf_safe_text(profile.get("name")) or f"candidate_{candidate_id}"
    filename = deps.pdf_filename(candidate_name, candidate_id)
    pdf_bytes = deps.build_candidate_profile_pdf(profile)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def create_router() -> APIRouter:
    router = APIRouter()
    router.add_api_route("/candidate/{candidate_id}/profile", get_candidate_profile, methods=["GET"])
    router.add_api_route("/candidate/{candidate_id}/profile", update_candidate_profile, methods=["PUT"])
    router.add_api_route("/candidate/{candidate_id}/profile/strength", get_candidate_profile_strength, methods=["GET"])
    router.add_api_route("/candidate/{candidate_id}/profile/download", download_candidate_profile, methods=["GET"])
    return router


router = create_router()
