from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from app.api.notification_routes import CandidateNotificationRequest
from app.services import notification_service


class Result:
    def __init__(self, *, row=None, mapping=None, rows=None):
        self._row = row
        self._mapping = mapping
        self._rows = rows or []

    def fetchone(self):
        return self._mapping if self._mapping is not None else self._row

    def mappings(self):
        return self

    def fetchall(self):
        return self._rows


class Session:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []
        self.commits = 0

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        return next(self.results, Result())

    async def commit(self):
        self.commits += 1


class SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_args):
        return False


def _candidate_notification_dependencies(session):
    return notification_service.CandidateNotificationDependencies(
        session_local=lambda: SessionContext(session),
        new_id=lambda: "notification-1",
        logger=notification_service.logging.getLogger("test"),
        http_exception=HTTPException,
    )


@pytest.mark.asyncio
async def test_candidate_notification_preserves_second_round_metadata():
    session = Session(
        [
            Result(row=None),
            Result(row=("candidate-1",)),
            Result(mapping={"agency_id": "agency-1"}),
            Result(row=("agency-1",)),
            Result(),
        ]
    )
    body = CandidateNotificationRequest(
        event_id="event-1",
        candidate_id="candidate-1",
        job_id="job-1",
        agency_id="agency-1",
        notification_type="second_round_invite",
        title="Second round",
        message="You are invited.",
        round_name="Technical",
        meeting_url="https://meet.example/1",
        instructions="Bring examples.",
    )

    result = await notification_service.create_candidate_notification(
        body, _candidate_notification_dependencies(session)
    )

    assert result == {"status": "created", "notification_id": "notification-1"}
    assert session.commits == 1
    metadata = json.loads(session.calls[-1][1]["meta"])
    assert metadata == {
        "round_name": "Technical",
        "meeting_url": "https://meet.example/1",
        "instructions": "Bring examples.",
    }


@pytest.mark.asyncio
async def test_candidate_notification_duplicate_is_idempotent():
    session = Session([Result(row=("notification-1",))])
    body = CandidateNotificationRequest(
        event_id="event-1",
        candidate_id="candidate-1",
        job_id="job-1",
        agency_id="agency-1",
        notification_type="interview_slot_booking",
        title="Interview",
        message="Choose a time.",
    )

    result = await notification_service.create_candidate_notification(
        body, _candidate_notification_dependencies(session)
    )

    assert result == {"status": "duplicate", "notification_id": "notification-1"}
    assert session.commits == 0
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_candidate_response_persists_before_delivery_data_is_needed():
    session = Session(
        [
            Result(row=None),
            Result(row=("candidate-1",)),
            Result(mapping={"agency_id": "agency-1"}),
            Result(row=("agency-1",)),
            Result(),
        ]
    )

    class Body:
        eve_event_id = "eve-1"
        adam_event_id = "adam-1"
        candidate_id = "candidate-1"
        job_id = "job-1"
        agency_id = "agency-1"
        response = "interested"

    dependencies = notification_service.CandidateResponseDependencies(
        session_local=lambda: SessionContext(session),
        http_exception=HTTPException,
    )

    assert await notification_service.persist_candidate_response(Body(), dependencies) == {
        "status": "accepted"
    }
    assert session.commits == 1
    assert "INSERT INTO eve_outbound_events" in session.calls[-1][0]
