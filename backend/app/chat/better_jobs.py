"""'Show me better jobs': a fresh set of matches, chosen with the candidate.

When the candidate asks for better or other jobs, or says their matches are
poor, Eve works it out with them before she searches:

1. Ask: what is not working with the current ones (the role, the level, the
   location, the pay or the companies)? If the request already says why
   ("better jobs, these are all too junior"), she skips to 2.
2. Propose: the answer becomes concrete changes and Eve says them back
   ("I'll add Pune to your locations and leave out junior roles, then look
   for matches you haven't seen yet. Shall I go ahead?"). Nothing changes
   until the candidate says yes.
   * Lasting preferences (locations, work mode, pay, target roles,
     industries) are edited through the normal chat edit pipeline, so they
     show on the profile and can be undone.
   * Dislikes about the jobs themselves (a company, a technology or title
     word, an industry, too junior or too senior) become search notes
     (``app.jobs.search_notes``). They last until the candidate asks for them
     back ("show jobs at TCS again").
   A vague answer gets one more question; if it is still vague, or they say
   they just want other jobs, Eve searches with their current preferences.
3. Search: strict matches they have not seen yet, with the changes applied.
   * Found: the new matches go into New jobs, the ones they had seen move to
     Earlier matches (not recommended again for 30 days), and Eve says what
     she changed.
   * None: Eve offers to widen the search in one or two concrete ways where
     openings exist (another city, remote roles). Nothing changes unless the
     candidate agrees.
   * Still none, or they decline: Eve promises to keep looking and, once new
     matches arrive, says so the next time they open the dashboard.

Every reply here is fixed wording with a clear next step, like the first
message; only reading the candidate's answer uses the LLM.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from app.chat import eve_v3
from app.jobs import search_notes

logger = logging.getLogger(__name__)

ASK_KIND = "better_jobs_ask"
CONFIRM_KIND = "better_jobs_confirm"
OFFER_KIND = "better_jobs_offer"
WAIT_KIND = "better_jobs_wait"
NEW_MATCHES_KIND = "new_matches"
# The chat request waits this long for the search; past it, the search keeps
# running and New jobs updates when it finishes.
SEARCH_TIMEOUT_SECONDS = 40.0
# A widening is only offered where at least this many openings exist.
MIN_WIDEN_OPENINGS = 3
# Eve asks what is off at most this many times before she searches anyway.
MAX_ASKS = 2
MAX_LIST_ITEMS = 4

_JOBS = r"(?:jobs?|matches|openings|recommendations|roles|job options)"
_VERBS = (
    r"(?:show|find|get|give|send|bring|need|want|any|see|recommend|suggest"
    r"|look(?:ing)?\s+for|search(?:\s+for)?|pull|fetch|got|have)"
)
_BETTER_JOBS = (
    re.compile(
        rf"\b{_VERBS}\b[^.?!]{{0,30}}"
        r"\b(?:better|more|other|different|fresh|new|alternative|stronger"
        rf"|more\s+relevant|more\s+suitable)\s+{_JOBS}\b",
        re.I,
    ),
    re.compile(
        r"^\s*(?:some\s+)?(?:better|other|different|fresh)\s+"
        rf"{_JOBS}\b",
        re.I,
    ),
    re.compile(
        rf"\b{_JOBS}\s+(?:that\s+are\s+)?(?:better|other)\s+than\s+"
        r"(?:these|this|those|the\s+(?:current|ones?|present))",
        re.I,
    ),
    re.compile(
        r"\b(?:don'?t|do\s+not)\s+(?:like|want|fancy|care\s+for)\s+(?:any\s+of\s+)?"
        rf"(?:these|the|my|current|those)\s+(?:current\s+)?{_JOBS}\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:these|the|current|my|your|all)\s+{_JOBS}\b[^.?!]{{0,40}}"
        r"\b(?:bad|poor|terrible|awful|useless|irrelevant|wrong|off\b|too\s+\w+"
        r"|not\s+(?:good|great|relevant|right|suitable|matching|for\s+me|what\s+i)"
        r"|don'?t\s+(?:fit|suit|match|like)|aren'?t\s+(?:good|great|relevant|right))",
        re.I,
    ),
)
_DECLINE = re.compile(
    r"^\s*(?:no|nope|nah|not really|no thanks|no thank you|not now|maybe later"
    r"|i'?ll wait|i will wait|let'?s wait|leave it"
    r"|keep (?:it|them) as (?:is|they are))\b",
    re.I,
)
_ACCEPT = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|ya|sure|ok(?:ay)?|please|do it|go ahead|both"
    r"|fine|sounds good|why not|let'?s do it|widen it|absolutely|definitely"
    r"|correct|right|perfect|great)\b",
    re.I,
)
# A yes or no to a proposal is short; longer replies are read as a new answer.
_SHORT_REPLY_WORDS = 6
# "also leave out TCS" adds to Eve's proposal instead of replacing it.
_ADDING = re.compile(r"\b(?:also|too|as well|plus|and)\b", re.I)
# Words that say why the jobs are wrong, so the request is worth reading.
_REASON_HINT = re.compile(
    r"\b(?:because|since|too|only|not|no|don'?t|without|instead|but|in|at|near"
    r"|remote|hybrid|on-?site|office|salary|pay|paying|lpa|ctc|package|junior"
    r"|senior|level|startups?|company|companies|industry|domain)\b",
    re.I,
)
# A question about something else, while Eve waits for an answer.
_QUESTION_START = re.compile(
    r"^\s*(?:what|how|why|when|who|which|where|can you|could you|will you"
    r"|would you|do|does|did|is|are|should)\b",
    re.I,
)
_SEARCH_WORDS = re.compile(
    r"\b(?:jobs?|roles?|matches|openings|remote|hybrid|on-?site|office|salary"
    r"|pay|ctc|lpa|package|city|location|company|companies|startups?|senior"
    r"|junior|level|industry|title|skills?)\b",
    re.I,
)

ASK_TEMPLATES = (
    "Sure, I can look again. What's not working with the current ones: the "
    "kind of role, the level, the location, the pay or the companies?",
    "Happy to find you better ones. What feels off about these: the kind of "
    "role, the level, the city, the pay or the companies?",
)
CLARIFY_TEXT = (
    "Could you tell me a bit more? For example, are they too junior, in the "
    "wrong city, paying too little, or at companies you'd rather avoid?"
)
CONFIRM_TEMPLATES = (
    "Got it. I'll {changes}, then look for matches you haven't seen yet. "
    "Shall I go ahead?",
    "Okay, so I'll {changes}, and then search again, leaving out the jobs "
    "you've already seen. Shall I go ahead?",
)
CONFIRM_DECLINED_TEXT = (
    "No problem, I haven't changed anything. What would you like me to change instead?"
)
RESTORED_TEXT = (
    "Done, {labels} can show up in your matches again. Shall I look for new "
    "matches now?"
)
NOTES_SAVE_FAILED_TEXT = (
    "I couldn't save that just now, so I haven't searched yet. Shall I try again?"
)
# {count} is "3 new matches" or "1 new match"; {they_are} and {them} agree.
FOUND_TEMPLATES = (
    "I've found {count} you haven't seen yet, and {they_are} now in your New "
    "jobs tab. Your earlier matches are saved under Earlier matches. Want me "
    "to walk you through {them}?",
    "I've pulled {count} you haven't seen before into your New jobs tab. The "
    "earlier ones are still there for you under Earlier matches. Shall we "
    "look at {them} together?",
)
CHANGED_FOUND_TEXT = (
    "Done, I've {done}. I found {count}, and {they_are} in your New jobs tab "
    "now, with the earlier ones under Earlier matches. Want me to walk you "
    "through {them}?"
)
OFFER_TEMPLATES = (
    "There aren't any new matches for your current preferences right now. "
    "If you're open to {options}, I can widen your search. Want me to do that?",
    "I couldn't find new matches for your current preferences just now. I "
    "do see openings if you're open to {options}. Shall I widen your search?",
)
WAIT_TEXT = (
    "I'll keep looking. New openings come in four times a day, and I'll let "
    "you know here as soon as stronger matches arrive. Meanwhile, is there "
    "anything you'd like to change in your preferences?"
)
NONE_TEXT = "There aren't any new matches for your current preferences right now."
DECLINE_TEXT = "No problem, your preferences stay as they are."
PENDING_TEXT = (
    "I'm pulling a fresh set of matches for you, leaving out the ones you've "
    "already seen. It takes a minute or two, and I'll tell you here as soon "
    "as it's done. Is there anything else you'd like me to look out for?"
)
# A search that finished after Eve's reply: what it found, said in the chat.
LATE_FOUND_TEXT = (
    "Your fresh search is done: I found {count}, and {they_are} in your New "
    "jobs tab now. The ones you'd already seen moved to Earlier matches. "
    "Want me to walk you through {them}?"
)
LATE_NONE_TEXT = (
    "Your fresh search is done, but there aren't any new matches for your "
    "current preferences right now, so your current matches stay in New jobs. "
    "I'll keep looking and tell you here when stronger ones arrive. Would you "
    "like to widen anything, like another city or remote roles?"
)
LATE_FAILED_TEXT = (
    "Your fresh search didn't finish this time, so your current matches stay "
    "in New jobs. Ask me again in a few minutes and I'll run it again."
)
ALREADY_SET_TEXT = (
    "{items} {is_are} already in your preferences, so nothing to change there. "
)
BUSY_TEXT = (
    "I'm already updating your matches right now, so give it a minute and "
    "check your New jobs tab. Is there anything else you'd like me to look "
    "out for?"
)
FAILED_TEXT = (
    "I couldn't run a fresh search just now. Please try again in a few "
    "minutes. Is there anything else you'd like me to look out for?"
)
WIDENED_FOUND_TEXT = (
    "Done, I've widened your search to include {options}. I found {count}, "
    "and {they_are} in your New jobs tab now. Want me to walk you through {them}?"
)
WIDENED_NONE_TEXT = (
    "I've widened your search to include {options}, but there aren't any new "
    "matches just yet."
)
EDIT_FAILED_TEXT = (
    "I couldn't update your preferences just now. Could you tell me which "
    "you'd like to add: {options}?"
)
CHANGE_FAILED_TEXT = (
    "I couldn't update your preferences just now, so I haven't searched yet. "
    "Shall I try again?"
)
NEW_MATCHES_TEMPLATES = (
    "Good news! Since we last spoke, I've found {count} for you. You'll find "
    "{them} in your New jobs tab. Want me to walk you through {them}?",
    "Your search paid off: I've found {count} since we last spoke, and "
    "{they_are} in your New jobs tab. Shall we look at {them} together?",
)

PARSE_PROMPT = """You read why a job seeker is unhappy with the jobs they were shown and turn it into search changes. Reply with one JSON object only, with exactly these keys:
{"locations": [], "work_mode": null, "min_salary": null, "add_roles": [], "add_industries": [], "avoid_companies": [], "avoid_keywords": [], "avoid_industries": [], "level": null, "just_search": false}
- locations: cities or regions they want jobs in.
- work_mode: "remote", "hybrid" or "onsite", only when they say they want that way of working.
- min_salary: the lowest pay they want, written as they wrote it, such as "12 LPA" or "80,000 a month".
- add_roles: job titles they want to be shown. add_industries: industries they want.
- avoid_companies: companies they do not want, by name. When they point at their current matches ("the ones at that bank"), copy the name from current_matches.
- avoid_keywords: a technology, skill or title word the unwanted jobs share, such as "Java", "sales" or "support". Only when they say they do not want it.
- avoid_industries: industries they do not want.
- level: "more_senior" when the jobs are too junior or too basic for them, "more_junior" when the jobs are too senior.
- just_search: true when they have no specific complaint and only want other jobs.
Use only what the message says; never guess. Leave a key empty when the message does not say it. Leave out anything their preferences already have."""  # noqa: E501

_WORK_MODES = {"remote": "remote", "hybrid": "hybrid", "onsite": "on-site"}


# Searches still running after their chat reply was sent.
_running: set[asyncio.Future[Any]] = set()


@dataclass
class TurnResult:
    """Eve's reply for this turn and what to store with it."""

    reply: str
    fields: dict[str, Any] = field(default_factory=dict)
    # "done" when New jobs changed, "pending" while a search still runs.
    jobs_refresh: str | None = None
    profile_edits: Any = None


# "Where can I see new jobs?" asks where the New jobs tab is, not for a search.
_WHERE_QUESTION = re.compile(r"\bwhere\b", re.I)


def asks_for_better_jobs(message: str) -> bool:
    if _WHERE_QUESTION.search(message or ""):
        return False
    return any(pattern.search(message or "") for pattern in _BETTER_JOBS)


def count_words(count: int) -> dict[str, str]:
    """Wording that agrees with the number of new matches."""
    if count == 1:
        return {"count": "1 new match", "they_are": "it's", "them": "it"}
    return {"count": f"{count} new matches", "they_are": "they're", "them": "them"}


def _options_phrase(options: list[dict[str, str]]) -> str:
    return " or ".join(option["phrase"] for option in options)


def _and_phrase(options: list[dict[str, str]]) -> str:
    return " and ".join(option["phrase"] for option in options)


def and_join(items: list[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    items = [item for item in items if item]
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


Options = list[dict[str, str]]


def offer_choice(message: str, options: Options) -> Options | None:
    """The options the candidate accepted ([] = declined), or None if unrelated."""
    text_value = (message or "").strip()
    lowered = text_value.lower()
    named = [option for option in options if option["label"].lower() in lowered]
    if _DECLINE.match(text_value) and not named:
        return []
    if named:
        return named
    if _ACCEPT.match(text_value):
        return list(options)
    return None


def _last_assistant(session_messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Eve's last message; the candidate's answer may already be saved after it."""
    for item in reversed(session_messages or []):
        if isinstance(item, dict) and item.get("role") == "user":
            continue
        return item if isinstance(item, dict) else {}
    return {}


def pending_offer(session_messages: list[dict[str, Any]]) -> Options | None:
    """The widening options of Eve's last message, if it offered any."""
    last = _last_assistant(session_messages)
    if last.get("kind") != OFFER_KIND:
        return None
    offer = last.get("offer")
    return offer if isinstance(offer, list) and offer else None


def answers_offer(message: str, session_messages: list[dict[str, Any]]) -> bool:
    """True when this message says yes or no to Eve's offer to widen the search."""
    offer = pending_offer(session_messages)
    return offer is not None and offer_choice(message, offer) is not None


def pending_step(session_messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Eve's last message, when it asked what is off or proposed changes."""
    last = _last_assistant(session_messages)
    return last if last.get("kind") in {ASK_KIND, CONFIRM_KIND} else None


def _unrelated(message: str) -> bool:
    """A question about something else, not an answer to Eve's question."""
    text_value = (message or "").strip()
    return (
        text_value.endswith("?")
        and bool(_QUESTION_START.match(text_value))
        and not _SEARCH_WORDS.search(text_value)
    )


def _short(message: str) -> bool:
    return len((message or "").split()) <= _SHORT_REPLY_WORDS


def owns_turn(
    message: str,
    session_messages: list[dict[str, Any]],
    raw: dict[str, Any] | None = None,
) -> bool:
    """True when this message belongs to the better-jobs flow.

    Such a message must not also run as a chat edit: what it asks to change
    is only applied once the candidate says yes to Eve's proposal.
    """
    if asks_for_better_jobs(message) or answers_offer(message, session_messages):
        return True
    if search_notes.to_restore(message, search_notes.from_raw(raw or {})):
        return True
    return pending_step(session_messages) is not None and not _unrelated(message)


def context_note(raw: dict[str, Any] | None) -> str:
    """Tells Eve what the candidate asked her to leave out of their matches."""
    notes = search_notes.from_raw(raw or {})
    if not notes:
        return ""
    labels = and_join([search_notes.label(note) for note in notes])
    return (
        f"\n\nSearch notes: at the candidate's request, their matches leave out "
        f"{labels}. If they ask about it, say so, and that they can bring any of "
        'these back by telling you, for example "show them again".'
    )


# ---------------------------------------------------------------------------
# Reading the candidate's answer
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    """What Eve proposes to change before she searches again.

    ``edits`` are preference edits for the chat edit pipeline, each with the
    words for Eve's proposal (``label``) and for her reply once it is done
    (``done``). ``notes`` are new search notes.
    """

    edits: list[dict[str, str]] = field(default_factory=list)
    notes: list[dict[str, str]] = field(default_factory=list)
    just_search: bool = False

    @property
    def changes(self) -> bool:
        return bool(self.edits or self.notes)

    def labels(self) -> list[str]:
        labels = [edit["label"] for edit in self.edits]
        if self.notes:
            labels.append(
                "leave out "
                + and_join([search_notes.label(note) for note in self.notes])
            )
        return labels

    def done(self) -> str:
        done = [edit["done"] for edit in self.edits]
        if self.notes:
            done.append(
                "left out "
                + and_join([search_notes.label(note) for note in self.notes])
            )
        return and_join(done)

    def merged(self, other: Plan) -> Plan:
        edits = {edit["edit"]: edit for edit in [*self.edits, *other.edits]}
        return Plan(
            list(edits.values()),
            search_notes.merge(self.notes, other.notes),
            other.just_search,
        )

    def to_fields(self) -> dict[str, Any]:
        return {"edits": self.edits, "notes": self.notes}

    @classmethod
    def from_fields(cls, value: Any) -> Plan:
        value = value if isinstance(value, dict) else {}
        edits = [
            {key: str(edit.get(key) or "") for key in ("label", "done", "edit")}
            for edit in value.get("edits") or []
            if isinstance(edit, dict) and edit.get("edit")
        ]
        return cls(edits, search_notes.normalize(value.get("notes")))


def _clean_list(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        item = " ".join(item.split()).strip(" .,;")[: search_notes.MAX_VALUE_CHARS]
        if item and item.casefold() not in {seen.casefold() for seen in cleaned}:
            cleaned.append(item)
    return cleaned[:MAX_LIST_ITEMS]


def _pref_values(preferences: dict[str, Any], key: str) -> set[str]:
    value = preferences.get(key)
    items = value if isinstance(value, list) else [value] if value else []
    return {str(item).strip().casefold() for item in items if str(item).strip()}


def _new_items(items: list[str], preferences: dict[str, Any], key: str) -> list[str]:
    known = _pref_values(preferences, key)
    return [item for item in items if item.casefold() not in known]


def plan_from_payload(payload: Any, preferences: dict[str, Any]) -> Plan:
    """The changes in the LLM's reading, keeping only valid, new values."""
    payload = payload if isinstance(payload, dict) else {}
    plan = Plan(just_search=payload.get("just_search") is True)
    locations = _new_items(
        _clean_list(payload.get("locations")), preferences, "preferred_locations"
    )
    if locations:
        names = and_join(locations)
        places = "locations" if len(locations) > 1 else "location"
        plan.edits.append(
            {
                "label": f"add {names} to your preferred locations",
                "done": f"added {names} to your preferred locations",
                "edit": f"Add {names} to my preferred {places}.",
            }
        )
    mode = _WORK_MODES.get(str(payload.get("work_mode") or "").strip().lower())
    current_mode = str(preferences.get("remote_preference") or "").casefold()
    if mode and mode.replace("-", "") not in current_mode.replace("-", ""):
        plan.edits.append(
            {
                "label": f"look for {mode} roles",
                "done": f"set your work mode to {mode}",
                "edit": f"I want {mode} roles, so please set my work mode to {mode}.",
            }
        )
    salary = _clean_list(payload.get("min_salary"))[:1]
    if (
        salary
        and salary[0].casefold()
        != str(preferences.get("expected_salary") or "").strip().casefold()
    ):
        plan.edits.append(
            {
                "label": f"look for roles paying at least {salary[0]}",
                "done": f"set your expected pay to {salary[0]}",
                "edit": f"Set my expected salary to {salary[0]}.",
            }
        )
    roles = _new_items(
        _clean_list(payload.get("add_roles")), preferences, "preferred_roles"
    )
    if roles:
        names = and_join(roles)
        plan.edits.append(
            {
                "label": f"add {names} to your target roles",
                "done": f"added {names} to your target roles",
                "edit": f"Add {names} to my target roles.",
            }
        )
    industries = _new_items(
        _clean_list(payload.get("add_industries")), preferences, "preferred_industries"
    )
    if industries:
        names = and_join(industries)
        plan.edits.append(
            {
                "label": f"add {names} to your preferred industries",
                "done": f"added {names} to your preferred industries",
                "edit": f"Add {names} to my preferred industries.",
            }
        )
    notes = [
        {"kind": kind, "value": value}
        for key, kind in (
            ("avoid_companies", "avoid_company"),
            ("avoid_keywords", "avoid_keyword"),
            ("avoid_industries", "avoid_industry"),
        )
        for value in _clean_list(payload.get(key))
    ]
    level = str(payload.get("level") or "").strip().lower()
    if level in search_notes.LEVELS:
        notes.append({"kind": "level", "value": level})
    plan.notes = search_notes.normalize(notes)
    return plan


async def read_answer(
    message: str,
    context: eve_v3.ChatContext,
    preferences: dict[str, Any],
    *,
    eve_asked: str,
    candidate_id: str,
    session_id: str,
) -> Plan:
    """What the candidate's answer asks to change; an empty plan if unclear."""
    current = [
        {
            "title": job.get("title") or "",
            "company": job.get("company_name") or "",
            "location": job.get("location") or "",
        }
        for job in (context.jobs or [])[:10]
        if isinstance(job, dict)
    ]
    known = {
        key: preferences.get(key)
        for key in (
            "preferred_roles",
            "preferred_locations",
            "remote_preference",
            "expected_salary",
            "preferred_industries",
        )
        if preferences.get(key)
    }
    try:
        reply = await eve_v3._complete_json(
            [
                {"role": "system", "content": PARSE_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "eve_asked": eve_asked,
                            "message": message,
                            "current_matches": current,
                            "preferences": known,
                        },
                        ensure_ascii=False,
                        default=str,
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
        match = re.search(r"\{.*\}", reply or "", re.S)
        payload = json.loads(match.group(0)) if match else {}
    except (HTTPException, ValueError):
        payload = {}
    except Exception:
        logger.warning("[better-jobs] reading the answer failed", exc_info=True)
        payload = {}
    return plan_from_payload(payload, preferences)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


async def seen_job_ids(session_factory: Any, candidate_id: str) -> set[str]:
    """Matches in New jobs now, plus ones dismissed with a reason."""
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT job_id FROM candidate_job_recommendations
                WHERE candidate_id = :cid
                  AND (hidden_at IS NULL OR hidden_reason IS NOT NULL)
            """),
            {"cid": candidate_id},
        )
        return {str(row[0]) for row in result.fetchall()}


def _role_patterns(target_roles: str) -> list[str]:
    """Title patterns for the main target role: 'Senior Backend Dev' -> backend."""
    generic = {
        "senior", "junior", "lead", "sr", "jr", "i", "ii", "iii", "intern",
        "associate", "principal", "staff", "developer", "engineer", "specialist",
        "executive", "trainee", "level", "mid", "entry",
    }  # fmt: skip
    role = (target_roles or "").split(",")[0].strip().lower()
    words = re.findall(r"[a-z0-9+#.]+", role)
    specific = [word for word in words if word not in generic and len(word) > 1]
    return [f"%{word}%" for word in (specific or words)[:3]]


async def widen_options(
    session_factory: Any,
    candidate_id: str,
    known: eve_v3.KnownFacts,
    preferences: dict[str, Any],
) -> list[dict[str, str]]:
    """Up to two ways to widen the search where unseen openings exist."""
    from app.job_ingestion.lifecycle import candidate_visible_where

    patterns = _role_patterns(known.facts.get("target roles", ""))
    if not patterns:
        return []
    base = known.facts.get("where they are based", "")
    country = base.split(",")[-1].strip() if base else ""
    preferred = {
        str(item).strip().lower()
        for item in preferences.get("preferred_locations") or []
        if str(item or "").strip()
    }
    excluded_places = preferred | {part.strip().lower() for part in base.split(",")}
    where = f"""
        {candidate_visible_where("jd")}
        AND COALESCE(jd.opportunity_type, 'jobs') = 'jobs'
        AND jd.title ILIKE ALL(:patterns)
        AND (:country = '' OR jd.country ILIKE :country
             OR jd.location ILIKE '%' || :country || '%')
        AND NOT EXISTS (
            SELECT 1 FROM candidate_job_recommendations cjr
            WHERE cjr.candidate_id = :cid AND cjr.job_id = jd.id)
    """
    params = {"cid": candidate_id, "patterns": patterns, "country": country}
    options: list[dict[str, str]] = []
    try:
        async with session_factory() as db:
            cities = await db.execute(
                text(f"""
                    SELECT jd.city AS city, COUNT(*) AS openings
                    FROM job_descriptions jd
                    WHERE {where} AND COALESCE(jd.city, '') <> ''
                    GROUP BY jd.city
                    ORDER BY openings DESC
                    LIMIT 8
                """),
                params,
            )
            for row in cities.mappings().fetchall():
                city = str(row["city"]).strip()
                if city.lower() in excluded_places:
                    continue
                if int(row["openings"] or 0) >= MIN_WIDEN_OPENINGS:
                    options.append(
                        {
                            "key": "city",
                            "label": city,
                            "phrase": f"roles in {city}",
                            "edit": f"Add {city} to my preferred locations.",
                        }
                    )
                break
            if "remote" not in known.facts.get("work mode", "").lower():
                remote = await db.execute(
                    text(f"""
                        SELECT COUNT(*) FROM job_descriptions jd
                        WHERE {where}
                          AND (CAST(jd.remote AS TEXT) IN ('true', 't', '1', 'yes')
                               OR jd.remote_policy ILIKE '%remote%')
                    """),
                    params,
                )
                if int(remote.scalar() or 0) >= MIN_WIDEN_OPENINGS:
                    options.append(
                        {
                            "key": "remote",
                            "label": "remote",
                            "phrase": "remote roles",
                            "edit": "I'm also open to remote roles, so please "
                            "include remote in my work mode.",
                        }
                    )
    except Exception:
        logger.warning("[better-jobs] widen options unavailable", exc_info=True)
        return []
    return options[:2]


async def fresh_search(
    candidate_id: str, session_id: str | None = None
) -> tuple[str, int]:
    """Search for unseen strict matches: (found|none|pending|busy|failed, count).

    On success the matches the candidate had seen are replaced. Past the
    timeout the search keeps running in the background and still replaces
    them when it finishes; Eve then says in the chat what it found.
    """
    import candidate_job_matching_service as matcher

    service = eve_v3._service()
    session_factory = service.SessionLocal

    async def search() -> tuple[str, int]:
        try:
            seen = await seen_job_ids(session_factory, candidate_id)
            result = await service._trigger_matching(
                candidate_id, exclude_job_ids=seen or None
            )
            status = getattr(result, "status", "completed" if result else "failed")
            count = int(getattr(result, "recommendations_persisted", 0) or 0)
            if status == "completed" and count > 0:
                await matcher.mark_recommendations_replaced(
                    session_factory, candidate_id, seen
                )
                return "found", count
            if status in {"completed", "completed_empty"}:
                return "none", 0
            if status == "lease_contention":
                return "busy", 0
            return "failed", 0
        except Exception:
            logger.warning("[better-jobs] fresh search failed", exc_info=True)
            return "failed", 0

    task = asyncio.ensure_future(search())
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
        return await asyncio.wait_for(asyncio.shield(task), SEARCH_TIMEOUT_SECONDS)
    except TimeoutError:
        if session_id:
            # The reply went out first: Eve reports the result once it lands.
            report = asyncio.ensure_future(
                _report_late_result(task, candidate_id, session_id)
            )
            _running.add(report)
            report.add_done_callback(_running.discard)
        return "pending", 0


def late_result_message(status: str, count: int) -> dict[str, Any]:
    """Eve's chat message for a search that finished after her reply."""
    if status == "found":
        return {
            "role": "assistant",
            "content": LATE_FOUND_TEXT.format(**count_words(count)),
            "kind": NEW_MATCHES_KIND,
        }
    if status == "none":
        # She promised to keep looking: the follow-up says when matches arrive.
        return {"role": "assistant", "content": LATE_NONE_TEXT, **_wait_fields()}
    return {"role": "assistant", "content": LATE_FAILED_TEXT}


async def _report_late_result(
    task: asyncio.Future[tuple[str, int]], candidate_id: str, session_id: str
) -> None:
    """Add Eve's message about a late search to the chat, best effort."""
    try:
        status, count = await task
        message = late_result_message(status, count)
        if status == "busy":
            return  # another refresh is running; its own results show up
        session_factory = eve_v3._service().SessionLocal
        async with session_factory() as db:
            async with db.begin():
                # The chat turn's lock: a reply and this note never overwrite
                # each other.
                await db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"eve-chat:{candidate_id}:{session_id}"},
                )
                await eve_v3._append_assistant_message(
                    db, candidate_id, session_id, message
                )
    except Exception:
        logger.warning("[better-jobs] late search result not reported", exc_info=True)


# ---------------------------------------------------------------------------
# Turn handling
# ---------------------------------------------------------------------------


def _wait_fields() -> dict[str, Any]:
    return {"kind": WAIT_KIND, "at": datetime.now(UTC).isoformat()}


def _ask_fields(attempt: int) -> dict[str, Any]:
    return {"kind": ASK_KIND, "attempt": attempt}


def _confirm_fields(plan: Plan) -> dict[str, Any]:
    return {"kind": CONFIRM_KIND, "plan": plan.to_fields()}


def _proposal(plan: Plan) -> TurnResult:
    reply = eve_v3._choose_wording(CONFIRM_TEMPLATES).format(
        changes=and_join(plan.labels())
    )
    return TurnResult(reply, _confirm_fields(plan))


async def save_notes(candidate_id: str, notes: list[dict[str, str]]) -> None:
    """Store the search notes; matching follows them from the next refresh."""
    from app.profile import eve_runner

    service = eve_v3._service()
    stamp = datetime.now(UTC).isoformat()
    notes = [{**note, "added_at": note.get("added_at") or stamp} for note in notes]
    async with service.SessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("""
                    UPDATE candidates
                    SET raw_data = COALESCE(raw_data, '{}'::jsonb)
                                   || CAST(:values AS jsonb),
                        updated_at = now()
                    WHERE id = :cid
                """),
                {
                    "cid": candidate_id,
                    "values": json.dumps(
                        {search_notes.NOTES_KEY: notes}, ensure_ascii=False
                    ),
                },
            )
            await eve_runner._deps().increment_matching_profile_revision(
                db, candidate_id
            )
    try:
        await service.profile_cache.invalidate(candidate_id)
    except Exception:
        logger.debug("[better-jobs] cache invalidation failed", exc_info=True)


async def _search_reply(
    context: eve_v3.ChatContext,
    candidate_id: str,
    preferences: dict[str, Any],
    *,
    done: str = "",
    profile_edits: Any = None,
    session_id: str | None = None,
    note: str = "",
) -> TurnResult:
    """Search for unseen matches; ``done`` says what Eve changed first,
    ``note`` anything else she says before the result."""
    lead = (f"Done, I've {done}. " if done else "") + note
    status, count = await fresh_search(candidate_id, session_id)
    if status == "found":
        words = count_words(count)
        reply = (
            CHANGED_FOUND_TEXT.format(done=done, **words)
            if done
            else note + eve_v3._choose_wording(FOUND_TEMPLATES).format(**words)
        )
        return TurnResult(reply, jobs_refresh="done", profile_edits=profile_edits)
    if status == "pending":
        return TurnResult(
            lead + PENDING_TEXT, jobs_refresh="pending", profile_edits=profile_edits
        )
    if status in {"busy", "failed"}:
        reply = BUSY_TEXT if status == "busy" else FAILED_TEXT
        return TurnResult(lead + reply, profile_edits=profile_edits)
    options = await widen_options(
        eve_v3._service().SessionLocal, candidate_id, context.known, preferences
    )
    if options:
        offer = eve_v3._choose_wording(OFFER_TEMPLATES).format(
            options=_options_phrase(options)
        )
        return TurnResult(
            lead + offer,
            {"kind": OFFER_KIND, "offer": options},
            profile_edits=profile_edits,
        )
    return TurnResult(
        f"{lead}{NONE_TEXT} {WAIT_TEXT}", _wait_fields(), profile_edits=profile_edits
    )


async def _apply(
    plan: Plan,
    context: eve_v3.ChatContext,
    candidate_id: str,
    raw: dict[str, Any],
    preferences: dict[str, Any],
    run_profile_commands: Callable[[str], Awaitable[Any]],
    session_id: str | None = None,
) -> TurnResult:
    """The candidate said yes: make the changes, then search."""
    edits = None
    if plan.edits:
        outcome = await run_profile_commands(
            " ".join(edit["edit"] for edit in plan.edits)
        )
        if not getattr(outcome, "applied", False):
            return TurnResult(CHANGE_FAILED_TEXT, _confirm_fields(plan))
        edits = outcome.public() if hasattr(outcome, "public") else None
        preferences = await eve_v3._load_preferences(candidate_id)
    if plan.notes:
        try:
            await save_notes(
                candidate_id,
                search_notes.merge(search_notes.from_raw(raw), plan.notes),
            )
        except Exception:
            logger.warning("[better-jobs] saving search notes failed", exc_info=True)
            remaining = Plan(notes=plan.notes)
            return TurnResult(
                NOTES_SAVE_FAILED_TEXT, _confirm_fields(remaining), profile_edits=edits
            )
    return await _search_reply(
        context,
        candidate_id,
        preferences,
        done=plan.done(),
        profile_edits=edits,
        session_id=session_id,
    )


# Short forms people type for cities they already chose.
_PLACE_ALIASES = {
    "hyd": "hyderabad", "blr": "bengaluru", "bangalore": "bengaluru",
    "bombay": "mumbai", "gurgaon": "gurugram", "madras": "chennai",
    "calcutta": "kolkata", "poona": "pune", "ncr": "delhi",
}  # fmt: skip


def already_set(message: str, preferences: dict[str, Any]) -> list[str]:
    """What the candidate asks for that their preferences already have
    ("roles in hyd" when Hyderabad is a preferred location)."""
    words = {
        _PLACE_ALIASES.get(word, word)
        for word in re.findall(r"[a-z][a-z.+#-]*", (message or "").casefold())
    }
    lowered = f" {' '.join(sorted(words))} {(message or '').casefold()} "
    found: list[str] = []
    for key in ("preferred_locations", "preferred_roles", "preferred_industries"):
        value = preferences.get(key)
        for item in value if isinstance(value, list) else [value] if value else []:
            name = " ".join(str(item or "").split())
            alias = _PLACE_ALIASES.get(name.casefold(), name.casefold())
            pattern = rf"(?<![a-z]){re.escape(name.casefold())}(?![a-z])"
            if name and (alias in words or re.search(pattern, lowered)):
                found.append(name)
    return list(dict.fromkeys(found))


async def handle_turn(
    message: str,
    context: eve_v3.ChatContext,
    *,
    candidate_id: str,
    session_id: str,
    session_messages: list[dict[str, Any]],
    run_profile_commands: Callable[[str], Awaitable[Any]],
    raw: dict[str, Any] | None = None,
) -> TurnResult | None:
    """Eve's reply when this turn is about better jobs, else None.

    ``run_profile_commands(text)`` applies an edit written in plain words
    through the normal chat edit pipeline and returns its outcome. ``raw`` is
    the candidate's raw_data before this turn, if already loaded.
    """
    from app.jobs.router import _roles_are_open

    offer = pending_offer(session_messages)
    choice = offer_choice(message, offer) if offer else None
    step = pending_step(session_messages)
    in_step = step is not None and not _unrelated(message)
    asks = asks_for_better_jobs(message)
    restore = search_notes.to_restore(message, search_notes.from_raw(raw or {}))
    if choice is None and not (asks or in_step or restore):
        return None
    service = eve_v3._service()
    row = await service._get_candidate_row(candidate_id)
    if not _roles_are_open(row):
        return None  # New jobs is not open yet; Eve's normal reply explains it
    if raw is None:
        parse_raw = getattr(service, "_parse_raw_data", None)
        raw = parse_raw(row.get("raw_data")) if parse_raw else {}
    raw = raw if isinstance(raw, dict) else {}
    preferences = await eve_v3._load_preferences(candidate_id)

    if restore:
        kept = [note for note in search_notes.from_raw(raw) if note not in restore]
        await save_notes(candidate_id, kept)
        labels = and_join([search_notes.label(note) for note in restore])
        return TurnResult(
            RESTORED_TEXT.format(labels=labels),
            _confirm_fields(Plan()),
        )

    if choice is not None:
        return await _widen(
            choice,
            context,
            candidate_id,
            preferences,
            run_profile_commands,
            session_id=session_id,
        )

    attempt = int(step.get("attempt") or 1) if step else 0
    if step is not None and step.get("kind") == CONFIRM_KIND and in_step:
        proposed = Plan.from_fields(step.get("plan"))
        if _short(message) and _ACCEPT.match(message):
            return await _apply(
                proposed,
                context,
                candidate_id,
                raw,
                preferences,
                run_profile_commands,
                session_id=session_id,
            )
        if _short(message) and _DECLINE.match(message):
            return TurnResult(CONFIRM_DECLINED_TEXT, _ask_fields(MAX_ASKS))
        # A new answer: "also leave out TCS" adds to the proposal.
        plan = await read_answer(
            message,
            context,
            preferences,
            eve_asked=str(step.get("content") or ""),
            candidate_id=candidate_id,
            session_id=session_id,
        )
        if plan.changes:
            return _proposal(proposed.merged(plan) if _ADDING.search(message) else plan)
        return TurnResult(CLARIFY_TEXT, _ask_fields(MAX_ASKS))

    if asks and not (step is not None and step.get("kind") == ASK_KIND):
        # A fresh request: ask what is off, unless the request already says.
        if _REASON_HINT.search(message):
            plan = await read_answer(
                message,
                context,
                preferences,
                eve_asked="",
                candidate_id=candidate_id,
                session_id=session_id,
            )
            if plan.changes:
                return _proposal(plan)
            known = already_set(message, preferences)
            if known:
                return await _search_reply(
                    context,
                    candidate_id,
                    preferences,
                    session_id=session_id,
                    note=ALREADY_SET_TEXT.format(
                        items=and_join(known),
                        is_are="is" if len(known) == 1 else "are",
                    ),
                )
        return TurnResult(eve_v3._choose_wording(ASK_TEMPLATES), _ask_fields(1))

    # Their answer to "what's not working with the current ones?"
    plan = await read_answer(
        message,
        context,
        preferences,
        eve_asked=str(step.get("content") or "") if step else "",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    if plan.changes:
        return _proposal(plan)
    known = already_set(message, preferences)
    if known:
        # "Roles in Hyderabad" and Hyderabad is already a preference: nothing
        # to change, so search now instead of asking again.
        return await _search_reply(
            context,
            candidate_id,
            preferences,
            session_id=session_id,
            note=ALREADY_SET_TEXT.format(
                items=and_join(known), is_are="is" if len(known) == 1 else "are"
            ),
        )
    if plan.just_search or attempt >= MAX_ASKS:
        return await _search_reply(
            context, candidate_id, preferences, session_id=session_id
        )
    return TurnResult(CLARIFY_TEXT, _ask_fields(attempt + 1))


async def _widen(
    choice: Options,
    context: eve_v3.ChatContext,
    candidate_id: str,
    preferences: dict[str, Any],
    run_profile_commands: Callable[[str], Awaitable[Any]],
    session_id: str | None = None,
) -> TurnResult:
    """Their yes or no to Eve's offer to widen the search."""
    if not choice:
        return TurnResult(f"{DECLINE_TEXT} {WAIT_TEXT}", _wait_fields())
    phrase = _and_phrase(choice)
    outcome = await run_profile_commands(" ".join(option["edit"] for option in choice))
    if not getattr(outcome, "applied", False):
        return TurnResult(EDIT_FAILED_TEXT.format(options=_options_phrase(choice)))
    edits = outcome.public() if hasattr(outcome, "public") else None
    status, count = await fresh_search(candidate_id, session_id)
    if status == "found":
        return TurnResult(
            WIDENED_FOUND_TEXT.format(options=phrase, **count_words(count)),
            jobs_refresh="done",
            profile_edits=edits,
        )
    if status == "pending":
        return TurnResult(
            f"Done, I've widened your search to include {phrase}. {PENDING_TEXT}",
            jobs_refresh="pending",
            profile_edits=edits,
        )
    return TurnResult(
        f"{WIDENED_NONE_TEXT.format(options=phrase)} {WAIT_TEXT}",
        _wait_fields(),
        profile_edits=edits,
    )


# ---------------------------------------------------------------------------
# Follow-up: new matches after Eve promised to keep looking
# ---------------------------------------------------------------------------


async def _open_wait_since(session_factory: Any, candidate_id: str) -> datetime | None:
    """When Eve last promised to keep looking, unless she has followed up."""
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT messages FROM candidate_chat_sessions
                WHERE candidate_id = :cid
                ORDER BY created_at ASC
            """),
            {"cid": candidate_id},
        )
        rows = result.fetchall()
    since: datetime | None = None
    for row in rows:
        messages = row[0]
        if isinstance(messages, str):
            try:
                messages = json.loads(messages)
            except ValueError:
                messages = []
        for item in messages if isinstance(messages, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == WAIT_KIND:
                try:
                    since = datetime.fromisoformat(str(item.get("at")))
                except ValueError:
                    since = None
            elif item.get("kind") == NEW_MATCHES_KIND:
                since = None
    return since


async def _matches_added_since(
    session_factory: Any, candidate_id: str, since: datetime
) -> int:
    from app.job_ingestion.lifecycle import candidate_visible_where

    async with session_factory() as db:
        result = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.hidden_at IS NULL
                  AND cjr.created_at > :since
                  AND {candidate_visible_where("jd")}
            """),
            {"cid": candidate_id, "since": since},
        )
        return int(result.scalar() or 0)


async def follow_up_text(candidate_id: str) -> str | None:
    """'New matches are in', when Eve promised to look and some arrived."""
    session_factory = eve_v3._service().SessionLocal
    try:
        since = await _open_wait_since(session_factory, candidate_id)
        if since is None:
            return None
        count = await _matches_added_since(session_factory, candidate_id, since)
    except Exception:
        logger.warning("[better-jobs] follow-up check failed", exc_info=True)
        return None
    if count <= 0:
        return None
    return eve_v3._choose_wording(NEW_MATCHES_TEMPLATES).format(**count_words(count))
