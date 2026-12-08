"""Read-only conversational search lifecycle tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import server


class _Result:
    def __init__(self, rows=(), mapping_rows=(), count=None):
        self.rows = list(rows)
        self.mapping_rows = list(mapping_rows)
        self.count = count

    def fetchone(self):
        return self.mapping_rows[0] if self.mapping_rows else None

    def fetchall(self):
        return self.rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def scalar(self):
        return self.count


@pytest.mark.asyncio
async def test_chat_search_does_not_refresh_recommendations_or_qdrant(monkeypatch):
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"reply":"No jobs found","intent":"job_search",'
                        '"operations":[],"confidence":1,'
                        '"needs_clarification":false,"next_question":null}',
                        tool_calls=None,
                    )
                )
            ]
        )

    async def fail_refresh(*_args, **_kwargs):
        raise AssertionError("recommendation refresh must not run")

    monkeypatch.setattr(
        server,
        "openai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=completion))
        ),
    )
    monkeypatch.setattr(server, "_trigger_matching", fail_refresh)

    async def candidate_row(*_args):
        return {"id": "candidate-1", "raw_data": {}}

    async def empty_window(*_args):
        return []

    monkeypatch.setattr(server, "_get_candidate_row", candidate_row)
    monkeypatch.setattr(server, "_normalize_for_frontend", lambda row: row)
    monkeypatch.setattr(server, "_build_profile_context", lambda *_: ("Profile", []))
    monkeypatch.setattr(server, "_load_intake_ledger", empty_window)
    monkeypatch.setattr(server, "_load_chat_window", empty_window)

    async def save_window(*_args):
        return None

    monkeypatch.setattr(server, "_save_chat_window", save_window)
    monkeypatch.setattr(server, "_chat_profile_preflight", lambda *_: None)

    async def profile_strength(*_args):
        return 100

    monkeypatch.setattr(server, "_effective_profile_strength_percent", profile_strength)

    async def noop(*_args):
        return None

    monkeypatch.setattr(server, "_advance_voice_intake_from_chat", noop)
    monkeypatch.setattr(server, "_record_demonstrated_skill_usage", noop)
    monkeypatch.setattr(server, "_authorize_candidate", lambda *_: None)
    monkeypatch.setattr(server, "_authenticated_candidate_id", lambda *_: "candidate-1")

    class Session:
        class _Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, *_args, **_kwargs):
            return _Result(mapping_rows=[])

    monkeypatch.setattr(server, "SessionLocal", Session)

    await server.chat(
        server.ChatRequest(
            candidate_id="candidate-1",
            session_id="session-1",
            messages=[server.ChatMessageIn(role="user", content="Show me jobs")],
        )
    )
    assert calls


@pytest.mark.asyncio
async def test_chat_window_isolated_by_candidate_and_session(monkeypatch):
    statements = []

    class Session:
        class _Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            statements.append((str(statement), params or {}))
            if "SELECT messages" in str(statement):
                return _Result(mapping_rows=[])
            return _Result()

        async def commit(self):
            return None

        def begin(self):
            return self._Transaction()

    monkeypatch.setattr(server, "SessionLocal", Session)
    await server._load_chat_window("candidate-1", "session-a")
    await server._save_chat_window("candidate-1", "session-a", [])
    select_sql, select_params = statements[0]
    update_sql, update_params = next(
        (sql, params)
        for sql, params in statements[1:]
        if "candidate_id = :cid AND session_id = :sid" in sql
    )
    assert "session_id = :sid" in select_sql
    assert select_params == {"cid": "candidate-1", "sid": "session-a"}
    assert "candidate_id = :cid AND session_id = :sid" in update_sql
    assert update_params["sid"] == "session-a"


def test_candidate_visible_predicate_is_used_by_search_tools():
    from app.job_ingestion.lifecycle import candidate_visible_where

    predicate = candidate_visible_where("jd")
    assert "jd.is_active IS TRUE" in predicate
    assert "jd.job_url" in predicate
    assert "https?://" in predicate


@pytest.mark.asyncio
async def test_chat_rejects_body_candidate_different_from_authenticated_subject(
    monkeypatch,
):
    monkeypatch.setattr(server, "_authenticated_candidate_id", lambda *_: "candidate-a")
    with pytest.raises(server.HTTPException) as error:
        await server.chat(
            server.ChatRequest(
                candidate_id="candidate-b",
                messages=[server.ChatMessageIn(role="user", content="Show me jobs")],
            ),
            authorization="Bearer authenticated",
        )
    assert error.value.status_code == 403
