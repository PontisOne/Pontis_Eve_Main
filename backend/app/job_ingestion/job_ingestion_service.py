import hashlib
import json
import logging
import re
import uuid
from typing import Any, cast

from sqlalchemy import text

from app.job_ingestion.normalize import (
    UNKNOWN_EXPERIENCE_LEVEL,
    _valid_http_url,
    normalize_opportunity_type,
    parse_ats_datetime,
)
from ats_agency_service import get_or_create_ats_agency

logger = logging.getLogger(__name__)


_EXISTING_ATS_JOB_COLUMNS = (
    "id",
    "job_url",
    "description",
    "requirements",
    "skills",
    "skills_required",
    "experience_required",
    "salary_range",
    "employment_type",
    "opportunity_type",
    "structured_data",
    "remote_policy",
    "ats_type",
    "ats_job_id",
)
_EXISTING_LOOKUP_UNSET = object()
_EMBEDDING_JOB_COLUMNS = (
    "id",
    "ats_job_id",
    "ats_type",
    "title",
    "company_name",
    "department",
    "industry",
    "responsibilities",
    "requirements",
    "skills_required",
    "skills",
    "experience_required",
    "experience_level",
    "employment_type",
    "remote_policy",
    "location",
    "city",
    "state",
    "country",
    "remote",
    "salary_range",
    "description",
    "structured_data",
    "job_url",
    "is_active",
    "status",
    "job_status",
)
_PLACEHOLDER_VALUES = {
    "",
    "na",
    "n/a",
    "none",
    "null",
    "unknown",
    "not disclosed",
    "not provided",
    "not specified",
    "description",
    "job description",
    "job details",
}
_STRUCTURED_CONTENT_KEYS = {
    "description",
    "summary",
    "requirements",
    "responsibilities",
    "skills",
    "skills_required",
    "preferred_skills",
    "technologies",
    "technology_slugs",
    "tools",
}


def _ats_identity_state(
    existing: dict[str, Any], ats_type: str, ats_job_id: str
) -> str:
    """Classify a supplied row without treating legacy projections as collisions."""
    existing_type = existing.get("ats_type")
    existing_id = existing.get("ats_job_id")
    if not str(existing_type or "").strip() or not str(existing_id or "").strip():
        return "unknown"
    if (
        str(existing_type).strip().casefold() == ats_type.casefold()
        and str(existing_id).strip() == ats_job_id
    ):
        return "match"
    return "mismatch"


def description_fingerprint(description: Any) -> str | None:
    """A stable marker for a processed source description."""
    value = str(description or "").strip()
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if value else None


def _record_description_fingerprint(job: dict[str, Any]) -> None:
    """Persist processing evidence even when a shorter source JD is not promoted."""
    structured = job.get("structured_data")
    structured = dict(structured) if isinstance(structured, dict) else {}
    fingerprint = description_fingerprint(job.get("description"))
    if fingerprint:
        structured["description_extraction_fingerprint"] = fingerprint
    else:
        structured.pop("description_extraction_fingerprint", None)
    job["structured_data"] = structured


def _existing_ats_job(row: Any) -> dict[str, Any] | None:
    """Normalize SQLAlchemy row shapes used by the scheduler and unit tests."""
    if row is None:
        return None
    if isinstance(row, dict):
        return {column: row.get(column) for column in _EXISTING_ATS_JOB_COLUMNS}
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        return {column: mapping.get(column) for column in _EXISTING_ATS_JOB_COLUMNS}
    # Keep unit-test/legacy row projections readable while callers migrate to
    # the richer metadata lookup projection.
    values = list(row)
    if len(values) == len(_EXISTING_ATS_JOB_COLUMNS) - 2:
        values = values[:9] + [None, values[9], None] + values[10:]
    return {
        column: values[index] if len(values) > index else None
        for index, column in enumerate(_EXISTING_ATS_JOB_COLUMNS)
    }


async def find_existing_ats_job(
    db, ats_type: str, ats_job_id: str
) -> dict[str, Any] | None:
    """Read one ATS record by its provider-scoped stable identifier."""
    result = await db.execute(
        text("""
            SELECT id, job_url, description, requirements, skills, skills_required,
                   experience_required, salary_range, employment_type, opportunity_type,
                   structured_data, remote_policy,
                   ats_type, ats_job_id
            FROM job_descriptions
            WHERE ats_type = :ats_type
              AND ats_job_id = :ats_job_id
            LIMIT 1
        """),
        {"ats_type": ats_type, "ats_job_id": ats_job_id},
    )
    return _existing_ats_job(result.first())


async def find_existing_ats_job_by_id_or_url(
    db, ats_type: str, ats_job_id: str, job_url: str | None
) -> dict[str, Any] | None:
    """Read one provider ID or URL match, retaining collision identity fields.

    Global feeds use URLs as an additional collision guard.  Returning the
    enrichment fields here lets their schedulers make the extraction decision
    before the LLM call and pass this same row into ``upsert_ats_job``.
    """
    result = await db.execute(
        text("""
            SELECT id, job_url, description, requirements, skills, skills_required,
                   experience_required, salary_range, employment_type, opportunity_type,
                   structured_data, remote_policy,
                   ats_type, ats_job_id
            FROM job_descriptions
            WHERE (ats_type = :ats_type AND ats_job_id = :ats_job_id)
               OR job_url = :job_url
            ORDER BY CASE WHEN ats_type = :ats_type AND ats_job_id = :ats_job_id THEN 0 ELSE 1 END
            LIMIT 1
        """),
        {"ats_type": ats_type, "ats_job_id": ats_job_id, "job_url": job_url},
    )
    return _existing_ats_job(result.first())


async def load_persisted_job_for_embedding(db, job_id: str) -> dict[str, Any]:
    """Load the database-authoritative job used for vector and payload writes."""
    result = await db.execute(
        text("""
            SELECT id, ats_job_id, ats_type, title, company_name, department,
                   industry, responsibilities, requirements, skills_required, skills,
                   experience_required, experience_level, employment_type,
                   remote_policy, location, city, state, country, remote,
                   salary_range, description, structured_data, job_url,
                   is_active, status, job_status
            FROM job_descriptions
            WHERE id = CAST(:id AS UUID)
            LIMIT 1
        """),
        {"id": job_id},
    )
    row = result.first()
    if row is None:
        raise RuntimeError(f"Persisted ATS job was not found for embedding: {job_id}")
    if isinstance(row, dict):
        return {column: row.get(column) for column in _EMBEDDING_JOB_COLUMNS}
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        return {column: mapping.get(column) for column in _EMBEDDING_JOB_COLUMNS}
    values = list(row)
    return {
        column: values[index] if len(values) > index else None
        for index, column in enumerate(_EMBEDDING_JOB_COLUMNS)
    }


def _meaningful_index_text(value: Any) -> bool:
    if isinstance(value, str):
        normalized = _normalized_index_text(value)
        if not normalized or normalized in _PLACEHOLDER_VALUES:
            return False
        return normalized not in {
            "apply now",
            "we are hiring",
            "equal opportunity employer",
            "competitive compensation",
        }
    if isinstance(value, (list, tuple, set)):
        return any(_meaningful_index_text(item) for item in value)
    return False


def _normalized_index_text(value: str) -> str:
    return " ".join(value.casefold().split()).strip(" .:;-_")


def _structured_index_content(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized_key = str(key).casefold()
            if normalized_key in _STRUCTURED_CONTENT_KEYS and _meaningful_index_text(
                item
            ):
                return True
            if isinstance(item, (dict, list)) and _structured_index_content(item):
                return True
    elif isinstance(value, list):
        return any(_structured_index_content(item) for item in value)
    return False


def is_job_indexable(job: dict[str, Any]) -> bool:
    """Return whether a final persisted job has useful candidate-search content."""
    if not isinstance(job, dict) or _valid_http_url(job.get("job_url")) is None:
        return False
    title = job.get("title")
    company = job.get("company_name")
    if not _meaningful_index_text(title):
        return False
    normalized_title = _normalized_index_text(str(title))
    if normalized_title in {"untitled ats job", "untitled"}:
        return False
    if not _meaningful_index_text(company):
        return False
    normalized_company = _normalized_index_text(str(company))
    if normalized_company in {"unknown company", "unknown employer"}:
        return False

    for field in (
        "description",
        "requirements",
        "responsibilities",
        "skills",
        "skills_required",
        "skills_preferred",
        "preferred_skills",
        "technologies",
    ):
        if _meaningful_index_text(job.get(field)):
            return True
    return _structured_index_content(job.get("structured_data"))


async def _sync_final_job_qdrant(
    db, job_id: str, *, has_valid_url: bool = True
) -> None:
    """Index or remove the deterministic point for a committed final row."""
    from app.job_ingestion.durable_indexing import durable_indexing_enabled

    if durable_indexing_enabled():
        # The durable work row is created inside the job mutation transaction.
        # Do not enqueue again from this post-commit compatibility hook.
        return
    if not has_valid_url:
        from app.job_ingestion.qdrant_service import delete_job_embedding

        delete_job_embedding(str(job_id))
        return
    final_job = await load_persisted_job_for_embedding(db, job_id)
    if not is_job_indexable(final_job):
        from app.job_ingestion.qdrant_service import delete_job_embedding

        delete_job_embedding(str(job_id))
        return
    from app.job_ingestion.embedding_service import generate_job_embedding
    from app.job_ingestion.qdrant_service import ensure_collection, upsert_job_embedding

    ensure_collection()
    upsert_job_embedding(str(job_id), generate_job_embedding(final_job), final_job)


def _merge_existing_undisclosed_markers(
    job: dict[str, Any], existing: dict[str, Any]
) -> None:
    """Keep source-proven absences when a later provider response omits them.

    A marker is evidence only when it is literally ``True``.  In particular,
    do not let an old marker describe a field for which either the incoming or
    persisted canonical record has an actual value.
    """
    incoming_structured = job.get("structured_data")
    existing_structured = existing.get("structured_data")
    if not isinstance(incoming_structured, dict) or not isinstance(
        existing_structured, dict
    ):
        return

    incoming_markers = incoming_structured.get("explicitly_undisclosed")
    existing_markers = existing_structured.get("explicitly_undisclosed")
    incoming_markers = incoming_markers if isinstance(incoming_markers, dict) else {}
    existing_markers = existing_markers if isinstance(existing_markers, dict) else {}

    # Preserve unrelated future metadata keys, while validating the two
    # canonical absence markers owned by this ingestion flow.
    merged_markers = {
        key: value
        for key, value in incoming_markers.items()
        if key not in {"salary_range", "experience_required"}
    }
    for field in ("salary_range", "experience_required"):
        incoming_has_value = bool(str(job.get(field) or "").strip())
        existing_has_value = bool(str(existing.get(field) or "").strip())
        incoming_marker = incoming_markers.get(field) is True
        existing_marker = existing_markers.get(field) is True
        if (
            not incoming_has_value
            and not existing_has_value
            and (incoming_marker or existing_marker)
        ):
            merged_markers[field] = True

    structured = dict(incoming_structured)
    if merged_markers:
        structured["explicitly_undisclosed"] = merged_markers
    else:
        structured.pop("explicitly_undisclosed", None)
    job["structured_data"] = structured


async def upsert_ats_job(
    db,
    job: dict[str, Any],
    *,
    existing_job: dict[str, Any] | None | object = _EXISTING_LOOKUP_UNSET,
) -> str:
    """Persist one job while serializing its durable indexing intent."""
    from app.job_ingestion.durable_indexing import (
        durable_indexing_enabled,
        session_job_advisory_lock,
    )

    if not durable_indexing_enabled():
        return await _upsert_ats_job_body(db, job, existing_job=existing_job)

    inspected = existing_job
    if inspected is _EXISTING_LOOKUP_UNSET:
        ats_type = str(job.get("ats_type") or "").strip()
        ats_job_id = str(job.get("ats_job_id") or "").strip()
        inspected = await find_existing_ats_job(db, ats_type, ats_job_id)
    inspected = cast(dict[str, Any] | None, inspected)
    lock_job_id = str(inspected["id"]) if inspected else str(uuid.uuid4())
    try:
        async with session_job_advisory_lock(db, lock_job_id):
            return await _upsert_ats_job_body(
                db,
                job,
                existing_job=inspected,
                _forced_job_id=lock_job_id,
            )
    except BaseException:
        await db.rollback()
        raise


async def _upsert_ats_job_body(
    db,
    job: dict[str, Any],
    *,
    existing_job: dict[str, Any] | None | object = _EXISTING_LOOKUP_UNSET,
    _forced_job_id: str | None = None,
) -> str:
    """
    Insert or update one normalized ATS job.

    Returns:
        The job_descriptions.id UUID as a string.
    """
    from app.job_ingestion.durable_indexing import (
        durable_indexing_enabled,
        enqueue_indexing_work,
    )

    incoming_structured = job.get("structured_data") if isinstance(job, dict) else None
    incoming_opportunity = (
        job.get("opportunity_type") if isinstance(job, dict) else None
    )
    incoming_remote_policy = job.get("remote_policy") if isinstance(job, dict) else None
    job = _persistence_safe_job(job)
    ats_type = job["ats_type"]
    ats_job_id = str(job.get("ats_job_id") or "").strip()

    if not ats_type:
        raise ValueError("ATS job is missing ats_type")

    if not ats_job_id:
        raise ValueError("ATS job is missing ats_job_id")

    # Scheduler callers can provide their just-fetched stable-ID lookup so a
    # pre-extraction optimization does not add a second database round trip.
    existing = (
        await find_existing_ats_job(db, ats_type, ats_job_id)
        if existing_job is _EXISTING_LOOKUP_UNSET
        else existing_job
    )
    existing = cast(dict[str, Any] | None, existing)
    # A caller may supply a legacy projection without identity columns. It is
    # neither trusted as a match nor treated as a collision: verify it with a
    # stable-ID lookup. A known mismatch (such as a URL collision) is likewise
    # replaced only by the stable-ID row, never updated in place.
    if existing and _ats_identity_state(existing, ats_type, ats_job_id) != "match":
        verified = await find_existing_ats_job(db, ats_type, ats_job_id)
        existing = (
            verified
            if verified
            and _ats_identity_state(verified, ats_type, ats_job_id) == "match"
            else None
        )

    if existing:
        # The persistence boundary supplies insert defaults, but those defaults
        # are not evidence that a provider supplied an update value.
        if not _meaningful_structured_data(incoming_structured):
            existing_structured = cast(dict[str, Any], existing).get("structured_data")
            if isinstance(existing_structured, (dict, list)):
                job["structured_data"] = existing_structured
        if not _meaningful_opportunity_type(incoming_opportunity):
            job["opportunity_type"] = None
        if not _meaningful_remote_policy(incoming_remote_policy):
            job["remote_policy"] = None
        _merge_existing_undisclosed_markers(job, existing)
    _record_description_fingerprint(job)
    if existing:
        job_id = existing["id"]
        existing_event_snapshot = await load_persisted_job_for_embedding(db, str(job_id))
        # Support legacy test/session rows that predate the requirements column.
        existing_job_url = existing.get("job_url")
        existing_description = existing.get("description") or ""
        from skill_normalization import merge_skills

        existing_skills = existing.get("skills") or []
        existing_required = existing.get("skills_required") or []
        job["skills"] = merge_skills(
            existing_skills, job.get("skills"), canonical_display=True
        )
        from app.job_ingestion.job_skill_extraction import SKILL_SPLIT_VERSION

        structured_in = job.get("structured_data")
        # A current must-have split replaces the stored list outright: older
        # rows may hold preferred/soft skills that must stop gating matches.
        replace_skills_required = (
            isinstance(structured_in, dict)
            and structured_in.get("skill_split_version") == SKILL_SPLIT_VERSION
        )
        job["skills_required"] = (
            merge_skills(job.get("skills_required"), canonical_display=True)
            if replace_skills_required
            else merge_skills(
                existing_required, job.get("skills_required"), canonical_display=True
            )
        )
        incoming_job_url = _valid_http_url(job.get("job_url"))
        incoming_description = str(job.get("description") or "").strip()
        # Refresh longer descriptions, and same-length replacements.  A
        # same-length change is still a real provider revision; persisting it
        # prevents the scheduler from requesting semantic extraction forever.
        # A shorter response remains deliberately non-destructive.
        refresh_description = bool(incoming_description) and (
            len(incoming_description) > len(existing_description.strip())
            or (
                len(incoming_description) == len(existing_description.strip())
                and incoming_description != existing_description.strip()
            )
        )

        # ATS metadata is refreshed on every sync.  COALESCE prevents an
        # incomplete public-board response from erasing prior data, while
        # allowing historical empty rows to be backfilled.
        update_params = _metadata_params(job)
        update_params["opportunity_type"] = job.get("opportunity_type")
        update_params["remote_policy"] = job.get("remote_policy")
        await db.execute(
            text("""
                UPDATE job_descriptions
                SET title = COALESCE(NULLIF(CAST(:title AS TEXT), ''), title),
                    job_url = CASE WHEN :is_global_provider AND CAST(:job_url AS TEXT) IS NOT NULL THEN CAST(:job_url AS TEXT) ELSE COALESCE(job_url, CAST(:job_url AS TEXT)) END,
                    description = CASE WHEN CAST(:refresh_description AS BOOLEAN) THEN CAST(:description AS TEXT) ELSE description END,
                    requirements = CASE WHEN CAST(:refresh_description AS BOOLEAN) OR (requirements IS NULL AND CAST(:requirements AS TEXT) IS NOT NULL) THEN CAST(:requirements AS TEXT) ELSE requirements END,
                    department = COALESCE(CAST(:department AS VARCHAR), department), location = COALESCE(CAST(:location AS VARCHAR), location),
                    responsibilities = COALESCE(CAST(:responsibilities AS TEXT), responsibilities), city = COALESCE(CAST(:city AS VARCHAR), city), state = COALESCE(CAST(:state AS VARCHAR), state), country = COALESCE(CAST(:country AS VARCHAR), country), remote = COALESCE(CAST(:remote AS BOOLEAN), remote), company_website_url = COALESCE(CAST(:company_website_url AS VARCHAR), company_website_url), company_logo_url = COALESCE(CAST(:company_logo_url AS VARCHAR), company_logo_url), industry = COALESCE(CAST(:industry AS VARCHAR), industry), valid_through = COALESCE(CAST(:valid_through AS TIMESTAMPTZ), valid_through),
                    employment_type = COALESCE(CAST(:employment_type AS VARCHAR), employment_type),
                    opportunity_type = COALESCE(CAST(:opportunity_type AS VARCHAR), 'jobs'),
                    remote_policy = COALESCE(CAST(:remote_policy AS VARCHAR), remote_policy),
                    experience_level = COALESCE(CAST(:experience_level AS VARCHAR), experience_level),
                    experience_required = COALESCE(CAST(:experience_required AS TEXT), experience_required),
                    salary_range = COALESCE(CAST(:salary_range AS TEXT), salary_range),
                    skills_required = CASE
                        WHEN CAST(:replace_skills_required AS BOOLEAN)
                          OR CAST(:skills_required AS jsonb) <> CAST('[]' AS jsonb)
                        THEN CAST(:skills_required AS json)
                        ELSE skills_required END,
                    skills = CASE WHEN CAST(:skills AS jsonb) <> CAST('[]' AS jsonb) THEN CAST(:skills AS json) ELSE skills END,
                    structured_data = CASE WHEN CAST(:structured_data AS json) IS NOT NULL THEN CAST(:structured_data AS json) ELSE structured_data END,
                    created_at = COALESCE(CAST(:created_at AS TIMESTAMPTZ), created_at),
                    is_active = TRUE, status = 'active', job_status = 'active',
                    updated_at = NOW(), last_synced_at = NOW()
                WHERE id = CAST(:id AS UUID)
            """),
            {
                "id": job_id,
                "title": job.get("title"),
                "job_url": incoming_job_url,
                "description": incoming_description,
                "is_global_provider": ats_type in {"fantastic", "theirstack"},
                "refresh_description": refresh_description,
                "replace_skills_required": replace_skills_required,
                **update_params,
            },
        )
        if durable_indexing_enabled():
            await enqueue_indexing_work(
                db, str(job_id), operation="upsert", lock_held=True
            )
        from app.job_ingestion.job_change_events import (
            event_type_for_change,
            job_revision,
            meaningful_changed_fields,
            record_job_change,
        )
        persisted_job = await load_persisted_job_for_embedding(db, str(job_id))
        changed_fields = meaningful_changed_fields(existing_event_snapshot, persisted_job)
        event_type = event_type_for_change(
            existing_event_snapshot, persisted_job, changed_fields
        )
        if event_type:
            event_revision = job_revision(persisted_job)
            await record_job_change(
                db,
                job_id=str(job_id),
                event_type=event_type,
                revision=event_revision,
                changed_fields=changed_fields,
            )
        await db.commit()
        if (
            not (existing_job_url or "").strip() and incoming_job_url is not None
        ) or refresh_description:
            logger.debug(
                "[job-scheduler] Refreshed existing ATS job ats_type=%s ats_job_id=%s db_id=%s description_refreshed=%s",
                ats_type,
                ats_job_id,
                job_id,
                refresh_description,
            )
        # Recreate a point that may have been removed while the job was closed.
        # URL-less jobs deliberately remain out of Qdrant.
        try:
            await _sync_final_job_qdrant(
                db,
                job_id,
                has_valid_url=bool(
                    _valid_http_url(existing_job_url) or incoming_job_url
                ),
            )
            if not durable_indexing_enabled() and event_type:
                from app.job_ingestion.job_change_events import mark_synchronous_indexing_succeeded
                await mark_synchronous_indexing_succeeded(db, str(job_id), event_revision)
        except Exception as exc:
            if event_type:
                from app.job_ingestion.job_change_events import mark_indexing_failed
                await mark_indexing_failed(db, str(job_id), event_revision, str(exc))
            logger.error(
                "Qdrant embedding upsert failed for reactivated job_id=%s: %s",
                job_id,
                exc,
            )
        return str(job_id)

    # Fantastic is a global provider: it intentionally has neither a
    # company_registry row nor a company-scoped ATS agency.  In particular,
    # do not delegate it to get_or_create_ats_agency(), whose allow-list is
    # intentionally limited to the company-scoped ATS integrations.
    is_global_provider = ats_type in {"fantastic", "theirstack"}
    agency_id = None
    if not is_global_provider:
        # Get the default system agency for this company-scoped ATS.
        agency_id = await get_or_create_ats_agency(
            db,
            ats_type,
        )

    # Resolve the active company_registry record only for company-scoped ATSs.
    cr_row = None
    if not is_global_provider:
        cr_result = await db.execute(
            text("""
            SELECT id
            FROM company_registry
            WHERE LOWER(company_name) = LOWER(:company_name)
              AND LOWER(ats_type) = :ats_type
              AND is_active = TRUE
            LIMIT 1
        """),
            {
                "company_name": job["company_name"],
                "ats_type": ats_type,
            },
        )
        cr_row = cr_result.first()
    if cr_row is None and not is_global_provider:
        raise ValueError(
            f"No active company_registry record found for "
            f"company_name={job.get('company_name')!r}, ats_type={ats_type!r}"
        )
    company_registry_id = cr_row[0] if cr_row is not None else None

    # New ATS job.
    result = await db.execute(
        text("""
            INSERT INTO job_descriptions (
                title,
                company_name,
                department,
                location,
                responsibilities,
                city, state, country, remote,
                company_website_url, company_logo_url, industry, valid_through,
                employment_type,
                opportunity_type,
                experience_required,
                salary_range,
                description,
                requirements,
                is_active,
                status,
                created_at,
                updated_at,
                id,
                agency_id,
                company_registry_id,
                created_by_source,
                updated_by_source,
                source_app,
                job_status,
                vetting_mode,
                skills_required,
                skills,
                experience_level,
                structured_data,
                remote_policy,
                ats_job_id,
                ats_type,
                job_url,
                last_synced_at
            )
            VALUES (
                :title,
                :company_name,
                :department,
                :location,
                :responsibilities,
                :city, :state, :country, :remote,
                :company_website_url, :company_logo_url, :industry, :valid_through,
                :employment_type,
                :opportunity_type,
                :experience_required,
                :salary_range,
                :description,
                :requirements,
                TRUE,
                'active',
                COALESCE(:created_at, NOW()),
                NOW(),
                CAST(:id AS UUID),
                :agency_id,
                :company_registry_id,
                'PONTIS',
                'PONTIS',
                'ui',
                'active',
                'volume',
                CAST(:skills_required AS json),
                CAST(:skills AS json),
                :experience_level,
                CAST(:structured_data AS json),
                :remote_policy,
                :ats_job_id,
                :ats_type,
                :job_url,
                NOW()
            )
            RETURNING id
        """),
        {
            "id": _forced_job_id or str(uuid.uuid4()),
            "title": job["title"],
            "company_name": job["company_name"],
            "department": job.get("department"),
            "location": job.get("location"),
            "responsibilities": job.get("responsibilities"),
            "city": job.get("city"),
            "state": job.get("state"),
            "country": job.get("country"),
            "remote": job.get("remote"),
            "company_website_url": _valid_http_url(job.get("company_website_url")),
            "company_logo_url": _valid_http_url(job.get("company_logo_url")),
            "industry": job.get("industry"),
            "valid_through": parse_ats_datetime(job.get("valid_through")),
            "employment_type": job.get("employment_type"),
            "salary_range": job.get("salary_range"),
            "description": job["description"],
            "requirements": job.get("requirements") or job.get("description") or "",
            "agency_id": agency_id,
            "company_registry_id": company_registry_id,
            "ats_job_id": ats_job_id,
            "ats_type": ats_type,
            "job_url": _valid_http_url(job.get("job_url")),
            **_metadata_params(job),
        },
    )

    new_id = result.scalar_one()

    if durable_indexing_enabled():
        await enqueue_indexing_work(db, str(new_id), operation="upsert", lock_held=True)
    from app.job_ingestion.job_change_events import job_revision, record_job_change
    persisted_job = await load_persisted_job_for_embedding(db, str(new_id))
    event_revision = job_revision(persisted_job)
    await record_job_change(
        db,
        job_id=str(new_id),
        event_type="job_created",
        revision=event_revision,
        changed_fields=["job_created"],
    )
    await db.commit()

    # A malformed/no-URL ATS job is retained for audit but never indexed.
    try:
        await _sync_final_job_qdrant(
            db, new_id, has_valid_url=bool(_valid_http_url(job.get("job_url")))
        )
        if not durable_indexing_enabled():
            from app.job_ingestion.job_change_events import mark_synchronous_indexing_succeeded
            await mark_synchronous_indexing_succeeded(db, str(new_id), event_revision)
    except Exception as exc:
        from app.job_ingestion.job_change_events import mark_indexing_failed
        await mark_indexing_failed(db, str(new_id), event_revision, str(exc))
        logger.error("Qdrant embedding upsert failed for job_id=%s: %s", new_id, exc)

    return str(new_id)


def _metadata_params(job: dict[str, Any]) -> dict[str, Any]:
    """Serialize optional normalized JSON consistently for PostgreSQL binds."""
    # Normalizers use [] for an ATS job whose skills cannot be stated from
    # provider metadata or the JD.  Keep this guard for older/direct callers
    # so a new ATS insert can never bind SQL NULL to the required JSON column.
    safe = _persistence_safe_job(job)
    return {
        "employment_type": safe.get("employment_type"),
        "opportunity_type": safe.get("opportunity_type", "jobs"),
        "department": safe.get("department"),
        "location": safe.get("location"),
        "responsibilities": safe.get("responsibilities"),
        "city": safe.get("city"),
        "state": safe.get("state"),
        "country": safe.get("country"),
        "remote": safe.get("remote"),
        "company_website_url": _valid_http_url(safe.get("company_website_url")),
        "company_logo_url": _valid_http_url(safe.get("company_logo_url")),
        "industry": safe.get("industry"),
        "valid_through": parse_ats_datetime(safe.get("valid_through")),
        "remote_policy": safe.get("remote_policy"),
        "experience_level": safe["experience_level"],
        "experience_required": safe.get("experience_required"),
        "salary_range": safe.get("salary_range"),
        "requirements": safe.get("requirements"),
        "skills_required": json.dumps(safe["skills_required"]),
        "skills": json.dumps(safe["skills"]),
        "structured_data": json.dumps(safe["structured_data"]),
        # Defensive coercion also covers jobs normalized by older deployments
        # that stored ISO timestamps as strings.
        "created_at": parse_ats_datetime(safe.get("created_at")),
    }


def _meaningful_structured_data(value: Any) -> bool:
    if isinstance(value, dict):
        markers = value.get("explicitly_undisclosed")
        if isinstance(markers, dict) and any(
            marker is True for marker in markers.values()
        ):
            return True
        return any(_meaningful_structured_data(item) for item in value.values())
    if isinstance(value, list):
        return any(_meaningful_structured_data(item) for item in value)
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None


def _meaningful_opportunity_type(value: Any) -> bool:
    return bool(normalize_opportunity_type(value, default=""))


def _meaningful_remote_policy(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().casefold()
    if normalized in {
        "",
        "unknown",
        "unspecified",
        "not specified",
        "n/a",
        "na",
        "none",
        "null",
    }:
        return False
    # Match the existing job work-mode normalization: remote, hybrid, and
    # onsite (including the provider's common hyphen/space variants).
    return bool(re.search(r"\b(?:remote|hybrid|on[ -]?site)\b", normalized))


def _persistence_safe_job(job: dict[str, Any]) -> dict[str, Any]:
    """Enforce the ATS insert contract immediately before SQL binding.

    Normalizers are intentionally permissive because public boards omit many
    fields.  This is the single defensive boundary for normalizer upgrades,
    old queued payloads, and direct callers; JSON values are serialized here,
    not delegated to PostgreSQL's implicit casts.
    """
    if not isinstance(job, dict):
        raise ValueError("ATS job must be a mapping")
    safe = dict(job)

    def text_value(key: str, fallback: str | None = None) -> str | None:
        value = safe.get(key)
        if value is None:
            return fallback
        value = str(value).strip()
        return value or fallback

    safe["ats_type"] = (text_value("ats_type") or "").lower()
    safe["opportunity_type"] = normalize_opportunity_type(
        text_value("opportunity_type", "jobs")
    )
    safe["ats_job_id"] = text_value("ats_job_id") or ""
    # These are core persisted text fields.  Empty description/title are an
    # honest representation of an incomplete board response, unlike invented
    # employment or seniority data.
    safe["title"] = text_value("title", "Untitled ATS job")
    safe["company_name"] = text_value("company_name", "Unknown company")
    safe["description"] = text_value("description", "")
    safe["requirements"] = text_value("requirements")
    for key in (
        "department",
        "location",
        "employment_type",
        "experience_required",
        "salary_range",
        "responsibilities",
        "city",
        "state",
        "country",
        "company_website_url",
        "company_logo_url",
        "industry",
    ):
        safe[key] = text_value(key)
    # job_descriptions.remote_policy is NOT NULL, while ATS providers such as
    # Greenhouse legitimately omit remote-work metadata.
    safe["remote_policy"] = text_value("remote_policy", "unknown")
    safe["experience_level"] = (
        text_value("experience_level")
        or safe["experience_required"]
        or UNKNOWN_EXPERIENCE_LEVEL
    )
    for key in ("skills_required", "skills"):
        value = safe.get(key)
        if isinstance(value, str):
            value = [part.strip() for part in value.replace(";", ",").split(",")]
        safe[key] = (
            [part.strip() for part in value if isinstance(part, str) and part.strip()]
            if isinstance(value, (list, tuple, set))
            else []
        )
    structured = safe.get("structured_data")
    if not isinstance(structured, (dict, list)):
        structured = {}
    try:
        # Fail early with a clear per-job reason for unsupported metadata
        # rather than letting asyncpg abort the company transaction.
        json.dumps(structured)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ATS structured_data is not JSON-compatible: {exc}") from exc
    safe["structured_data"] = structured
    safe["created_at"] = parse_ats_datetime(safe.get("created_at"))
    safe["valid_through"] = parse_ats_datetime(safe.get("valid_through"))
    safe["job_url"] = _valid_http_url(safe.get("job_url"))
    return safe
