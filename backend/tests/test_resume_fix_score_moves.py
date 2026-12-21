"""Fix My Resume: a job-related addition always raises this job's score."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import candidate_job_matching_service as matcher

JOB = {
    "match_score": 0.80,
    "match_reason": {},
    "title": "Backend Engineer",
    "description": "Python backend. Deploy services on Kubernetes.",
    "requirements": "Required skills: Python, Kubernetes, Docker",
    "skills": ["Python", "Kubernetes", "Docker"],
    "skills_required": ["Python", "Kubernetes", "Docker"],
    "experience_required": "2-5 years",
    "location": "Bengaluru",
    "employment_type": "Full-time",
    "remote": False,
    "remote_policy": "Hybrid",
    "industry": "Software",
    "salary_range": "",
    "city": "Bengaluru",
    "state": "",
    "country": "India",
    "structured_data": {},
}
CANDIDATE = {
    "skills": ["Python", "FastAPI"],
    "experience_years": 3,
    "current_role": "Backend Engineer",
    "raw_data": {"preferred_roles": ["Backend Engineer"]},
}
BEFORE = {
    "skills": ["Python", "FastAPI"],
    "work_experience": [
        {"company": "Acme", "title": "Backend Engineer", "description": "• Built APIs."}
    ],
}


def _run(monkeypatch, after, *, allow_decrease=False, before=None):
    written: dict[str, Any] = {}

    class Result:
        def mappings(self):
            return self

        def fetchone(self):
            return JOB

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            if "UPDATE candidate_job_recommendations" in str(statement):
                written.update(params)
            return Result()

        async def commit(self):
            pass

    # Recalculation runs lower than the stored 0.80 (a different semantic
    # source): the old max() rule then hid every gain.
    monkeypatch.setattr(matcher, "_semantic_similarity_score", lambda *_: 0.2)
    monkeypatch.setattr(matcher, "_semantic_role_score", lambda *_: 0.5)
    monkeypatch.setattr(matcher, "_get_candidate_intelligence", lambda _c: {})
    monkeypatch.setattr(matcher, "_job_passes_skills_or_role", lambda *_: True)
    outcome = asyncio.run(
        matcher.refresh_candidate_job_match(
            "c1",
            "r1",
            dict(CANDIDATE),
            cast(async_sessionmaker[Any], lambda: Session()),
            recommendation_resume=after,
            hide_when_ineligible=False,
            baseline_resume=before or BEFORE,
            allow_decrease=allow_decrease,
        )
    )
    assert outcome == {"status": "scored", "reason": None}
    return written["score"]


def test_adding_a_job_skill_raises_the_stored_score(monkeypatch):
    after = {**BEFORE, "skills": ["Python", "FastAPI", "Kubernetes"]}
    assert _run(monkeypatch, after) > 0.80


def test_a_job_skill_written_in_an_experience_line_counts(monkeypatch):
    after = {
        **BEFORE,
        "work_experience": [
            {
                **BEFORE["work_experience"][0],
                "description": "• Built APIs.\n• Deployed services on Docker.",
            }
        ],
    }
    assert _run(monkeypatch, after) > 0.80


def test_an_unrelated_edit_leaves_the_score_alone(monkeypatch):
    after = {**BEFORE, "skills": ["Python", "FastAPI", "Figma"]}
    assert _run(monkeypatch, after) == pytest.approx(0.80, abs=0.011)


def test_undo_takes_the_gain_back(monkeypatch):
    before_with_skill = {**BEFORE, "skills": ["Python", "FastAPI", "Kubernetes"]}
    undone = _run(monkeypatch, BEFORE, allow_decrease=True, before=before_with_skill)
    assert undone < 0.80
    # Without an undo or removal the score never drops.
    assert _run(monkeypatch, BEFORE, before=before_with_skill) == pytest.approx(0.80)


def test_written_skills_only_count_job_skills():
    resume = {
        "skills": ["Python"],
        "work_experience": [{"description": "Ran Kubernetes and Figma daily."}],
    }
    assert matcher._with_written_job_skills(resume, ["Kubernetes", "Docker"])[
        "skills"
    ] == ["Python", "Kubernetes"]


def test_removing_a_job_skill_the_profile_also_has_lowers_the_score(monkeypatch):
    # Python is in the canonical profile too; removing it from this job's
    # resume used to be undone by merging the profile's skills back in.
    removed = {**BEFORE, "skills": ["FastAPI"]}
    assert _run(monkeypatch, removed, allow_decrease=True) < 0.80


def test_this_jobs_resume_skills_replace_the_profile_skills():
    view = matcher._candidate_with_recommendation_resume(
        {"skills": ["Python", "Docker"], "raw_data": {"skills": ["Docker"]}},
        {"skills": ["Python"]},
    )
    assert view["skills"] == ["Python"]
    assert view["parsed_resume_json"]["skills"] == ["Python"]
    assert view["raw_data"]["skills"] == ["Python"]
