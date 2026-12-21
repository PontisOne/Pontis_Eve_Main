"""HTTP routes for the candidate profile domain."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Header
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

from app.profile.persistence import (
    ProfilePersistenceDependencies,
    get_candidate_profile_payload,
    get_candidate_row,
)
from app.profile.service import (
    ProfileStrengthDependencies,
    ProfileUpdateDependencies,
    get_profile_strength,
    update_profile,
)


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


class CandidatePhoneRequest(BaseModel):
    # E.164 as produced by libphonenumber on the client, e.g. "+919876543210".
    phone: str = Field(pattern=r"^\+[1-9]\d{6,14}$")


class AddExperienceRequest(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    company: str = Field(min_length=2, max_length=300)
    start_date: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    end_date: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    location: str = Field(default="", max_length=300)
    description: str = Field(min_length=10, max_length=5000)
    overlap_explanation: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def check_dates(self) -> AddExperienceRequest:
        from datetime import date

        start = date.fromisoformat(f"{self.start_date}-01")
        end = (
            date.fromisoformat(f"{self.end_date}-01") if self.end_date else date.today()
        )
        if start > date.today():
            raise ValueError("Start month cannot be in the future.")
        if start > end:
            raise ValueError("Start month must be on or before the end month.")
        if self.overlap_explanation and not self.overlap_explanation.strip():
            raise ValueError("Explain the overlapping dates or correct them.")
        return self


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


async def add_candidate_experience(
    candidate_id: str,
    body: AddExperienceRequest,
    authorization: str | None = Header(default=None),
):
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    from app.profile.experience_entry import add_experience

    return await add_experience(candidate_id, body, deps.update)


async def update_candidate_phone(
    candidate_id: str,
    body: CandidatePhoneRequest,
    authorization: str | None = Header(default=None),
):
    """Store the mobile number the candidate entered during onboarding.

    This number is the account's identity phone: the background resume parser
    compares the resume's phone against it and rejects mismatching resumes.
    """
    deps = _deps()
    deps.authorize_candidate(candidate_id, authorization)
    persistence = deps.persistence
    async with persistence.session_local() as db:
        result = await db.execute(
            text(
                "UPDATE candidates SET phone = :phone, updated_at = now() "
                "WHERE id = :cid"
            ),
            {"cid": candidate_id, "phone": body.phone},
        )
        if not result.rowcount:
            raise persistence.http_exception(
                status_code=404, detail="Candidate was not found."
            )
        await db.commit()
    await persistence.profile_cache.invalidate(candidate_id)
    return {"success": True, "candidate_id": candidate_id, "phone": body.phone}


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
    candidate_name = (
        deps.pdf_safe_text(profile.get("name")) or f"candidate_{candidate_id}"
    )
    filename = deps.pdf_filename(candidate_name, candidate_id)
    pdf_bytes = deps.build_candidate_profile_pdf(profile)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def create_router() -> APIRouter:
    router = APIRouter()
    router.add_api_route(
        "/candidate/{candidate_id}/profile", get_candidate_profile, methods=["GET"]
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile", update_candidate_profile, methods=["PUT"]
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile/experience",
        add_candidate_experience,
        methods=["POST"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/phone", update_candidate_phone, methods=["PUT"]
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile/strength",
        get_candidate_profile_strength,
        methods=["GET"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile/download",
        download_candidate_profile,
        methods=["GET"],
    )
    return router


router = create_router()
