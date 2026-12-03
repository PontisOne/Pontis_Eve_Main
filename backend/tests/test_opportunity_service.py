from datetime import UTC, datetime

import pytest

from app.services.opportunity_service import (
    OpportunityDependencies,
    list_opportunities,
    respond_to_opportunity,
)


class Result:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def mappings(self):
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Session:
    def __init__(self, opportunity=None):
        self.opportunity = opportunity
        self.committed = False
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "rir.id" in sql or "SELECT id, candidate_response" in sql:
            return Result([self.opportunity] if self.opportunity else [])
        return Result()

    async def commit(self):
        self.committed = True


def dependencies(session, scheduled=None):
    async def strength(*_args):
        return 100

    return OpportunityDependencies(
        session_local=lambda: session,
        effective_profile_strength=strength,
        country_eligible=lambda *_: True,
        schedule_delivery=(scheduled if scheduled is not None else lambda _event_id: None),
    )


@pytest.mark.asyncio
async def test_list_opportunities_preserves_response_shape_and_filters():
    row = {
        "id": "rir-1",
        "job_id": "job-1",
        "request_status": "interested",
        "recruiter_message": "Welcome",
        "candidate_response": None,
        "candidate_response_at": None,
        "created_at": datetime.now(UTC),
        "title": "Backend Engineer",
        "company_name": "Example",
        "location": "India",
        "description": "Build APIs",
        "requirements": "Python",
        "skills": ["Python"],
    }
    result = await list_opportunities("candidate-1", {}, dependencies(Session(row)))
    assert result[0]["job_id"] == "job-1"
    assert result[0]["job"]["title"] == "Backend Engineer"


@pytest.mark.asyncio
async def test_respond_to_opportunity_commits_before_delivery_schedule():
    row = {
        "id": "rir-1",
        "candidate_response": None,
        "adam_event_id": "adam-1",
        "job_id": "job-1",
        "agency_id": "agency-1",
    }
    session = Session(row)
    scheduled = []
    result = await respond_to_opportunity(
        "candidate-1", "rir-1", "interested", dependencies(session, scheduled.append)
    )
    assert result == {"status": "ok", "candidate_response": "interested"}
    assert session.committed
    assert any("eve_outbound_events" in sql for sql in session.statements)
    assert len(scheduled) == 1
