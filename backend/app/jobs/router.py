"""Jobs, matching and recommendation API routes."""

import asyncio
import json
import logging
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import profile_cache
from fastapi import APIRouter, Header, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

from app.job_ingestion.lifecycle import candidate_visible_where
from app.jobs import job_link
from app.jobs.score_semantics import public_match_score
from app.job_ingestion.normalize import (
    normalize_opportunity_type as _normalize_opportunity_type,
)
from location_matching import country_eligible
from recommendation_telemetry import (
    GET_DIAGNOSTIC_EVENT,
    diagnostic_event,
    new_request_correlation_id,
    pseudonymize_candidate_id,
)
from skill_normalization import canonical_skill_key
from app.documents.docx_editor import UnsupportedDocxEdit
from app.documents.docx_editor import apply_changes as apply_docx_changes
from app.documents.job_resume_pdf import PdfEditError, render_job_resume_pdf
from app.documents.renderer import DocxRenderError, render_docx_to_pdf
from app.documents.resume_pages import render_pages
from app.documents.pdf_extractor import extract_pdf
from .service import (
    _application_resume_company_identity,
    _application_resume_filename,
    _application_resume_path,
    _application_resume_storage_key,
    _candidate_profile_skills,
    _get_job_match_improvement_row,
    _job_missing_requirements,
    _job_required_skills,
    build_resume_chat_context,
    classify_resume_job_skills,
    get_recommendation_resume_state,
    get_current_recommendation_batch_state,
    validate_resume_document_changes,
    _resolve_application_resume_path,
)


def _recommendation_batch_product_date(value: Any):
    """Interpret a DB batch timestamp in the configured product timezone.

    PostgreSQL normally returns an aware value for TIMESTAMPTZ.  The explicit
    naive branch treats legacy/test values as wall-clock time in the product
    timezone instead of silently using the host timezone.
    """
    if value is None:
        return None
    product_timezone = ZoneInfo(os.environ.get("PRODUCT_TIMEZONE", "Asia/Kolkata"))
    if value.tzinfo is None:
        return value.replace(tzinfo=product_timezone).date()
    return value.astimezone(product_timezone).date()


from app.resume_fix.chat_service import (
    append_messages as append_resume_fix_messages,
    change_key as resume_fix_change_key,
    experience_line_question as resume_fix_experience_line_question,
    find_entry_index as resume_fix_find_entry,
    skills_without_experience_line as resume_fix_skills_without_experience_line,
    apply_changes_to_resume as apply_resume_fix_changes,
    clear_messages as clear_resume_fix_messages,
    describe_change as describe_resume_fix_change,
    asked_text as resume_fix_asked_text,
    direct_edit_message as resume_fix_direct_edit_message,
    own_edit_reply as resume_fix_own_edit_reply,
    say_like_eve as resume_fix_say_like_eve,
    hold_risky_removals as resume_fix_hold_risky_removals,
    hold_unused_skills as resume_fix_hold_unused_skills,
    confirmed_unused_skills as resume_fix_confirmed_unused_skills,
    unused_skills_from_history as resume_fix_unused_skills_from_history,
    declined_skills_from_history as resume_fix_declined_skills_from_history,
    plan_skill_turn as resume_fix_plan_skill_turn,
    next_skill_question as resume_fix_next_skill_question,
    drop_lines_still_asked as resume_fix_drop_lines_still_asked,
    promote_confirmed as resume_fix_promote_confirmed,
    promote_spelled_out as resume_fix_promote_spelled_out,
    correction_change as resume_fix_correction_change,
    everywhere_change as resume_fix_everywhere_change,
    is_plain_question as resume_fix_is_question,
    claims_done as resume_fix_claims_done,
    undo_from_words as resume_fix_undo_from_words,
    place_question as resume_fix_place_question,
    own_question as resume_fix_own_question,
    suggestion_message as resume_fix_suggestion_message,
    undo_message as resume_fix_undo_message,
    undo_options as resume_fix_undo_options,
    UNDO_QUESTION as resume_fix_undo_question,
    picked_for_undo as resume_fix_picked_for_undo,
    focus_message as resume_fix_focus_message,
    focus_change as resume_fix_focus_change,
    line_request as resume_fix_line_request,
    role_answer as resume_fix_role_answer,
    write_skill_line as resume_fix_write_skill_line,
    document_text_with_changes as resume_fix_document_text_with_changes,
    resolve_undo as resolve_resume_fix_undo,
    fallback_opening_message,
    finalize_changes as finalize_resume_fix_changes,
    generate_reply as generate_resume_fix_reply,
    insert_opening_message as insert_resume_fix_opening,
    load_messages as load_resume_fix_messages,
    pending_suggestion as resume_fix_pending_suggestion,
    trusted_evidence_text as resume_fix_trusted_text,
)

router = APIRouter()

@router.get("/public/jobs/{job_id}")
async def get_public_job(job_id: str):
    try:
        uuid.UUID(job_id)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="Invalid job ID.")
    async with SessionLocal() as db:
        result = await db.execute(text("""
            SELECT id, title, company_name, location, country, description,
                   requirements, skills_required, skills, experience_required,
                   experience_level, employment_type, remote_policy, salary_range,
                   job_url, status, job_status, is_active
            FROM job_descriptions
            WHERE id = CAST(:job_id AS UUID) AND is_active = TRUE
              AND LOWER(COALESCE(status, '')) IN ('active', 'open', 'published')
              AND LOWER(COALESCE(job_status, '')) IN ('active', 'open', 'published')
            LIMIT 1
        """), {"job_id": job_id})
        row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="This job is no longer available.")
    return {**dict(row), "id": str(row["id"])}

SessionLocal = None
_authorize_candidate = None
_get_candidate_row = None
_effective_profile_strength_percent = None


def _roles_are_open(candidate: dict) -> bool:
    """Allow job discovery once the candidate reaches 70% strength.

    Once open, it stays open (``app.jobs.unlock``): a later drop in the score,
    such as after switching to an unrelated role, never takes New jobs away.
    """
    from app.jobs.unlock import JOBS_UNLOCK_PERCENT, candidate_unlocked

    if candidate_unlocked(candidate):
        return True
    try:
        from profile_strength_service import calculate_profile_strength_v2

        detail = calculate_profile_strength_v2(candidate)
        return float(detail.get("percent") or 0) >= JOBS_UNLOCK_PERCENT
    except (TypeError, ValueError, KeyError):
        logger.exception("[jobs] failed to evaluate V3 role gate")
    return False


_parse_raw_data = None
_candidate_storage_dir = None
_resolve_candidate_document_path = None
_is_candidate_resume_path = None
_clean_str = None
_get_candidate_profile_payload = None
_resume_editor_payload = None
_save_resume_editor_updates = None
_save_recommendation_resume_updates = None
_get_job_match_improvement = None
_trigger_matching = None
_force_recommendation_refresh = None
_validate_resume_fix_credit_claim = None
_voice_intake_completed_for_matching = None
_has_active_subscription = None
_claim_daily_job_access = None
_product_current_date = None
_attempt_delivery = None
logger = logging.getLogger(__name__)


def _emit_get_diagnostics(
    candidate_id: str, request_id: str, fields: dict[str, Any]
) -> None:
    """Best-effort aggregate GET diagnostics; never affect the response."""
    try:
        event = diagnostic_event(
            GET_DIAGNOSTIC_EVENT,
            correlation_id=request_id,
            candidate_key=pseudonymize_candidate_id(candidate_id),
            fields=fields,
        )
        logger.info("%s", event)
    except Exception as exc:
        logger.warning(
            "[jobs-telemetry] diagnostic emission failed error_type=%s",
            type(exc).__name__,
        )


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


def _scoped_resume_path(
    candidate_id: str, recommendation_id: str, state: dict[str, Any] | None
) -> Path | None:
    if not state or not state.get("edited_resume_storage_key"):
        return None
    name = Path(str(state["edited_resume_storage_key"])).name
    root = (
        _candidate_storage_dir(candidate_id)
        / "recommendations"
        / recommendation_id
        / "resume"
    ).resolve()
    path = (root / name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path if path.is_file() else None


_RESUME_SUFFIXES = {".pdf", ".docx"}


def _usable_resume(candidate_id: str, key: Any) -> Path | None:
    path = (
        _resolve_candidate_document_path(candidate_id, "resume", key) if key else None
    )
    if path and path.is_file() and path.suffix.casefold() in _RESUME_SUFFIXES:
        return path
    return None


async def _original_resume_file(
    candidate_id: str, candidate: dict[str, Any]
) -> Path | None:
    """The candidate's own uploaded resume (PDF or DOCX), wherever it is stored.

    Tries the stored original key, then the profile's resume path, then the
    latest internal resume record, so an older upload or a moved storage key
    does not hide the resume in Fix My Resume.
    """
    raw = _parse_raw_data(candidate.get("raw_data"))
    for key in (
        raw.get("original_resume_storage_key"),
        candidate.get("resume_file_path"),
    ):
        path = _usable_resume(candidate_id, key)
        if path:
            return path
    try:
        async with SessionLocal() as db:
            stored = await db.execute(
                text("""
                    SELECT source_path
                    FROM internal_candidate_resumes
                    WHERE candidate_id = :cid
                    ORDER BY created_at DESC
                    LIMIT 1
                """),
                {"cid": candidate_id},
            )
            row = stored.mappings().first()
    except Exception:  # noqa: BLE001 - the lookup is a best-effort fallback
        logger.info(
            "original_resume_lookup_failed candidate=%s", candidate_id, exc_info=True
        )
        return None
    return _usable_resume(candidate_id, row.get("source_path")) if row else None


def _resume_document_sections(path: Path) -> list[str]:
    """Sections the uploaded resume has; changes are only written into these."""
    try:
        if path.suffix.casefold() == ".docx":
            from docx import Document

            from app.documents.docx_editor import locate_sections

            return sorted(locate_sections(Document(str(path))))
        from app.documents.pdf_inplace_editor import document_sections

        return sorted(document_sections(path.read_bytes()))
    except Exception:  # noqa: BLE001 - unknown sections: do not filter
        logger.info("resume_fix_document_sections_unavailable", exc_info=True)
        return []


class JobSearchStatusRequest(BaseModel):
    status: Literal["happy_where_i_am", "actively_looking"]


class JobMatchImprovementRequest(BaseModel):
    """Edits to the uploaded resume's canonical representation."""

    profile_updates: dict[str, Any] = Field(default_factory=dict)
    fix_credit_claim_id: str | None = None
    confirmed_skills: list[str] = Field(default_factory=list)
    confirmation_state: dict[str, Any] = Field(default_factory=dict)
    rejected_change_ids: list[str] = Field(default_factory=list)
    # Saved changes the candidate undid in the editor.
    removed_change_ids: list[str] = Field(default_factory=list, max_length=100)


class ResumeChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=6000)


class ResumeChatRequest(BaseModel):
    resume: dict[str, Any] = Field(default_factory=dict)
    # Accepted for older clients but ignored: the conversation is loaded from
    # the server-side Fix My Resume session.
    messages: list[ResumeChatMessage] = Field(default_factory=list, max_length=30)
    message: str = Field(min_length=1, max_length=4000)
    confirmation_state: dict[str, Any] = Field(default_factory=dict)
    interaction_state: dict[str, Any] = Field(default_factory=dict)
    # The changes the candidate ticked to undo (Eve's undo checkboxes).
    undo_change_ids: list[str] = Field(default_factory=list, max_length=40)
    # The part they pointed at with "Ask Eve" on the resume: its words,
    # kind and section. ``ask_only`` when they asked nothing more yet.
    focus: dict[str, Any] | None = None
    # Changes the candidate just approved on Eve's card: Eve says what went
    # in and moves on to the next step.
    approved_change_ids: list[str] = Field(default_factory=list, max_length=40)


class ResumeDraftRequest(BaseModel):
    # Approved changes not saved yet (and suggestions being previewed);
    # saved ones are loaded from the server.
    document_changes: list[dict[str, Any]] = Field(default_factory=list, max_length=40)
    # Saved changes the candidate just undid; hidden until the save lands.
    removed_change_ids: list[str] = Field(default_factory=list, max_length=100)


_DRAFT_ACTIONS = {
    "add_skill",
    "add_detail",
    "add_entry",
    "update_entry",
    "replace_text",
    "remove_text",
    "remove_item",
    "move_item",
}
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _draft_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate unsaved changes exactly as a save would accept them."""
    valid = []
    for item in changes:
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=422, detail="Each document change must be an object."
            )
        change_id = str(item.get("change_id") or "").strip()
        try:
            uuid.UUID(change_id)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="Each document change requires a valid change_id.",
            ) from None
        content = str(item.get("content") or "").strip()
        removal = item.get("action") == "remove_text"
        # Section view: a whole section, entry or bullet removed or moved.
        section_view = item.get("action") in {"remove_item", "move_item"}
        if (
            item.get("requires_approval") is not True
            or not str(item.get("candidate_evidence") or "").strip()
            or item.get("action") not in _DRAFT_ACTIONS
            or (not content and not removal and not section_view)
            or (removal and not str(item.get("original_text") or "").strip())
            or (section_view and not str(item.get("item_key") or "").strip())
            or (
                item.get("action") == "move_item"
                and item.get("direction") not in {"up", "down"}
            )
            or len(content) > 2000
        ):
            raise HTTPException(
                status_code=422,
                detail="Only approved, evidenced document changes can be shown.",
            )
        valid.append({**item, "change_id": change_id, "content": content})
    return valid


def _render_resume_draft(
    original: Path, mime: str, changes: list[dict[str, Any]]
) -> dict[str, Any]:
    """Render the candidate's own resume with ``changes``; nothing is saved."""
    with tempfile.TemporaryDirectory(prefix="eve-resume-draft-") as temp_dir:
        work = Path(temp_dir)
        if mime == _DOCX_MIME:
            edited = work / "draft.docx"
            if changes:
                apply_docx_changes(original, edited, changes)
            else:
                edited.write_bytes(original.read_bytes())
            pdf_path = render_docx_to_pdf(edited, work / "draft.pdf")
            return {
                "mime": mime,
                "pages": render_pages(pdf_path.read_bytes(), changes=changes),
                "applied_change_ids": [change["change_id"] for change in changes],
                "unplaced_change_ids": [],
            }
        rendered = render_job_resume_pdf(original, work / "draft.pdf", changes)
        return {
            "mime": "application/pdf",
            "pages": render_pages(
                rendered.path.read_bytes(),
                highlights=rendered.highlights,
                changes=changes,
            ),
            "applied_change_ids": rendered.applied_ids,
            # Changes that do not fit into the resume's existing sections:
            # they are not written anywhere else.
            "unplaced_change_ids": rendered.unplaced_ids,
        }


def _experience_years(value: Any) -> float | None:
    """Read a conservative numeric experience value from profile/JD data."""
    if value is None:
        return None
    match = re.search(r"\d+(?:\.\d+)?", str(value))
    return float(match.group()) if match else None


def _resume_gap_report(
    context: dict[str, Any], resume: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build job-specific gaps from authoritative server context."""
    matching = context.get("matching") or {}
    candidate = context.get("candidate") or {}
    job = context.get("job") or {}
    gaps: list[dict[str, Any]] = []
    for item in matching.get("skill_gaps") or []:
        if item.get("classification") in {
            "missing",
            "partially_matched",
            "underrepresented",
        }:
            gaps.append(
                {
                    "section": "skills",
                    "label": item.get("skill"),
                    "detail": item.get("explanation"),
                }
            )
    required = _experience_years(
        job.get("experience_required") or matching.get("experience_requirement")
    )
    candidate_years = _experience_years(
        resume.get("experience_years")
        or candidate.get("experience_years")
        or candidate.get("total_experience_years")
    )
    if required is not None and (candidate_years is None or candidate_years < required):
        actual = (
            "not specified" if candidate_years is None else f"{candidate_years:g} years"
        )
        gaps.append(
            {
                "section": "experience",
                "label": "Required experience",
                "detail": f"This role requires {required:g} years; your profile shows {actual}.",
            }
        )
    for requirement in matching.get("missing_requirements") or []:
        gaps.append(
            {
                "section": "requirements",
                "label": "Job requirement",
                "detail": str(requirement),
            }
        )
    return [item for item in gaps if item.get("label") or item.get("detail")]


@router.put("/candidate/{candidate_id}/job-search-status")
async def update_job_search_status(
    candidate_id: str,
    body: JobSearchStatusRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        await db.execute(
            text(
                """
                INSERT INTO candidate_preferences
                    (id, candidate_id, job_search_status, open_to_opportunities,
                     created_at, updated_at)
                VALUES
                    (:id, :cid, :status, TRUE, now(), now())
                ON CONFLICT (candidate_id) DO UPDATE SET
                    job_search_status = EXCLUDED.job_search_status,
                    updated_at = now()
                """
            ),
            {"id": str(uuid.uuid4()), "cid": candidate_id, "status": body.status},
        )
        await db.commit()
    await profile_cache.invalidate(candidate_id)
    return {
        "success": True,
        "candidate_id": candidate_id,
        "job_search_status": body.status,
    }


@router.get("/candidate/{candidate_id}/jobs/{rec_id}/resume/download")
async def download_application_resume(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    """Persist and download the edited PDF for the selected application."""
    _authorize_candidate(candidate_id, authorization)
    destination, filename, edited_mime = await _persist_application_resume(
        candidate_id, rec_id
    )
    return FileResponse(
        str(destination),
        media_type=edited_mime,
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _persist_application_resume(
    candidate_id: str, rec_id: str
) -> tuple[Path, str, str]:
    """Copy this job's latest resume into the candidate's application resumes.

    Called on download and after every Fix My Resume save, so the job-based
    resume is always listed (and current) in the profile's Resumes section.
    """
    candidate = await _get_candidate_row(candidate_id)
    # Ownership and job/company lookup are server-authoritative; never trust a
    # company name supplied by the browser for a persisted document.
    job = await _get_job_match_improvement_row(candidate_id, rec_id)
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    scoped_state = await get_recommendation_resume_state(candidate_id, rec_id)
    source_path = _scoped_resume_path(candidate_id, rec_id, scoped_state)
    if not source_path:
        original_key = raw_data.get("original_resume_storage_key") or candidate.get(
            "resume_file_path"
        )
        source_path = (
            _resolve_candidate_document_path(candidate_id, "resume", original_key)
            if original_key
            else None
        )
    if not source_path:
        raise HTTPException(
            status_code=404,
            detail="No original or saved resume exists for this recommendation.",
        )
    # The ownership-checked JOIN returns job_descriptions.company_name.  Do
    # not read a presentation alias: it was the route by which valid jobs were
    # previously persisted as generic ``company_<candidate>.pdf`` artifacts.
    company_name = str(job.get("company_name") or "").strip() or "Company"
    edited_mime = (
        scoped_state.get("edited_resume_mime_type")
        if scoped_state
        else raw_data.get("original_resume_mime_type") or "application/pdf"
    )
    edited_suffix = (
        ".docx"
        if edited_mime
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else ".pdf"
    )
    filename = _application_resume_filename(
        company_name, str(candidate.get("name") or "Candidate")
    )
    filename = f"{Path(filename).stem}{edited_suffix}"
    storage_filename = f"current_resume{edited_suffix}"
    internal_key = (scoped_state or {}).get("edited_resume_storage_key")
    if internal_key:
        storage_filename = Path(str(internal_key)).name
    company_identity = _application_resume_company_identity(job)
    storage_key = _application_resume_storage_key(company_identity, storage_filename)
    destination = _application_resume_path(
        candidate_id, company_identity, storage_filename
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Persist the exact generated artifact before returning its download.  A
    # same-volume replace prevents View from ever observing a partial PDF.
    generated_pdf = source_path.read_bytes()
    temporary_destination = destination.with_name(
        f".{destination.name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary_destination.write_bytes(generated_pdf)
        os.replace(temporary_destination, destination)
    finally:
        if temporary_destination.exists():
            temporary_destination.unlink()
    logger.info(
        "[application-resume-save] candidate_id=%s recommendation_id=%s "
        "company_name=%r "
        "generated_pdf_written_to=%s canonical_relative_path=%r persistent_root=%s "
        "final_absolute_path=%s exists_after_write=%s bytes=%s",
        candidate_id,
        rec_id,
        company_name,
        destination,
        storage_key,
        (_candidate_storage_dir(candidate_id) / "application_resumes").resolve(),
        destination,
        destination.exists(),
        destination.stat().st_size if destination.exists() else None,
    )
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            INSERT INTO candidate_application_resumes\n       "
                "         (candidate_id, recommendation_id, job_id, company_nam"
                "e, company_identity, file_name, file_path)\n            VALUES (:cid, :rid, :jid,"
                " :company, :company_identity, :filename, :path)\n            ON CONFLICT (candidate_id, company_identity) DO UPDATE SET\n                recommendation_id=EXCLUDED.recommendation_id, job_id=EXCLUDED.job_id, company"
                "_name=EXCLUDED.company_name, file_name=EXCLUDED.file_name,\n   "
                "             file_path=EXCLUDED.file_path, updated_at=now()\n  "
                "      "
            ),
            {
                "cid": candidate_id,
                "rid": rec_id,
                "jid": str(job.get("job_id") or "") or None,
                "company": company_name,
                "company_identity": company_identity,
                "filename": filename,
                "path": storage_key,
            },
        )
        await db.commit()
    return destination, filename, edited_mime


@router.get("/candidate/{candidate_id}/jobs/{rec_id}/resume/preview")
async def preview_application_resume(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    """Return the immutable/latest uploaded resume as an authenticated preview."""
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    await _get_job_match_improvement_row(candidate_id, rec_id)
    scoped_state = await get_recommendation_resume_state(candidate_id, rec_id)
    scoped_path = _scoped_resume_path(candidate_id, rec_id, scoped_state)
    # A stale scoped row must not hide the immutable original upload. If the
    # edited artifact was removed or the storage volume changed, recover from
    # the original resume below and let the next save recreate the scoped copy.
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    mime = str(
        (scoped_state or {}).get("edited_resume_mime_type")
        or raw_data.get("original_resume_mime_type")
        or ""
    ).lower()
    original_key = raw_data.get("original_resume_storage_key") or candidate.get(
        "resume_file_path"
    )
    source = scoped_path or _resolve_candidate_document_path(
        candidate_id, "resume", original_key
    )
    if not source or not source.is_file():
        async with SessionLocal() as db:
            stored = await db.execute(
                text("""
                    SELECT source_path
                    FROM internal_candidate_resumes
                    WHERE candidate_id = :cid
                    ORDER BY created_at DESC
                    LIMIT 1
                """),
                {"cid": candidate_id},
            )
            row = stored.mappings().first()
        if row:
            source = _resolve_candidate_document_path(
                candidate_id, "resume", row.get("source_path")
            )
    if not source or not source.is_file():
        raise HTTPException(
            status_code=404, detail="The uploaded resume artifact was not found."
        )
    actual_suffix = source.suffix.casefold()
    if actual_suffix == ".pdf":
        return FileResponse(
            str(source),
            media_type="application/pdf",
            headers={"Cache-Control": "private, max-age=300"},
        )
    if actual_suffix != ".docx":
        raise HTTPException(
            status_code=415,
            detail="Preview is not available for this uploaded resume format.",
        )
    fingerprint = str(
        (scoped_state or {}).get("edited_resume_fingerprint")
        or raw_data.get("original_resume_fingerprint")
        or ""
    )
    if not fingerprint:
        fingerprint = __import__("hashlib").sha256(source.read_bytes()).hexdigest()
    preview_dir = (
        _candidate_storage_dir(candidate_id) / "resume" / "previews"
    ).resolve()
    preview_path = preview_dir / f"{fingerprint}.pdf"
    if not preview_path.is_file():
        try:
            await asyncio.to_thread(render_docx_to_pdf, source, preview_path)
        except DocxRenderError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    return FileResponse(
        str(preview_path),
        media_type="application/pdf",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/candidate/{candidate_id}/jobs/{rec_id}/resume/layout")
async def get_application_resume_layout(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    """Return the uploaded PDF's editable text/style layout for Fix My Resume."""
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    await _get_job_match_improvement_row(candidate_id, rec_id)
    scoped = await get_recommendation_resume_state(candidate_id, rec_id)
    raw = _parse_raw_data(candidate.get("raw_data"))
    source = _scoped_resume_path(candidate_id, rec_id, scoped)
    if not source:
        key = raw.get("original_resume_storage_key") or candidate.get(
            "resume_file_path"
        )
        source = (
            _resolve_candidate_document_path(candidate_id, "resume", key)
            if key
            else None
        )
    if not source or source.suffix.casefold() != ".pdf" or not source.is_file():
        raise HTTPException(
            status_code=415,
            detail="Editable layout extraction is currently available for PDF resumes.",
        )
    try:
        return extract_pdf(source.read_bytes())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="The uploaded PDF could not be extracted into editable text.",
        ) from exc


@router.get("/candidate/{candidate_id}/opportunities")
async def get_opportunities(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """
    Return recruiter-interested job opportunities for the given candidate.
    Scoped strictly by candidate_id — never returns another candidate's data.
    """
    candidate = await _get_candidate_row(candidate_id)
    if not _roles_are_open(candidate):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 70% to view opport"
                "unities.",
            },
        )
    async with SessionLocal() as db:
        rows = await db.execute(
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
        results = rows.mappings().fetchall()

    # A LinkedIn Apply job is a candidate-specific inclusion, not a
    # recommendation.  Fetch it directly from the canonical job table so it
    # remains visible even when the matcher never produced a recommendation.
    # Fundamental public-job visibility still applies; recommendation ranking
    # and result limits do not.
    apply_context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
    apply_job_id = (
        apply_context.get("job_id")
        if isinstance(apply_context, dict) and apply_context.get("source") in {"linkedin", "recruiter_link"}
        else None
    )
    if (apply_job_id and not apply_context.get("dismissed")
            and not any(str(row.get("job_id")) == str(apply_job_id) for row in results)):
        async with SessionLocal() as db:
            selected_result = await db.execute(text(f"""
                SELECT
                    jd.id AS job_id, jd.title, jd.company_name, jd.location,
                    jd.salary_range, jd.employment_type, jd.remote_policy,
                    jd.experience_level, jd.experience_required, jd.created_at,
                    jd.skills_required, jd.description, jd.requirements, jd.skills,
                    jd.company_logo_url, jd.job_url, jd.opportunity_type
                FROM job_descriptions jd
                WHERE jd.id = CAST(:job_id AS uuid)
                  AND {candidate_visible_where('jd')}
                LIMIT 1
            """), {"job_id": apply_job_id})
            selected_job = selected_result.mappings().first()
        if selected_job:
            selected = dict(selected_job)
            # Use the canonical serializer shape with deliberately null
            # recommendation-only fields. No artificial recommendation row or
            # invented score/rank is created.
            selected.update({
                # Explicit application context is not a recruiter-interest
                # request, so use the canonical job UUID as the stable
                # opportunity identifier required by the response contract.
                "id": selected["job_id"],
                "rec_id": selected["job_id"], "match_score": None,
                "recommendation_rank": None, "match_reason": None,
                "tracked_at": (True if apply_context.get("tracked") else None),
                "applied_at": None, "viewed_at": None,
                "application_status": None, "application_agency_id": None,
                "application_job_role": None,
                "request_status": None,
                "recruiter_message": None,
            })
            # The LinkedIn choice is explicit candidate intent. It bypasses
            # matching eligibility, while candidate_visible_where above still
            # enforces active/public job visibility. Keep it first and retain
            # the existing recommendation order beneath it.
            results = [selected, *results]
    # Defense in depth: recommendations are revalidated against the current
    # candidate location so stale rows cannot bypass the country boundary.
    results = [r for r in results if country_eligible(candidate, dict(r))]
    return [
        {
            "id": str(r["id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "request_status": r["request_status"],
            "recruiter_message": r["recruiter_message"],
            "candidate_response": r["candidate_response"],
            "candidate_response_at": r["candidate_response_at"].isoformat()
            if r["candidate_response_at"]
            else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "job": {
                "title": r["title"],
                "company": r["company_name"],
                "location": r["location"],
                "description": r["description"],
                "requirements": r["requirements"],
                "skills": r["skills"],
            },
        }
        for r in results
    ]


class OpportunityResponseIn(BaseModel):
    response: Literal["interested", "not_interested"]


class JobDismissRequest(BaseModel):
    reason: str | None = None


class ApplicationFeedbackRequest(BaseModel):
    reason_code: Literal[
        "apply_later",
        "application_process",
        "salary",
        "location",
        "work_mode",
        "role_mismatch",
        "skills_mismatch",
        "company",
        "industry",
        "other",
    ]
    note: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def require_other_detail(self) -> "ApplicationFeedbackRequest":
        if self.reason_code == "other" and not self.note.strip():
            raise ValueError("Tell Eve what stopped you from applying.")
        return self


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/application-feedback")
async def save_application_feedback(
    candidate_id: str,
    rec_id: str,
    body: ApplicationFeedbackRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        async with db.begin():
            recommendation = await db.execute(
                text(
                    "SELECT id FROM candidate_job_recommendations "
                    "WHERE id = :rid AND candidate_id = :cid LIMIT 1"
                ),
                {"rid": rec_id, "cid": candidate_id},
            )
            if not recommendation.first():
                raise HTTPException(status_code=404, detail="Recommendation not found.")
            await db.execute(
                text(
                    "INSERT INTO candidate_application_feedback "
                    "(candidate_id, recommendation_id, reason_code, note) "
                    "VALUES (:cid, :rid, :reason, :note) "
                    "ON CONFLICT (candidate_id, recommendation_id) DO UPDATE "
                    "SET reason_code = EXCLUDED.reason_code, note = EXCLUDED.note, "
                    "updated_at = now()"
                ),
                {
                    "cid": candidate_id,
                    "rid": rec_id,
                    "reason": body.reason_code,
                    "note": " ".join(body.note.split()),
                },
            )
            await db.execute(
                text(
                    "UPDATE candidates SET matching_profile_revision = "
                    "COALESCE(matching_profile_revision, 0) + 1 "
                    "WHERE id = :cid"
                ),
                {"cid": candidate_id},
            )
    if _trigger_matching is not None and body.reason_code not in {
        "apply_later",
        "application_process",
        "other",
    }:
        asyncio.create_task(_trigger_matching(candidate_id))
    return {"status": "saved", "reason_code": body.reason_code}


@router.post("/candidate/{candidate_id}/opportunities/{rec_id}/respond")
async def respond_to_opportunity(
    candidate_id: str,
    rec_id: str,
    body: OpportunityResponseIn,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """
    Store the candidate's interest/rejection for a specific opportunity.
    Enforces candidate_id ownership — a candidate cannot respond on behalf of another.
    Prevents duplicate responses.
    On first response, durably enqueues an eve_outbound_events row and triggers delivery to Adam.
    """
    await _get_candidate_row(candidate_id)

    async with SessionLocal() as db:
        row = await db.execute(
            text("""
                SELECT id, candidate_response, adam_event_id, job_id, agency_id
                FROM recruiter_interest_requests
                WHERE id = :rid AND candidate_id = :cid
                LIMIT 1
            """),
            {"rid": rec_id, "cid": candidate_id},
        )
        rec = row.mappings().fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Opportunity not found.")
        if rec["candidate_response"] is not None:
            return {
                "status": "already_responded",
                "candidate_response": rec["candidate_response"],
            }

        # Update candidate response state (existing logic — unchanged)
        await db.execute(
            text("""
                UPDATE recruiter_interest_requests
                SET candidate_response = :resp,
                    candidate_response_at = now(),
                    updated_at = now()
                WHERE id = :rid AND candidate_id = :cid
            """),
            {"resp": body.response, "rid": rec_id, "cid": candidate_id},
        )
        if body.response == "interested":
            if rec["job_id"]:
                await db.execute(
                    text(
                        "\n                        UPDATE candidate_job_recommendati"
                        "ons\n                        SET tracked_at = now()\n       "
                        "                 WHERE candidate_id = :cid AND job_id = :j"
                        "id AND tracked_at IS NULL\n                    "
                    ),
                    {"cid": candidate_id, "jid": str(rec["job_id"])},
                )

        # Enqueue outbound event to Adam — only if adam_event_id is present
        eve_event_id: str | None = None
        if rec["adam_event_id"] and rec["job_id"] and rec["agency_id"]:
            eve_event_id = str(uuid.uuid4())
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
                    "eid": eve_event_id,
                    "aeid": str(rec["adam_event_id"]),
                    "cid": candidate_id,
                    "jid": str(rec["job_id"]),
                    "aid": str(rec["agency_id"]),
                    "resp": body.response,
                },
            )

        await db.commit()

    # Trigger immediate delivery attempt (fire-and-forget; retry worker handles failures)
    if eve_event_id:
        asyncio.ensure_future(_attempt_delivery(eve_event_id))

    return {"status": "ok", "candidate_response": body.response}


def _serialize_open_job(r: Any) -> dict[str, Any]:
    """One New jobs card the candidate may open in full."""
    return {
        "id": str(r["rec_id"]),
        "job_id": str(r["job_id"]) if r["job_id"] else None,
        "title": r["title"] or "",
        "company": r["company_name"] or "",
        "location": r["location"] or "",
        "salary": r["salary_range"] or "",
        "salary_range": r["salary_range"] or "",
        "employment_type": r["employment_type"] or None,
        "remote_policy": r["remote_policy"] or None,
        "experience_level": r["experience_level"]
        or r["experience_required"]
        or None,
        "posted_at": r["created_at"].isoformat()
        if r["created_at"] is not None and hasattr(r["created_at"], "isoformat")
        else r["created_at"],
        "created_at": r["created_at"].isoformat()
        if r["created_at"] is not None and hasattr(r["created_at"], "isoformat")
        else r["created_at"],
        "skills_required": r["skills_required"] or r["skills"] or [],
        "description": r["description"] or "",
        "requirements": r["requirements"] or "",
        "skills": r["skills"] or [],
        "logo": r["company_logo_url"] or None,
        "match_score": float(public_match_score(r["match_score"], r.get("match_reason")))
        if public_match_score(r["match_score"], r.get("match_reason")) is not None
        else None,
        "recommendation_rank": r["recommendation_rank"],
        "match_reason": r["match_reason"],
        "tracked": r["tracked_at"] is not None,
        "applied": r["applied_at"] is not None,
        "viewed": r["viewed_at"] is not None,
        "application_status": r["application_status"],
        "job_url": r["job_url"] or None,
        "opportunity_type": _normalize_opportunity_type(r["opportunity_type"])
        or "jobs",
        "locked": False,
    }


async def _linked_job_recommendation(
    candidate_id: str, job_id: str
) -> dict[str, Any] | None:
    """The New jobs row for the job their link pointed to, created when missing.

    None once they have applied to, tracked or dismissed it, or it has closed.
    """
    async with SessionLocal() as db:
        visible = await db.execute(
            text(f"""
                SELECT jd.id FROM job_descriptions jd
                WHERE jd.id = CAST(:job_id AS uuid)
                  AND {candidate_visible_where("jd")}
                LIMIT 1
            """),
            {"job_id": job_id},
        )
        if visible.first() is None:
            return None
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"recruiter-link:{candidate_id}:{job_id}"},
        )
        existing = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations "
                "WHERE candidate_id = :cid AND job_id = CAST(:job_id AS uuid) LIMIT 1"
            ),
            {"cid": candidate_id, "job_id": job_id},
        )
        if existing.first() is None:
            await db.execute(
                text("""
                    INSERT INTO candidate_job_recommendations
                        (id, candidate_id, job_id, match_score, recommendation_rank,
                         match_reason, created_at, generated_at)
                    VALUES (:rid, :cid, CAST(:job_id AS uuid), 0, 1,
                            CAST(:reason AS jsonb), now(), now())
                """),
                {
                    "rid": str(uuid.uuid4()),
                    "cid": candidate_id,
                    "job_id": job_id,
                    "reason": json.dumps({"type": "explicit_application_context"}),
                },
            )
            await db.commit()
        rows = await db.execute(
            text("""
                SELECT cjr.id AS rec_id, cjr.job_id, cjr.match_score,
                       cjr.recommendation_rank, cjr.match_reason, cjr.tracked_at,
                       cjr.applied_at, cjr.viewed_at,
                       cjr.status AS application_status,
                       jd.title, jd.company_name, jd.location, jd.salary_range,
                       jd.employment_type, jd.remote_policy, jd.experience_level,
                       jd.experience_required, jd.created_at, jd.skills_required,
                       jd.description, jd.requirements, jd.skills,
                       jd.company_logo_url, jd.job_url, jd.opportunity_type
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid AND cjr.job_id = CAST(:job_id AS uuid)
                  AND cjr.hidden_at IS NULL AND cjr.tracked_at IS NULL
                  AND cjr.applied_at IS NULL
                LIMIT 1
            """),
            {"cid": candidate_id, "job_id": job_id},
        )
        row = rows.mappings().first()
    return dict(row) if row else None


class JobLinkRequest(BaseModel):
    job_id: uuid.UUID
    source: Literal["linkedin", "recruiter_link"] = "recruiter_link"


class JobLinkChoiceRequest(BaseModel):
    job_id: uuid.UUID
    choice: Literal["yes", "cancel"]


@router.get("/candidate/{candidate_id}/job-link")
async def get_job_link(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    """Whether they came through a job link and still have to be asked about others."""
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    return await job_link.state(SessionLocal, candidate_id, candidate)


@router.post("/candidate/{candidate_id}/job-link")
async def open_job_link(
    candidate_id: str,
    body: JobLinkRequest,
    authorization: str | None = Header(default=None),
):
    """Store the job link a signed-in candidate opened, as signing in would."""
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    from app.auth import router as auth_router

    context = await auth_router._application_context(body.source, str(body.job_id))
    await auth_router._persist_application_context(candidate_id, context)
    return {"job_id": str(body.job_id)}


@router.post("/candidate/{candidate_id}/job-link/choice")
async def save_job_link_choice(
    candidate_id: str,
    body: JobLinkChoiceRequest,
    authorization: str | None = Header(default=None),
):
    """Store their answer to "Would you like other jobs?", once per linked job."""
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    job_id = str(body.job_id)
    if job_link.linked_job_id(candidate) != job_id:
        raise HTTPException(status_code=404, detail="Job link not found.")
    await job_link.save_choice(SessionLocal, candidate_id, job_id, body.choice)
    await profile_cache.invalidate(candidate_id)
    return {"job_id": job_id, "choice": body.choice}


@router.get("/candidate/{candidate_id}/jobs")
async def get_candidate_jobs(
    candidate_id: str,
    request_more: bool = False,
    type: str | None = None,
    response: Response = None,
    authorization: str | None = Header(default=None),
):
    request_correlation_id = new_request_correlation_id()
    get_diagnostics: dict[str, Any] = {
        "stored_recommendations_count": None,
        "sql_excluded_count": None,
        "loaded_visible_recommendations_count": None,
        "revalidation_passed_count": None,
        "revalidation_rejected_count": None,
        "revalidation_rejection_reasons": {},
        "final_returned_recommendations_count": None,
        "response_recommendation_count": None,
        "get_success": None,
    }
    _authorize_candidate(candidate_id, authorization)
    """Return semantic job recommendations for this candidate, joined with job_descriptions."""
    candidate = await _get_candidate_row(candidate_id)
    # Profile-cache payloads intentionally do not include candidate_preferences.
    # Load the authoritative row once for this request so stored-recommendation
    # revalidation cannot fall back to stale raw_data preference values.
    if not isinstance(candidate.get("_prefs_row"), dict):
        async with SessionLocal() as db:
            prefs_result = await db.execute(
                text(
                    "SELECT * FROM candidate_preferences "
                    "WHERE candidate_id = :cid LIMIT 1"
                ),
                {"cid": candidate_id},
            )
            prefs = prefs_result.mappings().fetchone()
        candidate["_prefs_row"] = dict(prefs) if prefs else None
    from profile_strength_service import get_canonical_preferences

    # The stored candidate preference is authoritative; clients cannot switch
    # recommendation categories through the query parameter.
    opportunity_type = (
        _normalize_opportunity_type(
            candidate.get("opportunity_type")
            or get_canonical_preferences(candidate, candidate.get("_prefs_row")).get(
                "opportunity_type"
            )
        )
        or "jobs"
    )
    profile_strength = await _effective_profile_strength_percent(
        candidate_id, candidate
    )
    roles_open = _roles_are_open(candidate)
    if roles_open:
        from app.jobs.unlock import candidate_unlocked, remember_unlock

        if not candidate_unlocked(candidate):
            await remember_unlock(SessionLocal, candidate_id)
    if not roles_open and job_link.linked_job_id(candidate):
        # The job a candidate came for is shown whatever their profile
        # strength; every other job stays behind the gate below.
        linked = (
            None
            if job_link.linked_job_dismissed(candidate)
            else await _linked_job_recommendation(
                candidate_id, job_link.linked_job_id(candidate)
            )
        )
        linked_jobs = [_serialize_open_job(linked)] if linked else []
        if response is not None:
            response.headers["X-Total-Matching-Jobs"] = str(len(linked_jobs))
            response.headers["X-Recommendation-Freshness"] = "fresh"
        get_diagnostics["get_success"] = True
        get_diagnostics["final_returned_recommendations_count"] = len(linked_jobs)
        get_diagnostics["response_recommendation_count"] = len(linked_jobs)
        _emit_get_diagnostics(candidate_id, request_correlation_id, get_diagnostics)
        return linked_jobs
    if not roles_open:
        get_diagnostics["get_success"] = False
        get_diagnostics["error_category"] = "profile_strength_required"
        _emit_get_diagnostics(candidate_id, request_correlation_id, get_diagnostics)
        logger.warning(
            "[jobs-zero-diagnostics] candidate=%s blocked=profile_strength_below_70 "
            "profile_strength=%s opportunity_type=%s",
            candidate_id,
            profile_strength,
            opportunity_type,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 70% to view jobs.",
            },
        )

    # Explicit application context is allowed to proceed even when there is no
    # committed recommendation batch. The selected job still goes through the
    # existing public-visibility and opportunity-type checks below.
    apply_context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
    apply_job_id = None
    if isinstance(apply_context, dict) and apply_context.get("source") in {"linkedin", "recruiter_link"}:
        candidate_job_id = apply_context.get("job_id")
        if isinstance(candidate_job_id, str) and candidate_job_id.strip():
            apply_job_id = candidate_job_id.strip()
    has_explicit_application_context = apply_job_id is not None

    from candidate_job_matching_service import (
        stored_recommendation_experience_eligibility,
    )

    # Recommendation rows remain displayable while a newer profile revision is
    # awaiting refresh. Each stored row is still revalidated below against the
    # latest candidate profile and current job metadata before it is returned.
    current_revision = int(candidate.get("matching_profile_revision") or 0)
    refreshed_revision = candidate.get("last_full_recommendation_revision")

    async with SessionLocal() as db:
        batch_state = await get_current_recommendation_batch_state(
            db, candidate_id, current_revision
        )
    get_diagnostics["batch_state"] = batch_state["state"]
    get_diagnostics["batch_id"] = batch_state["batch_id"]
    # A newer profile revision (every chat turn bumps it) must not blank the
    # list while its refresh is pending: keep serving the latest committed
    # batch.  Its rows are still revalidated below against the current
    # profile and job metadata, and the header tells the client it is stale.
    serving_previous_batch = (
        batch_state["state"] != "fresh" and batch_state["batch_id"] is not None
    )
    get_diagnostics["serving_previous_batch"] = serving_previous_batch
    # A failed refresh is never retried by the worker on its own; without
    # this a candidate with no committed batch stays at zero jobs until the
    # profile changes.  The force path is rate-limited per candidate.
    if batch_state["state"] == "refresh_failed":
        try:
            retried = bool(
                await _force_recommendation_refresh(candidate_id, current_revision)
            )
        except Exception as exc:
            logger.warning(
                "[jobs-zero-diagnostics] candidate=%s failed_refresh_retry_error=%s",
                candidate_id,
                type(exc).__name__,
            )
            retried = False
        get_diagnostics["failed_refresh_retried"] = retried
        if retried:
            batch_state = {**batch_state, "state": "stale_refresh_pending"}
    if serving_previous_batch and response is not None:
        response.headers["X-Recommendation-Freshness"] = batch_state["state"]
    if (
        batch_state["state"] != "fresh"
        and not serving_previous_batch
        and not has_explicit_application_context
    ):
        get_diagnostics["get_success"] = True
        get_diagnostics["stale_recommendation_rows"] = batch_state["legacy_row_count"]
        if response is not None:
            response.headers["X-Recommendation-Freshness"] = batch_state["state"]
        _emit_get_diagnostics(candidate_id, request_correlation_id, get_diagnostics)
        return []
    current_batch_id = batch_state["batch_id"]
    # Capture once so selection, claiming, and response use one product date.
    access_date = _product_current_date()

    # New jobs are ingested independently of candidate reads.  Once per product
    # day, queue a re-match against the current Qdrant/Postgres corpus while
    # continuing to serve the last committed batch until the refresh succeeds.
    generated_at = batch_state.get("generated_at")
    generated_date = _recommendation_batch_product_date(generated_at)
    if (
        current_batch_id is not None
        and generated_date is not None
        and generated_date != access_date
    ):
        try:
            refresh_enqueued = bool(
                await _force_recommendation_refresh(candidate_id, current_revision)
            )
            if refresh_enqueued and response is not None:
                response.headers["X-Recommendation-Freshness"] = "stale_refresh_pending"
        except Exception as exc:
            logger.warning(
                "[jobs-zero-diagnostics] daily_refresh_enqueue_failed candidate=%s error=%s",
                candidate_id,
                type(exc).__name__,
            )

    async def eligible_recommendation_ids(db):
        total_rows_result = await db.execute(
            text("""
                SELECT COUNT(*)
                FROM candidate_job_recommendations
                WHERE candidate_id = :cid
            """),
            {"cid": candidate_id},
        )
        total_candidate_rows = int(total_rows_result.scalar() or 0)
        rows = await db.execute(
            text("""
                SELECT canonical.id, jd.title, jd.description, jd.requirements,
                   jd.skills, jd.skills_required, jd.experience_required,
                   jd.experience_level, jd.responsibilities,
                   jd.location, jd.city, jd.state, jd.country,
                   jd.employment_type, jd.remote, jd.remote_policy,
                   jd.structured_data, jd.industry, jd.salary_range
            FROM (
                SELECT cjr.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY cjr.job_id
                           ORDER BY
                               CASE WHEN EXISTS (
                                   SELECT 1 FROM candidate_daily_job_access access
                                   WHERE access.candidate_id = cjr.candidate_id
                                     AND access.recommendation_id = cjr.id
                                     AND access.access_date = :access_date
                               ) THEN 0 ELSE 1 END,
                               CASE WHEN cjr.batch_id = CAST(:batch_id AS uuid)
                                    THEN 0 ELSE 1 END,
                               cjr.recommendation_rank ASC NULLS LAST,
                               cjr.generated_at DESC NULLS LAST,
                               cjr.id DESC
                       ) AS canonical_rank
                FROM candidate_job_recommendations cjr
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
            ) canonical
            JOIN job_descriptions jd ON jd.id = canonical.job_id
            WHERE canonical.canonical_rank = 1
              AND canonical.tracked_at IS NULL
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
        """),
            {
                "cid": candidate_id,
                "batch_id": current_batch_id,
                "access_date": access_date,
                "opportunity_type": opportunity_type,
            },
        )
        stored_rows = rows.mappings().fetchall()
        get_diagnostics["sql_excluded_count"] = max(
            total_candidate_rows - len(stored_rows), 0
        )
        get_diagnostics["loaded_visible_recommendations_count"] = len(stored_rows)
        revalidation_counts: dict[str, int] = {}
        eligible = []
        # ``fetchall`` is supported by SQLAlchemy's MappingResult and keeps
        # this boundary compatible with lightweight async-session test doubles.
        selected_job_fields = (
            "id",
            "title",
            "description",
            "requirements",
            "skills",
            "skills_required",
            "experience_required",
            "experience_level",
            "responsibilities",
            "location",
            "city",
            "state",
            "country",
            "employment_type",
            "remote",
            "remote_policy",
            "structured_data",
            "industry",
            "salary_range",
        )
        for row in stored_rows:
            job = (
                dict(row)
                if hasattr(row, "keys")
                else dict(zip(selected_job_fields, row))
            )
            experience = stored_recommendation_experience_eligibility(candidate, job)
            country_ok = country_eligible(candidate, job)
            if experience["eligible"] and country_ok:
                eligible.append(str(job["id"]))
            else:
                reason = (
                    "experience_outside_required_range"
                    if not experience["eligible"]
                    else "country_ineligible"
                )
                revalidation_counts[reason] = revalidation_counts.get(reason, 0) + 1

        logger.info(
            "[jobs-recommendation-diagnostics] opportunity_type=%s "
            "stored_recommendations_found=%d initial_sql_excluded=%d",
            opportunity_type,
            len(stored_rows),
            max(total_candidate_rows - len(stored_rows), 0),
        )
        logger.info(
            "[jobs-recommendation-diagnostics] recommendations_evaluated=%d "
            "revalidation_passed=%d revalidation_rejected=%d",
            len(stored_rows),
            len(eligible),
            sum(revalidation_counts.values()),
        )
        get_diagnostics["revalidation_passed_count"] = len(eligible)
        get_diagnostics["revalidation_rejected_count"] = sum(
            revalidation_counts.values()
        )
        get_diagnostics["revalidation_rejection_reasons"] = dict(revalidation_counts)
        for reason, count in sorted(revalidation_counts.items()):
            category = (
                "experience_eligibility"
                if reason == "experience_outside_required_range"
                else "country_eligibility"
                if reason == "country_ineligible"
                else "other"
            )
            logger.info(
                "[jobs-recommendation-diagnostics] rejection_category=%s "
                "rejection_reason=%s count=%d",
                category,
                reason,
                count,
            )
        return eligible

    async with SessionLocal() as db:
        eligible_ids = await eligible_recommendation_ids(db)

    # LinkedIn Apply uses the normal recommendation row and serializer.  A
    # candidate-specific context may nominate a job that is outside the
    # current ranked batch, so include that row after the same visibility and
    # eligibility checks.  This does not create jobs or expose the context to
    # any other candidate.
    if apply_job_id:
        async with SessionLocal() as db:
            target_result = await db.execute(text(f"""
                SELECT jd.* FROM job_descriptions jd
                WHERE jd.id = CAST(:job_id AS uuid)
                  AND {candidate_visible_where('jd')}
                LIMIT 1
            """), {"job_id": apply_job_id})
            target_job = target_result.mappings().first()
        # An explicitly selected LinkedIn/recruiter job is application context,
        # not an AI recommendation. Public visibility still applies, but normal
        # experience/country recommendation gates must not hide the selected job.
        if target_job:
            async with SessionLocal() as db:
                await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"recruiter-link:{candidate_id}:{apply_job_id}"})
                existing_selected = await db.execute(text("""
                    SELECT id FROM candidate_job_recommendations
                    WHERE candidate_id = :cid AND job_id = CAST(:job_id AS uuid)
                    LIMIT 1
                """), {"cid": candidate_id, "job_id": apply_job_id})
                if not existing_selected.mappings().first():
                    await db.execute(text("""
                        INSERT INTO candidate_job_recommendations
                            (id, candidate_id, job_id, match_score, recommendation_rank,
                             match_reason, created_at, generated_at)
                        VALUES (:rid, :cid, CAST(:job_id AS uuid), 0, 1,
                                CAST(:reason AS jsonb), now(), now())
                    """), {
                        "rid": str(uuid.uuid4()), "cid": candidate_id,
                        "job_id": apply_job_id,
                        "reason": json.dumps({"type": "explicit_application_context"}),
                    })
                    await db.commit()
                selected = await db.execute(text(f"""
                    SELECT cjr.id AS recommendation_id, jd.*
                    FROM candidate_job_recommendations cjr
                    JOIN job_descriptions jd ON jd.id = cjr.job_id
                    WHERE cjr.candidate_id = :cid AND cjr.job_id = CAST(:job_id AS uuid)
                      AND cjr.hidden_at IS NULL AND cjr.tracked_at IS NULL
                      AND cjr.applied_at IS NULL
                      AND {candidate_visible_where('jd')}
                    LIMIT 1
                """), {"cid": candidate_id, "job_id": apply_job_id})
                selected_row = selected.mappings().first()
        else:
            selected_row = None
        if selected_row:
            selected_rec_id = str(selected_row["recommendation_id"])
            if selected_rec_id not in eligible_ids:
                eligible_ids.append(selected_rec_id)
    eligible_clause = "cjr.id = ANY(CAST(:eligible_ids AS uuid[]))"
    eligible_params = {"eligible_ids": eligible_ids}

    async with SessionLocal() as db:
        stored_count_row = await db.execute(
            text("""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
            """),
            {
                "cid": candidate_id,
                "batch_id": current_batch_id,
                "opportunity_type": opportunity_type,
            },
        )
        stored_recommendation_count = stored_count_row.scalar() or 0
    get_diagnostics["stored_recommendations_count"] = int(stored_recommendation_count)

    # A free candidate only needs a new match run after exhausting every visible
    # recommendation.  Historical daily-access rows deliberately make a
    # recommendation ineligible for another free allocation, even on a later
    # calendar date.
    async with SessionLocal() as db:
        available_row = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND cjr.tracked_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                  AND NOT EXISTS (
                    SELECT 1
                    FROM candidate_daily_job_access access
                    WHERE access.candidate_id = cjr.candidate_id
                      AND access.recommendation_id = cjr.id
                  )
            """),
            {
                "cid": candidate_id,
                "batch_id": current_batch_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        unaccessed_visible_count = available_row.scalar() or 0

    # A fresh batch can still have a forced re-match queued or running; keep
    # the client polling until that new batch is committed.
    if (
        response is not None
        and batch_state["state"] == "fresh"
        and batch_state.get("retry_status") in {"pending", "running"}
    ):
        response.headers["X-Recommendation-Freshness"] = (
            "stale_refresh_in_progress"
            if batch_state.get("retry_status") == "running"
            else "stale_refresh_pending"
        )

    # Refreshes are always background work. The committed batch above remains
    # the response while the retry worker acquires its lease and rematches.
    refresh_enqueued = False
    if not _has_active_subscription(candidate) and (
        stored_recommendation_count == 0
        or (unaccessed_visible_count == 0 and bool(eligible_ids))
    ):
        try:
            refresh_enqueued = bool(
                await _force_recommendation_refresh(candidate_id, current_revision)
            )
            if refresh_enqueued and response is not None:
                # Tell the client to poll until the background batch lands.
                response.headers["X-Recommendation-Freshness"] = "stale_refresh_pending"
            logger.info(
                "[jobs-zero-diagnostics] candidate=%s background_refresh_enqueued=%s",
                candidate_id,
                refresh_enqueued,
            )
        except Exception as e:
            logger.warning(
                "[jobs-zero-diagnostics] candidate=%s on_demand_refresh_failed "
                "error_type=%s error=%s",
                candidate_id,
                type(e).__name__,
                e,
            )
            refresh_enqueued = False

    # The free-plan allowance controls which recommendations may be opened,
    # not how many matches the candidate can see are available.
    async with SessionLocal() as db:
        total_row = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND cjr.tracked_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
            """),
            {
                "cid": candidate_id,
                "batch_id": current_batch_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        total_matching_jobs = total_row.scalar() or 0

    limited = await _claim_daily_job_access(
        candidate_id,
        candidate,
        request_more,
        access_date,
        eligible_ids=eligible_ids,
        opportunity_type=opportunity_type,
    )

    async with SessionLocal() as db:
        rows = await db.execute(
            text(f"""
                SELECT
                    cjr.id AS rec_id,
                    cjr.job_id,
                    cjr.match_score,
                    cjr.recommendation_rank,
                    cjr.match_reason,
                    cjr.tracked_at,
                    cjr.applied_at,
                    cjr.hidden_at,
                    cjr.viewed_at,
                    cjr.status      AS application_status,
                    cjr.agency_id   AS application_agency_id,
                    cjr.job_role    AS application_job_role,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.salary_range,
                    jd.employment_type,
                    jd.remote_policy,
                    jd.experience_level,
                    jd.experience_required,
                    jd.created_at,
                    jd.skills_required,
                    jd.description,
                    jd.requirements,
                    jd.skills,
                    jd.company_logo_url,
                    jd.job_url,
                    jd.opportunity_type
                FROM candidate_job_recommendations cjr
                LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND cjr.tracked_at IS NULL
                  AND {eligible_clause}
                  AND {candidate_visible_where("jd")}
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                -- Return the complete ranked list so the client can render
                -- locked placeholders.  The access predicate is projected
                -- below instead of filtering the rows out: free candidates
                -- must not receive details for rows they have not claimed.
                ORDER BY cjr.recommendation_rank ASC NULLS LAST, cjr.match_score DESC NULLS LAST
            """),
            {
                "cid": candidate_id,
                "batch_id": current_batch_id,
                "opportunity_type": opportunity_type,
                **eligible_params,
            },
        )
        results = rows.mappings().fetchall()
    if total_matching_jobs == 0:
        logger.warning(
            "[jobs-zero-diagnostics] candidate=%s result=zero_jobs "
            "profile_strength=%s opportunity_type=%s "
            "request_more=%s active_subscription=%s current_revision=%s "
            "refreshed_revision=%s stored_recommendations=%s "
            "eligible_recommendations=%s "
            "unaccessed_visible=%s refresh_enqueued=%s "
            "returned_rows=%s",
            candidate_id,
            profile_strength,
            opportunity_type,
            request_more,
            _has_active_subscription(candidate),
            current_revision,
            refreshed_revision,
            stored_recommendation_count,
            len(eligible_ids),
            unaccessed_visible_count,
            refresh_enqueued,
            len(results),
        )
    logger.info(
        "[jobs-recommendation-diagnostics] eligible_ids_count=%d "
        "stored_recommendation_count=%d final_returned_recommendation_count=%d",
        len(eligible_ids),
        stored_recommendation_count,
        len(results),
    )
    accessible_ids = set()
    if limited:
        async with SessionLocal() as db:
            access_rows = await db.execute(
                text("""
                SELECT recommendation_id
                FROM candidate_daily_job_access
                WHERE candidate_id = :cid AND access_date = :access_date
            """),
                {"cid": candidate_id, "access_date": access_date},
            )
            accessible_ids = {str(row[0]) for row in access_rows.fetchall()}

    def serialize_job(r):
        accessible = (
            not limited
            or str(r["rec_id"]) in accessible_ids
            # The job they came for never sits behind the daily allowance.
            or (apply_job_id is not None and str(r["job_id"]) == str(apply_job_id))
        )
        if not accessible:
            # Keep the access boundary intact: locked rows may expose useful
            # role details, but never company identity or a direct application
            # link.  The client renders these fields without a company/logo.
            return {
                "id": str(r["rec_id"]),
                "title": r["title"] or "",
                "salary": r["salary_range"] or "",
                "employment_type": r["employment_type"] or None,
                "remote_policy": r["remote_policy"] or None,
                "experience_level": r["experience_level"]
                or r["experience_required"]
                or None,
                "posted_at": r["created_at"].isoformat()
                if r["created_at"] is not None and hasattr(r["created_at"], "isoformat")
                else r["created_at"],
                "skills_required": r["skills_required"] or r["skills"] or [],
                "description": r["description"] or "",
                "requirements": r["requirements"] or "",
                "skills": r["skills"] or [],
                "locked": True,
                "match_score": float(public_match_score(r["match_score"], r.get("match_reason")))
                if public_match_score(r["match_score"], r.get("match_reason")) is not None
                else None,
                "recommendation_rank": r["recommendation_rank"],
            }
        return _serialize_open_job(r)

    selected_job_included = False
    apply_context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
    apply_job_id = (
        apply_context.get("job_id")
        if isinstance(apply_context, dict) and apply_context.get("source") in {"linkedin", "recruiter_link"}
        else None
    )
    if (apply_job_id and not apply_context.get("dismissed")
            and not any(str(row.get("job_id")) == str(apply_job_id) for row in results)):
        async with SessionLocal() as db:
            selected_result = await db.execute(text(f"""
                SELECT cjr.id AS rec_id, jd.id AS job_id, jd.title, jd.company_name, jd.location,
                       jd.salary_range, jd.employment_type, jd.remote_policy,
                       jd.experience_level, jd.experience_required, jd.created_at,
                       jd.skills_required, jd.description, jd.requirements, jd.skills,
                       jd.company_logo_url, jd.job_url, jd.opportunity_type
                FROM job_descriptions jd
                JOIN candidate_job_recommendations cjr ON cjr.job_id = jd.id
                WHERE jd.id = CAST(:job_id AS uuid)
                  AND cjr.candidate_id = :candidate_id
                  AND cjr.hidden_at IS NULL AND cjr.tracked_at IS NULL
                  AND cjr.applied_at IS NULL
                  AND {candidate_visible_where('jd')}
                LIMIT 1
            """), {"job_id": apply_job_id, "candidate_id": candidate_id})
            selected_job = selected_result.mappings().first()
        if selected_job:
            selected = dict(selected_job)
            selected.update({
                "rec_id": selected["rec_id"], "match_score": None,
                "recommendation_rank": None, "match_reason": None,
                "tracked_at": (True if apply_context.get("tracked") else None),
                "applied_at": None, "viewed_at": None,
                "application_status": None, "application_agency_id": None,
                "application_job_role": None,
            })
            results = [selected, *results]
            selected_job_included = True

    serialized_results = [serialize_job(r) for r in results]
    if response is not None:
        response.headers["X-Total-Matching-Jobs"] = str(total_matching_jobs + (1 if selected_job_included else 0))
    get_diagnostics["final_returned_recommendations_count"] = len(serialized_results)
    get_diagnostics["response_recommendation_count"] = len(serialized_results)
    get_diagnostics["get_success"] = True
    _emit_get_diagnostics(candidate_id, request_correlation_id, get_diagnostics)
    return serialized_results


@router.get("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
async def get_job_match_improvement(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Return only the selected job's gaps, scoped to an existing recommendation."""
    candidate = await _get_candidate_row(candidate_id)
    row = await _get_job_match_improvement_row(candidate_id, rec_id)
    scoped_state = await get_recommendation_resume_state(candidate_id, rec_id)
    scoped_resume = None
    if scoped_state and scoped_state.get("parsed_resume_json"):
        scoped_resume = _parse_raw_data(scoped_state.get("parsed_resume_json"))
    editable_resume = scoped_resume or _resume_editor_payload(candidate)
    original_file = await _original_resume_file(candidate_id, candidate)
    # Return the canonical payload used by GET /profile so callers can refresh
    # their profile without trusting their local editor snapshot.
    gaps = _job_missing_requirements(
        row["skills"],
        row["requirements"],
        candidate,
        row["experience_required"],
        skills_required=row.get("skills_required"),
        description=row.get("description"),
        structured_data=row.get("structured_data"),
        job_fields=row,
    )
    required_skills = _job_required_skills(
        row.get("skills"),
        row.get("skills_required"),
        row.get("description"),
        row.get("requirements"),
        row.get("structured_data"),
        row,
    )
    response_payload = {
        "match_score": float(row["match_score"])
        if row["match_score"] is not None
        else None,
        "resume": editable_resume,
        "canonical_profile": _get_candidate_profile_payload
        and await _get_candidate_profile_payload(candidate_id),
        "original_resume": _resume_editor_payload(candidate),
        "recommendation_resume": {
            "exists": bool(scoped_state),
            "version": scoped_state.get("document_edit_version") if scoped_state else 0,
            "artifact_filename": scoped_state.get("edited_resume_filename")
            if scoped_state
            else None,
            "artifact_mime_type": scoped_state.get("edited_resume_mime_type")
            if scoped_state
            else None,
            "confirmation_state": scoped_state.get("confirmation_state")
            if scoped_state
            else {},
            "applied_document_change_ids": scoped_state.get(
                "applied_document_change_ids"
            )
            if scoped_state
            else [],
            "applied_document_changes": (
                (_parse_raw_data(scoped_state.get("parsed_resume_json")) or {}).get(
                    "_applied_document_changes", []
                )
                if scoped_state
                else []
            ),
        },
        "job_url": row.get("job_url") or None,
        "job_title": row.get("title") or "the selected role",
        "original_resume_mime_type": _parse_raw_data(candidate.get("raw_data")).get(
            "original_resume_mime_type"
        ),
        "original_resume_available": original_file is not None,
        "required_skills": required_skills,
        "skill_gaps": classify_resume_job_skills(candidate, row, editable_resume),
        **gaps,
    }
    # This trace deliberately follows the UI request boundary.  It lets a
    # production report be tied to the selected recommendation, the exact DB
    # row, the extraction result, and the JSON handed back to the modal.
    logger.info(
        "match_improvement_trace=%s",
        json.dumps(
            {
                "implementation": "match-improvement-jd-competencies-v1",
                "candidate_id": candidate_id,
                "recommendation_id": rec_id,
                "selected_job_id": str(row.get("id") or ""),
                "backend_endpoint": (
                    "/api/candidate/{candidate_id}/jobs/{rec_id}/match-improvement"
                ),
                "job_from_db": {
                    "title": row.get("title"),
                    "skills": row.get("skills"),
                    "skills_required": row.get("skills_required"),
                    "structured_data": row.get("structured_data"),
                    "requirements": row.get("requirements"),
                    "description": row.get("description"),
                },
                "extracted_required_skills": required_skills,
                "candidate_skills": _candidate_profile_skills(candidate),
                "missing_skills": gaps["missing_skills"],
                "api_response": response_payload,
            },
            default=str,
        ),
    )
    return response_payload


_ELIGIBILITY_WARNINGS = {
    "experience_outside_required_range": (
        "The experience on this resume is outside the range this job asks for, "
        "so the match was not recalculated."
    ),
    "target_role_mismatch": (
        "This resume no longer shows enough of the job's core skills or role, "
        "so the match was not recalculated."
    ),
}


def _json_value(value: Any, default: Any) -> Any:
    """Decode a JSONB column that may arrive as text or already decoded."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return default
    return value if isinstance(value, type(default)) else default


def _resume_chat_id_sets(
    scoped_state: dict[str, Any] | None, interaction_state: dict[str, Any] | None = None
) -> tuple[set[str], set[str]]:
    """Applied and rejected change ids: server state plus the editor's session."""
    state = scoped_state or {}
    interaction = interaction_state or {}
    confirmation = _json_value(state.get("confirmation_state"), {})
    applied = set(map(str, _json_value(state.get("applied_document_change_ids"), [])))
    rejected = set(map(str, confirmation.get("rejected_change_ids") or []))
    applied.update(map(str, list(interaction.get("applied_change_ids") or [])[:100]))
    rejected.update(map(str, list(interaction.get("rejected_change_ids") or [])[:100]))
    return applied, rejected


async def _resume_chat_context(
    candidate_id: str, rec_id: str, draft: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Load the authoritative candidate/job context for this job's chat.

    The editor's draft only overrides fields of this job's resume copy; the
    candidate, job, score and gap analysis always come from server records.
    """
    candidate = await _get_candidate_row(candidate_id)
    row = await _get_job_match_improvement_row(candidate_id, rec_id)
    scoped_state = await get_recommendation_resume_state(candidate_id, rec_id)
    scoped_resume = (
        _parse_raw_data(scoped_state.get("parsed_resume_json"))
        if scoped_state
        else None
    )
    base_resume = scoped_resume if scoped_resume else _resume_editor_payload(candidate)
    draft = draft if isinstance(draft, dict) else {}
    current_resume = {
        key: draft.get(key, value)
        for key, value in base_resume.items()
        if not str(key).startswith("_")
    }
    context = build_resume_chat_context(
        candidate_id=candidate_id,
        recommendation_id=rec_id,
        candidate=candidate,
        job=row,
        current_resume=current_resume,
        recommendation_resume=scoped_resume,
    )
    original = await _original_resume_file(candidate_id, candidate)
    if original:
        # The candidate's own wording, so rewrites quote real lines, and the
        # sections it has, so changes only go into sections that exist.
        context["document_text"] = await asyncio.to_thread(
            _resume_document_text, original
        )
        context["document_sections"] = await asyncio.to_thread(
            _resume_document_sections, original
        )
        # Which words are the name, each skill, each role and its lines.
        resume_map = await asyncio.to_thread(_resume_map_context, original)
        if resume_map:
            context["resume_map"] = resume_map
        # For moving or removing whole parts; never sent to the model.
        context["_source_path"] = original
    return context, current_resume, scoped_state


def _chat_focus(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """The part picked with "Ask Eve", kept to plain short strings."""
    if not isinstance(raw, dict):
        return None
    text_value = " ".join(str(raw.get("text") or "").split())[:300]
    if not text_value:
        return None
    return {
        "kind": str(raw.get("kind") or "")[:20],
        "section": str(raw.get("section") or "")[:40],
        "text": text_value,
        "ask_only": raw.get("ask_only") is True,
    }


def _resume_chat_outline(
    path: Any, changes: list[dict[str, Any]]
) -> list[dict[str, Any]] | None:
    """The resume's parts as the section view shows them, with this job's
    changes, so Eve can move or remove a whole role or section."""
    from app.resume_fix.outline_service import resume_outline as build_outline

    if not path or Path(path).suffix.casefold() not in {".pdf", ".docx"}:
        return None
    try:
        return build_outline(Path(path), changes)
    except Exception:  # noqa: BLE001 - moving parts is optional; edits still work
        logger.warning("Resume chat outline unavailable", exc_info=True)
        return None


def _resume_map_context(path: Path) -> dict[str, Any] | None:
    from app.resume_fix.outline_service import resume_map_context

    try:
        return resume_map_context(path)
    except Exception:  # noqa: BLE001 - Eve still has the resume's text
        logger.info("resume_fix_map_unavailable", exc_info=True)
        return None


_DOCUMENT_TEXT_LIMIT = 12000


def _resume_document_text(path: Path) -> str:
    """Plain text of the uploaded resume (PDF or DOCX), bounded for prompts."""
    try:
        if path.suffix.casefold() == ".docx":
            from docx import Document

            text_value = "\n".join(p.text for p in Document(str(path)).paragraphs)
        else:
            import fitz

            with fitz.open(str(path)) as doc:
                text_value = "\n".join(page.get_text() for page in doc)
    except Exception:  # noqa: BLE001 - context is best effort
        logger.info("resume_fix_document_text_unavailable", exc_info=True)
        return ""
    lines = [re.sub(r"\s+", " ", line).strip() for line in text_value.splitlines()]
    return "\n".join(line for line in lines if line)[:_DOCUMENT_TEXT_LIMIT]


def _validated_confirmations(
    confirmation_state: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Keep only skill confirmations that belong to this job's gap list."""
    allowed_gap_keys = {
        canonical_skill_key(item["skill"]): item
        for item in (context.get("matching") or {}).get("skill_gaps", [])
    }
    validated = {}
    for key, value in (confirmation_state or {}).items():
        skill_key = canonical_skill_key(key)
        if skill_key not in allowed_gap_keys or not isinstance(value, dict):
            continue
        status = value.get("status")
        evidence = value.get("evidence")
        if status not in {"confirmed", "denied", "needs_details", "unconfirmed"}:
            continue
        if status == "confirmed" and not evidence:
            continue
        validated[skill_key] = {
            "skill": allowed_gap_keys[skill_key]["skill"],
            "status": status,
            "evidence": evidence if isinstance(evidence, list) else [str(evidence)],
        }
    return validated


async def _write_skill_line(
    candidate_id: str,
    rec_id: str,
    skill: str,
    section: str,
    entry: dict[str, Any],
    *,
    basic: bool = False,
    said: str = "",
) -> dict[str, Any] | None:
    """Eve's reply adding one line she wrote for the role the candidate
    picked; None when no good line came back. ``basic``: a beginner's line,
    for a skill the candidate has not used yet."""
    from app.providers.registry import SARVAM_MODEL, openai_client

    options: dict[str, Any] = {}
    if basic:
        options["basic"] = True
    if said:
        options["said"] = said
    try:
        line = await resume_fix_write_skill_line(
            openai_client,
            SARVAM_MODEL,
            skill,
            entry,
            telemetry={
                "workflow": "resume_chat_line",
                "candidate_id": candidate_id,
                "job_id": rec_id,
            },
            **options,
        )
    except Exception as exc:
        logger.warning("Resume skill line generation failed: %s", type(exc).__name__)
        line = None
    identifier = str(
        entry.get("company") or entry.get("title") or entry.get("name") or ""
    )
    # Naming a role confirms use of the skill there. The line is technical
    # and never names the role or company: it sits under that role already.
    from app.resume_fix.chat_service import skill_line_fallback

    if not line:
        line = skill_line_fallback(skill, basic=basic)
    return {
        "message": "",
        "question": None,
        "document_changes": [
            {
                "section": section,
                "action": "add_detail",
                "target_entry_identifier": identifier,
                "original_text": None,
                "content": line,
                "candidate_evidence": skill,
                "direct": True,
                "all_occurrences": False,
                "_eve_wrote": True,
            }
        ],
        "undo": {"scope": "none", "text": None},
    }


def _score_as_percent(message: str, context: dict[str, Any]) -> str:
    """ "Your match score is 0.67" said the way people read it: "67%"."""
    raw = (context.get("matching") or {}).get("match_score")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return message
    if not 0 < value <= 1:
        return message
    percent = f"{round(value * 100)}%"
    # 0.67, 0.670 or .67, as a whole number (not part of a longer one).
    pattern = rf"(?<![\d.])0?\.{round(value * 100):02d}0*(?![\d.]*\d)"
    return re.sub(pattern, percent, message)


def _resume_chat_gap_skills(context: dict[str, Any]) -> list[str]:
    """The job's skills the resume does not show yet, required ones first."""
    matching = context.get("matching") or {}
    gaps = [
        item
        for item in matching.get("skill_gaps") or []
        if isinstance(item, dict) and item.get("classification") != "matched"
    ]
    gaps.sort(key=lambda item: item.get("requirement_type") == "preferred")
    names = [str(item.get("skill") or "") for item in gaps]
    names += [str(skill) for skill in matching.get("missing_required_skills") or []]
    seen: set[str] = set()
    ordered = []
    for name in names:
        key = canonical_skill_key(name)
        if name.strip() and key not in seen:
            seen.add(key)
            ordered.append(name.strip())
    return ordered


def _added_skill_change(skill: str, said: str) -> dict[str, Any]:
    """A skill the candidate's answer adds: their answer is the approval."""
    return {
        "section": "skills",
        "action": "add_skill",
        "target_entry_identifier": None,
        "original_text": None,
        "content": skill,
        "candidate_evidence": said,
        "direct": True,
        "all_occurrences": False,
        "_confirmed_unused": True,
    }


async def _skill_lines_reply(
    candidate_id: str,
    rec_id: str,
    plan: dict[str, Any],
    resume: dict[str, Any],
    added_skills: list[str],
    said: str,
) -> dict[str, Any] | None:
    """Each skill (added if it is not listed yet) with one line Eve writes
    under the role the candidate picked: written together, in one turn."""
    section, index = plan["target"]["section"], plan["target"]["entry"]
    entries = resume.get(section) or []
    if not 0 <= index < len(entries):
        return None
    entry = entries[index]
    basic = plan.get("basic") or set()
    replies = await asyncio.gather(
        *(
            _write_skill_line(
                candidate_id,
                rec_id,
                skill,
                section,
                entry,
                basic=canonical_skill_key(skill) in basic,
                said=said,
            )
            for skill in plan["skills"]
        )
    )
    listed_keys = {
        canonical_skill_key(str(skill))
        for skill in [*(resume.get("skills") or []), *added_skills]
    }
    changes: list[dict[str, Any]] = []
    for skill, reply in zip(plan["skills"], replies, strict=True):
        if canonical_skill_key(skill) not in listed_keys:
            changes.append(_added_skill_change(skill, said))
        if reply:
            changes.extend(reply["document_changes"])
    if not changes:
        return None
    return {
        "message": "",
        "question": None,
        "document_changes": changes,
        "undo": {"scope": "none", "text": None},
    }


async def _ask_eve(
    candidate_id: str,
    rec_id: str,
    context: dict[str, Any],
    history: list[dict[str, Any]],
    message: str | None,
) -> dict[str, Any]:
    """One Fix My Resume turn from Sarvam. ``message=None`` opens the session."""
    from app.providers.registry import SARVAM_MODEL, openai_client

    return await generate_resume_fix_reply(
        openai_client,
        SARVAM_MODEL,
        context,
        history,
        message,
        telemetry={
            "workflow": "resume_chat",
            "candidate_id": candidate_id,
            "job_id": rec_id,
        },
    )


SAY_LIKE_EVE_TIMEOUT_SECONDS = 8


async def _say_like_eve(
    candidate_id: str,
    rec_id: str,
    history: list[dict[str, Any]],
    latest_message: str | None,
    facts: str,
) -> str | None:
    """The app's fixed message said in Eve's own voice; None keeps the fixed one.

    Best effort: a slow, failed or unsafe rewording never blocks the turn.
    """
    from app.providers.registry import SARVAM_MODEL, openai_client

    try:
        return await asyncio.wait_for(
            resume_fix_say_like_eve(
                openai_client,
                SARVAM_MODEL,
                facts,
                history,
                latest_message,
                telemetry={
                    "workflow": "resume_chat_voice",
                    "candidate_id": candidate_id,
                    "job_id": rec_id,
                },
            ),
            timeout=SAY_LIKE_EVE_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - the fixed message is still right
        logger.info("Resume chat rewording skipped: %s", type(exc).__name__)
        return None


@router.get("/candidate/{candidate_id}/jobs/{rec_id}/resume-chat")
async def get_resume_chat(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    """Return this job's Fix My Resume conversation, opening it if it is new."""
    _authorize_candidate(candidate_id, authorization)
    context, current_resume, scoped_state = await _resume_chat_context(
        candidate_id, rec_id, None
    )
    context["skills_without_experience_line"] = (
        resume_fix_skills_without_experience_line(
            _saved_document_changes(scoped_state), current_resume
        )
    )
    history = await load_resume_fix_messages(SessionLocal, candidate_id, rec_id)
    if not history:
        try:
            reply = await _ask_eve(candidate_id, rec_id, context, [], None)
            opening = _score_as_percent(reply["message"], context)
        except Exception as exc:
            logger.warning(
                "Resume chat opening fell back for candidate %s: %s",
                candidate_id,
                type(exc).__name__,
            )
            opening = fallback_opening_message(
                (context.get("job") or {}).get("title"),
                _resume_gap_report(context, current_resume),
            )
        await insert_resume_fix_opening(SessionLocal, candidate_id, rec_id, opening)
        history = await load_resume_fix_messages(SessionLocal, candidate_id, rec_id)
    applied, rejected = _resume_chat_id_sets(scoped_state)
    # A change the candidate undid is closed, not an open suggestion again.
    confirmation = _json_value((scoped_state or {}).get("confirmation_state"), {})
    undone = set(map(str, confirmation.get("removed_change_ids") or []))
    return {
        "messages": history,
        "pending_suggestion": resume_fix_pending_suggestion(
            history, current_resume, applied, rejected | undone
        ),
    }


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/resume/draft")
async def render_resume_draft(
    candidate_id: str,
    rec_id: str,
    request: ResumeDraftRequest,
    authorization: str | None = Header(default=None),
):
    """Show the candidate's own resume with this job's changes, unsaved.

    Saved changes for the job come from the server; the body adds the
    approved but unsaved ones. Uses no credits and stores nothing.
    """
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    await _get_job_match_improvement_row(candidate_id, rec_id)  # ownership check
    original = await _original_resume_file(candidate_id, candidate)
    if not original:
        raise HTTPException(
            status_code=404,
            detail="Your uploaded resume file was not found. Upload it again to edit it.",
        )
    suffix = original.suffix.casefold()
    mime = _DOCX_MIME if suffix == ".docx" else "application/pdf"
    if suffix not in {".pdf", ".docx"}:
        raise HTTPException(
            status_code=415,
            detail="Live editing is available for PDF and DOCX resumes.",
        )
    scoped = await get_recommendation_resume_state(candidate_id, rec_id)
    parsed = _parse_raw_data(scoped.get("parsed_resume_json")) if scoped else {}
    saved = parsed.get("_applied_document_changes") if isinstance(parsed, dict) else []
    removed = {str(item) for item in request.removed_change_ids}
    saved = [
        item
        for item in (saved or [])
        if isinstance(item, dict) and str(item.get("change_id")) not in removed
    ]
    saved_ids = {str(item.get("change_id")) for item in saved}
    unsaved = [
        item
        for item in _draft_changes(request.document_changes)
        if item["change_id"] not in saved_ids
    ]
    # Always show the candidate's resume: if the changes cannot be rendered,
    # fall back to the saved changes only, then to the untouched original,
    # and say so instead of failing the whole view.
    attempts = [([*saved, *unsaved], None)]
    if unsaved:
        attempts.append(
            (saved, "Some unsaved changes could not be shown in your resume.")
        )
    if saved:
        attempts.append(
            ([], "Your resume is shown without this job's changes right now.")
        )
    result = None
    last_error: Exception | None = None
    warning = None
    for changes, attempt_warning in attempts:
        try:
            result = await asyncio.to_thread(
                _render_resume_draft, original, mime, changes
            )
            warning = attempt_warning
            break
        except DocxRenderError as exc:
            # The converter itself is unavailable: no fallback can help.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - try the next, simpler render
            last_error = exc
            logger.warning(
                "resume_draft_render_failed candidate=%s rec=%s changes=%d: %s",
                candidate_id,
                rec_id,
                len(changes),
                type(exc).__name__,
            )
    if result is None:
        if isinstance(last_error, (UnsupportedDocxEdit, PdfEditError)):
            raise HTTPException(
                status_code=422,
                detail=f"These changes cannot be shown in your resume: {last_error}",
            ) from last_error
        raise HTTPException(
            status_code=422,
            detail=(
                "Your resume could not be opened for editing. Try uploading it again."
            ),
        ) from last_error
    result["saved_change_ids"] = sorted(saved_ids)
    result["warning"] = warning
    return result


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/resume/outline")
async def resume_outline(
    candidate_id: str,
    rec_id: str,
    request: ResumeDraftRequest,
    authorization: str | None = Header(default=None),
):
    """The candidate's own resume as sections, entries, bullets and skills.

    Shown in the section view with remove and up/down: what each item allows
    is decided by the document itself (an item moves only where the layout
    stays intact). Saved changes come from the server, unsaved ones from the
    body. Uses no credits and stores nothing.
    """
    from app.resume_fix.outline_service import resume_outline as build_outline
    from app.resume_fix.outline_service import resume_parts as build_parts

    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    await _get_job_match_improvement_row(candidate_id, rec_id)  # ownership check
    original = await _original_resume_file(candidate_id, candidate)
    if not original or original.suffix.casefold() not in {".pdf", ".docx"}:
        return {"supported": False, "sections": []}
    scoped = await get_recommendation_resume_state(candidate_id, rec_id)
    parsed = _parse_raw_data(scoped.get("parsed_resume_json")) if scoped else {}
    saved = parsed.get("_applied_document_changes") if isinstance(parsed, dict) else []
    removed = {str(item) for item in request.removed_change_ids}
    saved = [
        item
        for item in (saved or [])
        if isinstance(item, dict) and str(item.get("change_id")) not in removed
    ]
    saved_ids = {str(item.get("change_id")) for item in saved}
    unsaved = [
        item
        for item in _draft_changes(request.document_changes)
        if item["change_id"] not in saved_ids
    ]
    try:
        sections = await asyncio.to_thread(build_outline, original, [*saved, *unsaved])
    except Exception as exc:  # noqa: BLE001 - the view is optional; editing still works
        logger.warning(
            "resume_outline_failed candidate=%s rec=%s: %s",
            candidate_id,
            rec_id,
            type(exc).__name__,
        )
        return {"supported": False, "sections": [], "header": []}
    header: list[dict[str, Any]] = []
    try:
        parts = await asyncio.to_thread(build_parts, original, [*saved, *unsaved])
    except Exception as exc:  # noqa: BLE001 - the outline alone still works
        logger.warning(
            "resume_parts_failed candidate=%s rec=%s: %s",
            candidate_id,
            rec_id,
            type(exc).__name__,
        )
    else:
        header = parts["header"]
        if parts["skills"]:
            # The map reads skills whole ("AWS (EC2, S3)", wrapped lines);
            # lines added for this job stay listed after them.
            for section in sections:
                if section.get("section") == "skills":
                    added = [
                        node
                        for node in section.get("children") or []
                        if node.get("kind") == "added"
                    ]
                    section["children"] = [*parts["skills"], *added]
    return {"supported": True, "sections": sections, "header": header}


_NO_SAFE_CHANGE_MESSAGE = (
    "I couldn't turn that into a change that fits an existing section of your "
    "resume, so nothing was changed. Where did you use it, and in which section "
    "should it go?"
)
_NOTHING_CHANGED_MESSAGE = (
    "I haven't changed anything yet. What should I change? Tell me the words or"
    " the line, and what it should say."
)
_TEXT_NOT_FOUND_MESSAGE = (
    "I couldn't find that wording in your resume, so nothing changed. "
    "Which line is it? You can copy a few words of it."
)
_NOTHING_TO_UNDO_MESSAGE = "There's nothing to undo for this job yet."
_ALREADY_ADDED_MESSAGE = (
    "That's already on your resume for this job, so there's nothing new to add. "
    "What would you like to improve next?"
)


def _saved_document_changes(scoped_state: dict[str, Any] | None) -> list[Any]:
    """The changes saved into this job's resume."""
    scoped = _json_value((scoped_state or {}).get("parsed_resume_json"), {})
    return list(scoped.get("_applied_document_changes") or [])


def _already_added_message(
    proposed: list[Any],
    needing_line: list[str],
    resume: dict[str, Any],
    latest_message: str | None = None,
) -> str:
    """Eve offered a skill that is already added: ask about its line instead.

    Her own reply usually carried that question too, so it must not be lost
    just because the skill itself is not new.
    """
    needing = {canonical_skill_key(skill): skill for skill in needing_line}
    for change in proposed:
        if not isinstance(change, dict) or change.get("action") != "add_skill":
            continue
        skill = needing.get(canonical_skill_key(str(change.get("content") or "")))
        roles = list(resume.get("work_experience") or [])
        named = (
            resume_fix_find_entry(roles, latest_message)
            if skill and latest_message
            else None
        )
        if named is not None and isinstance(roles[named], dict):
            # The candidate already named the role: ask what they did there.
            role = roles[named]
            place = role.get("company") or role.get("title") or "that role"
            return (
                f"Great. What did you do with {skill} at {place}? One line is enough."
            )
        question = resume_fix_experience_line_question(skill, resume) if skill else None
        if question:
            return question
    return _ALREADY_ADDED_MESSAGE


@router.delete("/candidate/{candidate_id}/jobs/{rec_id}/resume-chat")
async def reset_resume_chat(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    """Start this job's Fix My Resume conversation over. Resume edits are kept."""
    _authorize_candidate(candidate_id, authorization)
    await _get_job_match_improvement_row(candidate_id, rec_id)  # ownership check
    await clear_resume_fix_messages(SessionLocal, candidate_id, rec_id)
    return {"cleared": True}


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/resume-chat")
async def resume_chat(
    candidate_id: str,
    rec_id: str,
    request: ResumeChatRequest,
    authorization: str | None = Header(default=None),
):
    """One turn of the job-scoped Eve chat. Proposes changes; never saves them."""
    _authorize_candidate(candidate_id, authorization)
    context, current_resume, scoped_state = await _resume_chat_context(
        candidate_id, rec_id, request.resume
    )
    # The stored session is the only conversation Eve sees: the browser's
    # copy is never trusted as evidence of what the candidate said.
    history = await load_resume_fix_messages(SessionLocal, candidate_id, rec_id)
    applied, rejected = _resume_chat_id_sets(scoped_state, request.interaction_state)
    context["validated_confirmations"] = _validated_confirmations(
        request.confirmation_state, context
    )
    context["interaction_state"] = {
        "applied_change_ids": sorted(applied),
        "rejected_change_ids": sorted(rejected),
    }
    # Anything already added (saved, or approved in the editor and not saved
    # yet) is not offered again, whichever place in the editor added it.
    already_added = [
        *_saved_document_changes(scoped_state),
        *list((request.resume or {}).get("document_changes") or []),
    ]
    if context.get("document_text"):
        context["document_text"] = resume_fix_document_text_with_changes(
            context["document_text"], already_added
        )
    source_path = context.pop("_source_path", None)
    # A skill added from any place still gets its line in experience: Eve
    # asks where the candidate used it.
    # A skill the candidate said yes to without having used it stays in the
    # skills list only: Eve never asks for a role line for it.
    unused_skills = resume_fix_unused_skills_from_history(history)
    context["skills_without_experience_line"] = [
        skill
        for skill in resume_fix_skills_without_experience_line(
            already_added, current_resume
        )
        if canonical_skill_key(skill) not in unused_skills
    ]
    focus = _chat_focus(request.focus)
    last_eve = next(
        (
            resume_fix_asked_text(item)
            for item in reversed(history)
            if item.get("role") == "assistant"
        ),
        "",
    )
    gap_skills = _resume_chat_gap_skills(context)
    added_skills = [
        str(change.get("content") or "")
        for change in already_added
        if change.get("action") == "add_skill"
    ]
    declined = resume_fix_declined_skills_from_history(history)

    def next_question(changes: list[dict[str, Any]]) -> str | None:
        """One skill at a time: the next line to place, else the next gap."""
        # Read when asked: this turn's answer ("skills only") counts too.
        left_off = unused_skills | declined
        made = [*already_added, *changes]
        listed_now = {
            **current_resume,
            "skills": [
                *(current_resume.get("skills") or []),
                *(
                    change.get("content")
                    for change in made
                    if change.get("action") == "add_skill"
                ),
            ],
        }
        pending_now = [
            skill
            for skill in resume_fix_skills_without_experience_line(made, current_resume)
            if canonical_skill_key(skill) not in left_off
        ]
        return resume_fix_next_skill_question(
            listed_now, gap_skills, pending_now, left_off
        )

    if request.approved_change_ids and not focus and not request.undo_change_ids:
        # Approved on Eve's card: she says what went in, then the next step.
        wanted = set(map(str, request.approved_change_ids))
        approved = [
            change
            for change in already_added
            if str(change.get("change_id") or "") in wanted
        ]
        done = "; ".join(
            dict.fromkeys(describe_resume_fix_change(change) for change in approved)
        )
        facts = resume_fix_direct_edit_message(
            done or "applied those changes", next_question([]),
            sum(1 for item in history if item.get("role") == "assistant"),
        )
        message = (
            await _say_like_eve(candidate_id, rec_id, history, request.message, facts)
            or facts
        )
        await append_resume_fix_messages(
            SessionLocal,
            candidate_id,
            rec_id,
            [
                {"role": "user", "content": request.message},
                {
                    "role": "assistant",
                    "content": message,
                    "document_changes": [],
                    **({"facts": facts} if message != facts else {}),
                },
            ],
        )
        return {
            "message": message,
            "question": None,
            "affected_sections": [],
            "resume_changes": None,
            "document_changes": [],
            "direct_change_ids": [],
            "undo_change_ids": [],
            "undo_options": [],
            "approval_required": False,
        }
    # Where each skill goes, decided as a resume editor would: "used both at
    # Pontis", "no, never used it", "skills only", "add a line for each".
    plan = (
        None
        if focus or request.undo_change_ids
        else resume_fix_plan_skill_turn(
            request.message,
            last_eve,
            history,
            current_resume,
            list(
                dict.fromkeys(
                    [
                        *context["skills_without_experience_line"],
                        *gap_skills,
                        *added_skills,
                        *map(str, current_resume.get("skills") or []),
                    ]
                )
            ),
            context["skills_without_experience_line"],
        )
    )
    asked_message: str | None = None
    plan_question: str | None = None
    plan_note: str | None = None
    written = None
    if plan and plan["kind"] == "ask":
        asked_message = plan["message"]
    elif plan and plan["kind"] == "skills":
        if plan.get("skills_only"):
            unused_skills |= {canonical_skill_key(s) for s in plan["skills"]}
        listed_keys = {
            canonical_skill_key(str(skill))
            for skill in [*(current_resume.get("skills") or []), *added_skills]
        }
        fresh = [
            skill
            for skill in plan["skills"]
            if canonical_skill_key(skill) not in listed_keys
        ]
        if plan.get("question"):
            # The line still comes: not asked as "which role did you use it in".
            unused_skills |= {canonical_skill_key(s) for s in plan["skills"]}
        plan_question = plan.get("question")
        if fresh:
            written = {
                "message": "",
                "question": None,
                "document_changes": [
                    _added_skill_change(skill, request.message) for skill in fresh
                ],
                "undo": {"scope": "none", "text": None},
            }
        else:
            asked_message = plan_question or (
                f"Okay, {' and '.join(plan['skills'])} stays in your skills only."
                f" {next_question([]) or 'What should we work on next?'}"
            )
    elif plan and plan["kind"] == "lines":
        plan_note = plan.get("note")
        written = await _skill_lines_reply(
            candidate_id, rec_id, plan, current_resume, added_skills, request.message
        )
    # "At free...", in answer to "Which role did you use Kubernetes in?": the
    # role it most nearly names, confirmed back, then what they did there.
    named_role = (
        None
        if focus or request.undo_change_ids or plan is not None
        else resume_fix_role_answer(
            request.message,
            next(
                (
                    resume_fix_asked_text(item)
                    for item in reversed(history)
                    if item.get("role") == "assistant"
                ),
                "",
            ),
            current_resume,
            next(
                (
                    str(change.get("content") or "")
                    for item in reversed(history)
                    if item.get("role") == "assistant"
                    for change in item.get("document_changes") or []
                    if change.get("action") == "add_skill"
                ),
                None,
            ),
        )
    )
    if (
        named_role is None
        and not focus
        and not request.undo_change_ids
        and plan is None
    ):
        named_role = resume_fix_line_request(request.message, current_resume)
    if named_role and named_role["skill"].casefold() not in {"it", "this", "that"}:
        # The candidate picked the role: Eve writes the line and adds it.
        entry = (current_resume.get(named_role["section"]) or [])[named_role["entry"]]
        try:
            written = await _write_skill_line(
                candidate_id, rec_id, named_role["skill"], named_role["section"], entry
            )
            listed = {
                canonical_skill_key(str(skill))
                for skill in [
                    *(current_resume.get("skills") or []),
                    *(
                        change.get("content")
                        for change in already_added
                        if change.get("action") == "add_skill"
                    ),
                ]
            }
            if written and canonical_skill_key(named_role["skill"]) not in listed:
                # Not in the skills yet: it goes into its group there too.
                written["document_changes"].insert(
                    0,
                    {
                        **written["document_changes"][0],
                        "section": "skills",
                        "action": "add_skill",
                        "target_entry_identifier": None,
                        "content": named_role["skill"],
                        "candidate_evidence": request.message,
                        "_eve_wrote": False,
                    },
                )
        except Exception as exc:
            logger.warning("Resume skill line fell back: %s", type(exc).__name__)
        if written:
            named_role = None
    if (
        request.undo_change_ids
        or (focus and focus.get("ask_only"))
        or named_role
        or asked_message
    ):
        # Ticked changes to undo, or "Ask Eve" on a part with nothing more
        # asked: answered from the resume itself, no model needed.
        undone = resume_fix_picked_for_undo(request.undo_change_ids, already_added)
        if asked_message:
            message = asked_message
        elif named_role:
            message = named_role["message"]
        elif request.undo_change_ids:
            message = (
                resume_fix_undo_message(undone)
                if undone
                else "Those changes are already gone, so nothing else changed."
            )
        else:
            message = resume_fix_focus_message(focus or {})
        facts = message
        message = (
            await _say_like_eve(candidate_id, rec_id, history, request.message, facts)
            or facts
        )
        await append_resume_fix_messages(
            SessionLocal,
            candidate_id,
            rec_id,
            [
                {"role": "user", "content": request.message},
                {
                    "role": "assistant",
                    "content": message,
                    "document_changes": [],
                    **({"facts": facts} if message != facts else {}),
                },
            ],
        )
        return {
            "message": message,
            "question": None,
            "affected_sections": [],
            "resume_changes": None,
            "document_changes": [],
            "direct_change_ids": [],
            "undo_change_ids": [str(item["change_id"]) for item in undone],
            "undo_options": [],
            "approval_required": False,
        }
    if focus:
        # "Fix this", "reword it": the part they pointed at is what they mean.
        context["focused_part"] = {k: focus[k] for k in ("kind", "section", "text")}
    try:
        reply = written or await _ask_eve(
            candidate_id, rec_id, context, history, request.message
        )
    except Exception as exc:
        logger.warning(
            "Resume chat unavailable for candidate %s: %s",
            candidate_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Eve is temporarily unavailable. Your resume draft is unchanged.",
        ) from exc
    rejected_contents = {
        str(change.get("content") or "")
        for item in history
        for change in item.get("document_changes") or []
        if change.get("change_id") in rejected
    }
    user_messages = [item["content"] for item in history if item.get("role") == "user"]
    last_assistant = next(
        (
            resume_fix_asked_text(item)
            for item in reversed(history)
            if item.get("role") == "assistant"
        ),
        "",
    )
    wants_part = any(
        isinstance(item, dict) and item.get("action") in {"move_item", "remove_item"}
        for item in reply["document_changes"]
    ) or bool(focus and focus.get("kind") in {"entry", "section"})
    outline = (
        await asyncio.to_thread(_resume_chat_outline, source_path, already_added)
        if wants_part
        else None
    )
    # What Eve would ask instead of guessing: which place, which words.
    questions: list[str] = []
    checks = {
        "current_resume": current_resume,
        "trusted_text": resume_fix_trusted_text(
            context, [*user_messages, request.message]
        ),
        "rejected_contents": rejected_contents,
        "document_text": str(context.get("document_text") or ""),
        "document_sections": context.get("document_sections") or None,
        "existing_changes": already_added,
        "latest_message": request.message,
        # An answer to Eve's question ("just in my skills") goes with the
        # message that asked for the edit.
        "said_before": user_messages[-1] if user_messages else "",
        "outline": outline,
        "last_assistant": last_assistant,
        # Everything the candidate said here: an experience line Eve writes
        # may only say what they told her.
        "candidate_said": "\n".join(user_messages[-8:]),
    }
    proposed = reply["document_changes"]
    everywhere = resume_fix_everywhere_change(
        request.message,
        user_messages[-1] if user_messages else "",
        last_assistant,
        current_resume,
        checks["document_text"],
    )
    which_place = resume_fix_place_question(
        request.message, current_resume, checks["document_text"]
    )
    pointed = resume_fix_focus_change(request.message, focus)
    # The edit came from the candidate's own words, not Eve's reply: her
    # words were about something else and are not kept.
    made_from_words = pointed is not None or everywhere is not None or plan is not None
    if pointed is not None:
        proposed = [pointed]  # "remove this" about the part they picked
        which_place = None
    elif everywhere is not None:
        proposed = [everywhere]  # "everywhere", after Eve asked which place
    elif which_place:
        # "Change Python to Python 3" and Python is in four places: ask first.
        proposed, questions = [], [which_place]
    # "You haven't used Kafka yet. Should I still add it?": a yes adds it to
    # the skills only, a no leaves it off.
    answered_unused = (
        None
        if made_from_words
        else resume_fix_confirmed_unused_skills(request.message, last_assistant)
    )
    unused_note: str | None = None
    if answered_unused is not None:
        proposed, asked_skills = answered_unused
        which_place = None
        # The candidate's yes or no decides; a role question from Eve's
        # model is not kept for a skill they have not used.
        made_from_words = True
        unused_skills |= {canonical_skill_key(skill) for skill in asked_skills}
        if not proposed:
            unused_note = (
                f"Okay, I've left {' and '.join(asked_skills)} off your resume."
                " What should we work on next?"
            )
    changes = finalize_resume_fix_changes(proposed, questions=questions, **checks)
    # "Undo that", "revert it", "go back": the candidate's words decide,
    # even when Eve's reply missed it.
    reply["undo"] = resume_fix_undo_from_words(request.message, reply.get("undo"))
    undo_requested = (reply.get("undo") or {}).get("scope") not in {None, "none"}
    if not changes and not undo_requested and not which_place:
        # "It's not viralbug, it's viral bug": a correction Eve's reply missed
        # is still made, checked like any other edit.
        spelled = resume_fix_correction_change(
            request.message, current_resume, checks["document_text"]
        )
        if spelled is not None:
            fallback_questions: list[str] = []
            fixed = finalize_resume_fix_changes(
                [spelled], questions=fallback_questions, **checks
            )
            if fixed or fallback_questions:
                changes, questions = fixed, fallback_questions
                made_from_words = True
    # Removing the name, email or phone waits for a yes to Eve asking first.
    header = [
        {
            **field,
            "text": resume_fix_document_text_with_changes(
                str(field.get("text") or ""), already_added
            ),
        }
        for field in (context.get("resume_map") or {}).get("header") or []
    ]
    changes, held_question = resume_fix_hold_risky_removals(
        changes, header, last_assistant, request.message
    )
    if answered_unused is None and not made_from_words:
        # "Add Kafka, I've no experience with it": Eve checks once first.
        changes, unused_question = resume_fix_hold_unused_skills(
            changes, request.message, current_resume
        )
        held_question = held_question or unused_question
    asking = resume_fix_drop_lines_still_asked(changes, reply["message"])
    # Eve held back a line because she is still asking what they did: her
    # question is the reply, not a failure.
    still_asking = len(asking) < len(changes)
    changes = resume_fix_promote_spelled_out(asking, request.message)
    last_reply = next(
        (item for item in reversed(history) if item.get("role") == "assistant"), {}
    )
    changes = resume_fix_promote_confirmed(
        changes,
        request.message,
        last_assistant,
        last_reply.get("document_changes") or [],
    )
    message = reply["message"]
    # "Undo that", "undo everything": the candidate picks what to take back.
    # Eve lists this job's changes with the ones their words named ticked;
    # nothing comes off until they press Undo selected.
    undo_scope = (reply.get("undo") or {}).get("scope") or "none"
    undo_ids: list[str] = []
    undo_choices: list[dict[str, Any]] = []
    asked_undo = undo_scope != "none" and not changes
    if asked_undo:
        named = resolve_resume_fix_undo(
            reply.get("undo"), already_added
        ) or resolve_resume_fix_undo(
            resume_fix_undo_from_words(request.message, None), already_added
        )
        if not named and already_added:
            # Nothing named: the latest change is the likely one.
            named = [str(already_added[-1].get("change_id") or "")]
        undo_choices = resume_fix_undo_options(already_added, named)
        message = resume_fix_undo_question if undo_choices else _NOTHING_TO_UNDO_MESSAGE
    if unused_note and not changes:
        message = unused_note
    elif held_question and not changes:
        message = held_question
    elif questions and not changes and not asked_undo:
        # Unsure what they mean: ask, the way a person would.
        message = questions[0]
    elif (
        reply["document_changes"]
        and not changes
        and not asked_undo
        and not still_asking
        # A question gets Eve's answer, not a note about a change.
        and not resume_fix_is_question(request.message)
    ):
        # Eve's words describe a change that cannot be made safely (no
        # matching section, or not backed by what the candidate said): do not
        # let the reply promise a suggestion that is not there.
        added_keys = {resume_fix_change_key(item) for item in already_added} - {None}
        proposed_keys = {
            resume_fix_change_key(item) for item in reply["document_changes"]
        } - {None}
        edits_text = any(
            isinstance(item, dict)
            and item.get("action") in {"replace_text", "remove_text"}
            for item in reply["document_changes"]
        )
        if proposed_keys and proposed_keys <= added_keys:
            message = _already_added_message(
                reply["document_changes"],
                context["skills_without_experience_line"],
                current_resume,
                request.message,
            )
        else:
            message = _TEXT_NOT_FOUND_MESSAGE if edits_text else _NO_SAFE_CHANGE_MESSAGE
    direct = [change for change in changes if change.get("direct")]
    suggested = [change for change in changes if not change.get("direct")]
    plain_facts: str | None = None
    own_reply: str | None = None
    if suggested:
        message = resume_fix_suggestion_message(suggested, message)
    if direct and suggested:
        # Some done, some waiting: say which is which, never "done" for all.
        done = "; ".join(
            dict.fromkeys(describe_resume_fix_change(change) for change in direct)
        )
        message = f"Done: {done}. {message}"
    if direct and not suggested:
        # What the candidate asked for is done right away: say exactly what
        # changed, so a misread target is noticed at once (Undo is shown).
        done = "; ".join(
            dict.fromkeys(
                describe_resume_fix_change(change)
                + (", in your resume's capitals" if change.get("_styled") else "")
                for change in direct
            )
        )
        turn = sum(1 for item in history if item.get("role") == "assistant")
        own = None
        if not made_from_words:
            own = resume_fix_own_question(
                reply["message"],
                reply.get("question"),
                [
                    str(item.get("content") or "")
                    for item in history[-6:]
                    if item.get("role") == "assistant"
                ],
            )
        follow_up = (
            plan_question
            or held_question
            or (questions[0] if questions else None)
            or own
            or (next_question(changes) if plan is not None else None)
        )
        if plan_note:
            # Eve picked the role herself: she says where, and moves on.
            follow_up = f"{plan_note} {follow_up or ''}".strip()
        message = resume_fix_direct_edit_message(done, follow_up, turn)
        # Without the stock closing line: Eve adds her own next step.
        plain_facts = resume_fix_direct_edit_message(
            done, follow_up, turn, closing=False
        )
        # A skill the candidate added also goes into a role: ask which one.
        added = {
            canonical_skill_key(str(change.get("content") or ""))
            for change in direct
            if change.get("action") == "add_skill"
        }
        needing = [
            skill
            for skill in resume_fix_skills_without_experience_line(
                [*already_added, *changes], current_resume
            )
            if canonical_skill_key(skill) in added
            and canonical_skill_key(skill) not in unused_skills
        ]
        question = (
            resume_fix_experience_line_question(
                needing[0], current_resume, lead=False, said=request.message
            )
            if needing and not plan_question
            else None
        )
        if question:
            message = resume_fix_direct_edit_message(done, question, turn)
            plain_facts = message
        # Eve's own reply stands when it names exactly what she changed.
        own_reply = (
            None
            if made_from_words
            else resume_fix_own_edit_reply(
                reply["message"],
                direct,
                reply["document_changes"],
                question or held_question or (questions[0] if questions else None),
            )
        )
    if (
        message == reply["message"]
        and not changes
        and not asked_undo
        and resume_fix_claims_done(message)
    ):
        # Eve said she did something, but nothing changed: never let that
        # stand. Ask what to change instead.
        message = _NOTHING_CHANGED_MESSAGE
    # The app decided what to say; Eve says it in her own words. The fixed
    # wording is kept with the message for the checks that read her question.
    facts = plain_facts or message
    if own_reply:
        message = facts = own_reply
    elif message != reply["message"] and not asked_undo:
        message = (
            await _say_like_eve(candidate_id, rec_id, history, request.message, facts)
            or message
        )
    # Notes for this reply only; the stored and returned change stays clean.
    for change in changes:
        change.pop("_styled", None)
        change.pop("_unsure", None)
        change.pop("_shown", None)
    await append_resume_fix_messages(
        SessionLocal,
        candidate_id,
        rec_id,
        [
            {"role": "user", "content": request.message},
            {
                "role": "assistant",
                "content": message,
                "document_changes": changes,
                **({"facts": facts} if message != facts else {}),
            },
        ],
    )
    return {
        "message": message,
        "question": reply["question"],
        "affected_sections": sorted({change["section"] for change in changes}),
        "resume_changes": apply_resume_fix_changes(current_resume, changes) or None,
        "document_changes": changes,
        "direct_change_ids": [change["change_id"] for change in direct],
        "undo_change_ids": undo_ids,
        "undo_options": undo_choices,
        "approval_required": any(not change.get("direct") for change in changes),
    }


def _skills_were_removed(scoped_state: dict | None, proposed: object) -> bool:
    """The text resume's skills list lost a skill this job's resume had."""
    if not scoped_state or not isinstance(proposed, list):
        return False
    saved = _parse_raw_data(scoped_state.get("parsed_resume_json")) or {}
    before = {canonical_skill_key(skill) for skill in saved.get("skills") or []}
    after = {canonical_skill_key(skill) for skill in proposed}
    return bool(before - after)


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/match-improvement")
async def improve_job_match(
    candidate_id: str,
    rec_id: str,
    request: JobMatchImprovementRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """Persist this job's confirmed resume edits, then rescore this job only."""
    guidance = await _get_job_match_improvement(
        candidate_id, rec_id, authorization=authorization
    )  # ownership check; no daily-limit mutation
    job_context = await _get_job_match_improvement_row(candidate_id, rec_id)
    scoped_state = await get_recommendation_resume_state(candidate_id, rec_id)
    previous_score = guidance["match_score"]
    before = await _get_candidate_row(candidate_id)
    await _validate_resume_fix_credit_claim(
        candidate_id, before, request.fix_credit_claim_id, rec_id
    )
    proposed_skills = (
        request.profile_updates.get("skills")
        if isinstance(request.profile_updates, dict)
        else None
    )
    if isinstance(proposed_skills, list):
        # Skills this job's resume already has (the profile, plus anything an
        # earlier approved change added) need no new confirmation.
        scoped_resume = (
            _parse_raw_data(scoped_state.get("parsed_resume_json"))
            if scoped_state
            else None
        )
        existing_keys = {
            canonical_skill_key(skill)
            for skill in [
                *_candidate_profile_skills(before),
                *(
                    scoped_resume.get("skills") or []
                    if isinstance(scoped_resume, dict)
                    else []
                ),
            ]
        }
        missing_by_key = {
            canonical_skill_key(skill): skill
            for skill in guidance.get("missing_skills", [])
        }
        # A confirmation for a skill that is no longer missing is simply moot.
        confirmed_keys = {
            canonical_skill_key(skill) for skill in request.confirmed_skills
        }
        added_missing = {
            canonical_skill_key(skill)
            for skill in proposed_skills
            if canonical_skill_key(skill) not in existing_keys
            and canonical_skill_key(skill) in missing_by_key
        }
        if not added_missing.issubset(confirmed_keys):
            raise HTTPException(
                status_code=422,
                detail=(
                    "Confirm each missing job skill before adding it to your resume."
                ),
            )
    valid_gap_keys = {
        canonical_skill_key(item["skill"])
        for item in classify_resume_job_skills(
            before, job_context, _resume_editor_payload(before)
        )
    }
    # Only well-formed answers about this job's gaps are kept. Anything else
    # (the stored change-id lists sent back by an editor, or a gap the job no
    # longer has) is ignored rather than blocking the save.
    validated_confirmation_state = {}
    for key, value in request.confirmation_state.items():
        normalized = canonical_skill_key(key)
        if normalized not in valid_gap_keys or not isinstance(value, dict):
            continue
        status = value.get("status")
        evidence = value.get("evidence") or []
        if status not in {"confirmed", "denied", "needs_details", "unconfirmed"}:
            continue
        if status == "confirmed" and not evidence:
            continue
        validated_confirmation_state[normalized] = {
            "status": status,
            "evidence": evidence if isinstance(evidence, list) else [str(evidence)],
        }
    for rejected_id in request.rejected_change_ids:
        try:
            uuid.UUID(str(rejected_id))
        except (ValueError, AttributeError):
            raise HTTPException(
                status_code=422,
                detail="Rejected change identifiers must be valid UUIDs.",
            ) from None
    # Save this job's edited copy of the resume only. The canonical profile,
    # other jobs' copies and the main chat are never changed from here.
    profile_updates = {
        **request.profile_updates,
        "confirmation_state": validated_confirmation_state,
        "rejected_change_ids": request.rejected_change_ids,
        "removed_change_ids": request.removed_change_ids,
    }
    update_result = await _save_recommendation_resume_updates(
        candidate_id, rec_id, profile_updates
    )
    candidate = await _get_candidate_row(candidate_id)
    # Re-read the canonical profile after the resume transaction commits.  This
    # is deliberately separate from parsed_resume_json so the response matches
    # GET /profile and includes canonical fields such as merged skills.
    profile = await _get_candidate_profile_payload(candidate_id)
    try:
        from candidate_job_matching_service import refresh_candidate_job_match

        scoped_for_matching = await get_recommendation_resume_state(
            candidate_id, rec_id
        )
        scoped_resume_for_matching = (
            _parse_raw_data(scoped_for_matching.get("parsed_resume_json"))
            if scoped_for_matching
            else None
        )
        refresh_outcome = await refresh_candidate_job_match(
            candidate_id,
            rec_id,
            candidate,
            SessionLocal,
            recommendation_resume=scoped_resume_for_matching,
            # Keep the job the candidate is tailoring for visible; report
            # ineligibility instead of silently removing the recommendation.
            hide_when_ineligible=False,
            # Scored against this job's resume as it was before the save, so
            # the score moves by what the edit did, not by recalculation noise.
            baseline_resume=(
                _parse_raw_data(scoped_state.get("parsed_resume_json"))
                if scoped_state
                else {}
            ),
            allow_decrease=bool(request.removed_change_ids)
            or _skills_were_removed(scoped_state, proposed_skills)
            or any(
                isinstance(change, dict)
                and change.get("action") in {"remove_text", "remove_item"}
                for change in (request.profile_updates or {}).get("document_changes")
                or []
            ),
        )
    except Exception as exc:
        logger.warning(
            "[matching] Match refresh failed after candidate update for %s: %s",
            candidate_id,
            exc,
        )
        raise HTTPException(
            status_code=503,
            detail="Your profile was updated, but the match could not be recalculated yet.",
        ) from exc
    eligibility_warning = None
    outcome = refresh_outcome if isinstance(refresh_outcome, dict) else {}
    if outcome.get("status") == "ineligible":
        eligibility_warning = _ELIGIBILITY_WARNINGS.get(
            str(outcome.get("reason")),
            "This job falls outside your saved job preferences, "
            "so the match was not recalculated.",
        )
    try:
        await _persist_application_resume(candidate_id, rec_id)
    except Exception as exc:  # The save itself succeeded; listing is best effort.
        logger.warning(
            "Application resume listing failed for candidate %s recommendation %s: %s",
            candidate_id,
            rec_id,
            type(exc).__name__,
        )
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
            SELECT match_score, match_reason FROM candidate_job_recommendations
            WHERE id = :rid AND candidate_id = :cid LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        refreshed_row = result.mappings().first()
        score = refreshed_row["match_score"] if refreshed_row else None
        refreshed_reason = refreshed_row.get("match_reason") if refreshed_row else None
    if isinstance(refreshed_reason, str):
        try:
            refreshed_reason = json.loads(refreshed_reason)
        except json.JSONDecodeError:
            refreshed_reason = None
    current_skills = {
        canonical_skill_key(skill)
        for skill in _candidate_profile_skills(before)
        if str(skill).strip()
    }
    changed_skills = [
        str(skill)
        for skill in (candidate.get("skills") or [])
        if str(skill).strip() and canonical_skill_key(skill) not in current_skills
    ]
    remaining = _job_missing_requirements(
        # Re-use the selected job's guidance rather than creating a new job or
        # substituting a recommendation from a fresh retrieval.
        job_context["skills"],
        job_context["requirements"],
        candidate,
        job_context["experience_required"],
        skills_required=job_context.get("skills_required"),
        description=job_context.get("description"),
        structured_data=job_context.get("structured_data"),
        job_fields=job_context,
    )
    before_skill_gaps = classify_resume_job_skills(
        before, job_context, _resume_editor_payload(before)
    )
    scoped_after_state = await get_recommendation_resume_state(candidate_id, rec_id)
    scoped_after_resume = (
        _parse_raw_data(scoped_after_state.get("parsed_resume_json"))
        if scoped_after_state
        else _resume_editor_payload(candidate)
    )
    after_skill_gaps = classify_resume_job_skills(
        candidate, job_context, scoped_after_resume
    )
    scoped_missing_skills = [
        item["skill"]
        for item in after_skill_gaps
        if item.get("classification") in {"missing", "partially_matched"}
    ]
    before_matched = {
        canonical_skill_key(item["skill"])
        for item in before_skill_gaps
        if item.get("classification") == "matched"
    }
    newly_matched_skills = [
        item["skill"]
        for item in after_skill_gaps
        if item.get("classification") == "matched"
        and canonical_skill_key(item["skill"]) not in before_matched
    ]
    score_delta = (
        float(score) - float(previous_score)
        if score is not None and previous_score is not None
        else None
    )
    return {
        "updated": bool(update_result.get("updated")),
        "previous_match_score": previous_score,
        "match_score": float(score) if score is not None else None,
        "score_delta": score_delta,
        "changed_skills": changed_skills,
        "newly_added_skills": changed_skills,
        "changes": {"skills_added": changed_skills},
        "changes_applied": update_result.get("changed", []),
        "newly_matched_skills": newly_matched_skills,
        "match_diagnostics": refreshed_reason,
        "eligibility_warning": eligibility_warning,
        # Approved changes that could not be written into an existing section
        # of the candidate's resume. They were left out (no new section or
        # extra page is ever created) and are not part of the saved resume.
        "unplaced_change_ids": update_result.get("unplaced_change_ids") or [],
        # Saved changes taken back out of the resume at the candidate's request.
        "removed_change_ids": update_result.get("removed_change_ids") or [],
        "skill_gaps": after_skill_gaps,
        "remaining_missing_skills": scoped_missing_skills,
        "remaining_requirements": remaining["requirements"],
        # Authoritative current state for clients that keep an editor open
        # across multiple saves.
        "missing_skills": scoped_missing_skills,
        "missing_requirements": remaining["requirements"],
        "experience_requirement": remaining["experience_requirement"],
        "required_skills": _job_required_skills(
            job_context.get("skills"),
            job_context.get("skills_required"),
            job_context.get("description"),
            job_context.get("requirements"),
            job_context.get("structured_data"),
            job_context,
        ),
        "profile": profile,
        "recommendation_resume": {
            "applied_document_change_ids": (
                scoped_after_state.get("applied_document_change_ids") or []
            )
            if scoped_after_state
            else [],
            "applied_document_changes": (
                (
                    _parse_raw_data(scoped_after_state.get("parsed_resume_json")) or {}
                ).get("_applied_document_changes", [])
                if scoped_after_state
                else []
            ),
            "parsed_resume": (
                _parse_raw_data(scoped_after_state.get("parsed_resume_json"))
                if scoped_after_state
                else None
            ),
        },
        # API is already included by the frontend client base URL.  Returning
        # an API-prefixed path here produced /api/api/... and a 404.
        "resume_download_url": f"/candidate/{candidate_id}/jobs/{rec_id}/resume/download",
    }


@router.get("/candidate/{candidate_id}/tracked-jobs")
async def get_tracked_jobs(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Return only jobs the candidate has explicitly tracked."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        rows = await db.execute(
            text(f"""
                SELECT
                    cjr.id AS rec_id,
                    cjr.job_id,
                    cjr.match_score,
                    cjr.tracked_at,
                    cjr.applied_at,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.salary_range,
                    jd.employment_type,
                    jd.remote_policy,
                    jd.experience_level,
                    jd.experience_required,
                    jd.created_at,
                    jd.description,
                    jd.requirements,
                    jd.skills,
                    jd.skills_required,
                    jd.company_logo_url,
                    jd.job_url,
                    jd.opportunity_type
                FROM candidate_job_recommendations cjr
                LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.tracked_at IS NOT NULL
                  AND cjr.hidden_at IS NULL
                  AND {candidate_visible_where("jd")}
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                ORDER BY cjr.tracked_at DESC
            """),
            {"cid": candidate_id, "opportunity_type": "jobs"},
        )
        results = rows.mappings().fetchall()
    return [
        {
            "id": str(r["rec_id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "title": r["title"] or "",
            "company": r["company_name"] or "",
            "location": r["location"] or "",
            "salary": r["salary_range"] or "",
            "salary_range": r.get("salary_range") or "",
            "employment_type": r.get("employment_type") or None,
            "remote_policy": r.get("remote_policy") or None,
            "experience_level": r.get("experience_level")
            or r.get("experience_required")
            or None,
            "created_at": r.get("created_at").isoformat()
            if r.get("created_at") is not None
            and hasattr(r.get("created_at"), "isoformat")
            else r.get("created_at"),
            "description": r["description"] or "",
            "logo": r["company_logo_url"] or None,
            "skills": r.get("skills") or [],
            "skills_required": r.get("skills_required") or r.get("skills") or [],
            "job_url": r.get("job_url") or None,
            "opportunity_type": _normalize_opportunity_type(r.get("opportunity_type"))
            or "jobs",
            "match_score": float(r["match_score"])
            if r["match_score"] is not None
            else None,
            "tracked": True,
            "applied": r.get("applied_at") is not None,
        }
        for r in results
    ]


@router.get("/candidate/{candidate_id}/earlier-jobs")
async def get_earlier_jobs(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    """Matches replaced when the candidate asked Eve for better jobs.

    A free candidate sees only the ones they had unlocked, so a match that was
    locked in New jobs is never revealed here either.
    """
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    access_clause = (
        ""
        if _has_active_subscription(candidate)
        else """
                  AND EXISTS (
                      SELECT 1 FROM candidate_daily_job_access access
                      WHERE access.candidate_id = cjr.candidate_id
                        AND access.recommendation_id = cjr.id)"""
    )
    async with SessionLocal() as db:
        rows = await db.execute(
            text(f"""
                SELECT
                    cjr.id AS rec_id,
                    cjr.job_id,
                    cjr.match_score,
                    cjr.replaced_at,
                    jd.title,
                    jd.company_name,
                    jd.location,
                    jd.salary_range,
                    jd.job_url,
                    jd.company_logo_url
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_reason = 'replaced'
                  AND {candidate_visible_where("jd")}
                  {access_clause}
                ORDER BY cjr.replaced_at DESC NULLS LAST,
                         cjr.recommendation_rank ASC NULLS LAST
                LIMIT 50
            """),
            {"cid": candidate_id},
        )
        results = rows.mappings().fetchall()
    return [
        {
            "id": str(r["rec_id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "title": r["title"] or "",
            "company": r["company_name"] or "",
            "location": r["location"] or "",
            "salary": r["salary_range"] or "",
            "job_url": r["job_url"] or None,
            "logo": r["company_logo_url"] or None,
            "match_score": float(r["match_score"])
            if r["match_score"] is not None
            else None,
            "replaced_at": r["replaced_at"].isoformat() if r["replaced_at"] else None,
        }
        for r in results
    ]


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/track")
async def track_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Mark a recommendation as tracked by this candidate."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            candidate = await _get_candidate_row(candidate_id)
            context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
            if not (isinstance(context, dict) and str(context.get("job_id")) == str(rec_id)):
                raise HTTPException(status_code=404, detail="Recommendation not found.")
            async with SessionLocal() as context_db:
                await context_db.execute(text("""
                    UPDATE candidates SET raw_data = jsonb_set(
                        COALESCE(raw_data, '{}'::jsonb), '{linkedin_apply_context}',
                        (COALESCE(raw_data->'linkedin_apply_context', '{}'::jsonb)
                         || jsonb_build_object('tracked', true)), true), updated_at = now()
                    WHERE id = :cid
                """), {"cid": candidate_id})
                await context_db.commit()
            return {"status": "tracked"}
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET tracked_at = now() WHERE id "
                "= :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "tracked"}


@router.delete("/candidate/{candidate_id}/jobs/{rec_id}/track")
async def untrack_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Remove tracking for a recommendation."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            candidate = await _get_candidate_row(candidate_id)
            context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
            if not (isinstance(context, dict) and str(context.get("job_id")) == str(rec_id)):
                raise HTTPException(status_code=404, detail="Recommendation not found.")
            async with SessionLocal() as context_db:
                await context_db.execute(text("""
                    UPDATE candidates SET raw_data = jsonb_set(
                        COALESCE(raw_data, '{}'::jsonb), '{linkedin_apply_context}',
                        (COALESCE(raw_data->'linkedin_apply_context', '{}'::jsonb)
                         || jsonb_build_object('tracked', false)), true), updated_at = now()
                    WHERE id = :cid
                """), {"cid": candidate_id})
                await context_db.commit()
            return {"status": "untracked"}
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET tracked_at = NULL WHERE id "
                "= :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "untracked"}


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/view")
async def view_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Mark a recommendation as viewed by this candidate."""
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        await db.execute(
            text(
                "UPDATE candidate_job_recommendations SET viewed_at = "
                "COALESCE(viewed_at, now()) WHERE id = :rid AND candidate_id = :cid"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        await db.commit()
    return {"status": "viewed"}


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/dismiss")
async def dismiss_job(
    candidate_id: str,
    rec_id: str,
    body: JobDismissRequest | None = None,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    """Hide a recommendation (Not for me)."""
    await _get_candidate_row(candidate_id)
    hidden_reason = _clean_str(body.reason) if body else ""
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id FROM candidate_job_recommendations WHERE id = :rid AND "
                "candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        if not row.fetchone():
            candidate = await _get_candidate_row(candidate_id)
            context = _parse_raw_data(candidate.get("raw_data")).get("linkedin_apply_context")
            if not (isinstance(context, dict) and str(context.get("job_id")) == str(rec_id)):
                raise HTTPException(status_code=404, detail="Recommendation not found.")
            async with SessionLocal() as context_db:
                await context_db.execute(text("""
                    UPDATE candidates SET raw_data = jsonb_set(
                        COALESCE(raw_data, '{}'::jsonb), '{linkedin_apply_context}',
                        (COALESCE(raw_data->'linkedin_apply_context', '{}'::jsonb)
                         || jsonb_build_object('dismissed', true)), true), updated_at = now()
                    WHERE id = :cid
                """), {"cid": candidate_id})
                await context_db.commit()
            return {"status": "dismissed"}
        await db.execute(
            text("""
                UPDATE candidate_job_recommendations
                SET hidden_at = now(),
                    hidden_reason = COALESCE(:reason, hidden_reason)
                WHERE id = :rid AND candidate_id = :cid
            """),
            {"rid": rec_id, "cid": candidate_id, "reason": hidden_reason or None},
        )
        await db.commit()
    return {"status": "dismissed"}


@router.post("/candidate/{candidate_id}/jobs/{rec_id}/apply")
async def apply_job(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Record application and update its timestamps, status, agency, and role on this
    recommendation row only. Never touches candidates.job_id / agency_id / stage.
    One candidate may apply to many jobs; each row is independent.
    """
    await _get_candidate_row(candidate_id)
    async with SessionLocal() as db:
        row = await db.execute(
            text(
                "SELECT id, job_id FROM candidate_job_recommendations WHERE id = :rid "
                "AND candidate_id = :cid LIMIT 1"
            ),
            {"rid": rec_id, "cid": candidate_id},
        )
        rec = row.mappings().fetchone()
        if not rec:
            # Recruiter links carry the canonical job UUID, while this legacy
            # endpoint accepts a candidate recommendation UUID. Resolve the
            # mapping under a transaction-scoped advisory lock so concurrent
            # link clicks cannot create duplicate recommendation rows.
            try:
                uuid.UUID(rec_id)
            except (ValueError, AttributeError):
                raise HTTPException(status_code=404, detail="Recommendation not found.")
            await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"recruiter-link:{candidate_id}:{rec_id}"})
            job_row = await db.execute(text("""
                SELECT id, agency_id, title
                FROM job_descriptions
                WHERE id = CAST(:jid AS UUID) AND is_active = TRUE
                  AND LOWER(COALESCE(status, '')) IN ('active', 'open', 'published')
                  AND LOWER(COALESCE(job_status, '')) IN ('active', 'open', 'published')
                LIMIT 1
            """), {"jid": rec_id})
            job = job_row.mappings().first()
            if not job:
                raise HTTPException(status_code=404, detail="This job is no longer available.")
            existing_job_rec = await db.execute(text("""
                SELECT id, job_id FROM candidate_job_recommendations
                WHERE candidate_id = :cid AND job_id = CAST(:jid AS UUID)
                ORDER BY created_at ASC LIMIT 1
            """), {"cid": candidate_id, "jid": rec_id})
            rec = existing_job_rec.mappings().first()
            if not rec:
                new_rec_id = str(uuid.uuid4())
                await db.execute(text("""
                    INSERT INTO candidate_job_recommendations
                        (id, candidate_id, job_id, match_score, recommendation_rank,
                         match_reason, created_at, generated_at)
                    VALUES (:rid, :cid, CAST(:jid AS UUID), NULL, NULL,
                            CAST(:reason AS jsonb), now(), now())
                """), {"rid": new_rec_id, "cid": candidate_id, "jid": rec_id,
                       "reason": json.dumps({"type": "recruiter_link"})})
                rec = {"id": new_rec_id, "job_id": rec_id}
        if not rec:
            raise HTTPException(status_code=404, detail="Recommendation not found.")

        rec_id = str(rec["id"])
        # Fetch agency_id and title from the job — never from the candidate row
        job_agency_id = None
        job_role = None
        if rec["job_id"]:
            jd_row = await db.execute(
                text(
                    "SELECT agency_id, title FROM job_descriptions WHERE id = :jid LIMIT "
                    "1"
                ),
                {"jid": str(rec["job_id"])},
            )
            jd = jd_row.mappings().fetchone()
            if jd:
                job_agency_id = str(jd["agency_id"]) if jd["agency_id"] else None
                job_role = jd["title"]

        await db.execute(
            text("""
                UPDATE candidate_job_recommendations
                SET applied_at  = COALESCE(applied_at, now()),
                    tracked_at  = COALESCE(tracked_at, now()),
                    status      = 'applied',
                    agency_id   = COALESCE(agency_id, :agency_id),
                    job_role    = COALESCE(job_role, :job_role),
                    updated_at  = now()
                WHERE id = :rid AND candidate_id = :cid
            """),
            {
                "rid": rec_id,
                "cid": candidate_id,
                "agency_id": job_agency_id,
                "job_role": job_role,
            },
        )
        await db.commit()
    return {"status": "applied"}
