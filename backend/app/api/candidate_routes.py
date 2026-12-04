from __future__ import annotations

import inspect
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, get_type_hints

from fastapi import APIRouter, File, Header, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.services import account_service, candidate_profile_service, candidate_onboarding_service, profile_pdf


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
    additional_information: str = ""
    hobbies: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class CandidateRouteDependencies:
    profile: candidate_profile_service.CandidateProfileDependencies
    profile_read: candidate_profile_service.CandidateProfileReadDependencies
    profile_update: candidate_profile_service.CandidateProfileUpdateDependencies
    onboarding: candidate_onboarding_service.CandidateOnboardingDependencies
    account: account_service.AccountDependencies
    get_candidate_row: Callable[[str], Awaitable[dict]]
    authorize_candidate: Callable[[str, str | None], None]
    verify_candidate_session: Callable[[str, str], None]
    get_bearer_token: Callable[[str | None], str]
    read_upload_limited: Callable[[UploadFile, int], Awaitable[bytes]]
    max_photo_bytes: int
    pdf_safe_text: Callable[[Any], str]
    pdf_filename: Callable[[str, str], str]
    build_candidate_profile_pdf: Callable[[dict], bytes]


async def upload_profile_photo(
    candidate_id: str,
    file: UploadFile = File(...),
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    file_bytes = await deps.read_upload_limited(file, deps.max_photo_bytes)
    return await candidate_profile_service.upload_photo(
        candidate_id,
        existing,
        file_bytes,
        file.content_type or "",
        deps.profile,
    )


async def view_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    file_path = await candidate_profile_service.view_photo(
        candidate_id, existing, deps.profile
    )
    suffix = Path(file_path).suffix.lower()
    media_type = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
        "gif": "image/gif",
    }.get(suffix.lstrip("."), "image/jpeg")
    return FileResponse(
        file_path,
        media_type=media_type,
        headers={"Cache-Control": "no-store, max-age=0, must-revalidate"},
    )


async def delete_profile_photo(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    existing = await deps.get_candidate_row(candidate_id)
    return await candidate_profile_service.delete_photo(candidate_id, existing, deps.profile)


async def delete_candidate_account(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    candidate = await deps.get_candidate_row(candidate_id)
    return await account_service.delete_candidate(candidate_id, candidate, deps.account)


async def get_candidate_profile(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    return await candidate_profile_service.get_profile(candidate_id, deps.profile_read)


async def get_candidate_profile_strength(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    return await candidate_profile_service.get_profile_strength(candidate_id, deps.profile_read)


async def update_candidate_profile(
    candidate_id: str,
    body: ManualProfileUpdateRequest,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    return await candidate_profile_service.update_profile(
        candidate_id, body, deps.profile_update
    )


async def download_candidate_profile(
    candidate_id: str,
    authorization: str | None = Header(default=None),
    deps: CandidateRouteDependencies = None,
):
    deps.authorize_candidate(candidate_id, authorization)
    profile = await deps.profile_read.get_profile_payload(candidate_id)
    candidate_row = await deps.get_candidate_row(candidate_id)
    profile["raw_data"] = deps.profile_read.parse_raw_data(candidate_row.get("raw_data"))
    candidate_name = deps.pdf_safe_text(profile.get("name")) or f"candidate_{candidate_id}"
    filename = deps.pdf_filename(candidate_name, candidate_id)
    pdf_bytes = deps.build_candidate_profile_pdf(profile)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def parse_resume(
    file: UploadFile = File(...),
    existing_id: str | None = None,
    authorization: str | None = Header(default=None),
    google_registration: str | None = Header(default=None, alias="X-Google-Registration"),
    deps: CandidateRouteDependencies = None,
):
    return await candidate_onboarding_service.onboard_resume(
        file, existing_id, authorization, google_registration, deps.onboarding
    )


def create_candidate_router(deps: CandidateRouteDependencies) -> APIRouter:
    router = APIRouter()

    def bound(handler):
        route = partial(handler, deps=deps)
        # FastAPI uses endpoint metadata during registration (including
        # ``__name__`` for route naming).  A partial does not expose that
        # metadata by itself, so preserve the wrapped handler's identity
        # before publishing the dependency-free signature below.
        route.__name__ = handler.__name__
        route.__qualname__ = handler.__qualname__
        route.__module__ = handler.__module__
        type_hints = get_type_hints(handler)
        parameters = [
            parameter.replace(annotation=type_hints.get(name, parameter.annotation))
            for name, parameter in inspect.signature(handler).parameters.items()
            if name != "deps"
        ]
        route.__signature__ = inspect.Signature(
            parameters=parameters,
            return_annotation=type_hints.get(
                "return", inspect.signature(handler).return_annotation
            ),
        )
        return route

    router.add_api_route(
        "/candidate/{candidate_id}/photo",
        bound(upload_profile_photo),
        methods=["POST"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/photo/view",
        bound(view_profile_photo),
        methods=["GET"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/photo",
        bound(delete_profile_photo),
        methods=["DELETE"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/account",
        bound(delete_candidate_account),
        methods=["DELETE"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile",
        bound(get_candidate_profile),
        methods=["GET"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile/strength",
        bound(get_candidate_profile_strength),
        methods=["GET"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile",
        bound(update_candidate_profile),
        methods=["PUT"],
    )
    router.add_api_route(
        "/candidate/{candidate_id}/profile/download",
        bound(download_candidate_profile),
        methods=["GET"],
    )
    router.add_api_route("/onboarding/parse-resume", bound(parse_resume), methods=["POST"])
    return router
