"""Opt-in PostgreSQL coverage for the startup migration runner.

Run with RUN_POSTGRES_INTEGRATION=1 and STARTUP_MIGRATIONS_TEST_DATABASE_URL
pointing at a local database whose name ends in ``_test``. Each test works in
its own throwaway schema.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from pathlib import Path

import pytest
from app.db.migrations import MigrationError, apply_pending, asyncpg_dsn
from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.get("STARTUP_MIGRATIONS_TEST_DATABASE_URL")
RUN_POSTGRES_INTEGRATION = os.environ.get("RUN_POSTGRES_INTEGRATION", "").lower() in {
    "1",
    "true",
}


def _safe_test_url(value: str | None) -> bool:
    if not value:
        return False
    try:
        url = make_url(value)
    except Exception:
        return False
    return (
        url.drivername.startswith("postgres")
        and (url.host or "").lower() in {"localhost", "127.0.0.1", "::1"}
        and re.fullmatch(r"[a-z0-9_]*_test", (url.database or "").lower()) is not None
    )


pytestmark = pytest.mark.skipif(
    not (RUN_POSTGRES_INTEGRATION and _safe_test_url(TEST_DATABASE_URL)),
    reason=(
        "set RUN_POSTGRES_INTEGRATION=1 and a local *_test "
        "STARTUP_MIGRATIONS_TEST_DATABASE_URL"
    ),
)


async def _in_schema(work):
    import asyncpg

    assert TEST_DATABASE_URL is not None
    dsn = asyncpg_dsn(TEST_DATABASE_URL)
    schema = f"startup_migrations_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(dsn)
    await admin.execute(f"CREATE SCHEMA {schema}")

    async def connect():
        return await asyncpg.connect(dsn, server_settings={"search_path": schema})

    try:
        return await work(connect)
    finally:
        await admin.execute(f"DROP SCHEMA {schema} CASCADE")
        await admin.close()


def _write(directory: Path, name: str, sql: str) -> Path:
    path = directory / name
    path.write_text(sql, encoding="utf-8")
    return path


def test_applies_once_and_failed_file_leaves_no_trace(tmp_path):
    plain = _write(
        tmp_path, "1_plain.sql", "CREATE TABLE a (id INT);\nINSERT INTO a VALUES (1);\n"
    )
    own_transaction = _write(
        tmp_path, "2_own.sql", "BEGIN;\nCREATE TABLE b (id INT);\nCOMMIT;\n"
    )
    broken = _write(
        tmp_path,
        "3_broken.sql",
        "CREATE TABLE c (id INT);\nSELECT * FROM missing_table;\n",
    )

    async def work(connect):
        connection = await connect()
        try:
            first = await apply_pending(connection, [plain, own_transaction])
            second = await apply_pending(connection, [plain, own_transaction])
            with pytest.raises(MigrationError, match="3_broken.sql"):
                await apply_pending(connection, [plain, own_transaction, broken])
            tables = {
                row["tablename"]
                for row in await connection.fetch(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = current_schema()"
                )
            }
            recorded = [
                row["filename"]
                for row in await connection.fetch(
                    "SELECT filename FROM schema_migrations ORDER BY filename"
                )
            ]
            rows = await connection.fetchval("SELECT count(*) FROM a")
            locks = await connection.fetchval(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
        finally:
            await connection.close()
        return first, second, tables, recorded, rows, locks

    first, second, tables, recorded, rows, locks = asyncio.run(_in_schema(work))

    assert first.applied == ["1_plain.sql", "2_own.sql"]
    assert second.applied == [] and second.already_applied == 2
    assert tables == {"a", "b", "schema_migrations"}
    assert recorded == ["1_plain.sql", "2_own.sql"]
    assert rows == 1
    assert locks == 0


def test_concurrent_runners_apply_each_file_once(tmp_path):
    files = [
        _write(
            tmp_path, "1_a.sql", "CREATE TABLE a (id INT);\nSELECT pg_sleep(0.2);\n"
        ),
        _write(tmp_path, "2_b.sql", "CREATE TABLE b (id INT);\n"),
    ]

    async def work(connect):
        first, second = await connect(), await connect()
        try:
            return await asyncio.gather(
                apply_pending(first, files), apply_pending(second, files)
            )
        finally:
            await first.close()
            await second.close()

    results = asyncio.run(_in_schema(work))

    assert sorted(len(result.applied) for result in results) == [0, 2]
