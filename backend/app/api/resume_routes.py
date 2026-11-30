from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import inspect
from pathlib import Path
from typing import Any, Awaitable, Callable, get_type_hints

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse

from app.services import resume_management_service


@dataclass(frozen=True)
class ResumeRouteDependencies:
    resume_management: resume_management_service.ResumeManagementDependencies
    onboarding: Any
    application_resume_path: Callable[..., Path | None]
    application_service: Any
    application_dependencies: Any
    get_candidate_row: Callable[[str], Awaitable[dict]]
    get_job_match_improvement_row: Callable[[str, str], Awaitable[dict]]
    authorize_candidate: Callable[[str, str | None], None]
    verify_candidate_session: Callable[[str, str], None]
    get_bearer_token: Callable[[str | None], str]
    verify_document_view_session: Callable[[str, str | None, str | None], None]
    read_upload_limited: Callable[[UploadFile, int], Awaitable[bytes]]
    document_media_type: Callable[[Path], str]
    trigger_matching: Callable[[str], Awaitable[None]]
    max_resume_bytes: int


def _verify_candidate(deps: ResumeRouteDependencies, candidate_id: str, authorization: str | None) -> None:
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)


async def get_candidate_documents(candidate_id: str, authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    return await resume_management_service.list_candidate_documents(candidate_id, deps.resume_management)


async def view_resume(
    candidate_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
    deps: ResumeRouteDependencies = None,
):
    deps.verify_document_view_session(candidate_id, authorization, candidate_token)
    candidate = await deps.get_candidate_row(candidate_id)
    filename, file_path = await resume_management_service.resolve_resume_document(
        candidate_id, candidate.get("resume_file_path"), deps.resume_management
    )
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(file_path),
        media_type=deps.document_media_type(file_path),
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


async def view_application_resume(
    candidate_id: str,
    resume_id: str,
    download: bool = False,
    authorization: str | None = Header(default=None),
    candidate_token: str | None = Form(default=None),
    deps: ResumeRouteDependencies = None,
):
    deps.verify_document_view_session(candidate_id, authorization, candidate_token)
    await deps.get_candidate_row(candidate_id)
    filename, path = await resume_management_service.resolve_application_resume(
        candidate_id, resume_id, deps.application_resume_path, deps.resume_management
    )
    disposition = "attachment" if download else "inline"
    return FileResponse(
        str(path),
        media_type="application/pdf",
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


async def delete_resume(candidate_id: str, authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    return await resume_management_service.delete_candidate_resume(candidate_id, deps.resume_management)


async def verify_resume_identity(candidate_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    deps.authorize_candidate(candidate_id, authorization)
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF resumes are supported.")
    file_bytes = await deps.read_upload_limited(file, deps.max_resume_bytes)
    return await resume_management_service.verify_resume_identity(candidate_id, file_bytes, deps.resume_management)


async def replace_resume(candidate_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF resumes are supported.")
    result = await resume_management_service.replace_candidate_resume(
        candidate_id, await file.read(), file.filename or "resume.pdf", deps.resume_management
    )
    import asyncio

    asyncio.ensure_future(deps.trigger_matching(candidate_id))
    return result


async def upload_certificate(candidate_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    allowed = (".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg")
    if not any((file.filename or "").lower().endswith(ext) for ext in allowed):
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    return await resume_management_service.upload_certificate(
        candidate_id, file.filename or "", await file.read(), deps.resume_management
    )


async def view_certificate(candidate_id: str, cert_id: str, download: bool = False, authorization: str | None = Header(default=None), candidate_token: str | None = Form(default=None), deps: ResumeRouteDependencies = None):
    deps.verify_document_view_session(candidate_id, authorization, candidate_token)
    await deps.get_candidate_row(candidate_id)
    filename, path = await resume_management_service.resolve_certificate(candidate_id, cert_id, deps.resume_management)
    disposition = "attachment" if download else "inline"
    return FileResponse(str(path), media_type=deps.document_media_type(path), filename=filename, headers={"Content-Disposition": f'{disposition}; filename="{filename}"'})


async def delete_certificate(candidate_id: str, cert_id: str, authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    return await resume_management_service.delete_certificate(candidate_id, cert_id, deps.resume_management)


async def replace_certificate(candidate_id: str, cert_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    _verify_candidate(deps, candidate_id, authorization)
    await deps.get_candidate_row(candidate_id)
    allowed = (".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg")
    if not any((file.filename or "").lower().endswith(ext) for ext in allowed):
        raise HTTPException(status_code=400, detail="Unsupported file type.")
    return await resume_management_service.replace_certificate(
        candidate_id, cert_id, file.filename or "", await file.read(), deps.resume_management
    )


async def download_updated_resume(candidate_id: str, authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    deps.authorize_candidate(candidate_id, authorization)
    candidate = await deps.get_candidate_row(candidate_id)
    file_path, filename = await resume_management_service.updated_resume_download(candidate_id, candidate, deps.resume_management)
    return FileResponse(str(file_path), media_type=deps.document_media_type(file_path), filename=filename, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def download_application_resume(candidate_id: str, rec_id: str, authorization: str | None = Header(default=None), deps: ResumeRouteDependencies = None):
    deps.authorize_candidate(candidate_id, authorization)
    candidate = await deps.get_candidate_row(candidate_id)
    job = await deps.get_job_match_improvement_row(candidate_id, rec_id)
    destination, filename = await deps.application_service.persist_application_resume(candidate_id, rec_id, candidate, job, deps.application_dependencies)
    return FileResponse(str(destination), media_type="application/pdf", filename=filename, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def parse_resume(
    file: UploadFile = File(...),
    existing_id: str | None = None,
    authorization: str | None = Header(default=None),
    google_registration: str | None = Header(default=None, alias="X-Google-Registration"),
    deps: ResumeRouteDependencies = None,
):
    from app.services import candidate_onboarding_service

    # Direct server-level compatibility callers may invoke the handler without
    # FastAPI resolving Header defaults.  Treat those sentinel objects as the
    # omitted optional headers they represent; real HTTP values are strings.
    if not isinstance(authorization, str):
        authorization = None
    if not isinstance(google_registration, str):
        google_registration = None

    return await candidate_onboarding_service.onboard_resume(
        file,
        existing_id,
        authorization,
        google_registration,
        deps.onboarding,
    )


def create_resume_router(deps: ResumeRouteDependencies) -> APIRouter:
    router = APIRouter()

    def bound(handler):
        route = partial(handler, deps=deps)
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

    router.add_api_route("/candidate/{candidate_id}/documents", bound(get_candidate_documents), methods=["GET"])
    router.add_api_route("/candidate/{candidate_id}/resume/view", bound(view_resume), methods=["GET", "POST"])
    router.add_api_route("/candidate/{candidate_id}/application-resumes/{resume_id}/view", bound(view_application_resume), methods=["GET", "POST"])
    router.add_api_route("/candidate/{candidate_id}/resume", bound(delete_resume), methods=["DELETE"])
    router.add_api_route("/candidate/{candidate_id}/resume/verify", bound(verify_resume_identity), methods=["POST"])
    router.add_api_route("/candidate/{candidate_id}/resume/replace", bound(replace_resume), methods=["POST"])
    router.add_api_route("/candidate/{candidate_id}/certificates/upload", bound(upload_certificate), methods=["POST"])
    router.add_api_route("/candidate/{candidate_id}/certificates/{cert_id}/view", bound(view_certificate), methods=["GET", "POST"])
    router.add_api_route("/candidate/{candidate_id}/certificates/{cert_id}", bound(delete_certificate), methods=["DELETE"])
    router.add_api_route("/candidate/{candidate_id}/certificates/{cert_id}/replace", bound(replace_certificate), methods=["POST"])
    router.add_api_route("/candidate/{candidate_id}/resume/updated/download", bound(download_updated_resume), methods=["GET"])
    router.add_api_route("/candidate/{candidate_id}/jobs/{rec_id}/resume/download", bound(download_application_resume), methods=["GET"])
    router.add_api_route("/onboarding/parse-resume", bound(parse_resume), methods=["POST"])
    return router
