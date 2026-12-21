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
_INCOMPLETE_REQUIREMENT = re.compile(
    r"^(?:or|and|when|if|to|with|for|of|that|which)\b|"
    r"\b(?:can|will|must)\s+(?:guide|own|help|ensure|enable|support|work)\b|"
    r"\b(?:customers?|partners?)\s+(?:deploy|adopt|identify|engage)\b|"
    r"\bown\s+problems?\b",
    re.I,
)
_DELIVERABLE_OR_CONTEXT = re.compile(
    r"\b(?:enablement\s+plan|path\s+to\s+production|customer\s+opportunities|"
    r"end\s+customer|specialist\s+resources)\b",
    re.I,
)
_PROFESSIONAL_COMPETENCY = re.compile(
    r"\b(?:communicat(?:e|ion)|leadership|lead|stakeholder|problem[- ]solving|"
    r"collaborat(?:e|ion)|presentation|negotiat(?:e|ion)|mentoring)\b",
    re.I,
)
_TECHNICAL_REQUIREMENT = re.compile(
    r"\b(?:python|javascript|typescript|java|go|rust|sql|api|aws|azure|gcp|"
    r"kubernetes|docker|postgres(?:ql)?|fastapi|django|machine learning|"
    r"deep learning|terraform|git|redis|spark|kafka)\b",
    re.I,
)
_RECOMMENDATION_RETRY_DELAYS = [30, 60, 120, 300, 900, 1800]
_RECOMMENDATION_RETRY_MAX_ATTEMPTS = len(_RECOMMENDATION_RETRY_DELAYS)
_RECOMMENDATION_RETRY_CLAIM_TIMEOUT_SECONDS = 300


# Idempotent mirror of migrations/20261213_recommendation_batches.sql, run by
# startup schema bootstrap so a deploy whose preDeploy migrations did not run
# still gets the table the recommendation read/write paths require.
RECOMMENDATION_BATCHES_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
CREATE TABLE IF NOT EXISTS candidate_recommendation_batches (
    id UUID PRIMARY KEY,
    candidate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    snapshot_revision BIGINT NOT NULL,
    snapshot_hash CHAR(64) NOT NULL,
    refresh_correlation_id TEXT NULL,
    status TEXT NOT NULL DEFAULT 'committed',
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT candidate_recommendation_batches_status_check
        CHECK (status IN ('committed'))
)
""",
    """
CREATE INDEX IF NOT EXISTS idx_candidate_recommendation_batches_candidate
    ON candidate_recommendation_batches (candidate_id, generated_at DESC)
""",
    """
ALTER TABLE candidate_job_recommendations
    ADD COLUMN IF NOT EXISTS batch_id UUID NULL
        REFERENCES candidate_recommendation_batches(id) ON DELETE SET NULL
""",
    """
CREATE INDEX IF NOT EXISTS idx_candidate_job_recommendations_batch
    ON candidate_job_recommendations (batch_id)
""",
)


def _is_undefined_table_error(exc: BaseException) -> bool:
    """True when ``exc`` (or its DBAPI cause) is Postgres SQLSTATE 42P01."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        codes = {getattr(current, "sqlstate", None), getattr(current, "pgcode", None)}
        if "42P01" in codes:
            return True
        if type(current).__name__ == "UndefinedTableError":
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


async def get_current_recommendation_batch_state(
    db: Any, candidate_id: str, current_revision: int
) -> dict[str, Any]:
    """Classify the candidate's persisted recommendation batch.

    Legacy rows remain queryable, but a NULL batch_id is never considered
    current.  This helper is read-only; refresh scheduling remains owned by
    the existing retry/refresh orchestration.

    When the batch schema has not been deployed yet, the candidate is reported
    as ``schema_unavailable`` instead of failing the request with a 500.
    """
    try:
        return await _read_recommendation_batch_state(
            db, candidate_id, current_revision
        )
    except Exception as exc:
        if not _is_undefined_table_error(exc):
            raise
        logger.error(
            "recommendation_batch_schema_missing candidate_id=%s; apply "
            "migrations/20261213_recommendation_batches.sql",
            candidate_id,
        )
        rollback = getattr(db, "rollback", None)
        if rollback is not None:
            try:
                await rollback()
            except Exception:
                logger.debug(
                    "rollback after missing batch schema failed", exc_info=True
                )
        return {
            "state": "schema_unavailable",
            "candidate_revision": int(current_revision),
            "batch_id": None,
            "batch_revision": None,
            "snapshot_hash": None,
            "refresh_correlation_id": None,
            "generated_at": None,
            "legacy_row_count": 0,
            "retry_status": None,
            "retry_error": None,
        }


async def _read_recommendation_batch_state(
    db: Any, candidate_id: str, current_revision: int
) -> dict[str, Any]:
    batch_result = await db.execute(
        text("""
            SELECT id, candidate_id, snapshot_revision, snapshot_hash,
                   refresh_correlation_id, status, generated_at
            FROM candidate_recommendation_batches
            WHERE candidate_id = :cid
            ORDER BY generated_at DESC, id DESC
            LIMIT 1
        """),
        {"cid": candidate_id},
    )
    batch = batch_result.mappings().first()
    legacy_result = await db.execute(
        text("""
            SELECT COUNT(*)
            FROM candidate_job_recommendations
            WHERE candidate_id = :cid AND batch_id IS NULL
        """),
        {"cid": candidate_id},
    )
    legacy_count = int(legacy_result.scalar() or 0)
    retry_result = await db.execute(
        text("""
            SELECT target_revision, status, last_error
            FROM candidate_recommendation_refresh_retries
            WHERE candidate_id = :cid
            LIMIT 1
        """),
        {"cid": candidate_id},
    )
    retry = retry_result.mappings().first()

    if batch and str(batch["status"]) == "committed":
        batch_revision = int(batch["snapshot_revision"])
        if batch_revision == int(current_revision):
            state = "fresh"
        else:
            state = None
    else:
        batch_revision = None
        state = None

    if state is None:
        if retry and int(retry["target_revision"]) == int(current_revision):
            retry_status = str(retry["status"])
            if retry_status == "running":
                state = "stale_refresh_in_progress"
            elif retry_status == "failed":
                state = "refresh_failed"
            else:
                state = "stale_refresh_pending"
        elif legacy_count:
            state = "legacy_unverified"
        else:
            state = "stale_refresh_pending"

    return {
        "state": state,
        "candidate_revision": int(current_revision),
        "batch_id": str(batch["id"]) if batch else None,
        "batch_revision": batch_revision,
        "snapshot_hash": batch["snapshot_hash"] if batch else None,
        "refresh_correlation_id": batch["refresh_correlation_id"] if batch else None,
        "generated_at": batch["generated_at"] if batch else None,
        "legacy_row_count": legacy_count,
        "retry_status": retry["status"] if retry else None,
        "retry_error": retry["last_error"] if retry else None,
    }


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


async def get_recommendation_resume_state(
    candidate_id: str, recommendation_id: str
) -> dict[str, Any] | None:
    """Load only the resume state owned by this candidate/recommendation pair."""
    async with SessionLocal() as db:
        result = await db.execute(
            text("""
                SELECT *
                FROM candidate_recommendation_resumes
                WHERE candidate_id = :cid AND recommendation_id = :rid
                LIMIT 1
            """),
            {"cid": candidate_id, "rid": recommendation_id},
        )
        row = result.mappings().first()
    return dict(row) if row else None


def _application_resume_filename(company_name: str, candidate_name: str) -> str:
    """Human-readable, filesystem-safe name for a company-specific resume."""

    def part(value: str) -> str:
        value = re.sub(r"[^A-Za-z0-9]+", "", str(value or "")).strip()
        return value or "unknown"

    return f"{part(company_name)}_{part(candidate_name)}.pdf"

def _application_resume_company_identity(company: dict[str, Any]) -> str:
    """Return the stable identity shared by a company's job cards."""
    registry_id = str(company.get("company_registry_id") or "").strip()
    if registry_id:
        return f"registry:{registry_id}"
    # Legacy/externally-created jobs may not have registry linkage. Keep this
    # fallback explicit and deterministic rather than using recommendation IDs.
    name = re.sub(
        r"\s+", " ", str(company.get("company_name") or "").strip()
    ).casefold()
    provider = (
        re.sub(
            r"[^a-z0-9]+", "_", str(company.get("ats_type") or "legacy").casefold()
        ).strip("_")
        or "legacy"
    )
    return f"name:{provider}:{name or 'company'}"


def _application_resume_storage_key(company_identity: str, filename: str) -> str:
    """Return the DB value, relative to the candidate document root."""
    safe_identity = (
        re.sub(r"[^a-zA-Z0-9._-]+", "_", company_identity).strip("._")
        or "company"
    )
    return f"application_resumes/{safe_identity}/{filename}"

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

    return [skill for skill in _normalize_skills(declared) if _is_displayable_requirement(skill)]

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


def _bounded_context_value(value: Any, limit: int = 12000) -> Any:
    """Keep LLM context bounded without changing authoritative source data."""
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, list):
        return [_bounded_context_value(item, limit) for item in value[:100]]
    if isinstance(value, dict):
        return {str(key): _bounded_context_value(item, limit) for key, item in list(value.items())[:100]}
    return value


def _skill_names(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, list):
        return []
    names = []
    for item in value:
        name = item.get("name") or item.get("skill") or item.get("title") if isinstance(item, dict) else item
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _skill_tokens(value: Any) -> set[str]:
    return set(re.findall(r"[a-z0-9][a-z0-9+#.]*", str(value or "").casefold()))


def _requirement_category(value: str) -> str:
    """Classify a requirement for display without affecting match scoring."""
    text_value = str(value or "").strip()
    if _TECHNICAL_REQUIREMENT.search(text_value):
        return "technical_skill"
    if _PROFESSIONAL_COMPETENCY.search(text_value):
        return "professional_competency"
    if _INCOMPLETE_REQUIREMENT.search(text_value):
        return "responsibility_or_outcome"
    if len(text_value.split()) >= 4:
        return "domain_or_context"
    return "skill_or_domain"


def _is_displayable_requirement(value: Any) -> bool:
    text_value = re.sub(r"\s+", " ", str(value or "")).strip()
    return bool(
        1 < len(text_value) <= 60
        and not _NON_SKILL_REQUIREMENT.search(text_value)
        and not _INCOMPLETE_REQUIREMENT.search(text_value)
        and not _DELIVERABLE_OR_CONTEXT.search(text_value)
        and not text_value.endswith((",", ";", ":"))
    )


def _skill_source_map(candidate: dict, current_resume: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    sources = [
        ("canonical_profile", candidate.get("skills")),
        ("original_parsed_resume", parsed.get("skills")),
        ("latest_edited_resume", raw.get("edited_resume", {}).get("skills") if isinstance(raw.get("edited_resume"), dict) else None),
        ("confirmed_candidate_information", raw.get("skills")),
        ("work_experience", None),
        ("projects", None),
    ]
    if current_resume:
        sources.append(("current_editable_resume", current_resume.get("skills")))
    result: dict[str, list[dict[str, Any]]] = {}
    for source, values in sources:
        for name in _skill_names(values):
            key = canonical_skill_key(name)
            if key:
                result.setdefault(key, []).append({"source": source, "value": name})
    # Work and project objects are evidence even when they do not have a
    # dedicated skills field; only explicit skill-like fields are collected.
    evidence_collections = {
        "work_experience": candidate.get("work_experience") or parsed.get("work_experience"),
        "projects": candidate.get("projects") or parsed.get("projects"),
        "education": candidate.get("education") or parsed.get("education"),
        "certifications": candidate.get("certifications") or parsed.get("certifications"),
    }
    for source, values in evidence_collections.items():
        if not isinstance(values, list):
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            for field in ("skills", "technologies", "tools", "frameworks", "technical_skills", "competencies"):
                for name in _skill_names(item.get(field)):
                    key = canonical_skill_key(name)
                    if key:
                        result.setdefault(key, []).append({"source": source, "value": name})
    return result


def _preferred_job_skills(job: dict) -> list[str]:
    structured = job.get("structured_data")
    if isinstance(structured, str):
        try:
            structured = json.loads(structured)
        except json.JSONDecodeError:
            structured = {}
    if not isinstance(structured, dict):
        structured = {}
    values: list[str] = []
    for key in ("preferred_skills", "nice_to_have_skills", "preferredSkills"):
        values.extend(_skill_names(structured.get(key)))
    values.extend(_skill_names(job.get("preferred_skills")))
    return list(dict.fromkeys(values))


def classify_resume_job_skills(
    candidate: dict,
    job: dict,
    current_resume: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Classify job skills without changing the matcher or inventing evidence."""
    # Keep general ``skills`` out of the mandatory category.  It is a search /
    # ranking projection and may contain preferred or merely mentioned skills.
    required = _skill_names(job.get("skills_required"))
    preferred = _preferred_job_skills(job)
    required_keys = {canonical_skill_key(name) for name in _skill_names(job.get("skills_required"))}
    preferred_keys = {canonical_skill_key(name) for name in preferred}
    skill_sources = _skill_source_map(candidate, current_resume)
    resume_keys = {
        canonical_skill_key(name)
        for name in _skill_names((current_resume or {}).get("skills"))
    }
    scoped_skills = bool(resume_keys)
    results = []
    seen = set()
    for raw_skill in _skill_names(required) + preferred:
        key = canonical_skill_key(raw_skill)
        if not key or key in seen:
            continue
        seen.add(key)
        evidence = skill_sources.get(key, [])
        # This job's resume, when given, decides what the resume shows: a
        # skill removed from it is a gap again, even though the uploaded
        # resume (and the profile) still list it.
        in_resume = key in resume_keys or (
            not scoped_skills
            and any(
                item["source"] in {"original_parsed_resume", "latest_edited_resume"}
                for item in evidence
            )
        )
        requirement_type = "preferred" if key in preferred_keys and key not in required_keys else "required"
        classification = "matched" if evidence and in_resume else "underrepresented" if evidence else "missing"
        related = []
        if not evidence:
            target_tokens = _skill_tokens(raw_skill)
            for evidence_key, items in skill_sources.items():
                if evidence_key == key:
                    continue
                overlap = target_tokens & _skill_tokens(items[0]["value"])
                related_token = any(
                    len(left) >= 3 and len(right) >= 3
                    and (left in right or right in left)
                    for left in target_tokens
                    for right in _skill_tokens(items[0]["value"])
                )
                if (overlap or related_token) and len(target_tokens) > 0:
                    related.extend(items[:1])
            if related:
                classification = "partially_matched"
        if classification == "matched":
            action = "Keep the skill visible and strengthen relevant evidence if useful."
        elif classification == "underrepresented":
            action = "Consider adding the confirmed skill to the Skills section and relevant experience."
        elif classification == "partially_matched":
            action = "Ask the candidate whether they have practical experience with the exact skill."
        else:
            action = "Ask the candidate whether they have practical experience before adding it."
        results.append({
            "skill": raw_skill,
            "requirement_name": raw_skill,
            "classification": classification,
            "requirement_type": requirement_type,
            "category": _requirement_category(raw_skill),
            "source": "preferred_skills" if requirement_type == "preferred" else "job_requirements",
            "candidate_evidence": [item["value"] for item in evidence],
            "evidence_sources": sorted({item["source"] for item in evidence}),
            "resume_representation": in_resume,
            "related_experience": related,
            "explanation": f"{raw_skill} is {classification.replace('_', ' ')} for this job based on available evidence.",
            "recommended_action": action,
            "requires_candidate_confirmation": classification in {"missing", "partially_matched"},
        })
    return results


def validate_resume_document_changes(
    changes: Any,
    context: dict[str, Any],
) -> None:
    """Reject unsupported or ambiguously targeted LLM document changes."""
    if not isinstance(changes, list):
        return
    resume = context.get("resume") or {}
    editable = resume.get("current_editable_resume") or {}
    trusted_text = json.dumps(
        {
            "candidate": context.get("candidate"),
            "original": resume.get("original_parsed_resume"),
            "latest": resume.get("latest_edited_resume"),
            "confirmed": context.get("validated_confirmations"),
            "conversation": context.get("conversation"),
            "latest_message": context.get("latest_message"),
        },
        ensure_ascii=False,
        default=str,
    ).casefold()
    allowed_sections = {"summary", "skills", "work_experience", "projects", "education", "certifications"}
    allowed_actions = {"add_entry", "update_entry", "add_detail", "add_skill"}
    existing_entries = []
    for section in ("work_experience", "projects", "education", "certifications"):
        for item in editable.get(section) or []:
            if isinstance(item, dict):
                existing_entries.extend(
                    str(item.get(field) or "")
                    for field in ("company", "employer", "title", "role", "name", "institution", "degree")
                    if str(item.get(field) or "").strip()
                )
            elif isinstance(item, str) and item.strip():
                existing_entries.append(item)
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("invalid document change")
        if change.get("section") not in allowed_sections or change.get("action") not in allowed_actions:
            raise ValueError("unsupported document change target")
        if change.get("requires_approval") is not True:
            raise ValueError("document change requires approval")
        evidence = str(change.get("candidate_evidence") or "").strip()
        content = str(change.get("content") or "").strip()
        if not evidence or not content:
            raise ValueError("document change requires evidence and content")
        evidence_tokens = _skill_tokens(evidence)
        if not evidence_tokens or not any(token in trusted_text for token in evidence_tokens if len(token) > 2):
            raise ValueError("document change evidence is not supported by trusted context")
        if change.get("action") in {"update_entry", "add_detail"}:
            target = str(change.get("target_entry_identifier") or "").strip().casefold()
            if not target or not any(target in entry.casefold() or entry.casefold() in target for entry in existing_entries):
                raise ValueError("document change target is ambiguous or missing")


def build_resume_chat_context(
    candidate_id: str,
    recommendation_id: str,
    candidate: dict,
    job: dict,
    current_resume: dict[str, Any] | None = None,
    recommendation_resume: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an authoritative, provenance-preserving context for Resume Chat.

    The browser draft is isolated under ``current_editable_resume``. Candidate,
    job, score, and diagnostics always come from server-loaded records.
    """
    from profile_strength_service import (
        calculate_profile_strength_v2,
        get_canonical_preferences,
    )

    parsed = _parse_raw_data(candidate.get("parsed_resume_json"))
    raw = _parse_raw_data(candidate.get("raw_data"))
    preferences = get_canonical_preferences(candidate, candidate.get("_prefs_row"))
    try:
        strength = calculate_profile_strength_v2(candidate)
        profile_strength = {
            "percent": strength.get("percent"),
            "label": strength.get("label"),
            "roles_open": strength.get("roles_open"),
        }
    except (TypeError, ValueError, KeyError):
        profile_strength = None

    required_skills = _job_required_skills(
        job.get("skills"), job.get("skills_required"), job.get("description"),
        job.get("requirements"), job.get("structured_data"), job,
    )
    gaps = _job_missing_requirements(
        job.get("skills"), job.get("requirements"), candidate,
        job.get("experience_required"), skills_required=job.get("skills_required"),
        description=job.get("description"), structured_data=job.get("structured_data"),
        job_fields=job,
    )
    match_reason = job.get("match_reason")
    if isinstance(match_reason, str):
        try:
            match_reason = json.loads(match_reason)
        except json.JSONDecodeError:
            match_reason = None

    profile = {
        "candidate_id": candidate_id,
        "current_role": candidate.get("current_role"),
        "summary": candidate.get("summary"),
        "skills": _candidate_profile_skills(candidate),
        "work_experience": candidate.get("work_experience") or [],
        "education": candidate.get("education") or [],
        "projects": candidate.get("projects") or [],
        "certifications": candidate.get("certifications") or [],
        "preferences": preferences,
        "profile_strength": profile_strength,
    }
    resume_sources = {
        "canonical_candidate_profile": _bounded_context_value(profile),
        "original_parsed_resume": _bounded_context_value(parsed),
        "latest_edited_resume": _bounded_context_value(
            recommendation_resume
            or raw.get("edited_resume")
            or raw.get("edited_resume_json")
        ),
        "current_editable_resume": _bounded_context_value(current_resume or {}),
    }
    selected_job = {
        "recommendation_id": recommendation_id,
        "job_id": str(job.get("job_id") or job.get("id") or ""),
        "title": job.get("title"),
        "company": job.get("company_name"),
        "description": job.get("description"),
        "requirements": job.get("requirements"),
        "required_skills": required_skills,
        "preferred_skills": _bounded_context_value(job.get("preferred_skills")),
        "experience_required": job.get("experience_required"),
        "experience_level": job.get("experience_level"),
        "responsibilities": job.get("responsibilities"),
        "location": job.get("location"),
        "employment_type": job.get("employment_type"),
        "remote_policy": job.get("remote_policy"),
    }
    matching = {
        "match_score": job.get("match_score"),
        "match_reason": _bounded_context_value(match_reason),
        "missing_required_skills": gaps["missing_skills"],
        "missing_requirements": gaps["requirements"],
        "experience_requirement": gaps["experience_requirement"],
        "skill_gaps": classify_resume_job_skills(candidate, job, current_resume),
    }
    if isinstance(match_reason, dict):
        matching["components"] = _bounded_context_value(match_reason)
        matching["experience_diagnostics"] = _bounded_context_value(
            (match_reason.get("match_explanation") or {}).get("experience_reconciliation")
        )
        matching["incompatibilities"] = _bounded_context_value(
            match_reason.get("incompatibilities")
        )
    return {
        "candidate": profile,
        "resume": resume_sources,
        "job": selected_job,
        "matching": matching,
    }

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
    text_value = re.sub(r"(?<!^)[ \t]+[*•][ \t]+", "\n", text_value)
    lines = [line.strip(" \t-•*") for line in text_value.splitlines()]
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
        for item in re.split(r"[,;•]|\band\b", line, flags=re.I):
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
            if (
                1 < len(item) <= 60
                and not _NON_SKILL_REQUIREMENT.search(item)
                and not _INCOMPLETE_REQUIREMENT.search(item)
                and not _DELIVERABLE_OR_CONTEXT.search(item)
                and not item.endswith((",", ";", ":"))
            ):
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
    def missing_from(skills: Any) -> list[str]:
        missing: list[str] = []
        seen: set[str] = set()
        for raw_skill in _skill_names(skills):
            skill = skill_name(raw_skill)
            key = skill_key(skill)
            if skill and key and key not in known and key not in seen:
                missing.append(skill)
                seen.add(key)
        return missing

    mandatory_skills = _skill_names(skills_required)
    preferred_skills = _preferred_job_skills({
        "structured_data": structured_data,
        "preferred_skills": (
            job_fields.get("preferred_skills")
            if isinstance(job_fields, dict)
            else None
        ),
    })
    missing_mandatory_skills = missing_from(mandatory_skills)
    missing_preferred_skills = missing_from(preferred_skills)
    missing_skills = [*missing_mandatory_skills]
    missing_keys = {skill_key(skill) for skill in missing_skills}
    missing_skills.extend(
        skill for skill in missing_preferred_skills if skill_key(skill) not in missing_keys
    )

    required_skills = _job_required_skills(
        job_skills, skills_required, description, requirements, structured_data, job_fields
    )
    # Requirement prose is supplied as context for confirmation; it is never added to a profile.
    requirement_text = clean(requirements)
    requirement_lines = [
        line.strip(" -•\t")
        for line in re.split(r"[\r\n]+|(?<=[.!?])\s+", requirement_text)
        if len(line.strip(" -•\t")) > 3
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
        "missing_mandatory_skills": missing_mandatory_skills,
        "missing_preferred_skills": missing_preferred_skills,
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

# New jobs arrive with the 00/06/12/18 IST ingestion runs, so re-matching an
# unchanged profile more often than this cannot find anything new.
FORCED_REFRESH_INTERVAL_HOURS = 6


_FORCE_REFRESH_SQL = text("""
    INSERT INTO candidate_recommendation_refresh_retries
        (candidate_id, target_revision, status, attempt_count,
         next_retry_at, last_error, last_forced_at, updated_at)
    VALUES
        (:cid, :revision, 'pending', 0, now(), 'forced_read_refresh', now(), now())
    ON CONFLICT (candidate_id) DO UPDATE
    SET target_revision = EXCLUDED.target_revision,
        status = 'pending', attempt_count = 0, next_retry_at = now(),
        last_error = 'forced_read_refresh', claim_token = NULL,
        claimed_at = NULL, completed_at = NULL,
        last_forced_at = now(), updated_at = now()
    WHERE candidate_recommendation_refresh_retries.status NOT IN ('running', 'pending')
      AND candidate_recommendation_refresh_retries.target_revision
          <= EXCLUDED.target_revision
      AND (
        candidate_recommendation_refresh_retries.last_forced_at IS NULL
        OR candidate_recommendation_refresh_retries.last_forced_at
           < now() - :hours * interval '1 hour'
      )
    RETURNING candidate_id
""")


async def force_recommendation_refresh(candidate_id: str, target_revision: int) -> bool:
    """Queue a re-match of an unchanged profile at most once per interval.

    Used when a free candidate has opened every recommendation.  Returns True
    only when a refresh was actually queued; a running refresh, a newer target
    revision, or a recent forced refresh leaves the row untouched.
    """
    params = {
        "cid": candidate_id,
        "revision": int(target_revision),
        "hours": FORCED_REFRESH_INTERVAL_HOURS,
    }
    async with SessionLocal() as db:
        try:
            result = await db.execute(_FORCE_REFRESH_SQL, params)
        except Exception as exc:
            # A missing 20261214 migration must not break GET /jobs.
            await db.rollback()
            logger.warning(
                "forced_refresh_unavailable candidate_id=%s error=%s",
                candidate_id,
                type(exc).__name__,
            )
            return False
        queued = result.first() is not None
        await db.commit()
    return queued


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
