from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest


class _Connection:
    def __init__(self) -> None:
        self.inserts: list[dict] = []

    async def execute(self, statement, params=None):
        if "INSERT INTO llm_usage_events" in str(statement):
            self.inserts.append(params)
        return self

    def fetchone(self):
        return None


class _Engine:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection

    async def dispose(self):
        return None


@pytest.mark.asyncio
async def test_write_events_supplies_utc_created_at_for_legacy_batch_callers(
    monkeypatch,
):
    import llm_telemetry

    connection = _Connection()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://test/test")
    monkeypatch.setattr(llm_telemetry, "enabled", lambda: True)
    monkeypatch.setattr(
        llm_telemetry,
        "create_async_engine",
        lambda *_args, **_kwargs: _Engine(connection),
    )

    await llm_telemetry.write_events(
        [
            {"provider": "sarvam", "model": "test", "request_id": "one"},
            {"provider": "sarvam", "model": "test", "request_id": "two"},
        ]
    )

    assert len(connection.inserts) == 2
    for params in connection.inserts:
        assert isinstance(params["created_at"], datetime)
        assert params["created_at"].tzinfo is UTC


@pytest.mark.asyncio
async def test_write_events_preserves_an_existing_created_at(monkeypatch):
    import llm_telemetry

    connection = _Connection()
    existing = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://test/test")
    monkeypatch.setattr(llm_telemetry, "enabled", lambda: True)
    monkeypatch.setattr(
        llm_telemetry,
        "create_async_engine",
        lambda *_args, **_kwargs: _Engine(connection),
    )

    await llm_telemetry.write_events(
        [{"provider": "sarvam", "model": "test", "created_at": existing}]
    )

    assert connection.inserts[0]["created_at"] == existing
