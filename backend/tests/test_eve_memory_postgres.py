"""Opt-in PostgreSQL coverage for Eve's memory: it survives, and nothing is lost.

Requires RUN_POSTGRES_INTEGRATION=1 and a local TEST_DATABASE_URL whose
database name matches pontis_*test*. Uses a disposable schema built from the
real migration file.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.profile import eve_memory

URL = os.environ.get("TEST_DATABASE_URL") or ""
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261224_candidate_eve_memory.sql"
)


def _safe() -> bool:
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or not URL:
        return False
    url = make_url(URL)
    return (url.host or "") in {"localhost", "127.0.0.1", "::1"} and bool(
        re.fullmatch(r"pontis_[a-z0-9_]*test[a-z0-9_]*", url.database or "")
    )


if not _safe():
    pytest.skip("needs a local PostgreSQL test database", allow_module_level=True)


def test_memory_is_kept_and_parallel_updates_are_not_lost() -> None:
    schema = "eve_memory_it_" + uuid.uuid4().hex
    engine = create_async_engine(
        URL,
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    cid = str(uuid.uuid4())
    migration = re.sub(r"--[^\n]*", "", MIGRATION.read_text("utf-8"))

    def remember(fact: str):
        return lambda memory: memory["facts"].append({"text": fact, "topic": ""})

    async def run() -> None:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text("CREATE TABLE candidates (id UUID PRIMARY KEY)"))
            for _ in range(2):  # the migration can run again
                await conn.execute(text(migration))
            await conn.execute(
                text("INSERT INTO candidates (id) VALUES (:cid)"), {"cid": cid}
            )
        try:
            assert await eve_memory.load(factory, cid) is None
            facts = {f"Fact {n}, joined \u20b97 lakhs" for n in range(8)}
            await asyncio.gather(
                *(eve_memory.update(factory, cid, remember(fact)) for fact in facts)
            )
            memory = await eve_memory.load(factory, cid)
            assert memory is not None
            assert {item["text"] for item in memory["facts"]} == facts
            # Deleting the candidate deletes what Eve remembered.
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM candidates"))
            assert await eve_memory.load(factory, cid) is None
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await engine.dispose()

    asyncio.run(run())
