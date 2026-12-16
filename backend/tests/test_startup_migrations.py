"""Startup migration runner: order, tracking, failure handling and wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from app.db import migrations
from app.db.migrations import (
    ADVISORY_LOCK_KEY,
    MigrationError,
    apply_pending,
    asyncpg_dsn,
    checksum,
    migration_files,
    run_startup_migrations,
    startup_migrations_enabled,
)


class FakeConnection:
    """Records what the runner sends; an asyncpg connection stand-in."""

    def __init__(self, recorded=None, fail_on=None, in_transaction_after_failure=False):
        self.recorded = dict(recorded or {})
        self.fail_on = fail_on
        self.in_transaction_after_failure = in_transaction_after_failure
        self.failed = False
        self.executed: list[str] = []
        self.locks: list[str] = []
        self.closed = False

    async def fetchval(self, sql, *args):
        assert args == (ADVISORY_LOCK_KEY,)
        self.locks.append("lock" if "pg_advisory_lock" in sql else "unlock")

    async def fetch(self, sql):
        assert "FROM schema_migrations" in sql
        return [
            {"filename": name, "checksum": digest}
            for name, digest in self.recorded.items()
        ]

    async def execute(self, sql, *args):
        if self.fail_on is not None and self.fail_on in sql:
            self.failed = True
            raise RuntimeError("boom")
        if sql.startswith("INSERT INTO schema_migrations"):
            self.recorded[args[0]] = args[1]
        self.executed.append(sql)

    def is_in_transaction(self):
        return self.failed and self.in_transaction_after_failure

    async def close(self):
        self.closed = True


def _write(directory: Path, name: str, sql: str) -> Path:
    path = directory / name
    path.write_bytes(sql.encode("utf-8"))
    return path


def _file_sql(connection: FakeConnection) -> list[str]:
    return [sql for sql in connection.executed if sql.startswith("-- ")]


def test_migration_files_sort_by_name_and_ignore_other_files(tmp_path):
    _write(tmp_path, "20261202_b.sql", "-- b")
    _write(tmp_path, "20261201_a.sql", "-- a")
    _write(tmp_path, "notes.md", "not a migration")
    assert [path.name for path in migration_files(tmp_path)] == [
        "20261201_a.sql",
        "20261202_b.sql",
    ]


def test_repository_migrations_are_found_in_date_order():
    names = [path.name for path in migration_files()]
    assert names, "backend/migrations should hold the SQL migrations"
    assert names == sorted(names)
    assert all(name[:8].isdigit() for name in names)


def test_checksum_ignores_line_endings():
    assert checksum("SELECT 1;\r\nSELECT 2;\r\n") == checksum("SELECT 1;\nSELECT 2;\n")
    assert checksum("SELECT 1;") != checksum("SELECT 2;")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://user:pw@host:5432/db",
        "postgresql://user:pw@host:5432/db",
        "postgres://user:pw@host:5432/db",
    ],
)
def test_asyncpg_dsn_drops_the_sqlalchemy_driver(url):
    assert asyncpg_dsn(url) == "postgresql://user:pw@host:5432/db"


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        (None, True),
        ("true", True),
        ("1", True),
        ("false", False),
        ("OFF", False),
        (" no ", False),
        ("0", False),
    ],
)
def test_startup_flag(monkeypatch, value, enabled):
    if value is None:
        monkeypatch.delenv("MIGRATIONS_ON_STARTUP", raising=False)
    else:
        monkeypatch.setenv("MIGRATIONS_ON_STARTUP", value)
    assert startup_migrations_enabled() is enabled


def test_applies_pending_files_in_order_and_records_them(tmp_path):
    files = [_write(tmp_path, "1_a.sql", "-- a"), _write(tmp_path, "2_b.sql", "-- b")]
    connection = FakeConnection()

    result = asyncio.run(apply_pending(connection, files))

    assert result.applied == ["1_a.sql", "2_b.sql"]
    assert result.already_applied == 0
    assert _file_sql(connection) == ["-- a", "-- b"]
    assert connection.recorded == {
        "1_a.sql": checksum("-- a"),
        "2_b.sql": checksum("-- b"),
    }
    assert connection.locks == ["lock", "unlock"]
    assert any(
        "CREATE TABLE IF NOT EXISTS schema_migrations" in sql
        for sql in connection.executed
    )
    assert connection.executed[0].startswith("SET lock_timeout")
    assert connection.executed[-1] == "RESET lock_timeout"


def test_second_run_applies_nothing(tmp_path):
    files = [_write(tmp_path, "1_a.sql", "-- a"), _write(tmp_path, "2_b.sql", "-- b")]
    connection = FakeConnection()
    asyncio.run(apply_pending(connection, files))
    connection.executed.clear()

    result = asyncio.run(apply_pending(connection, files))

    assert result.applied == []
    assert result.already_applied == 2
    assert result.changed == []
    assert _file_sql(connection) == []


def test_edited_applied_file_is_reported_not_rerun(tmp_path):
    files = [_write(tmp_path, "1_a.sql", "-- a, edited")]
    connection = FakeConnection(recorded={"1_a.sql": checksum("-- a")})

    result = asyncio.run(apply_pending(connection, files))

    assert result.applied == []
    assert result.changed == ["1_a.sql"]
    assert _file_sql(connection) == []


def test_crlf_checkout_of_applied_file_is_not_a_change(tmp_path):
    files = [_write(tmp_path, "1_a.sql", "-- a\r\nSELECT 1;\r\n")]
    connection = FakeConnection(recorded={"1_a.sql": checksum("-- a\nSELECT 1;\n")})

    result = asyncio.run(apply_pending(connection, files))

    assert result.changed == []
    assert result.already_applied == 1


def test_failure_names_the_file_stops_and_releases_the_lock(tmp_path):
    files = [
        _write(tmp_path, "1_a.sql", "-- a"),
        _write(tmp_path, "2_bad.sql", "-- bad"),
        _write(tmp_path, "3_c.sql", "-- c"),
    ]
    connection = FakeConnection(fail_on="-- bad")

    with pytest.raises(MigrationError, match="2_bad.sql") as raised:
        asyncio.run(apply_pending(connection, files))

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert set(connection.recorded) == {"1_a.sql"}
    assert "-- c" not in connection.executed
    assert "ROLLBACK" not in connection.executed
    assert connection.locks == ["lock", "unlock"]
    assert connection.executed[-1] == "RESET lock_timeout"


def test_failure_inside_a_files_own_transaction_rolls_it_back(tmp_path):
    files = [_write(tmp_path, "1_bad.sql", "-- BEGIN; bad; COMMIT;")]
    connection = FakeConnection(fail_on="-- BEGIN", in_transaction_after_failure=True)

    with pytest.raises(MigrationError, match="1_bad.sql"):
        asyncio.run(apply_pending(connection, files))

    assert "ROLLBACK" in connection.executed
    assert connection.recorded == {}
    assert connection.locks == ["lock", "unlock"]


def test_run_startup_migrations_connects_applies_and_closes(monkeypatch, tmp_path):
    import asyncpg

    monkeypatch.delenv("MIGRATIONS_ON_STARTUP", raising=False)
    _write(tmp_path, "1_a.sql", "-- a")
    connection = FakeConnection()
    dsns = []

    async def fake_connect(dsn, timeout):
        dsns.append(dsn)
        return connection

    monkeypatch.setattr(asyncpg, "connect", fake_connect)

    result = asyncio.run(
        run_startup_migrations("postgresql+asyncpg://u:p@h/db", tmp_path)
    )

    assert result is not None and result.applied == ["1_a.sql"]
    assert dsns == ["postgresql://u:p@h/db"]
    assert connection.closed


def test_run_startup_migrations_closes_the_connection_on_failure(monkeypatch, tmp_path):
    import asyncpg

    monkeypatch.delenv("MIGRATIONS_ON_STARTUP", raising=False)
    _write(tmp_path, "1_bad.sql", "-- bad")
    connection = FakeConnection(fail_on="-- bad")

    async def fake_connect(dsn, timeout):
        return connection

    monkeypatch.setattr(asyncpg, "connect", fake_connect)

    with pytest.raises(MigrationError):
        asyncio.run(run_startup_migrations("postgresql://u:p@h/db", tmp_path))
    assert connection.closed


def test_run_startup_migrations_skips_when_disabled(monkeypatch, tmp_path):
    import asyncpg

    monkeypatch.setenv("MIGRATIONS_ON_STARTUP", "false")

    async def fail_connect(*args, **kwargs):
        raise AssertionError("must not connect when disabled")

    monkeypatch.setattr(asyncpg, "connect", fail_connect)

    assert (
        asyncio.run(run_startup_migrations("postgresql://u:p@h/db", tmp_path)) is None
    )


def _configure_runtime(monkeypatch, calls, *, local_testing=False, migrate=None):
    from app.lifecycle import runtime

    async def ensure_schema():
        calls.append("ensure_schema")

    async def apply_migrations():
        calls.append("migrations")
        if migrate is not None:
            migrate()

    async def retry_worker():
        calls.append("retry_worker")

    for name, value in {
        "_validated_candidate_session_secret": lambda: None,
        "_local_testing_mode": local_testing,
        "_ensure_schema": ensure_schema,
        "_apply_migrations": apply_migrations,
        "_retry_worker": retry_worker,
        "_start_scheduler": lambda: calls.append("scheduler"),
    }.items():
        monkeypatch.setattr(runtime, name, value)
    monkeypatch.setattr(runtime, "_retry_worker_task", None)
    return runtime


def test_startup_runs_migrations_after_schema_and_before_workers(monkeypatch):
    calls: list[str] = []
    runtime = _configure_runtime(monkeypatch, calls)

    async def start():
        await runtime.on_startup()
        await runtime.get_retry_worker_task()

    asyncio.run(start())

    assert calls == ["ensure_schema", "migrations", "scheduler", "retry_worker"]


def test_failed_migration_stops_startup(monkeypatch):
    calls: list[str] = []

    def fail():
        raise MigrationError("migration 1_bad.sql failed: boom")

    runtime = _configure_runtime(monkeypatch, calls, migrate=fail)

    with pytest.raises(MigrationError):
        asyncio.run(runtime.on_startup())

    assert calls == ["ensure_schema", "migrations"]
    assert runtime.get_retry_worker_task() is None


def test_local_testing_mode_skips_migrations(monkeypatch):
    calls: list[str] = []
    runtime = _configure_runtime(monkeypatch, calls, local_testing=True)

    asyncio.run(runtime.on_startup())

    assert calls == []


def test_server_wires_the_runner_into_startup():
    import server
    from app.lifecycle import runtime

    server._configure_lifecycle_dependencies()
    assert runtime._apply_migrations is server._apply_migrations


def test_server_apply_migrations_uses_the_app_database_url(monkeypatch):
    import server
    from app import config

    seen = []

    async def fake_run(url):
        seen.append(url)

    monkeypatch.setattr(migrations, "run_startup_migrations", fake_run)

    asyncio.run(server._apply_migrations())

    assert seen == [config.DATABASE_URL]


def test_health_route_answers_without_auth():
    import server
    from fastapi.testclient import TestClient

    # No ``with``: entering the client would run startup, migrations included.
    response = TestClient(server.app).get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
