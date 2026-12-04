from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text


JOB_SEARCH_PHRASES = (
    "find me jobs",
    "show me jobs",
    "get me jobs",
    "give me jobs",
    "show me matches",
    "find matches",
    "job matches",
    "matching jobs",
    "jobs that match",
    "match my profile",
    "roles that suit",
    "suitable roles",
    "what jobs",
    "any jobs",
    "search jobs",
    "look for jobs",
    "recommend jobs",
    "job recommendations",
    "show roles",
    "find roles",
)

PREFERENCE_UPDATE_PHRASES = (
    "interested in",
    "looking for",
    "want to work",
    "want a",
    "want to be",
    "prefer",
    "mainly interested",
    "mostly interested",
    "focus on",
    "focused on",
    "switch to",
    "move into",
    "transition to",
    "targeting",
    "seeking",
)


@dataclass(frozen=True)
class CandidateRecommendationDependencies:
    session_local: Callable[..., Any]
    candidate_visible_where: Callable[[str], str]
    stored_experience_eligibility: Callable[[dict, dict], dict]
    stored_relevance: Callable[[dict, dict], dict] | None = None
    logger: logging.Logger | None = None
    eligible_ids: Callable[..., Any] | None = None
    visible_where: Callable[[str], str] | None = None
    has_active_subscription: Callable[[dict], bool] | None = None
    refresh_matches: Callable[..., Any] | None = None
    claim_access: Callable[[str, dict, bool, Any, list[str], str], Any] | None = None
    normalize_opportunity_type: Callable[[Any], Any] | None = None
    recommendations_stale: Callable[[Any, str], Any] | None = None
    http_exception: type[Exception] | None = None
    voice_intake_completed: Callable[[dict], bool] | None = None
    profile_strength_percent: Callable[[str, dict], Any] | None = None
    canonical_preferences: Callable[[dict, dict | None], dict] | None = None
    product_current_date: Callable[[], Any] | None = None


def is_job_search_request(message: str) -> bool:
    normalized = message.lower()
    return any(phrase in normalized for phrase in JOB_SEARCH_PHRASES)


def is_preference_update_with_job_search(message: str) -> bool:
    normalized = message.lower()
    has_preference = any(phrase in normalized for phrase in PREFERENCE_UPDATE_PHRASES)
    has_job_search = is_job_search_request(normalized) or any(
        word in normalized for word in ("show me", "matching", "matches", "jobs", "roles")
    )
    return has_preference and has_job_search


def format_jobs_for_context(jobs: list[dict]) -> str:
    if not jobs:
        return "No matching jobs found in the database at this time."
    lines = [f"Found {len(jobs)} matching job(s) from the database:\n"]
    for index, job in enumerate(jobs[:10], 1):
        score = f"{job['match_score']:.0%}" if job.get("match_score") is not None else "N/A"
        lines.append(
            f"{index}. {job['title']} at {job['company']} — {job['location'] or 'Location not specified'}\n"
            f"   Salary: {job['salary'] or 'Not specified'} | Match: {score}\n"
            f"   {(job['description'] or '')[:200].strip()}"
        )
    return "\n".join(lines)


async def retrieve_chat_matches(
    candidate_id: str,
    candidate: dict,
    opportunity_type: str,
    dependencies: CandidateRecommendationDependencies,
) -> list[dict]:
    """Return the ranked, eligible recommendations used by chat context."""
    eligible_ids: list[str] = []
    async with dependencies.session_local() as db:
        count_result = await db.execute(
            text(
                "SELECT COUNT(*) FROM candidate_job_recommendations "
                "WHERE candidate_id = :cid"
            ),
            {"cid": candidate_id},
        )
        recommendation_count = count_result.scalar() or 0
    if not recommendation_count and dependencies.refresh_matches:
        await dependencies.refresh_matches(
            candidate_id, candidate, dependencies.session_local
        )
    eligible_ids = await eligible_recommendation_ids(
        candidate_id, candidate, opportunity_type, dependencies
    )
    if not eligible_ids:
        return []
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(
                f"""
                SELECT cjr.match_score, jd.title, jd.company_name, jd.location,
                       jd.salary_range, jd.description
                FROM candidate_job_recommendations cjr
                LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND cjr.id = ANY(CAST(:eligible_ids AS uuid[]))
                  AND {dependencies.candidate_visible_where('jd')}
                  AND jd.is_active IS TRUE
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                ORDER BY cjr.recommendation_rank ASC NULLS LAST,
                         cjr.match_score DESC NULLS LAST
                LIMIT 10
                """
            ),
            {
                "cid": candidate_id,
                "opportunity_type": opportunity_type,
                "eligible_ids": eligible_ids,
            },
        )
        rows = result.mappings().fetchall()
    return [
        {
            "title": row["title"] or "",
            "company": row["company_name"] or "",
            "location": row["location"] or "",
            "salary": row["salary_range"] or "",
            "description": row["description"] or "",
            "match_score": float(row["match_score"])
            if row["match_score"] is not None
            else None,
        }
        for row in rows
    ]


async def eligible_recommendation_ids(
    candidate_id: str,
    candidate: dict,
    opportunity_type: str,
    dependencies: CandidateRecommendationDependencies,
) -> list[str]:
    async with dependencies.session_local() as db:
        rows = await db.execute(
            text(f"""
            SELECT cjr.id, jd.title, jd.description, jd.requirements,
                   jd.skills, jd.skills_required, jd.experience_required
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL
              AND jd.is_active IS TRUE
              AND {dependencies.candidate_visible_where("jd")}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
        """),
            {"cid": candidate_id, "opportunity_type": opportunity_type},
        )
        return [
            str(row[0] if not hasattr(row, "keys") else row["id"])
            for row in rows.fetchall()
            if (dependencies.stored_relevance or dependencies.stored_experience_eligibility)(
                candidate,
                {
                    "title": row[1] if not hasattr(row, "keys") else row["title"],
                    "description": row[2] if not hasattr(row, "keys") else row["description"],
                    "requirements": row[3] if not hasattr(row, "keys") else row["requirements"],
                    "skills": row[4] if not hasattr(row, "keys") else row["skills"],
                    "skills_required": row[5] if not hasattr(row, "keys") else row["skills_required"],
                    "experience_required": row[6] if not hasattr(row, "keys") else row["experience_required"],
                },
            )["eligible"]
        ]


async def candidate_recommendations_are_stale(db: Any, candidate_id: str, dependencies: CandidateRecommendationDependencies) -> bool:
    result = await db.execute(text("""
        SELECT last_full_recommendation_refresh_at,
               matching_profile_revision,
               last_full_recommendation_revision
        FROM candidates WHERE id = :cid LIMIT 1
    """), {"cid": candidate_id})
    row = result.mappings().fetchone()
    if not row:
        return True
    timestamp = row["last_full_recommendation_refresh_at"]
    if row["matching_profile_revision"] != row["last_full_recommendation_revision"]:
        return True
    if timestamp is not None and (timestamp.tzinfo is None or timestamp > datetime.now(timezone.utc)):
        if dependencies.logger:
            dependencies.logger.warning("[matching] Invalid candidate refresh timestamp for %s", candidate_id)
        return True
    return timestamp is None or timestamp < datetime.now(timezone.utc) - timedelta(hours=24)


async def retrieve_candidate_jobs(candidate_id: str, candidate: dict, opportunity_type: str, request_more: bool, access_date: Any, response: Any, dependencies: Any) -> list[dict]:
    eligible_ids = await dependencies.eligible_ids(candidate_id, candidate, opportunity_type)
    clause = "cjr.id = ANY(CAST(:eligible_ids AS uuid[]))"
    params = {"cid": candidate_id, "opportunity_type": opportunity_type, "eligible_ids": eligible_ids}
    async with dependencies.session_local() as db:
        available = await db.execute(text(f"SELECT COUNT(*) FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL AND {clause} AND {dependencies.visible_where('jd')} AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type AND NOT EXISTS (SELECT 1 FROM candidate_daily_job_access access WHERE access.candidate_id = cjr.candidate_id AND access.recommendation_id = cjr.id)"), params)
        unaccessed = available.scalar() or 0
        stale = await dependencies.recommendations_stale(db, candidate_id) if dependencies.recommendations_stale else False
    refresh_requested = stale or (
        not dependencies.has_active_subscription(candidate)
        and unaccessed == 0
        and bool(eligible_ids)
    )
    if refresh_requested:
        try:
            refreshed = await dependencies.refresh_matches(candidate_id, candidate, dependencies.session_local)
            if refreshed:
                eligible_ids = await dependencies.eligible_ids(candidate_id, candidate, opportunity_type)
                params["eligible_ids"] = eligible_ids
        except Exception as exc:
            dependencies.logger.warning("[matching] On-demand matching failed for %s: %s", candidate_id, exc)
    async with dependencies.session_local() as db:
        total = await db.execute(text(f"SELECT COUNT(*) FROM candidate_job_recommendations cjr JOIN job_descriptions jd ON jd.id = cjr.job_id WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL AND {clause} AND {dependencies.visible_where('jd')} AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type"), params)
        total_count = total.scalar() or 0
    limited = await dependencies.claim_access(
        candidate_id,
        candidate,
        request_more,
        access_date,
        eligible_ids,
        opportunity_type,
    )
    async with dependencies.session_local() as db:
        rows = await db.execute(text(f"""
            SELECT cjr.id AS rec_id, cjr.job_id, cjr.match_score, cjr.recommendation_rank,
                   cjr.match_reason, cjr.tracked_at, cjr.applied_at, cjr.hidden_at,
                   cjr.viewed_at, cjr.status AS application_status, cjr.agency_id AS application_agency_id,
                   cjr.job_role AS application_job_role, jd.title, jd.company_name, jd.location,
                   jd.salary_range, jd.employment_type, jd.remote_policy, jd.experience_level,
                   jd.experience_required, jd.created_at, jd.skills_required, jd.description,
                   jd.requirements, jd.skills, jd.company_logo_url, jd.job_url, jd.opportunity_type
            FROM candidate_job_recommendations cjr LEFT JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NULL AND {clause}
              AND {dependencies.visible_where('jd')}
              AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
            ORDER BY cjr.recommendation_rank ASC NULLS LAST, cjr.match_score DESC NULLS LAST
        """), params)
        raw_results = rows.mappings().fetchall()
        result_columns = [
            "rec_id", "job_id", "match_score", "recommendation_rank", "match_reason",
            "tracked_at", "applied_at", "hidden_at", "viewed_at", "application_status",
            "application_agency_id", "application_job_role", "title", "company_name",
            "location", "salary_range", "employment_type", "remote_policy", "experience_level",
            "experience_required", "created_at", "skills_required", "description", "requirements",
            "skills", "company_logo_url", "job_url", "opportunity_type",
        ]
        results = [
            dict(row) if hasattr(row, "keys") else dict(zip(result_columns, row))
            for row in raw_results
        ]
    accessible_ids = set()
    if limited:
        async with dependencies.session_local() as db:
            access_rows = await db.execute(text("SELECT recommendation_id FROM candidate_daily_job_access WHERE candidate_id = :cid AND access_date = :access_date"), {"cid": candidate_id, "access_date": access_date})
            accessible_ids = {str(row[0]) for row in access_rows.fetchall()}
    output = []
    for row in results:
        if limited and str(row["rec_id"]) not in accessible_ids:
            output.append({"id": str(row["rec_id"]), "locked": True, "recommendation_rank": row["recommendation_rank"]})
            continue
        created = row["created_at"].isoformat() if row["created_at"] is not None and hasattr(row["created_at"], "isoformat") else row["created_at"]
        output.append({"id": str(row["rec_id"]), "job_id": str(row["job_id"]) if row["job_id"] else None, "title": row["title"] or "", "company": row["company_name"] or "", "location": row["location"] or "", "salary": row["salary_range"] or "", "salary_range": row["salary_range"] or "", "employment_type": row["employment_type"] or None, "remote_policy": row["remote_policy"] or None, "experience_level": row["experience_level"] or row["experience_required"] or None, "posted_at": created, "created_at": created, "skills_required": row["skills_required"] or row["skills"] or [], "description": row["description"] or "", "requirements": row["requirements"] or "", "skills": row["skills"] or [], "logo": row["company_logo_url"] or None, "match_score": float(row["match_score"]) if row["match_score"] is not None else None, "recommendation_rank": row["recommendation_rank"], "match_reason": row["match_reason"], "tracked": row["tracked_at"] is not None, "applied": row["applied_at"] is not None, "viewed": row["viewed_at"] is not None, "application_status": row["application_status"], "job_url": row["job_url"] or None, "opportunity_type": dependencies.normalize_opportunity_type(row["opportunity_type"]) or "jobs", "locked": False})
    if response is not None:
        response.headers["X-Total-Matching-Jobs"] = str(total_count)
    return output


async def retrieve_candidate_jobs_for_candidate(
    candidate_id: str,
    candidate: dict,
    request_more: bool,
    response: Any,
    dependencies: CandidateRecommendationDependencies,
) -> list[dict]:
    """Apply candidate recommendation eligibility and retrieve visible jobs."""
    if not all(
        (
            dependencies.http_exception,
            dependencies.voice_intake_completed,
            dependencies.profile_strength_percent,
            dependencies.canonical_preferences,
            dependencies.product_current_date,
            dependencies.normalize_opportunity_type,
        )
    ):
        raise RuntimeError("Candidate recommendation eligibility dependencies are required")

    opportunity_type = (
        dependencies.normalize_opportunity_type(
            candidate.get("opportunity_type")
            or dependencies.canonical_preferences(
                candidate, candidate.get("_prefs_row")
            ).get("opportunity_type")
        )
        or "jobs"
    )
    if not dependencies.voice_intake_completed(candidate):
        raise dependencies.http_exception(
            status_code=409,
            detail={
                "code": "voice_intake_required",
                "message": "Complete Voice Intake before personalized job recommendations are available.",
            },
        )
    if await dependencies.profile_strength_percent(candidate_id, candidate) < 90:
        raise dependencies.http_exception(
            status_code=403,
            detail={
                "code": "profile_strength_required",
                "message": "Profile Strength must be at least 90% to view jobs.",
            },
        )
    return await retrieve_candidate_jobs(
        candidate_id,
        candidate,
        opportunity_type,
        request_more,
        dependencies.product_current_date(),
        response,
        dependencies,
    )
