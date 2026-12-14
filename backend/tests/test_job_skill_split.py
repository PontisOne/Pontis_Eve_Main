"""skills_required holds only must-have hard skills (matching gate)."""

import asyncio
import json
import sys
import types

from app.job_ingestion.job_skill_extraction import (
    SKILL_SPLIT_BACKFILL_FLAG,
    SKILL_SPLIT_VERSION,
    extract_missing_job_skills,
)


def _mock_llm(monkeypatch, payload):
    class Completions:
        async def create(self, **_kwargs):
            message = types.SimpleNamespace(content=json.dumps(payload))
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=message)]
            )

    client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=Completions())
    )
    monkeypatch.setitem(
        sys.modules, "sarvam_client", types.SimpleNamespace(SarvamClient=lambda: client)
    )


def _job(**overrides):
    return {
        "ats_job_id": "j-1",
        "title": "Backend Engineer",
        "description": "Build APIs in Python",
        "requirements": "",
        "skills": [],
        "skills_required": [],
        "structured_data": {},
        **overrides,
    }


def test_split_keeps_nice_to_have_and_soft_skills_out_of_required(monkeypatch):
    _mock_llm(
        monkeypatch,
        {
            "must_have_skills": ["Python", "PostgreSQL", "Communication"],
            "nice_to_have_skills": ["Kubernetes", "Teamwork"],
        },
    )
    result = asyncio.run(extract_missing_job_skills(_job()))

    assert result["skills_required"] == ["Python", "PostgreSQL"]
    assert {"Kubernetes", "Python", "PostgreSQL"} <= set(result["skills"])
    assert result["structured_data"]["skill_split_version"] == SKILL_SPLIT_VERSION


def test_backfill_drops_padded_pre_split_required_list(monkeypatch):
    _mock_llm(
        monkeypatch,
        {"must_have_skills": ["Python"], "nice_to_have_skills": ["Docker", "Jira"]},
    )
    padded = ["Python", "Docker", "Jira", "Agile", "Leadership"]
    job = _job(
        skills=padded,
        skills_required=padded,
        structured_data={"metadata_extraction_status": "pending_retry"},
    )
    job[SKILL_SPLIT_BACKFILL_FLAG] = True

    result = asyncio.run(extract_missing_job_skills(job))

    assert result["skills_required"] == ["Python"]
    # Nothing is lost for ranking/search.
    assert set(padded) - {"Leadership"} <= set(result["skills"])


def test_fresh_provider_required_list_is_kept(monkeypatch):
    _mock_llm(monkeypatch, {"must_have_skills": ["Docker"], "nice_to_have_skills": []})
    job = _job(skills=["Python"], skills_required=["Python"])

    result = asyncio.run(extract_missing_job_skills(job))

    assert result["skills_required"] == ["Python", "Docker"]
