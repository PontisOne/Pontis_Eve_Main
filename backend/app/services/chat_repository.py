"""Persistence boundary for candidate Chat history."""

import json
from typing import Any, Awaitable, Callable
from sqlalchemy import text

CHAT_WINDOW_SIZE = 20
CHAT_PRUNE_KEEP = 10
CREATE_CHAT_SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_chat_sessions (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id    UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    session_id      TEXT NOT NULL,
    messages        JSONB NOT NULL DEFAULT '[]',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
CREATE_CHAT_SESSIONS_IDX = """
CREATE INDEX IF NOT EXISTS idx_ccs_candidate ON candidate_chat_sessions(candidate_id)
"""


async def ensure_chat_sessions_table(session_local: Callable[[], Any]) -> None:
    async with session_local() as db:
        await db.execute(text(CREATE_CHAT_SESSIONS_TABLE))
        await db.execute(text(CREATE_CHAT_SESSIONS_IDX))
        await db.commit()


async def load_chat_window(candidate_id: str, session_local: Callable[[], Any]) -> list[dict]:
    async with session_local() as db:
        result = await db.execute(text("SELECT messages FROM candidate_chat_sessions WHERE candidate_id = :cid ORDER BY updated_at DESC LIMIT 1"), {"cid": candidate_id})
        row = result.fetchone()
    if not row:
        return []
    messages = row[0]
    if isinstance(messages, str):
        try:
            messages = json.loads(messages)
        except (TypeError, ValueError):
            messages = []
    return messages if isinstance(messages, list) else []


async def save_chat_window(
    candidate_id: str, session_id: str, messages: list[dict],
    session_local: Callable[[], Any],
    fact_extractor: Callable[[str, list[dict], str | None], Awaitable[None]] | None = None,
) -> None:
    if len(messages) > CHAT_WINDOW_SIZE:
        overflow = messages[: len(messages) - CHAT_PRUNE_KEEP]
        messages = messages[len(messages) - CHAT_PRUNE_KEEP :]
        if fact_extractor:
            await fact_extractor(candidate_id, overflow, session_id)
    async with session_local() as db:
        existing = await db.execute(text("SELECT id FROM candidate_chat_sessions WHERE candidate_id = :cid LIMIT 1"), {"cid": candidate_id})
        if existing.fetchone():
            await db.execute(text("UPDATE candidate_chat_sessions SET messages = CAST(:ms AS jsonb), session_id = :sid, updated_at = now() WHERE candidate_id = :cid"), {"ms": json.dumps(messages), "sid": session_id, "cid": candidate_id})
        else:
            await db.execute(text("INSERT INTO candidate_chat_sessions (id, candidate_id, session_id, messages) VALUES (gen_random_uuid(), :cid, :sid, CAST(:msgs AS jsonb))"), {"cid": candidate_id, "sid": session_id, "msgs": json.dumps(messages)})
        await db.commit()
