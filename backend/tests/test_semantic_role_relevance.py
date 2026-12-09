from candidate_job_matching_service import (
    _build_candidate_signals,
    _count_skill_matches,
    _job_passes_skills_or_role,
    _preference_eligibility,
    _preference_signal_guard,
    _retrieval_score_is_compatible,
    _target_role_score,
)
from qdrant_service import RetrievalDiagnostics, SearchResults


def test_semantic_role_context_recovers_different_but_related_titles():
    roles = ["Python Backend Developer"]
    assert (
        _target_role_score(
            roles,
            "API Engineer",
            "Build Python REST APIs with FastAPI and PostgreSQL.",
            semantic_role_score=0.78,
        )
        == 0.78
    )


def test_semantic_role_context_does_not_override_conflicting_technology():
    roles = ["Python Backend Developer"]
    assert (
        _target_role_score(
            roles,
            "Java Backend Developer",
            "Build Spring Boot services with Java.",
            semantic_role_score=0.95,
        )
        == 0.4
    )


def test_technology_only_preference_is_not_a_target_role():
    signals = _build_candidate_signals(
        {"skills": ["Python"], "raw_data": {"preferred_roles": ["Python"]}}
    )
    assert signals["target_roles"] == []


def test_technology_plus_role_remains_a_target_role():
    signals = _build_candidate_signals(
        {
            "skills": ["Python"],
            "raw_data": {"preferred_roles": ["Python Backend Developer"]},
        }
    )
    assert signals["target_roles"] == ["Python Backend Developer"]


def test_high_semantic_similarity_does_not_qualify_unrelated_role():
    assert (
        _target_role_score(
            ["Python Backend Developer"],
            "Marketing Manager",
            "Lead campaigns and manage brand communications.",
            semantic_role_score=0.98,
        )
        == 0.0
    )


def test_generic_skills_do_not_satisfy_two_skill_fallback():
    assert (
        _count_skill_matches(
            ["Communication", "Teamwork"],
            "Communication and teamwork are important for this marketing role.",
        )
        == 0
    )


def test_technical_skills_still_satisfy_two_skill_fallback():
    assert (
        _count_skill_matches(
            ["Python", "PostgreSQL"],
            "Build Python services backed by PostgreSQL database",
        )
        == 2
    )


def test_combined_stored_job_skills_are_used_for_relevance():
    from candidate_job_matching_service import _combined_job_skills

    assert _combined_job_skills(
        {"skills": ["Python"], "skills_required": ["PostgreSQL"]}
    ) == ["Python", "PostgreSQL"]


def test_mandatory_skills_still_gate_semantic_role_relevance():
    signals = {"target_roles": ["Python Backend Developer"], "skills": ["Python"]}
    assert not _job_passes_skills_or_role(
        signals,
        "API Engineer",
        "Build APIs with Java and Spring Boot.",
        required_skills=["Java"],
        semantic_role_score=0.95,
    )


def test_mixed_retrieval_metadata_is_checked_per_job():
    results = SearchResults(
        [("compatible", 0.9), ("old", 0.8), ("unknown", 0.7)],
        RetrievalDiagnostics(3, 3, 0, 3, 0),
        {
            "compatible": {
                "embedding_model": "all-MiniLM-L6-v2",
                "embedding_version": "v2_structured",
            },
            "old": {
                "embedding_model": "all-MiniLM-L6-v2",
                "embedding_version": "v1_legacy",
            },
            "unknown": {"embedding_model": None, "embedding_version": None},
        },
    )
    assert _retrieval_score_is_compatible(results, "compatible")
    assert not _retrieval_score_is_compatible(results, "old")
    assert not _retrieval_score_is_compatible(results, "unknown")


def test_authoritative_preferences_fail_closed_when_signals_are_missing():
    candidate = {
        "_prefs_row": {
            "preferred_roles": ["Java Backend Developer"],
            "preferred_locations": ["Hyderabad", "Bangalore"],
            "employment_types": ["Full-time"],
            "remote_preference": "On-site",
            "willing_to_relocate": False,
        }
    }
    failures = _preference_signal_guard(candidate, {
        "target_roles": [],
        "preferred_locations": [],
        "employment_types": [],
        "remote_preference": "",
        "willing_to_relocate": None,
    })
    assert set(failures) == {
        "preferred_locations",
        "employment_types",
        "remote_preference",
        "willing_to_relocate",
    }


def test_missing_role_signal_is_backfilled_from_target_roles():
    candidate = {
        "id": "candidate-role-backfill",
        "target_roles": ["Python Backend Developer"],
        "_prefs_row": {"preferred_roles": ["Python Backend Developer"]},
    }
    signals = {"target_roles": []}
    assert _preference_signal_guard(candidate, signals) == []
    assert signals["target_roles"] == ["Python Backend Developer"]


def test_candidate_preferences_override_conflicting_raw_data():
    signals = _build_candidate_signals(
        {
            "_prefs_row": {
                "preferred_roles": ["Java Backend Developer"],
                "preferred_locations": ["Hyderabad"],
                "employment_types": ["Full-time"],
                "remote_preference": "On-site",
                "willing_to_relocate": False,
            },
            "raw_data": {
                "preferred_roles": ["Data Scientist"],
                "preferred_locations": ["Tokyo"],
                "employment_types": ["Contract"],
                "remote_preference": "Remote",
                "willing_to_relocate": True,
            },
        }
    )
    assert signals["target_roles"] == ["Java Backend Developer"]
    assert signals["preferred_locations"] == ["Hyderabad"]
    assert signals["employment_types"] == ["Full-time"]
    assert signals["remote_preference"] == "On-site"
    assert signals["willing_to_relocate"] is False


def test_explicit_location_restriction_and_relocation_fallback():
    signals = {
        "preferred_locations": ["Hyderabad", "Bangalore"],
        "willing_to_relocate": False,
        "employment_types": ["Full-time"],
        "remote_preference": "On-site",
        "target_roles": ["Java Backend Developer"],
        "skills": ["Java", "Spring Boot"],
        "_candidate": {"raw_data": {"country": "India"}},
    }
    sf = {"city": "San Francisco", "country": "India", "employment_type": "Full-time", "remote_policy": "On-site", "title": "Java Backend Developer", "description": "Java Spring Boot"}
    assert not _preference_eligibility(signals, sf, 5)[0]
    signals["willing_to_relocate"] = True
    assert _preference_eligibility(signals, sf, 5)[0]
