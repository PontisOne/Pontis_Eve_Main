"""Database runtime bootstrap for supported job-ingestion CLI commands."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from app.database_config import create_async_database_runtime
from app import runtime_dependencies


def _existing_bindings() -> tuple[Any, Any] | None:
    """Return configured bindings, or ``None`` for standalone execution."""
    # Inspect the registry directly.  Calling the accessor functions here can
    # import ``server`` as a legacy fallback, which defeats standalone CLI
    # bootstrapping and makes an unconfigured command appear application-owned.
    sessions = runtime_dependencies._session_local
    db_engine = runtime_dependencies._engine
    if sessions is None and db_engine is None:
        return None
    if sessions is None or db_engine is None:
        raise RuntimeError("Database runtime dependencies are only partially configured")
    return sessions, db_engine


@asynccontextmanager
async def database_runtime() -> AsyncIterator[Any]:
    """Configure the shared runtime for one standalone command invocation."""
    previous = _existing_bindings()
    if previous is not None:
        try:
            yield SimpleNamespace(session_local=previous[0], engine=previous[1])
        finally:
            runtime_dependencies.configure_database(*previous)
        return

    runtime = create_async_database_runtime(os.getenv("DATABASE_URL"))
    command_error: BaseException | None = None
    try:
        runtime_dependencies.configure_database(runtime.session_local, runtime.engine)
        yield runtime
    except BaseException as error:
        command_error = error
        raise
    finally:
        try:
            await runtime.engine.dispose()
        except BaseException:
            if command_error is None:
                raise
        finally:
            runtime_dependencies.configure_database(None, None)
