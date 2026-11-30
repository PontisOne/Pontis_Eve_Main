"""Dependency contract for shared candidate persistence.

The service owns the shared candidate upsert implementation.  Runtime
collaborators are injected so the service remains independent of ``server.py``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from sqlalchemy import text


@dataclass(frozen=True)
class CandidatePersistenceDependencies:
    """Runtime collaborators required by the shared candidate upsert.

    Required collaborators are deliberately callbacks so this service does
    not import ``server.py`` or any API module.  The persistence implementation
    owns the SQL transaction; callers supply the session factory and pure
    profile/file helpers.  ``associate_telemetry`` is optional because older
    installations may not enable LLM telemetry.
    """

    session_local: Callable[..., Any]
    documents_dir: Callable[[], Path]
    profile_cache: Callable[[], Any]
    normalize_certifications: Callable[[Any], list[str]]
    normalize_skills: Callable[..., list]
    normalize_resume_opportunity_type: Callable[[Any], str]
    candidate_certification_sources: Callable[..., list[str]]
    merge_projects: Callable[..., list]
    projects_explicitly_named_in_work_experience: Callable[[Any], list]
    normalize_profile_text: Callable[[Any], str]
    append_demonstrated_skill_evidence: Callable[..., dict]
    merge_resume_into_existing_profile: Callable[[dict, dict], dict]
    is_actual_job_role: Callable[[Any], bool]
    resolve_google_identity: Callable[..., Awaitable[tuple[str, bool]]]
    logger: Any
    associate_telemetry: Callable[..., Awaitable[None]] | None = None
    http_exception_type: type[Exception] = Exception


@dataclass(frozen=True)
class EmploymentGapSeedDependencies:
    session_local: Callable[..., Any]
    detect_employment_gap: Callable[[dict], dict | None]
    parse_raw_data: Callable[[Any], dict]
    normalize_profile_key: Callable[[Any], str]
    profile_cache: Callable[[], Any]
    logger: Any


async def seed_employment_gaps_after_parse(
    candidate_id: str, parsed: dict, dependencies: EmploymentGapSeedDependencies
) -> None:
    """Persist newly detected resume gaps as unanswered intake records."""
    profile_for_gap = {
        "experience": [
            {key: work.get(key, "") for key in ("title", "company", "start_date", "end_date")}
            for work in (parsed.get("work_experience") or [])
        ]
    }
    gap = dependencies.detect_employment_gap(profile_for_gap)
    if not gap:
        return
    try:
        async with dependencies.session_local() as db:
            result = await db.execute(
                text("SELECT raw_data FROM candidates WHERE id = :cid LIMIT 1"),
                {"cid": candidate_id},
            )
            row = result.fetchone()
        if not row:
            return
        raw_data = dependencies.parse_raw_data(row[0])
        voice_intake = dependencies.parse_raw_data(raw_data.get("voice_intake"))
        existing_gaps = voice_intake.get("employment_gaps") or []
        if any(
            dependencies.normalize_profile_key(item.get("gap_key"))
            == dependencies.normalize_profile_key(gap["gap_key"])
            for item in existing_gaps if isinstance(item, dict)
        ):
            return
        existing_gaps.append({**gap, "status": "unanswered"})
        voice_intake["employment_gaps"] = existing_gaps
        raw_data["voice_intake"] = voice_intake
        async with dependencies.session_local() as db:
            await db.execute(
                text("UPDATE candidates SET raw_data = CAST(:rd AS jsonb), updated_at = now() WHERE id = :cid"),
                {"rd": json.dumps(raw_data), "cid": candidate_id},
            )
            await db.commit()
        await dependencies.profile_cache().invalidate(candidate_id)
        dependencies.logger.info("[gap-seed] seeded unanswered gap for candidate %s", candidate_id)
    except Exception as exc:
        dependencies.logger.warning("[gap-seed] failed for candidate %s: %s", candidate_id, exc)


class CandidatePersistenceService(Protocol):
    async def upsert_candidate(
        self,
        parsed: dict,
        fingerprint: str,
        file_bytes: bytes,
        original_filename: str,
        *,
        resume_text: str = "",
        existing_id: str | None = None,
        force_new: bool = False,
        telemetry_request_id: str | None = None,
        google_identity: tuple[str, str] | None = None,
        dependencies: CandidatePersistenceDependencies,
    ) -> str:
        """Create or update a candidate and return its candidate UUID.

        Identity precedence and side effects are intentionally documented by
        the existing implementation and must remain unchanged when it is
        moved: explicit ``existing_id``, email match, fingerprint match, then
        a new UUID; resume storage precedes metadata persistence; the caller's
        transaction commits before cache invalidation.
        """
        ...

async def upsert_candidate(
    parsed: dict,
    fingerprint: str,
    file_bytes: bytes,
    original_filename: str,
    resume_text: str = "",
    existing_id: str | None = None,
    force_new: bool = False,
    telemetry_request_id: str | None = None,
    google_identity: tuple[str, str] | None = None,
    dependencies: CandidatePersistenceDependencies = None,
) -> str:
    """
    Create or update a candidate record.
    Identity: existing_id (re-upload) > email match > fingerprint > new record.
    When force_new=True (new-candidate onboarding), always insert a fresh record.
    Returns the candidate UUID.
    """
    if dependencies is None:
        raise ValueError("Candidate persistence dependencies are required")
    SessionLocal = dependencies.session_local
    DOCS_DIR = dependencies.documents_dir()
    profile_cache = dependencies.profile_cache()
    _normalize_certifications = dependencies.normalize_certifications
    _normalize_skills = dependencies.normalize_skills
    _resume_candidate_opportunity_type = dependencies.normalize_resume_opportunity_type
    _candidate_certification_sources = dependencies.candidate_certification_sources
    _merge_projects = dependencies.merge_projects
    _projects_explicitly_named_in_work_experience = dependencies.projects_explicitly_named_in_work_experience
    _normalize_profile_text = dependencies.normalize_profile_text
    _append_demonstrated_skill_evidence = dependencies.append_demonstrated_skill_evidence
    _merge_resume_into_existing_profile = dependencies.merge_resume_into_existing_profile
    _is_actual_job_role = dependencies.is_actual_job_role
    _create_google_identity_or_resolve_winner = dependencies.resolve_google_identity
    associate_candidate_in_transaction = dependencies.associate_telemetry
    HTTPException = dependencies.http_exception_type
    logger = dependencies.logger

    normalized_certs = _normalize_certifications(parsed.get("certifications") or [])
    normalized_skills = _normalize_skills(
        parsed.get("skills") or [], certifications=normalized_certs
    )
    parsed = dict(parsed)
    # Candidate storage uses the legacy constraint values (``jobs``/``intern``).
    # Normalize the parser output before either persisting the parsed snapshot
    # or inserting a new candidate, so an omitted/blank preference is safe.
    parsed["opportunity_type"] = _resume_candidate_opportunity_type(
        parsed.get("opportunity_type")
    )
    parsed["skills"] = normalized_skills
    parsed["certifications"] = normalized_certs
    skills_json = json.dumps(normalized_skills)
    work_exp_json = json.dumps(parsed.get("work_experience") or [])
    edu_json = json.dumps(parsed.get("education") or [])

    logger.info(
        "[parse-resume] incoming existing_id=%s force_new=%s email=%s fingerprint=%s",
        existing_id,
        force_new,
        parsed.get("email"),
        fingerprint[:12],
    )

    async with SessionLocal() as db:
        cid = None

        if not force_new:
            # 1. Prefer explicit existing_id (resume replace flow)
            if existing_id:
                r = await db.execute(
                    text("SELECT id FROM candidates WHERE id = :cid LIMIT 1"),
                    {"cid": existing_id},
                )
                if r.fetchone():
                    cid = existing_id
                    logger.info("[parse-resume] matched by existing_id=%s", cid)

            # 2. Match by email to avoid duplicates
            if not cid and parsed.get("email"):
                r = await db.execute(
                    text("SELECT id FROM candidates WHERE email = :email LIMIT 1"),
                    {"email": parsed["email"]},
                )
                row = r.fetchone()
                if row:
                    cid = str(row[0])
                    logger.info(
                        "[parse-resume] matched by email -> candidate_id=%s", cid
                    )

            # 3. Check fingerprint (same file re-uploaded)
            if not cid:
                r = await db.execute(
                    text(
                        "SELECT candidate_id FROM internal_candidate_resumes WHERE "
                        "resume_fingerprint = :fp LIMIT 1"
                    ),
                    {"fp": fingerprint},
                )
                row = r.fetchone()
                if row:
                    cid = str(row[0])
                    logger.info(
                        "[parse-resume] matched by fingerprint -> candidate_id=%s", cid
                    )
        else:
            logger.info(
                "[parse-resume] force_new=True â€” skipping email/fingerp"
                "rint lookup, will insert new record"
            )

        logger.info(
            "[parse-resume] existing candidate found=%s candidate_id=%s",
            cid is not None,
            cid,
        )

        # Store resume file first so we have the path for DB writes
        dest_dir = DOCS_DIR / cid if cid else DOCS_DIR / "tmp"
        # We need cid before storing; for new records generate it now
        if not cid:
            cid = str(uuid.uuid4())
            logger.info("[parse-resume] inserting new candidate_id=%s", cid)

        dest_dir = DOCS_DIR / cid / "resume"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4()}.pdf"
        dest_path = dest_dir / stored_name
        dest_path.write_bytes(file_bytes)

        if (
            cid
            and await db.execute(
                text("SELECT 1 FROM candidates WHERE id = :cid LIMIT 1"), {"cid": cid}
            )
            and (
                await db.execute(
                    text("SELECT 1 FROM candidates WHERE id = :cid LIMIT 1"),
                    {"cid": cid},
                )
            ).fetchone()
        ):
            # Preserve voice-derived raw_data when updating via resume
            existing_raw = await db.execute(
                text("SELECT raw_data FROM candidates WHERE id = :cid LIMIT 1"),
                {"cid": cid},
            )
            existing_raw_row = existing_raw.fetchone()
            existing_raw_data = {}
            if existing_raw_row and existing_raw_row[0]:
                try:
                    existing_raw_data = (
                        existing_raw_row[0]
                        if isinstance(existing_raw_row[0], dict)
                        else json.loads(existing_raw_row[0])
                    )
                except Exception:
                    existing_raw_data = {}
            existing_raw_data["certifications"] = _candidate_certification_sources(
                {
                    "raw_data": existing_raw_data,
                    "parsed_resume_json": parsed,
                }
            )
            existing_raw_data["projects"] = _merge_projects(
                existing_raw_data.get("projects"),
                [
                    *(parsed.get("projects") or []),
                    *_projects_explicitly_named_in_work_experience(
                        parsed.get("work_experience")
                    ),
                ],
            )
            resume_evidence_text = "\n".join(
                _normalize_profile_text(item.get("description") or item.get("summary"))
                for item in (parsed.get("work_experience") or [])
                if isinstance(item, dict)
            )
            existing_raw_data = _append_demonstrated_skill_evidence(
                existing_raw_data, normalized_skills, resume_evidence_text, "resume"
            )

            # UPDATE existing candidate â€” merge resume into existing profile.
            # Identity (name, email, phone) is always preserved from the DB.
            # All other fields are merged/enriched rather than replaced.
            identity_result = await db.execute(
                text("SELECT name, email FROM candidates WHERE id = :cid LIMIT 1"),
                {"cid": cid},
            )
            identity_row = identity_result.fetchone()
            existing_row_result = await db.execute(
                text(
                    "SELECT name, email, phone, current_role, current_compa"
                    "ny, location, "
                    "summary, skills, work_experience, education, experienc"
                    "e_years FROM "
                    "candidates WHERE id = :cid LIMIT 1"
                ),
                {"cid": cid},
            )
            existing_row = existing_row_result.fetchone()
            if existing_row:
                existing_dict = {
                    "name": (
                        identity_row[0] if identity_row else existing_row[0]
                    )
                    or "",
                    "email": (
                        identity_row[1] if identity_row else existing_row[1]
                    )
                    or "",
                    "phone": existing_row[2] or "",
                    "current_role": existing_row[3] or "",
                    "current_company": existing_row[4] or "",
                    "location": existing_row[5] or "",
                    "summary": existing_row[6] or "",
                    "skills": existing_row[7]
                    if isinstance(existing_row[7], list)
                    else (json.loads(existing_row[7]) if existing_row[7] else []),
                    "work_experience": existing_row[8]
                    if isinstance(existing_row[8], list)
                    else (json.loads(existing_row[8]) if existing_row[8] else []),
                    "education": existing_row[9]
                    if isinstance(existing_row[9], list)
                    else (json.loads(existing_row[9]) if existing_row[9] else []),
                    "experience_years": existing_row[10],
                    "raw_data": existing_raw_data,
                }
            else:
                existing_dict = {
                    "name": identity_row[0] if identity_row else "",
                    "email": identity_row[1] if identity_row else "",
                    "phone": "",
                    "raw_data": existing_raw_data,
                }
            merged = _merge_resume_into_existing_profile(existing_dict, parsed)
            merged_skills = _normalize_skills(
                merged.get("skills") or [],
                certifications=existing_raw_data.get("certifications") or [],
            )
            merged_work_exp = merged.get("work_experience") or []
            merged_edu = merged.get("education") or []
            existing_raw_data["certifications"] = _candidate_certification_sources(
                {"raw_data": existing_raw_data, "parsed_resume_json": parsed}
            )
            await db.execute(
                text(
                    "\n                    UPDATE candidates SET\n                   "
                    "     name = :name, email = :email, phone = :phone,\n           "
                    '             "current_role" = :current_role, current_company ='
                    " :current_company,\n                        location = :locatio"
                    "n, summary = :summary,\n                        skills = CAST(:"
                    "skills AS json), work_experience = CAST(:work_experience AS js"
                    "on),\n                        education = CAST(:education AS js"
                    "on),\n                        experience_years = :exp_years,\n  "
                    "                      raw_data = CAST(:raw_data AS jsonb),\n   "
                    "                     resume_file_path = :resume_file_path,\n   "
                    "                     resume_text = :resume_text,\n             "
                    "           resume_received_at = now(),\n                       "
                    " parsed_resume_json = CAST(:parsed_resume_json AS jsonb),\n    "
                    "                    parsed_resume_text = :parsed_resume_text,\n"
                    "                        parsing_status = 'completed',\n        "
                    "                updated_at = now(), updated_by_source = 'eve'\n"
                    "                    WHERE id = :cid\n                "
                ),
                {
                    "name": merged["name"],
                    "email": merged["email"],
                    "phone": merged["phone"],
                    "current_role": merged.get("current_role") or "",
                    "current_company": merged.get("current_company") or "",
                    "location": merged.get("location") or "",
                    "summary": merged.get("summary") or "",
                    "skills": json.dumps(merged_skills),
                    "work_experience": json.dumps(merged_work_exp),
                    "education": json.dumps(merged_edu),
                    "exp_years": merged.get("experience_years"),
                    "raw_data": json.dumps(existing_raw_data),
                    "resume_file_path": stored_name,
                    "resume_text": resume_text,
                    "parsed_resume_json": json.dumps(parsed),
                    "parsed_resume_text": resume_text,
                    "cid": cid,
                },
            )
        else:
            # INSERT new candidate with all resume fields
            await db.execute(
                text(
                    "\n                    INSERT INTO candidates\n              "
                    '          (id, name, email, phone, "current_role", current'
                    "_company,\n                         location, summary, skil"
                    "ls, work_experience, education,\n                         e"
                    "xperience_years, source, created_by_source, updated_by_sou"
                    "rce,\n                         parsing_status, resume_file_"
                    "path, resume_text, resume_received_at, raw_data,\n         "
                    "                parsed_resume_json, parsed_resume_text, op"
                    "portunity_type,\n                         created_at, updat"
                    "ed_at)\n                    VALUES\n                        "
                    "(:cid, :name, :email, :phone, :current_role, :current_comp"
                    "any,\n                         :location, :summary, CAST(:s"
                    "kills AS json), CAST(:work_experience AS json), CAST(:educ"
                    "ation AS json),\n                         :exp_years, 'eve'"
                    ", 'eve', 'eve',\n                         'completed', :res"
                    "ume_file_path, :resume_text, now(), CAST(:raw_data AS json"
                    "b),\n                         CAST(:parsed_resume_json AS j"
                    "sonb), :parsed_resume_text, :opportunity_type,\n           "
                    "              now(), now())\n                "
                ),
                {
                    "cid": cid,
                    "name": parsed.get("name", ""),
                    "email": parsed.get("email", ""),
                    "phone": parsed.get("phone", ""),
                    "current_role": (
                        parsed.get("current_role")
                        or (
                            parsed.get("headline", "")
                            if _is_actual_job_role(parsed.get("headline"))
                            else ""
                        )
                    ),
                    "current_company": parsed.get("current_company", ""),
                    "location": parsed.get("location", ""),
                    "summary": parsed.get("bio") or parsed.get("summary", ""),
                    "skills": skills_json,
                    "work_experience": work_exp_json,
                    "education": edu_json,
                    "exp_years": parsed.get("experience_years"),
                    "resume_file_path": stored_name,
                    "resume_text": resume_text,
                    "raw_data": json.dumps(
                        _append_demonstrated_skill_evidence(
                            {
                                "certifications": _candidate_certification_sources(
                                    {"parsed_resume_json": parsed}
                                ),
                                "projects": _merge_projects(
                                    parsed.get("projects"),
                                    _projects_explicitly_named_in_work_experience(
                                        parsed.get("work_experience")
                                    ),
                                ),
                            },
                            normalized_skills,
                            "\n".join(
                                _normalize_profile_text(
                                    item.get("description") or item.get("summary")
                                )
                                for item in (parsed.get("work_experience") or [])
                                if isinstance(item, dict)
                            ),
                            "resume",
                        )
                    ),
                    "parsed_resume_json": json.dumps(parsed),
                    "parsed_resume_text": resume_text,
                    "opportunity_type": parsed["opportunity_type"],
                },
            )

        # Upsert internal_candidate_resumes
        r = await db.execute(
            text(
                "SELECT id FROM internal_candidate_resumes WHERE candidate_id = :cid "
                "LIMIT 1"
            ),
            {"cid": cid},
        )
        if r.fetchone():
            await db.execute(
                text(
                    "\n                    UPDATE internal_candidate_resumes SET\n   "
                    "                     source_filename = :fn, source_path = :sp,"
                    "\n                        resume_fingerprint = :fp, updated_at "
                    "= now()\n                    WHERE candidate_id = :cid\n        "
                    "        "
                ),
                {
                    "fn": original_filename,
                    "sp": stored_name,
                    "fp": fingerprint,
                    "cid": cid,
                },
            )
        else:
            await db.execute(
                text(
                    "\n                    INSERT INTO internal_candidate_resumes\n  "
                    "                      (id, candidate_id, source_filename, sour"
                    "ce_path, resume_fingerprint, created_at, updated_at)\n         "
                    "           VALUES (:id, :cid, :fn, :sp, :fp, now(), now())\n   "
                    "             "
                ),
                {
                    "id": str(uuid.uuid4()),
                    "cid": cid,
                    "fn": original_filename,
                    "sp": stored_name,
                    "fp": fingerprint,
                },
            )

        # Link the opaque LLM request before this transaction commits, so a
        # successful onboarding cannot lose attribution during process exit.
        # The helper isolates its own failure in a savepoint and logs safely.
        if telemetry_request_id and dependencies.associate_telemetry:
            await dependencies.associate_telemetry(db, telemetry_request_id, cid)

        if google_identity:
            google_subject, verified_email = google_identity
            try:
                (
                    resolved_candidate_id,
                    identity_created,
                ) = await _create_google_identity_or_resolve_winner(
                    db,
                    candidate_id=cid,
                    subject=google_subject,
                    verified_email=verified_email,
                )
            except HTTPException:
                await asyncio.to_thread(shutil.rmtree, DOCS_DIR / cid, True)
                raise
            if not identity_created:
                await asyncio.to_thread(shutil.rmtree, DOCS_DIR / cid, True)
                return resolved_candidate_id

        await db.commit()

    await profile_cache.invalidate(cid)
    logger.info("[parse-resume] final candidate_id returned=%s", cid)
    return cid


# ---------- Semantic matching helper ----------

