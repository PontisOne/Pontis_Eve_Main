"""Eve's own read of a candidate's story: timeline facts and prepared questions.

Code finds what the dates alone can prove: time not covered by work or study,
roles that overlap, short roles and no current role. That is arithmetic, so
the model never does it. A story reviewer model then reads the whole resume,
profile and conversations the way a recruiter would, keeps one item for every
timeline fact, adds what else a recruiter would ask about, drafts each
question and marks what the candidate has already answered or declined. The
chat shows Eve the questions still open, so she raises them one at a time.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.profile import eve_ai, eve_prompts

logger = logging.getLogger(__name__)

GAP_MONTHS = 6
SHORT_ROLE_MONTHS = 12
OVERLAP_MONTHS = 2
MAX_FACTS = 6
MAX_OWN_ITEMS = 4
MAX_PREPARED_IN_NOTES = 3
REVIEW_MAX_TOKENS = (1500, 3000)

FACT_KINDS = (
    "gap_between_roles",
    "gap_after_education",
    "not_working_now",
    "overlap",
    "short_role",
)
ItemKind = Literal[
    "gap_between_roles",
    "gap_after_education",
    "not_working_now",
    "overlap",
    "short_role",
    "own",
]
ItemStatus = Literal["pending", "answered", "declined"]

_MONTH_NUMBERS = {
    name[:3].lower(): index + 1 for index, name in enumerate(eve_ai._MONTHS)
}
_PRESENT = re.compile(
    r"^(present|current|currently|now|ongoing|till date|to date|today|working)$"
)
_IN_PROGRESS = re.compile(r"\b(pursuing|expected|ongoing|present|current|now)\b")


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def parse_month(value: Any, *, is_end: bool, today: date) -> tuple[int | None, bool]:
    """A resume date as a month index, and whether its month is known.

    Accepts YYYY-MM(-DD), MM/YYYY, "Mar 2021", "March, 2021", a bare year and
    "present". A bare year starts in January and ends in December, so a gap
    is never longer than the dates prove.
    """
    text = str(value or "").strip().lower().rstrip(".")
    if not text:
        return None, False
    now = today.year * 12 + today.month
    if _PRESENT.match(text):
        return now, True
    patterns = (
        (r"(\d{4})-(\d{1,2})(?:-\d{1,2})?", lambda m: (int(m[1]), int(m[2]))),
        (r"(\d{1,2})[/.-](\d{4})", lambda m: (int(m[2]), int(m[1]))),
        (
            r"([a-z]{3,9})\.?,?\s+(\d{4})",
            lambda m: (int(m[2]), _MONTH_NUMBERS.get(m[1][:3], 0)),
        ),
    )
    for pattern, read in patterns:
        match = re.fullmatch(pattern, text)
        if match:
            year, month = read(match)
            if 1 <= month <= 12:
                return year * 12 + month, True
            return None, False
    match = re.fullmatch(r"(\d{4})", text)
    if match:
        year = int(match[1])
        return year * 12 + (12 if is_end else 1), False
    return None, False


def _month_label(index: int) -> str:
    return eve_ai._format_month(index)


def _duration(months: int) -> str:
    if months < 18:
        return f"about {months} months"
    return f"about {int(months / 12 + 0.5)} years"


# ---------------------------------------------------------------------------
# Timeline facts
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _roles(experience: Any, today: date) -> list[dict[str, Any]]:
    now = today.year * 12 + today.month
    roles: list[dict[str, Any]] = []
    for entry in experience if isinstance(experience, list) else []:
        if not isinstance(entry, dict):
            continue
        kind = _text(entry.get("kind")) or "job"
        if kind == "volunteer_or_community":
            continue
        start, start_known = parse_month(
            entry.get("start") or entry.get("start_date"), is_end=False, today=today
        )
        end_value = entry.get("end") if "end" in entry else entry.get("end_date")
        if not _text(end_value):
            # A role with a start and no end is read as current, so no gap or
            # short role is ever claimed after it.
            end, end_known, current = now, True, True
        else:
            end, end_known = parse_month(end_value, is_end=True, today=today)
            current = bool(_PRESENT.match(_text(end_value).lower()))
        if start is None or end is None or end < start:
            continue
        title = _text(entry.get("title") or entry.get("role"))
        company = _text(entry.get("company") or entry.get("company_name"))
        roles.append(
            {
                "start": start,
                "end": end,
                "current": current,
                "months_known": start_known and end_known,
                "kind": kind,
                "org": company or title or "that role",
                "label": f"{title} at {company}"
                if title and company
                else company or title,
            }
        )
    return sorted(roles, key=lambda role: (role["start"], role["end"]))


def _graduation(education: Any, today: date) -> dict[str, Any] | None:
    """The most recent finished degree: its year and credential."""
    latest: dict[str, Any] | None = None
    for entry in education if isinstance(education, list) else []:
        if not isinstance(entry, dict):
            continue
        when = " ".join(
            _text(entry.get(key))
            for key in ("year", "end_date", "graduation_year", "end")
        ).lower()
        if not when or _IN_PROGRESS.search(when):
            continue
        years = [int(year) for year in re.findall(r"\b(19\d{2}|20\d{2})\b", when)]
        if not years or max(years) > today.year:
            continue
        year = max(years)
        if latest is None or year > latest["year"]:
            latest = {
                "year": year,
                # A degree with only a year is placed at its end, so the gap
                # after it is never longer than the dates prove.
                "index": min(year * 12 + 12, today.year * 12 + today.month),
                "credential": _text(entry.get("credential") or entry.get("degree"))
                or "studies",
            }
    return latest


def timeline_facts(
    experience: Any, education: Any = None, *, today: date | None = None
) -> list[dict[str, Any]]:
    """What the dates prove about the story, most recent first.

    Each fact has a stable id built from its dates, a kind, a plain
    observation and a fallback question used when the reviewer is unavailable.
    """
    today = today or date.today()
    now = today.year * 12 + today.month
    roles = _roles(experience, today)
    grad = _graduation(education, today)
    facts: list[dict[str, Any]] = []

    gaps: list[tuple[int, int]] = []
    furthest: int | None = None
    previous: dict[str, Any] | None = None
    for role in roles:
        if previous is not None and furthest is not None:
            months = role["start"] - furthest - 1
            if months >= GAP_MONTHS:
                start, end = furthest + 1, role["start"] - 1
                gaps.append((start, end))
                observation = (
                    f"No work listed from {_month_label(start)} to {_month_label(end)} "
                    f"({_duration(months)}), between {previous['label']} and "
                    f"{role['label']}."
                )
                if grad and start - 12 <= grad["index"] <= end:
                    observation += (
                        f" Their {grad['credential']} finished in {grad['year']}, "
                        "around this time."
                    )
                facts.append(
                    {
                        "id": f"gap_between_roles:{start}:{end}",
                        "kind": "gap_between_roles",
                        "anchor": end,
                        "observation": observation,
                        "ask": (
                            f"What were you up to between {previous['org']} and "
                            f"{role['org']}?"
                        ),
                    }
                )
        if furthest is None or role["end"] > furthest:
            furthest, previous = role["end"], role

    if grad:
        covered = any(role["start"] <= grad["index"] <= role["end"] for role in roles)
        after = [role for role in roles if role["start"] > grad["index"]]
        inside_gap = any(start - 12 <= grad["index"] <= end for start, end in gaps)
        if after and not covered and not inside_gap:
            first = after[0]
            months = first["start"] - grad["index"] - 1
            if months >= GAP_MONTHS:
                credential, started = grad["credential"], _month_label(first["start"])
                facts.append(
                    {
                        "id": f"gap_after_education:{grad['year']}:{first['start']}",
                        "kind": "gap_after_education",
                        "anchor": first["start"],
                        "observation": (
                            f"Finished {credential} in {grad['year']}; the first "
                            f"role after it, {first['label']}, started {started} "
                            f"({_duration(months)} later)."
                        ),
                        "ask": (
                            f"What did you do after finishing your {credential}, "
                            f"before {first['org']}?"
                        ),
                    }
                )

    if not any(role["current"] for role in roles):
        last_end = max((role["end"] for role in roles), default=None)
        points = [point for point in (last_end, grad and grad["index"]) if point]
        last = max(points) if points else None
        if last is not None and now - last >= GAP_MONTHS:
            since = now - last
            if grad and (last_end is None or grad["index"] > last_end):
                observation = (
                    f"Finished {grad['credential']} in {grad['year']}; no role "
                    f"listed since ({_duration(since)})."
                )
                ask = (
                    "What have you been up to since finishing your "
                    f"{grad['credential']}?"
                )
            else:
                last_role = next(role for role in roles if role["end"] == last_end)
                observation = (
                    f"The last role listed, {last_role['label']}, ended "
                    f"{_month_label(last_role['end'])}; no current role "
                    f"({_duration(since)} ago, today is {_month_label(now)})."
                )
                ask = f"What have you been up to since {last_role['org']}?"
            facts.append(
                {
                    "id": f"not_working_now:{last}",
                    "kind": "not_working_now",
                    "anchor": now,
                    "observation": observation,
                    "ask": ask,
                }
            )

    for index, first in enumerate(roles):
        for second in roles[index + 1 :]:
            months = min(first["end"], second["end"]) - second["start"] + 1
            if months >= OVERLAP_MONTHS:
                facts.append(
                    {
                        "id": f"overlap:{first['start']}:{second['start']}",
                        "kind": "overlap",
                        "anchor": min(first["end"], second["end"]),
                        "observation": (
                            f"{first['label']} and {second['label']} overlap for "
                            f"{_duration(months)}."
                        ),
                        "ask": (
                            f"How did {first['org']} and {second['org']} fit "
                            "together at the same time?"
                        ),
                    }
                )

    for role in roles:
        months = role["end"] - role["start"] + 1
        if (
            role["kind"] == "job"
            and not role["current"]
            and role["months_known"]
            and months < SHORT_ROLE_MONTHS
        ):
            start, end = _month_label(role["start"]), _month_label(role["end"])
            facts.append(
                {
                    "id": f"short_role:{role['start']}:{role['end']}",
                    "kind": "short_role",
                    "anchor": role["end"],
                    "observation": (
                        f"{role['label']} lasted {_duration(months)} "
                        f"({start} to {end})."
                    ),
                    "ask": f"What made you move on from {role['org']}?",
                }
            )

    facts.sort(key=lambda fact: -fact["anchor"])
    return facts[:MAX_FACTS]


def candidate_timeline(
    candidate: dict[str, Any],
    writer: dict[str, Any] | None,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Timeline facts from the saved profile, or the parsed resume before one exists."""
    display = writer.get("display") if isinstance(writer, dict) else None
    display = display if isinstance(display, dict) else {}
    parsed = candidate.get("parsed_resume_json")
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (TypeError, ValueError):
            parsed = None
    parsed = parsed if isinstance(parsed, dict) else {}
    experience = display.get("experience") or parsed.get("work_experience") or []
    education = display.get("education") or parsed.get("education") or []
    return timeline_facts(experience, education, today=today)


# ---------------------------------------------------------------------------
# Reviewer
# ---------------------------------------------------------------------------


class StoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=80)
    kind: ItemKind
    observation: str = Field(max_length=500)
    ask: str = Field(max_length=300)
    status: ItemStatus
    priority: int = Field(ge=1, le=3)


class StoryReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[StoryItem]


STORY_REVIEW_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "eve_story_review",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "kind": {"type": "string", "enum": [*FACT_KINDS, "own"]},
                            "observation": {"type": "string"},
                            "ask": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["pending", "answered", "declined"],
                            },
                            "priority": {"type": "integer", "enum": [1, 2, 3]},
                        },
                        "required": [
                            "id",
                            "kind",
                            "observation",
                            "ask",
                            "status",
                            "priority",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
}


def format_review_message(inputs: dict[str, Any]) -> str:
    facts = [
        {key: fact[key] for key in ("id", "kind", "observation")}
        for fact in inputs.get("TIMELINE_FACTS") or []
    ]
    profile = inputs.get("PROFILE") or {}
    return (
        f"TODAY:\n{inputs.get('TODAY') or date.today().isoformat()}\n\n"
        f"RESUME:\n{eve_ai._resume_text(inputs.get('RESUME'))}\n\n"
        "PROFILE:\n"
        f"{json.dumps(profile, ensure_ascii=False, default=str) if profile else ''}\n\n"
        f"TIMELINE_FACTS:\n{json.dumps(facts, ensure_ascii=False)}\n\n"
        f"VOICE_TRANSCRIPT:\n{eve_ai._text(inputs.get('VOICE_TRANSCRIPT'))}\n\n"
        f"CHAT_TRANSCRIPT:\n{eve_ai._text(inputs.get('CHAT_TRANSCRIPT'))}"
    )


def merge_review(
    facts: list[dict[str, Any]], items: list[StoryItem]
) -> list[dict[str, Any]]:
    """One item per timeline fact, even one the reviewer left out, plus its own."""
    by_id = {item.id: item for item in items}
    merged: list[dict[str, Any]] = []
    for fact in facts:
        item = by_id.get(fact["id"])
        if item is not None and item.kind == fact["kind"]:
            merged.append(
                {
                    "id": fact["id"],
                    "kind": fact["kind"],
                    "observation": item.observation.strip() or fact["observation"],
                    "ask": item.ask.strip() or fact["ask"],
                    "status": item.status,
                    "priority": item.priority,
                }
            )
        else:
            merged.append(
                {
                    "id": fact["id"],
                    "kind": fact["kind"],
                    "observation": fact["observation"],
                    "ask": fact["ask"],
                    "status": "pending",
                    "priority": 1,
                }
            )
    fact_ids = {fact["id"] for fact in facts}
    own = [
        item
        for item in items
        if item.kind == "own"
        and item.id not in fact_ids
        and item.observation.strip()
        and item.ask.strip()
    ]
    merged.extend(
        {
            "id": item.id,
            "kind": "own",
            "observation": item.observation.strip(),
            "ask": item.ask.strip(),
            "status": item.status,
            "priority": item.priority,
        }
        for item in own[:MAX_OWN_ITEMS]
    )
    return merged


async def run_story_review(
    client: Any, model: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Run the story reviewer; raise if it gives no valid result.

    Callers keep the last good review on failure. Raw output is never logged
    because it contains candidate data.
    """
    facts = list(inputs.get("TIMELINE_FACTS") or [])
    message = format_review_message(inputs)
    logger.info(
        "[eve-ai] story_review_start model=%s facts=%d chars=%d",
        model,
        len(facts),
        len(message),
    )
    last_error: Exception | None = None
    response_format: dict[str, Any] = STORY_REVIEW_SCHEMA
    for attempt, max_tokens in enumerate(REVIEW_MAX_TOKENS):
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": eve_prompts.STORY_REVIEW_PROMPT},
                    {"role": "user", "content": message},
                ],
                temperature=0.2,
                max_tokens=max_tokens,
                reasoning_effort=None,
                response_format=response_format,
            )
            review = StoryReview.model_validate(eve_ai._json_content(response))
        except Exception as error:  # provider, parse and validation failures alike
            last_error = error
            logger.warning(
                "[eve-ai] story_review_invalid attempt=%d error=%s",
                attempt + 1,
                type(error).__name__,
            )
            response_format = {"type": "json_object"}
            continue
        items = merge_review(facts, review.items)
        logger.info(
            "[eve-ai] story_review_success items=%d pending=%d",
            len(items),
            sum(1 for item in items if item["status"] == "pending"),
        )
        return {"items": items}
    raise ValueError("story reviewer returned no valid result") from last_error


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


def prepared_questions(
    facts: list[dict[str, Any]],
    review: dict[str, Any] | None,
    *,
    skip: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """The questions still open, most important first.

    Timeline facts come from the profile as it is now, so a new resume or
    corrected date shows at once. A fact the last review marked answered or
    declined is left out; one it has not seen yet is open.
    """
    reviewed = {
        str(item.get("id")): item
        for item in (review or {}).get("items") or []
        if isinstance(item, dict)
    }
    open_items: list[dict[str, Any]] = []
    for fact in facts:
        item = reviewed.get(fact["id"], {})
        if item.get("status") in {"answered", "declined"}:
            continue
        open_items.append(
            {
                "id": fact["id"],
                "kind": fact["kind"],
                "observation": _text(item.get("observation")) or fact["observation"],
                "ask": _text(item.get("ask")) or fact["ask"],
                "priority": int(item.get("priority") or 1),
            }
        )
    for item in reviewed.values():
        if item.get("kind") == "own" and item.get("status") == "pending":
            open_items.append(
                {
                    "id": str(item.get("id")),
                    "kind": "own",
                    "observation": _text(item.get("observation")),
                    "ask": _text(item.get("ask")),
                    "priority": int(item.get("priority") or 2),
                }
            )
    open_items = [
        item for item in open_items if item["ask"] and not (skip and skip(item["ask"]))
    ]
    return sorted(open_items, key=lambda item: item["priority"])


def format_prepared_notes(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = [
        "Prepared questions (from your own read of their story; raise each one "
        "during the chat, one per message, in this order):"
    ]
    lines.extend(
        f"- {item['observation']} Ask: {item['ask']}"
        for item in items[:MAX_PREPARED_IN_NOTES]
    )
    return "\n".join(lines)
