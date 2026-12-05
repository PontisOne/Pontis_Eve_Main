"""Candidate profile projection for the frontend response contract."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ProfileProjectionDependencies:
    sort_experience: Callable[[Any], list]
    truncate_date_to_month: Callable[[Any], str]
    is_open_ended_experience_value: Callable[[Any], bool]
    normalize_experience_text: Callable[[Any], str]
    build_voice_intake_resume: Callable[[dict], dict | None]
    calculate_profile_strength: Callable[[dict, dict, Any], dict]
    apply_strength_override: Callable[[dict, dict], dict]
    normalize_certifications: Callable[[Any], list]
    normalize_skills: Callable[..., list]
    normalize_projects: Callable[[Any], list]
    normalize_availability: Callable[[Any], Any]
    classify_preferences: Callable[..., dict]
    public_opportunity_type: Callable[[Any], Any]
    candidate_photo_url: Callable[[dict, dict], Any]
    build_career_gap_vapi_vars: Callable[[dict], dict]


def normalize_for_frontend(
    candidate: dict, dependencies: ProfileProjectionDependencies
) -> dict:
    work_exp = dependencies.sort_experience(candidate.get("work_experience") or [])
    experience = []
    for i, work in enumerate(work_exp):
        start = dependencies.truncate_date_to_month(
            work.get("start_date") or work.get("startDate") or ""
        )
        raw_end = work.get("end_date") or work.get("endDate") or ""
        end = dependencies.truncate_date_to_month(raw_end) if raw_end else ""
        current = not raw_end or dependencies.is_open_ended_experience_value(raw_end)
        dates = " — ".join(filter(None, [start, "Present" if current else end]))
        experience.append(
            {
                "id": work.get("id", f"exp-{i}"),
                "title": work.get("title", ""),
                "company": work.get("company", ""),
                "start_date": start,
                "end_date": end,
                "dates": dates,
                "description": work.get("description", ""),
            }
        )
    for i, work in enumerate(work_exp):
        if i >= len(experience):
            break
        experience[i]["start_date"] = dependencies.truncate_date_to_month(
            work.get("start_date") or work.get("startDate") or ""
        )
        experience[i]["end_date"] = dependencies.truncate_date_to_month(
            work.get("end_date") or work.get("endDate") or ""
        )
        if not experience[i].get("dates"):
            raw_end = work.get("end_date") or work.get("endDate") or ""
            experience[i]["dates"] = " — ".join(
                filter(
                    None,
                    [
                        experience[i]["start_date"],
                        experience[i]["end_date"]
                        or (
                            "Present"
                            if dependencies.is_open_ended_experience_value(raw_end)
                            else ""
                        ),
                    ],
                )
            )

    education = []
    for i, item in enumerate(candidate.get("education") or []):
        start = dependencies.truncate_date_to_month(item.get("start_date") or "")
        end = dependencies.truncate_date_to_month(item.get("end_date") or "")
        dates = " — ".join(filter(None, [start, end]))
        if not dates:
            dates = dependencies.normalize_experience_text(
                item.get("dates") or item.get("duration") or ""
            )
        education.append(
            {
                "id": item.get("id", f"edu-{i}"),
                "degree": item.get("degree", ""),
                "institution": item.get("institution", ""),
                "dates": dates,
            }
        )

    raw_data = candidate.get("raw_data") or {}
    if isinstance(raw_data, str):
        try:
            raw_data = json.loads(raw_data)
        except Exception:
            raw_data = {}
    voice_resume = raw_data.get("voice_intake")
    if not isinstance(voice_resume, dict):
        voice_resume = dependencies.build_voice_intake_resume(
            {**candidate, "raw_data": raw_data}
        )
    strength = dependencies.calculate_profile_strength(
        candidate, raw_data, candidate.get("_prefs_row")
    )
    strength = dependencies.apply_strength_override(candidate, strength)
    preferences = candidate.get("_prefs_row") or {}

    def preference_value(field: str, fallback: Any = None) -> Any:
        value = preferences.get(field)
        return fallback if value is None else value

    certifications = dependencies.normalize_certifications(raw_data.get("certifications") or [])
    key_skills = dependencies.normalize_skills(
        candidate.get("skills") or [], certifications=certifications
    )
    preference_view = dependencies.classify_preferences(
        preference_value("preferred_roles", raw_data.get("preferred_roles")) or [],
        preference_value("employment_types", raw_data.get("employment_types")) or [],
        {"willing_to_relocate": preference_value("willing_to_relocate", raw_data.get("willing_to_relocate"))},
    )
    profile = {
        "candidate_id": str(candidate.get("id") or candidate.get("candidate_id") or ""),
        "name": candidate.get("name", ""),
        "email": candidate.get("email", ""),
        "phone": candidate.get("phone", ""),
        "opportunity_type": dependencies.public_opportunity_type(candidate.get("opportunity_type")) or "job",
        "location": candidate.get("location", ""),
        "headline": candidate.get("current_role", "") or candidate.get("headline", ""),
        "current_company": candidate.get("current_company", ""),
        "bio": candidate.get("summary", ""),
        "experience_years": candidate.get("experience_years") or candidate.get("total_experience_years"),
        "keySkills": key_skills,
        "experience": experience,
        "education": education,
        "availability": dependencies.normalize_availability(raw_data.get("availability", "")) or raw_data.get("availability", ""),
        "notice_period": raw_data.get("notice_period", ""),
        "salary_expectation": raw_data.get("salary_expectation", ""),
        "preferred_roles": preference_view.get("preferred_roles", []),
        "employment_types": preference_view.get("employment_types", []),
        "job_search_status": preference_value("job_search_status"),
        "willing_to_relocate": preference_view.get("willing_to_relocate"),
        "certifications": certifications,
        "projects": dependencies.normalize_projects(raw_data.get("projects")),
        "additional_information": raw_data.get("additional_information", ""),
        "hobbies": raw_data.get("hobbies") or raw_data.get("interests") or [],
        "parsing_status": candidate.get("parsing_status", ""),
        "photo_url": dependencies.candidate_photo_url(candidate, raw_data),
        "profile_strength_percent": strength["percent"],
        "profile_strength_label": strength["label"],
        "strengthPercent": strength["percent"],
        "strength": strength["label"],
        "profile_strength_detail": strength,
        "recommendation_readiness": strength.get("recommendation_readiness"),
    }
    if isinstance(raw_data.get("voice_intake_summary"), dict):
        profile["voice_intake_summary_source"] = raw_data["voice_intake_summary"]
    if voice_resume:
        profile["voice_intake_resume"] = voice_resume
    profile.update(
        dependencies.build_career_gap_vapi_vars(
            {**candidate, "experience": experience, "raw_data": raw_data}
        )
    )
    return profile
