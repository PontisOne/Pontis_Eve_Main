"""Database schema initialization operations used by application startup."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import text


SchemaStatement = str | tuple[str, dict[str, Any]]


async def execute_schema_statements(
    session_local: Any, statements: Sequence[SchemaStatement]
) -> None:
    """Execute an ordered, idempotent schema batch in one async session."""
    async with session_local() as db:
        for statement in statements:
            if isinstance(statement, tuple):
                sql, params = statement
                await db.execute(text(sql), params)
            else:
                await db.execute(text(statement))
        await db.commit()


async def ensure_chat_sessions_table(
    session_local: Any, table_sql: str, index_sql: str
) -> None:
    await execute_schema_statements(session_local, (table_sql, index_sql))


async def ensure_voice_intake_tables(
    session_local: Any, statements: Sequence[str]
) -> None:
    await execute_schema_statements(session_local, statements)


async def ensure_application_schema(
    session_local: Any, statements: Sequence[str]
) -> None:
    await execute_schema_statements(session_local, statements)


async def ensure_candidate_billing_tables(
    session_local: Any, statements: Sequence[SchemaStatement]
) -> None:
    await execute_schema_statements(session_local, statements)
