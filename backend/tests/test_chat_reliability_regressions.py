"""Focused chat reliability tests.

These tests exercise the service functions with stateful transaction fakes. They
verify application state transitions and rollback behavior, but they are not a
substitute for PostgreSQL row-lock/concurrency tests.
"""

from __future__ import annotations

import copy
import asyncio
import json
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.chat import service


class Result:
    def __init__(self, row=None, rows=None, rowcount=0):
        self.row = row
        self.rows = rows if rows is not None else ([] if row is None else [row])
        self.rowcount = rowcount

    def fetchone(self):
        return self.row

    def mappings(self):
        return self


class Transaction:
    def __init__(self, db):
        self.db = db
        self.snapshot = None

    async def __aenter__(self):
        self.snapshot = copy.deepcopy(self.db.state)
        return self.db

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type:
            self.db.state = self.snapshot
        return False


class ConfirmationSession:
    def __init__(self, row, *, fail_status_update=False):
        self.state = {
            "confirmation": copy.deepcopy(row),
            "profile": {"employment_types": []},
        }
        self.fail_status_update = fail_status_update

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def begin(self):
        return Transaction(self)

    async def execute(self, statement, params=None):
        sql = str(statement).lower()
        params = params or {}
        row = self.state["confirmation"]
        if sql.startswith("select field, proposed_value"):
            if (
                row
                and row["id"] == params["id"]
                and row["candidate_id"] == params["cid"]
                and row["session_id"] == params["sid"]
                and row["status"] == "pending"
            ):
                return Result({k: row[k] for k in ("field", "proposed_value", "operation", "expires_at")})
            return Result()
        if sql.startswith("select proposed_value"):
            if (
                row
                and row["id"] == params["id"]
                and row["candidate_id"] == params["cid"]
                and row["session_id"] == params["sid"]
                and row["status"] == "pending"
            ):
                return Result((row["proposed_value"],))
            return Result()
        if sql.startswith("update candidate_profile_confirmations"):
            if self.fail_status_update:
                raise RuntimeError("confirmation status write failed")
            if row and row["status"] == "pending":
                row["status"] = (
                    "confirmed" if "confirmed" in sql
                    else "expired" if "expired" in sql
                    else "rejected"
                )
                return Result(rowcount=1)
            return Result(rowcount=0)
        raise AssertionError(f"unexpected SQL: {statement}")


class LedgerSession:
    def __init__(self, state):
        self.state = state

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def begin(self):
        return Transaction(self)

    async def execute(self, statement, params=None):
        sql = str(statement).lower()
        params = params or {}
        key = (params.get("cid"), params.get("sid"), params.get("rid"))
        if sql.startswith("insert into candidate_chat_requests"):
            if key in self.state["requests"]:
                return Result()
            self.state["requests"][key] = {
                "status": "processing",
                "user_message_hash": params["hash"],
                "response_payload": None,
            }
            return Result({"status": "processing"})
        if sql.startswith("select status, processing_stage, user_message_hash"):
            row = self.state["requests"].get(key)
            if row and isinstance(row.get("response_payload"), str):
                row = {**row, "response_payload": json.loads(row["response_payload"])}
            if row and "processing_stage" not in row:
                row = {**row, "processing_stage": "claimed"}
            return Result(row)
        if sql.startswith("update candidate_chat_requests set status = 'processing'"):
            self.state["requests"][key]["status"] = "processing"
            return Result(rowcount=1)
        if sql.startswith("update candidate_chat_requests set status = 'completed'"):
            row = self.state["requests"][key]
            row.update({"status": "completed", "processing_stage": "completed", "response_payload": params["payload"]})
            return Result(rowcount=1)
        if sql.startswith("update candidate_chat_requests set status = 'failed'"):
            self.state["requests"][key]["status"] = "failed"
            return Result(rowcount=1)
        raise AssertionError(f"unexpected SQL: {statement}")


def confirmation_row(**overrides):
    row = {
        "id": "confirmation-1",
        "candidate_id": "candidate-1",
        "session_id": "session-1",
        "field": "employment_types",
        "proposed_value": ["Full-time"],
        "operation": "update",
        "status": "pending",
        "expires_at": datetime.now(UTC) + timedelta(minutes=10),
    }
    row.update(overrides)
    return row


@pytest.fixture
def atomic_confirmation(monkeypatch):
    session = ConfirmationSession(confirmation_row())
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    monkeypatch.setattr(service, "_authorize_candidate", lambda *_: None, raising=False)
    monkeypatch.setattr(service, "profile_cache", SimpleNamespace(invalidate=lambda *_: _noop()), raising=False)

    async def mutate(_candidate_id, updates, _db):
        session.state["profile"].update(updates)
        return {"updated": True, "deleted": {}}

    async def noop():
        return None

    monkeypatch.setattr(service, "_apply_profile_updates_in_transaction", mutate, raising=False)
    monkeypatch.setattr(service, "_profile_update_transaction", lambda db: db.begin(), raising=False)
    return session


async def _noop():
    return None


@pytest.mark.asyncio
async def test_confirmation_commits_profile_and_status_together(atomic_confirmation):
    result = await service.confirm_pending_confirmation(
        "candidate-1", "session-1", "confirmation-1"
    )
    assert result["status"] == "confirmed"
    assert atomic_confirmation.state["confirmation"]["status"] == "confirmed"
    assert atomic_confirmation.state["profile"]["employment_types"] == ["Full-time"]


@pytest.mark.asyncio
async def test_profile_failure_rolls_back_confirmation_status(monkeypatch, atomic_confirmation):
    async def fail(*_args):
        raise RuntimeError("profile write failed")

    monkeypatch.setattr(service, "_apply_profile_updates_in_transaction", fail)
    with pytest.raises(RuntimeError):
        await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    assert atomic_confirmation.state["confirmation"]["status"] == "pending"
    assert atomic_confirmation.state["profile"]["employment_types"] == []


@pytest.mark.asyncio
async def test_confirmation_failure_rolls_back_profile_mutation(monkeypatch, atomic_confirmation):
    atomic_confirmation.fail_status_update = True
    with pytest.raises(RuntimeError):
        await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    assert atomic_confirmation.state["confirmation"]["status"] == "pending"
    assert atomic_confirmation.state["profile"]["employment_types"] == []


@pytest.mark.asyncio
async def test_repeated_confirmation_is_idempotent(monkeypatch, atomic_confirmation):
    calls = 0
    original = service._apply_profile_updates_in_transaction

    async def count(*args):
        nonlocal calls
        calls += 1
        return await original(*args)

    monkeypatch.setattr(service, "_apply_profile_updates_in_transaction", count)
    first = await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    second = await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    assert first["status"] == "confirmed"
    assert second["status"] == "already_resolved"
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "candidate_id,session_id",
    [("candidate-2", "session-1"), ("candidate-1", "session-2")],
)
async def test_confirmation_is_bound_to_candidate_and_session(atomic_confirmation, candidate_id, session_id):
    result = await service.confirm_pending_confirmation(candidate_id, session_id, "confirmation-1")
    assert result["status"] == "already_resolved"
    assert atomic_confirmation.state["confirmation"]["status"] == "pending"
    assert atomic_confirmation.state["profile"]["employment_types"] == []


@pytest.mark.asyncio
async def test_expired_confirmation_cannot_mutate_profile(atomic_confirmation):
    atomic_confirmation.state["confirmation"]["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    result = await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    assert result["status"] == "expired"
    assert atomic_confirmation.state["confirmation"]["status"] == "expired"
    assert atomic_confirmation.state["profile"]["employment_types"] == []


@pytest.mark.asyncio
async def test_reject_then_confirm_is_not_allowed(atomic_confirmation):
    rejected = await service.reject_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    confirmed = await service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1")
    assert rejected["status"] == "rejected"
    assert confirmed["status"] == "already_resolved"
    assert atomic_confirmation.state["profile"]["employment_types"] == []


@pytest.mark.asyncio
async def test_incorrect_proposed_value_is_rejected(monkeypatch):
    session = ConfirmationSession(confirmation_row())
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    result = await service._resolve_pending_confirmation(
        "candidate-1", "session-1", "confirmation-1", "confirmed", ["Contract"]
    )
    assert result is False
    assert session.state["confirmation"]["status"] == "pending"


@pytest.mark.asyncio
async def test_concurrent_confirmation_attempts_have_one_winner(monkeypatch, atomic_confirmation):
    results = await asyncio.gather(
        service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1"),
        service.confirm_pending_confirmation("candidate-1", "session-1", "confirmation-1"),
    )
    assert sorted(result["status"] for result in results) == ["already_resolved", "confirmed"]
    assert atomic_confirmation.state["profile"]["employment_types"] == ["Full-time"]


@pytest.mark.asyncio
async def test_request_ledger_replays_completed_response(monkeypatch):
    state = {"requests": {}}
    session = LedgerSession(state)
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    request = service.ChatRequest(
        candidate_id="candidate-1", session_id="session-1",
        request_id="request-1", messages=[service.ChatMessageIn(role="user", content="hello")],
    )
    response = service.ChatResponse(reply="saved", session_id="session-1", request_id="request-1")
    assert await service._claim_chat_request(request) is None
    await service._complete_chat_request(request, response)
    replay = await service._claim_chat_request(request)
    assert replay.reply == "saved"


@pytest.mark.asyncio
async def test_request_ledger_rejects_same_id_with_different_content(monkeypatch):
    state = {"requests": {}}
    session = LedgerSession(state)
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    first = service.ChatRequest(candidate_id="candidate-1", session_id="session-1", request_id="request-1", messages=[service.ChatMessageIn(role="user", content="one")])
    second = first.model_copy(update={"messages": [service.ChatMessageIn(role="user", content="two")]})
    await service._claim_chat_request(first)
    with pytest.raises(Exception, match="reused"):
        await service._claim_chat_request(second)


@pytest.mark.asyncio
async def test_processing_request_is_not_retried_or_reinvoked(monkeypatch):
    state = {"requests": {}}
    session = LedgerSession(state)
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    request = service.ChatRequest(candidate_id="candidate-1", session_id="session-1", request_id="request-1", messages=[service.ChatMessageIn(role="user", content="hello")])
    await service._claim_chat_request(request)
    with pytest.raises(Exception, match="already being processed"):
        await service._claim_chat_request(request)


@pytest.mark.asyncio
async def test_failed_request_can_be_reclaimed_without_new_message_identity(monkeypatch):
    state = {"requests": {}}
    session = LedgerSession(state)
    monkeypatch.setattr(service, "SessionLocal", lambda: session, raising=False)
    request = service.ChatRequest(candidate_id="candidate-1", session_id="session-1", request_id="request-1", messages=[service.ChatMessageIn(role="user", content="hello")])
    await service._claim_chat_request(request)
    await service._fail_chat_request(request, "provider failed")
    assert await service._claim_chat_request(request) is None
    assert len(state["requests"]) == 1


def test_profile_operation_evidence_must_be_grounded_in_candidate_text():
    grounded = service.ProfileOperation(
        operation="add",
        field="employment_types",
        proposed_value=["Full-time"],
        evidence="full-time",
        confidence=0.95,
    )
    hallucinated = grounded.model_copy(update={"evidence": "the candidate is a lawyer"})
    assert service._operation_evidence_is_grounded(grounded, "I want full-time work")
    assert not service._operation_evidence_is_grounded(hallucinated, "I want full-time work")


def test_chat_authentication_resolves_bearer_identity_before_ledger_claim(monkeypatch):
    monkeypatch.setattr(service, "_authenticated_candidate_id", lambda token: "candidate-token")
    request = service.ChatRequest(
        candidate_id=None,
        session_id="session-1",
        request_id="request-1",
        messages=[service.ChatMessageIn(role="user", content="hello")],
    )
    normalized = service._authenticate_chat_request(request, "Bearer token")
    assert normalized.candidate_id == "candidate-token"

    mismatched = request.model_copy(update={"candidate_id": "candidate-other"})
    with pytest.raises(Exception, match="Forbidden"):
        service._authenticate_chat_request(mismatched, "Bearer token")


def test_chat_migrations_are_registered_in_deployment_order():
    config = json.loads((Path(__file__).parents[1] / "railway.json").read_text(encoding="utf-8"))
    commands = config["deploy"]["preDeployCommand"]
    assert commands.index('psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/20261207_chat_request_idempotency.sql') < commands.index('psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/20261208_chat_confirmation_constraints.sql')
