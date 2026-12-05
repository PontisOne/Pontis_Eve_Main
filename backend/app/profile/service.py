"""Candidate profile business workflows with explicit application dependencies."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text

from app.profile.persistence import (
    ProfilePersistenceDependencies,
    get_candidate_row,
    load_candidate_certificates,
)


@dataclass(frozen=True)
class ProfileUpdateDependencies:
    persistence: ProfilePersistenceDependencies
    increment_matching_profile_revision: Callable[[Any, str], Any]
    profile_update_transaction: Callable[[Any], Any]
    trigger_matching: Callable[[str], Any]
    get_profile_payload: Callable[[str], Any]


@dataclass(frozen=True)
class ProfileStrengthDependencies:
    persistence: ProfilePersistenceDependencies
    calculate_profile_strength: Callable[[dict, dict, Any], dict]
    apply_test_override: Callable[[dict, dict], dict]


async def update_profile(
    candidate_id: str, body: Any, dependencies: ProfileUpdateDependencies
) -> dict:
    existing = (
        await dependencies.persistence.get_candidate_row_callback(candidate_id)
        if dependencies.persistence.get_candidate_row_callback is not None
        else await get_candidate_row(candidate_id, dependencies.persistence)
    )
    raw = dependencies.persistence.parse_raw_data(existing.get("raw_data"))
    parsed = dependencies.persistence.parse_raw_data(existing.get("parsed_resume_json"))

    def clean_text(value: Any, limit: int = 5000) -> str:
        return str(value or "").strip()[:limit]

    def clean_list(values: list[Any], limit: int = 100) -> list[str]:
        result: list[str] = []
        for value in values[:limit]:
            item = clean_text(value, 300)
            if item and item.casefold() not in {entry.casefold() for entry in result}:
                result.append(item)
        return result

    work_experience = []
    for record in body.work_experience[:50]:
        item = {
            key: clean_text(
                record.get(key), 5000 if key in ("description", "summary") else 300
            )
            for key in (
                "title", "company", "dates", "description", "summary", "duration",
                "start_date", "startDate", "end_date", "endDate", "location", "role",
            )
            if record.get(key) not in (None, "")
        }
        for key in ("title", "company", "dates", "description"):
            item.setdefault(key, "")
        if item["title"] or item["company"]:
            work_experience.append(item)

    education = []
    for record in body.education[:30]:
        item = {
            key: clean_text(record.get(key), 300)
            for key in (
                "degree", "institution", "dates", "duration", "start_date", "startDate",
                "end_date", "endDate", "field", "grade", "gpa", "cgpa", "percentage",
            )
            if record.get(key) not in (None, "")
        }
        for key in ("degree", "institution", "dates"):
            item.setdefault(key, "")
        if item["degree"] or item["institution"]:
            education.append(item)

    skills = clean_list(body.skills)
    certifications = clean_list(body.certifications)
    preferred_roles = clean_list(body.preferred_roles)
    hobbies = clean_list(body.hobbies)
    availability = clean_text(body.availability, 200)
    raw.update(
        {
            "availability": availability,
            "notice_period": availability,
            "expected_salary": clean_text(body.salary_expectation, 200),
            "certifications": certifications,
            "preferred_roles": preferred_roles,
            "additional_information": clean_text(body.additional_information),
            "hobbies": hobbies,
            "interests": hobbies,
        }
    )
    parsed.update(
        {
            "work_experience": work_experience,
            "education": education,
            "skills": skills,
            "certifications": certifications,
        }
    )
    years = max(0.0, min(float(body.experience_years or 0), 80.0))
    matching_changed = any(
        (
            body.headline != (existing.get("current_role") or "")
            if field == "current_role"
            else body.location != (existing.get("location") or "")
            if field == "location"
            else years != (existing.get("experience_years") or 0)
            if field == "experience_years"
            else skills != (existing.get("skills") or [])
            if field == "skills"
            else work_experience != (existing.get("work_experience") or [])
        )
        for field in ("current_role", "location", "experience_years", "skills", "work_experience")
    ) or preferred_roles != (raw.get("preferred_roles") or [])

    async with dependencies.persistence.session_local() as db:
        await db.execute(
            text(
                '\n            UPDATE candidates SET name = :name, "current_role" = :headline, location = :location,\n'
                '                experience_years = :experience_years, summary = :bio,\n'
                '                work_experience = CAST(:work_experience AS json), education = CAST(:education AS json),\n'
                '                skills = CAST(:skills AS json), raw_data = CAST(:raw_data AS jsonb),\n'
                '                parsed_resume_json = CAST(:parsed_resume AS jsonb), updated_at = now()\n'
                '            WHERE id = :cid\n        '
            ),
            {
                "cid": candidate_id,
                "name": clean_text(body.name, 300),
                "headline": clean_text(body.headline, 300),
                "location": clean_text(body.location, 300),
                "experience_years": years,
                "bio": clean_text(body.bio),
                "work_experience": json.dumps(work_experience),
                "education": json.dumps(education),
                "skills": json.dumps(skills),
                "raw_data": json.dumps(raw),
                "parsed_resume": json.dumps(parsed),
            },
        )
        if matching_changed:
            await dependencies.increment_matching_profile_revision(db, candidate_id)
        await db.commit()
    await dependencies.persistence.profile_cache.invalidate(candidate_id)
    if matching_changed:
        asyncio.ensure_future(dependencies.trigger_matching(candidate_id))
    return await dependencies.get_profile_payload(candidate_id)


async def get_profile_strength(
    candidate_id: str, dependencies: ProfileStrengthDependencies
) -> dict:
    candidate = (
        await dependencies.persistence.get_candidate_row_callback(candidate_id)
        if dependencies.persistence.get_candidate_row_callback is not None
        else await get_candidate_row(candidate_id, dependencies.persistence)
    )
    candidate["candidate_certificates"] = (
        await dependencies.persistence.load_certificates_callback(candidate_id)
        if dependencies.persistence.load_certificates_callback is not None
        else await load_candidate_certificates(candidate_id, dependencies.persistence)
    )
    raw_data = dependencies.persistence.parse_raw_data(candidate.get("raw_data"))
    async with dependencies.persistence.session_local() as db:
        row = await db.execute(
            text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"),
            {"cid": candidate_id},
        )
        prefs_row_result = row.mappings().fetchone()
    prefs_row = dict(prefs_row_result) if prefs_row_result else None
    result = dependencies.calculate_profile_strength(candidate, raw_data, prefs_row)
    return dependencies.apply_test_override(candidate, result)
