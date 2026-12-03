from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from app.database_config import (
    DatabaseConfigurationError,
    create_async_database_runtime,
    validate_async_database_url,
)
from app import runtime_dependencies
from app.database_schema import execute_schema_statements


@pytest.mark.parametrize(
    "value",
    [
        "postgresql+asyncpg://user:password@localhost:5432/pontis",
        "postgresql+psycopg://user:password@localhost:5432/pontis",
        "sqlite+aiosqlite:///./pontis.db",
        "mysql+aiomysql://user:password@localhost/pontis",
        "mysql+asyncmy://user:password@localhost/pontis",
        "mssql+aioodbc://user:password@localhost/pontis",
        "oracle+oracledb://user:password@localhost/pontis",
    ],
)
def test_validate_async_database_url_accepts_supported_drivers(value):
    assert validate_async_database_url(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "postgresql+psycopg2://user:password@localhost/pontis",
        "postgresql://user:password@localhost/pontis",
    ],
)
def test_validate_async_database_url_rejects_missing_or_sync_drivers(value):
    with pytest.raises(DatabaseConfigurationError):
        validate_async_database_url(value)


def test_validation_preserves_credentials_and_query_parameters():
    value = "postgresql+asyncpg://user:p%40ss@localhost/pontis?sslmode=require"
    assert validate_async_database_url(value) == value


def test_invalid_url_is_rejected_before_engine_creation():
    created = []

    def engine_factory(*args, **kwargs):
        created.append((args, kwargs))
        return object()

    with pytest.raises(DatabaseConfigurationError):
        create_async_database_runtime(
            "postgresql+psycopg2://user:password@localhost/pontis",
            engine_factory=engine_factory,
        )
    assert created == []


def test_runtime_construction_uses_validated_url_and_expected_options():
    engine = object()
    calls = []

    def engine_factory(url, **kwargs):
        calls.append(("engine", url, kwargs))
        return engine

    def session_factory(**kwargs):
        calls.append(("session", kwargs))
        return "sessions"

    runtime = create_async_database_runtime(
        "sqlite+aiosqlite:///./pontis.db",
        engine_factory=engine_factory,
        session_factory=session_factory,
    )

    assert runtime.engine is engine
    assert runtime.session_local == "sessions"
    assert calls == [
        ("engine", "sqlite+aiosqlite:///./pontis.db", {"pool_pre_ping": True}),
        ("session", {"bind": engine, "expire_on_commit": False}),
    ]


def test_runtime_dependency_registry_returns_configured_bindings(monkeypatch):
    import server

    session_factory = object()
    engine = object()
    monkeypatch.setattr(runtime_dependencies, "_session_local", None)
    monkeypatch.setattr(runtime_dependencies, "_engine", None)
    monkeypatch.setattr(server, "SessionLocal", session_factory)
    monkeypatch.setattr(server, "engine", engine)

    runtime_dependencies.configure_database(session_factory, engine)

    assert runtime_dependencies.session_local() is session_factory
    assert runtime_dependencies.engine() is engine


@pytest.mark.asyncio
async def test_schema_executor_preserves_statement_order_and_parameters():
    calls = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params=None):
            calls.append((str(statement), params))

        async def commit(self):
            calls.append(("COMMIT", None))

    await execute_schema_statements(
        lambda: Session(),
        ("CREATE TABLE first (id integer)", ("INSERT INTO first VALUES (:id)", {"id": 1})),
    )

    assert calls[0][0].endswith("CREATE TABLE first (id integer)")
    assert calls[1][0].endswith("INSERT INTO first VALUES (:id)")
    assert calls[1][1] == {"id": 1}
    assert calls[-1] == ("COMMIT", None)


def test_compatibility_exports_and_shutdown_dispose(monkeypatch):
    monkeypatch.setenv(
        "EVE_DOCS_DIR",
        str(Path(os.environ.get("EVE_DOCS_DIR", tempfile.gettempdir())) / "documents"),
    )
    import server
    from app.job_ingestion import scheduler

    assert server.DATABASE_URL == os.environ["DATABASE_URL"]
    assert server.SessionLocal is runtime_dependencies.session_local()
    assert server.engine is runtime_dependencies.engine()

    class Engine:
        disposed = False

        async def dispose(self):
            self.disposed = True

    engine = Engine()
    monkeypatch.setattr(server, "engine", engine)
    monkeypatch.setattr(scheduler, "stop_scheduler", lambda: None)
    asyncio.run(server.on_shutdown())
    assert engine.disposed is True
