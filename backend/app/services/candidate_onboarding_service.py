from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text


@dataclass(frozen=True)
class CandidateOnboardingDependencies:
    verify_candidate_session: Callable[[str, str], None]
    get_bearer_token: Callable[[str | None], str]
    verify_google_registration: Callable[[str], tuple[str, str]]
    read_upload_limited: Callable[..., Any]
    extract_resume_text: Callable[[bytes, str], tuple[str, bool]]
    parse_resume: Callable[..., Any]
    session_local: Callable[..., Any]
    upsert_candidate: Callable[..., Any]
    trigger_matching: Callable[[str], Any]
    seed_employment_gaps: Callable[[str, dict], Any]
    normalize_frontend: Callable[[dict], dict]
    issue_session_token: Callable[[str], str]
    http_exception: Callable[..., Exception]
    max_resume_bytes: int


async def onboard_resume(file: Any, existing_id: str | None, authorization: str | None, google_registration: str | None, dependencies: CandidateOnboardingDependencies) -> dict:
    google_identity = None
    if existing_id:
        dependencies.verify_candidate_session(dependencies.get_bearer_token(authorization), existing_id)
    elif google_registration:
        google_identity = dependencies.verify_google_registration(google_registration)

    filename = (file.filename or "").lower()
    extension = filename.rsplit(".", 1)[-1] if "." in filename else ""
    extension = f".{extension}" if extension else ""
    if extension not in {".pdf", ".doc", ".docx"}:
        raise dependencies.http_exception(status_code=400, detail="Unsupported resume type. Please upload a PDF, DOC, or DOCX file.")
    file_bytes = await dependencies.read_upload_limited(file, dependencies.max_resume_bytes)
    if extension == ".pdf" and not file_bytes.startswith(b"%PDF"):
        raise dependencies.http_exception(status_code=400, detail="Uploaded file is not a valid PDF.")
    resume_text, used_ocr = dependencies.extract_resume_text(file_bytes, extension)
    if len(resume_text.strip()) < 50:
        raise dependencies.http_exception(status_code=400, detail="Resume appears empty or unreadable. Please upload a text-based PDF or a clearer scan.")
    request_id = str(uuid.uuid4())
    parsed = await dependencies.parse_resume(resume_text, candidate_id=existing_id, request_id=request_id)
    if google_identity:
        _, verified_email = google_identity
        parsed_email = parsed.get("email")
        if not isinstance(parsed_email, str) or parsed_email.strip().casefold() != verified_email.casefold():
            raise dependencies.http_exception(status_code=422, detail="Resume email must match the verified Google account.")
    fingerprint = hashlib.sha256(file_bytes).hexdigest()
    if not existing_id:
        async with dependencies.session_local() as db:
            duplicate = await db.execute(text("SELECT candidate_id FROM internal_candidate_resumes WHERE resume_fingerprint = :fp LIMIT 1"), {"fp": fingerprint})
            if duplicate.fetchone():
                raise dependencies.http_exception(status_code=409, detail="Duplicate resume")
    if existing_id:
        candidate_id = await dependencies.upsert_candidate(parsed, fingerprint, file_bytes, file.filename or "resume.pdf", resume_text=resume_text, existing_id=existing_id, telemetry_request_id=request_id)
    else:
        candidate_id = await dependencies.upsert_candidate(parsed, fingerprint, file_bytes, file.filename or "resume.pdf", resume_text=resume_text, force_new=True, telemetry_request_id=request_id, google_identity=google_identity)
    asyncio.ensure_future(dependencies.trigger_matching(candidate_id))
    asyncio.ensure_future(dependencies.seed_employment_gaps(candidate_id, parsed))
    profile = dependencies.normalize_frontend({**parsed, "id": candidate_id})
    profile["_meta"] = {"used_ocr": used_ocr}
    profile["candidate_token"] = dependencies.issue_session_token(candidate_id)
    return profile
