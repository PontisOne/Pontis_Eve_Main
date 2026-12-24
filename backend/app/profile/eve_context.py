"""One shared view of everything a candidate has said, for every Eve model call.

The analyst, the profile writer and the chat agent all read the same inputs:
the resume, every voice call transcript and the whole chat history across
sessions. This module loads those inputs and builds the chat agent's system
notes, including the "Already known" line that stops Eve asking again for
facts the candidate has already given.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

# Budgets keep one model request bounded while always keeping the newest part
# of a conversation. A fifteen-minute call is roughly 12k characters.
VOICE_TRANSCRIPT_BUDGET = 40_000
CHAT_TRANSCRIPT_BUDGET = 40_000
RESUME_BUDGET = 30_000
CHAT_HISTORY_MESSAGES = 80
# Away this long since the last chat message: Eve welcomes them back, then
# picks up where they left off.
RETURNING_AFTER = timedelta(hours=1)

# The chat setup document's order for the "Missing detail" hint.
MISSING_DETAIL_ORDER = (
    "target_direction",
    "location_auth",
    "story_motivation",
    "comp_logistics",
    "preferences",
    "recent_impact",
    "skills_depth",
    "domain_scope",
)

DIMENSION_LABELS = {
    "story_motivation": "why they are looking and the story behind their moves",
    "recent_impact": "what they achieved in their most recent role or project",
    "skills_depth": "their key skills and how deep they go",
    "domain_scope": "their domain, level and scope",
    "target_direction": "the roles they want",
    "preferences": "what they want more and less of, and deal-breakers",
    "location_auth": "where they are based, work mode and authorization",
    "comp_logistics": "pay, employment type and start date",
}

_VOICE_SPEAKERS = {
    "assistant": "Eve",
    "ai": "Eve",
    "bot": "Eve",
    "eve": "Eve",
    "agent": "Eve",
    "candidate": "Caller",
    "user": "Caller",
    "customer": "Caller",
    "caller": "Caller",
    "human": "Caller",
}
_SPEAKER_LINE = re.compile(r"^\s*([A-Za-z]+)\s*:\s*(.*)$")


def normalize_voice_transcript(raw: str) -> str:
    """Relabel a Vapi or browser transcript as 'Eve:' and 'Caller:' lines."""
    lines: list[str] = []
    for line in str(raw or "").splitlines():
        if not line.strip():
            continue
        match = _SPEAKER_LINE.match(line)
        speaker = _VOICE_SPEAKERS.get(match.group(1).lower()) if match else None
        if speaker and match:
            lines.append(f"{speaker}: {match.group(2).strip()}")
        elif lines:
            # A wrapped continuation line belongs to the previous speaker.
            lines[-1] = f"{lines[-1]} {line.strip()}"
        else:
            lines.append(line.strip())
    return "\n".join(lines)


def keep_newest(text_value: str, budget: int) -> str:
    """Trim from the start so the most recent conversation is always kept."""
    if len(text_value) <= budget:
        return text_value
    cut = text_value[-budget:]
    newline = cut.find("\n")
    if 0 <= newline < 500:
        cut = cut[newline + 1 :]
    return "[Earlier conversation omitted]\n" + cut


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


async def load_voice_transcript(
    session_factory: Callable[[], Any], candidate_id: str
) -> str:
    """Return every voice call as one transcript, oldest call first.

    The browser and the Vapi webhook can both submit the same call. For each
    call id only the longest transcript is kept, so a call is never counted
    twice and the final, most complete version wins.
    """
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT transcript, vapi_call_id, created_at
                FROM candidate_voice_intakes
                WHERE candidate_id = :cid
                  AND transcript IS NOT NULL AND transcript <> ''
                ORDER BY created_at ASC
            """),
            {"cid": candidate_id},
        )
        rows = [dict(row) for row in result.mappings().fetchall()]
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, row in enumerate(rows):
        key = str(row.get("vapi_call_id") or f"row-{index}")
        transcript = str(row.get("transcript") or "")
        if key not in calls:
            calls[key] = {"transcript": transcript}
            order.append(key)
        elif len(transcript) > len(calls[key]["transcript"]):
            calls[key]["transcript"] = transcript
    parts = [normalize_voice_transcript(calls[key]["transcript"]) for key in order]
    parts = [part for part in parts if part]
    if len(parts) > 1:
        parts = [
            f"[Call {number}]\n{part}" for number, part in enumerate(parts, start=1)
        ]
    return "\n\n".join(parts)


async def load_chat_history(
    session_factory: Callable[[], Any], candidate_id: str
) -> tuple[list[dict[str, str]], datetime | None]:
    """Return every chat message across all sessions, oldest first.

    Also returns when the candidate's chat was last updated, which is used for
    the "Returning after a break" note.
    """
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT messages, updated_at
                FROM candidate_chat_sessions
                WHERE candidate_id = :cid
                ORDER BY created_at ASC
            """),
            {"cid": candidate_id},
        )
        rows = [dict(row) for row in result.mappings().fetchall()]
    messages: list[dict[str, str]] = []
    last_updated: datetime | None = None
    for row in rows:
        updated = row.get("updated_at")
        if isinstance(updated, datetime) and (
            last_updated is None or updated > last_updated
        ):
            last_updated = updated
        for item in _as_list(row.get("messages")):
            if not isinstance(item, dict) or item.get("role") not in {
                "user",
                "assistant",
            }:
                continue
            content = str(item.get("content") or "").strip()
            if content:
                messages.append({"role": item["role"], "content": content})
    return messages, last_updated


def chat_transcript(messages: list[dict[str, str]]) -> str:
    return "\n".join(
        f"{'Candidate' if item['role'] == 'user' else 'Eve'}: {item['content']}"
        for item in messages
    )


def resume_text(candidate: dict[str, Any]) -> str:
    value = str(
        candidate.get("parsed_resume_text") or candidate.get("resume_text") or ""
    ).strip()
    if not value:
        parsed = _as_dict(candidate.get("parsed_resume_json"))
        value = json.dumps(parsed, ensure_ascii=False) if parsed else ""
    return value[:RESUME_BUDGET]


# Chat edits write these parsed-resume keys (app.profile.commands), so they
# cannot tell one uploaded resume from another.
_CHAT_EDITED_RESUME_KEYS = frozenset(
    {"work_experience", "education", "skills", "certifications"}
)


def resume_identity_text(candidate: dict[str, Any]) -> str:
    """What identifies the uploaded resume; a chat edit never changes it.

    The resume text when there is one. Otherwise the stored file plus the
    parsed fields chat never edits: the parsed JSON alone would look like a
    new resume after every chat edit and rebuild the experience lines.
    """
    value = str(
        candidate.get("parsed_resume_text") or candidate.get("resume_text") or ""
    ).strip()
    if value:
        return value
    parsed = _as_dict(candidate.get("parsed_resume_json"))
    stable = {
        key: item for key, item in parsed.items() if key not in _CHAT_EDITED_RESUME_KEYS
    }
    stored = str(
        _as_dict(candidate.get("raw_data")).get("original_resume_storage_key") or ""
    )
    if not stable and not stored:
        return ""
    return json.dumps(
        {"file": stored, "resume": stable}, ensure_ascii=False, sort_keys=True
    )


def _join(values: Any) -> str:
    items = [str(item).strip() for item in values or [] if str(item or "").strip()]
    return ", ".join(dict.fromkeys(items))


def _salary_text(salary: dict[str, Any]) -> str:
    stated = str(salary.get("stated_as") or "").strip()
    if stated:
        return stated
    low, high = salary.get("min"), salary.get("max")
    if low is None and high is None:
        return ""
    amount = (
        f"{low}-{high}"
        if low is not None and high is not None
        else str(low if low is not None else high)
    )
    currency = str(salary.get("currency") or "").strip()
    period = str(salary.get("period") or "").strip()
    return " ".join(
        part for part in (amount, currency, f"per {period}" if period else "") if part
    )


def build_already_known(
    writer: dict[str, Any] | None,
    analyst: dict[str, Any] | None,
    preferences: dict[str, Any] | None = None,
) -> str:
    """List the facts the candidate has already given, so Eve never asks again.

    Facts come from the profile writer's filters, the canonical preferences
    row, and every analyst dimension at conversation level 3 or higher. This
    is a list of facts, never a list of questions.
    """
    facts: list[str] = []
    filters = _as_dict((writer or {}).get("filters"))
    base = _as_dict(filters.get("base_location"))
    base_text = _join([base.get("city"), base.get("region"), base.get("country")])
    if base_text:
        facts.append(f"based in {base_text}")
    if filters.get("work_modes"):
        facts.append(
            "work mode "
            + _join(mode.replace("_", "-") for mode in filters["work_modes"])
        )
    if filters.get("target_countries"):
        facts.append("target countries " + _join(filters["target_countries"]))
    authorizations = [
        f"{item.get('country')} {str(item.get('status') or '').replace('_', ' ')}"
        for item in filters.get("work_authorization") or []
        if isinstance(item, dict)
        and item.get("status")
        and item.get("status") != "unknown"
    ]
    if authorizations:
        facts.append("work authorization " + _join(authorizations))
    licences = [
        f"{item.get('name')} ({str(item.get('status') or '').replace('_', ' ')})"
        for item in filters.get("licences") or []
        if isinstance(item, dict)
        and item.get("name")
        and item.get("status") != "unknown"
    ]
    if licences:
        facts.append("licences " + _join(licences))
    certifications = [
        item.get("name")
        for item in _as_dict(_as_dict(writer).get("display")).get("certifications")
        or []
        if isinstance(item, dict) and item.get("name")
    ]
    if certifications:
        facts.append("certifications " + _join(certifications))
    if filters.get("target_titles"):
        facts.append("target roles " + _join(filters["target_titles"]))
    if filters.get("target_levels"):
        facts.append("target level " + _join(filters["target_levels"]))
    if filters.get("industries"):
        facts.append("industries " + _join(filters["industries"]))
    salary = _salary_text(_as_dict(filters.get("salary")))
    if salary:
        facts.append(f"pay expectation {salary}")
    if filters.get("employment_types"):
        facts.append(
            "employment type "
            + _join(item.replace("_", "-") for item in filters["employment_types"])
        )
    if filters.get("availability_text"):
        facts.append(f"availability {filters['availability_text']}")
    if filters.get("search_context"):
        facts.append(str(filters["search_context"]))

    prefs = preferences or {}
    known_text = " ".join(facts).lower()

    def add_preference(label: str, value: Any) -> None:
        rendered = _join(value) if isinstance(value, list) else str(value or "").strip()
        if rendered and rendered.lower() not in known_text:
            facts.append(f"{label} {rendered}")

    if not filters.get("target_titles"):
        add_preference("target roles", prefs.get("preferred_roles"))
    add_preference("preferred locations", prefs.get("preferred_locations"))
    if not filters.get("work_modes"):
        add_preference("work mode", prefs.get("remote_preference"))
    if not salary:
        add_preference("pay expectation", prefs.get("expected_salary"))
    if not filters.get("availability_text"):
        add_preference("notice period", prefs.get("notice_period"))
    if prefs.get("willing_to_relocate") is not None:
        facts.append(
            "open to relocating"
            if prefs["willing_to_relocate"]
            else "not open to relocating"
        )

    covered = [
        DIMENSION_LABELS[item["id"]]
        for item in _as_dict(analyst).get("dimensions") or []
        if isinstance(item, dict)
        and item.get("id") in DIMENSION_LABELS
        and int(item.get("conversation_level") or 0) >= 3
    ]
    if covered:
        facts.append("already covered well: " + "; ".join(covered))
    if not facts:
        return ""
    return "Already known, do not ask again: " + "; ".join(facts) + "."


def analyst_gaps(analyst: dict[str, Any] | None) -> list[str]:
    by_id = {
        item.get("id"): item
        for item in _as_dict(analyst).get("dimensions") or []
        if isinstance(item, dict)
    }
    gaps: list[str] = []
    for dimension in MISSING_DETAIL_ORDER:
        item = by_id.get(dimension)
        if (
            item
            and int(item.get("conversation_level") or 0) < 3
            and str(item.get("gap") or "").strip()
        ):
            gaps.append(str(item["gap"]).strip())
    return gaps


def missing_detail(analyst: dict[str, Any] | None) -> str:
    gaps = analyst_gaps(analyst)
    return gaps[0] if gaps else ""


# Details a resume already gives once it describes the work: what someone
# did, owned, built or ran, and which skills and tools they used where.
# Asking for them again tells the candidate Eve did not read their resume.
# What a resume cannot give (the roles they want, where and how they want
# to work, pay, notice, why they are looking, a result number) stays open.
_WORK_DESCRIPTION_DETAIL = re.compile(
    r"\b(level and years|industry or domain|"
    r"skills?|tools?|technolog\w*|stack|how deep|depth|duties|"
    r"responsibilit\w*|day[- ]to[- ]day|what they (?:did|own|owned|built|ran|"
    r"handled|worked on)|things they did|ownership|scope of (?:their|the) "
    r"(?:work|role)|summary of their background|most recent role, with title)\b",
    re.I,
)
# A result number is missing only when the resume shows none.
_RESULT_DETAIL = re.compile(r"\b(result|outcome|impact|number|metric)\b", re.I)


def resume_describes_work(writer: dict[str, Any] | None) -> bool:
    """True when the profile shows what the candidate did in their roles."""
    display = _as_dict(_as_dict(writer).get("display"))
    for role in display.get("experience") or []:
        if not isinstance(role, dict):
            continue
        if str(role.get("scope") or "").strip() or any(
            (bullet.get("text") if isinstance(bullet, dict) else bullet)
            for bullet in role.get("bullets") or []
        ):
            return True
    return False


def resume_answers(detail: str, writer: dict[str, Any] | None) -> bool:
    """True when the resume already answers a missing-detail hint.

    The meter and the analyst judge the saved profile and the conversation,
    so with a full resume they can still name "how and where they used their
    key skills". That is in the resume; it is never a question for the chat.
    """
    if not detail or not resume_describes_work(writer):
        return False
    if _RESULT_DETAIL.search(detail):
        return False
    return bool(_WORK_DESCRIPTION_DETAIL.search(detail))


def open_questions(writer: dict[str, Any] | None) -> str:
    asks = [
        str(item.get("ask") or "").strip()
        for item in _as_dict(writer).get("to_confirm") or []
        if isinstance(item, dict)
        and str(item.get("ask") or "").strip()
        and not (
            item.get("kind") == "skill_mapping"
            and resume_answers(str(item.get("ask") or "skills"), writer)
        )
    ]
    return "; ".join(asks)


def is_returning_after_break(
    last_chat_at: datetime | None, now: datetime | None = None
) -> bool:
    if last_chat_at is None:
        return False
    now = now or datetime.now(UTC)
    if last_chat_at.tzinfo is None:
        last_chat_at = last_chat_at.replace(tzinfo=UTC)
    return now - last_chat_at >= RETURNING_AFTER


def away_for(last_chat_at: datetime | None, now: datetime | None = None) -> str:
    """How long since the last chat message, in plain words ("about 12 hours")."""
    if last_chat_at is None:
        return ""
    now = now or datetime.now(UTC)
    if last_chat_at.tzinfo is None:
        last_chat_at = last_chat_at.replace(tzinfo=UTC)
    hours = (now - last_chat_at).total_seconds() / 3600
    if hours < 1:
        return ""
    if hours < 36:
        count = round(hours)
        return f"about {count} hour{'s' if count != 1 else ''}"
    days = round(hours / 24)
    return f"about {days} days"


def build_system_notes(
    *,
    writer: dict[str, Any] | None,
    analyst: dict[str, Any] | None,
    preferences: dict[str, Any] | None = None,
    not_suitable_in_a_row: int = 0,
    returning_after_break: bool = False,
    away: str = "",
    meter: dict[str, Any] | None = None,
    already_covered: Callable[[str], bool] | None = None,
    prepared: str = "",
    plan: bool = False,
) -> str:
    """Build the chat agent's optional system notes (chat setup, section 1).

    The missing detail comes from the profile meter first, so Eve asks about
    what will actually raise the profile strength; the analyst's gap is the
    fallback when the meter has nothing left to ask. ``already_covered``
    skips a detail the resume, the voice call or the chat already answered
    but the saved profile has not caught up with yet, so Eve never asks it.
    ``prepared`` is the story review's open questions
    (``story_review.format_prepared_notes``), placed first. With ``plan``,
    ``prepared`` is the full question plan, the only list of what to ask, so
    the meter's missing detail and the writer's checks are left out: the
    planner already chose which of them are still open.
    """
    from app.profile.profile_meter import ranked_missing_details

    lines: list[str] = [prepared] if prepared else []
    detail = (
        ""
        if plan
        else next(
            (
                item
                for item in [
                    *ranked_missing_details(meter, MISSING_DETAIL_ORDER),
                    *analyst_gaps(analyst),
                ]
                if not (already_covered and already_covered(item))
                and not resume_answers(item, writer)
            ),
            "",
        )
    )
    if detail:
        lines.append(f"Missing detail: {detail}")
    asks = "" if plan else open_questions(writer)
    if asks:
        lines.append(f"Open questions: {asks}")
    if not_suitable_in_a_row >= 3:
        lines.append(f"Roles marked not suitable in a row: {not_suitable_in_a_row}")
    if returning_after_break:
        lines.append(
            f"Returning after a break: yes (away {away})"
            if away
            else "Returning after a break: yes"
        )
    known = build_already_known(writer, analyst, preferences)
    if known:
        lines.append(known)
    return "\n".join(lines)


async def count_not_suitable_in_a_row(
    session_factory: Callable[[], Any], candidate_id: str
) -> int:
    """Count the candidate's most recent consecutive 'Not for me' job actions."""
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT hidden_at, applied_at
                FROM candidate_job_recommendations
                WHERE candidate_id = :cid
                  AND (hidden_at IS NOT NULL OR applied_at IS NOT NULL)
                ORDER BY GREATEST(
                    COALESCE(hidden_at, 'epoch'::timestamptz),
                    COALESCE(applied_at, 'epoch'::timestamptz)
                ) DESC
                LIMIT 10
            """),
            {"cid": candidate_id},
        )
        rows = [dict(row) for row in result.mappings().fetchall()]
    count = 0
    for row in rows:
        if row.get("hidden_at") is not None and row.get("applied_at") is None:
            count += 1
        else:
            break
    return count
