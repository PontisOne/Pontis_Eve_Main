"""Opt-in PostgreSQL coverage for the prompt-first Eve run state and Vapi retries.

Requires RUN_POSTGRES_INTEGRATION=1 and a local TEST_DATABASE_URL whose
database name matches pontis_*test*. Each test uses a disposable schema built
from the real migration file and never touches shared data.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.profile import eve_runner
from app.voice import service as voice_service

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
RUN_POSTGRES_INTEGRATION = os.environ.get("RUN_POSTGRES_INTEGRATION") == "1"
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261211_eve_prompt_first_flow.sql"
)


def _safe_test_url(value: str | None) -> bool:
    if not value or not RUN_POSTGRES_INTEGRATION:
        return False
    try:
        url = make_url(value)
    except Exception:
        return False
    database = (url.database or "").lower()
    return (
        url.drivername.startswith("postgresql")
        and (url.host or "").lower() in {"localhost", "127.0.0.1", "::1"}
        and re.fullmatch(r"pontis_[a-z0-9_]*test[a-z0-9_]*", database) is not None
        and not any(token in database for token in ("prod", "live", "railway"))
    )


if not _safe_test_url(TEST_DATABASE_URL):
    pytest.skip(
        "Prompt-first PostgreSQL tests require RUN_POSTGRES_INTEGRATION=1 "
        "and a local TEST_DATABASE_URL using a pontis_*test* database",
        allow_module_level=True,
    )

BASE_TABLES = """
CREATE TABLE candidates (
    id UUID PRIMARY KEY,
    raw_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ
);
CREATE TABLE candidate_preferences (
    id UUID PRIMARY KEY,
    candidate_id UUID UNIQUE NOT NULL,
    preferred_roles JSONB NOT NULL DEFAULT '[]'::jsonb,
    preferred_locations JSONB NOT NULL DEFAULT '[]'::jsonb,
    preferred_industries JSONB NOT NULL DEFAULT '[]'::jsonb,
    employment_types JSONB NOT NULL DEFAULT '[]'::jsonb,
    remote_preference TEXT,
    expected_salary TEXT,
    willing_to_relocate BOOLEAN,
    notice_period TEXT,
    updated_at TIMESTAMPTZ
);
CREATE TABLE candidate_voice_intakes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id UUID NOT NULL
);
CREATE TABLE candidate_voice_provider_events (
    provider_event_id TEXT PRIMARY KEY,
    candidate_id UUID NOT NULL,
    vapi_call_id TEXT,
    transcript_hash TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'processing',
    processed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

WRITER = {
    "display": {"experience": []},
    "filters": {
        "target_titles": ["Product Manager"],
        "work_modes": ["remote"],
        "availability_text": "Immediate",
    },
    "semantic_documents": {"profile": "Product manager"},
    "to_confirm": [],
}


def _statements(sql: str) -> list[str]:
    body = re.sub(r"--[^\n]*", "", sql)
    return [
        part.strip()
        for part in body.split(";")
        if part.strip() and part.strip().upper() not in {"BEGIN", "COMMIT"}
    ]


@pytest.fixture
def database(monkeypatch):
    schema = "eve_prompt_first_it_" + uuid.uuid4().hex
    assert TEST_DATABASE_URL is not None
    engine = create_async_engine(
        TEST_DATABASE_URL,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    revisions: list[str] = []

    async def setup() -> None:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET search_path TO "{schema}"'))
            for statement in _statements(BASE_TABLES) + _statements(
                MIGRATION.read_text("utf-8")
            ):
                await conn.execute(text(statement))

    async def increment(_db, candidate_id):
        revisions.append(candidate_id)

    asyncio.run(setup())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    eve_runner.configure_dependencies(
        eve_runner.EveRunnerDependencies(
            session_factory=factory,
            client=object(),
            model="model",
            get_candidate_row=None,
            increment_matching_profile_revision=increment,
        )
    )
    monkeypatch.setattr(voice_service, "SessionLocal", factory, raising=False)
    try:
        yield factory, revisions
    finally:

        async def teardown() -> None:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await engine.dispose()

        asyncio.run(teardown())


async def _candidate(factory) -> str:
    candidate_id = str(uuid.uuid4())
    async with factory() as db:
        await db.execute(
            text("INSERT INTO candidates (id) VALUES (:id)"), {"id": candidate_id}
        )
        await db.commit()
    return candidate_id


def test_sequence_edits_and_save(database) -> None:
    factory, revisions = database

    async def scenario() -> None:
        cid = await _candidate(factory)
        assert await eve_runner._bump_sequence(cid, "chat", None) == 1
        assert (
            await eve_runner._bump_sequence(
                cid, "manual_edit", {"changes": {"headline": "PM"}}
            )
            == 2
        )
        state = await eve_runner.get_state(cid)
        assert state["requested_seq"] == 2
        assert state["pending_edits"] == [{"changes": {"headline": "PM"}, "seq": 2}]

        # A run for seq 2 saves, consumes the edit and syncs preferences.
        saved = await eve_runner._save(
            cid,
            2,
            analyst=None,
            writer=WRITER,
            seen_candidate_messages=3,
            consumed_edit_seqs=[2],
            error=None,
        )
        assert saved
        state = await eve_runner.get_state(cid)
        assert (state["completed_seq"], state["status"], state["pending_edits"]) == (
            2,
            "completed",
            [],
        )
        assert state["writer_seen_candidate_messages"] == 3
        async with factory() as db:
            raw = (
                await db.execute(
                    text("SELECT raw_data FROM candidates WHERE id = :id"), {"id": cid}
                )
            ).scalar()
            prefs = (
                (
                    await db.execute(
                        text(
                            "SELECT preferred_roles, remote_preference, notice_period "
                            "FROM candidate_preferences"
                        )
                    )
                )
                .mappings()
                .one()
            )
        raw = raw if isinstance(raw, dict) else json.loads(raw)
        assert raw["profile_writer"]["filters"]["target_titles"] == ["Product Manager"]
        assert raw["eve_ai"]["input_seq"] == 2
        assert dict(prefs) == {
            "preferred_roles": ["Product Manager"],
            "remote_preference": "Remote",
            "notice_period": "Immediate",
        }
        assert revisions == [cid]

        # A slower, older run finishing later is discarded.
        assert not await eve_runner._save(
            cid,
            1,
            analyst=None,
            writer={**WRITER, "filters": {"target_titles": ["Old"]}},
            seen_candidate_messages=1,
            consumed_edit_seqs=[],
            error=None,
        )
        async with factory() as db:
            roles = (
                await db.execute(
                    text("SELECT preferred_roles FROM candidate_preferences")
                )
            ).scalar()
        assert roles == ["Product Manager"]

        await eve_runner._mark_failed(cid, 3, "writer: ValueError")
        state = await eve_runner.get_state(cid)
        assert state["failed_seq"] == 3

    asyncio.run(scenario())


def test_vapi_event_claims_and_reclaims_failed(database) -> None:
    factory, _ = database

    async def scenario() -> None:
        cid = await _candidate(factory)
        claim = {
            "provider_event_id": "evt-1",
            "candidate_id": cid,
            "call_id": "call-1",
            "transcript": "Eve: Hi\nCaller: Hello",
            "transcript_hash": "h",
            "event_type": "end-of-call-report",
        }
        assert await voice_service._claim_voice_provider_event(**claim)
        # Vapi retries while the first attempt is still processing: duplicate.
        assert not await voice_service._claim_voice_provider_event(**claim)
        async with factory() as db:
            await db.execute(
                text("UPDATE candidate_voice_provider_events SET status = 'failed'")
            )
            await db.commit()
        # After a failure, the retry is processed instead of being dropped.
        assert await voice_service._claim_voice_provider_event(**claim)
        async with factory() as db:
            row = (
                (
                    await db.execute(
                        text(
                            "SELECT status, attempt_count, "
                            "payload->>'transcript' AS transcript "
                            "FROM candidate_voice_provider_events"
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert dict(row) == {
            "status": "processing",
            "attempt_count": 2,
            "transcript": claim["transcript"],
        }

    asyncio.run(scenario())


def test_retry_worker_reprocesses_failed_event_with_backoff(
    database, monkeypatch
) -> None:
    factory, _ = database
    processed: list[tuple[str, ...]] = []

    async def fake_process(*args: str) -> dict:
        processed.append(args)
        return {}

    monkeypatch.setattr(voice_service, "_process_voice_provider_event", fake_process)

    async def scenario() -> None:
        cid = await _candidate(factory)
        await voice_service._claim_voice_provider_event(
            provider_event_id="evt-2",
            candidate_id=cid,
            call_id="call-2",
            transcript="Eve: Hi",
            transcript_hash="h",
            event_type="end-of-call-report",
        )
        async with factory() as db:
            await db.execute(
                text("UPDATE candidate_voice_provider_events SET status = 'failed'")
            )
            await db.commit()
        # Failed just now: still inside the backoff window.
        assert await voice_service.reprocess_failed_voice_events() == 0
        async with factory() as db:
            await db.execute(
                text(
                    "UPDATE candidate_voice_provider_events "
                    "SET updated_at = now() - interval '5 minutes'"
                )
            )
            await db.commit()
        assert await voice_service.reprocess_failed_voice_events() == 1
        assert processed == [("evt-2", cid, "call-2", "Eve: Hi")]
        # Out of attempts: never retried again.
        async with factory() as db:
            await db.execute(
                text(
                    "UPDATE candidate_voice_provider_events "
                    "SET status = 'failed', attempt_count = 5, "
                    "updated_at = now() - interval '1 hour'"
                )
            )
            await db.commit()
        assert await voice_service.reprocess_failed_voice_events() == 0

    asyncio.run(scenario())
