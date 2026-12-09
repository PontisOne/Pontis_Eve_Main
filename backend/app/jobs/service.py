"""Jobs-domain helpers and recommendation persistence."""

import html
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from app.job_ingestion.lifecycle import candidate_visible_where
from app.job_ingestion.normalize import normalize_opportunity_type as _normalize_opportunity_type
from skill_normalization import canonical_skill_key

SessionLocal = None
_parse_raw_data = None
_normalize_skills = None
_candidate_storage_dir = None
_resolve_candidate_document_path = None

logger = logging.getLogger(__name__)

_NON_SKILL_REQUIREMENT = re.compile(
    r"\b(?:responsibilities|responsibility|duties|role|roles|about|company|team|location|salary|benefits|years?|experience|travel|degree|clearance|remote|onsite|on-site|hybrid)\b",
    re.I,
)
_RECOMMENDATION_RETRY_DELAYS = [30, 60, 120, 300, 900, 1800]
_RECOMMENDATION_RETRY_MAX_ATTEMPTS = len(_RECOMMENDATION_RETRY_DELAYS)
_RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS = 300


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


def _application_resume_filename(company_name: str, candidate_name: str) -> str:
    """Human-readable, filesystem-safe name for a company-specific resume."""

    def part(value: str) -> str:
        value = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
        return value or "unknown"

    return f"{part(company_name)}_{part(candidate_name)}.pdf"

def _application_resume_storage_key(recommendation_id: str, filename: str) -> str:
    """Return the DB value, relative to the candidate document root."""
    return f"application_resumes/{recommendation_id}/{filename}"

def _resolve_application_resume_storage_key(
    candidate_id: str, storage_key: Any
) -> Path | None:
    """Resolve a canonical, slash-delimited relative application-resume key."""
    if not isinstance(storage_key, str) or not storage_key.strip():
        return None
    if storage_key.startswith(("/", "\\")) or re.match(
        r"^[A-Za-z]:[\\\\/]", storage_key
    ):
        return None
    # Path() treats a Windows separator as a normal character on Linux, so
    # normalize both styles before applying the candidate-volume boundary.
    parts = [part for part in re.split(r"[\\\\/]+", storage_key.strip()) if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    # New rows store a candidate-relative canonical key.  Old rows were
    # relative directly to the application-resume volume; retain that read
    # compatibility without permitting a path outside the candidate volume.
    if parts[0] == "application_resumes":
        parts = parts[1:]
    if not parts:
        return None
    root = (_candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    path = (root.joinpath(*parts)).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path

def _resolve_application_resume_path(
    candidate_id: str,
    storage_key: Any,
    *,
    recommendation_id: str | None = None,
    resume_id: str | None = None,
    filename: str | None = None,
    recover_legacy: bool = False,
    diagnostics: dict[str, Any] | None = None,
) -> Path | None:
    """Resolve the one candidate/job-specific application-resume location.

    New rows use ``<recommendation id>/<display filename>``.  That makes the
    DB reference portable and prevents two applications with equal display
    filenames from sharing a file.  Legacy deployments used ``<rec>.pdf`` or
    stale absolute paths, so View can recover only those candidate-owned,
    deterministic alternatives.
    """
    root = (_candidate_storage_dir(candidate_id) / "application_resumes").resolve()
    canonical_relative_path = (
        _application_resume_storage_key(recommendation_id, filename)
        if recommendation_id and filename
        else None
    )
    if diagnostics is not None:
        diagnostics.update(
            {
                "persistent_root": str(root),
                "canonical_relative_path": canonical_relative_path,
                "legacy_fallbacks": [],
            }
        )
    path = _resolve_application_resume_storage_key(candidate_id, storage_key)
    # Old rows may contain a mounted-volume absolute path. Their basename is
    # still a useful legacy key, but never an authority outside DOCS_DIR.
    if not path:
        path = _resolve_candidate_document_path(
            candidate_id, "application_resumes", storage_key
        )
    if path and path.exists():
        if diagnostics is not None:
            diagnostics["selected_path"] = str(path)
        return path
    if not recover_legacy:
        return path

    keys = []
    if recommendation_id and filename:
        keys.append(_application_resume_storage_key(recommendation_id, filename))
    if recommendation_id:
        keys.append(f"{recommendation_id}.pdf")  # pre-canonical storage
    if resume_id and filename:
        keys.append(_application_resume_storage_key(resume_id, filename))
    if resume_id:
        keys.append(f"{resume_id}.pdf")
    for key in keys:
        recovered = _resolve_application_resume_storage_key(candidate_id, key)
        if diagnostics is not None:
            diagnostics["legacy_fallbacks"].append(
                str(recovered) if recovered else f"invalid:{key}"
            )
        if recovered and recovered.exists() and recovered.is_file():
            if diagnostics is not None:
                diagnostics["selected_path"] = str(recovered)
            return recovered

    # Do not search by filename.  Even a unique current match could belong to
    # a different recommendation after data cleanup or a prior generic-name
    # bug.  Recovery must remain constrained to explicit recommendation or
    # application-resume IDs above.
    if diagnostics is not None:
        diagnostics["selected_path"] = str(path) if path else None
    return path

def _application_resume_path(
    candidate_id: str, recommendation_id: str, filename: str
) -> Path:
    """Canonical resolver used by both application-resume save and View."""
    path = _resolve_application_resume_path(
        candidate_id, _application_resume_storage_key(recommendation_id, filename)
    )
    if not path:
        raise ValueError("Invalid application resume storage key")
    return path

def _job_required_skills(
    job_skills: Any,
    skills_required: Any = None,
    description: Any = None,
    requirements: Any = None,
    structured_data: Any = None,
    job_fields: Any = None,
) -> list[str]:
    """Collect and normalize the selected job's required skill evidence."""
    declared: list[Any] = []

    # These are attributes, rather than a vocabulary of technologies: ATSes use
    # them at arbitrary nesting levels for their normalized skill payloads.
    skill_field_names = {
        "skills",
        "skill",
        "skills_required",
        "required_skills",
        "requiredskills",
        "technical_skills",
        "technicalskills",
        "key_skills",
        "keyskills",
        "technologies",
        "technology",
        "frameworks",
        "languages",
        "tools",
        "qualifications_skills",
        "normalized_skills",
    }

    def add(value: Any, *, allowed: bool = True) -> None:
        if value is None:
            return
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except (TypeError, ValueError):
                decoded = value
            if decoded is not value:
                add(decoded, allowed=allowed)
            else:
                # Corrupt serialized ATS payloads are not a skill label.
                if allowed and not value.lstrip().startswith(("{", "[")):
                    declared.extend(_normalize_skills(value))
        elif isinstance(value, dict):
            for key, child in value.items():
                # Traverse nested normalized/ATS payloads, but only admit
                # values that live beneath an explicitly skill-shaped field.
                # A skill-shaped key may occur below arbitrary ATS wrapper
                # objects (for example job.qualification.required_skills).
                # Reaching that key authorizes its values even when its
                # parents were only containers rather than skill fields.
                child_allowed = (
                    allowed
                    or str(key).replace("-", "_").casefold() in skill_field_names
                )
                if child_allowed or isinstance(child, (dict, list, tuple, set)):
                    add(child, allowed=child_allowed)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                if isinstance(item, dict):
                    if allowed:
                        add(item.get("name") or item.get("skill") or item.get("title"))
                    else:
                        add(item, allowed=False)
                else:
                    add(item, allowed=allowed)

    # Prefer structured/declared ATS fields over inference from prose.
    add(job_skills)
    add(skills_required)
    add(structured_data, allowed=False)
    add(job_fields, allowed=False)

    # ATS/voice structured fields are often partial (for example they may
    # contain one primary language while the JD lists its framework and data
    # stores).  Add explicitly-required JD skills to those declared fields;
    # do not let a non-empty partial payload suppress the JD.  This is
    # guidance only and intentionally leaves match scoring unchanged.
    try:
        declared.extend(
            _extract_required_skills_from_jd(
                "\n".join(
                    part
                    for part in (str(requirements or ""), str(description or ""))
                    if part
                )
            )
        )
    except Exception:
        pass

    return _normalize_skills(declared)

def _candidate_profile_skills(candidate: dict) -> list[str]:
    """Collect all persisted candidate skill evidence, without mining prose."""
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    skill_keys = {
        "skills",
        "skill",
        "technical_skills",
        "key_skills",
        "competencies",
        "technologies",
        "technology",
        "tools",
        "frameworks",
        "languages",
    }
    evidence: list[Any] = [candidate.get("skills") or []]

    def collect(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                normalized_key = str(child_key).replace("-", "_").casefold()
                if normalized_key in skill_keys:
                    evidence.append(child)
                # Voice/intake data frequently nests its explicit skill fields.
                if isinstance(child, (dict, list, tuple, set)):
                    collect(child, normalized_key)

    collect(parsed)
    collect(raw)
    return _normalize_skills(evidence)

def _extract_required_skills_from_jd(job_text: str) -> list[str]:
    """Extract items from explicit required/qualification portions of a JD.

    This intentionally does not scan arbitrary company/product prose.  It is a
    fallback only when the job does not supply structured skill fields.
    """
    # ATS feeds commonly store an entire rich-text JD in one database string.
    # Turn the structural HTML/Markdown delimiters into lines before looking
    # for a qualifications section; otherwise a valid section and every one
    # of its bullets are invisible to the line-based parser below.
    text_value = html.unescape(str(job_text or ""))
    # Some imports retain JSON-style line separators as literal characters.
    # Treat those exactly like physical line breaks before parsing sections.
    text_value = text_value.replace("\\n", "\n").replace("\\r", "\r")
    text_value = re.sub(
        r"</?(?:p|li|ul|ol|h[1-6]|br)\b[^>]*>", "\n", text_value, flags=re.I
    )
    text_value = re.sub(r"<[^>]+>", "", text_value)
    text_value = re.sub(r"\*\*([^*]+)\*\*", r"\n\1\n", text_value)
    text_value = re.sub(r"(?<!^)[ \t]+[*â€¢][ \t]+", "\n", text_value)
    lines = [line.strip(" \t-â€¢*") for line in text_value.splitlines()]
    collecting = False
    extracted: list[str] = []
    # Some ATS feeds label their explicit skill list "Competencies" instead
    # of "Requirements".  Treat that as the same authoritative JD section;
    # this is still intentionally not a scan of arbitrary role prose.
    markers = re.compile(
        "\\b(?:requirements?|required qualifications?|must[- ]"
        "have|minimum qualifications?|what you (?:need|bring)"
        "|competencies)\\b",
        re.I,
    )
    stop = re.compile(
        "\\b(?:preferred|nice to have|benefits|why join|what w"
        "e offer|about (?:us|the role)|responsibilities)\\b",
        re.I,
    )
    for line in lines:
        if not line:
            continue
        if markers.search(line):
            collecting = True
            line = re.sub(
                "^.*?(?:requirements?|required qualifications?|must[-"
                " ]have|minimum qualifications?|what you (?:need|brin"
                "g)|competencies)\\s*:?\\s*",
                "",
                line,
                flags=re.I,
            )
        elif collecting and stop.search(line):
            break
        if not collecting:
            continue
        # Preserve examples in an otherwise descriptive competency item.  For
        # example, ``relational databases (viz: PostgreSQL, SQL)`` should
        # contribute the explicitly named technologies, not the prose label.
        line = re.sub(
            r"[^,;]*\(\s*(?:e\.?g\.?|eg|viz\.?)\s*:?\s*([^)]+)\)",
            r"\1",
            line,
            flags=re.I,
        )
        for item in re.split(r"[,;â€¢]|\band\b", line, flags=re.I):
            item = re.sub(
                "^(?:(?:strong|proven|demonstrated)\\s+)?(?:hands[- ]o"
                "n\\s+)?(?:experience|proficiency|knowledge|expertise|"
                "familiarity)\\s+(?:with|of|in\\s+(?:designing|building"
                ")\\s+|designing\\s+|building\\s+)\\s*",
                "",
                item.strip(" .:-()"),
                flags=re.I,
            )
            item = re.sub(
                r"^\d+\+?\s+years?\s+(?:of\s+)?(?:experience\s+)?(?:with|in)\s+",
                "",
                item,
                flags=re.I,
            )
            item = re.sub(r"^(?:the|a|an)\s+", "", item, flags=re.I)
            item = re.sub(
                r"\s+(?:framework|technology|platform|tool)s?$", "", item, flags=re.I
            )
            if 1 < len(item) <= 60 and not _NON_SKILL_REQUIREMENT.search(item):
                # A bullet can contain a short skill list; preserve technical
                # multi-word names while rejecting sentence-like prose.
                if len(item.split()) <= 5:
                    extracted.append(item)
    return _normalize_skills(extracted)

def _job_missing_requirements(
    job_skills: Any,
    requirements: Any,
    candidate: dict,
    experience_required: Any = None,
    *,
    skills_required: Any = None,
    description: Any = None,
    structured_data: Any = None,
    job_fields: Any = None,
) -> dict:
    """Explain selected-job gaps without altering matcher scores."""

    def clean(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip()

    def skill_key(value: Any) -> str:
        """Return a comparison key while retaining meaningful skill symbols.

        Dots, whitespace, underscores, and hyphens are presentation variants
        for names such as ``React.js``, ``React JS``, and ``ReactJS``.  Keep
        symbols such as ``+`` and ``#`` so distinct skills (for example C++
        and C#) are not collapsed together.
        """
        return canonical_skill_key(clean(value))

    def skill_name(skill: Any) -> str:
        return clean(skill.get("name") if isinstance(skill, dict) else skill)

    # Include canonical profile skills plus explicit uploaded-resume/voice
    # skill snapshots that are candidate evidence but may not yet have been
    # merged into the canonical column.
    current_skills = _candidate_profile_skills(candidate)
    known = {
        skill_key(skill_name(skill))
        for skill in current_skills
        if skill_key(skill_name(skill))
    }
    missing_skills = []
    seen_job_skills = set()
    required_skills = _job_required_skills(
        job_skills,
        skills_required,
        description,
        requirements,
        structured_data,
        job_fields,
    )
    for raw_skill in required_skills:
        skill = skill_name(raw_skill)
        key = skill_key(skill)
        if skill and key and key not in known and key not in seen_job_skills:
            missing_skills.append(skill)
            seen_job_skills.add(key)
    # Requirement prose is supplied as context for confirmation; it is never added to a profile.
    requirement_text = clean(requirements)
    requirement_lines = [
        line.strip(" -â€¢\t")
        for line in re.split(r"[\r\n]+|(?<=[.!?])\s+", requirement_text)
        if len(line.strip(" -â€¢\t")) > 3
    ]
    # Lever and other ATS feeds can provide qualification lists only inside
    # the full JD, leaving the legacy ``requirements`` column empty.  When
    # that happens, return the same extracted requirement labels used for the
    # display-only missing-skill guidance instead of an empty companion list.
    if not requirement_lines:
        requirement_lines = required_skills
    # Experience requirements are guidance only.  They are deliberately not
    # inferred into the profile or treated as candidate-provided evidence.
    experience_requirement = clean(experience_required)
    return {
        "missing_skills": missing_skills,
        "requirements": requirement_lines[:8],
        "experience_requirement": experience_requirement or None,
    }

async def _get_job_match_improvement_row(candidate_id: str, rec_id: str) -> dict:
    """Load the selected recommendation's job context after verifying ownership."""
    async with SessionLocal() as db:
        result = await db.execute(
            text(f"""
            SELECT cjr.match_score, jd.*
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid
              AND cjr.hidden_at IS NULL
              AND {candidate_visible_where("jd")}
            LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        row = result.mappings().fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Recommendation not found.")
    return dict(row)

async def _schedule_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    error: str | None = None,
    *,
    immediate: bool = False,
    delay_seconds: int | None = None,
    claim_voice_completion: bool = False,
) -> bool | None:
    """Upsert one durable retry row, superseding older target revisions."""
    delay = 0 if immediate else (
        _RECOMMENDATION_RETRY_DELAYS[0] if delay_seconds is None else delay_seconds
    )
    async with SessionLocal() as db:
        if claim_voice_completion:
            existing_result = await db.execute(
                text("""
                    SELECT target_revision, status, last_error
                    FROM candidate_recommendation_refresh_retries
                    WHERE candidate_id = :cid
                    FOR UPDATE
                """),
                {"cid": candidate_id},
            )
            existing = existing_result.mappings().first()
            if existing and int(existing["target_revision"]) >= int(target_revision):
                same_revision = int(existing["target_revision"]) == int(target_revision)
                reactivatable = (
                    same_revision
                    and existing["status"] == "failed"
                    and existing["last_error"] == "profile_not_ready"
                )
                if not reactivatable:
                    await db.commit()
                    return False
                await db.execute(
                    text("""
                        UPDATE candidate_recommendation_refresh_retries
                        SET status = 'pending', attempt_count = 0,
                            next_retry_at = now(), last_error = :error,
                            claim_token = NULL, claimed_at = NULL,
                            completed_at = NULL, updated_at = now()
                        WHERE candidate_id = :cid
                          AND target_revision = :revision
                          AND status = 'failed'
                          AND last_error = 'profile_not_ready'
                    """),
                    {
                        "cid": candidate_id,
                        "revision": target_revision,
                        "error": error,
                    },
                )
                await db.commit()
                return True

        await db.execute(
            text("""
                INSERT INTO candidate_recommendation_refresh_retries
                    (candidate_id, target_revision, status, attempt_count,
                     next_retry_at, last_error, updated_at)
                VALUES
                    (:cid, :revision, 'pending', 0,
                     now() + :delay * interval '1 second', :error, now())
                ON CONFLICT (candidate_id) DO UPDATE
                SET target_revision = EXCLUDED.target_revision,
                    status = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN 'pending'
                        WHEN candidate_recommendation_refresh_retries.status = 'failed'
                             AND candidate_recommendation_refresh_retries.last_error =
                             'profile_not_ready' THEN 'pending'
                        ELSE candidate_recommendation_refresh_retries.status
                    END,
                    attempt_count = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN 0
                        WHEN candidate_recommendation_refresh_retries.status = 'failed'
                             AND candidate_recommendation_refresh_retries.last_error =
                             'profile_not_ready' THEN 0
                        ELSE candidate_recommendation_refresh_retries.attempt_count
                    END,
                    next_retry_at = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision
                        THEN EXCLUDED.next_retry_at
                        WHEN candidate_recommendation_refresh_retries.status = 'failed'
                             AND candidate_recommendation_refresh_retries.last_error =
                             'profile_not_ready' THEN EXCLUDED.next_retry_at
                        ELSE candidate_recommendation_refresh_retries.next_retry_at
                    END,
                    last_error = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             <= EXCLUDED.target_revision
                        THEN EXCLUDED.last_error
                        ELSE candidate_recommendation_refresh_retries.last_error
                    END,
                    updated_at = now(),
                    completed_at = CASE
                        WHEN candidate_recommendation_refresh_retries.target_revision
                             < EXCLUDED.target_revision THEN NULL
                        WHEN candidate_recommendation_refresh_retries.status = 'failed'
                             AND candidate_recommendation_refresh_retries.last_error =
                             'profile_not_ready' THEN NULL
                        ELSE candidate_recommendation_refresh_retries.completed_at
                    END
            """),
            {"cid": candidate_id, "revision": target_revision, "delay": delay, "error": error},
        )
        await db.commit()
        return True if claim_voice_completion else None


async def _schedule_recommendation_refresh_retry_in_transaction(
    db,
    candidate_id: str,
    target_revision: int,
    error: str = "voice_intake_completed",
    *,
    immediate: bool = True,
) -> bool:
    """Persist the completion hand-off inside the caller's DB transaction."""
    delay = 0 if immediate else _RECOMMENDATION_RETRY_DELAYS[0]
    inserted = await db.execute(
        text("""
            INSERT INTO candidate_recommendation_refresh_retries
                (candidate_id, target_revision, status, attempt_count,
                 next_retry_at, last_error, updated_at)
            VALUES (:cid, :revision, 'pending', 0,
                    now() + :delay * interval '1 second', :error, now())
            ON CONFLICT (candidate_id) DO NOTHING
            RETURNING candidate_id
        """),
        {
            "cid": candidate_id,
            "revision": target_revision,
            "delay": delay,
            "error": error,
        },
    )
    if inserted.scalar_one_or_none() is not None:
        return True

    existing = await db.execute(
        text("""
            SELECT target_revision, status, last_error
            FROM candidate_recommendation_refresh_retries
            WHERE candidate_id = :cid
            FOR UPDATE
        """),
        {"cid": candidate_id},
    )
    row = existing.mappings().first()
    if not row:
        raise RuntimeError("retry hand-off disappeared during completion transaction")
    if int(row["target_revision"]) > int(target_revision):
        return False
    if (
        int(row["target_revision"]) == int(target_revision)
        and row["status"] == "failed"
        and row["last_error"] == "profile_not_ready"
    ):
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'pending', attempt_count = 0,
                    next_retry_at = now(), last_error = :error,
                    claim_token = NULL, claimed_at = NULL,
                    completed_at = NULL, updated_at = now()
                WHERE candidate_id = :cid
                  AND target_revision = :revision
                  AND status = 'failed'
                  AND last_error = 'profile_not_ready'
            """),
            {"cid": candidate_id, "revision": target_revision, "error": error},
        )
        return True
    if int(row["target_revision"]) == int(target_revision):
        return False

    updated = await db.execute(
        text("""
            UPDATE candidate_recommendation_refresh_retries
            SET target_revision = :revision, status = 'pending',
                attempt_count = 0, next_retry_at = now(),
                last_error = :error, claim_token = NULL, claimed_at = NULL,
                completed_at = NULL, updated_at = now()
            WHERE candidate_id = :cid
              AND target_revision < :revision
              AND status <> 'running'
        """),
        {"cid": candidate_id, "revision": target_revision, "error": error},
    )
    return getattr(updated, "rowcount", 0) == 1

async def _claim_due_recommendation_refreshes(limit: int = 20) -> list[dict[str, Any]]:
    """Claim due rows durably; stale running claims are reclaimable."""
    claim_token = str(uuid.uuid4())
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                WITH due AS (
                    SELECT candidate_id
                    FROM candidate_recommendation_refresh_retries
                    WHERE (status = 'pending' AND next_retry_at <= now())
                       OR (status = 'running' AND claimed_at <
                           now() - (:timeout * interval '1 second'))
                    ORDER BY next_retry_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT :limit
                )
                UPDATE candidate_recommendation_refresh_retries retry
                SET status = 'running', claim_token = CAST(:token AS uuid),
                    claimed_at = now(), updated_at = now()
                FROM due
                WHERE retry.candidate_id = due.candidate_id
                RETURNING retry.candidate_id, retry.target_revision,
                          retry.attempt_count, retry.claim_token
            """),
            {"timeout": _RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS, "limit": limit, "token": claim_token},
        )
        rows = [dict(row) for row in result.mappings().all()]
        await db.commit()
        return rows

async def _complete_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    claim_token: str,
    last_error: str | None = None,
) -> None:
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'succeeded', completed_at = now(),
                    last_error = :last_error, updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running'
                  AND claim_token = CAST(:token AS uuid)
            """),
            {"cid": candidate_id, "revision": target_revision, "token": claim_token,
             "last_error": last_error},
        )
        await db.commit()

async def _reschedule_contention_retry(
    candidate_id: str, target_revision: int, delay_seconds: int = 5
) -> None:
    """Retry lease contention without consuming a refresh failure attempt."""
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'pending', next_retry_at = now() + :delay * interval '1 second',
                    updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running'
            """),
            {"cid": candidate_id, "revision": target_revision, "delay": delay_seconds},
        )
        await db.commit()

async def _fail_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    attempt_count: int,
    claim_token: str,
    error: str,
) -> None:
    permanent = attempt_count >= _RECOMMENDATION_RETRY_MAX_ATTEMPTS
    delay = _RECOMMENDATION_RETRY_DELAYS[min(attempt_count, len(_RECOMMENDATION_RETRY_DELAYS) - 1)]
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = :status,
                    attempt_count = :attempts,
                    next_retry_at = now() + :delay * interval '1 second',
                    last_error = :error, updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running' AND claim_token = CAST(:token AS uuid)
            """),
            {"status": "failed" if permanent else "pending", "attempts": attempt_count,
             "delay": delay, "error": error, "cid": candidate_id,
             "revision": target_revision, "token": claim_token},
        )
        await db.commit()
    if permanent:
        logger.error(
            "[matching-retry] permanently failed candidate=%s revision=%s attempts=%s error=%s",
            candidate_id, target_revision, attempt_count, error,
        )


async def _terminate_recommendation_refresh_retry(
    candidate_id: str,
    target_revision: int,
    claim_token: str,
    error: str,
) -> None:
    """Persist a terminal refresh outcome without scheduling another attempt."""
    async with SessionLocal() as db:
        await db.execute(
            text("""
                UPDATE candidate_recommendation_refresh_retries
                SET status = 'failed', completed_at = now(),
                    last_error = :error, updated_at = now()
                WHERE candidate_id = :cid AND target_revision = :revision
                  AND status = 'running' AND claim_token = CAST(:token AS uuid)
            """),
            {"cid": candidate_id, "revision": target_revision,
             "token": claim_token, "error": error},
        )
        await db.commit()
