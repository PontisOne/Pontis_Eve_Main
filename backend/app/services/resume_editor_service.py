from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ResumeEditorDependencies:
    parse_raw_data: Callable[[Any], dict]
    merge_skills: Callable[..., list]
    merge_work_experience: Callable[..., list]
    merge_education: Callable[..., list]
    candidate_certification_sources: Callable[..., list]
    merge_certifications: Callable[..., list]
    merge_projects: Callable[..., list]
    normalize_skills: Callable[..., list]
    normalize_certifications: Callable[..., list]
    normalize_projects: Callable[..., list]
    get_candidate_row: Callable[..., Any]
    build_candidate_profile_pdf: Callable[..., bytes]
    candidate_storage_dir: Callable[..., Any]
    session_local: Callable[..., Any]
    profile_cache: Callable[..., Any]
    http_exception: Callable[..., Exception]
    candidate_certification_display_sources: Callable[..., list] | None = None

def _resume_editor_pdf_profile(values: dict, raw_data: dict) -> dict:
    """Build the PDF input directly from the canonical Resume Editor save values."""
    return {
        "name": values.get("name", ""),
        "email": values.get("email", ""),
        "phone": values.get("phone", ""),
        "location": values.get("location", ""),
        "headline": values.get("headline", ""),
        "bio": values.get("bio", ""),
        "keySkills": values.get("skills", []),
        "work_experience": values.get("work_experience", []),
        "education": values.get("education", []),
        "certifications": values.get("certifications", []),
        "projects": values.get("projects", []),
        "raw_data": raw_data,
    }

def _resume_editor_payload(
    candidate: dict, dependencies: ResumeEditorDependencies
) -> dict:
    """The editable representation of the candidate's uploaded resume.

    parsed_resume_json is the persisted parse of the uploaded file.  The
    canonical columns are used as fallbacks for older resumes that predate a
    particular parser field, so this endpoint never invents a second profile.
    """
    _parse_raw_data = dependencies.parse_raw_data
    _merge_skills = dependencies.merge_skills
    _merge_work_experience = dependencies.merge_work_experience
    _merge_education = dependencies.merge_education
    _merge_projects = dependencies.merge_projects
    _candidate_certification_sources = (
        dependencies.candidate_certification_display_sources
        or dependencies.candidate_certification_sources
    )
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))

    def value(resume_key: str, candidate_key: str, default=""):
        return (
            candidate.get(candidate_key)
            if candidate.get(candidate_key) not in (None, "")
            else parsed.get(resume_key, default)
        )

    skills = _merge_skills(
        _merge_skills(candidate.get("skills") or [], raw.get("skills") or []),
        parsed.get("skills") or [],
    )
    work_experience = _merge_work_experience(
        _merge_work_experience(
            candidate.get("work_experience") or [], raw.get("work_experience") or []
        ),
        parsed.get("work_experience") or [],
    )
    education = _merge_education(
        _merge_education(candidate.get("education") or [], raw.get("education") or []),
        parsed.get("education") or [],
    )
    certifications = _candidate_certification_sources(candidate)
    projects = _merge_projects(
        _merge_projects(candidate.get("projects") or [], raw.get("projects") or []),
        parsed.get("projects") or [],
    )
    return {
        "name": value("name", "name"),
        "email": value("email", "email"),
        "phone": value("phone", "phone"),
        "location": value("location", "location"),
        "headline": value("headline", "current_role"),
        "bio": value("bio", "summary") or value("summary", "summary"),
        # Skills have historically been enriched after the resume was parsed
        # (chat, voice intake, etc.).  The editable document must therefore
        # start with the union, not let an old parse hide canonical skills.
        "skills": skills,
        "work_experience": work_experience,
        "education": education,
        "certifications": certifications,
        "projects": projects,
        "experience_years": value("experience_years", "experience_years", None),
    }

async def _save_resume_editor_updates(
    candidate_id: str, updates: dict, dependencies: ResumeEditorDependencies
) -> dict:
    """Synchronize one edited resume into the canonical Eve profile.

    The same values are persisted to parsed_resume_json. Skills are merged
    with the canonical list so an older parsed-resume snapshot cannot erase
    skills added elsewhere in the Eve profile.
    """
    _parse_raw_data = dependencies.parse_raw_data
    _merge_skills = dependencies.merge_skills
    _merge_work_experience = dependencies.merge_work_experience
    _merge_education = dependencies.merge_education
    _merge_certifications = dependencies.merge_certifications
    _merge_projects = dependencies.merge_projects
    _normalize_skills = dependencies.normalize_skills
    _normalize_certifications = dependencies.normalize_certifications
    _normalize_projects = dependencies.normalize_projects
    _build_candidate_profile_pdf = dependencies.build_candidate_profile_pdf
    _candidate_storage_dir = dependencies.candidate_storage_dir
    _get_candidate_row = dependencies.get_candidate_row
    profile_cache = dependencies.profile_cache()
    HTTPException = dependencies.http_exception
    if not isinstance(updates, dict):
        return {"updated": False, "changed": []}
    candidate = await _get_candidate_row(candidate_id)
    editable = {
        "name",
        "email",
        "phone",
        "location",
        "headline",
        "bio",
        "skills",
        "work_experience",
        "education",
        "certifications",
        "projects",
        "experience_years",
    }
    supplied = {key: value for key, value in updates.items() if key in editable}
    if not supplied:
        raise HTTPException(status_code=422, detail="No resume changes were provided.")
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    existing_values = _resume_editor_payload(candidate, dependencies)
    next_values = dict(existing_values)
    next_values.update(supplied)
    for field in ("name", "email", "phone", "location", "headline", "bio"):
        next_values[field] = str(next_values.get(field) or "").strip()
    # Partial/stale editor payloads may contain null for untouched collections
    # (notably the missing-skills Save Changes flow).  Null is not a deletion
    # command; retain the complete current profile before validating/merging.
    for field in (
        "skills",
        "work_experience",
        "education",
        "certifications",
        "projects",
    ):
        if next_values.get(field) is None:
            next_values[field] = existing_values[field]
        if not isinstance(next_values.get(field), list):
            raise HTTPException(status_code=422, detail=f"{field} must be a list.")
    # Resume Editor payloads are partial or stale snapshots by design. Empty
    # collections are not deletion commands, and all supplied collections are
    # additive merges with the complete current canonical profile.
    for field, merger in (
        ("skills", _merge_skills),
        ("work_experience", _merge_work_experience),
        ("education", _merge_education),
        ("projects", _merge_projects),
    ):
        if field in supplied and supplied[field]:
            # The editor's skills list is an authoritative replacement.  A
            # stale legacy skills column must not be resurrected when the
            # editor intentionally omitted those entries.  Other collections
            # remain additive for backward-compatible partial editor payloads.
            if field == "skills":
                next_values[field] = merger([], supplied[field])
            else:
                next_values[field] = merger(existing_values[field], supplied[field])
        else:
            next_values[field] = existing_values[field]
    if "certifications" in supplied and supplied["certifications"]:
        next_values["certifications"] = _merge_certifications(
            existing_values["certifications"], supplied["certifications"]
        )
    else:
        next_values["certifications"] = existing_values["certifications"]
    next_values["skills"] = _normalize_skills(
        next_values["skills"], certifications=next_values["certifications"]
    )
    next_values["certifications"] = _normalize_certifications(
        next_values["certifications"]
    )
    next_values["projects"] = _normalize_projects(next_values["projects"])
    try:
        next_values["experience_years"] = (
            float(next_values["experience_years"])
            if next_values["experience_years"] not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422, detail="experience_years must be numeric."
        ) from None
    parsed.update(
        {
            "name": next_values["name"],
            "email": next_values["email"],
            "phone": next_values["phone"],
            "location": next_values["location"],
            "headline": next_values["headline"],
            "current_role": next_values["headline"],
            "bio": next_values["bio"],
            "summary": next_values["bio"],
            "skills": next_values["skills"],
            "work_experience": next_values["work_experience"],
            "education": next_values["education"],
            "certifications": next_values["certifications"],
            "projects": next_values["projects"],
            "experience_years": next_values["experience_years"],
        }
    )
    raw["certifications"] = _merge_certifications(
        raw.get("certifications"), next_values["certifications"]
    )
    raw["projects"] = _merge_projects(raw.get("projects"), next_values["projects"])
    raw["skills"] = _normalize_skills(
        [raw.get("skills") or [], next_values["skills"]],
        certifications=raw["certifications"],
    )
    raw["work_experience"] = _merge_work_experience(
        raw.get("work_experience"), next_values["work_experience"]
    )
    raw["education"] = _merge_education(raw.get("education"), next_values["education"])
    # Persist the generated bytes through the same candidate-owned resume
    # store used by uploads and replacements.  The database record is updated
    # only after the complete file has been atomically installed.
    pdf_bytes = _build_candidate_profile_pdf(
        _resume_editor_pdf_profile(next_values, raw)
    )
    resume_dir = _candidate_storage_dir(candidate_id) / "resume"
    resume_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4()}.pdf"
    updated_resume_path = (resume_dir / stored_name).resolve()
    temporary_path = updated_resume_path.with_name(
        f".{stored_name}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary_path.write_bytes(pdf_bytes)
        os.replace(temporary_path, updated_resume_path)
    except Exception as exc:
        temporary_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500, detail="Could not save the updated resume document."
        ) from exc
    raw["updated_resume_file_path"] = str(updated_resume_path)
    changed = [
        key for key in supplied if next_values.get(key) != existing_values.get(key)
    ]
    logger.info(
        (
            "[profile-integrity] candidate=%s source=resume_editor changed=%s "
            "added_only=true"
        ),
        candidate_id,
        changed,
    )
    source_filename = f"updated_resume_{uuid.uuid4().hex[:8]}.pdf"
    fingerprint = hashlib.sha256(pdf_bytes).hexdigest()
    try:
        async with dependencies.session_local() as db:
            try:
                await db.execute(
                    text(
                        "\n                UPDATE candidates SET name=:name, e"
                        "mail=:emai"
                        "l, phone=:phone, location=:location,\n               "
                        '   "curren'
                        't_role"=:headline, summary=:bio, skills=CAST(:skills AS json),'
                        "\n                  work_experience=CAST(:work_experi"
                        "ence AS js"
                        "on), education=CAST(:education AS json),\n           "
                        "       exp"
                        "erience_years=:experience_years, raw_data=CAST(:raw_data AS js"
                        "onb),\n                  parsed_resume_json=CAST(:par"
                        "sed_resume"
                        "_json AS jsonb), resume_file_path=:resume_file_path,"
                        "\n         "
                        "         updated_at=now(), updated_by_source='resume"
                        "_editor'\n "
                        "               WHERE id=:cid\n                "
                    ),
                    {
                        **next_values,
                        "skills": json.dumps(next_values["skills"]),
                        "work_experience": json.dumps(next_values["work_experience"]),
                        "education": json.dumps(next_values["education"]),
                        "raw_data": json.dumps(raw),
                        "parsed_resume_json": json.dumps(parsed),
                        "resume_file_path": stored_name,
                        "cid": candidate_id,
                    },
                )
                existing_resume = await db.execute(
                    text(
                        "SELECT id FROM internal_candidate_resumes WHERE cand"
                        "idate_id=:cid "
                        "LIMIT 1"
                    ),
                    {"cid": candidate_id},
                )
                if existing_resume.fetchone():
                    await db.execute(
                        text(
                            "\n                    UPDATE internal_candidate_resumes"
                            " SET source_filename=:filename, source_path=:path,\n   "
                            "                   resume_fingerprint=:fingerprint, up"
                            "dated_at=now() WHERE candidate_id=:cid\n               "
                            "     "
                        ),
                        {
                            "filename": source_filename,
                            "path": stored_name,
                            "fingerprint": fingerprint,
                            "cid": candidate_id,
                        },
                    )
                else:
                    await db.execute(
                        text(
                            "\n                    INSERT INTO internal_candidate_re"
                            "sumes\n                      (id, candidate_id, source_"
                            "filename, source_path, resume_fingerprint, created_at,"
                            " updated_at)\n                    VALUES (:id, :cid, :f"
                            "ilename, :path, :fingerprint, now(), now())\n          "
                            "          "
                        ),
                        {
                            "id": str(uuid.uuid4()),
                            "cid": candidate_id,
                            "filename": source_filename,
                            "path": stored_name,
                            "fingerprint": fingerprint,
                        },
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    except Exception:
        # A failed metadata transaction must not leave a selectable resume.
        updated_resume_path.unlink(missing_ok=True)
        raise
    await profile_cache.invalidate(candidate_id)
    return {"updated": bool(changed), "changed": changed}


def resume_editor_pdf_profile(values: dict, raw_data: dict) -> dict:
    return _resume_editor_pdf_profile(values, raw_data)


def resume_editor_payload(
    candidate: dict, dependencies: ResumeEditorDependencies
) -> dict:
    return _resume_editor_payload(candidate, dependencies)


async def save_resume_editor_updates(
    candidate_id: str, updates: dict, dependencies: ResumeEditorDependencies
) -> dict:
    return await _save_resume_editor_updates(candidate_id, updates, dependencies)



