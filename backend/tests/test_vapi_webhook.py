"""Focused coverage for the production VAPI webhook endpoint."""

import os
import sys
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server
from server import app

client = TestClient(app, headers={"x-vapi-secret": os.environ["VAPI_WEBHOOK_SECRET"]})


def test_vapi_webhook_accepts_valid_event():
    response = client.post(
        "/api/webhooks/vapi",
        json={
            "type": "end-of-call-report",
            "call": {"id": "call-from-vapi"},
            "artifact": {"transcript": "hello"},
        },
    )

    assert 200 <= response.status_code < 300
    assert response.json() == {"status": "ok"}


def test_vapi_webhook_acknowledges_unknown_event_without_500():
    response = client.post(
        "/api/webhooks/vapi",
        json={"type": "some-future-vapi-event", "data": {"anything": True}},
    )

    assert 200 <= response.status_code < 300


def test_vapi_webhook_acknowledges_non_object_json_without_500():
    response = client.post("/api/webhooks/vapi", json=["unrelated", "payload"])

    assert 200 <= response.status_code < 300


class _FakeDb:
    def __init__(self, rowcount=1):
        self.execute = AsyncMock(
            return_value=type("Result", (), {"rowcount": rowcount})()
        )
        self.commit = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def _terminal_payload(transcript="complete transcript"):
    return {
        "type": "end-of-call-report",
        "call": {
            "id": "call-from-vapi",
            "metadata": {"candidateId": "9ef2e4f9-90a6-43f8-ba94-98af39c86fc4"},
            "endedReason": "silence-timed-out",
        },
        "artifact": {"transcript": transcript},
    }


def _intake_update_call(db):
    for call in db.execute.await_args_list:
        sql = str(call.args[0])
        params = call.args[1] if len(call.args) > 1 else {}
        if "candidate_voice_intakes" in sql and "status = :status" in sql:
            return sql, params
    raise AssertionError("voice-intake status update was not persisted")


def _call_with_params(db, **expected):
    for call in db.execute.await_args_list:
        params = call.args[1] if len(call.args) > 1 else {}
        if all(params.get(key) == value for key, value in expected.items()):
            return params
    raise AssertionError(f"database call with parameters {expected!r} was not found")


def test_intermediate_vapi_event_does_not_complete_intake(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(server, "SessionLocal", lambda: db)

    response = client.post(
        "/api/webhooks/vapi",
        json={
            "type": "conversation-update",
            "call": {"metadata": {"candidateId": "bad"}},
        },
    )

    assert response.status_code == 200
    db.execute.assert_not_awaited()


def test_final_vapi_event_completes_correct_intake_and_preserves_transcript(
    monkeypatch,
):
    db = _FakeDb()
    monkeypatch.setattr(server, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    monkeypatch.setattr(
        server,
        "_build_voice_intake_resume_from_notes",
        lambda *_args, **_kwargs: {
            "status": "completed",
            "completed_turns": [{"question": "What role?", "answer": "Backend"}],
        },
    )
    matching = AsyncMock()
    monkeypatch.setattr(server, "_trigger_matching", matching)

    response = client.post("/api/webhooks/vapi", json=_terminal_payload())

    assert response.status_code == 200
    sql, params = _intake_update_call(db)
    assert _call_with_params(
        db, candidate_id="9ef2e4f9-90a6-43f8-ba94-98af39c86fc4"
    )
    assert _call_with_params(db, transcript="complete transcript")
    assert "status = 'completed'" in sql
    assert "completed_at = CASE WHEN :status = 'completed' THEN now()" in sql
    assert params["status"] == "completed"
    db.commit.assert_awaited()
    matching.assert_awaited_once_with("9ef2e4f9-90a6-43f8-ba94-98af39c86fc4")


def test_duplicate_final_vapi_event_does_not_schedule_matching(monkeypatch):
    db = _FakeDb(rowcount=0)
    monkeypatch.setattr(server, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    matching = AsyncMock()
    monkeypatch.setattr(server, "_trigger_matching", matching)

    response = client.post("/api/webhooks/vapi", json=_terminal_payload())

    assert response.status_code == 200
    matching.assert_not_awaited()


def test_incomplete_vapi_end_call_preserves_resumable_progress(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(server, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        AsyncMock(
            return_value={
                "raw_data": {
                    "voice_intake": {
                        "status": "in_progress",
                        "current_question": "What are your key skills?",
                    }
                }
            }
        ),
    )
    matching = AsyncMock()
    monkeypatch.setattr(server, "_trigger_matching", matching)

    response = client.post(
        "/api/webhooks/vapi", json=_terminal_payload("partial transcript")
    )

    assert response.status_code == 200
    _, params = _intake_update_call(db)
    assert params["status"] == "in_progress"
    assert _call_with_params(db, transcript="partial transcript")
    matching.assert_not_awaited()


def test_manual_end_after_all_questions_does_not_complete(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(server, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        server,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    payload = _terminal_payload()
    payload["call"]["endedReason"] = "customer-ended-call"

    response = client.post("/api/webhooks/vapi", json=payload)

    assert response.status_code == 200
    _, params = _intake_update_call(db)
    assert params["status"] == "in_progress"
