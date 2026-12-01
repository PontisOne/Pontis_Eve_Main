from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from sqlalchemy import text


@dataclass(frozen=True)
class JobMatchImprovementDependencies:
    session_local: Callable[..., Any]
    candidate_visible_where: Callable[[str], str]
    get_candidate: Callable[[str], Awaitable[dict]]
    get_improvement_row: Callable[[str, str], Awaitable[dict]]
    get_guidance: Callable[..., Awaitable[dict]]
    resume_editor_payload: Callable[[dict], dict]
    candidate_skills: Callable[[dict], list]
    job_missing_requirements: Callable[..., dict]
    job_required_skills: Callable[..., list]
    canonical_skill_key: Callable[[Any], str]
    save_resume_editor_updates: Callable[[str, dict], Awaitable[dict]]
    validate_resume_fix_credit_claim: Callable[..., Awaitable[Any]]
    get_profile_payload: Callable[[str], Awaitable[dict]]
    refresh_candidate_job_match: Callable[..., Awaitable[Any]]
    http_exception: Callable[..., Exception]
    logger: logging.Logger


async def get_improvement_row(candidate_id: str, rec_id: str, dependencies: JobMatchImprovementDependencies) -> dict:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text(f"""
            SELECT cjr.match_score, jd.*
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid
              AND {dependencies.candidate_visible_where('jd')}
            LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        row = result.mappings().fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Recommendation not found.")
    return dict(row)


async def get_job_match_improvement(candidate_id: str, rec_id: str, dependencies: JobMatchImprovementDependencies) -> dict:
    candidate = await dependencies.get_candidate(candidate_id)
    row = await dependencies.get_improvement_row(candidate_id, rec_id)
    gaps = dependencies.job_missing_requirements(
        row["skills"], row["requirements"], candidate, row["experience_required"],
        skills_required=row.get("skills_required"), description=row.get("description"),
        structured_data=row.get("structured_data"), job_fields=row,
    )
    required_skills = dependencies.job_required_skills(
        row.get("skills"), row.get("skills_required"), row.get("description"),
        row.get("requirements"), row.get("structured_data"), row,
    )
    payload = {
        "match_score": float(row["match_score"]) if row["match_score"] is not None else None,
        "resume": dependencies.resume_editor_payload(candidate),
        "job_url": row.get("job_url") or None,
        "required_skills": required_skills,
        **gaps,
    }
    dependencies.logger.info("match_improvement_trace=%s", json.dumps({
        "implementation": "match-improvement-jd-competencies-v1",
        "candidate_id": candidate_id,
        "recommendation_id": rec_id,
        "selected_job_id": str(row.get("id") or ""),
        "backend_endpoint": "/api/candidate/{candidate_id}/jobs/{rec_id}/match-improvement",
        "job_from_db": {key: row.get(key) for key in ("title", "skills", "skills_required", "structured_data", "requirements", "description")},
        "extracted_required_skills": required_skills,
        "candidate_skills": dependencies.candidate_skills(candidate),
        "missing_skills": gaps["missing_skills"],
        "api_response": payload,
    }, default=str))
    return payload


async def improve_job_match(candidate_id: str, rec_id: str, profile_updates: dict, confirmed_skills: list, fix_credit_claim_id: str | None, dependencies: JobMatchImprovementDependencies, authorization: str | None = None) -> dict:
    guidance = await dependencies.get_guidance(candidate_id, rec_id, authorization)
    job_context = await dependencies.get_improvement_row(candidate_id, rec_id)
    previous_score = guidance["match_score"]
    before = await dependencies.get_candidate(candidate_id)
    await dependencies.validate_resume_fix_credit_claim(candidate_id, before, fix_credit_claim_id, rec_id)
    proposed_skills = profile_updates.get("skills") if isinstance(profile_updates, dict) else None
    if isinstance(proposed_skills, list):
        existing_keys = {dependencies.canonical_skill_key(skill) for skill in dependencies.candidate_skills(before)}
        missing_by_key = {dependencies.canonical_skill_key(skill): skill for skill in guidance.get("missing_skills", [])}
        confirmed_keys = {dependencies.canonical_skill_key(skill) for skill in confirmed_skills}
        unsupported = confirmed_keys - set(missing_by_key)
        if unsupported:
            raise dependencies.http_exception(status_code=422, detail="Confirmed skills must come from this job's current missing-skill list.")
        added_missing = {dependencies.canonical_skill_key(skill) for skill in proposed_skills if dependencies.canonical_skill_key(skill) not in existing_keys and dependencies.canonical_skill_key(skill) in missing_by_key}
        if not added_missing.issubset(confirmed_keys):
            raise dependencies.http_exception(status_code=422, detail="Confirm each missing job skill before adding it to your resume.")
    update_result = await dependencies.save_resume_editor_updates(candidate_id, profile_updates)
    candidate = await dependencies.get_candidate(candidate_id)
    profile = await dependencies.get_profile_payload(candidate_id)
    try:
        await dependencies.refresh_candidate_job_match(candidate_id, rec_id, candidate, dependencies.session_local)
    except Exception as exc:
        dependencies.logger.warning("[matching] Match refresh failed after candidate update for %s: %s", candidate_id, exc)
        raise dependencies.http_exception(status_code=503, detail="Your profile was updated, but the match could not be recalculated yet.") from exc
    async with dependencies.session_local() as db:
        result = await db.execute(text("SELECT match_score FROM candidate_job_recommendations WHERE id = :rid AND candidate_id = :cid LIMIT 1"), {"rid": rec_id, "cid": candidate_id})
        score = result.scalar()
    current_skills = {dependencies.canonical_skill_key(skill) for skill in dependencies.candidate_skills(before) if str(skill).strip()}
    changed_skills = [str(skill) for skill in (candidate.get("skills") or []) if str(skill).strip() and dependencies.canonical_skill_key(skill) not in current_skills]
    remaining = dependencies.job_missing_requirements(job_context["skills"], job_context["requirements"], candidate, job_context["experience_required"], skills_required=job_context.get("skills_required"), description=job_context.get("description"), structured_data=job_context.get("structured_data"), job_fields=job_context)
    return {
        "updated": bool(update_result.get("updated")), "previous_match_score": previous_score,
        "match_score": float(score) if score is not None else None, "changed_skills": changed_skills,
        "newly_added_skills": changed_skills, "changes": {"skills_added": changed_skills},
        "changes_applied": update_result.get("changed", []), "remaining_missing_skills": remaining["missing_skills"],
        "remaining_requirements": remaining["requirements"], "missing_skills": remaining["missing_skills"],
        "missing_requirements": remaining["requirements"], "experience_requirement": remaining["experience_requirement"],
        "required_skills": dependencies.job_required_skills(job_context.get("skills"), job_context.get("skills_required"), job_context.get("description"), job_context.get("requirements"), job_context.get("structured_data"), job_context),
        "profile": profile, "resume_download_url": f"/candidate/{candidate_id}/jobs/{rec_id}/resume/download",
    }
