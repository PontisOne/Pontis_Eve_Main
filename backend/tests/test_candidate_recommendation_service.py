from datetime import UTC, datetime

import pytest

from app.services.candidate_recommendation_service import (
    CandidateRecommendationDependencies,
    retrieve_candidate_jobs,
)


class _Result:
    def __init__(self, *, scalar_value=0, rows=()):
        self.scalar_value = scalar_value
        self.rows = list(rows)

    def scalar(self):
        return self.scalar_value

    def mappings(self):
        return self

    def fetchall(self):
        return self.rows


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, _params=None):
        sql = str(statement)
        if "cjr.id AS rec_id" in sql:
            return _Result(
                rows=[
                    {
                        "rec_id": "rec-1",
                        "job_id": "job-1",
                        "match_score": 0.9,
                        "recommendation_rank": 1,
                        "match_reason": None,
                        "tracked_at": None,
                        "applied_at": None,
                        "hidden_at": None,
                        "viewed_at": None,
                        "application_status": None,
                        "application_agency_id": None,
                        "application_job_role": None,
                        "title": "Engineer",
                        "company_name": "Example",
                        "location": "Remote",
                        "salary_range": None,
                        "employment_type": None,
                        "remote_policy": None,
                        "experience_level": None,
                        "experience_required": None,
                        "created_at": datetime.now(UTC),
                        "skills_required": ["Python"],
                        "description": "Build APIs",
                        "requirements": None,
                        "skills": ["Python"],
                        "company_logo_url": None,
                        "job_url": "https://example.test/job-1",
                        "opportunity_type": "intern",
                    }
                ]
            )
        return _Result(scalar_value=1)


def _dependencies(calls):
    async def eligible_ids(_candidate_id, _candidate, opportunity_type):
        calls.append(("eligible", opportunity_type))
        return ["rec-1"]

    async def claim_access(
        _candidate_id,
        _candidate,
        _request_more,
        _access_date,
        eligible_ids,
        opportunity_type,
    ):
        calls.append(("claim", eligible_ids, opportunity_type))
        return False

    async def recommendations_stale(*_args):
        return False

    return CandidateRecommendationDependencies(
        session_local=lambda: _Session(),
        candidate_visible_where=lambda _alias: "TRUE",
        stored_experience_eligibility=lambda *_args: {"eligible": True},
        eligible_ids=eligible_ids,
        visible_where=lambda _alias: "TRUE",
        has_active_subscription=lambda _candidate: True,
        claim_access=claim_access,
        normalize_opportunity_type=lambda value: value,
        recommendations_stale=recommendations_stale,
    )


@pytest.mark.asyncio
async def test_non_default_opportunity_type_reaches_daily_access_claim():
    calls = []
    result = await retrieve_candidate_jobs(
        "candidate-1",
        {"opportunity_type": "intern"},
        "intern",
        False,
        datetime.now(UTC).date(),
        None,
        _dependencies(calls),
    )

    assert result[0]["opportunity_type"] == "intern"
    assert ("eligible", "intern") in calls
    assert ("claim", ["rec-1"], "intern") in calls


@pytest.mark.asyncio
async def test_eligible_ids_are_forwarded_to_daily_access_claim():
    calls = []
    await retrieve_candidate_jobs(
        "candidate-1",
        {"opportunity_type": "jobs"},
        "jobs",
        False,
        datetime.now(UTC).date(),
        None,
        _dependencies(calls),
    )

    assert calls[-1] == ("claim", ["rec-1"], "jobs")


@pytest.mark.asyncio
async def test_default_jobs_category_remains_unchanged():
    calls = []
    await retrieve_candidate_jobs(
        "candidate-1",
        {},
        "jobs",
        False,
        datetime.now(UTC).date(),
        None,
        _dependencies(calls),
    )

    assert ("claim", ["rec-1"], "jobs") in calls
