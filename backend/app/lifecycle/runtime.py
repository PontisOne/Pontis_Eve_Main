"""Application startup and shutdown orchestration."""

import asyncio
import logging
from contextlib import suppress
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)
_retry_worker_task: asyncio.Task[None] | None = None
_validated_candidate_session_secret: Callable[[], Any] | None = None
_local_testing_mode = False
_ensure_schema: Callable[[], Awaitable[Any]] | None = None
_apply_migrations: Callable[[], Awaitable[Any]] | None = None
_retry_worker: Callable[[], Awaitable[Any]] | None = None
_start_scheduler: Callable[[], Any] | None = None
_stop_scheduler: Callable[[], Any] | None = None
_shutdown_durable_indexing: Callable[[], Any] | None = None


def configure_dependencies(dependencies: dict[str, Any]) -> None:
    globals().update(dependencies)


def get_retry_worker_task() -> asyncio.Task[None] | None:
    return _retry_worker_task


def set_retry_worker_task(task: asyncio.Task[None] | None) -> None:
    global _retry_worker_task
    _retry_worker_task = task


async def on_startup() -> None:
    global _retry_worker_task

    _validated_candidate_session_secret()
    if _local_testing_mode:
        logger.info(
            "Local testing mode enabled; skipping schema initialization, retry worker, "
            "and job-ingestion scheduler"
        )
        return

    await _ensure_schema()
    if _apply_migrations is not None:
        # backend/migrations, each file once. A failure stops startup here, so
        # the server never takes requests on a schema it does not match.
        await _apply_migrations()
    _retry_worker_task = asyncio.create_task(_retry_worker())
    _start_scheduler()


async def on_shutdown() -> None:
    global _retry_worker_task

    try:
        _stop_scheduler()
    except Exception:
        logger.exception("scheduler shutdown failed")
    if _shutdown_durable_indexing is not None:
        try:
            await asyncio.to_thread(_shutdown_durable_indexing)
        except Exception:
            logger.exception("durable indexing executor shutdown failed")
    if _retry_worker_task is not None:
        _retry_worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await _retry_worker_task
        _retry_worker_task = None
