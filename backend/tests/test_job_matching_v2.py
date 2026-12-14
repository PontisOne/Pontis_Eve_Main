"""Matching v2: impossibility gates, quality floor, ranking and diversity."""

import pytest

import job_matching_v2 as v2


def _signals(**overrides):
    return {
        "_candidate": None,
        "remote_preference": "",
        "preferred_locations": [],
        "willing_to_relocate": None,
        "employment_types": [],
        "experience_reconciliation_status": "calculated",
        "has_explicit_target_roles": True,
        "target_roles": ["Python Developer"],
        "skills": ["Python", "Django", "PostgreSQL"],
        **overrides,
    }


def _job(**overrides):
    return {
        "title": "Python Developer",
        "description": "Build Django services.",
        "requirements": "",
        "skills": ["Python", "Django"],
        "experience_required": "",
        "experience_level": "",
        **overrides,
    }


def test_unknown_location_is_not_rejected_but_known_mismatch_is():
    signals = _signals(preferred_locations=["Pune"])
    assert "job_outside_explicit_locations" not in v2.impossibility_reasons(
        signals, _job(), 3.0
    )
    assert "job_outside_explicit_locations" in v2.impossibility_reasons(
        signals, _job(city="Chennai", country="India"), 3.0
    )


def test_technology_and_seniority_clashes():
    assert "technology_clash" in v2.impossibility_reasons(
        _signals(), _job(title="Java Developer"), 3.0
    )
    assert "seniority_clash" in v2.impossibility_reasons(
        _signals(), _job(title="Director of Engineering"), 2.0
    )
    assert (
        v2.impossibility_reasons(_signals(), _job(title="Senior Python Developer"), 2.5)
        == []
    )


def _score(similarity, role_fit, required=()):
    return v2.score_job(
        signals=_signals(),
        job=_job(),
        job_text="python django services",
        required_skills=list(required),
        semantic_score=similarity,
        role_semantic_score=None,
        responsibility_relevance=None,
        hybrid_components={"target_role_score": role_fit},
        candidate_years=3.0,
    )


def test_missing_one_must_have_lowers_rank_instead_of_rejecting(monkeypatch):
    monkeypatch.setenv("MATCHING_V2_MIN_SIMILARITY", "0.4")
    ok_full, _, full, _ = _score(0.6, 0.8, ["Python", "Django"])
    ok_partial, _, partial, components = _score(0.6, 0.8, ["Python", "Kafka"])
    assert ok_full and ok_partial
    assert partial < full
    assert components["missing_required_skills"] == ["Kafka"]


@pytest.mark.parametrize(
    ("similarity", "role_fit", "reason"),
    [(0.1, 0.0, "below_similarity_floor"), (0.9, 0.0, None)],
)
def test_quality_floor(monkeypatch, similarity, role_fit, reason):
    monkeypatch.setenv("MATCHING_V2_MIN_SIMILARITY", "0.4")
    ok, rejection, _, _ = _score(similarity, role_fit)
    assert rejection == reason
    assert ok is (reason is None)


def test_diversify_caps_one_company_in_top_window():
    scored = [(f"j{i}", 1.0 - i / 100, {}) for i in range(6)]
    details = {
        f"j{i}": {"company_name": "Acme" if i < 5 else "Other"} for i in range(6)
    }
    ordered = [job_id for job_id, _, _ in v2.diversify(scored, details)]
    assert ordered[:4] == ["j0", "j1", "j2", "j5"]


def test_mode_defaults_off(monkeypatch):
    monkeypatch.delenv("MATCHING_V2_MODE", raising=False)
    assert v2.mode() == "off"
    monkeypatch.setenv("MATCHING_V2_MODE", "shadow")
    assert v2.mode() == "shadow"
