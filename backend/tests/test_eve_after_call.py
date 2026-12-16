"""A voice call made after the chat started gets Eve's call-based message."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.chat import eve_v3

CALL = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class _Rows:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar
        self.rowcount = 1

    def mappings(self):
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._scalar


def _db(*, call_at=None, sessions=None, marked=False, appended=None):
    """A fake session answering the queries the after-call path makes."""

    class Db:
        async def execute(self, statement, params=None):
            sql = str(statement)
            if "FROM candidate_voice_intakes" in sql:
                return _Rows(scalar=call_at)
            if "SELECT messages, updated_at" in sql:
                return _Rows(rows=sessions or [])
            if "messages @>" in sql:
                return _Rows(rows=[(1,)] if marked else [])
            if "UPDATE candidate_chat_sessions" in sql and appended is not None:
                appended.append(json.loads(params["message"])[0])
            return _Rows()

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    return Db


def _use(monkeypatch, db) -> None:
    class Service:
        SessionLocal = db

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)


def _session(messages, updated_at):
    return {"messages": messages, "updated_at": updated_at}


# ---------------------------------------------------------------------------
# Is a follow-up due?
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_call_means_nothing_to_follow_up(monkeypatch) -> None:
    _use(monkeypatch, _db(call_at=None))
    assert await eve_v3.after_call_due("c") is None


@pytest.mark.asyncio
async def test_a_call_after_a_resume_only_chat_is_due(monkeypatch) -> None:
    started = (CALL - timedelta(days=3)).isoformat()
    sessions = [
        _session([{"role": "assistant", "content": "Hi", "call_at": started}], CALL)
    ]
    _use(monkeypatch, _db(call_at=CALL, sessions=sessions))
    assert await eve_v3.after_call_due("c") == CALL


@pytest.mark.asyncio
async def test_a_call_already_followed_up_is_not_due(monkeypatch) -> None:
    sessions = [
        _session(
            [{"role": "assistant", "content": "Thanks", "call_at": CALL.isoformat()}],
            CALL + timedelta(days=9),
        )
    ]
    _use(monkeypatch, _db(call_at=CALL, sessions=sessions))
    assert await eve_v3.after_call_due("c") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_activity", "due"),
    [(CALL - timedelta(days=1), True), (CALL + timedelta(minutes=5), False)],
)
async def test_older_chats_without_markers_compare_last_activity(
    monkeypatch, last_activity, due
) -> None:
    sessions = [
        _session(
            [{"role": "assistant", "content": "Hi"}], last_activity.replace(tzinfo=None)
        )
    ]
    _use(monkeypatch, _db(call_at=CALL, sessions=sessions))
    assert (await eve_v3.after_call_due("c") == CALL) is due


@pytest.mark.asyncio
async def test_without_a_chat_the_first_message_covers_the_call(monkeypatch) -> None:
    sessions = [_session([], CALL + timedelta(hours=1))]
    _use(monkeypatch, _db(call_at=CALL, sessions=sessions))
    assert await eve_v3.after_call_due("c") is None


@pytest.mark.asyncio
async def test_coverage_lookup_failure_never_blocks_the_chat(monkeypatch) -> None:
    async def call_at(_cid):
        return CALL

    async def broken(_cid):
        raise RuntimeError("db down")

    monkeypatch.setattr(eve_v3, "latest_call_at", call_at)
    monkeypatch.setattr(eve_v3, "_chat_coverage", broken)
    assert await eve_v3.after_call_due("c") is None


# ---------------------------------------------------------------------------
# The message itself
# ---------------------------------------------------------------------------


@pytest.fixture
def message_env(monkeypatch):
    state: dict[str, Any] = {"appended": [], "marked": False, "jobs": (False, None)}

    async def fake_context(_cid):
        return eve_v3.ChatContext(
            "base",
            [],
            "Eve: Hi\nCandidate: I want backend roles in Pune.",
            eve_v3.KnownFacts({}),
            candidate_name="Priya Sharma",
        )

    async def fake_state(_cid):
        return state["jobs"]

    async def fake_build(context, **kwargs):
        state["build"] = kwargs
        return "Thanks for the call, Priya! What salary are you hoping for?"

    async def announced(_db, _cid, kind):
        assert kind == eve_v3.JOBS_READY_KIND
        return state.get("announced", False)

    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "jobs_ready_state", fake_state)
    monkeypatch.setattr(eve_v3, "build_opening", fake_build)
    monkeypatch.setattr(eve_v3, "_has_message_kind", announced)

    def use_db():
        _use(monkeypatch, _db(marked=state["marked"], appended=state["appended"]))

    state["use_db"] = use_db
    return state


@pytest.mark.asyncio
async def test_after_call_message_is_added_once_with_its_call(message_env) -> None:
    message_env["use_db"]()
    result = await eve_v3.after_call_message("c", "s", CALL)
    assert result == {
        "reply": "Thanks for the call, Priya! What salary are you hoping for?",
        "created": True,
        "kind": eve_v3.AFTER_CALL_KIND,
    }
    assert message_env["appended"] == [
        {
            "role": "assistant",
            "content": result["reply"],
            "kind": eve_v3.AFTER_CALL_KIND,
            "call_at": CALL.isoformat(),
        }
    ]
    assert message_env["build"]["jobs_ready"] is False


@pytest.mark.asyncio
async def test_a_second_tab_does_not_add_it_again(message_env) -> None:
    message_env["marked"] = True
    message_env["use_db"]()
    result = await eve_v3.after_call_message("c", "s", CALL)
    assert result == {"reply": None, "created": False}
    assert message_env["appended"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("announced", "merged"), [(False, True), (True, False)])
async def test_matches_are_mentioned_unless_already_announced(
    message_env, announced, merged
) -> None:
    message_env["jobs"] = (True, 112)
    message_env["announced"] = announced
    message_env["use_db"]()
    result = await eve_v3.after_call_message("c", "s", CALL)
    assert message_env["build"]["jobs_ready"] is merged
    expected = eve_v3.JOBS_READY_KIND if merged else eve_v3.AFTER_CALL_KIND
    assert result["kind"] == expected


# ---------------------------------------------------------------------------
# opening_message picks the after-call message over the welcome back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("due", "expected"), [(CALL, "after_call"), (None, "welcome")])
async def test_opening_prefers_the_call_over_a_welcome_back(
    monkeypatch, due, expected
) -> None:
    async def history(*_args):
        return [{"role": "assistant", "content": "Hi"}], CALL - timedelta(days=10)

    async def fake_due(_cid):
        return due

    async def after_call(_cid, _sid, call_at):
        return {"reply": "after_call", "created": True, "call_at": call_at}

    async def welcome(*_args):
        return {"reply": "welcome", "created": True}

    _use(monkeypatch, _db())
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "after_call_due", fake_due)
    monkeypatch.setattr(eve_v3, "after_call_message", after_call)
    monkeypatch.setattr(eve_v3, "welcome_back_message", welcome)
    result = await eve_v3.opening_message("c", "s")
    assert result["reply"] == expected


@pytest.mark.asyncio
async def test_latest_call_lookup_failure_is_treated_as_no_call(monkeypatch) -> None:
    class Broken:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *_args):
            return False

    _use(monkeypatch, Broken)
    assert await eve_v3.latest_call_at("c") is None
