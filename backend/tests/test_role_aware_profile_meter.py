import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.profile.role_evaluation import evidence_fingerprint, resolve_primary_role
from profile_strength_service import calculate_profile_strength_v2


def _candidate(role, skills):
    candidate = {
        "id": "candidate-role-aware",
        "name": "Candidate",
        "skills": skills,
        "work_experience": [
            {
                "title": "Backend Developer",
                "company": "Acme",
                "description": "Built APIs.",
            }
        ],
        "education": [],
        "summary": "Experienced engineer building reliable software systems.",
        "raw_data": {
            "preferred_roles": [role],
            "profile_writer": {"filters": {"target_titles": [role]}},
        },
    }
    candidate["raw_data"]["eve_ai"] = {
        "role_evaluation": {
            "role": role,
            "competencies": [
                {
                    "name": "Python",
                    "importance": "required",
                    "evidence_expected": "Applied use",
                },
                {
                    "name": "Machine Learning",
                    "importance": "required",
                    "evidence_expected": "A practical project",
                },
            ],
            "demonstrated": [skill for skill in skills if skill == "Python"],
            "missing": ["Machine Learning"],
            "partially_demonstrated": [],
            "underrepresented": [],
            "questions": ["Have you built a machine-learning project?"],
            "confidence": 0.9,
            "evidence_fingerprint": evidence_fingerprint(candidate, role),
        }
    }
    return candidate


def test_role_snapshot_changes_existing_meter_without_changing_weights():
    backend = _candidate("Python Backend Developer", ["Python"])
    data_science = _candidate("Data Scientist", ["Python"])
    backend_score = calculate_profile_strength_v2(backend)["percent"]
    data_score = calculate_profile_strength_v2(data_science)["percent"]

    assert data_score <= backend_score
    assert [
        data_science["raw_data"]["eve_ai"]["role_evaluation"]["competencies"][0][
            "importance"
        ],
    ] == ["required"]
    assert (
        sum(
            item["weight"]
            for item in calculate_profile_strength_v2(data_science)[
                "dimensions"
            ].values()
        )
        == 100
    )


def test_invalid_or_stale_role_snapshot_uses_generic_meter():
    candidate = _candidate("Data Scientist", ["Python"])
    candidate["raw_data"]["eve_ai"]["role_evaluation"]["role"] = (
        "Python Backend Developer"
    )
    result = calculate_profile_strength_v2(candidate)
    assert result["role_evaluation"] is None if "role_evaluation" in result else True
    assert result["percent"] >= 0


def test_explicit_primary_role_wins_and_preferred_roles_remain_supported():
    raw = {
        "primary_target_role": "AI Engineer",
        "preferred_roles": ["Python Backend Developer", "Data Engineer"],
        "profile_writer": {"filters": {"target_titles": ["Backend Developer"]}},
    }

    assert resolve_primary_role(raw) == "AI Engineer"
    assert raw["preferred_roles"] == ["Python Backend Developer", "Data Engineer"]


def test_legacy_candidates_fall_back_to_existing_role_locations():
    assert resolve_primary_role(
        {"profile_writer": {"filters": {"target_titles": ["Backend Developer"]}}}
    ) == "Backend Developer"
    assert resolve_primary_role(
        {"preferred_roles": ["Data Scientist", "ML Engineer"]}
    ) == "Data Scientist"


def test_role_fingerprint_changes_when_primary_role_or_evidence_changes():
    candidate = _candidate("Python Backend Developer", ["Python"])
    original = evidence_fingerprint(candidate, "Python Backend Developer")
    candidate["skills"].append("Machine Learning")
    changed_evidence = evidence_fingerprint(candidate, "Python Backend Developer")

    assert original != changed_evidence
    assert evidence_fingerprint(candidate, "AI Engineer") != changed_evidence
