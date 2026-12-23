"""HTTP routes for resume upload, verification, replacement, and processing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, BackgroundTasks, Cookie, File, Form, Header, HTTPException, UploadFile
from sqlalchemy import text

from app.profile import change_log
from app.resumes.service import ResumeProcessingDependencies, run_resume_parse_in_background
from app.storage.paths import DOCS_DIR
from app.storage.documents import extract_word_text, validate_replacement_upload

router = APIRouter()


@dataclass(frozen=True)
class ResumeRouteDependencies:
    processing: ResumeProcessingDependencies
    extract_resume_text: Callable[[bytes, str], tuple[str, bool]]
    extract_pdf_text: Callable[[bytes], tuple[str, bool]]
    parse_resume_with_llm: Callable[..., Awaitable[dict]]
    active_candidates: set[str]


_dependencies: ResumeRouteDependencies | None = None


def configure_dependencies(dependencies: ResumeRouteDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> ResumeRouteDependencies:
    if _dependencies is None:
        raise RuntimeError("Resume route dependencies are not configured")
    return _dependencies


@router.post("/onboarding/parse-resume")
async def parse_resume(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    existing_id: str | None = None,
    authorization: str | None = Header(default=None),
    google_registration: str | None = Header(default=None, alias="X-Google-Registration"),
    google_registration_cookie: str | None = Cookie(default=None, alias="eve_google_registration"),
    application_context: str | None = Form(default=None),
):
    deps = _deps()
    processing = deps.processing
    # Allocate the first-time candidate identity before scheduling background
    # work. The profile upsert preserves this ID for a new insert and existing
    # candidates continue to use their authoritative existing_id.
    processing_candidate_id = existing_id or str(uuid.uuid4())
    if existing_id:
        processing.verify_candidate_session(processing.get_bearer_token(authorization), existing_id)
    elif google_registration or google_registration_cookie:
        processing.verify_google_registration(google_registration or google_registration_cookie)
    else:
        raise HTTPException(status_code=401, detail="A candidate session is required before uploading a resume.")
    validated_application_context = None
    if isinstance(application_context, str) and application_context.strip():
        try:
            parsed_context = json.loads(application_context)
            source = parsed_context.get("source") if isinstance(parsed_context, dict) else None
            job_id = parsed_context.get("job_id") if isinstance(parsed_context, dict) else None
            if source not in {"linkedin", "recruiter_link"} or not isinstance(job_id, str):
                raise ValueError
            job_id = str(uuid.UUID(job_id))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid application context.") from exc
        async with processing.session_local() as db:
            job = await db.execute(text("""
                SELECT id FROM job_descriptions
                WHERE id = CAST(:job_id AS UUID) AND is_active = TRUE
                  AND LOWER(COALESCE(status, '')) IN ('active', 'open', 'published')
                  AND LOWER(COALESCE(job_status, '')) IN ('active', 'open', 'published')
                LIMIT 1
            """), {"job_id": job_id})
            if not job.first():
                raise HTTPException(status_code=400, detail="This job is no longer available.")
        validated_application_context = {"source": source, "job_id": job_id}
    filename = file.filename or "resume.pdf"
    extension = Path(filename).suffix.lower()
    if extension not in {".pdf", ".doc", ".docx"}:
        raise HTTPException(status_code=400, detail="Unsupported resume type. Please upload a PDF, DOC, or DOCX file.")
    file_bytes = await processing.read_upload_limited(file, processing.max_resume_bytes)
    if extension == ".pdf" and not file_bytes.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Uploaded file is not a valid PDF.")
    if existing_id:
        async with processing.session_local() as db:
            candidate = await db.execute(text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"), {"cid": existing_id})
            if not candidate.fetchone():
                raise HTTPException(status_code=404, detail="Candidate was not found.")
            await db.execute(
                text(
                    "UPDATE candidates SET parsing_status = 'pending', last_error = NULL,"
                    " parsing_started_at = now(), updated_at = now() WHERE id = :cid"
                ),
                {"cid": existing_id},
            )
            await db.commit()
    background_tasks.add_task(
        run_resume_parse_in_background,
        processing_candidate_id,
        file_bytes,
        filename,
        dependencies=processing,
        active_candidates=deps.active_candidates,
        parse_resume=deps.parse_resume_with_llm,
        application_context=validated_application_context,
    )
    return {
        "success": True,
        "candidate_id": processing_candidate_id,
        "parsing_status": "pending",
    }


@router.post("/candidate/{candidate_id}/resume-processing/retry")
async def retry_resume_processing(candidate_id: str, background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)):
    deps = _deps().processing
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    candidate = await deps.get_candidate_row(candidate_id)
    raw_data = candidate.get("raw_data") if isinstance(candidate, dict) else None
    persisted_context = raw_data.get("linkedin_apply_context") if isinstance(raw_data, dict) else None
    if not isinstance(persisted_context, dict):
        persisted_context = None
    stored_name = candidate.get("resume_file_path")
    if not stored_name:
        raise HTTPException(status_code=404, detail="No stored resume is available to retry.")
    resume_path = (DOCS_DIR / candidate_id / "resume" / Path(stored_name).name).resolve()
    if DOCS_DIR.resolve() not in resume_path.parents or not resume_path.is_file():
        raise HTTPException(status_code=404, detail="Stored resume file was not found.")
    file_bytes = await asyncio.to_thread(resume_path.read_bytes)
    async with deps.session_local() as db:
        await db.execute(
            text(
                "UPDATE candidates SET parsing_status = 'pending',"
                " parsing_started_at = now(), updated_at = now() WHERE id = :cid"
            ),
            {"cid": candidate_id},
        )
        await db.commit()
    background_tasks.add_task(
        run_resume_parse_in_background,
        candidate_id,
        file_bytes,
        stored_name,
        dependencies=deps,
        active_candidates=_deps().active_candidates,
        parse_resume=_deps().parse_resume_with_llm,
        application_context=persisted_context,
    )
    return {"success": True, "candidate_id": candidate_id, "parsing_status": "pending"}


@router.delete("/candidate/{candidate_id}/resume")
async def delete_resume(candidate_id: str, authorization: str | None = Header(default=None)):
    deps = _deps().processing
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    await deps.get_candidate_row(candidate_id)
    async with deps.session_local() as db:
        row = await db.execute(text("SELECT id, source_path FROM internal_candidate_resumes WHERE candidate_id = :cid ORDER BY created_at DESC LIMIT 1"), {"cid": candidate_id})
        result = row.fetchone()
    if not result:
        raise HTTPException(status_code=404, detail="No resume found.")
    resume_id, source_path = result[0], result[1]
    async with deps.session_local() as db:
        await db.execute(text("DELETE FROM internal_candidate_resumes WHERE id = :rid AND candidate_id = :cid"), {"rid": resume_id, "cid": candidate_id})
        await db.commit()
        await deps.profile_cache.invalidate(candidate_id)
    stored_file_path = deps.resolve_candidate_document_path(candidate_id, "resume", source_path)
    if stored_file_path:
        try:
            stored_file_path.unlink(missing_ok=True)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Could not delete resume file %s: %s", source_path, exc)
    deleted_name = Path(source_path or "resume").name
    await change_log.record(
        deps.session_local,
        candidate_id,
        change_log.DOCUMENTS,
        [
            change_log.Change(
                field="resume",
                before=deleted_name,
                after=None,
                label="Resume deleted",
                big_change=change_log.big_change("resume", deleted_name, None),
            )
        ],
    )
    return {"status": "deleted"}


@router.post("/candidate/{candidate_id}/resume/verify")
async def verify_resume_identity(candidate_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None)):
    deps = _deps().processing
    deps.authorize_candidate(candidate_id, authorization)
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF resumes are supported.")
    file_bytes = await deps.read_upload_limited(file, deps.max_resume_bytes)
    # Reading a PDF (OCR for scanned ones) is slow CPU work: a worker
    # thread keeps every other user's requests moving meanwhile.
    resume_text, _ = await asyncio.to_thread(_deps().extract_pdf_text, file_bytes)
    if len(resume_text.strip()) < 50:
        raise HTTPException(status_code=400, detail="Resume appears empty or unreadable.")
    parsed = await _deps().parse_resume_with_llm(resume_text, candidate_id=candidate_id, endpoint=f"/api/candidate/{candidate_id}/resume/verify")
    return {"name": parsed.get("name") or "", "email": parsed.get("email") or ""}


@router.post("/candidate/{candidate_id}/resume/replace")
async def replace_resume(candidate_id: str, file: UploadFile = File(...), authorization: str | None = Header(default=None)):
    deps = _deps().processing
    deps.verify_candidate_session(deps.get_bearer_token(authorization), candidate_id)
    old_row = await deps.get_candidate_row(candidate_id)
    file_bytes = await deps.read_upload_limited(file, deps.max_resume_bytes)
    extension = validate_replacement_upload(file.filename or "resume.pdf", file.content_type, file_bytes)
    resume_text = (
        (await asyncio.to_thread(_deps().extract_pdf_text, file_bytes))[0]
        if extension == ".pdf"
        else await asyncio.to_thread(extract_word_text, file_bytes, extension)
    )
    if len(resume_text.strip()) < 50:
        raise HTTPException(status_code=400, detail="Resume appears empty or unreadable.")
    parsed = await _deps().parse_resume_with_llm(resume_text, candidate_id=candidate_id, endpoint=f"/api/candidate/{candidate_id}/resume/replace")
    await deps.upsert_candidate(parsed, hashlib.sha256(file_bytes).hexdigest(), file_bytes, file.filename or "resume.pdf", resume_text=resume_text, existing_id=candidate_id)
    profile_rebuilt = await _after_resume_replaced(
        deps, candidate_id, old_row, parsed, file.filename or "resume.pdf"
    )
    if not profile_rebuilt:
        raise HTTPException(
            status_code=503,
            detail="Resume was stored, but the candidate profile could not be rebuilt. Please try again.",
        )
    # trigger_matching is an awaitable durable refresh: it returns only after
    # the recommendation batch has committed (or a terminal refresh outcome
    # has been recorded). This prevents the response from racing Dashboard's
    # follow-up recommendations request.
    matching_result = await deps.trigger_matching(candidate_id)
    if getattr(matching_result, "status", None) not in {"completed", "completed_empty"}:
        raise HTTPException(
            status_code=503,
            detail="Resume was processed, but fresh job recommendations are not available yet. Please try again.",
        )
    profile_row = {**parsed, "id": candidate_id}
    profile_row["candidate_certificates"] = await deps.load_candidate_certificates(candidate_id)
    return {"status": "replaced", "filename": file.filename, "profile": deps.normalize_for_frontend(profile_row)}


async def _after_resume_replaced(
    deps: Any, candidate_id: str, old_row: dict, parsed: dict, filename: str
) -> bool:
    """Compare the new resume with the old one, then rebuild the profile from it.

    Eve asks about what is new in the chat; nothing missing from the new
    resume leaves the profile until the candidate says so. Best-effort: the
    replacement itself is already saved.
    """
    from app.profile import eve_runner, resume_update

    try:
        diff = resume_update.compare(resume_update.snapshot(old_row or {}), parsed)
        if resume_update.has_changes(diff):
            await resume_update.save(deps.session_local, candidate_id, diff, filename)
        await deps.profile_cache.invalidate(candidate_id)
        # Production must use the completion barrier. Falling back to the
        # legacy fire-and-forget shape could let matching snapshot stale data.
        await eve_runner.request_profile_ai(candidate_id, source="resume", wait=True)
        return True
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "[resume] follow-up after replacement failed candidate=%s",
            candidate_id,
            exc_info=True,
        )
        return False
