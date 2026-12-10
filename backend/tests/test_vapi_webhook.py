"""Focused coverage for the production VAPI webhook endpoint."""

import os
import sys
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server
from app.voice import service as voice_service
from server import app



@pytest.fixture(autouse=True)
def configure_vapi_webhook(monkeypatch):
    monkeypatch.setenv("VAPI_WEBHOOK_SECRET", "test-secret")


client = TestClient(app, headers={"x-vapi-secret": "test-secret"})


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
        result = type(
            "Result",
            (),
            {
                "rowcount": rowcount,
                "fetchone": lambda _self: ("provider-event",) if rowcount else None,
            },
        )()
        self.execute = AsyncMock(
            return_value=result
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


def test_intermediate_vapi_event_does_not_complete_intake(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(voice_service, "SessionLocal", lambda: db)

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
    monkeypatch.setattr(voice_service, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        voice_service,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    intake = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(
        voice_service,
        "candidate_voice_intake",
        intake,
    )

    response = client.post("/api/webhooks/vapi", json=_terminal_payload())

    assert response.status_code == 200
    assert db.execute.await_count == 2
    params = db.execute.await_args_list[0].args[1]
    assert params["candidate_id"] == "9ef2e4f9-90a6-43f8-ba94-98af39c86fc4"
    assert intake.await_args.args[0].transcript == "complete transcript"
    assert intake.await_args.args[0].candidate_id == params["candidate_id"]
    sql = str(db.execute.await_args_list[1].args[0])
    assert "SET status = 'processed'" in sql
    assert db.commit.await_count == 2


def test_duplicate_final_vapi_event_does_not_schedule_matching(monkeypatch):
    db = _FakeDb(rowcount=0)
    monkeypatch.setattr(voice_service, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        voice_service,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    matching = AsyncMock()
    monkeypatch.setattr(voice_service, "_trigger_matching", matching)
    intake = AsyncMock(return_value={"status": "in_progress"})
    monkeypatch.setattr(
        voice_service,
        "candidate_voice_intake",
        intake,
    )

    response = client.post("/api/webhooks/vapi", json=_terminal_payload())

    assert response.status_code == 200
    intake.assert_not_awaited()
    matching.assert_not_awaited()


def test_incomplete_vapi_end_call_preserves_resumable_progress(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(voice_service, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        voice_service,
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
    monkeypatch.setattr(voice_service, "_trigger_matching", matching)
    intake = AsyncMock(return_value={"status": "in_progress"})
    monkeypatch.setattr(voice_service, "candidate_voice_intake", intake)

    response = client.post(
        "/api/webhooks/vapi", json=_terminal_payload("partial transcript")
    )

    assert response.status_code == 200
    assert intake.await_args.args[0].transcript == "partial transcript"
    assert intake.await_args.args[0].candidate_id == "9ef2e4f9-90a6-43f8-ba94-98af39c86fc4"
    matching.assert_not_awaited()


def test_manual_end_after_all_questions_does_not_complete(monkeypatch):
    db = _FakeDb()
    monkeypatch.setattr(voice_service, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        voice_service,
        "_get_candidate_row",
        AsyncMock(return_value={"raw_data": {"voice_intake": {"status": "completed"}}}),
    )
    intake = AsyncMock(return_value={"status": "in_progress"})
    monkeypatch.setattr(voice_service, "candidate_voice_intake", intake)
    payload = _terminal_payload()
    payload["call"]["endedReason"] = "customer-ended-call"

    response = client.post("/api/webhooks/vapi", json=payload)

    assert response.status_code == 200
    assert response.json()["status"] == "processed"
    assert intake.await_args.args[0].transcript == "complete transcript"


# ---------------------------------------------------------------------------
# HMAC credential (Vapi "HMAC authentication", sha256, hex)
# ---------------------------------------------------------------------------

import hashlib  # noqa: E402
import hmac  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

_unsigned_client = TestClient(app)


def _signed_post(payload, *, secret="test-secret", timestamp=None, prefix=""):
    body = json.dumps(payload).encode("utf-8")
    stamp = str(int(time.time() * 1000)) if timestamp is None else timestamp
    message = f"{stamp}.".encode() + body if stamp else body
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    headers = {"content-type": "application/json", "x-signature": prefix + signature}
    if stamp:
        headers["x-timestamp"] = stamp
    return _unsigned_client.post("/api/webhooks/vapi", content=body, headers=headers)


def test_vapi_webhook_accepts_valid_hmac_signature():
    response = _signed_post({"type": "status-update"})
    assert response.status_code == 200


def test_vapi_webhook_accepts_hmac_without_timestamp_and_with_prefix():
    response = _signed_post({"type": "status-update"}, timestamp="", prefix="sha256=")
    assert response.status_code == 200


def test_vapi_webhook_rejects_hmac_signed_with_wrong_secret():
    response = _signed_post({"type": "status-update"}, secret="other-secret")
    assert response.status_code == 401


def test_vapi_webhook_rejects_stale_hmac_timestamp():
    stale = str(int((time.time() - 3600) * 1000))
    response = _signed_post({"type": "status-update"}, timestamp=stale)
    assert response.status_code == 401


def test_vapi_webhook_rejects_tampered_body():
    body = json.dumps({"type": "status-update"}).encode()
    stamp = str(int(time.time() * 1000))
    signature = hmac.new(b"test-secret", f"{stamp}.".encode() + body, hashlib.sha256)
    response = _unsigned_client.post(
        "/api/webhooks/vapi",
        content=json.dumps({"type": "end-of-call-report"}).encode(),
        headers={
            "content-type": "application/json",
            "x-signature": signature.hexdigest(),
            "x-timestamp": stamp,
        },
    )
    assert response.status_code == 401


def test_vapi_webhook_rejects_request_without_credentials():
    response = _unsigned_client.post("/api/webhooks/vapi", json={"type": "x"})
    assert response.status_code == 401
