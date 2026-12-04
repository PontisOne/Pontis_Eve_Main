from types import SimpleNamespace

import pytest


def test_candidate_visibility_api_matches_pr10_contract():
    from app.job_ingestion.lifecycle import CANDIDATE_VISIBLE_WHERE, candidate_visible_where

    assert candidate_visible_where() == CANDIDATE_VISIBLE_WHERE
    assert "jd.is_active IS TRUE" in CANDIDATE_VISIBLE_WHERE
    assert "jd.job_url) ~* '^https?://[^[:space:]]+$'" in CANDIDATE_VISIBLE_WHERE
    assert "job_descriptions.is_active IS TRUE" in candidate_visible_where(
        "job_descriptions"
    )


@pytest.mark.asyncio
async def test_cli_runtime_configures_and_disposes_shared_runtime(monkeypatch):
    from app.job_ingestion import cli_runtime
    from app import runtime_dependencies

    disposed = []

    class Engine:
        async def dispose(self):
            disposed.append(True)

    runtime = SimpleNamespace(engine=Engine(), session_local=object())
    configured = []
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/db")
    monkeypatch.setattr(
        cli_runtime,
        "create_async_database_runtime",
        lambda value: (configured.append(value) or runtime),
    )
    monkeypatch.setattr(runtime_dependencies, "_session_local", None)
    monkeypatch.setattr(runtime_dependencies, "_engine", None)
    monkeypatch.setattr(
        runtime_dependencies,
        "configure_database",
        lambda sessions, engine: configured.append((sessions, engine))
        or setattr(runtime_dependencies, "_session_local", sessions)
        or setattr(runtime_dependencies, "_engine", engine),
    )

    async with cli_runtime.database_runtime() as actual:
        assert actual is runtime
        assert configured[-1] == (runtime.session_local, runtime.engine)

    assert disposed == [True]
    assert configured[-1] == (None, None)


@pytest.mark.asyncio
async def test_cli_runtime_preserves_application_owned_runtime(monkeypatch):
    from app import runtime_dependencies
    from app.job_ingestion import cli_runtime

    app_sessions = object()
    app_engine = SimpleNamespace(disposed=False)
    monkeypatch.setattr(runtime_dependencies, "_session_local", app_sessions)
    monkeypatch.setattr(runtime_dependencies, "_engine", app_engine)

    async with cli_runtime.database_runtime() as runtime:
        assert runtime.session_local is app_sessions
        assert runtime.engine is app_engine

    assert runtime_dependencies.session_local() is app_sessions
    assert runtime_dependencies.engine() is app_engine


@pytest.mark.asyncio
async def test_cli_runtime_restores_bindings_when_command_fails(monkeypatch):
    from app import runtime_dependencies
    from app.job_ingestion import cli_runtime

    monkeypatch.setattr(runtime_dependencies, "_session_local", None)
    monkeypatch.setattr(runtime_dependencies, "_engine", None)
    disposed = []

    class Engine:
        async def dispose(self):
            disposed.append(True)

    monkeypatch.setattr(
        cli_runtime,
        "create_async_database_runtime",
        lambda _value: SimpleNamespace(engine=Engine(), session_local=object()),
    )

    with pytest.raises(ValueError, match="command failed"):
        async with cli_runtime.database_runtime():
            raise ValueError("command failed")

    assert disposed == [True]
    with pytest.raises(RuntimeError):
        runtime_dependencies.session_local()


@pytest.mark.asyncio
async def test_cli_runtime_restores_bindings_when_disposal_fails(monkeypatch):
    from app import runtime_dependencies
    from app.job_ingestion import cli_runtime

    monkeypatch.setattr(runtime_dependencies, "_session_local", None)
    monkeypatch.setattr(runtime_dependencies, "_engine", None)

    class Engine:
        async def dispose(self):
            raise OSError("dispose failed")

    monkeypatch.setattr(
        cli_runtime,
        "create_async_database_runtime",
        lambda _value: SimpleNamespace(engine=Engine(), session_local=object()),
    )

    with pytest.raises(OSError, match="dispose failed"):
        async with cli_runtime.database_runtime():
            pass

    with pytest.raises(RuntimeError):
        runtime_dependencies.session_local()


@pytest.mark.asyncio
async def test_cli_runtime_initialization_failure_does_not_bind_runtime(monkeypatch):
    from app import runtime_dependencies
    from app.job_ingestion import cli_runtime

    monkeypatch.setattr(runtime_dependencies, "_session_local", None)
    monkeypatch.setattr(runtime_dependencies, "_engine", None)
    monkeypatch.setattr(
        cli_runtime,
        "create_async_database_runtime",
        lambda _value: (_ for _ in ()).throw(ValueError("invalid URL")),
    )

    with pytest.raises(ValueError, match="invalid URL"):
        async with cli_runtime.database_runtime():
            pass

    with pytest.raises(RuntimeError):
        runtime_dependencies.session_local()


@pytest.mark.asyncio
async def test_shutdown_orchestration_preserves_order_and_cleanup():
    from app.job_ingestion.shutdown import shutdown_job_ingestion_runtime

    calls = []

    async def dispose():
        calls.append("database")

    await shutdown_job_ingestion_runtime(
        lambda: calls.append("scheduler"),
        lambda: calls.append("qdrant"),
        dispose,
    )

    assert calls == ["scheduler", "qdrant", "database"]


@pytest.mark.asyncio
async def test_shutdown_orchestration_continues_after_scheduler_failure(caplog):
    from app.job_ingestion.shutdown import shutdown_job_ingestion_runtime

    calls = []

    def fail_scheduler():
        calls.append("scheduler")
        raise RuntimeError("scheduler failed")

    async def dispose():
        calls.append("database")

    with caplog.at_level("ERROR"):
        await shutdown_job_ingestion_runtime(
            fail_scheduler,
            lambda: calls.append("qdrant"),
            dispose,
        )

    assert calls == ["scheduler", "qdrant", "database"]
    assert "scheduler shutdown failed" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_orchestration_disposes_database_after_qdrant_failure():
    from app.job_ingestion.shutdown import shutdown_job_ingestion_runtime

    calls = []

    def fail_qdrant():
        calls.append("qdrant")
        raise RuntimeError("qdrant failed")

    async def dispose():
        calls.append("database")

    with pytest.raises(RuntimeError, match="qdrant failed"):
        await shutdown_job_ingestion_runtime(
            lambda: calls.append("scheduler"), fail_qdrant, dispose
        )

    assert calls == ["scheduler", "qdrant", "database"]


@pytest.mark.asyncio
async def test_cli_runtime_reports_missing_database_configuration(monkeypatch):
    from app.database_config import DatabaseConfigurationError
    from app.job_ingestion import cli_runtime

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(DatabaseConfigurationError):
        async with cli_runtime.database_runtime():
            raise AssertionError("runtime should not be entered")


@pytest.mark.asyncio
async def test_application_shutdown_stops_scheduler_qdrant_and_database(monkeypatch):
    import server
    from app.job_ingestion import durable_indexing, scheduler

    calls = []

    monkeypatch.setattr(scheduler, "stop_scheduler", lambda: calls.append("scheduler"))
    monkeypatch.setattr(
        durable_indexing,
        "shutdown_qdrant_executor",
        lambda: calls.append("qdrant"),
    )

    async def dispose():
        calls.append("database")

    monkeypatch.setattr(server, "engine", SimpleNamespace(dispose=dispose))
    monkeypatch.setattr(server, "_retry_worker_task", None)

    await server.on_shutdown()

    assert calls == ["scheduler", "qdrant", "database"]
