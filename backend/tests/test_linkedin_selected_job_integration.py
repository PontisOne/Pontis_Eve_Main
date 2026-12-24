"""Endpoint-level coverage for LinkedIn-selected jobs in New Jobs.

These tests reuse the repository's recommendation-route session double so the
actual ``get_candidate_jobs`` endpoint is executed, while keeping the suite
independent of a running PostgreSQL instance.
"""

import pytest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from fastapi.testclient import TestClient

import server
from app.jobs import router as jobs_router
from tests.test_recommendation_route_relevance import (
    _Result,
    _jobs,
    _patch_common,
)


def _selected_job(job_id="job-selected", *, opportunity_type="intern"):
    return {
        "recommendation_id": "rec-selected",
        "rec_id": "rec-selected",
        "job_id": job_id,
        "title": "Selected LinkedIn role",
        "company_name": "LinkedIn Company",
        "location": "Canada",
        "salary_range": "",
        "employment_type": "Contract",
        "remote_policy": "Remote",
        "experience_level": "Principal",
        "experience_required": "20+ years",
        "created_at": None,
        "skills_required": ["Unrelated Skill"],
        "description": "Role selected by the candidate.",
        "requirements": "",
        "skills": ["Unrelated Skill"],
        "company_logo_url": None,
        "job_url": "https://example.com/selected",
        "opportunity_type": opportunity_type,
    }


class _LinkedInSession:
    def __init__(self, base, selected):
        self.base = base
        self.selected = selected

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    @asynccontextmanager
    async def begin(self):
        yield self

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "FROM job_descriptions jd" in sql and "CAST(:job_id AS uuid)" in sql:
            return _Result(mapping_rows=[self.selected] if self.selected else [])
        return await self.base.execute(statement, params)

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_selected_job_is_first_without_recommendation_and_bypasses_matching(
    monkeypatch,
):
    jobs = _jobs()
    candidate = {
        "id": "candidate-1",
        "raw_data": {
            "linkedin_apply_context": {
                "source": "linkedin",
                "job_id": "job-selected",
            }
        },
    }
    _patch_common(monkeypatch, jobs, candidate=candidate)
    selected = _selected_job()

    def session_factory():
        from tests.test_recommendation_route_relevance import _RecommendationSession

        return _LinkedInSession(_RecommendationSession(jobs), selected)

    monkeypatch.setattr(server, "SessionLocal", session_factory)

    result = await server.get_candidate_jobs("candidate-1", authorization="test")

    assert result[0]["job_id"] == "job-selected"
    assert result[0]["title"] == "Selected LinkedIn role"
    assert result[0]["match_score"] is None
    assert result[0]["recommendation_rank"] is None
    assert [item["job_id"] for item in result[1:]] == [
        "job-relevant",
        "job-irrelevant",
        "job-missing-java",
    ]


@pytest.mark.asyncio
async def test_normal_candidate_does_not_receive_direct_selected_job(monkeypatch):
    _patch_common(monkeypatch, _jobs())
    result = await server.get_candidate_jobs("candidate-1", authorization="test")
    assert all(item["job_id"] != "job-selected" for item in result)


@pytest.mark.asyncio
async def test_selected_job_context_is_candidate_specific(monkeypatch):
    candidate = {
        "id": "candidate-a",
        "raw_data": {
            "linkedin_apply_context": {
                "source": "linkedin",
                "job_id": "job-a",
            }
        },
    }
    _patch_common(monkeypatch, _jobs(), candidate=candidate)
    async def candidate_row(candidate_id):
        return candidate if candidate_id == "candidate-a" else {"id": candidate_id, "raw_data": {}}

    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    result = await server.get_candidate_jobs("candidate-b", authorization="test")
    assert all(item["job_id"] != "job-a" for item in result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate_overrides",
    [
        {"experience_years": 0},
        {"current_role": "Unrelated role"},
        {"skills": ["Unrelated skill"]},
        {"country": "Canada"},
        {"opportunity_type": "intern"},
    ],
)
async def test_selected_job_bypasses_candidate_matching_preferences(
    monkeypatch, candidate_overrides
):
    selected = _selected_job(opportunity_type="jobs")
    candidate = {
        "id": "candidate-1",
        "raw_data": {"linkedin_apply_context": {"source": "linkedin", "job_id": "job-selected"}},
        **candidate_overrides,
    }
    jobs = _jobs()
    _patch_common(monkeypatch, jobs, candidate=candidate)

    def session_factory():
        from tests.test_recommendation_route_relevance import _RecommendationSession

        return _LinkedInSession(_RecommendationSession(jobs), selected)

    monkeypatch.setattr(server, "SessionLocal", session_factory)
    result = await server.get_candidate_jobs("candidate-1", authorization="test")
    assert result[0]["job_id"] == "job-selected"


@pytest.mark.asyncio
async def test_missing_or_inactive_selected_job_is_not_returned(monkeypatch):
    jobs = _jobs()
    candidate = {
        "id": "candidate-1",
        "raw_data": {"linkedin_apply_context": {"source": "linkedin", "job_id": "job-selected"}},
    }
    _patch_common(monkeypatch, jobs, candidate=candidate)

    def session_factory():
        from tests.test_recommendation_route_relevance import _RecommendationSession

        return _LinkedInSession(_RecommendationSession(jobs), None)

    monkeypatch.setattr(server, "SessionLocal", session_factory)
    result = await server.get_candidate_jobs("candidate-1", authorization="test")
    assert all(item["job_id"] != "job-selected" for item in result)


@pytest.mark.asyncio
async def test_selected_job_increments_combined_total_once(monkeypatch):
    selected = _selected_job()
    jobs = _jobs()
    candidate = {
        "id": "candidate-1",
        "raw_data": {"linkedin_apply_context": {"source": "linkedin", "job_id": "job-selected"}},
    }
    _patch_common(monkeypatch, jobs, candidate=candidate)

    def session_factory():
        from tests.test_recommendation_route_relevance import _RecommendationSession

        return _LinkedInSession(_RecommendationSession(jobs), selected)

    monkeypatch.setattr(server, "SessionLocal", session_factory)
    from starlette.responses import Response

    response = Response()
    result = await server.get_candidate_jobs("candidate-1", authorization="test", response=response)
    assert result[0]["job_id"] == "job-selected"
    # The header reports the combined eligible total, while the test double's
    # response rows include locked recommendation placeholders.
    assert response.headers["x-total-matching-jobs"] == "2"


class _ActionResult:
    def fetchone(self):
        return None


class _ActionSession:
    def __init__(self):
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, params=None):
        self.statements.append((str(statement), params or {}))
        return _ActionResult()

    async def commit(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["track", "dismiss"])
async def test_selected_job_action_fallback_is_candidate_bound(monkeypatch, action):
    session = _ActionSession()
    monkeypatch.setattr(jobs_router, "SessionLocal", lambda: session)
    monkeypatch.setattr(jobs_router, "_authorize_candidate", lambda *_args: None)
    async def candidate_row(candidate_id):
        return _candidate_with_context() if candidate_id == "candidate-1" else {"id": candidate_id, "raw_data": {}}

    monkeypatch.setattr(jobs_router, "_get_candidate_row", candidate_row)

    if action == "track":
        result = await jobs_router.track_job("candidate-1", "job-selected", "test")
    else:
        result = await jobs_router.dismiss_job("candidate-1", "job-selected", authorization="test")
    assert result["status"] in {"tracked", "dismissed"}
    assert any("UPDATE candidates" in statement for statement, _ in session.statements)

    with pytest.raises(Exception):
        if action == "track":
            await jobs_router.track_job("candidate-2", "job-selected", "test")
        else:
            await jobs_router.dismiss_job("candidate-2", "job-selected", authorization="test")


def _candidate_with_context():
    return {
        "id": "candidate-1",
        "raw_data": {
            "linkedin_apply_context": {
                "source": "linkedin",
                "job_id": "job-selected",
            }
        },
    }


class _AccessResult:
    def __init__(self, exists):
        self.exists = exists

    def first(self):
        return ("job-selected",) if self.exists else None


class _AccessSession:
    def __init__(self, exists=True):
        self.exists = exists

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, *_args, **_kwargs):
        return _AccessResult(self.exists)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context,job_exists,authorized",
    [
        ({"source": "linkedin", "job_id": "job-selected"}, True, True),
        ({}, True, False),
        ({"source": "linkedin", "job_id": "job-selected", "expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()}, True, False),
        ({"source": "google", "job_id": "job-selected"}, True, False),
        ({"source": "linkedin", "job_id": "job-selected"}, False, False),
    ],
)
async def test_linkedin_apply_access_validates_context_and_job(
    monkeypatch, context, job_exists, authorized
):
    monkeypatch.setattr(server, "_authorize_candidate", lambda *_args: None)
    async def candidate_row(_cid):
        return {"raw_data": {"linkedin_apply_context": context}}

    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(server, "SessionLocal", lambda: _AccessSession(job_exists))

    result = await server.get_linkedin_apply_access("candidate-1", authorization="test")
    assert result["authorized"] is authorized


def test_linkedin_apply_access_http_request(monkeypatch):
    """Exercise the mounted FastAPI route, not only its Python callable."""
    context = {"source": "linkedin", "job_id": "job-selected"}

    async def candidate_row(_cid):
        return {"raw_data": {"linkedin_apply_context": context}}

    monkeypatch.setattr(server, "_authorize_candidate", lambda *_args: None)
    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(server, "SessionLocal", lambda: _AccessSession(True))

    client = TestClient(server.app)
    response = client.get(
        "/api/candidate/candidate-1/linkedin-apply-access",
        headers={"Authorization": "Bearer test"},
    )
    assert response.status_code == 200
    assert response.json() == {"authorized": True, "job_id": "job-selected"}


@pytest.mark.parametrize("path,expected", [
    ("track", {"status": "tracked"}),
    ("dismiss", {"status": "dismissed"}),
])
def test_selected_job_actions_http_without_recommendation(monkeypatch, path, expected):
    session = _ActionSession()
    monkeypatch.setattr(jobs_router, "SessionLocal", lambda: session)
    monkeypatch.setattr(jobs_router, "_authorize_candidate", lambda *_args: None)

    async def candidate_row(candidate_id):
        return _candidate_with_context() if candidate_id == "candidate-1" else {"id": candidate_id, "raw_data": {}}

    monkeypatch.setattr(jobs_router, "_get_candidate_row", candidate_row)
    client = TestClient(server.app)
    url = f"/api/candidate/candidate-1/jobs/job-selected/{path}"
    response = client.post(url, headers={"Authorization": "Bearer test"})
    assert response.status_code == 200
    assert response.json() == expected

    other = client.post(
        f"/api/candidate/candidate-2/jobs/job-selected/{path}",
        headers={"Authorization": "Bearer test"},
    )
    assert other.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["linkedin", "recruiter_link"])
async def test_opportunities_lists_recruiter_requests_not_selected_job(
    monkeypatch, source
):
    """A selected job is not recruiter interest, so only real requests appear."""
    candidate = {
        "id": "candidate-1",
        "raw_data": {
            "linkedin_apply_context": {"source": source, "job_id": "job-selected"}
        },
    }
    request = {
        **_selected_job("job-requested"),
        "id": "request-1",
        "request_status": "interested",
        "recruiter_message": "Let's talk",
        "candidate_response": None,
        "candidate_response_at": None,
    }

    class _Requests:
        async def execute(self, _statement, _params=None):
            return _Result(rows=[request])

    async def candidate_row(_candidate_id):
        return candidate

    monkeypatch.setattr(jobs_router, "_authorize_candidate", lambda *_args: None)
    monkeypatch.setattr(jobs_router, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(jobs_router, "_roles_are_open", lambda _candidate: True)
    monkeypatch.setattr(
        jobs_router,
        "SessionLocal",
        lambda: _LinkedInSession(_Requests(), _selected_job()),
    )

    result = await jobs_router.get_opportunities("candidate-1", authorization="test")

    assert [item["id"] for item in result] == ["request-1"]
    assert result[0]["candidate_response"] is None
