"""Application startup and shutdown orchestration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable


@dataclass(frozen=True)
class LifecycleDependencies:
    validate_session_secret: Callable[[], object]
    ensure_schema: Callable[[], Awaitable[object]]
    retry_worker: Callable[[], Awaitable[object]]
    start_scheduler: Callable[[], object]
    shutdown_runtime: Callable[[], Awaitable[object]]
    get_retry_task: Callable[[], asyncio.Task | None]
    set_retry_task: Callable[[asyncio.Task | None], None]


class ApplicationLifecycle:
    """Own the application lifecycle while exposing callback-based contracts."""

    def __init__(self, dependencies: LifecycleDependencies) -> None:
        self._dependencies = dependencies

    async def startup(self) -> None:
        deps = self._dependencies
        deps.validate_session_secret()
        await deps.ensure_schema()
        task = deps.get_retry_task()
        if task is None or task.done():
            deps.set_retry_task(asyncio.create_task(deps.retry_worker()))
        deps.start_scheduler()

    async def shutdown(self) -> None:
        deps = self._dependencies
        task = deps.get_retry_task()
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            deps.set_retry_task(None)
        await deps.shutdown_runtime()
