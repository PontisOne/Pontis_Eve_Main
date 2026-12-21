"""Behavior-preserving candidate profile workflows.

Runtime collaborators are supplied by application composition. The moved
functions retain their existing SQL, ordering, locking and error behavior.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path


_MOVED_NAMES = ["_merge_resume_into_existing_profile","_upsert_candidate","_apply_profile_updates","_apply_profile_updates_in_transaction","_normalize_certifications","_normalize_skills","_merge_skills","_merge_work_experience","_merge_projects","_normalize_projects","_projects_explicitly_named_in_work_experience","_merge_education","_merge_voice_into_profile","_normalize_preferred_roles","_normalize_preference_list","_normalize_employment_types","_upsert_candidate_preferences"]


def configure_dependencies(namespace: dict[str, object]) -> None:
    moved = {name: globals()[name] for name in _MOVED_NAMES}
    globals().update(namespace)
    globals().update(moved)


def _merge_resume_into_existing_profile(existing: dict, parsed: dict) -> dict:
    """
    Merge a freshly-parsed resume into an existing candidate profile.

    Rules:
    - Identity (name, email, phone) is ALWAYS taken from the existing DB row.
      The parsed resume values are ignored for these three fields.
    - Scalar profile fields (current_role, current_company, location, summary,
      experience_years) are updated from the new resume only when the existing
      value is empty/None.
    - List fields (skills, work_experience, education) are merged/enriched
      using the existing merge helpers — no duplicates, existing data preserved.
    """
    merged = dict(existing)
    parsed = _sanitize_profile_field_mapping(parsed)

    # A legacy extractor may have persisted a date range in location or a
    # technology in current_role. Treat only those invalid values as absent so
    # a subsequent valid resume value can repair the profile without a manual
    # database edit. Valid existing profile data remains authoritative.
    if merged.get("current_role") and not _is_actual_job_role(
        merged.get("current_role")
    ):
        merged["current_role"] = ""
    if merged.get("location") and not _is_actual_location(merged.get("location")):
        merged["location"] = ""

    # Keep authentication, resume and manually selected names separate.
    parsed_name = parsed.get("name")
    if isinstance(parsed_name, str):
        parsed_name = parsed_name.strip()
    if not parsed_name or parsed_name.casefold() in {"unknown", "candidate", "n/a", "na"}:
        parsed_name = ""
    merged["auth_name"] = existing.get("auth_name")
    merged["resume_name"] = existing.get("resume_name")
    merged["display_name"] = existing.get("display_name") or existing.get("name") or ""
    merged["display_name_source"] = existing.get("display_name_source") or "legacy"
    if parsed_name:
        merged["resume_name"] = parsed_name
        if merged["display_name_source"] != "manual":
            merged["display_name"] = parsed_name
            merged["display_name_source"] = "resume"
    merged["name"] = merged["display_name"]
    merged["email"] = existing.get("email") or ""
    merged["phone"] = existing.get("phone") or parsed.get("phone") or ""

    # Scalar enrichment: only fill if currently empty
    for field, parsed_key in (
        ("current_role", "current_role"),
        ("current_role", "headline"),
        ("current_company", "current_company"),
        ("location", "location"),
        ("summary", "bio"),
        ("summary", "summary"),
    ):
        if (
            field == "current_role"
            and parsed_key == "headline"
            and not _is_actual_job_role(parsed.get(parsed_key))
        ):
            continue
        if not merged.get(field) and parsed.get(parsed_key):
            merged[field] = parsed[parsed_key]

    # experience_years: keep existing if set; fill from new resume otherwise
    if (
        merged.get("experience_years") is None
        and parsed.get("experience_years") is not None
    ):
        try:
            merged["experience_years"] = float(parsed["experience_years"])
        except (TypeError, ValueError):
            pass

    # Merge lists
    merged["skills"] = _merge_skills(
        existing.get("skills") or [],
        parsed.get("skills") or [],
    )
    merged["work_experience"] = _merge_work_experience(
        existing.get("work_experience") or [],
        parsed.get("work_experience") or [],
    )
    merged["education"] = _merge_education(
        existing.get("education") or [],
        parsed.get("education") or [],
    )

    return merged


def _replace_resume_in_existing_profile(existing: dict, parsed: dict) -> dict:
    """Replace resume-owned fields while retaining non-resume profile data.

    Resume replacement is deliberately different from enrichment: the latest
    parse is the complete authority for resume arrays and resume prose.  Voice
    Intake/manual values are retained only when their field ownership is
    recorded in raw_data; preferences remain in their canonical preference
    row and are never copied from an empty resume parse.
    """
    parsed = _sanitize_profile_field_mapping(parsed)
    merged = dict(existing)
    raw_data = existing.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    raw_data = dict(raw_data)
    manual_fields = set(raw_data.get("manual_profile_fields") or [])
    voice_fields = set(raw_data.get("voice_profile_fields") or [])

    def owned_value(field: str, resume_value: object) -> object:
        if field in manual_fields or field in voice_fields:
            return existing.get(field)
        return resume_value

    merged["skills"] = owned_value("skills", _normalize_skills(parsed.get("skills") or []))
    merged["work_experience"] = owned_value(
        "work_experience", parsed.get("work_experience") or []
    )
    merged["education"] = owned_value("education", parsed.get("education") or [])
    merged["summary"] = owned_value(
        "summary", parsed.get("summary") or parsed.get("bio") or ""
    )
    merged["current_role"] = owned_value(
        "current_role",
        parsed.get("current_role")
        or (parsed.get("headline") if _is_actual_job_role(parsed.get("headline")) else ""),
    )
    merged["current_company"] = owned_value("current_company", parsed.get("current_company") or "")
    merged["location"] = owned_value("location", parsed.get("location") or "")
    merged["experience_years"] = owned_value("experience_years", parsed.get("experience_years"))
    merged["raw_data"] = raw_data
    return merged


async def _upsert_candidate(
    parsed: dict,
    fingerprint: str,
    file_bytes: bytes,
    original_filename: str,
    resume_text: str = "",
    existing_id: str | None = None,
    force_new: bool = False,
    telemetry_request_id: str | None = None,
    google_identity: tuple[str, str] | None = None,
) -> str:
    """
    Create or update a candidate record.
    Identity: existing_id (re-upload) > email match > fingerprint > new record.
    When force_new=True (new-candidate onboarding), always insert a fresh record.
    Returns the candidate UUID.
    """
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
                "[parse-resume] force_new=True — skipping email/fingerp"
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
        # Keep the immutable upload in its original format.  The edited
        # artifact is created separately by the resume-editor save workflow.
        suffix = Path(original_filename).suffix.lower()
        stored_name = f"{uuid.uuid4()}{suffix if suffix in {'.pdf', '.doc', '.docx'} else '.bin'}"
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
            existing_raw_data["original_resume_filename"] = original_filename
            existing_raw_data["original_resume_storage_key"] = stored_name
            existing_raw_data["original_resume_mime_type"] = (
                "application/pdf" if suffix == ".pdf" else
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                if suffix == ".docx" else "application/msword"
            )
            existing_raw_data["original_resume_fingerprint"] = fingerprint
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

            # UPDATE existing candidate — merge resume into existing profile.
            # Identity (name, email, phone) is always preserved from the DB.
            # All other fields are merged/enriched rather than replaced.
            identity_result = await db.execute(
                text("SELECT name, email, auth_name, resume_name, display_name, display_name_source FROM candidates WHERE id = :cid LIMIT 1"),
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
                    "auth_name": identity_row[2] if identity_row else None,
                    "resume_name": identity_row[3] if identity_row else None,
                    "display_name": identity_row[4] if identity_row else None,
                    "display_name_source": identity_row[5] if identity_row else None,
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
            merged = _replace_resume_in_existing_profile(existing_dict, parsed)
            merged_skills = _normalize_skills(
                merged.get("skills") or [],
                certifications=existing_raw_data.get("certifications") or [],
            )
            merged_work_exp = merged.get("work_experience") or []
            merged_edu = merged.get("education") or []
            existing_raw_data["certifications"] = _candidate_certification_sources(
                {"raw_data": existing_raw_data, "parsed_resume_json": parsed}
            )
            # Writer output may contain semantic documents and display fields
            # generated from the previous resume. It must not survive a
            # replacement and contaminate either the profile projection or
            # matching input.
            existing_raw_data.pop("profile_writer", None)
            await db.execute(
                text(
                    "\n                    UPDATE candidates SET\n                   "
                    "     name = :name, display_name = :display_name, resume_name = :resume_name,\n"
                    "     display_name_source = :display_name_source, email = :email, phone = :phone,\n           "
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
                    "display_name": merged["display_name"],
                    "resume_name": merged.get("resume_name"),
                    "display_name_source": merged.get("display_name_source"),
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
                    '          (id, name, auth_name, resume_name, display_name, display_name_source, email, phone, "current_role", current'
                    "_company,\n                         location, summary, skil"
                    "ls, work_experience, education,\n                         e"
                    "xperience_years, source, created_by_source, updated_by_sou"
                    "rce,\n                         parsing_status, resume_file_"
                    "path, resume_text, resume_received_at, raw_data,\n         "
                    "                parsed_resume_json, parsed_resume_text, op"
                    "portunity_type,\n                         created_at, updat"
                    "ed_at)\n                    VALUES\n                        "
                    "(:cid, :name, NULL, :name, :name, 'resume', :email, :phone, :current_role, :current_comp"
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
                                "original_resume_filename": original_filename,
                                "original_resume_storage_key": stored_name,
                                "original_resume_mime_type": (
                                    "application/pdf" if suffix == ".pdf" else
                                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                                    if suffix == ".docx" else "application/msword"
                                ),
                                "original_resume_fingerprint": fingerprint,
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
        if telemetry_request_id:
            from llm_telemetry import associate_candidate_in_transaction

            await associate_candidate_in_transaction(db, telemetry_request_id, cid)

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

async def _apply_profile_updates(candidate_id: str, updates: dict) -> dict:
    """Apply profile updates atomically and invalidate cache after commit."""
    async with SessionLocal() as db:
        async with _profile_update_transaction(db):
            result = await _apply_profile_updates_in_transaction(
                candidate_id, updates, db
            )
    if result.get("updated") or result.get("deleted"):
        await profile_cache.invalidate(candidate_id)
    return result


async def _apply_profile_updates_in_transaction(
    candidate_id: str,
    updates: dict,
    db: Any,
) -> dict:
    """Merge and persist structured profile updates in the supplied transaction.

    List fields are merged and ``profile_deletions`` removes specific items from
    profile sections.
    """
    safe = {
        k: v for k, v in updates.items() if k in VALID_UPDATE_FIELDS and v is not None
    }
    if not safe:
        return {"updated": False, "deleted": {}}

    # Fetch existing candidate row for merging lists
    existing = await _get_candidate_row_for_update(db, candidate_id)
    existing_raw = _parse_raw_data(existing.get("raw_data"))

    set_clauses = []
    params: dict = {"cid": candidate_id}
    current_role_set = False
    raw_data_changed = False
    parsed_resume = _parse_raw_data(existing.get("parsed_resume_json"))
    parsed_resume_changed = False
    applied_deletions: dict[str, list[str]] = {}
    not_found_deletions: dict[str, list[str]] = {}
    has_preference_payload = False

    for field, value in safe.items():
        if field == "opportunity_type":
            normalized = _normalize_opportunity_type(value)
            candidate_type = _normalize_candidate_opportunity_type(normalized)
            existing_type = _normalize_candidate_opportunity_type(
                existing.get("opportunity_type")
            )
            if candidate_type and candidate_type != existing_type:
                set_clauses.append("opportunity_type = :opportunity_type")
                params["opportunity_type"] = candidate_type
        elif field == "profile_record_replacements":
            if not isinstance(value, list):
                continue
            for replacement in value:
                if not isinstance(replacement, dict):
                    continue
                section, old, new = (
                    replacement.get("section"),
                    replacement.get("old"),
                    replacement.get("new"),
                )
                all_matches = replacement.get("all_matches") is True
                record_indexes = replacement.get("record_indexes")
                if not all(
                    isinstance(part, str) and part.strip()
                    for part in (section, old, new)
                ):
                    continue
                # Re-query the persisted record at write time.  A stale chat turn
                # can never replace a value that is no longer uniquely targeted.
                matches = _profile_edit_matches(existing, old)
                if (
                    not matches.get(section)
                    or not isinstance(record_indexes, list)
                    or not record_indexes
                ):
                    continue
                matching_indexes = {match["index"] for match in matches[section]}
                selected_indexes = set(record_indexes)
                if not selected_indexes.issubset(matching_indexes):
                    continue
                # 'Both' means every match in the selected section(s), never
                # an implicit fan-out to records the user did not select.
                if all_matches and selected_indexes != matching_indexes:
                    continue
                if section == "Education":
                    records = list(existing.get("education") or [])
                    for index in record_indexes:
                        record = dict(records[index])
                        for key, record_value in record.items():
                            if old.lower() in str(record_value).lower():
                                record[key] = re.sub(
                                    re.escape(old), new, str(record_value), flags=re.I
                                )
                        records[index] = record
                    set_clauses.append("education = CAST(:education AS json)")
                    params["education"] = json.dumps(records)
                    existing["education"] = records
                elif section == "Work Experience":
                    records = list(existing.get("work_experience") or [])
                    for index in record_indexes:
                        record = dict(records[index])
                        for key, record_value in record.items():
                            if old.lower() in str(record_value).lower():
                                record[key] = re.sub(
                                    re.escape(old), new, str(record_value), flags=re.I
                                )
                        records[index] = record
                    set_clauses.append(
                        "work_experience = CAST(:work_experience AS json)"
                    )
                    params["work_experience"] = json.dumps(records)
                    existing["work_experience"] = records
        elif field == "skills":
            if not isinstance(value, list):
                continue
            merged = _merge_skills(
                existing.get("skills") or [],
                value,
                certifications=existing_raw.get("certifications") or [],
            )
            if merged != (existing.get("skills") or []):
                set_clauses.append("skills = CAST(:skills AS json)")
                params["skills"] = json.dumps(merged)
        elif field == "work_experience":
            if not isinstance(value, list):
                continue
            # New records need a usable identity and timeline.  Updates to an
            # existing record are handled through profile_record_replacements.
            value = [
                item
                for item in value
                if isinstance(item, dict)
                and all(
                    str(item.get(key) or "").strip() for key in ("title", "company")
                )
            ]
            if not value:
                continue
            merged = _merge_work_experience(
                existing.get("work_experience") or [], value
            )
            if merged != (existing.get("work_experience") or []):
                set_clauses.append("work_experience = CAST(:work_experience AS json)")
                params["work_experience"] = json.dumps(merged)
        elif field == "education":
            if not isinstance(value, list):
                continue
            value = [
                item
                for item in value
                if isinstance(item, dict)
                and all(
                    str(item.get(key) or "").strip()
                    for key in ("degree", "institution")
                )
            ]
            if not value:
                continue
            current_education = [
                dict(row)
                for row in (existing.get("education") or [])
                if isinstance(row, dict)
            ]
            # A confirmed update to an existing degree enriches that record;
            # it must not become a second Bachelor's/Master's row merely
            # because the institution or date was newly supplied.
            for incoming in value:
                matching_index = next(
                    (
                        idx
                        for idx, row in enumerate(current_education)
                        if _same_education_level(row, incoming)
                    ),
                    None,
                )
                if matching_index is not None and incoming.get("institution"):
                    current_education[matching_index] = _merge_education(
                        [current_education[matching_index]], [incoming]
                    )[0]
                    value = [item for item in value if item is not incoming]
            merged = _merge_education(current_education, value)
            if merged != (existing.get("education") or []):
                set_clauses.append("education = CAST(:education AS json)")
                params["education"] = json.dumps(merged)
        elif field in ("headline", "current_role"):
            existing_role = (
                existing.get("current_role") or existing.get("headline") or ""
            )
            new_role = str(value).strip()
            if not new_role:
                continue
            if not current_role_set and new_role != existing_role:
                set_clauses.append('"current_role" = :current_role')
                params["current_role"] = new_role
                current_role_set = True
        elif field == "bio":
            new_bio = str(value).strip()
            if not new_bio:
                continue
            if new_bio != (existing.get("summary") or ""):
                set_clauses.append("summary = :bio")
                params["bio"] = new_bio
        elif field == "experience_years":
            try:
                new_years = float(value)
                existing_years = existing.get("experience_years")
                existing_years = (
                    float(existing_years) if existing_years is not None else None
                )
                if new_years != existing_years:
                    set_clauses.append("experience_years = :experience_years")
                    params["experience_years"] = new_years
            except (TypeError, ValueError):
                pass
        elif field == "primary_target_role":
            if not isinstance(value, str) or not value.strip():
                continue
            primary_role = _normalize_preferred_roles([value])
            if not primary_role:
                continue
            primary_role = primary_role[0]
            if existing_raw.get("primary_target_role") != primary_role:
                existing_raw["primary_target_role"] = primary_role
                raw_data_changed = True
            existing_roles = _normalize_preferred_roles(
                existing_raw.get("preferred_roles") or []
            )
            if primary_role.casefold() not in {role.casefold() for role in existing_roles}:
                existing_raw["preferred_roles"] = [primary_role, *existing_roles]
                raw_data_changed = True
        elif field == "preferred_roles":
            if not isinstance(value, list):
                continue
            has_preference_payload = True
            preferred_roles = _normalize_preferred_roles(value)
            primary_role = existing_raw.get("primary_target_role")
            if isinstance(primary_role, str) and primary_role.strip():
                if primary_role.casefold() not in {
                    role.casefold() for role in preferred_roles
                }:
                    preferred_roles = [primary_role.strip(), *preferred_roles]
            if preferred_roles != _normalize_preferred_roles(
                existing_raw.get("preferred_roles") or []
            ):
                existing_raw["preferred_roles"] = preferred_roles
                raw_data_changed = True
        elif field in (
            "preferred_locations",
            "preferred_industries",
            "employment_types",
        ):
            if not isinstance(value, list):
                continue
            has_preference_payload = True
            if field == "preferred_locations":
                if any(
                    re.search(
                        r"\bflexible\b.*\blocation|\banywhere\b|\bany location\b",
                        str(item),
                        re.I,
                    )
                    for item in value
                ):
                    existing_raw["open_to_any_location"] = True
                    raw_data_changed = True
                value = [
                    item for item in value
                    if not re.search(r"\bflexible\b.*\blocation|\banywhere\b|\bany location\b", str(item), re.I)
                ]
            old_values = (
                _normalize_employment_types(existing_raw.get(field) or [])
                if field == "employment_types"
                else _normalize_preference_list(existing_raw.get(field) or [])
            )
            replace = (
                field == "preferred_locations"
                and safe.get("replace_preferred_locations") is True
            )
            merged_values = (
                _normalize_employment_types(value if replace else old_values + value)
                if field == "employment_types"
                else _normalize_preference_list(
                    value if replace else old_values + value
                )
            )
            if merged_values != old_values:
                existing_raw[field] = merged_values
                raw_data_changed = True
        elif field == "hobbies":
            if not isinstance(value, list):
                continue
            hobbies = _sanitize_structured_list_items(value)
            existing_hobbies = _sanitize_structured_list_items(
                existing_raw.get("hobbies") or existing_raw.get("interests") or []
            )
            merged_hobbies = list(dict.fromkeys(existing_hobbies + hobbies))
            if merged_hobbies != existing_hobbies:
                existing_raw["hobbies"] = merged_hobbies
                raw_data_changed = True
        elif field in (
            "remote_preference",
            "open_to_opportunities",
            "willing_to_relocate",
        ):
            if field == "remote_preference":
                if not isinstance(value, str) or not value.strip():
                    continue
                remote_key = " ".join(value.casefold().replace("_", " ").split())
                value = {
                    "remote": "Remote",
                    "remote only": "Remote",
                    "hybrid": "Hybrid",
                    "on site": "On-site",
                    "on-site": "On-site",
                    "onsite": "On-site",
                    "flexible": "Flexible",
                }.get(remote_key, value.strip())
                if remote_key not in {
                    "remote", "remote only", "hybrid", "on site", "on-site",
                    "onsite", "flexible",
                }:
                    if "remote" in remote_key:
                        value = "Remote"
                    elif "hybrid" in remote_key:
                        value = "Hybrid"
                    elif "on site" in remote_key or "onsite" in remote_key:
                        value = "On-site"
                    elif "flexib" in remote_key:
                        value = "Flexible"
            elif not isinstance(value, bool):
                continue
            has_preference_payload = True
            if existing_raw.get(field) != value:
                existing_raw[field] = value
                raw_data_changed = True
        elif field == "certifications":
            if not isinstance(value, list):
                continue
            merged_certs = _merge_certifications(
                _candidate_certification_sources(existing),
                value,
            )
            existing_certs = _candidate_certification_sources(existing)
            if merged_certs != existing_certs:
                existing_raw["certifications"] = merged_certs
                raw_data_changed = True
        elif field == "projects":
            merged_projects = _merge_projects(existing_raw.get("projects"), value)
            if merged_projects != _normalize_projects(existing_raw.get("projects")):
                existing_raw["projects"] = merged_projects
                raw_data_changed = True
        elif field in ("availability", "notice_period"):
            if not isinstance(value, str):
                continue
            has_preference_payload = True
            availability_value = _normalize_availability_value(value)
            if not availability_value:
                continue
            # Keep both legacy raw-data keys synchronized.  Older Voice Intake
            # consumers read ``availability`` while preferences use
            # ``notice_period``; dropping the former regresses those flows.
            if existing_raw.get("availability") != availability_value:
                existing_raw["availability"] = availability_value
                raw_data_changed = True
            if existing_raw.get("notice_period") != availability_value:
                existing_raw["notice_period"] = availability_value
                raw_data_changed = True
        elif field in ("salary_expectation", "expected_salary"):
            if not isinstance(value, str):
                continue
            salary_value = _normalize_salary_expectation(value)
            if not salary_value:
                continue
            has_preference_payload = True
            if existing_raw.get("expected_salary") != salary_value:
                existing_raw["expected_salary"] = salary_value
                raw_data_changed = True
            if existing_raw.get("salary_expectation") != salary_value:
                existing_raw["salary_expectation"] = salary_value
                raw_data_changed = True
        elif field == "additional_information":
            # This is free-form profile metadata, not a candidates table column.
            # Keep it in raw_data so it follows the same storage/read path as
            # the other supplemental profile fields.
            if not isinstance(value, str):
                continue
            additional_value = value.strip()
            if not additional_value:
                continue
            if existing_raw.get("additional_information") != additional_value:
                existing_raw["additional_information"] = additional_value
                raw_data_changed = True
        elif field == "profile_deletions":
            # Handled separately below; must not be added to SQL SET clauses.
            continue
        else:
            new_value = str(value).strip()
            # Partial LLM/frontend payloads are not deletion commands. Empty
            # scalar values must not erase a previously confirmed field.
            if not new_value:
                continue
            if field == "location":
                existing_value = existing.get("location") or ""
            else:
                existing_value = existing.get(field) or ""
            if new_value != existing_value:
                set_clauses.append(f"{field} = :{field}")
                params[field] = new_value

    # ---------- Handle profile_deletions ----------
    deletions = safe.get("profile_deletions")
    if isinstance(deletions, dict):
        for del_field, del_items in deletions.items():
            if not isinstance(del_items, list):
                continue
            for item in del_items:
                if not isinstance(item, str) or not item.strip():
                    continue
                # Backend safety belt: a conversational request may arrive
                # without a preflight turn (older clients/retries).  Never let
                # the fuzzy list removers delete more than one record.
                if del_field in ("work_experience", "education", "projects"):
                    section = {
                        "work_experience": "Work Experience",
                        "education": "Education",
                        "projects": "Projects",
                    }[del_field]
                    record_matches = _profile_edit_matches(existing, item).get(
                        section, []
                    )
                    if len(record_matches) != 1:
                        not_found_deletions.setdefault(del_field, []).append(item)
                        continue
                if del_field == "skills":
                    current = existing.get("skills") or []
                    new_list, found = _remove_item_from_list(current, item)
                    if found:
                        set_clauses.append("skills = CAST(:skills AS json)")
                        params["skills"] = json.dumps(new_list)
                        existing["skills"] = (
                            new_list  # keep in sync for subsequent iterations
                        )
                        applied_deletions.setdefault("skills", []).append(item)
                elif del_field == "certifications":
                    current = _candidate_certification_sources(existing)
                    raw_current = list(existing_raw.get("certifications") or [])
                    new_list, found = _remove_item_from_list(current, item)
                    raw_new, raw_found = _remove_item_from_list(raw_current, item)
                    parsed_current = list(parsed_resume.get("certifications") or [])
                    parsed_new, parsed_found = _remove_item_from_list(
                        parsed_current, item
                    )
                    # Certifications may have originated from either raw_data or the
                    # parsed-resume snapshot.  Remove from both; otherwise the stale
                    # snapshot is merged back into the profile on refresh.
                    writer_display = (existing_raw.get("profile_writer") or {}).get("display") or {}
                    writer_names = [
                        cert.get("name") for cert in writer_display.get("certifications") or []
                        if isinstance(cert, dict)
                    ]
                    _, writer_found = _remove_item_from_list(writer_names, item)
                    if found or raw_found or parsed_found or writer_found:
                        existing_raw["certifications"] = (
                            raw_new if raw_found else new_list
                        )
                        from app.profile.service import certification_key

                        tombstones = list(existing_raw.get("certifications_removed") or [])
                        if not any(
                            certification_key(name) == certification_key(item)
                            for name in tombstones
                        ):
                            tombstones.append(item)
                        existing_raw["certifications_removed"] = tombstones
                        raw_data_changed = True
                        if parsed_found:
                            parsed_resume["certifications"] = parsed_new
                            parsed_resume_changed = True
                        applied_deletions.setdefault("certifications", []).append(item)
                elif del_field == "preferred_roles":
                    current = existing_raw.get("preferred_roles") or []
                    new_list, found = _remove_item_from_list(current, item)
                    if found:
                        existing_raw["preferred_roles"] = new_list
                        raw_data_changed = True
                        has_preference_payload = True
                        applied_deletions.setdefault("preferred_roles", []).append(item)
                elif del_field == "work_experience":
                    current = existing.get("work_experience") or []
                    new_list, found = _remove_item_from_dict_list(
                        current, item, ["title", "company"]
                    )
                    if found:
                        set_clauses.append(
                            "work_experience = CAST(:work_experience AS json)"
                        )
                        params["work_experience"] = json.dumps(new_list)
                        existing["work_experience"] = new_list
                        applied_deletions.setdefault("work_experience", []).append(item)
                elif del_field == "education":
                    current = existing.get("education") or []
                    new_list, found = _remove_item_from_dict_list(
                        current, item, ["degree", "institution"]
                    )
                    if found:
                        set_clauses.append("education = CAST(:education AS json)")
                        params["education"] = json.dumps(new_list)
                        existing["education"] = new_list
                        applied_deletions.setdefault("education", []).append(item)
                elif del_field == "projects":
                    current = existing_raw.get("projects") or []
                    if current and isinstance(current[0], dict):
                        new_list, found = _remove_item_from_dict_list(
                            current, item, ["name", "title", "description"]
                        )
                    else:
                        new_list, found = _remove_item_from_list(current, item)
                    if found:
                        existing_raw["projects"] = new_list
                        raw_data_changed = True
                        applied_deletions.setdefault("projects", []).append(item)
                elif del_field == "preferred_locations":
                    current = (
                        existing_raw.get("preferred_locations")
                        or existing_raw.get("location_preferences")
                        or []
                    )
                    new_list, found = _remove_item_from_list(current, item)
                    if found:
                        existing_raw["preferred_locations"] = new_list
                        existing_raw["location_preferences"] = new_list
                        raw_data_changed = True
                        applied_deletions.setdefault("preferred_locations", []).append(
                            item
                        )
                elif del_field in ("headline", "current_role"):
                    if not current_role_set:
                        set_clauses.append('"current_role" = :current_role')
                        params["current_role"] = ""
                        current_role_set = True
                    applied_deletions.setdefault(del_field, []).append(item)
                elif del_field == "bio":
                    set_clauses.append("summary = :bio")
                    params["bio"] = ""
                    applied_deletions.setdefault("bio", []).append(item)
                elif del_field == "location":
                    set_clauses.append("location = :location")
                    params["location"] = ""
                    applied_deletions.setdefault("location", []).append(item)
                elif del_field == "current_company":
                    set_clauses.append("current_company = :current_company")
                    params["current_company"] = ""
                    applied_deletions.setdefault("current_company", []).append(item)
                elif del_field == "salary_expectation":
                    existing_raw["salary_expectation"] = ""
                    raw_data_changed = True
                    applied_deletions.setdefault("salary_expectation", []).append(item)
                elif del_field in ("availability", "notice_period"):
                    existing_raw["availability"] = ""
                    raw_data_changed = True
                    has_preference_payload = True
                    applied_deletions.setdefault(del_field, []).append(item)
                elif del_field == "additional_information":
                    updated_text, found = _remove_phrase_from_text(
                        existing_raw.get("additional_information"), item
                    )
                    if found:
                        existing_raw["additional_information"] = updated_text
                        raw_data_changed = True
                        applied_deletions.setdefault(
                            "additional_information", []
                        ).append(item)
                    else:
                        # This field is explicitly scoped: do not fall back to
                        # certifications, skills, or any other profile section.
                        not_found_deletions.setdefault(
                            "additional_information", []
                        ).append(item)
                elif del_field == "experience_years":
                    set_clauses.append("experience_years = :experience_years")
                    params["experience_years"] = None
                    applied_deletions.setdefault("experience_years", []).append(item)
                elif del_field == "_unknown":
                    # Best-effort: try all list fields
                    for try_field, _, _ in [
                        ("skills", "skills", None),
                        ("certifications", None, None),
                        ("preferred_roles", None, None),
                        ("projects", None, None),
                        ("preferred_locations", None, None),
                    ]:
                        if try_field == "skills":
                            current = existing.get("skills") or []
                            new_list, found = _remove_item_from_list(current, item)
                            if found:
                                set_clauses.append("skills = CAST(:skills AS json)")
                                params["skills"] = json.dumps(new_list)
                                existing["skills"] = new_list
                                break
                        elif try_field == "certifications":
                            current = _candidate_certification_sources(existing)
                            new_list, found = _remove_item_from_list(current, item)
                            if found:
                                existing_raw["certifications"] = new_list
                                raw_data_changed = True
                                parsed_current = list(
                                    parsed_resume.get("certifications") or []
                                )
                                parsed_new, parsed_found = _remove_item_from_list(
                                    parsed_current, item
                                )
                                if parsed_found:
                                    parsed_resume["certifications"] = parsed_new
                                    parsed_resume_changed = True
                                applied_deletions.setdefault(
                                    "certifications", []
                                ).append(item)
                                break
                        elif try_field == "preferred_roles":
                            current = existing_raw.get("preferred_roles") or []
                            new_list, found = _remove_item_from_list(current, item)
                            if found:
                                existing_raw["preferred_roles"] = new_list
                                raw_data_changed = True
                                has_preference_payload = True
                                break
                        elif try_field == "projects":
                            current = existing_raw.get("projects") or []
                            if current and isinstance(current[0], dict):
                                new_list, found = _remove_item_from_dict_list(
                                    current, item, ["name", "title", "description"]
                                )
                            else:
                                new_list, found = _remove_item_from_list(current, item)
                            if found:
                                existing_raw["projects"] = new_list
                                raw_data_changed = True
                                break
                        elif try_field == "preferred_locations":
                            current = (
                                existing_raw.get("preferred_locations")
                                or existing_raw.get("location_preferences")
                                or []
                            )
                            new_list, found = _remove_item_from_list(current, item)
                            if found:
                                existing_raw["preferred_locations"] = new_list
                                existing_raw["location_preferences"] = new_list
                                raw_data_changed = True
                                break

    if raw_data_changed:
        set_clauses.append("raw_data = CAST(:raw_data AS jsonb)")
        params["raw_data"] = json.dumps(existing_raw)

    if parsed_resume_changed:
        set_clauses.append("parsed_resume_json = CAST(:parsed_resume_json AS jsonb)")
        params["parsed_resume_json"] = json.dumps(parsed_resume)

    if not set_clauses and not has_preference_payload:
        return {"updated": False, "deleted": {}, "not_found": not_found_deletions}

    persisted = False
    if set_clauses:
        set_clauses.append("updated_at = now()")
        set_clauses.append("updated_by_source = 'eve_chat'")

        update_result = await db.execute(
            text(f"UPDATE candidates SET {', '.join(set_clauses)} WHERE id = :cid"),
            params,
        )
        if update_result.rowcount == 0:
            raise RuntimeError("candidate update matched no rows")
        persisted = True

    preference_payload = {
        "preferred_roles": _normalize_preferred_roles(
            existing_raw.get("preferred_roles") or []
        ),
        # Chat updates before the canonical-preferences migration legitimately
        # stored these values under the intake/resume aliases.  Include them in
        # the upsert so a later chat update backfills the authoritative row.
        "preferred_locations": (
            existing_raw.get("preferred_locations")
            or existing_raw.get("location_preferences")
            or []
        ),
        "preferred_industries": (
            existing_raw.get("preferred_industries")
            or existing_raw.get("target_industries")
            or []
        ),
        "employment_types": existing_raw.get("employment_types") or [],
        "remote_preference": existing_raw.get("remote_preference"),
        "notice_period": existing_raw.get("notice_period")
        or existing_raw.get("availability"),
        "expected_salary": existing_raw.get("expected_salary")
        or existing_raw.get("salary_expectation"),
        "willing_to_relocate": existing_raw.get("willing_to_relocate"),
        "open_to_opportunities": existing_raw.get("open_to_opportunities"),
    }
    if any(value not in (None, "", []) for value in preference_payload.values()):
        await _upsert_candidate_preferences(candidate_id, preference_payload, db=db)

    if persisted or has_preference_payload:
        await _increment_matching_profile_revision(db, candidate_id)

    # A successful response is contingent on a fresh canonical read after the
    # database write, not merely on commit completing without an exception.
    if persisted or has_preference_payload:
        confirmed = await _get_candidate_row_for_update(db, candidate_id)
        if not confirmed:
            return {"updated": False, "deleted": {}, "not_found": not_found_deletions}
        if "skills" in params:
            confirmed_skills = _normalize_skills(confirmed.get("skills") or [])
            if not all(
                skill in confirmed_skills
                for skill in _normalize_skills(safe.get("skills") or [])
            ):
                return {
                    "updated": False,
                    "deleted": {},
                    "not_found": not_found_deletions,
                }
        if "raw_data" in params and safe.get("projects"):
            confirmed_raw = _parse_raw_data(confirmed.get("raw_data"))
            confirmed_titles = {
                _normalize_profile_key(p.get("project_name") or p.get("title"))
                for p in _normalize_projects(confirmed_raw.get("projects"))
            }
            expected_titles = {
                _normalize_profile_key(p.get("project_name") or p.get("title"))
                for p in _normalize_projects(safe["projects"])
            }
            if not expected_titles.issubset(confirmed_titles):
                return {
                    "updated": False,
                    "deleted": {},
                    "not_found": not_found_deletions,
                }

    return {
        "updated": persisted or has_preference_payload,
        "deleted": applied_deletions,
        "not_found": not_found_deletions,
    }

def _normalize_certifications(certifications: Any) -> list[str]:
    if not isinstance(certifications, list):
        return []
    normalized: list[str] = []
    seen_strict: set[str] = set()
    seen_relaxed: set[str] = set()
    for cert in certifications:
        cleaned = _normalize_profile_text(cert)
        if not cleaned:
            continue
        lower_case_input = cleaned == cleaned.lower()
        # Extract the credential phrase from conversational statements without
        # assuming a particular domain, activity, vendor, or certificate type.
        cleaned = re.sub(
            "^(?:yes\\s*[,;:]?\\s*)?(?:i\\s+(?:have|ahve|hold|posses"
            "s|earned|obtained|completed|did|am|was)\\s+|"
            r"(?:my|the)\s+(?:credential|qualification|certification)\s+(?:is|was)\s+)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        cleaned = re.sub(
            r"\s+(?:in|under|within)\s+it\b", "", cleaned, flags=re.IGNORECASE
        ).strip()
        clauses = re.split(
            r"\s+(?:and|or)\s+(?=(?:i|you|they|we)\s+(?:have|hold|am|are|was|were)\b)",
            cleaned,
            flags=re.IGNORECASE,
        )
        credential_clause = next(
            (
                clause.strip()
                for clause in reversed(clauses)
                if re.search(
                    "\\b(?:certificate|certification|credential|licen[cs]e"
                    "|diploma|degree|badge|award|belt|level|dan|grade|ran"
                    "k)\\b",
                    clause,
                    re.IGNORECASE,
                )
            ),
            cleaned,
        )
        cleaned = credential_clause
        rank_in_field = re.fullmatch(
            r"(?P<rank>.+?)\s+in\s+(?P<field>[A-Za-z][A-Za-z0-9 &'/-]{1,80})",
            cleaned,
            flags=re.IGNORECASE,
        )
        if rank_in_field and re.search(
            r"\b(?:belt|level|dan|grade|rank)\b", rank_in_field.group("rank"), re.I
        ):
            cleaned = f"{rank_in_field.group('field').strip()} {rank_in_field.group('rank').strip()}"
        # LLMs and fallback extraction can return the candidate's whole
        # sentence (including a typo such as "ahve") instead of the named
        # credential. Persist only the credential name.
        cleaned = re.sub(
            "^(?:yes\\s*[,;:]?\\s*)?(?:i\\s+(?:have|ahve|hold|posses"
            "s|earned|obtained)\\s+|(?:done|did|completed)\\s+)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        cleaned = re.sub(
            r"^(?:i\s+)?(?:am|was)\s+(?:a|an|the)\s+",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        cleaned = re.sub(r"\s+holder\s*$", "", cleaned, flags=re.IGNORECASE).strip()
        # Normalize common abbreviations so a follow-up such as “AWS solution
        # arch” matches an existing “AWS Solution Architect” credential.
        cleaned = re.sub(r"\barch\b", "architect", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"^(?:my\s+)?certification\s+(?:is|:|-\s*)\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        cleaned = re.sub(
            r"\s+(?:certification|certificate|credential)\s*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip(" .,:;-\t")
        if not cleaned:
            continue
        if lower_case_input:
            cleaned = cleaned.title()
            cleaned = re.sub(r"\bAws\b", "AWS", cleaned)
        # Drop bare conversational filler words (e.g. "any", "yes", "some")
        if cleaned.lower() in _CONVERSATIONAL_FILLER_WORDS or cleaned.lower() in {
            "none",
            "n/a",
            "na",
            "not applicable",
        }:
            continue
        dedupe_text = re.sub(r"^\d+\s+", "", cleaned).strip()
        dedupe_text = re.sub(r"\bfast\s+api\b", "FastAPI", dedupe_text, flags=re.IGNORECASE)
        strict_key = _normalize_profile_key(dedupe_text)
        relaxed_key = _certification_relaxed_key(dedupe_text)
        if strict_key in seen_strict or relaxed_key in seen_relaxed:
            continue
        seen_strict.add(strict_key)
        seen_relaxed.add(relaxed_key)
        normalized.append(cleaned)
    return normalized

def _normalize_skills(skills: Any, certifications: Any = None) -> list[str]:
    if not isinstance(skills, (list, tuple, set, str, dict)):
        return []

    normalized_certs = _normalize_certifications(certifications or [])
    normalized: list[str] = []
    seen: set[str] = set()

    for item in _split_skill_value(skills):
        cleaned = _normalize_profile_text(item)
        if not cleaned:
            continue
        # Apply the same canonical aliases to individually supplied values as
        # to values split from a legacy concatenated string.
        cleaned = _CONCATENATED_SKILL_CANONICAL.get(cleaned.casefold(), cleaned)

        # A skills field is evidence, not a transcript.  Do not retain career
        # preferences, task sentences, or malformed prose from legacy parsers.
        # Known aliases remain accepted even when they contain more than a word.
        if not _is_real_skill_value(cleaned):
            continue

        key = _normalize_profile_key(cleaned)
        if key in seen:
            continue

        if any(
            _skill_needs_certification_filter(cleaned, cert)
            and (_looks_like_certification(cleaned) or _looks_like_certification(cert))
            for cert in normalized_certs
        ):
            continue

        seen.add(key)
        normalized.append(cleaned)

    return normalized


def _merge_skills(
    existing: Any, new_items: Any, certifications: Any = None
) -> list[str]:
    """Merge skill lists with normalized, case-insensitive deduplication."""
    return _normalize_skills([existing, new_items], certifications=certifications)

def _merge_work_experience(existing: list, new_items: list) -> list:
    """Canonicalize and merge work history without re-appending saved jobs."""
    # Process the persisted records as well as the incoming records through the
    # same matcher.  Previously this copied ``existing`` verbatim and only
    # deduplicated against ``new_items``; once a duplicate reached storage, later
    # Voice Intake/profile saves preserved it forever.
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    merged: list[dict] = []
    for item in [*existing_items, *new_values]:
        if not isinstance(item, dict):
            continue
        item = dict(item)
        # Keep the canonical shape tolerant of common user date forms.  Empty
        # values are intentionally left empty so a partial extraction cannot
        # erase a previously valid period.
        for field in ("start_date", "startDate", "end_date", "endDate"):
            value = _normalize_profile_text(item.get(field))
            if _is_open_ended_experience_value(value):
                item[field] = "Present"

        match_index = None
        best_score = -1
        for idx, existing_item in enumerate(merged):
            score = _experience_match_score(existing_item, item)
            if score > best_score:
                best_score = score
                match_index = idx
        if best_score < 0:
            match_index = None

        if match_index is None:
            next_item = dict(item)
            derived_dates = _synthesized_experience_dates(next_item)
            if derived_dates:
                next_item["dates"] = derived_dates
            merged.append(next_item)
            continue

        target = merged[match_index]
        for field in (
            "title",
            "company",
            "dates",
            "duration",
            "start_date",
            "startDate",
            "end_date",
            "endDate",
            "description",
            "summary",
            "location",
        ):
            _merge_experience_field(target, item, field)

        derived_dates = _synthesized_experience_dates(target)
        if derived_dates:
            target["dates"] = derived_dates

    for entry in merged:
        for field in ("description", "summary"):
            if field in entry:
                entry[field] = _dedupe_experience_description(entry[field])
    return merged


_GENERIC_EMPLOYERS = frozenset(
    {
        "freelance",
        "freelancer",
        "freelancing",
        "self",
        "self employed",
        "self-employed",
        "independent",
        "independent contractor",
        "contract",
        "contractor",
        "client",
        "clients",
        "various",
        "various clients",
        "a company",
        "company",
        "startup",
        "a startup",
    }
)
# Company or title agreement in _experience_match_score scores at least 5.
_CLEAR_ROLE_MATCH = 5


def _voice_roles_to_merge(existing: Any, items: Any) -> list[dict]:
    """Keep voice-reported roles that can be placed in the work history.

    Voice answers retell jobs as stories, and each retelling can come back as
    a separate role with only "Present" as its date. A role without a start
    date is kept only to enrich a saved role it clearly matches (same company
    or title), or as a new role when it names a real employer. Otherwise it
    is a fragment of a job already listed, and the profile writer captures it
    from the transcript.
    """
    saved = [item for item in existing or [] if isinstance(item, dict)]
    kept: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        start, _end, _open = _parse_experience_window(
            {
                key: value
                for key, value in item.items()
                if key not in {"end_date", "endDate"}
            }
        )
        if start is not None:
            kept.append(item)
            continue
        if any(
            _experience_match_score(role, item) >= _CLEAR_ROLE_MATCH
            for role in [*saved, *kept]
        ):
            kept.append(item)
            continue
        company = _normalize_profile_key(
            item.get("company") or item.get("company_name")
        )
        company = re.sub(r"[^\w\s-]+", "", company).strip()
        if company and company not in _GENERIC_EMPLOYERS:
            kept.append(item)
    return kept


def _normalize_projects(items: Any) -> list[dict]:
    """Keep explicitly supplied project records in one durable profile shape.

    This deliberately does not mine ordinary responsibility prose: a project is
    promoted only when an extractor or existing structured payload supplied a
    title/name.  That prevents manufacturing project evidence from a job title.
    """
    if not isinstance(items, list):
        return []
    normalized: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            title = _normalize_profile_text(item)
            record = (
                {"title": title, "description": "", "technologies": []} if title else {}
            )
        elif isinstance(item, dict):
            title = _normalize_profile_text(
                item.get("title") or item.get("name") or item.get("project_name")
            )
            role = _normalize_profile_text(item.get("role"))
            description = _normalize_profile_text(
                item.get("description") or item.get("summary")
            )
            responsibilities = item.get("responsibilities")
            if isinstance(responsibilities, str):
                responsibilities = [responsibilities]
            responsibilities = [
                _normalize_profile_text(v)
                for v in responsibilities or []
                if _normalize_profile_text(v)
            ]
            outcomes = item.get("outcomes") or item.get("outcome") or []
            if isinstance(outcomes, str):
                outcomes = [outcomes]
            outcomes = [
                _normalize_profile_text(v)
                for v in outcomes
                if _normalize_profile_text(v)
            ]
            technologies = item.get("technologies") or item.get("skills") or []
            if isinstance(technologies, str):
                technologies = [technologies]
            technologies = (
                [
                    _normalize_profile_text(value)
                    for value in technologies
                    if _normalize_profile_text(value)
                ]
                if isinstance(technologies, list)
                else []
            )
            record = {"title": title} if title else {}
            if role:
                record["role"] = role
            if description:
                record["description"] = description
            if responsibilities:
                record["responsibilities"] = list(dict.fromkeys(responsibilities))
            if outcomes:
                record["outcomes"] = list(dict.fromkeys(outcomes))
            if technologies:
                record["technologies"] = list(dict.fromkeys(technologies))
        else:
            continue
        title = record.get("title", "")
        if not title:
            continue
        key = _normalize_profile_key(title)
        if key in seen:
            existing = next(
                p for p in normalized if _normalize_profile_key(p.get("title")) == key
            )
            for field in ("role", "description"):
                if not existing.get(field) and record.get(field):
                    existing[field] = record[field]
            for field in ("technologies", "responsibilities", "outcomes"):
                if record.get(field):
                    existing[field] = list(
                        dict.fromkeys([*(existing.get(field) or []), *record[field]])
                    )
            continue
        seen.add(key)
        normalized.append(record)
    return normalized


def _merge_projects(existing: Any, incoming: Any) -> list[dict]:
    """Merge candidate-provided project records without duplicating titles."""
    current = _normalize_projects(existing)
    incoming_records = _normalize_projects(incoming)
    merged = _normalize_projects([*current, *incoming_records])
    # _normalize_projects preserves the first duplicate record. Merge incoming
    # non-empty fields without allowing a partial/empty object to erase fields
    # already present on the canonical project.
    by_title = {_normalize_profile_key(item.get("title")): item for item in merged}
    for item in incoming_records:
        target = by_title.get(_normalize_profile_key(item.get("title")))
        if not target:
            continue
        incoming_description = _normalize_profile_text(item.get("description"))
        existing_description = _normalize_profile_text(target.get("description"))
        if incoming_description and not existing_description:
            target["description"] = incoming_description
        elif (
            incoming_description
            and incoming_description.casefold() not in existing_description.casefold()
        ):
            target["description"] = (
                f"{existing_description} {incoming_description}"
                if existing_description
                else incoming_description
            )
        if item.get("technologies"):
            target["technologies"] = list(
                dict.fromkeys(
                    [*(target.get("technologies") or []), *item["technologies"]]
                )
            )
    return merged


def _projects_explicitly_named_in_work_experience(items: Any) -> list[dict]:
    """Promote only explicitly named projects embedded in a work record.

    A generic responsibility remains work experience.  This deliberately
    requires ``Project: Name`` / ``project named Name`` so no project identity
    is invented from a task description.
    """
    projects: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        description = _normalize_profile_text(
            item.get("description") or item.get("summary") or ""
        )
        match = re.search(
            r"\bproject\s*(?::\s*|named\s+)([\w][\w ._/#&\-]{1,80})", description, re.I
        )
        if not match:
            continue
        name = match.group(1).strip(" .;:-")
        # Stop before an ordinary sentence clause while retaining meaningful
        # product names such as "Order Management API".
        name = re.split(
            r"\s+(?:where|which|that|using|with|and\s+(?:i|we)\b)",
            name,
            maxsplit=1,
            flags=re.I,
        )[0].strip()
        if not name:
            continue
        technologies = [
            canonical
            for alias, canonical in _CONCATENATED_SKILL_ALIASES
            if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", description, re.I)
        ]
        record = {
            "project_name": name,
            "role": _normalize_profile_text(item.get("title") or item.get("role")),
            "description": description,
            "responsibilities": [description],
            "technologies": technologies,
        }
        projects.append(record)
    return _normalize_projects(projects)


def _merge_education(existing: Any, new_items: Any) -> list:
    """Merge education lists, deduplicating by normalized degree + institution."""
    existing_items = existing if isinstance(existing, list) else []
    new_values = new_items if isinstance(new_items, list) else []
    if not new_values:
        return [dict(e) for e in existing_items if isinstance(e, dict)]

    def _education_key(entry: dict) -> str:
        degree = _normalize_profile_key(
            entry.get("degree") or entry.get("field_of_study") or ""
        )
        # Treat a specialization as enrichment, not a second degree record.
        degree = re.split(r"\b(?:in|of)\b", degree, maxsplit=1)[0].strip()
        institution = _normalize_profile_key(
            entry.get("institution") or entry.get("school") or ""
        )
        return f"{institution}|{degree}"

    def _same_education_record(left: dict, right: dict) -> bool:
        left_key = _education_key(left)
        right_key = _education_key(right)
        if left_key == right_key:
            return True
        left_institution = left_key.split("|", 1)[0]
        right_institution = right_key.split("|", 1)[0]
        left_degree = left_key.split("|", 1)[1]
        right_degree = right_key.split("|", 1)[1]
        return bool(
            left_degree
            and left_degree == right_degree
            and (not left_institution or not right_institution)
        )

    def _merge_education_entry(target: dict, source: dict) -> dict:
        merged_entry = dict(target)
        for field in (
            "degree",
            "institution",
            "dates",
            "duration",
            "start_date",
            "startDate",
            "end_date",
            "endDate",
            "field_of_study",
            "location",
            "description",
            "cgpa",
            "CGPA",
            "gpa",
            "GPA",
            "percentage",
            "percent",
            "grade",
            "score",
        ):
            existing_value = _normalize_profile_text(merged_entry.get(field))
            new_value = _normalize_profile_text(source.get(field))
            if not existing_value and new_value:
                merged_entry[field] = new_value
        return merged_entry

    merged = [dict(e) for e in existing_items if isinstance(e, dict)]
    index_by_key: dict[str, int] = {}
    deduped: list[dict] = []
    for entry in merged:
        duplicate_index = next(
            (idx for idx, existing in enumerate(deduped)
             if _same_education_record(existing, entry)),
            None,
        )
        if duplicate_index is None:
            index_by_key[_education_key(entry)] = len(deduped)
            deduped.append(entry)
        else:
            deduped[duplicate_index] = _merge_education_entry(
                deduped[duplicate_index], entry
            )
    merged = deduped

    for item in new_values:
        if not isinstance(item, dict):
            continue
        key = _education_key(item)
        idx = next(
            (existing_index for existing_index, existing in enumerate(merged)
             if _same_education_record(existing, item)),
            index_by_key.get(key),
        )
        if idx is not None:
            merged[idx] = _merge_education_entry(merged[idx], item)
            continue
        merged.append(dict(item))
        index_by_key[key] = len(merged) - 1

    return merged

def _merge_voice_into_profile(existing: dict, voice: dict) -> dict:
    """
    Safely merge voice-extracted data into existing candidate profile.
    - Fills missing fields from voice
    - Merges skills (deduped), work_experience (deduped by company+title), education (deduped)
    - Treats an explicitly stated voice current role and company as authoritative
    - Stores availability, preferred_roles, certifications, additional_information in raw_data
    """
    merged = dict(existing)
    voice = _sanitize_profile_field_mapping(voice)
    voice = _classify_role_and_employment_preferences(
        voice.get("preferred_roles"), voice.get("employment_types"), voice
    )
    explicit_opportunity_type = _normalize_opportunity_type(
        voice.get("opportunity_type")
    )
    if explicit_opportunity_type:
        merged["opportunity_type"] = explicit_opportunity_type

    # Invalid legacy scalar values should not block a later, valid voice
    # answer from filling the field. Do not alter valid existing data.
    if merged.get("current_role") and not _is_actual_job_role(
        merged.get("current_role")
    ):
        merged["current_role"] = ""
    if merged.get("location") and not _is_actual_location(merged.get("location")):
        merged["location"] = ""

    # An explicit current role/company pair from Voice Intake describes the
    # candidate's latest employment, so it takes precedence over resume scalars.
    # This is deliberately limited to the pair: other profile fields retain their
    # existing merge behavior.
    voice_role = (voice.get("current_role") or "").strip()
    voice_company = (voice.get("current_company") or "").strip()
    existing_role = (merged.get("current_role") or "").strip()
    if voice_role and voice_company:
        merged["current_role"] = voice_role
        merged["current_company"] = voice_company
    else:
        # Fill missing scalar fields when Voice Intake does not supply an explicit
        # current-job pair.
        for key in ("current_company", "location"):
            if voice.get(key) and not merged.get(key):
                merged[key] = voice[key]

    # Without a company, retain the conservative historical role behavior.
    if voice_role and not voice_company:
        if not existing_role:
            merged["current_role"] = voice_role
        elif _is_more_specific_role(existing_role, voice_role):
            merged["current_role"] = voice_role

    # Location is independent from current employment and can still fill a gap.
    if voice.get("location") and not merged.get("location"):
        merged["location"] = voice["location"]

    # experience_years: fill if missing
    if (
        voice.get("experience_years") is not None
        and not merged.get("experience_years")
    ):
        try:
            merged["experience_years"] = float(voice["experience_years"])
        except (TypeError, ValueError):
            pass

    # Store voice-only fields in raw_data (no new DB columns needed)
    existing_raw = merged.get("raw_data") or {}
    if isinstance(existing_raw, str):
        try:
            existing_raw = json.loads(existing_raw)
        except Exception:
            existing_raw = {}
    raw_data = dict(existing_raw)
    voice_profile_fields = set(raw_data.get("voice_profile_fields") or [])
    for field in (
        "current_role",
        "current_company",
        "location",
        "experience_years",
        "skills",
        "work_experience",
        "education",
        "summary",
    ):
        if voice.get(field) not in (None, "", []):
            voice_profile_fields.add(field)
    raw_data["voice_profile_fields"] = sorted(voice_profile_fields)

    if voice.get("availability"):
        raw_data["availability"] = (
            _normalize_availability_value(voice["availability"])
            or str(voice["availability"]).strip()
        )
    if voice.get("salary_expectation"):
        raw_data["salary_expectation"] = str(voice["salary_expectation"]).strip()
    explicit_country = _clean_str(voice.get("country"))
    explicit_country_code = country_code(voice.get("country_code") or explicit_country)
    if explicit_country and explicit_country_code:
        raw_data["country"] = explicit_country
        raw_data["country_code"] = explicit_country_code
    # Keep each stated preference in raw_data as a durable fallback for older
    # candidates, while _upsert_candidate_preferences writes the canonical row.
    preference_fields = (
        "remote_preference",
        "preferred_industries",
        "employment_types",
        "preferred_locations",
        "expected_salary",
        "willing_to_relocate",
        "open_to_opportunities",
    )
    for field in preference_fields:
        value = voice.get(field)
        if value is not None and value != "" and value != []:
            raw_data[field] = value
    existing_pr = raw_data.get("preferred_roles") or []
    raw_data = _classify_role_and_employment_preferences(
        existing_pr + (voice.get("preferred_roles") or []),
        (raw_data.get("employment_types") or [])
        + (voice.get("employment_types") or []),
        raw_data,
    )
    raw_data["certifications"] = _candidate_certification_sources(
        merged,
        voice.get("certifications") or [],
    )
    if voice.get("additional_information"):
        raw_data["additional_information"] = voice["additional_information"]
    if isinstance(voice.get("hobbies"), list):
        raw_data["hobbies"] = list(
            dict.fromkeys(
                [
                    *(raw_data.get("hobbies") or raw_data.get("interests") or []),
                    *voice["hobbies"],
                ]
            )
        )
    if (
        raw_data.get("projects")
        or voice.get("projects")
        or _projects_explicitly_named_in_work_experience(voice.get("work_experience"))
    ):
        raw_data["projects"] = _merge_projects(
            raw_data.get("projects"),
            [
                *(voice.get("projects") or []),
                *_projects_explicitly_named_in_work_experience(
                    voice.get("work_experience")
                ),
            ],
        )

    # Merge lists after raw_data is normalized so certifications can be excluded
    # from the skill list when they are clearly certifications.
    merged["skills"] = _merge_skills(
        merged.get("skills") or [],
        voice.get("skills") or [],
        certifications=raw_data.get("certifications") or [],
    )
    merged["work_experience"] = _merge_work_experience(
        merged.get("work_experience") or [],
        _voice_roles_to_merge(
            merged.get("work_experience") or [], voice.get("work_experience") or []
        ),
    )
    merged["education"] = _merge_education(
        merged.get("education") or [], voice.get("education") or []
    )

    merged["raw_data"] = raw_data
    merged["summary"] = _build_merged_candidate_summary(merged, voice)
    return merged


def _normalize_preferred_roles(roles: Any) -> list[str]:
    """Normalize role preference strings for idempotent persistence."""
    if not isinstance(roles, list):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for role in roles:
        if not isinstance(role, str):
            continue
        cleaned = role.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
    return _classify_role_and_employment_preferences(normalized).get(
        "preferred_roles", []
    )


def _normalize_preference_list(values: Any) -> list[str]:
    """Normalize a preference list without manufacturing a preference."""
    if isinstance(values, str):
        values = [values]
    return _normalize_preferred_roles(values)


def _normalize_employment_types(values: Any) -> list[str]:
    """Normalize employment labels without routing them through role filtering."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        key = " ".join(value.casefold().split())
        canonical = _EMPLOYMENT_TYPE_ALIASES.get(key)
        if canonical is None:
            if re.search(r"\bfull\s*[- ]?time\b", key):
                canonical = "Full-time"
            elif re.search(r"\bpart\s*[- ]?time\b", key):
                canonical = "Part-time"
            elif re.search(r"\bcontract(?:\s+work)?\b", key):
                canonical = "Contract"
            elif re.search(r"\bfreelance(?:\s+work)?\b", key):
                canonical = "Freelance"
        if canonical and canonical not in seen:
            normalized.append(canonical)
            seen.add(canonical)
    return normalized

async def _upsert_candidate_preferences(
    candidate_id: str,
    voice: dict,
    db: Any = None,
) -> None:
    """
    Persist voice-derived preferences into the existing candidate_preferences table.

    This keeps the canonical preferences row aligned with the profile payload
    while remaining idempotent across repeated cumulative submissions.
    """
    classified = _classify_role_and_employment_preferences(
        voice.get("preferred_roles"), voice.get("employment_types"), voice
    )
    preferred_roles = classified.get("preferred_roles", [])
    preferred_locations = _normalize_preference_list(voice.get("preferred_locations"))
    preferred_industries = _normalize_preference_list(voice.get("preferred_industries"))
    employment_types = classified.get("employment_types", [])
    remote_preference = _clean_str(voice.get("remote_preference"))
    expected_salary = _clean_str(
        voice.get("expected_salary") or voice.get("salary_expectation")
    )
    willing_to_relocate = voice.get("willing_to_relocate")
    open_to_opportunities = voice.get("open_to_opportunities")
    notice_period = _availability_to_notice_period(
        voice.get("notice_period") or voice.get("availability")
    )
    if not any(
        (
            preferred_roles,
            preferred_locations,
            preferred_industries,
            employment_types,
            remote_preference,
            expected_salary,
            notice_period,
            willing_to_relocate is not None,
            open_to_opportunities is not None,
        )
    ):
        return

    async with _preference_session(db) as db:
        row = await db.execute(
            text(
                "SELECT id, preferred_roles, preferred_locations, "
                "preferred_industries, "
                "employment_types, remote_preference, expected_salary, "
                "willing_to_relocate, open_to_opportunities, notice_period FROM candidate_preferences "
                "WHERE candidate_id = :cid LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        existing = row.mappings().fetchone()

    if existing:
        existing_classified = _classify_role_and_employment_preferences(
            existing.get("preferred_roles") or [],
            existing.get("employment_types") or [],
        )
        existing_roles = existing_classified.get("preferred_roles", [])
        merged_roles = _normalize_preferred_roles(existing_roles + preferred_roles)
        list_fields = {
            "preferred_locations": preferred_locations,
            "preferred_industries": preferred_industries,
            "employment_types": employment_types,
        }
        merged_notice_period = notice_period or (existing.get("notice_period") or "")

        set_parts = []
        params: dict[str, Any] = {"cid": candidate_id}
        if merged_roles != existing_roles:
            set_parts.append("preferred_roles = CAST(:preferred_roles AS jsonb)")
            params["preferred_roles"] = json.dumps(merged_roles)
        if merged_notice_period != (existing.get("notice_period") or ""):
            set_parts.append("notice_period = :notice_period")
            params["notice_period"] = merged_notice_period
        for field, incoming in list_fields.items():
            old = (
                existing_classified.get("employment_types", [])
                if field == "employment_types"
                else _normalize_preference_list(existing.get(field) or [])
            )
            combined = (
                _normalize_employment_types(old + incoming)
                if field == "employment_types"
                else _normalize_preference_list(old + incoming)
            )
            if combined != old:
                set_parts.append(f"{field} = CAST(:{field} AS jsonb)")
                params[field] = json.dumps(combined)
        for field, incoming in (
            ("remote_preference", remote_preference),
            ("expected_salary", expected_salary),
        ):
            if incoming and incoming != (existing.get(field) or ""):
                set_parts.append(f"{field} = :{field}")
                params[field] = incoming
        if willing_to_relocate is not None and willing_to_relocate != existing.get(
            "willing_to_relocate"
        ):
            set_parts.append("willing_to_relocate = :willing_to_relocate")
            params["willing_to_relocate"] = bool(willing_to_relocate)
        if open_to_opportunities is not None and open_to_opportunities != existing.get(
            "open_to_opportunities"
        ):
            set_parts.append("open_to_opportunities = :open_to_opportunities")
            params["open_to_opportunities"] = bool(open_to_opportunities)
        if not set_parts:
            return
        set_parts.append("updated_at = now()")
        async with _preference_session(db) as db:
            await db.execute(
                text(
                    f"UPDATE candidate_preferences SET {', '.join(set_parts)} WHERE candidate_id = :cid"
                ),
                params,
            )
        return

    insert_params = {
        "id": str(uuid.uuid4()),
        "cid": candidate_id,
        "preferred_roles": json.dumps(preferred_roles),
        "preferred_locations": json.dumps(preferred_locations),
        "preferred_industries": json.dumps(preferred_industries),
        "employment_types": json.dumps(employment_types),
        "remote_preference": remote_preference or None,
        "expected_salary": expected_salary or None,
        "willing_to_relocate": willing_to_relocate,
        "open_to_opportunities": (
            True if open_to_opportunities is None else bool(open_to_opportunities)
        ),
        "notice_period": notice_period or None,
    }
    async with _preference_session(db) as db:
        await db.execute(
            text(
                "\n                INSERT INTO candidate_preferences\n       "
                "             (id, candidate_id, preferred_roles, preferred"
                "_locations, preferred_industries,\n                     emp"
                "loyment_types, remote_preference, expected_salary, willing"
                "_to_relocate, open_to_opportunities,\n                     notice_period, created_"
                "at, updated_at)\n                VALUES\n                   "
                " (:id, :cid, CAST(:preferred_roles AS jsonb), CAST(:prefer"
                "red_locations AS jsonb),\n                     CAST(:prefer"
                "red_industries AS jsonb), CAST(:employment_types AS jsonb)"
                ",\n                     :remote_preference, :expected_salar"
                "y, :willing_to_relocate, :open_to_opportunities, :notice_period, now(), now())\n   "
                "         "
            ),
            insert_params,
        )
# End of candidate profile workflow definitions.
