from __future__ import annotations

from collections import Counter

import pytest
from pydantic import BaseModel
from starlette.responses import JSONResponse

from app.api.notification_routes import (
    CandidateNotificationRequest,
    NotificationRouteDependencies,
    create_notification_router,
)


class CandidateResponse(BaseModel):
    eve_event_id: str


def _dependencies(**overrides):
    values = {
        "session_local": lambda: None,
        "authorize_candidate": lambda *_args: None,
        "get_candidate_row": lambda *_args: None,
        "verify_eve_token": lambda _token: None,
        "create_recruiter_interest": lambda _body: None,
        "create_candidate_notification": lambda _body: {"status": "created"},
        "candidate_response_model": CandidateResponse,
        "persist_candidate_response": lambda _body: {"status": "accepted"},
        "attempt_delivery": lambda _event_id: None,
    }
    values.update(overrides)
    return NotificationRouteDependencies(**values)


def test_notification_router_registers_all_five_routes_once():
    router = create_notification_router(_dependencies())
    routes = [(route.path, tuple(sorted(route.methods or ()))) for route in router.routes]

    assert routes == [
        ("/internal/candidate-notification", ("POST",)),
        ("/internal/recruiter-interest", ("POST",)),
        ("/internal/candidate-response", ("POST",)),
        ("/candidate/{candidate_id}/notifications", ("GET",)),
        ("/candidate/{candidate_id}/notifications/{notif_id}/read", ("POST",)),
    ]


def test_production_notification_routes_are_registered_once():
    import server

    routes = Counter(
        (method, route.path)
        for route in server.app.routes
        for method in (route.methods or ())
        if "notification" in route.path
        or "recruiter-interest" in route.path
        or "candidate-response" in route.path
    )

    assert routes == Counter(
        {
            ("POST", "/api/internal/candidate-notification"): 1,
            ("POST", "/api/internal/recruiter-interest"): 1,
            ("POST", "/api/internal/candidate-response"): 1,
            ("GET", "/api/candidate/{candidate_id}/notifications"): 1,
            (
                "POST",
                "/api/candidate/{candidate_id}/notifications/{notif_id}/read",
            ): 1,
        }
    )


@pytest.mark.asyncio
async def test_duplicate_candidate_notification_returns_conflict():
    async def create_duplicate(_body):
        return {
            "status": "duplicate",
            "notification_id": "notification-1",
        }

    router = create_notification_router(
        _dependencies(
            create_candidate_notification=create_duplicate
        )
    )
    endpoint = router.routes[0].endpoint
    body = CandidateNotificationRequest(
        event_id="event-1",
        candidate_id="candidate-1",
        job_id="job-1",
        agency_id="agency-1",
        notification_type="interview_slot_booking",
        title="Book an interview",
        message="Choose a time.",
    )

    response = await endpoint(body, "Bearer token")

    assert isinstance(response, JSONResponse)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_candidate_response_persists_before_delivery():
    calls = []

    async def persist(body):
        calls.append(("persist", body.eve_event_id))
        return {"status": "accepted"}

    async def deliver(event_id):
        calls.append(("deliver", event_id))

    router = create_notification_router(
        _dependencies(
            persist_candidate_response=persist,
            attempt_delivery=deliver,
        )
    )
    endpoint = router.routes[2].endpoint
    response = await endpoint(
        CandidateResponse(eve_event_id="event-1"),
        "Bearer token",
    )

    assert response == {"status": "accepted"}
    assert calls == [("persist", "event-1"), ("deliver", "event-1")]
