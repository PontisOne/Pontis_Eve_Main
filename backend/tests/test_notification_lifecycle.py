from __future__ import annotations

import asyncio
import os
import sys
import tempfile

import pytest

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:pass@127.0.0.1:5432/pr09_lifecycle",
)
os.environ.setdefault("GROQ_API_KEY", "pr09-lifecycle-test-key")
os.environ.setdefault(
    "EVE_DOCS_DIR",
    os.path.join(tempfile.gettempdir(), "pontis-pr09-lifecycle-documents"),
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server


@pytest.mark.asyncio
async def test_retry_worker_startup_is_idempotent_and_shutdown_restarts(monkeypatch):
    async def no_schema():
        return None

    async def fake_worker():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise

    async def fake_dispose():
        return None

    class FakeEngine:
        dispose = staticmethod(fake_dispose)

    scheduler = __import__("app.job_ingestion.scheduler", fromlist=["start_scheduler"])
    monkeypatch.setattr(server, "_validated_candidate_session_secret", lambda: None)
    monkeypatch.setattr(server, "_ensure_schema", no_schema)
    monkeypatch.setattr(server, "_retry_worker", fake_worker)
    monkeypatch.setattr(scheduler, "start_scheduler", lambda: None)
    monkeypatch.setattr(scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(server, "engine", FakeEngine())
    server._retry_worker_task = None

    await server.on_startup()
    first_task = server._retry_worker_task
    assert first_task is not None
    assert not first_task.done()

    await server.on_startup()
    assert server._retry_worker_task is first_task

    await server.on_shutdown()
    assert first_task.cancelled()
    assert server._retry_worker_task is None

    await server.on_startup()
    second_task = server._retry_worker_task
    assert second_task is not None
    assert second_task is not first_task

    await server.on_shutdown()
    assert second_task.cancelled()
    assert server._retry_worker_task is None


@pytest.mark.asyncio
async def test_retry_worker_startup_replaces_completed_task(monkeypatch):
    async def no_schema():
        return None

    async def fake_worker():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise

    async def fake_dispose():
        return None

    class FakeEngine:
        dispose = staticmethod(fake_dispose)

    scheduler = __import__("app.job_ingestion.scheduler", fromlist=["start_scheduler"])
    monkeypatch.setattr(server, "_validated_candidate_session_secret", lambda: None)
    monkeypatch.setattr(server, "_ensure_schema", no_schema)
    monkeypatch.setattr(server, "_retry_worker", fake_worker)
    monkeypatch.setattr(scheduler, "start_scheduler", lambda: None)
    monkeypatch.setattr(scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(server, "engine", FakeEngine())

    completed_task = asyncio.create_task(asyncio.sleep(0))
    await completed_task
    server._retry_worker_task = completed_task

    assert server._retry_worker_task is not None
    assert server._retry_worker_task.done()

    await server.on_startup()
    new_task = server._retry_worker_task

    assert new_task is not None
    assert new_task is not completed_task
    assert server._retry_worker_task is new_task
    assert not new_task.done()

    await server.on_shutdown()
    assert new_task.cancelled()
    assert server._retry_worker_task is None
