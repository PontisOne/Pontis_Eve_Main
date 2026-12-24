"""The job a candidate came for through an ``eve/?job_id=`` link.

The first time they come back from applying to that job, the app asks once
whether they want help finding other jobs. The answer is stored on the
candidate per job, so a refresh or another device never asks again. Until they
answer, Eve does not start the chat; after a yes she greets them as someone
who came for that job (``app.chat.eve_v3``).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import text

from app.job_ingestion.lifecycle import candidate_visible_where

CONTEXT_KEY = "linkedin_apply_context"
CHOICES_KEY = "job_link_choices"
SOURCES = {"linkedin", "recruiter_link"}
CHOICE_YES = "yes"
CHOICE_CANCEL = "cancel"
# Marks Eve's greeting in the stored chat, so it is written once per job.
GREETING_KIND = "job_link"


def _raw(candidate: dict[str, Any] | None) -> dict[str, Any]:
    raw = (candidate or {}).get("raw_data")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def linked_job_id(candidate: dict[str, Any] | None) -> str | None:
    """The job their link pointed to, if they came through one."""
    context = _raw(candidate).get(CONTEXT_KEY)
    if not isinstance(context, dict) or context.get("source") not in SOURCES:
        return None
    job_id = str(context.get("job_id") or "").strip().lower()
    return job_id or None


def linked_job_dismissed(candidate: dict[str, Any] | None) -> bool:
    context = _raw(candidate).get(CONTEXT_KEY)
    return isinstance(context, dict) and bool(context.get("dismissed"))


def choice_for(candidate: dict[str, Any] | None, job_id: str) -> str | None:
    """Their answer to "other jobs?" for this job, or None when not asked yet."""
    choices = _raw(candidate).get(CHOICES_KEY)
    choice = choices.get(job_id) if isinstance(choices, dict) else None
    return choice if choice in {CHOICE_YES, CHOICE_CANCEL} else None


async def stored_choice(
    session_factory: Callable[[], Any], candidate_id: str, job_id: str
) -> str | None:
    """Their answer straight from the database, past any cached candidate."""
    async with session_factory() as db:
        result = await db.execute(
            text(
                "SELECT raw_data->'job_link_choices'->>CAST(:job_id AS text) "
                "FROM candidates WHERE id = :cid"
            ),
            {"cid": candidate_id, "job_id": job_id},
        )
        row = result.first()
    return row[0] if row and row[0] in {CHOICE_YES, CHOICE_CANCEL} else None


async def save_choice(
    session_factory: Callable[[], Any], candidate_id: str, job_id: str, choice: str
) -> None:
    async with session_factory() as db:
        await db.execute(
            text("""
                UPDATE candidates
                SET raw_data = COALESCE(raw_data, '{}'::jsonb) || jsonb_build_object(
                        'job_link_choices',
                        COALESCE(raw_data->'job_link_choices', '{}'::jsonb)
                        || jsonb_build_object(
                            CAST(:job_id AS text), CAST(:choice AS text))),
                    updated_at = now()
                WHERE id = :cid
            """),
            {"cid": candidate_id, "job_id": job_id, "choice": choice},
        )
        await db.commit()


async def can_still_apply(
    session_factory: Callable[[], Any], candidate_id: str, job_id: str
) -> bool:
    """Whether the job is open and they have neither applied nor dismissed it.

    Otherwise they can never come back from applying, and Eve must not wait
    for an answer that will not come.
    """
    async with session_factory() as db:
        result = await db.execute(
            text(f"""
                SELECT 1 FROM job_descriptions jd
                WHERE jd.id = CAST(:job_id AS uuid)
                  AND {candidate_visible_where("jd")}
                  AND NOT EXISTS (
                      SELECT 1 FROM candidate_job_recommendations cjr
                      WHERE cjr.candidate_id = :cid AND cjr.job_id = jd.id
                        AND (cjr.applied_at IS NOT NULL OR cjr.hidden_at IS NOT NULL)
                  )
                LIMIT 1
            """),
            {"cid": candidate_id, "job_id": job_id},
        )
        return result.first() is not None


async def greeted(
    session_factory: Callable[[], Any], candidate_id: str, job_id: str
) -> bool:
    """Whether Eve already greeted them about this job in the chat."""
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT 1 FROM candidate_chat_sessions
                WHERE candidate_id = :cid AND messages @> CAST(:probe AS jsonb)
                LIMIT 1
            """),
            {
                "cid": candidate_id,
                "probe": json.dumps([{"kind": GREETING_KIND, "job_id": job_id}]),
            },
        )
        return result.first() is not None


async def job_title(session_factory: Callable[[], Any], job_id: str) -> tuple[str, str]:
    """The job's title and company, "" for whatever is not stored."""
    async with session_factory() as db:
        result = await db.execute(
            text(
                "SELECT title, company_name FROM job_descriptions "
                "WHERE id = CAST(:job_id AS uuid) LIMIT 1"
            ),
            {"job_id": job_id},
        )
        row = result.first()
    if row is None:
        return "", ""
    return str(row[0] or "").strip(), str(row[1] or "").strip()


async def state(
    session_factory: Callable[[], Any], candidate_id: str, candidate: dict[str, Any]
) -> dict[str, Any]:
    """What the app needs to run the job-link flow for this candidate."""
    job_id = linked_job_id(candidate)
    result: dict[str, Any] = {
        "job_id": job_id,
        "choice": None,
        "pending": False,
        "greeting_due": False,
    }
    if job_id is None:
        return result
    result["choice"] = choice_for(candidate, job_id)
    if result["choice"] is None:
        result["pending"] = not linked_job_dismissed(
            candidate
        ) and await can_still_apply(session_factory, candidate_id, job_id)
    elif result["choice"] == CHOICE_YES:
        result["greeting_due"] = not await greeted(
            session_factory, candidate_id, job_id
        )
    return result
