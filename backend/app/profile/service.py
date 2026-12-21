"""Candidate profile business workflows with explicit application dependencies."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text

from app.profile import change_log
from app.profile.persistence import (
    ProfilePersistenceDependencies,
    get_candidate_row,
    load_candidate_certificates,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProfileUpdateDependencies:
    persistence: ProfilePersistenceDependencies
    increment_matching_profile_revision: Callable[[Any, str], Any]
    profile_update_transaction: Callable[[Any], Any]
    trigger_matching: Callable[[str], Any]
    get_profile_payload: Callable[[str], Any]
    request_profile_ai: Callable[..., Any] | None = None


@dataclass(frozen=True)
class ProfileStrengthDependencies:
    persistence: ProfilePersistenceDependencies
    calculate_profile_strength: Callable[[dict, dict, Any], dict]
    apply_test_override: Callable[[dict, dict], dict]


_CERTIFICATION_FILLER = re.compile(
    r"\b(?:cert|certs|certificate|certificates|certification|certifications|"
    r"certified|course|courses|credential|credentials)\b"
)


def certification_key(value: Any) -> str:
    """Loose identity for a certification name, ignoring filler words."""
    text = re.sub(r"[^a-z0-9+#]+", " ", str(value or "").lower())
    return " ".join(_CERTIFICATION_FILLER.sub(" ", text).split()) or text.strip()


def _certification_names(values: Any) -> list[str]:
    names: list[str] = []
    for item in values if isinstance(values, list) else []:
        name = item.get("name") if isinstance(item, dict) else item
        name = str(name or "").strip()
        if name:
            names.append(name)
    return names


def certification_tombstones(raw: dict, new_certifications: list[str]) -> list[str]:
    """Remember certifications the candidate deleted in the profile editor.

    The profile shows the union of saved and profile-writer certifications, so
    deleting one from the saved list alone would let the writer's copy bring
    it back. A removed name is hidden until the candidate adds it again.
    """
    writer_value = raw.get("profile_writer")
    writer: dict = writer_value if isinstance(writer_value, dict) else {}
    display_value = writer.get("display")
    display: dict = display_value if isinstance(display_value, dict) else {}
    shown = _certification_names(raw.get("certifications")) + _certification_names(
        display.get("certifications")
    )
    kept = {certification_key(name) for name in new_certifications}
    tombstones: dict[str, str] = {}
    for name in _certification_names(raw.get("certifications_removed")) + shown:
        key = certification_key(name)
        if key and key not in kept:
            tombstones.setdefault(key, name)
    return list(tombstones.values())


async def update_profile(
    candidate_id: str, body: Any, dependencies: ProfileUpdateDependencies
) -> dict:
    existing = (
        await dependencies.persistence.get_candidate_row_callback(candidate_id)
        if dependencies.persistence.get_candidate_row_callback is not None
        else await get_candidate_row(candidate_id, dependencies.persistence)
    )
    raw = dependencies.persistence.parse_raw_data(existing.get("raw_data"))
    previous_raw = dict(raw)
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

    fields_set = getattr(body, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(body, "__fields_set__", set())
    fields_set = set(fields_set or ())

    def supplied(field: str, value: Any, fallback: Any) -> Any:
        return value if field in fields_set else fallback

    supplied_work_experience = "work_experience" in fields_set
    work_experience = []
    for record in (
        body.work_experience[:50]
        if supplied_work_experience
        else (existing.get("work_experience") or [])
    ):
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
    if not supplied_work_experience:
        work_experience = list(existing.get("work_experience") or [])

    supplied_education = "education" in fields_set
    education = []
    for record in (
        body.education[:30]
        if supplied_education
        else (existing.get("education") or [])
    ):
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
    if not supplied_education:
        education = list(existing.get("education") or [])

    skills = clean_list(
        supplied("skills", body.skills, existing.get("skills") or [])
    )
    certifications = clean_list(
        supplied("certifications", body.certifications, raw.get("certifications") or [])
    )
    preferred_roles = clean_list(
        supplied("preferred_roles", body.preferred_roles, raw.get("preferred_roles") or [])
    )
    primary_target_role = clean_text(
        supplied(
            "primary_target_role",
            getattr(body, "primary_target_role", None),
            raw.get("primary_target_role") or "",
        ),
        300,
    )
    if primary_target_role and primary_target_role.casefold() not in {
        role.casefold() for role in preferred_roles
    }:
        preferred_roles = [primary_target_role, *preferred_roles]
    hobbies = clean_list(
        supplied("hobbies", body.hobbies, raw.get("hobbies") or raw.get("interests") or [])
    )
    availability = clean_text(
        supplied("availability", body.availability, raw.get("availability") or ""), 200
    )
    salary_expectation = clean_text(
        supplied("salary_expectation", body.salary_expectation, raw.get("expected_salary") or ""),
        200,
    )
    additional_information = clean_text(
        supplied(
            "additional_information",
            body.additional_information,
            raw.get("additional_information") or "",
        )
    )
    name = clean_text(supplied("name", body.name, existing.get("name") or ""), 300)
    name_was_validly_supplied = "name" in fields_set and bool(name)
    if "name" in fields_set and not name:
        name = clean_text(existing.get("display_name") or existing.get("name") or "", 300)
    headline = clean_text(
        supplied("headline", body.headline, existing.get("current_role") or ""), 300
    )
    location = clean_text(
        supplied("location", body.location, existing.get("location") or ""), 300
    )
    bio = clean_text(supplied("bio", body.bio, existing.get("summary") or ""))
    experience_input = body.experience_years
    if experience_input is None:
        experience_input = existing.get("experience_years")
    previous_preferred_roles = raw.get("preferred_roles") or []
    if "certifications" in fields_set:
        raw["certifications_removed"] = certification_tombstones(raw, certifications)
    raw.update(
        {
            "availability": availability,
            "notice_period": availability,
            "expected_salary": salary_expectation,
            "certifications": certifications,
            "preferred_roles": preferred_roles,
            "additional_information": additional_information,
            "hobbies": hobbies,
            "interests": hobbies,
        }
    )
    if "primary_target_role" in fields_set or raw.get("primary_target_role"):
        raw["primary_target_role"] = primary_target_role
    parsed.update(
        {
            "work_experience": work_experience,
            "education": education,
            "skills": skills,
            "certifications": certifications,
        }
    )
    years = max(0.0, min(float(experience_input or 0), 80.0))
    matching_changed = any(
        (
            headline != (existing.get("current_role") or "")
            if field == "current_role"
            else location != (existing.get("location") or "")
            if field == "location"
            else years != (existing.get("experience_years") or 0)
            if field == "experience_years"
            else skills != (existing.get("skills") or [])
            if field == "skills"
            else work_experience != (existing.get("work_experience") or [])
        )
        for field in ("current_role", "location", "experience_years", "skills", "work_experience")
    ) or preferred_roles != previous_preferred_roles or primary_target_role != (
        previous_raw.get("primary_target_role") or ""
    )

    edited_values = {
        "name": (name, existing.get("name") or ""),
        "headline": (headline, existing.get("current_role") or ""),
        "location": (location, existing.get("location") or ""),
        "bio": (bio, existing.get("summary") or ""),
        "experience_years": (
            body.experience_years,
            existing.get("experience_years"),
        ),
        "skills": (skills, existing.get("skills") or []),
        "work_experience": (work_experience, existing.get("work_experience") or []),
        "education": (education, existing.get("education") or []),
        "certifications": (
            certifications,
            previous_raw.get("certifications") or [],
        ),
        "preferred_roles": (preferred_roles, previous_preferred_roles),
        "hobbies": (
            hobbies,
            previous_raw.get("hobbies") or previous_raw.get("interests") or [],
        ),
        "availability": (availability, previous_raw.get("availability") or ""),
        "salary_expectation": (
            salary_expectation,
            previous_raw.get("expected_salary") or "",
        ),
        "additional_information": (
            additional_information,
            previous_raw.get("additional_information") or "",
        ),
    }
    changes = _manual_edit_changes(fields_set, edited_values)
    # A manual save is the newest explicit instruction for these fields, so
    # it replaces any earlier chat override of them.
    from app.profile.command_service import drop_overrides_for_manual_edit

    drop_overrides_for_manual_edit(raw, set(changes))
    # Keep narrow field ownership metadata so a later resume replacement does
    # not erase information explicitly supplied through the profile editor.
    manual_profile_fields = set(raw.get("manual_profile_fields") or [])
    manual_profile_fields.update(
        {
            {
                "headline": "current_role",
                "bio": "summary",
            }.get(field, field)
            for field in changes
        }
    )
    raw["manual_profile_fields"] = sorted(manual_profile_fields)
    async with dependencies.persistence.session_local() as db:
        await db.execute(
            text(
                '\n            UPDATE candidates SET name = :name, display_name = :name, display_name_source = :display_name_source, "current_role" = :headline, location = :location,\n'
                '                experience_years = :experience_years, summary = :bio,\n'
                '                work_experience = CAST(:work_experience AS json), education = CAST(:education AS json),\n'
                '                skills = CAST(:skills AS json), raw_data = CAST(:raw_data AS jsonb),\n'
                '                parsed_resume_json = CAST(:parsed_resume AS jsonb), updated_at = now()\n'
                '            WHERE id = :cid\n        '
            ),
            {
                "cid": candidate_id,
                "name": name,
                "display_name_source": "manual" if name_was_validly_supplied else (existing.get("display_name_source") or "legacy"),
                "headline": headline,
                "location": location,
                "experience_years": years,
                "bio": bio,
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
    await change_log.record(
        dependencies.persistence.session_local,
        candidate_id,
        change_log.MANUAL,
        change_log.manual_changes(edited_values, changes),
    )
    if changes and dependencies.request_profile_ai is not None:
        # The profile writer is authoritative for the displayed profile, so a
        # manual edit is handed to it as the candidate's own words. Until the
        # run completes, the profile payload overlays the pending values.
        try:
            await dependencies.request_profile_ai(
                candidate_id, source="manual_edit", edit={"changes": changes}
            )
        except Exception as exc:  # the edit itself is already saved
            logger.warning(
                "[profile] manual edit writer request failed candidate=%s error=%s",
                candidate_id,
                type(exc).__name__,
            )
    return await dependencies.get_profile_payload(candidate_id)


def _manual_edit_changes(
    fields_set: set[str], values: dict[str, tuple[Any, Any]]
) -> dict[str, Any]:
    """Return only the supplied fields whose value really changed."""
    return {
        field: new
        for field, (new, old) in values.items()
        if field in fields_set and new is not None and new != old
    }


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
