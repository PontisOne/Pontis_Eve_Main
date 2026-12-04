"""Application lifecycle coordination for job-ingestion resources."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)


async def shutdown_job_ingestion_runtime(
    stop_scheduler: Callable[[], Any],
    shutdown_qdrant_executor: Callable[[], Any],
    dispose_engine: Callable[[], Awaitable[Any]],
) -> None:
    """Stop ingestion resources in order, preserving later cleanup on failure."""
    try:
        stop_scheduler()
    except Exception:
        logger.exception("scheduler shutdown failed")
    try:
        await asyncio.to_thread(shutdown_qdrant_executor)
    finally:
        await dispose_engine()
