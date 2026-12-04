"""Read-only, candidate-scoped conversational job search."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from app.job_ingestion.lifecycle import candidate_visible_where
from job_search_schemas import JobSearchContext, JobSearchFilters


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def normalize_preferences(row: dict[str, Any] | None) -> dict[str, Any]:
    row = row or {}
    raw = row.get("raw_data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    raw = raw if isinstance(raw, dict) else {}
    return {
        "role": next(
            iter(_as_list(row.get("preferred_roles") or raw.get("preferred_roles"))),
            None,
        ),
        "roles": _as_list(row.get("preferred_roles") or raw.get("preferred_roles")),
        "location": next(
            iter(
                _as_list(
                    row.get("preferred_locations") or raw.get("preferred_locations")
                )
            ),
            None,
        ),
        "locations": _as_list(
            row.get("preferred_locations") or raw.get("preferred_locations")
        ),
        "employment_type": next(
            iter(_as_list(row.get("employment_types") or raw.get("employment_types"))),
            None,
        ),
        "employment_types": _as_list(
            row.get("employment_types") or raw.get("employment_types")
        ),
        "workplace": row.get("remote_preference") or raw.get("remote_preference") or "",
        "willing_to_relocate": row.get(
            "willing_to_relocate", raw.get("willing_to_relocate")
        ),
        "skills": _as_list(row.get("skills") or raw.get("skills")),
        "experience": row.get("experience") or raw.get("experience") or "",
    }


def resolve_filters(
    explicit: JobSearchFilters,
    context: JobSearchContext | None,
    preferences: dict[str, Any],
) -> tuple[JobSearchFilters, JobSearchContext]:
    previous = context or JobSearchContext()
    defaults = {
        "role": preferences.get("role"),
        "location": preferences.get("location"),
        "workplace": preferences.get("workplace") or None,
        "employment_type": preferences.get("employment_type"),
        "skills": preferences.get("skills") or [],
    }
    values = explicit.model_dump(exclude_none=True)
    for key, value in defaults.items():
        if key not in values or values[key] in (None, "", []):
            prior = getattr(previous, key)
            values[key] = prior if prior not in (None, "", []) else value
    resolved = JobSearchFilters.model_validate(values)
    return resolved, JobSearchContext.model_validate(
        resolved.model_dump(exclude={"page", "page_size"})
    )


def _filter_values(
    explicit: JobSearchFilters,
    context: JobSearchContext | None,
    preferences: dict[str, Any],
    field: str,
    preference_field: str,
) -> list[str]:
    explicit_value = getattr(explicit, field)
    if explicit_value:
        return [explicit_value]
    context_value = getattr(context, field, None) if context else None
    if context_value:
        return [context_value]
    return [
        str(value)
        for value in preferences.get(preference_field, [])
        if str(value).strip()
    ]


async def get_candidate_preferences(db: Any, candidate_id: str) -> dict[str, Any]:
    result = await db.execute(
        text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"),
        {"cid": candidate_id},
    )
    return normalize_preferences(dict(result.mappings().fetchone() or {}))


def _workplace_sql(value: str | None) -> tuple[str, dict[str, Any]]:
    if not value:
        return "", {}
    normalized = value.strip().lower()
    if normalized in {"remote", "remote-only"}:
        return (
            "AND (LOWER(COALESCE(jd.remote_policy, '')) LIKE '%remote%' OR jd.remote IS TRUE)",
            {},
        )
    if normalized == "hybrid":
        return "AND LOWER(COALESCE(jd.remote_policy, '')) LIKE '%hybrid%'", {}
    if normalized in {"onsite", "on-site", "office"}:
        return (
            "AND COALESCE(jd.remote, FALSE) IS FALSE AND LOWER(COALESCE(jd.remote_policy, '')) NOT LIKE '%remote%'",
            {},
        )
    return "", {}


async def search_jobs(
    db: Any,
    candidate_id: str,
    explicit: JobSearchFilters,
    context: JobSearchContext | None,
) -> tuple[dict[str, Any], JobSearchContext]:
    preferences = await get_candidate_preferences(db, candidate_id)
    filters, next_context = resolve_filters(explicit, context, preferences)
    clauses = [candidate_visible_where("jd")]
    params: dict[str, Any] = {
        "limit": filters.page_size,
        "offset": (filters.page - 1) * filters.page_size,
    }
    roles = _filter_values(explicit, context, preferences, "role", "roles")
    locations = _filter_values(explicit, context, preferences, "location", "locations")
    employment_types = _filter_values(
        explicit, context, preferences, "employment_type", "employment_types"
    )
    if roles:
        role_clauses = []
        for index, role in enumerate(roles):
            key = f"role_{index}"
            role_clauses.append(
                f"(jd.title ILIKE :{key} OR jd.description ILIKE :{key} OR jd.requirements ILIKE :{key})"
            )
            params[key] = f"%{role}%"
        clauses.append("(" + " OR ".join(role_clauses) + ")")
    if locations:
        location_clauses = []
        for index, location in enumerate(locations):
            key = f"location_{index}"
            location_clauses.append(
                f"(jd.location ILIKE :{key} OR jd.city ILIKE :{key} OR jd.state ILIKE :{key} OR jd.country ILIKE :{key})"
            )
            params[key] = f"%{location}%"
        clauses.append("(" + " OR ".join(location_clauses) + ")")
    if employment_types:
        type_clauses = []
        for index, employment_type in enumerate(employment_types):
            key = f"employment_type_{index}"
            type_clauses.append(f"jd.employment_type ILIKE :{key}")
            params[key] = f"%{employment_type}%"
        clauses.append("(" + " OR ".join(type_clauses) + ")")
    workplace_clause, workplace_params = _workplace_sql(filters.workplace)
    if workplace_clause:
        clauses.append(workplace_clause.removeprefix("AND "))
        params.update(workplace_params)
    if filters.skills:
        skill_clauses = []
        for index, skill in enumerate(filters.skills):
            key = f"skill_{index}"
            skill_clauses.append(
                f"(CAST(jd.skills AS TEXT) ILIKE :{key} OR CAST(jd.skills_required AS TEXT) ILIKE :{key} OR jd.description ILIKE :{key})"
            )
            params[key] = f"%{skill}%"
        clauses.append("(" + " OR ".join(skill_clauses) + ")")
    experience_filter = (
        filters.experience_min is not None or filters.experience_max is not None
    )
    where = " AND ".join(f"({clause})" for clause in clauses)
    experience_join = ""
    if experience_filter:
        experience_join = """
            CROSS JOIN LATERAL (
                SELECT
                    (regexp_match(
                        LOWER(COALESCE(jd.experience_required, '')),
                        '([0-9]+(?:\\.[0-9]+)?)\\s*(?:-|to)\\s*([0-9]+(?:\\.[0-9]+)?)'
                    )) AS experience_range,
                    (regexp_match(
                        LOWER(COALESCE(jd.experience_required, '')),
                        '(?:minimum|at least|required|requires?)?\\s*([0-9]+(?:\\.[0-9]+)?)\\s*\\+?\\s*years?'
                    )) AS experience_single
            ) AS experience_match
        """
        min_expression = "COALESCE(NULLIF(experience_match.experience_range[1], '')::numeric, NULLIF(experience_match.experience_single[1], '')::numeric)"
        max_expression = "COALESCE(NULLIF(experience_match.experience_range[2], '')::numeric, NULLIF(experience_match.experience_single[1], '')::numeric)"
        if filters.experience_min is not None:
            clauses.append(f"{max_expression} >= :experience_min")
            params["experience_min"] = filters.experience_min
        if filters.experience_max is not None:
            clauses.append(f"{min_expression} <= :experience_max")
            params["experience_max"] = filters.experience_max
        where = " AND ".join(f"({clause})" for clause in clauses)
    result = await db.execute(
        text(f"""
            SELECT jd.id, jd.title, jd.company_name, jd.location, jd.city, jd.state,
                   jd.remote, jd.remote_policy, jd.employment_type, jd.skills,
                   jd.skills_required, jd.experience_required, jd.salary_range,
                   jd.description, jd.job_url
            FROM job_descriptions AS jd
            {experience_join}
            WHERE {where}
            ORDER BY jd.created_at DESC NULLS LAST, jd.id ASC
            LIMIT :limit OFFSET :offset
        """),
        {
            **params,
            "limit": filters.page_size,
            "offset": params["offset"],
        },
    )
    jobs = []
    for row in result.mappings().all():
        jobs.append(
            {
                "id": str(row["id"]),
                "title": row["title"] or "",
                "company": row["company_name"] or "",
                "location": row["location"]
                or ", ".join(filter(None, [row["city"], row["state"]])),
                "workplace": row["remote_policy"]
                or ("remote" if row["remote"] else "onsite"),
                "employment_type": row["employment_type"] or "",
                "skills": row["skills_required"] or row["skills"] or [],
                "experience": row["experience_required"] or "",
                "salary": row["salary_range"] or "",
                "description": (row["description"] or "")[:800],
                "application_url": row["job_url"] or "",
            }
        )
    return {
        "filters": filters.model_dump(),
        "page": filters.page,
        "page_size": filters.page_size,
        "jobs": jobs,
    }, next_context


async def get_job_details(db: Any, job_id: str) -> dict[str, Any] | None:
    result = await db.execute(
        text(f"""
            SELECT jd.id, jd.title, jd.company_name, jd.location, jd.city, jd.state,
                   jd.remote, jd.remote_policy, jd.employment_type, jd.skills,
                   jd.skills_required, jd.experience_required, jd.salary_range,
                   jd.description, jd.requirements, jd.job_url
            FROM job_descriptions AS jd
            WHERE jd.id = CAST(:job_id AS uuid)
              AND {candidate_visible_where("jd")}
            LIMIT 1
        """),
        {"job_id": job_id},
    )
    row = result.mappings().fetchone()
    if not row:
        return None
    return {
        "id": str(row["id"]),
        "title": row["title"] or "",
        "company": row["company_name"] or "",
        "location": row["location"]
        or ", ".join(filter(None, [row["city"], row["state"]])),
        "workplace": row["remote_policy"] or ("remote" if row["remote"] else "onsite"),
        "employment_type": row["employment_type"] or "",
        "skills": row["skills_required"] or row["skills"] or [],
        "experience": row["experience_required"] or "",
        "salary": row["salary_range"] or "",
        "description": row["description"] or "",
        "requirements": row["requirements"] or "",
        "application_url": row["job_url"] or "",
    }
