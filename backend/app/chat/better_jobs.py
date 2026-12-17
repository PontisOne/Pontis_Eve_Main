"""'Show me better jobs': a fresh set of matches, chosen with the candidate.

When the candidate says their matches are poor or asks for other jobs, Eve
looks for strict matches they have not seen yet:

* Found: the new matches go into New jobs, the ones they had seen move to
  Earlier matches (not recommended again for 30 days), and Eve says so.
* None: Eve offers to widen the search in one or two concrete ways where
  openings exist (another city, remote roles). Nothing changes unless the
  candidate agrees; if they do, their preferences are edited through the
  normal chat edit pipeline (so the edit can be undone) and Eve searches
  again.
* Still none, or they decline: Eve promises to keep looking and, once new
  matches arrive, says so the next time they open the dashboard.

Every reply here is fixed wording with a clear next step, like the first
message.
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

from sqlalchemy import text

from app.chat import eve_v3

logger = logging.getLogger(__name__)

OFFER_KIND = "better_jobs_offer"
WAIT_KIND = "better_jobs_wait"
NEW_MATCHES_KIND = "new_matches"
# The chat request waits this long for the search; past it, the search keeps
# running and New jobs updates when it finishes.
SEARCH_TIMEOUT_SECONDS = 40.0
# A widening is only offered where at least this many openings exist.
MIN_WIDEN_OPENINGS = 3

_JOBS = r"(?:jobs?|matches|openings|recommendations|roles|job options)"
_BETTER_JOBS = (
    re.compile(
        r"\b(?:show|find|get|give|send|bring|need|want|any|see)\b[^.?!]{0,30}"
        rf"\b(?:better|more|other|different|fresh|new)\s+{_JOBS}\b",
        re.I,
    ),
    re.compile(
        r"^\s*(?:some\s+)?(?:better|other|different|fresh)\s+"
        rf"{_JOBS}\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:these|the|current|my|your|all)\s+{_JOBS}\b[^.?!]{{0,40}}"
        r"\b(?:bad|poor|terrible|awful|useless|irrelevant|not\s+(?:good|great"
        r"|relevant|right|suitable|matching|for me)|don'?t\s+(?:fit|suit|match"
        r"|like)|aren'?t\s+(?:good|great|relevant|right))",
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
    r"|fine|sounds good|why not|let'?s do it|widen it|absolutely|definitely)\b",
    re.I,
)

# {count} is "3 new matches" or "1 new match"; {they_are} and {them} agree.
FOUND_TEMPLATES = (
    "I've found {count} you haven't seen yet, and {they_are} now in your New "
    "jobs tab. Your earlier matches are saved under Earlier matches.",
    "I've pulled {count} you haven't seen before into your New jobs tab. The "
    "earlier ones are still there for you under Earlier matches.",
    "Done. I've brought in {count} you haven't seen yet. You'll find {them} "
    "in your New jobs tab, and the earlier ones under Earlier matches.",
)
FOUND_QUESTION = (
    "If something specific felt off about the earlier ones, like the "
    "location, seniority or pay, what was it?"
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
    "already seen. They'll appear in your New jobs tab in a minute or two. "
    "Meanwhile, what felt off about the current ones?"
)
BUSY_TEXT = (
    "I'm already updating your matches right now, so give it a minute and "
    "check your New jobs tab. If they still don't fit, what felt off about "
    "them?"
)
FAILED_TEXT = (
    "I couldn't run a fresh search just now. Please try again in a few "
    "minutes. Meanwhile, what felt off about your current matches?"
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
NEW_MATCHES_TEMPLATES = (
    "Good news! Since we last spoke, I've found {count} for you. You'll find "
    "{them} in your New jobs tab. Want me to walk you through {them}?",
    "Your search paid off: I've found {count} since we last spoke, and "
    "{they_are} in your New jobs tab. Shall we look at {them} together?",
)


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


def pending_offer(session_messages: list[dict[str, Any]]) -> Options | None:
    """The widening options of Eve's last message, if it offered any."""
    last = session_messages[-1] if session_messages else {}
    if not isinstance(last, dict) or last.get("kind") != OFFER_KIND:
        return None
    offer = last.get("offer")
    return offer if isinstance(offer, list) and offer else None


def answers_offer(message: str, session_messages: list[dict[str, Any]]) -> bool:
    """True when this message says yes or no to Eve's offer to widen the search."""
    offer = pending_offer(session_messages)
    return offer is not None and offer_choice(message, offer) is not None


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


async def fresh_search(candidate_id: str) -> tuple[str, int]:
    """Search for unseen strict matches: (found|none|pending|busy|failed, count).

    On success the matches the candidate had seen are replaced. Past the
    timeout the search keeps running in the background and still replaces
    them when it finishes.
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
        return "pending", 0


# ---------------------------------------------------------------------------
# Turn handling
# ---------------------------------------------------------------------------


def _wait_fields() -> dict[str, Any]:
    return {"kind": WAIT_KIND, "at": datetime.now(UTC).isoformat()}


async def _search_reply(
    context: eve_v3.ChatContext,
    candidate_id: str,
    preferences: dict[str, Any],
) -> TurnResult:
    status, count = await fresh_search(candidate_id)
    if status == "found":
        message = eve_v3._choose_wording(FOUND_TEMPLATES).format(**count_words(count))
        return TurnResult(f"{message} {FOUND_QUESTION}", jobs_refresh="done")
    if status == "pending":
        return TurnResult(PENDING_TEXT, jobs_refresh="pending")
    if status == "busy":
        return TurnResult(BUSY_TEXT)
    if status == "failed":
        return TurnResult(FAILED_TEXT)
    options = await widen_options(
        eve_v3._service().SessionLocal, candidate_id, context.known, preferences
    )
    if options:
        offer = eve_v3._choose_wording(OFFER_TEMPLATES).format(
            options=_options_phrase(options)
        )
        return TurnResult(offer, {"kind": OFFER_KIND, "offer": options})
    return TurnResult(f"{NONE_TEXT} {WAIT_TEXT}", _wait_fields())


async def handle_turn(
    message: str,
    context: eve_v3.ChatContext,
    *,
    candidate_id: str,
    session_id: str,
    session_messages: list[dict[str, Any]],
    run_profile_commands: Callable[[str], Awaitable[Any]],
) -> TurnResult | None:
    """Eve's reply when this turn is about better jobs, else None.

    ``run_profile_commands(text)`` applies an edit written in plain words
    through the normal chat edit pipeline and returns its outcome.
    """
    from app.jobs.router import _roles_are_open

    offer = pending_offer(session_messages)
    choice = offer_choice(message, offer) if offer else None
    if choice is None and not asks_for_better_jobs(message):
        return None
    service = eve_v3._service()
    if not _roles_are_open(await service._get_candidate_row(candidate_id)):
        return None  # New jobs is not open yet; Eve's normal reply explains it
    preferences = await eve_v3._load_preferences(candidate_id)
    if choice is None:
        return await _search_reply(context, candidate_id, preferences)
    if not choice:
        return TurnResult(f"{DECLINE_TEXT} {WAIT_TEXT}", _wait_fields())
    phrase = _and_phrase(choice)
    outcome = await run_profile_commands(" ".join(option["edit"] for option in choice))
    if not getattr(outcome, "applied", False):
        return TurnResult(EDIT_FAILED_TEXT.format(options=_options_phrase(choice)))
    edits = outcome.public() if hasattr(outcome, "public") else None
    status, count = await fresh_search(candidate_id)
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
