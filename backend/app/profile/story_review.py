"""Eve's question plan: what is still missing about a candidate, in one list.

Code finds what the dates alone can prove: time not covered by work or study,
roles that overlap, short roles and no current role. That is arithmetic, so
the model never does it. A planner model then reads the whole resume,
profile, call and chat the way a recruiter would and returns one ordered
list: every timeline fact, every search detail a job search needs (the roles
they want, where and how they want to work, pay and so on), the profile
writer's checks and role gaps worth raising, and anything else a recruiter
would ask. Each is marked pending, answered or declined, so Eve never asks
what the resume, the call or the chat already shows. It runs after every
chat turn, and the chat raises the open items one at a time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.profile import eve_ai, eve_prompts

logger = logging.getLogger(__name__)

GAP_MONTHS = 6
SHORT_ROLE_MONTHS = 12
OVERLAP_MONTHS = 2
MAX_FACTS = 6
MAX_OWN_ITEMS = 4
MAX_CHECK_ITEMS = 2
MAX_ROLE_ITEMS = 2
# Profile details already on Eve's sheet, sent back with a new status.
MAX_PROFILE_ITEMS = 8
MAX_PREPARED_IN_NOTES = 3
REVIEW_MAX_TOKENS = (6000, 8000)
# A stored review with this version is a full question plan; older ones
# covered the story only, and the chat then falls back to its own list.
PLAN_VERSION = 2

# What a job search needs to know: (topic, what it means, a fallback
# question, priority). Topic names match the chat's saved-fact names, so a
# detail saved on the profile is never asked even before the plan reruns.
SEARCH_TOPICS: tuple[tuple[str, str, str, int], ...] = (
    (
        "target roles",
        "the kinds of role or job titles they want next",
        "What kind of role are you hoping to land next?",
        1,
    ),
    (
        "where they are based",
        "the city and country they live in",
        "Which city are you based in right now?",
        1,
    ),
    (
        "work mode",
        "remote, hybrid or on-site",
        "What setup suits you best: remote, hybrid or in the office?",
        1,
    ),
    (
        "work authorization",
        "whether they can work in each country they want to work in that is not "
        "where they live; only matters when they target such a country",
        "Would you need visa sponsorship to work there?",
        2,
    ),
    (
        "why looking now",
        "why they are looking for something new now",
        "What's got you looking for something new right now?",
        2,
    ),
    (
        "wants and deal-breakers",
        "what they want more or less of, and what would rule a role out",
        "What would make a role an instant no for you?",
        3,
    ),
    (
        "availability",
        "when they could start, or their notice period",
        "How soon could you start something new?",
        1,
    ),
    (
        "pay expectation",
        "the pay they are aiming for",
        "What pay are you aiming for in your next role?",
        1,
    ),
    (
        "employment type",
        "full-time, contract, freelance or part-time",
        "Are you after full-time, contract or freelance work?",
        3,
    ),
    (
        "relocation",
        "whether they would move for the right role",
        "Would you move cities for the right role?",
        3,
    ),
    (
        "certifications",
        "certifications or licences they hold beyond the resume",
        "Do you hold any certifications worth adding to your profile?",
        3,
    ),
)
SEARCH_TOPIC_NAMES = tuple(topic for topic, *_rest in SEARCH_TOPICS)


def search_id(topic: str) -> str:
    return f"search:{topic}"


FACT_KINDS = (
    "gap_between_roles",
    "gap_after_education",
    "not_working_now",
    "overlap",
    "short_role",
)
ITEM_KINDS = (*FACT_KINDS, "own", "search", "check", "role", "profile")
ItemKind = Literal[
    "gap_between_roles",
    "gap_after_education",
    "not_working_now",
    "overlap",
    "short_role",
    "own",
    "search",
    "check",
    "role",
    "profile",
]
# "unclear" is a detail heard on the call that the transcript left in doubt:
# Eve checks what she heard instead of asking as if it was never said.
ItemStatus = Literal["pending", "unclear", "answered", "declined"]
OPEN_STATUSES = frozenset({"pending", "unclear"})

_MONTH_NUMBERS = {
    name[:3].lower(): index + 1 for index, name in enumerate(eve_ai._MONTHS)
}
_PRESENT = re.compile(
    r"^(present|current|currently|now|ongoing|till date|to date|today|working)$"
)
_IN_PROGRESS = re.compile(r"\b(pursuing|expected|ongoing|present|current|now)\b")
# The reviewer's own items are about the story, never about dates: code
# works out every gap, overlap and short role, so an own item that does
# date arithmetic (often a "same time" overlap that is a normal handover)
# is dropped.
_DATE_QUESTION = re.compile(
    r"\b(overlap\w*|gaps?|same time|fit(?:ted)? together|concurrent\w*|"
    r"simultaneous\w*|at once|time off|break in|unaccounted|"
    r"missing (?:time|months|years)|timeline|dates? (?:line|match|add)|"
    r"(?:end|start|last|finish|joining|exit) (?:date|day)|"
    r"(?:doing|up to) (?:between|after|before)|"
    r"(?:exact|which|what) (?:month|year)s?)\b",
    re.I,
)
# Pay, the role they want and the like have one question each, the search
# topic's own: an extra question about one would ask the same thing twice.
_SEARCH_QUESTION = re.compile(
    r"\b(?:salary|ctc|lakhs?|lpa|compensation|pay (?:expectation|range|figure)|"
    r"notice period|why (?:are )?you(?:'re)? (?:now )?(?:looking|leaving)|"
    r"(?:are you|you(?:'re| are)) (?:targeting|aiming for)|"
    r"relocat\w*|hybrid|on-?site|work mode|"
    r"right to work|work (?:authori[sz]ation|permit)|visa|sponsorship|"
    r"(?:work|working) (?:abroad|outside|overseas)|"
    r"when (?:could|can|would) you (?:start|join)|"
    r"target (?:title|role|track)|aiming for|"
    r"(?:title|role|track)s? (?:do you want|are you (?:after|looking|targeting)))\b",
    re.I,
)


def is_date_question(item: Any) -> bool:
    """True when an own item asks about dates the code already checked."""
    observation = _text(_field(item, "observation"))
    ask = _text(_field(item, "ask"))
    return bool(_DATE_QUESTION.search(f"{observation} {ask}"))


def repeats_a_search_question(item: Any) -> bool:
    return bool(_SEARCH_QUESTION.search(_text(_field(item, "ask"))))


# An edit they asked for is done, and how they put something in the chat is
# not worth a question of its own.
_ABOUT_THE_CHAT = re.compile(
    r"\b(?:remov(?:e|ed|ing)|delet(?:e|ed|ing)|you (?:first |earlier )?said)\b", re.I
)


def is_about_the_chat(item: Any) -> bool:
    return bool(
        _ABOUT_THE_CHAT.search(
            f"{_text(_field(item, 'observation'))} {_text(_field(item, 'ask'))}"
        )
    )


def _field(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def _fallback_priority(kind: str) -> int:
    return _KIND_PRIORITY.get(kind, 2)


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


_RANGE_SPLIT = re.compile(
    r"\s+(?:to|till|until)\s+|\s*[\u2013\u2014]\s*|\s+-\s+|(?<=\d{4})-(?=\d{4}\b)",
    re.I,
)
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
# How soon after a role ends the next one must start to count as its next
# move, so a short role can be asked about as a move, not a departure.
NEXT_MOVE_MONTHS = 2
_KIND_PRIORITY = {
    "gap_between_roles": 1,
    "gap_after_education": 1,
    "not_working_now": 1,
    "short_role": 2,
    "overlap": 2,
    "own": 2,
    "role": 2,
    "check": 3,
    "search": 3,
}


def _range_parts(value: Any) -> tuple[str, str]:
    """A "start - end" text as its two ends; a single date is the end."""
    text = _text(value)
    if not text:
        return "", ""
    parts = [part.strip() for part in _RANGE_SPLIT.split(text, maxsplit=1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        return parts[0], parts[1]
    return "", text


def _studies(education: Any, today: date) -> list[dict[str, Any]]:
    """Every course of study as a period of time accounted for.

    A study with only a year covers that whole year, so no gap is claimed
    inside it. A study whose start is unknown is never the end of a gap:
    it may have begun right after whatever came before it. Study still in
    progress, or expected to finish later, covers time up to today.
    """
    now = today.year * 12 + today.month
    studies: list[dict[str, Any]] = []
    for entry in education if isinstance(education, list) else []:
        if not isinstance(entry, dict):
            continue
        start_raw = _text(entry.get("start_date") or entry.get("start"))
        end_raw = _text(
            entry.get("end_date") or entry.get("end") or entry.get("graduation_year")
        )
        year_raw = _text(entry.get("year"))
        if not start_raw and not end_raw and year_raw:
            start_raw, end_raw = _range_parts(year_raw)
        everything = " ".join((start_raw, end_raw, year_raw)).lower()
        in_progress = _text(entry.get("status")).lower() == "pursuing" or bool(
            _IN_PROGRESS.search(everything)
        )
        start, start_known = parse_month(start_raw, is_end=False, today=today)
        end, end_known = parse_month(end_raw, is_end=True, today=today)
        if end is None and not in_progress:
            years = [int(year) for year in _YEAR.findall(end_raw or year_raw)]
            if years:
                end, end_known = max(years) * 12 + 12, False
        if start is None and end is None:
            if not in_progress:
                continue
            end = now
        if in_progress or (end is not None and end > now):
            end, end_known, in_progress = now, True, True
        if end is None:
            continue
        open_start = start is None
        if start is None:
            # Only an end: a bare year covers that year, a month only itself.
            start = end - 11 if not end_known else end
        if end < start:
            continue
        credential = _text(entry.get("credential") or entry.get("degree")) or "studies"
        institution = _text(entry.get("institution"))
        studies.append(
            {
                "start": start,
                "end": end,
                "current": in_progress,
                "open_start": open_start,
                "end_known": end_known,
                "is_study": True,
                "credential": credential,
                "org": institution or credential,
                "label": f"{credential} at {institution}"
                if institution
                else credential,
            }
        )
    return studies


def _finished(study: dict[str, Any]) -> str:
    """When a study ended, as precisely as the dates allow."""
    if study["end_known"]:
        return _month_label(study["end"])
    return str(study["end"] // 12 if study["end"] % 12 else study["end"] // 12 - 1)


def _fact_key(kind: str, *names: str) -> str:
    """An id for a date fact that survives a corrected date."""
    parts = [re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") for name in names]
    return f"{kind}:{'>'.join(part[:30] for part in parts)}"


def _gap_fact(
    previous: dict[str, Any], following: dict[str, Any], start: int, end: int
) -> dict[str, Any]:
    months = end - start + 1
    span = f"from {_month_label(start)} to {_month_label(end)} ({_duration(months)})"
    if previous.get("is_study"):
        kind = "gap_after_education"
        following_name = (
            f"starting {following['label']}"
            if following.get("is_study")
            else following["label"]
        )
        observation = (
            f"Finished {previous['credential']} in {_finished(previous)}; nothing "
            f"listed {span} until {following_name}, which started "
            f"{_month_label(following['start'])}."
        )
        before = (
            f"starting your {following['credential']}"
            if following.get("is_study")
            else following["org"]
        )
        ask = (
            f"What did you do after finishing your {previous['credential']}, "
            f"before {before}?"
        )
    else:
        kind = "gap_between_roles"
        if following.get("is_study"):
            observation = (
                f"No work or study listed {span}, between {previous['label']} and "
                f"starting {following['label']}."
            )
            ask = (
                f"What were you up to between {previous['org']} and starting your "
                f"{following['credential']}?"
            )
        else:
            observation = (
                f"No work or study listed {span}, between {previous['label']} and "
                f"{following['label']}."
            )
            ask = (
                f"What were you up to between {previous['org']} and {following['org']}?"
            )
    return {
        "id": f"{kind}:{start}:{end}",
        "key": _fact_key(
            kind,
            previous["credential"] if previous.get("is_study") else previous["org"],
            following["credential"] if following.get("is_study") else following["org"],
        ),
        "kind": kind,
        "anchor": end,
        "observation": observation,
        "ask": ask,
    }


def timeline_facts(
    experience: Any, education: Any = None, *, today: date | None = None
) -> list[dict[str, Any]]:
    """What the dates prove about the story, most important first.

    Work and study are read as one timeline: a gap is time covered by
    neither, whether it falls after studies, between two roles or before
    going back to study. Each fact has a stable id built from its dates, a
    kind, a plain observation and a fallback question used when the
    reviewer is unavailable.
    """
    today = today or date.today()
    now = today.year * 12 + today.month
    roles = _roles(experience, today)
    studies = _studies(education, today)
    periods = sorted(
        [*roles, *studies], key=lambda period: (period["start"], period["end"])
    )
    facts: list[dict[str, Any]] = []

    furthest: int | None = None
    previous: dict[str, Any] | None = None
    for period in periods:
        if (
            previous is not None
            and furthest is not None
            and not period.get("open_start")
        ):
            months = period["start"] - furthest - 1
            if months >= GAP_MONTHS:
                facts.append(
                    _gap_fact(previous, period, furthest + 1, period["start"] - 1)
                )
        if furthest is None or period["end"] > furthest:
            furthest, previous = period["end"], period

    if periods and not any(period["current"] for period in periods):
        last = max(periods, key=lambda period: period["end"])
        since = now - last["end"]
        if since >= GAP_MONTHS:
            if last.get("is_study"):
                observation = (
                    f"Finished {last['credential']} in {_finished(last)}; no role "
                    f"listed since ({_duration(since)})."
                )
                ask = (
                    "What have you been up to since finishing your "
                    f"{last['credential']}?"
                )
            else:
                observation = (
                    f"The last role listed, {last['label']}, ended "
                    f"{_month_label(last['end'])}; no current role "
                    f"({_duration(since)} ago, today is {_month_label(now)})."
                )
                ask = f"What have you been up to since {last['org']}?"
            facts.append(
                {
                    "id": f"not_working_now:{last['end']}",
                    "key": _fact_key("not_working_now", last["org"]),
                    "kind": "not_working_now",
                    "anchor": now,
                    "observation": observation,
                    "ask": ask,
                }
            )

    # Roles that share only their boundary month are one move, not an
    # overlap: someone who leaves in June and starts in June did both.
    for index, first in enumerate(roles):
        for second in roles[index + 1 :]:
            months = min(first["end"], second["end"]) - second["start"] + 1
            if months >= OVERLAP_MONTHS:
                facts.append(
                    {
                        "id": f"overlap:{first['start']}:{second['start']}",
                        "key": _fact_key(
                            "overlap", *sorted((first["org"], second["org"]))
                        ),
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
            following = next(
                (
                    other
                    for other in periods
                    if other is not role
                    and role["end"] - 1
                    <= other["start"]
                    <= role["end"] + NEXT_MOVE_MONTHS
                ),
                None,
            )
            observation = (
                f"{role['label']} lasted {_duration(months)} ({start} to {end})."
            )
            ask = f"What made you move on from {role['org']}?"
            if following is not None:
                observation += (
                    f" Next came {following['label']}, from "
                    f"{_month_label(following['start'])}."
                )
                after = (
                    f"your {following['credential']}"
                    if following.get("is_study")
                    else following["org"]
                )
                ask = f"What led you from {role['org']} to {after}?"
            facts.append(
                {
                    "id": f"short_role:{role['start']}:{role['end']}",
                    "key": _fact_key("short_role", role["org"]),
                    "kind": "short_role",
                    "anchor": role["end"],
                    "observation": observation,
                    "ask": ask,
                }
            )

    # Time without work or study comes first, then the rest, most recent
    # first within each, so a cap never drops a gap for a short role.
    facts.sort(key=lambda fact: (_KIND_PRIORITY[fact["kind"]], -fact["anchor"]))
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
    # The search topic a "search" item covers; empty for every other kind.
    topic: str = Field(default="", max_length=60)
    observation: str = Field(max_length=500)
    ask: str = Field(max_length=300)
    status: ItemStatus
    priority: int = Field(ge=1, le=3)
    # What they said, when answered: the chat keeps it and never asks again.
    answer: str = Field(default="", max_length=600)
    # The words that give the answer, copied from the resume, call or chat.
    quote: str = Field(default="", max_length=1000)
    # The answer is a private matter: only "Personal reason" is kept of it.
    personal: bool = False


class StoryFact(BaseModel):
    """One detail the candidate gave on the call or in the chat."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=600)
    topic: str = Field(default="", max_length=120)
    personal: bool = False
    source: Literal["call", "chat"] = "call"


class StoryReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[StoryItem]
    facts: list[StoryFact] = Field(default_factory=list)


STORY_REVIEW_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "eve_question_plan",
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
                            "kind": {"type": "string", "enum": list(ITEM_KINDS)},
                            "topic": {"type": "string"},
                            "observation": {"type": "string"},
                            "ask": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": [
                                    "pending",
                                    "unclear",
                                    "answered",
                                    "declined",
                                ],
                            },
                            "priority": {"type": "integer", "enum": [1, 2, 3]},
                            "quote": {"type": "string"},
                            "answer": {"type": "string"},
                            "personal": {"type": "boolean"},
                        },
                        "required": [
                            "id",
                            "kind",
                            "topic",
                            "observation",
                            "ask",
                            "status",
                            "priority",
                            "quote",
                            "answer",
                            "personal",
                        ],
                        "additionalProperties": False,
                    },
                },
                "facts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "topic": {"type": "string"},
                            "personal": {"type": "boolean"},
                            "source": {"type": "string", "enum": ["call", "chat"]},
                        },
                        "required": ["text", "topic", "personal", "source"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items", "facts"],
            "additionalProperties": False,
        },
    },
}


def _search_topics_input() -> list[dict[str, str]]:
    return [
        {"id": search_id(topic), "topic": topic, "about": about}
        for topic, about, _ask, _priority in SEARCH_TOPICS
    ]


def format_review_message(inputs: dict[str, Any]) -> str:
    facts = [
        {key: fact[key] for key in ("id", "kind", "observation")}
        for fact in inputs.get("TIMELINE_FACTS") or []
    ]
    profile = inputs.get("PROFILE") or {}
    checks = [
        _text(item.get("ask"))
        for item in inputs.get("WRITER_CHECKS") or []
        if isinstance(item, dict) and _text(item.get("ask"))
    ]
    role_gaps = inputs.get("ROLE_GAPS") or {}
    memory = inputs.get("EVE_MEMORY") or {}
    return (
        f"TODAY:\n{inputs.get('TODAY') or date.today().isoformat()}\n\n"
        f"RESUME:\n{eve_ai._resume_text(inputs.get('RESUME'))}\n\n"
        "PROFILE:\n"
        f"{json.dumps(profile, ensure_ascii=False, default=str) if profile else ''}\n\n"
        f"TIMELINE_FACTS:\n{json.dumps(facts, ensure_ascii=False)}\n\n"
        f"SEARCH_TOPICS:\n{json.dumps(_search_topics_input(), ensure_ascii=False)}\n\n"
        f"WRITER_CHECKS:\n{json.dumps(checks, ensure_ascii=False)}\n\n"
        "ROLE_GAPS:\n"
        f"{json.dumps(role_gaps, ensure_ascii=False, default=str) if role_gaps else ''}"
        "\n\n"
        "EVE_MEMORY:\n"
        f"{json.dumps(memory, ensure_ascii=False) if memory else ''}\n\n"
        f"VOICE_TRANSCRIPT:\n{eve_ai._text(inputs.get('VOICE_TRANSCRIPT'))}\n\n"
        f"CHAT_TRANSCRIPT:\n{eve_ai._text(inputs.get('CHAT_TRANSCRIPT'))}"
    )


PERSONAL_ANSWER = "Personal reason"
# A second lock on private matters, should the model miss one.
PRIVATE_MATTER = re.compile(
    r"\b(?:mother|father|mom|mum|dad|parents?|wife|husband|son|daughter|baby)\b"
    r"|\bpregnan|\bmiscarriage|\bdivorce|\bpassed away\b|\bfuneral\b"
    r"|\b(?:was|is|were|fell|been|got|am) (?:ill|sick)\b|\bmy (?:illness|surgery)\b"
    r"|\b(?:health|medical|family) (?:issue|problem|reason|condition|emergency)"
    r"|\b(?:had|have|having|diagnosed with|recover\w* from|battl\w+) (?:\w+ )?"
    r"(?:cancer|depression|anxiety|covid|surgery|illness)\b",
    re.I,
)


MEDICAL = re.compile(
    r"\b(?:cancer|depress|anxiety|illness|disease|surgery|hospital|treatment|therapy"
    r"|disab|religio|caste|marriage|married)",
    re.I,
)


_YES_OR_NO = re.compile(
    r"\W*(?:(?P<yes>yes|yeah|yep|sure)|(?P<no>no|nope|nah))\b", re.I
)


def plain_yes_or_no(words: str) -> str:
    """The yes or no they opened with, without the reason that followed."""
    found = _YES_OR_NO.match(words)
    return "" if found is None else "Yes" if found["yes"] else "No"


def kept_answer(answer: str, *, kind: str, personal: bool, quote: str = "") -> str:
    """The answer as Eve remembers it, without anything private.

    A search detail given with a private reason keeps its plain part: "no" to
    moving still matters for matching, the reason does not. When the model
    hid such a detail for no reason ("my house is here"), ``quote`` gives it.
    """
    answer = answer.strip()
    if (
        kind == "search"
        and quote
        and answer == PERSONAL_ANSWER
        and not PRIVATE_MATTER.search(quote)
        and not MEDICAL.search(quote)
    ):
        return " ".join(quote.split())
    if kind == "search" and (
        answer == PERSONAL_ANSWER or PRIVATE_MATTER.search(answer)
    ):
        return plain_yes_or_no(quote or answer) or PERSONAL_ANSWER
    if PRIVATE_MATTER.search(answer) or (personal and kind != "search"):
        return PERSONAL_ANSWER
    return answer or (PERSONAL_ANSWER if personal else "")


def quoted(quote: str, source: str) -> bool:
    """Whether the words were really said, ignoring case and punctuation."""

    def plain(value: str) -> str:
        return " ".join(re.findall(r"\w+", value.lower()))

    words = plain(quote)
    return bool(words) and f" {words} " in f" {plain(source)} "


_INAUDIBLE = re.compile(r"[\[(<]\s*(?:inaudible|unclear|unintelligible)", re.I)


# What a model writes when there was no answer after all.
_NO_ANSWER = re.compile(
    r"^\W*(?:(?:not|none|never|no)\s+(?:\w+\s+)?(?:mentioned|answered|addressed|"
    r"specified|given|stated|provided|discussed|asked|known|clear)|unknown|"
    r"(?:did|does|do|has|have)(?:\s+not|n't)\s+(?:\w+\s+)?(?:mention|say|answer|"
    r"specify|state|address|give|gave)\w*|"
    r"unspecified|unclear|n/?a)\b",
    re.I,
)


_UNITS = r"one|two|three|four|five|six|seven|eight|nine"
_AMOUNT = re.compile(
    rf"\d[\d,.]*|\b(?:(?:twen|thir|for|fif|six|seven|eigh|nine)ty(?:[ -](?:{_UNITS}))?|"
    rf"\w*teen|ten|eleven|twelve|{_UNITS})\b",
    re.I,
)


def _clear_amount(item: Any) -> bool:
    """One whole number and nothing cut out: "above eighteen lakhs"."""
    return (
        _text(item.topic) == "pay expectation"
        and not _BRACKETS.search(item.quote)
        and len(_AMOUNT.findall(item.quote)) == 1
    )


MAX_HEARD_CHARS = 80
_BRACKETS = re.compile(r"\W*[\[(<][^\])>]*[\])>]\W*")


# These two are known only from words about them: "senior React roles" says
# nothing about full-time.
_NAMES_IT = {
    "search:employment type": re.compile(
        r"full|part|permanent|contract|freelanc|intern|temp|consult|gig|any|"
        r"either|both",
        re.I,
    ),
    "search:work mode": re.compile(
        r"remote|home|wfh|hybrid|office|site|days|any|flexib|either|both", re.I
    ),
}


def names_it(question_id: str, quote: str) -> bool:
    words = _NAMES_IT.get(question_id)
    return words is None or bool(words.search(quote))


def spoken_by_them(transcript: str) -> str:
    """Only the candidate's own lines of a call or chat transcript."""
    return "\n".join(
        line
        for line in transcript.splitlines()
        if line.startswith(("Caller:", "Candidate:"))
    )


EMPLOYMENT_ID = "search:employment type"


def _says_what_they_want(item: StoryItem, said: str) -> bool:
    """Whether the quote is about its topic; true for topics not checked here.

    A past job marked "Full-time" on the resume is not what they want next.
    """
    if item.kind != "search":
        return True
    question_id = search_id(_text(item.topic) or item.id.removeprefix("search:"))
    if question_id == EMPLOYMENT_ID and not quoted(item.quote, said):
        return False
    return names_it(question_id, item.quote)


def ground_answers(items: list[StoryItem], inputs: dict[str, Any]) -> None:
    """Keep an answer only with words that really give it.

    A question the planner ticked without the candidate's own words, or a
    line of the resume, stays open. Words the recording did not catch are
    checked with the candidate.
    """
    said = "\n".join(
        spoken_by_them(eve_ai._text(inputs.get(key)))
        for key in ("VOICE_TRANSCRIPT", "CHAT_TRANSCRIPT")
    )
    source = "\n".join(
        [
            eve_ai._resume_text(inputs.get("RESUME")),
            json.dumps(inputs.get("PROFILE") or {}, ensure_ascii=False, default=str),
            said,
        ]
    )
    for item in items:
        if item.status in {"answered", "declined"} and (
            not quoted(item.quote, source) or _NO_ANSWER.search(item.answer)
        ):
            item.status, item.answer, item.personal = "pending", "", False
        elif item.status == "answered" and not _says_what_they_want(item, said):
            item.status, item.answer, item.personal = "pending", "", False
        elif item.status == "answered" and _INAUDIBLE.search(item.quote):
            item.status = "unclear"
        if item.status == "unclear":
            if PRIVATE_MATTER.search(item.quote) and quoted(item.quote, said):
                # Told, however badly recorded: never dug into.
                item.status, item.personal = "answered", True
                continue
            private = item.personal or item.answer.strip() == PERSONAL_ANSWER
            if private or (item.kind != "search" and not quoted(item.quote, said)):
                # Not their words, so there is nothing to say back to them.
                item.status, item.answer, item.personal = "pending", "", False
                continue
            if _clear_amount(item):
                item.status = "answered"
                item.answer = item.answer.strip() or item.quote.strip()
                continue
            # Eve says back what was heard, not the planner's guess at it.
            heard = " ".join(_BRACKETS.sub(" ... ", item.quote).split())
            if len(heard) <= MAX_HEARD_CHARS:
                item.answer = heard


def _plain_observation(item: StoryItem) -> str:
    seen = item.observation.strip()
    return "" if PRIVATE_MATTER.search(seen) else seen


def _entry(item: StoryItem, **overrides: Any) -> dict[str, Any]:
    answer = kept_answer(
        item.answer, kind=item.kind, personal=item.personal, quote=item.quote
    )
    entry = {
        "id": item.id,
        "kind": item.kind,
        "topic": "",
        "observation": _plain_observation(item),
        "ask": item.ask.strip(),
        "status": item.status,
        "priority": item.priority,
        **({"answer": answer} if answer else {}),
        # Only for ``drop_wrong_answers``, which takes it off again.
        **({"quote": item.quote} if item.status == "answered" else {}),
    }
    entry.update(overrides)
    return entry


def merge_review(
    facts: list[dict[str, Any]], items: list[StoryItem]
) -> list[dict[str, Any]]:
    """The whole question plan, in the planner's order.

    Every timeline fact and every search topic is on it, even one the
    planner left out: code found the fact, and a topic nobody has judged is
    still open. The planner's own items, its picks from the writer's checks
    and from the role gaps are kept up to a cap, never one about dates.
    """
    facts_by_id = {fact["id"]: fact for fact in facts}

    def key_of(fact: dict[str, Any]) -> dict[str, str]:
        return {"key": fact["key"]} if fact.get("key") else {}

    topics = {topic: (ask, priority) for topic, _about, ask, priority in SEARCH_TOPICS}
    caps = {
        "own": MAX_OWN_ITEMS,
        "check": MAX_CHECK_ITEMS,
        "role": MAX_ROLE_ITEMS,
        "profile": MAX_PROFILE_ITEMS,
    }
    counts = dict.fromkeys(caps, 0)
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        fact = facts_by_id.get(item.id)
        if fact is not None:
            if item.kind != fact["kind"] or item.id in seen:
                continue
            merged.append(
                _entry(
                    item,
                    observation=_plain_observation(item) or fact["observation"],
                    ask=item.ask.strip() or fact["ask"],
                    **key_of(fact),
                )
            )
            seen.add(item.id)
            continue
        if item.kind == "search":
            topic = _text(item.topic) or item.id.removeprefix("search:")
            if topic not in topics or search_id(topic) in seen:
                continue
            merged.append(
                _entry(
                    item,
                    id=search_id(topic),
                    topic=topic,
                    ask=item.ask.strip() or topics[topic][0],
                )
            )
            seen.add(search_id(topic))
            continue
        if (
            item.kind in caps
            and (item.kind != "profile" or item.id.startswith("profile:"))
            and counts[item.kind] < caps[item.kind]
            and item.id not in seen
            and item.id not in facts_by_id
            and not item.id.startswith("search:")
            and item.observation.strip()
            and item.ask.strip()
            and not is_date_question(item)
            and not repeats_a_search_question(item)
            and not is_about_the_chat(item)
        ):
            merged.append(_entry(item))
            counts[item.kind] += 1
            seen.add(item.id)
    for fact in facts:
        if fact["id"] not in seen:
            merged.append(
                {
                    "id": fact["id"],
                    "kind": fact["kind"],
                    "topic": "",
                    "observation": fact["observation"],
                    "ask": fact["ask"],
                    "status": "pending",
                    "priority": _fallback_priority(fact["kind"]),
                    **key_of(fact),
                }
            )
    for topic, about, ask, priority in SEARCH_TOPICS:
        if search_id(topic) not in seen:
            merged.append(
                {
                    "id": search_id(topic),
                    "kind": "search",
                    "topic": topic,
                    "observation": f"Not known yet: {about}.",
                    "ask": ask,
                    "status": "pending",
                    "priority": priority,
                }
            )
    for order, entry in enumerate(merged):
        entry["order"] = order
    return merged


class FoundAnswer(BaseModel):
    id: str = Field(max_length=120)
    quote: str = Field(max_length=1000)
    answer: str = Field(max_length=600)
    personal: bool = False


class FoundAnswers(BaseModel):
    answers: list[FoundAnswer] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _tolerate(cls, value: Any) -> Any:
        """One odd entry never costs the answers beside it."""
        rows = value.get("answers") if isinstance(value, dict) else None
        found = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not row.get("id") or not row.get("quote"):
                continue
            quote = str(row["quote"])
            found.append(
                {
                    "id": str(row["id"])[:120],
                    "quote": quote[:1000],
                    "answer": str(row.get("answer") or quote)[:600],
                    "personal": row.get("personal") in (True, "true"),
                }
            )
        return {"answers": found}


async def tick_missed_answers(
    client: Any, model: str, plan: dict[str, Any], transcript: str
) -> bool:
    """Close plan items the candidate already answered but the planner left open.

    One reading that writes the whole plan misses answers given in passing. A
    second one, with nothing to do but look for them, finds them. An answer
    counts only with words the candidate really said. False when it could not
    be done: the plan is then as it was, and the call has to be read again.
    """
    pending = {
        item["id"]: item for item in plan["items"] if item["status"] == "pending"
    }
    spoken = spoken_by_them(transcript)
    if not pending or not spoken:
        return True
    about = {topic: meaning for topic, meaning, _ask, _priority in SEARCH_TOPICS}
    questions = [
        {
            "id": item["id"],
            # A search question is judged by its topic: the planner may have
            # worded it to ask for more than the search needs.
            **(
                {"about": about[item["topic"]]}
                if item["topic"] in about
                else {"about": item["observation"], "ask": item["ask"]}
            ),
        }
        for item in pending.values()
    ]
    found: FoundAnswers | None = None
    for attempt in range(2):
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": eve_prompts.ANSWER_CHECK_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"QUESTIONS": questions, "TRANSCRIPT": transcript},
                            ensure_ascii=False,
                        ),
                    },
                ],
                temperature=0,
                max_tokens=3000,
                reasoning_effort=None,
                response_format={"type": "json_object"},
            )
            found = FoundAnswers.model_validate(eve_ai._json_content(response))
            break
        except Exception as error:  # provider, parse and validation failures alike
            logger.warning(
                "[eve-ai] answer_check_failed attempt=%d error=%s",
                attempt + 1,
                type(error).__name__,
            )
    if found is None:
        return False
    for answer in found.answers:
        item = pending.get(answer.id)
        if (
            item is None
            or not quoted(answer.quote, spoken)
            or _INAUDIBLE.search(answer.quote)
            or _NO_ANSWER.search(answer.answer)
            or not names_it(answer.id, answer.quote)
        ):
            continue
        item["status"] = "answered"
        item["answer"] = kept_answer(
            answer.answer,
            kind=item["kind"],
            personal=answer.personal,
            quote=answer.quote,
        )
        item["quote"] = answer.quote
    return True


class AnswerCheck(BaseModel):
    id: str
    answers: bool = True


class AnswerChecks(BaseModel):
    checks: list[AnswerCheck] = Field(default_factory=list)


def _line_before(quote: str, transcript: str) -> str:
    """What was asked just before these words, so a short answer makes sense."""
    lines = [line for line in transcript.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        if quoted(quote, line):
            return lines[index - 1] if index else ""
    return ""


async def drop_wrong_answers(
    client: Any, model: str, plan: dict[str, Any], transcript: str
) -> None:
    """Reopen questions whose quoted words answer something else.

    Real words are not enough: "thirty days notice" says nothing about a gap,
    and a question ticked by mistake would never be asked. Best-effort: on
    failure the plan stays as it is.
    """
    about = {topic: meaning for topic, meaning, _ask, _priority in SEARCH_TOPICS}
    ticked = {
        item["id"]: item
        for item in plan["items"]
        if item["status"] == "answered" and item.get("quote")
    }
    pairs = [
        {
            "id": item["id"],
            "wants_to_know": about.get(item["topic"]) or item["ask"],
            "said_before": _line_before(item["quote"], transcript),
            "words": item["quote"],
        }
        for item in ticked.values()
    ]
    for item in plan["items"]:
        item.pop("quote", None)
    wrong = await _wrong_answers(client, model, pairs)
    # Asking again for something they said is worse than a missed question, so
    # one "no" is not enough: each is checked once more on its own.
    second = await asyncio.gather(
        *(
            _wrong_answers(client, model, [pair])
            for pair in pairs
            if pair["id"] in wrong
        )
    )
    for question_id in set().union(*second):
        item = ticked[question_id]
        item["status"] = "pending"
        item.pop("answer", None)


async def _wrong_answers(
    client: Any, model: str, pairs: list[dict[str, Any]]
) -> set[str]:
    """The ids whose words answer something else; none when the check fails."""
    if not pairs:
        return set()
    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": eve_prompts.ANSWER_PROOF_PROMPT},
                {"role": "user", "content": json.dumps(pairs, ensure_ascii=False)},
            ],
            temperature=0,
            max_tokens=3000,
            reasoning_effort=None,
            response_format={"type": "json_object"},
        )
        result = AnswerChecks.model_validate(eve_ai._json_content(response))
    except Exception as error:  # provider, parse and validation failures alike
        logger.warning("[eve-ai] answer_proof_failed error=%s", type(error).__name__)
        return set()
    known = {pair["id"] for pair in pairs}
    return {check.id for check in result.checks if not check.answers} & known


async def run_story_review(
    client: Any, model: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Run the question planner; raise if it gives no valid result.

    Callers keep the last good plan on failure. Raw output is never logged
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
    prompt = eve_prompts.STORY_REVIEW_PROMPT
    for attempt, max_tokens in enumerate(REVIEW_MAX_TOKENS):
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": message},
                ],
                temperature=0.2,
                max_tokens=max_tokens,
                reasoning_effort=None,
                response_format=response_format,
            )
            review = StoryReview.model_validate(eve_ai._json_content(response))
            ground_answers(review.items, inputs)
        except Exception as error:  # provider, parse and validation failures alike
            last_error = error
            logger.warning(
                "[eve-ai] story_review_invalid attempt=%d error=%s",
                attempt + 1,
                type(error).__name__,
            )
            response_format = {"type": "json_object"}
            prompt = eve_prompts.STORY_REVIEW_PROMPT + eve_ai.shape_in_words(
                STORY_REVIEW_SCHEMA
            )
            continue
        items = merge_review(facts, review.items)
        logger.info(
            "[eve-ai] story_review_success items=%d pending=%d",
            len(items),
            sum(1 for item in items if item["status"] == "pending"),
        )
        return {
            "version": PLAN_VERSION,
            "items": items,
            "facts": [fact.model_dump() for fact in review.facts],
        }
    raise ValueError("story reviewer returned no valid result") from last_error


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


def is_plan(review: dict[str, Any] | None) -> bool:
    """True for a question plan; an older story review covers the story only."""
    return isinstance(review, dict) and review.get("version") == PLAN_VERSION


def prepared_questions(
    facts: list[dict[str, Any]],
    review: dict[str, Any] | None,
    *,
    skip: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """The questions still open, in the order Eve should raise them.

    Timeline facts come from the profile as it is now, so a new resume or
    corrected date shows at once. A fact the last plan marked answered or
    declined is left out; one it has not seen yet is open. A question plan
    adds its search, check and role items; an older story review only its
    own items.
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
                "topic": "",
                "observation": _text(item.get("observation")) or fact["observation"],
                "ask": _text(item.get("ask")) or fact["ask"],
                "priority": int(
                    item.get("priority") or _fallback_priority(fact["kind"])
                ),
                "order": int(item.get("order", -1)),
            }
        )
    kinds = {"own", "search", "check", "role"} if is_plan(review) else {"own"}
    for item in reviewed.values():
        kind = item.get("kind")
        if (
            kind in kinds
            and item.get("status") in OPEN_STATUSES
            and not (kind in {"own", "check"} and is_date_question(item))
        ):
            open_items.append(
                {
                    "id": str(item.get("id")),
                    "kind": str(kind),
                    "topic": _text(item.get("topic")),
                    "observation": _text(item.get("observation")),
                    "ask": _text(item.get("ask")),
                    "priority": int(item.get("priority") or _fallback_priority(kind)),
                    "order": int(item.get("order", len(reviewed))),
                }
            )
    open_items = [
        item for item in open_items if item["ask"] and not (skip and skip(item["ask"]))
    ]
    return sorted(open_items, key=lambda item: (item["priority"], item["order"]))


def format_prepared_notes(items: list[dict[str, Any]], *, plan: bool = False) -> str:
    if not items:
        return ""
    heading = (
        "Your question plan (worked out from everything about them: the resume, "
        "the call, the profile and this whole chat; these are the only things "
        "still missing. Raise them one per message, in this order, after you "
        "respond to what they said):"
        if plan
        else "Prepared questions (from your own read of their story; raise each "
        "one during the chat, one per message, in this order):"
    )
    lines = [heading]
    lines.extend(
        f"- {item['observation']} Ask: {item['ask']}"
        for item in items[:MAX_PREPARED_IN_NOTES]
    )
    return "\n".join(lines)
