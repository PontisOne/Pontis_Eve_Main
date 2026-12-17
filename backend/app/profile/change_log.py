"""A record of every change to a candidate's profile, small or big.

Each change keeps what it was, what it became and where it came from: the
dashboard (``manual``), the chat (``chat``), a replaced resume (``resume``)
or the Documents tab (``documents``). Recording never blocks or fails the
change itself.

Only big changes made outside the chat get a ``big_change`` description, such
as "removed the Data Analyst role at Infosys"; Eve asks the candidate about
those once. A chat edit is the candidate's own request to Eve, and a new
resume gets its own questions, so neither is asked about again.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

MANUAL, CHAT, RESUME, DOCUMENTS = "manual", "chat", "resume", "documents"

FIELD_LABELS = {
    "name": "Name",
    "headline": "Headline",
    "location": "Location",
    "bio": "Summary",
    "experience_years": "Years of experience",
    "skills": "Skills",
    "work_experience": "Work experience",
    "education": "Education",
    "certifications": "Certifications",
    "preferred_roles": "Preferred roles",
    "preferred_locations": "Preferred locations",
    "hobbies": "Hobbies",
    "availability": "Availability",
    "salary_expectation": "Salary expectation",
    "additional_information": "Additional information",
    "resume": "Resume",
    "certificate": "Certificate",
}


@dataclass(frozen=True)
class Change:
    """One change to the profile."""

    field: str
    before: Any
    after: Any
    label: str = ""
    big_change: str | None = None


def _key(value: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", str(value or "").casefold()).split())


def _name(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("name") or item.get("title") or "").strip()
    return str(item or "").strip()


def _role_key(role: Any) -> str:
    if not isinstance(role, dict):
        return _key(role)
    return (
        _key(role.get("company") or role.get("company_name") or "")
        + "|"
        + _key(role.get("title") or role.get("role") or role.get("position") or "")
    )


def _role_name(role: Any) -> str:
    if not isinstance(role, dict):
        return str(role or "").strip()
    title = str(role.get("title") or role.get("role") or role.get("position") or "")
    company = str(role.get("company") or role.get("company_name") or "")
    if title and company:
        return f"{title.strip()} role at {company.strip()}"
    return (title or company).strip() + " role"


def _education_key(item: Any) -> str:
    if not isinstance(item, dict):
        return _key(item)
    return _key(item.get("degree")) + "|" + _key(item.get("institution"))


def _education_name(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item or "").strip()
    degree = str(item.get("degree") or "").strip()
    institution = str(item.get("institution") or "").strip()
    return (
        f"{degree} at {institution}"
        if degree and institution
        else degree or institution
    )


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _missing(
    before: Any, after: Any, key: Callable[[Any], str], name: Callable[[Any], str]
) -> list[str]:
    kept = {key(item) for item in _list(after)}
    return [name(item) for item in _list(before) if key(item) and key(item) not in kept]


def _added(
    before: Any, after: Any, key: Callable[[Any], str], name: Callable[[Any], str]
) -> list[str]:
    had = {key(item) for item in _list(before)}
    return [name(item) for item in _list(after) if key(item) and key(item) not in had]


def _and(names: list[str]) -> str:
    names = [item for item in names if item][:3]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def big_change(field: str, before: Any, after: Any) -> str | None:
    """A short description when a dashboard change is big enough to ask about.

    Big: a role or education entry removed or replaced, a skill or
    certification removed, target roles or locations changed, the location
    moved, a document deleted. Small: wording, added items, dates, pay.
    """
    if field == "work_experience":
        removed = _missing(before, after, _role_key, _role_name)
        added = _added(before, after, _role_key, _role_name)
        if removed and added:
            return f"replaced the {_and(removed)} with the {_and(added)}"
        if removed:
            return f"removed the {_and(removed)}"
        return None
    if field == "education":
        removed = _missing(before, after, _education_key, _education_name)
        return f"removed {_and(removed)} from education" if removed else None
    if field in {"skills", "certifications"}:
        removed = _missing(before, after, lambda item: _key(_name(item)), _name)
        if not removed:
            return None
        kind = "skill" if field == "skills" else "certification"
        return f"removed the {kind}{'s' if len(removed) > 1 else ''} {_and(removed)}"
    if field in {"preferred_roles", "preferred_locations"}:
        removed = _missing(before, after, lambda item: _key(_name(item)), _name)
        if not removed:
            return None
        kind = "target roles" if field == "preferred_roles" else "preferred locations"
        now = _and([_name(item) for item in _list(after)])
        return f"changed their {kind} from {_and(removed)}" + (
            f" to {now}" if now else ""
        )
    if field == "location":
        if _key(before) and _key(after) and _key(before) != _key(after):
            return f"changed their location from {before} to {after}"
        return None
    if field in {"resume", "certificate"} and after is None and before:
        return (
            f"deleted the {'resume' if field == 'resume' else 'certificate'} {before}"
        )
    return None


def manual_changes(
    values: dict[str, tuple[Any, Any]], changed: Iterable[str]
) -> list[Change]:
    """Changes from a dashboard profile save: ``values`` maps field to (new, old)."""
    result = []
    for field in changed:
        if field not in values:
            continue
        after, before = values[field]
        result.append(
            Change(
                field=field,
                before=before,
                after=after,
                label=FIELD_LABELS.get(field, field.replace("_", " ").capitalize()),
                big_change=big_change(field, before, after),
            )
        )
    return result


def chat_changes(
    pairs: Iterable[tuple[dict[str, Any], dict[str, Any]]],
) -> list[Change]:
    """Changes from chat edits: (operation, change shown to the candidate)."""
    return [
        Change(
            field=str(op.get("field") or op.get("type") or "profile"),
            before=change.get("before"),
            after=change.get("after"),
            label=str(change.get("label") or ""),
        )
        for op, change in pairs
    ]


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


async def record(
    session_factory: Callable[[], Any],
    candidate_id: str,
    source: str,
    changes: Iterable[Change],
) -> int:
    """Store the changes; returns how many were stored, 0 when storing failed."""
    rows = [
        {
            "cid": candidate_id,
            "source": source,
            "field": change.field,
            "label": change.label or change.field,
            "before": _json(change.before),
            "after": _json(change.after),
            "big": change.big_change,
        }
        for change in changes
    ]
    if not rows:
        return 0
    try:
        async with session_factory() as db:
            for row in rows:
                await db.execute(
                    text("""
                        INSERT INTO candidate_profile_changes
                            (candidate_id, source, field, label, before_value,
                             after_value, big_change)
                        VALUES (:cid, :source, :field, :label,
                                CAST(:before AS jsonb), CAST(:after AS jsonb), :big)
                    """),
                    row,
                )
            await db.commit()
    except Exception:
        logger.warning(
            "[change-log] could not record changes candidate=%s source=%s",
            candidate_id,
            source,
            exc_info=True,
        )
        return 0
    return len(rows)


# ---------------------------------------------------------------------------
# Asking why: one big dashboard change at a time, each once
# ---------------------------------------------------------------------------

# Changes older than this are not asked about any more.
ASK_WITHIN_DAYS = 14
ASKED_CHANGE_FIELD = "asked_change_id"
MAX_REASON_CHARS = 500


async def next_to_ask(
    session_factory: Callable[[], Any], candidate_id: str
) -> dict[str, Any] | None:
    """The newest big dashboard change Eve has not asked about yet."""
    try:
        async with session_factory() as db:
            result = await db.execute(
                text("""
                    SELECT id, big_change FROM candidate_profile_changes
                    WHERE candidate_id = :cid
                      AND big_change IS NOT NULL
                      AND asked_at IS NULL
                      AND source IN ('manual', 'documents')
                      AND created_at > now() - make_interval(days => :days)
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                """),
                {"cid": candidate_id, "days": ASK_WITHIN_DAYS},
            )
            row = result.mappings().fetchone()
    except Exception:
        logger.warning(
            "[change-log] could not load changes to ask about candidate=%s",
            candidate_id,
            exc_info=True,
        )
        return None
    return dict(row) if row else None


async def mark_asked(
    session_factory: Callable[[], Any], candidate_id: str, change_id: int
) -> None:
    await _update(
        session_factory,
        "UPDATE candidate_profile_changes SET asked_at = now() "
        "WHERE id = :id AND candidate_id = :cid",
        {"id": change_id, "cid": candidate_id},
    )


async def save_reason(
    session_factory: Callable[[], Any], candidate_id: str, change_id: int, reason: str
) -> None:
    await _update(
        session_factory,
        "UPDATE candidate_profile_changes SET reason = :reason "
        "WHERE id = :id AND candidate_id = :cid AND reason IS NULL",
        {
            "id": change_id,
            "cid": candidate_id,
            "reason": " ".join(str(reason or "").split())[:MAX_REASON_CHARS],
        },
    )


async def _update(
    session_factory: Callable[[], Any], statement: str, params: dict[str, Any]
) -> None:
    try:
        async with session_factory() as db:
            await db.execute(text(statement), params)
            await db.commit()
    except Exception:
        logger.warning("[change-log] update failed", exc_info=True)


ASKED_CHANGE_TEXT = "asked_change"


def asked_change(session_messages: list[dict[str, Any]]) -> tuple[int | None, str]:
    """The change Eve's last message asked about, so this reply is the reason."""
    last = next(
        (
            item
            for item in reversed(session_messages or [])
            if isinstance(item, dict) and item.get("role") == "assistant"
        ),
        None,
    )
    if not last:
        return None, ""
    try:
        change_id = int(last[ASKED_CHANGE_FIELD])
    except (KeyError, TypeError, ValueError):
        return None, ""
    return change_id, str(last.get(ASKED_CHANGE_TEXT) or "made that change")


def asked_fields(change: dict[str, Any]) -> dict[str, Any]:
    """Stored on Eve's message that asks about ``change``."""
    return {ASKED_CHANGE_FIELD: change["id"], ASKED_CHANGE_TEXT: change["big_change"]}


def ask_note(change: dict[str, Any] | None) -> str:
    """Tells Eve to ask, once, why the candidate made a big change."""
    if not change or not change.get("big_change"):
        return ""
    return (
        "\n\n# A big change on their dashboard\n"
        f"The candidate recently {change['big_change']} on their dashboard. First "
        "answer or react to what they just wrote. Then, as the one question of "
        "this message, ask kindly and briefly why they made this change, so "
        "their search can reflect it. Ask it only this once, and skip it if "
        "they already explained it in this conversation."
    )


REASON_NOTE = (
    "\n\n# Why they made a dashboard change\n"
    "Their latest message answers your question about why they {change}. "
    "Thank them in a few words, and treat the reason as a preference for "
    "their search (for example, roles or work they want less of). Do not ask "
    "about it again."
)
