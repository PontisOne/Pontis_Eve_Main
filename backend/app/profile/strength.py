"""Profile-strength source construction and completeness helpers."""

from __future__ import annotations

import inspect
import os
import re
from typing import Any, Callable

from sqlalchemy import text

from app.profile.projection import parse_raw_data


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_list_items(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, str) and item.strip():
            return True
        if isinstance(item, dict) and any(
            _has_text(item.get(key))
            for key in (
                "name",
                "title",
                "degree",
                "institution",
                "company",
                "description",
                "value",
            )
        ):
            return True
    return False


def _has_candidate_certificates(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, dict):
            if any(_has_text(item.get(key)) for key in ("id", "file_name", "file_path")):
                return True
            if item:
                return True
        elif _has_text(item):
            return True
    return False


def _prefer_canonical_value(primary: Any, fallback: Any) -> Any:
    if _has_text(primary) or _has_list_items(primary):
        return primary
    if isinstance(primary, (int, float)) and primary is not None:
        return primary
    if primary is not None and primary != "":
        return primary
    return fallback


def build_profile_strength_source(profile: dict, raw_data: dict | None = None) -> dict:
    """Build the canonical profile view used by the strength engine."""
    raw = raw_data if isinstance(raw_data, dict) else parse_raw_data(profile.get("raw_data"))
    parsed_resume = parse_raw_data(profile.get("parsed_resume_json"))
    strength_profile = dict(profile)
    strength_profile["raw_data"] = raw
    fallback_map = {
        "name": parsed_resume.get("name"),
        "email": parsed_resume.get("email"),
        "phone": parsed_resume.get("phone"),
        "location": parsed_resume.get("location"),
        "headline": parsed_resume.get("headline"),
        "current_role": parsed_resume.get("current_role") or parsed_resume.get("headline"),
        "current_company": parsed_resume.get("current_company"),
        "summary": parsed_resume.get("summary") or parsed_resume.get("bio"),
        "experience_years": parsed_resume.get("experience_years"),
        "skills": parsed_resume.get("skills"),
        "work_experience": parsed_resume.get("work_experience"),
        "education": parsed_resume.get("education"),
        "certifications": parsed_resume.get("certifications"),
        "photo_url": parsed_resume.get("photo_url"),
    }
    for field, fallback in fallback_map.items():
        strength_profile[field] = _prefer_canonical_value(strength_profile.get(field), fallback)
    strength_profile["candidate_certificates"] = profile.get("candidate_certificates") or []
    return strength_profile


def apply_profile_strength_test_override(candidate: dict, result: dict) -> dict:
    """Apply the existing temporary candidate-specific test override."""
    if os.environ.get("EVE_ENABLE_PROFILE_STRENGTH_TEST_OVERRIDE", "").strip().lower() not in {
        "1", "true", "yes"
    }:
        return result
    if str(candidate.get("id") or candidate.get("candidate_id") or "") != "53a744f8-3292-4339-8533-f9a2f2f93e96":
        return result
    overridden = dict(result)
    overridden["percent"] = 90
    overridden["label"] = "Strong"
    overridden["profile_strength"] = {
        **(result.get("profile_strength") or {}),
        "percent": 90,
        "label": "Strong",
    }
    return overridden


def has_work_experience(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    return any(
        isinstance(item, dict)
        and any(_has_text(item.get(key)) for key in ("title", "company", "description", "summary"))
        for item in value
    )


def has_photo(
    profile: dict, raw_data: dict, candidate_photo_url: Callable[[dict, dict], Any] | None = None
) -> bool:
    if candidate_photo_url is not None:
        return bool(candidate_photo_url(profile, raw_data))
    return bool(raw_data.get("photo_url") or raw_data.get("photo_file_path") or profile.get("photo_url"))


def has_target_role(profile: dict, raw_data: dict) -> bool:
    return any(_has_text(value) for value in (profile.get("headline"), profile.get("current_role"))) or _has_list_items(raw_data.get("preferred_roles"))


_PROJECT_HINT_PATTERNS = (
    r"\bproject(?:s)?\b",
    r"\bportfolio\b",
    r"\bcase study\b",
    r"\binitiative(?:s)?\b",
    r"\bwork sample(?:s)?\b",
)


def has_projects(profile: dict, raw_data: dict) -> bool:
    if _has_list_items(raw_data.get("projects")) or _has_list_items(profile.get("projects")):
        return True
    project_summary = raw_data.get("project_summary") or raw_data.get("projects_summary")
    if _has_text(project_summary):
        return True
    voice_intake = raw_data.get("voice_intake") or {}
    for turn in voice_intake.get("completed_turns") or []:
        question = " ".join(str((turn or {}).get("question") or "").split())
        answer = " ".join(str((turn or {}).get("answer") or "").split())
        if not answer:
            continue
        if any(re.search(pattern, question, re.IGNORECASE) for pattern in _PROJECT_HINT_PATTERNS):
            return True
        if any(re.search(pattern, answer, re.IGNORECASE) for pattern in _PROJECT_HINT_PATTERNS):
            return True
    return False


def has_preferences(profile: dict, raw_data: dict) -> bool:
    values = [
        profile.get("location"),
        raw_data.get("availability"),
        raw_data.get("location_preferences"),
        raw_data.get("work_type_preference"),
        raw_data.get("notice_period"),
        raw_data.get("salary_expectation"),
        raw_data.get("career_goals"),
        raw_data.get("target_industries"),
    ]
    return any(_has_text(value) or _has_list_items(value) for value in values)


_FRESHER_ROLE_HINTS = (
    "student", "intern", "fresher", "graduate", "new grad", "entry level", "junior", "trainee"
)


def is_fresher_profile(profile: dict, raw_data: dict) -> bool:
    if has_work_experience(profile.get("work_experience") or profile.get("experience")):
        return False
    years = profile.get("experience_years")
    try:
        if years is not None and float(years) >= 2:
            return False
    except (TypeError, ValueError):
        pass
    role_text = " ".join(
        str(value).lower()
        for value in (profile.get("headline"), profile.get("current_role"), raw_data.get("current_role"))
        if _has_text(value)
    )
    if any(hint in role_text for hint in _FRESHER_ROLE_HINTS):
        return True
    return not role_text or not any(token in role_text for token in ("senior", "lead", "principal", "manager", "director"))


PROFILE_STRENGTH_WEIGHTS = (
    ("name", 5), ("email", 5), ("photo", 5), ("work_experience", 15),
    ("skills", 15), ("target_role", 15), ("projects", 15), ("education", 10),
    ("certifications", 5), ("preferences", 10),
)


def profile_strength_weights(profile: dict, raw_data: dict) -> dict[str, int]:
    weights = {name: weight for name, weight in PROFILE_STRENGTH_WEIGHTS}
    if not is_fresher_profile(profile, raw_data):
        return weights
    weights["work_experience"] = 0
    weights["skills"] += 4
    weights["projects"] += 4
    weights["education"] += 2
    weights["certifications"] += 2
    weights["target_role"] += 2
    weights["preferences"] += 1
    return weights


def calculate_profile_strength(
    profile: dict, raw_data: dict | None = None, prefs_row: dict | None = None
) -> tuple[int, str]:
    """Compatibility-shaped adapter over the authoritative strength service."""
    from profile_strength_service import calculate_profile_strength_compat

    strength_profile = build_profile_strength_source(profile, raw_data)
    return calculate_profile_strength_compat(strength_profile, strength_profile.get("raw_data"), prefs_row)


async def effective_profile_strength_percent(
    candidate_id: str, candidate: dict, dependencies: Any
) -> int:
    """Calculate the effective strength used by Jobs/Chat authorization."""
    scoring_candidate = dict(candidate)
    load_certificates = dependencies.persistence.load_certificates_callback
    if load_certificates is not None:
        certificates = load_certificates(candidate_id)
        if inspect.isawaitable(certificates):
            certificates = await certificates
        scoring_candidate["candidate_certificates"] = certificates
    raw_data = parse_raw_data(scoring_candidate.get("raw_data"))
    async with dependencies.persistence.session_local() as db:
        row = await db.execute(
            text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"),
            {"cid": candidate_id},
        )
        prefs_row_result = row.mappings().fetchone()
    prefs_row = dict(prefs_row_result) if prefs_row_result else None
    result = dependencies.calculate_profile_strength(scoring_candidate, raw_data, prefs_row)
    effective_result = dependencies.apply_test_override(scoring_candidate, result)
    return effective_result["percent"]
