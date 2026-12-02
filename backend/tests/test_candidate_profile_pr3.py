from __future__ import annotations

import asyncio

from app.services import profile_readiness_service
from app.services.candidate_profile_merge_service import (
    ProfileMergeDependencies,
    merge_resume_into_existing_profile,
    merge_skills,
)
from app.services.profile_normalization_service import (
    _is_actual_job_role,
    _is_actual_location,
    _normalize_certifications,
    _normalize_opportunity_type,
    _normalize_projects,
    _normalize_skills,
    clean_text,
)
from candidate_profile_normalization import (
    normalize_candidate_for_matching,
    normalize_profile_fields,
)
from profile_strength_service import calculate_profile_strength_v2


def test_clean_text_preserves_none_and_falsy_values():
    assert clean_text(None) == ""
    assert clean_text(0) == "0"
    assert clean_text(False) == "False"
    assert clean_text("  hello\tworld\n") == "hello world"


def test_profile_field_normalization_rejects_invalid_scalars():
    result = normalize_profile_fields(
        {
            "current_role": "postgres",
            "location": "resume",
            "experience_years": True,
            "skills": ["Python", "python", "FastAPI"],
        }
    )
    assert "current_role" not in result
    assert "location" not in result
    assert "experience_years" not in result
    assert result["skills"] == ["Python", "FastAPI"]


def test_role_and_location_validation_accepts_real_values():
    assert _is_actual_job_role("Backend Engineer")
    assert not _is_actual_job_role("postgres")
    assert _is_actual_location("Bengaluru, India")
    assert not _is_actual_location("resume")


def test_profile_normalizers_dedupe_and_filter_evidence():
    assert _normalize_skills([["Python", "python", "FastAPI"]]) == ["Python", "FastAPI"]
    assert _normalize_certifications(["AWS Certified Developer", "AWS Certified Developer"]) == ["AWS Certified Developer"]
    assert _normalize_projects([{"name": "Eve", "description": "Built it"}, {"name": "Eve"}])
    assert _normalize_opportunity_type(None) is None
    assert _normalize_opportunity_type("job") == "jobs"
    assert _normalize_opportunity_type("internship") == "intern"


def test_resume_merge_preserves_identity_and_valid_existing_profile_values():
    dependencies = ProfileMergeDependencies(
        sanitize_profile_field_mapping=lambda value: dict(value),
        merge_skills=merge_skills,
        is_actual_job_role=_is_actual_job_role,
        is_actual_location=_is_actual_location,
        merge_work_experience=lambda existing, incoming: [*existing, *incoming],
        merge_education=lambda existing, incoming: [*existing, *incoming],
    )
    existing = {
        "name": "Candidate",
        "email": "candidate@example.com",
        "current_role": "Backend Engineer",
        "location": "Hyderabad",
        "skills": ["Python"],
        "work_experience": [],
        "education": [],
    }
    merged = merge_resume_into_existing_profile(
        existing,
        {
            "name": "Other Name",
            "current_role": "postgres",
            "location": "resume",
            "skills": ["FastAPI"],
        },
        dependencies,
    )
    assert merged["name"] == "Candidate"
    assert merged["email"] == "candidate@example.com"
    assert merged["current_role"] == "Backend Engineer"
    assert merged["location"] == "Hyderabad"
    assert merged["skills"] == ["Python", "FastAPI"]


def test_matching_projection_excludes_invalid_profile_scalars():
    result = normalize_candidate_for_matching(
        {
            "current_role": "postgres",
            "headline": "Backend Engineer",
            "location": "resume",
            "skills": ["Python"],
            "work_experience": [],
        }
    )
    assert result["current_role"] == "Backend Engineer"
    assert result.get("location") in (None, "")


def test_profile_strength_is_zero_for_empty_profile_and_increases_with_evidence():
    empty = calculate_profile_strength_v2({})
    populated = calculate_profile_strength_v2(
        {
            "name": "Candidate",
            "email": "candidate@example.com",
            "current_role": "Backend Engineer",
            "location": "Bengaluru",
            "skills": ["Python", "FastAPI"],
            "work_experience": [{"title": "Backend Engineer", "company": "Acme"}],
            "education": [{"degree": "B.Tech", "institution": "University"}],
            "raw_data": {"preferred_roles": ["Backend Engineer"]},
        }
    )
    assert empty["profile_strength"]["percent"] == 0
    assert populated["profile_strength"]["percent"] > empty["profile_strength"]["percent"]


def test_profile_readiness_owner_preserves_topic_priority():
    async def empty_ledger(_candidate_id):
        return []

    dependencies = profile_readiness_service.ProfileReadinessDependencies(
        clean_str=lambda value: str(value or "").strip(),
        parse_raw_data=lambda value: value if isinstance(value, dict) else {},
        normalize_profile_text=lambda value: str(value or "").strip(),
        get_canonical_preferences=lambda _candidate, _prefs: {},
        classify_preferences=lambda *_args: {},
        detect_employment_gap=lambda _profile: None,
        employment_gap_answered=lambda _profile: None,
        load_intake_ledger=empty_ledger,
        session_local=lambda: None,
        sql_text=lambda value: value,
        voice_turn_pairs=lambda _turns, _transcript: ([], None),
        logger=None,
        topic_questions={"name": "What name?", "skills": "What skills?"},
        topic_priority=("name", "skills"),
    )

    questions = asyncio.run(
        profile_readiness_service.build_authoritative_missing_questions(
            {"raw_data": {}, "parsed_resume_json": {}},
            None,
            dependencies,
        )
    )

    assert [item["topic_id"] for item in questions] == ["name", "skills"]
