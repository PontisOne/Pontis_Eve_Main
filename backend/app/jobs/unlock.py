"""New jobs stays open once the candidate has reached it.

New jobs opens at 70% profile strength. The score can fall later, for
example when the candidate switches to an unrelated role, but a candidate who
has already seen their matches keeps them: the first time they are open, the
time is stored on the profile and the gate stays open from then on.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

JOBS_UNLOCK_PERCENT = 70
UNLOCKED_KEY = "jobs_unlocked_at"


def _raw(candidate: dict[str, Any]) -> dict[str, Any]:
    raw = candidate.get("raw_data")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def jobs_unlocked(raw: dict[str, Any] | None) -> bool:
    """Whether New jobs has been open for this candidate before."""
    return bool(isinstance(raw, dict) and raw.get(UNLOCKED_KEY))


def candidate_unlocked(candidate: dict[str, Any]) -> bool:
    return jobs_unlocked(_raw(candidate))


async def remember_unlock(
    session_factory: Callable[[], Any], candidate_id: str
) -> None:
    """Record that New jobs is open, once. Best-effort: never fails the caller."""
    try:
        async with session_factory() as db:
            async with db.begin():
                await db.execute(
                    text("""
                        UPDATE candidates
                        SET raw_data = jsonb_set(
                            COALESCE(raw_data, '{}'::jsonb),
                            '{jobs_unlocked_at}',
                            to_jsonb(now()::text),
                            true
                        )
                        WHERE id = :cid
                          AND NOT (COALESCE(raw_data, '{}'::jsonb) ? 'jobs_unlocked_at')
                    """),
                    {"cid": candidate_id},
                )
    except Exception:
        logger.warning(
            "[jobs] could not record that New jobs is open candidate=%s",
            candidate_id,
            exc_info=True,
        )
