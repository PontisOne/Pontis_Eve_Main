"""Prompt-first Eve chat (eve_sarvam_chat_setup.md, section 6).

Eve's reply comes from one Sarvam call with the documented chat prompt as
the only system message. Eve decides what to ask from the resume, the full
voice transcript, the whole chat history across sessions and the system
notes. The chat never writes profile fields itself: after each reply the
analyst and the profile writer run in the background (``eve_runner``) and
update the profile, the meter and the job-search filters.

Two safeguards keep Eve from asking again for something already answered:
the "Already known" line in the system notes, and a repeat check on each
drafted question. A draft that repeats is regenerated once; if the second
draft still repeats, the repeating question is removed from the reply.

The first message is not generated: it is fixed wording (one of four per
kind) that thanks the candidate and asks the most useful detail they have not
given yet. Later replies are Eve's own words: stock filler such as "Got it"
is dropped, and no canned question is added to them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from app.chat import edit_check, experience_offer
from app.chat.app_guide import APP_GUIDE
from app.jobs import job_link
from app.profile import (
    change_log,
    command_service,
    edit_limits,
    edit_requests,
    eve_context,
    eve_memory,
    eve_prompts,
    eve_runner,
    resume_update,
    story_review,
)
from app.profile.role_evaluation import (
    evidence_fingerprint,
    resolve_primary_role,
    validate_snapshot,
)
from sarvam_client import SarvamRateLimitError

logger = logging.getLogger(__name__)

CHAT_TEMPERATURE = 0.7
CHAT_MAX_TOKENS = 2500
# Sarvam's reasoning shares the max_tokens budget with the reply. With
# reasoning on, about half of chat turns spent the whole budget thinking and
# returned an empty reply (a 503 for the candidate) after ~15 seconds. With it
# off, replies take about a second. EVE_CHAT_REASONING_EFFORT=low restores it.
CHAT_REASONING_EFFORT: str | None = (
    os.environ.get("EVE_CHAT_REASONING_EFFORT", "").strip().lower() or None
)
if CHAT_REASONING_EFFORT in {"none", "off", "false", "0"}:
    CHAT_REASONING_EFFORT = None
MAX_CANDIDATE_MESSAGE_CHARS = 4000
COMMAND_PLANNER_MAX_TOKENS = 1500
WELCOME_BACK_INSTRUCTION = (
    "The candidate has come back to the chat on their dashboard after a break "
    "and has not written anything yet. Write your welcome-back message: "
    "welcome them back in a few words, then pick up where you left off, from "
    "the last thing you were talking about."
)

SEARCH_PLAN = (
    "Before you write, picture yourself as their recruiter friend on the other "
    "side of this chat, someone who has read everything about them. What did "
    "they just say, how do they seem to feel, and what would actually help "
    "them right now? Then just talk to them. If they asked for something, "
    "doing it well is the whole message, with specifics from their own "
    "resume, call, profile and matches. If they shared a worry, deal with "
    "that first, honestly. If they answered you, react to the answer itself "
    "the way a person would, and read it as the answer to what you just "
    "asked. Take their answers as they are: never check them against their "
    "resume dates or ask them to reconcile anything. Only if you truly "
    "cannot tell what they mean, ask one short question about that same "
    "thing. Keep the whole conversation and the call in mind, not only the "
    "last message, and never ask what they have already told you or what "
    "their resume already shows, such as what they did in a role or how "
    "they used a skill. Gaps, overlaps and short roles in their dates are "
    "worked out for you in the prepared questions; never work them out "
    "yourself. Their "
    "search still needs a few details (roles, where they want to work, work "
    "mode, availability, pay, employment type, work authorization when it "
    "matters) and their story may need a few things explained. You lead the "
    "conversation: after you respond to what they said, ask the next one, one "
    "per message, in your own words and never as a form, so the chat keeps "
    "moving until everything is known. Until their profile is Strong, keep "
    "gathering what is missing: never offer to walk them through jobs or "
    "Fix My Resume unless they ask, and when they take a detour (new jobs, a "
    "question about the app), help fully, then bring them back to the next "
    "missing detail in a few friendly words. Never leave them guessing what "
    "comes next: every message ends with the next question or a clear next "
    "step, unless they are upset or a note says to ask nothing. Once "
    "everything is known, ask whether they would like your help "
    "with their search. Write only what you would send them."
)


def prompt_first_chat_enabled() -> bool:
    """The prompt-first chat is on unless EVE_CHAT_PROMPT_FIRST is set to false."""
    value = os.environ.get("EVE_CHAT_PROMPT_FIRST", "true").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _service():
    from app.chat import service

    return service


# ---------------------------------------------------------------------------
# Repeat check
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "the",
    "and",
    "you",
    "your",
    "are",
    "for",
    "what",
    "that",
    "this",
    "with",
    "have",
    "would",
    "could",
    "about",
    "like",
    "any",
    "can",
    "how",
    "was",
    "were",
    "they",
    "there",
    "their",
    "them",
    "from",
    "into",
    "just",
    "also",
    "more",
    "some",
    "tell",
    "me",
    "do",
    "does",
    "did",
    "is",
    "it",
    "of",
    "to",
    "in",
    "on",
    "a",
    "an",
    "or",
    "be",
    "so",
    "if",
    "at",
    "as",
    "we",
    "our",
    "us",
    "i",
    "my",
    "which",
    "when",
    "where",
    "who",
    "why",
    "yet",
    "now",
    "one",
    "kind",
    "sort",
}

# A topic is checked only when the profile already holds that fact. Each
# entry: (topic name, pattern a question about it matches, fact present?).
_TOPICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "where they are based",
        re.compile(
            r"\b(where (are|do) you (currently )?(based|located|live)"
            r"|which city (are|do) you"
            r"|current (city|location)|where you're based)\b",
            re.I,
        ),
    ),
    (
        "work mode",
        re.compile(
            r"\b(remote|hybrid|on-?site|in[- ]office|work from home|wfh)\b", re.I
        ),
    ),
    ("relocation", re.compile(r"\breloca\w*", re.I)),
    (
        "pay expectation",
        re.compile(r"\b(salary|pay|compensation|ctc|lpa|package|earn(ing)?)\b", re.I),
    ),
    (
        "availability",
        re.compile(
            r"\b(notice period|start date|when (could|can|would) you (start|join)"
            r"|how soon (could|can|would) you"
            r"|available to (start|join)|joining)\b",
            re.I,
        ),
    ),
    (
        "employment type",
        re.compile(
            r"\b(full[- ]time|part[- ]time"
            r"|contract (role|work|position)s?|freelance)\b",
            re.I,
        ),
    ),
    (
        "target roles",
        re.compile(
            r"\b(what (kind|type|sort) of (roles?|jobs?|positions?)"
            r"|which (roles?|jobs?|positions?)"
            r"|roles? (are you|you're|you are) (looking|targeting|aiming)"
            r"|what (roles?|jobs?|positions?) (are you|would you|do you))\b",
            re.I,
        ),
    ),
    (
        "work authorization",
        re.compile(
            r"\b(sponsorship|visa|work authori[sz]ation"
            r"|right to work|authori[sz]ed to work)\b",
            re.I,
        ),
    ),
    (
        "certifications",
        re.compile(
            r"\b(any|other|professional|hold|have) (\w+ )?certifications?\b"
            r"|\bcertifications? (do|have) you\b",
            re.I,
        ),
    ),
    # The three topics below are usually answered by the resume itself, so a
    # question that asks for them again is a repeat even before the profile
    # writer has saved anything from the chat.
    (
        "key skills",
        re.compile(
            r"\b(what (are )?(your )?(key |main |core |top |technical )?skills"
            r"|which (technologies|tools|programming languages|languages|frameworks)"
            r" (do|have|are) you"
            r"|what('s| is) your (tech |technology )?stack"
            r"|what (technologies|tools|frameworks|programming languages) do you)\b",
            re.I,
        ),
    ),
    (
        "education",
        re.compile(
            r"\b(what (did|do) you study"
            r"|what('s| is) your (highest )?(degree|qualification|education)"
            r"|which (college|university|degree)"
            r"|where did you (study|graduate)"
            r"|tell me about your (education|degree))\b",
            re.I,
        ),
    ),
    (
        "current job",
        re.compile(
            r"\b(where do you (currently )?work"
            r"|which company (do|are) you"
            r"|what('s| is) your current (role|job|title|company|employer)"
            r"|what do you (currently )?do (now |right now |currently )?"
            r"for (work|a living))\b",
            re.I,
        ),
    ),
)


@dataclass
class KnownFacts:
    """Facts already on file, keyed by the repeat-check topic names."""

    facts: dict[str, str] = field(default_factory=dict)
    # Countries they want to work in outside the one they live in. Work
    # authorization only matters for these.
    foreign_countries: list[str] = field(default_factory=list)

    @classmethod
    def build(
        cls,
        writer: dict[str, Any],
        preferences: dict[str, Any],
        candidate: dict[str, Any] | None = None,
    ) -> KnownFacts:
        filters = eve_context._as_dict(writer.get("filters"))
        prefs = preferences or {}
        resume = candidate or {}
        facts: dict[str, str] = {}
        base = eve_context._as_dict(filters.get("base_location"))
        base_text = (
            ", ".join(
                str(base[key]) for key in ("city", "region", "country") if base.get(key)
            )
            or str(resume.get("location") or "").strip()
        )
        if base_text:
            facts["where they are based"] = base_text
        modes = filters.get("work_modes") or []
        if modes or prefs.get("remote_preference"):
            facts["work mode"] = ", ".join(modes) or str(prefs.get("remote_preference"))
        if prefs.get("willing_to_relocate") is not None:
            facts["relocation"] = "yes" if prefs["willing_to_relocate"] else "no"
        salary = (
            eve_context._salary_text(eve_context._as_dict(filters.get("salary")))
            or str(prefs.get("expected_salary") or "").strip()
        )
        if salary:
            facts["pay expectation"] = salary
        availability = str(
            filters.get("availability_text") or prefs.get("notice_period") or ""
        ).strip()
        if availability:
            facts["availability"] = availability
        employment = (
            filters.get("employment_types") or prefs.get("employment_types") or []
        )
        if employment:
            facts["employment type"] = ", ".join(map(str, employment))
        roles = filters.get("target_titles") or prefs.get("preferred_roles") or []
        if roles:
            facts["target roles"] = ", ".join(map(str, roles))
        authorizations = [
            f"{item.get('country')}: {item.get('status')}"
            for item in filters.get("work_authorization") or []
            if isinstance(item, dict) and item.get("status") not in {None, "unknown"}
        ]
        if authorizations:
            facts["work authorization"] = ", ".join(authorizations)
        display = eve_context._as_dict(writer.get("display"))
        certifications = [
            str(item.get("name")).strip()
            for item in display.get("certifications") or []
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if certifications:
            facts["certifications"] = ", ".join(certifications)
        skills = _names(display.get("skills"), "name") or _names(
            resume.get("skills"), "name"
        )
        if skills:
            facts["key skills"] = ", ".join(skills[:12])
        education = _names(display.get("education"), "credential") or _names(
            resume.get("education"), "degree"
        )
        if education:
            facts["education"] = ", ".join(education[:3])
        current = _current_job(display.get("experience"), resume)
        if current:
            facts["current job"] = current
        home = str(base.get("country") or base_text).strip().lower()
        foreign = [
            str(country).strip()
            for country in filters.get("target_countries") or []
            # Unknown home country: we can't tell what is abroad, so don't guess.
            if home
            and str(country or "").strip()
            and str(country).strip().lower() not in home
        ]
        return cls(facts, foreign)


def _names(items: Any, key: str) -> list[str]:
    """Readable names from a list of strings or of objects holding ``key``."""
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except (TypeError, ValueError):
            items = [part.strip() for part in items.split(",")]
    names: list[str] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            value = item.get(key) or item.get("name") or item.get("title")
        else:
            value = item
        text_value = str(value or "").strip()
        if text_value and text_value not in names:
            names.append(text_value)
    return names


def _current_job(experience: Any, candidate: dict[str, Any]) -> str:
    """The most recent role from the profile writer, else the resume columns."""
    for item in experience if isinstance(experience, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in {None, "job"}:
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company") or "").strip()
        if title or company:
            return " at ".join(part for part in (title, company) if part)
    title = str(candidate.get("current_role") or "").strip()
    company = str(candidate.get("current_company") or "").strip()
    return " at ".join(part for part in (title, company) if part)


def _questions(reply: str) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+", reply.strip())
    return [sentence for sentence in sentences if sentence.rstrip().endswith("?")]


def _content_words(value: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[a-z0-9]+", value.lower())
        if len(word) > 2 and word not in _STOPWORDS
    }


def _similarity(first: str, second: str) -> float:
    a, b = _content_words(first), _content_words(second)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def previous_questions(
    chat_messages: list[dict[str, str]], voice_transcript: str
) -> list[str]:
    """Questions Eve already asked that the candidate then answered."""
    asked: list[str] = []
    for index, item in enumerate(chat_messages):
        answered = any(later["role"] == "user" for later in chat_messages[index + 1 :])
        if item["role"] == "assistant" and answered:
            asked.extend(_questions(item["content"]))
    voice_lines = voice_transcript.splitlines()
    for index, line in enumerate(voice_lines):
        if line.startswith("Eve:"):
            answered = any(
                later.startswith("Caller:") for later in voice_lines[index + 1 :]
            )
            if answered:
                asked.extend(_questions(line[4:]))
    return asked


def conversation_evidence(messages: list[dict[str, str]]) -> str:
    """Give the model recent answers and declined questions as conversation evidence."""
    pairs: list[str] = []
    for index, item in enumerate(messages[:-1]):
        if item.get("role") != "assistant":
            continue
        question = _questions(str(item.get("content") or ""))
        if not question:
            continue
        answer = next(
            (
                str(later.get("content") or "").strip()
                for later in messages[index + 1 :]
                if later.get("role") == "user"
            ),
            "",
        )
        if answer:
            pairs.append(f"Asked: {question[-1]} Answered: {answer[:300]}")
    return "\n".join(pairs[-12:])


def voice_evidence(voice_transcript: str, limit: int = 20) -> str:
    """Questions Eve asked on the voice call with the caller's answers."""
    lines = [line for line in (voice_transcript or "").splitlines() if line.strip()]
    pairs: list[str] = []
    for index, line in enumerate(lines):
        if not line.startswith("Eve:"):
            continue
        question = _questions(line[4:].strip())
        if not question:
            continue
        answer = next(
            (
                later[len("Caller:") :].strip()
                for later in lines[index + 1 :]
                if later.startswith("Caller:")
            ),
            "",
        )
        if answer:
            pairs.append(f"Asked on call: {question[-1]} Answered: {answer[:300]}")
    return "\n".join(pairs[-limit:])


def answered_evidence(messages: list[dict[str, str]], voice_transcript: str) -> str:
    """Everything already asked and answered, on the call first, then in chat."""
    return "\n".join(
        part
        for part in (voice_evidence(voice_transcript), conversation_evidence(messages))
        if part
    )


def find_repeats(
    reply: str,
    *,
    known: KnownFacts,
    asked_before: list[str],
    latest_message: str,
) -> list[tuple[str, str]]:
    """Return (question, reason) for each question in the reply that repeats.

    A question repeats when it asks about a topic whose fact is already on
    file, or when it closely matches a question the candidate already
    answered. A topic the candidate raised in their latest message is never
    treated as a repeat, so they can always change or discuss it.
    """
    repeats: list[tuple[str, str]] = []
    for question in _questions(reply):
        reason = ""
        for topic, pattern in _TOPICS:
            if not pattern.search(question) or pattern.search(latest_message):
                continue
            if topic in known.facts:
                reason = f"{topic}, already known: {known.facts[topic]}"
                break
            # The saved profile can lag the call: a topic Eve already asked
            # about and the candidate answered (on the voice call or in chat)
            # is a repeat even when the wording differs.
            if any(pattern.search(earlier) for earlier in asked_before):
                reason = f"{topic}, already asked and answered"
                break
        if not reason:
            for earlier in asked_before:
                if _similarity(question, earlier) >= 0.6:
                    reason = f'already asked and answered: "{earlier}"'
                    break
        if reason:
            repeats.append((question, reason))
    return repeats


# How the profile meter and analyst phrase a missing detail, keyed by the
# repeat-check topic it asks about.
_DETAIL_TOPICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("where they are based", re.compile(r"\b(based in|city and country)\b", re.I)),
    ("work mode", re.compile(r"\b(remote|hybrid|on-?site|work mode)\b", re.I)),
    ("relocation", re.compile(r"\breloca\w*", re.I)),
    ("pay expectation", re.compile(r"\b(pay|salary|compensation)\b", re.I)),
    ("availability", re.compile(r"\b(notice period|start date|can start)\b", re.I)),
    ("employment type", re.compile(r"\bemployment type\b", re.I)),
    (
        "target roles",
        re.compile(r"\b(job titles|kinds? of role|roles they want)\b", re.I),
    ),
    (
        "work authorization",
        re.compile(r"\b(sponsorship|authori[sz]ation|work in each)\b", re.I),
    ),
    ("certifications", re.compile(r"\bcertifications?\b", re.I)),
)
_TOPIC_PATTERNS = dict(_TOPICS)
DETAIL_COVERED_SIMILARITY = 0.5


def detail_already_covered(
    detail: str, *, known: KnownFacts, asked_before: list[str]
) -> bool:
    """True when a missing-detail hint was already answered somewhere.

    The hint comes from the saved profile, which can lag the conversation:
    the candidate may have answered it on the voice call or earlier in the
    chat before the profile writer caught up. Eve must not ask it again.
    """
    for topic, pattern in _DETAIL_TOPICS:
        if not pattern.search(detail):
            continue
        if topic in known.facts:
            return True
        question_pattern = _TOPIC_PATTERNS.get(topic)
        if question_pattern and any(
            question_pattern.search(question) for question in asked_before
        ):
            return True
    return any(
        _similarity(detail, question) >= DETAIL_COVERED_SIMILARITY
        for question in asked_before
    )


def remove_questions(reply: str, questions: list[str]) -> str:
    remaining = [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", reply.strip())
        if sentence not in questions
    ]
    return " ".join(remaining).strip()


async def _revisits_answered_topic(
    question: str,
    answered: str,
    latest_message: str,
    *,
    candidate_id: str,
    session_id: str,
) -> bool:
    """Use the LLM to catch paraphrased follow-ups the lexical check misses."""
    if not answered or not question:
        return False
    try:
        verdict = await _complete(
            [
                {
                    "role": "system",
                    "content": (
                        "You review a career chat question. Reply only YES or NO. "
                        "YES if the proposed question asks for another detail about "
                        "a subject already explored in the answered exchanges, or "
                        "reasks a declined question. NO if it seeks a genuinely new "
                        "job-search fact or the candidate explicitly invited this "
                        "follow-up in their latest message."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "answered_exchanges": answered,
                            "latest_message": latest_message,
                            "proposed_question": question,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        return False
    return verdict.strip().upper() == "YES"


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

_THINK = re.compile(r"<think\b[^>]*>.*?(</think>|$)", re.I | re.S)


def clean_reply(content: str) -> str:
    """Plain conversational text: drop reasoning tags and stray markdown."""
    value = _THINK.sub("", content or "")
    value = re.sub(r"\*\*(.+?)\*\*", r"\1", value)
    value = re.sub(r"^\s*#{1,6}\s*", "", value, flags=re.M)
    value = re.sub(r"^\s*[-*•]\s+", "", value, flags=re.M)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


# A normal reply takes two to eight seconds. One that hangs is asked for again
# instead of keeping them waiting for the provider's own timeout.
CHAT_CALL_SECONDS = 25
RATE_LIMIT_PAUSE_SECONDS = 3


async def _live_call(create: Callable[[], Awaitable[Any]]) -> Any:
    """One model call someone is waiting for, tried twice."""
    try:
        return await asyncio.wait_for(create(), CHAT_CALL_SECONDS)
    except TimeoutError:
        logger.warning("[eve-chat] slow model call, asking again")
    except SarvamRateLimitError:
        # Sarvam's limit is short-lived; a small wait beats a lost reply.
        await asyncio.sleep(RATE_LIMIT_PAUSE_SECONDS)
    return await asyncio.wait_for(create(), CHAT_CALL_SECONDS)


async def _complete_json(
    messages: list[dict[str, str]], *, candidate_id: str, session_id: str
) -> str:
    """One deterministic JSON completion (temperature 0) for the edit planner."""
    service = _service()
    response = await _live_call(
        lambda: service.openai_client.chat.completions.create(
            model=service.SARVAM_MODEL,
            messages=messages,
            temperature=0,
            max_tokens=COMMAND_PLANNER_MAX_TOKENS,
            reasoning_effort=None,
            response_format={"type": "json_object"},
            _telemetry={
                "workflow": "chat_profile_commands",
                "function_name": "eve_v3_profile_commands",
                "candidate_id": candidate_id,
                "session_id": session_id,
                "endpoint": "/api/chat",
            },
        )
    )
    return response.choices[0].message.content or ""


def _progress_reporter(request: Any) -> command_service.ProgressReporter | None:
    """Record live progress on this chat request for the client to poll."""
    request_id = getattr(request, "request_id", None)
    if not request_id:
        return None
    service = _service()
    params = {
        "cid": str(request.candidate_id),
        "sid": request.session_id,
        "rid": request_id,
    }

    async def report(stage: str, label: str) -> None:
        async with service.SessionLocal() as db:
            await db.execute(
                text(
                    "UPDATE candidate_chat_requests "
                    "SET edit_progress = CAST(:progress AS jsonb), updated_at = now() "
                    "WHERE candidate_id = :cid AND session_id = :sid "
                    "AND request_id = :rid"
                ),
                {
                    **params,
                    "progress": json.dumps(
                        {"stage": stage, "label": label}, ensure_ascii=False
                    ),
                },
            )
            await db.commit()

    return report


async def _run_profile_commands(
    message: str,
    candidate_id: str,
    session_id: str,
    recent: list[dict[str, Any]],
    *,
    report: command_service.ProgressReporter | None = None,
) -> command_service.CommandOutcome:
    """Apply any explicit profile edit in ``message`` before Eve replies."""
    service = _service()
    runner = eve_runner._deps()

    async def complete_json(messages: list[dict[str, str]]) -> str:
        return await _complete_json(
            messages, candidate_id=candidate_id, session_id=session_id
        )

    return await command_service.execute_chat_commands(
        candidate_id,
        message,
        [
            {"role": str(item.get("role")), "content": str(item.get("content") or "")}
            for item in recent
            if isinstance(item, dict)
        ],
        complete_json=complete_json,
        get_profile_payload=service._get_candidate_profile_payload,
        session_factory=runner.session_factory,
        increment_matching_profile_revision=runner.increment_matching_profile_revision,
        invalidate_profile_cache=service.profile_cache.invalidate,
        report=report,
    )


async def _apply_experience_offer(
    offer: dict[str, Any],
    candidate_id: str,
    *,
    report: command_service.ProgressReporter | None = None,
) -> command_service.CommandOutcome:
    """Add the experience line the candidate just said yes to."""
    service = _service()
    runner = eve_runner._deps()
    return await command_service.apply_experience_offer(
        candidate_id,
        offer,
        get_profile_payload=service._get_candidate_profile_payload,
        session_factory=runner.session_factory,
        increment_matching_profile_revision=runner.increment_matching_profile_revision,
        invalidate_profile_cache=service.profile_cache.invalidate,
        report=report,
    )


async def _apply_checked_edit(
    check: dict[str, Any],
    candidate_id: str,
    *,
    report: command_service.ProgressReporter | None = None,
) -> command_service.CommandOutcome:
    """Save the edit Eve double-checked, now that the candidate said yes."""
    service = _service()
    runner = eve_runner._deps()
    return await command_service.apply_checked_edit(
        candidate_id,
        list(check.get("pending") or []),
        get_profile_payload=service._get_candidate_profile_payload,
        session_factory=runner.session_factory,
        increment_matching_profile_revision=runner.increment_matching_profile_revision,
        invalidate_profile_cache=service.profile_cache.invalidate,
        report=report,
    )


def _describe_value(value: Any) -> str:
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return json.dumps(value, ensure_ascii=False)


def profile_command_note(outcome: command_service.CommandOutcome) -> str:
    """System note telling Eve exactly what happened to the profile this turn."""
    if outcome.status in {"applied", "partial"}:
        lines = []
        for change in outcome.changes:
            before, after = change.get("before"), change.get("after")
            if before is not None and after is not None:
                lines.append(
                    f"{change['label']}: {_describe_value(before)} -> "
                    f"{_describe_value(after)}"
                )
            elif after is not None:
                lines.append(f"{change['label']}: added {_describe_value(after)}")
            else:
                lines.append(f"{change['label']}: removed {_describe_value(before)}")
        note = (
            "\nPROFILE EDIT ALREADY SAVED. Their change is on their profile right "
            "now and highlighted there: "
            + "; ".join(lines)
            + ". Tell them it is done the way a person would, naturally and "
            'briefly, mentioning the new value (for example "Done, your end date '
            'at TCS now says March 2023."). A card under your message lists every '
            "change, so do not read them all out. Do not say it will be updated "
            "later and do not ask them to confirm it again. If it naturally leads "
            "somewhere useful, you can say one more thing; otherwise stop there."
        )
        if outcome.problems:
            note += (
                " These parts were NOT applied: "
                + " ".join(outcome.problems)
                + " Say so plainly and ask what they want instead."
            )
        return note
    if outcome.status == "offer" and outcome.offer:
        role = outcome.offer.get("label") or "one of their roles"
        return (
            "\nEXPERIENCE LINE OFFERED, NOT SAVED. The candidate told you something "
            f"about their work as {role}. "
            "Nothing was added to their profile yet. React to what they said like "
            "a person would, then ask if you should add this line to that role, "
            f'quoting it exactly: "{outcome.offer.get("text")}". End on that one '
            "question. Do not say it was added and do not ask anything else."
        )
    if outcome.status == "declined":
        return (
            "\nEXPERIENCE LINE NOT ADDED. The candidate said no to adding the line "
            "you offered, so nothing was added. Acknowledge it in a few words and "
            "move on; do not offer it again."
        )
    if outcome.status == "clarify":
        return (
            "\nPROFILE EDIT NOT MADE YET. The candidate asked to change their profile, "
            "but nothing was changed because one thing is missing or unclear: "
            f"{outcome.clarification} Ask them for it in your own words, briefly, "
            "the way a person would. Do not claim anything was saved."
        )
    if outcome.status == "check":
        return (
            "\nPROFILE EDIT HELD UNTIL THEY CONFIRM. The candidate's message reads "
            "like a profile change, but it may be a slip or you may have misread "
            "it, so nothing was saved yet. What you would change: "
            f"{outcome.clarification} Say back in your own words what you "
            "understood and ask if that is right, like a person double-checking "
            '("Just to check, you mean ... ?"). Keep it light, never suggest they '
            "made a mistake, and end on that one yes-or-no question. If they say "
            "yes it is saved straight away."
        )
    if outcome.status == "check_declined":
        return (
            "\nHELD EDIT NOT SAVED. You checked whether you understood a profile "
            "change and they said no, so nothing was changed. Acknowledge it in a "
            "few natural words and ask what they meant."
        )
    if outcome.status == "undo_options":
        return (
            "\nUNDO REQUESTED, NOTHING UNDONE YET. The candidate wants to undo "
            "earlier profile edits. A list of their recent edits, with a tick box "
            "for each, is shown right under your message. In one short sentence, "
            "ask them to tick the changes to undo and press Undo. Do not list the "
            "edits yourself, do not ask a question about anything else and never "
            "say anything was restored or deleted."
        )
    if outcome.status == "undo_empty":
        return (
            "\nUNDO REQUESTED, BUT THERE IS NOTHING TO UNDO. The candidate has made "
            "no profile edits in this chat that can be undone. Say so plainly in "
            "one sentence and ask what they would like their profile to say."
        )
    if outcome.status == "unsupported":
        return edit_limits.note(outcome.clarification)
    if outcome.status == "refused":
        return (
            "\nPROFILE EDIT REFUSED. Nothing was saved. Explain kindly, in one or two "
            f"sentences: {outcome.refusal}"
        )
    if outcome.status == "failed":
        detail = (" " + " ".join(outcome.problems)) if outcome.problems else ""
        return (
            "\nPROFILE EDIT FAILED. If the candidate asked to change their profile, "
            "say plainly that the change was not saved this time and ask them to send "
            f"it again.{detail} Never claim it was saved."
        )
    return (
        "\nNo direct profile edit was made for this message. Never claim that you "
        "changed, saved, noted or updated their profile, and never promise to add, "
        "update or save anything later: nothing happens after this reply. If they "
        "seem to want a profile change but did not say exactly what it should say, "
        "ask for that one detail."
    )


async def _complete(
    messages: list[dict[str, str]], *, candidate_id: str, session_id: str
) -> str:
    reply = await _complete_once(
        messages,
        candidate_id=candidate_id,
        session_id=session_id,
        reasoning_effort=CHAT_REASONING_EFFORT,
    )
    if not reply and CHAT_REASONING_EFFORT is not None:
        # Reasoning used up the token budget; answer once more without it.
        logger.info("[eve-chat] empty reply, retrying without reasoning")
        reply = await _complete_once(
            messages,
            candidate_id=candidate_id,
            session_id=session_id,
            reasoning_effort=None,
        )
    if not reply:
        raise HTTPException(
            status_code=503, detail="Eve couldn't reply just now. Please try again."
        )
    return reply


async def _complete_once(
    messages: list[dict[str, str]],
    *,
    candidate_id: str,
    session_id: str,
    reasoning_effort: str | None,
) -> str:
    service = _service()
    try:
        response = await _live_call(
            lambda: service.openai_client.chat.completions.create(
                model=service.SARVAM_MODEL,
                messages=messages,
                temperature=CHAT_TEMPERATURE,
                max_tokens=CHAT_MAX_TOKENS,
                reasoning_effort=reasoning_effort,
                _telemetry={
                    "workflow": "chat_generation",
                    "function_name": "eve_v3_chat_turn",
                    "candidate_id": candidate_id,
                    "session_id": session_id,
                    "endpoint": "/api/chat",
                },
            )
        )
        content = response.choices[0].message.content or ""
    except Exception as error:
        logger.warning(
            "[eve-chat] provider failure candidate=%s error=%s",
            candidate_id,
            type(error).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail="Eve couldn't reply just now. Please try again.",
        ) from error
    return clean_reply(content)


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


@dataclass
class ChatContext:
    system_prompt: str
    history: list[dict[str, str]]
    voice_transcript: str
    known: KnownFacts
    # CONFUSED_TURN when they did not understand Eve's last message, else "".
    # Set per turn by chat_turn.
    turn: str = ""
    candidate_name: str = ""
    # The matches the candidate can open now (rows from load_job_rows).
    jobs: list[dict[str, Any]] = field(default_factory=list)
    # Open story questions (story_review.prepared_questions), most important
    # first, and the one question this reply ends with. Set per turn.
    prepared: list[dict[str, Any]] = field(default_factory=list)
    # True when ``prepared`` is a full question plan: then it is the only
    # list of questions; otherwise the code's search details follow it.
    plan_active: bool = False
    # Profile strength, and the meter's details still missing below Strong
    # that the resume does not already answer (see ``profile_gaps``).
    strength: int = 0
    profile_gaps: list[dict[str, Any]] = field(default_factory=list)
    next_question: NextQuestion | None = None
    # Eve's private memory with her question sheet (app.profile.eve_memory).
    # When set it alone decides what is asked and what is already answered;
    # the word patterns below are only for a candidate she has not read yet.
    memory: eve_memory.Memory | None = None
    # False while a new resume or call has not been read into the memory.
    memory_fresh: bool = True
    # They just shared something private (set per turn by chat_turn).
    private_turn: bool = False
    # Brings a stored memory in line with the profile as this turn saw it.
    memory_sync: Callable[[eve_memory.Memory], None] | None = None


async def _load_preferences(candidate_id: str) -> dict[str, Any]:
    service = _service()
    async with service.SessionLocal() as db:
        result = await db.execute(
            text(
                "SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"
            ),
            {"cid": candidate_id},
        )
        row = result.mappings().fetchone()
    return dict(row) if row else {}


async def _load_certificates(candidate_id: str) -> list[dict[str, Any]]:
    """Uploaded certificate files, which count toward the profile meter."""
    service = _service()
    try:
        async with service.SessionLocal() as db:
            result = await db.execute(
                text(
                    "SELECT id, file_name FROM candidate_certificates "
                    "WHERE candidate_id = :cid"
                ),
                {"cid": candidate_id},
            )
            rows = result.fetchall()
    except Exception:
        return []
    return [{"id": str(row[0]), "file_name": row[1]} for row in rows]


async def _load_billing_snapshot(candidate_id: str) -> dict[str, Any]:
    """Read candidate-owned billing facts without exposing payment identifiers."""
    service = _service()
    try:
        async with service.SessionLocal() as db:
            result = await db.execute(
                text(
                    "SELECT plan_name, status, starts_at, expires_at "
                    "FROM candidate_subscriptions WHERE candidate_id = :cid "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"cid": candidate_id},
            )
            subscription = result.mappings().first()
            payments = await db.execute(
                text(
                    "SELECT status, amount_paise, created_at "
                    "FROM candidate_payment_attempts WHERE candidate_id = :cid "
                    "ORDER BY created_at DESC LIMIT 5"
                ),
                {"cid": candidate_id},
            )
            payment_rows = payments.mappings().all()
    except Exception:
        logger.warning("[eve-chat] billing context unavailable", exc_info=True)
        return {"available": False}
    active = bool(
        subscription
        and subscription["status"] == "active"
        and subscription["expires_at"]
        and subscription["expires_at"] > datetime.now(UTC)
    )
    return {
        "available": True,
        "plan": subscription["plan_name"] if active else "Free",
        "status": "Active" if active else "Free",
        "subscription_start": subscription["starts_at"].isoformat()
        if active and subscription["starts_at"]
        else None,
        "subscription_expiry": subscription["expires_at"].isoformat()
        if active and subscription["expires_at"]
        else None,
        "latest_payment_status": payment_rows[0]["status"]
        if payment_rows
        else "not_started",
        "recent_payments": [
            {
                "status": row["status"],
                "amount_inr": row["amount_paise"] / 100,
                "date": row["created_at"].date().isoformat()
                if row["created_at"]
                else None,
            }
            for row in payment_rows
        ],
    }


async def _load_application_feedback(candidate_id: str) -> list[dict[str, Any]]:
    service = _service()
    try:
        async with service.SessionLocal() as db:
            rows = await db.execute(
                text(
                    "SELECT jd.title, jd.company_name, f.reason_code, f.note, "
                    "f.updated_at FROM candidate_application_feedback f "
                    "JOIN candidate_job_recommendations r "
                    "ON r.id = f.recommendation_id "
                    "AND r.candidate_id = f.candidate_id "
                    "JOIN job_descriptions jd ON jd.id = r.job_id "
                    "WHERE f.candidate_id = :cid "
                    "ORDER BY f.updated_at DESC LIMIT 12"
                ),
                {"cid": candidate_id},
            )
            return [dict(row) for row in rows.mappings().all()]
    except Exception:
        logger.warning("[eve-chat] application feedback unavailable", exc_info=True)
        return []


MAX_CONTEXT_JOBS = 8
MAX_CONTEXT_PASSED_JOBS = 5
MAX_CONTEXT_TRACKED_JOBS = 8
_JOB_REASON_CHARS = 220
_JOB_REQUIREMENTS_CHARS = 260
_JOB_SKILLS = 8
# The job the candidate asks about gets its posting in full, within reason.
_FOCUSED_JOB_CHARS = 2500


def _has_active_subscription(candidate: dict[str, Any]) -> bool:
    try:
        from app.billing.service import _has_active_subscription as check

        return bool(check(candidate))
    except Exception:
        return False


def _structured(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("structured_data")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _plain(value: Any, limit: int) -> str:
    """One line of text from a string or list, cut at a word boundary."""
    if isinstance(value, list):
        value = "; ".join(str(item) for item in value if str(item or "").strip())
    text_value = " ".join(str(value or "").split())
    if len(text_value) <= limit:
        return text_value
    return text_value[:limit].rsplit(" ", 1)[0] + "…"


def _job_experience(row: dict[str, Any]) -> str:
    value = str(row.get("experience_required") or "").strip()
    if not value:
        return str(row.get("experience_level") or "").strip()
    return f"{value} years" if re.fullmatch(r"\d+(\.\d+)?\+?", value) else value


def _job_skills(row: dict[str, Any]) -> list[str]:
    return (
        _names(_structured(row).get("ai_key_skills"), "name")
        or _names(row.get("skills_required"), "name")
    )[:_JOB_SKILLS]


def _job_requirements(row: dict[str, Any], limit: int) -> str:
    return _plain(
        _structured(row).get("ai_requirements_summary") or row.get("requirements"),
        limit,
    )


def _job_line(row: dict[str, Any]) -> str:
    title = str(row.get("title") or "").strip()
    if not title:
        return ""
    parts = [title]
    company = str(row.get("company_name") or "").strip()
    if company:
        parts[0] = f"{title} at {company}"
    for key in ("location", "remote_policy", "employment_type", "salary_range"):
        value = str(row.get(key) or "").strip()
        if value:
            parts.append(value)
    experience = _job_experience(row)
    if experience:
        parts.append(f"experience asked: {experience}")
    skills = _job_skills(row)
    if skills:
        parts.append("key skills: " + ", ".join(skills))
    requirements = _job_requirements(row, _JOB_REQUIREMENTS_CHARS)
    if requirements:
        parts.append(f"requirements: {requirements}")
    reason = " ".join(str(row.get("match_reason") or "").split())[:_JOB_REASON_CHARS]
    if reason:
        parts.append(f"why it matched: {reason}")
    status = (
        "applied" if row.get("applied_at") else "saved" if row.get("tracked_at") else ""
    )
    if status:
        parts.append(f"candidate has {status} it")
    return "- " + "; ".join(parts)


async def load_job_rows(
    candidate_id: str, candidate: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The matches the candidate can open now, and the ones they passed on.

    Read-only. A free candidate sees only the matches they have unlocked,
    saved or applied to, so Eve never reveals a locked match. Any failure
    (an older schema, a slow query) leaves Eve without jobs, never without a
    reply.
    """
    from app.job_ingestion.lifecycle import candidate_visible_where

    service = _service()
    subscribed = _has_active_subscription(candidate)
    access_clause = (
        ""
        if subscribed
        else """
          AND (cjr.applied_at IS NOT NULL OR cjr.tracked_at IS NOT NULL
               OR EXISTS (
                   SELECT 1 FROM candidate_daily_job_access access
                   WHERE access.candidate_id = cjr.candidate_id
                     AND access.recommendation_id = cjr.id))"""
    )
    try:
        async with service.SessionLocal() as db:
            matches = await db.execute(
                text(f"""
                    SELECT jd.title, jd.company_name, jd.location, jd.remote_policy,
                           jd.employment_type, jd.salary_range, cjr.match_reason,
                           cjr.applied_at, cjr.tracked_at,
                           jd.experience_required, jd.experience_level,
                           jd.skills_required, jd.requirements,
                           jd.responsibilities, jd.description, jd.structured_data
                    FROM candidate_job_recommendations cjr
                    JOIN job_descriptions jd ON jd.id = cjr.job_id
                    WHERE cjr.candidate_id = :cid
                      AND cjr.hidden_at IS NULL
                      AND {candidate_visible_where("jd")}
                      AND COALESCE(jd.opportunity_type, 'jobs') = 'jobs'
                      {access_clause}
                    ORDER BY cjr.recommendation_rank ASC NULLS LAST,
                             cjr.match_score DESC NULLS LAST
                    LIMIT {MAX_CONTEXT_JOBS}
                """),
                {"cid": candidate_id},
            )
            match_rows = [dict(row) for row in matches.mappings().fetchall()]
    except Exception:
        logger.warning("[eve-chat] job context unavailable", exc_info=True)
        match_rows = []
    try:
        async with service.SessionLocal() as db:
            passed = await db.execute(
                text(f"""
                    SELECT jd.title, jd.company_name, cjr.hidden_reason
                    FROM candidate_job_recommendations cjr
                    JOIN job_descriptions jd ON jd.id = cjr.job_id
                    WHERE cjr.candidate_id = :cid AND cjr.hidden_at IS NOT NULL
                      AND COALESCE(cjr.hidden_reason, '') <> 'replaced'
                    ORDER BY cjr.hidden_at DESC
                    LIMIT {MAX_CONTEXT_PASSED_JOBS}
                """),
                {"cid": candidate_id},
            )
            passed_rows = [dict(row) for row in passed.mappings().fetchall()]
    except Exception:
        logger.warning("[eve-chat] passed-job context unavailable", exc_info=True)
        passed_rows = []
    # Jobs they saved or applied to are theirs whatever their rank, so Eve can
    # talk about them even when they fall outside the top matches.
    try:
        async with service.SessionLocal() as db:
            tracked = await db.execute(
                text(f"""
                    SELECT jd.title, jd.company_name, jd.location, jd.remote_policy,
                           jd.employment_type, jd.salary_range, cjr.match_reason,
                           cjr.applied_at, cjr.tracked_at,
                           jd.experience_required, jd.experience_level,
                           jd.skills_required, jd.requirements,
                           jd.responsibilities, jd.description, jd.structured_data
                    FROM candidate_job_recommendations cjr
                    JOIN job_descriptions jd ON jd.id = cjr.job_id
                    WHERE cjr.candidate_id = :cid
                      AND (cjr.applied_at IS NOT NULL OR cjr.tracked_at IS NOT NULL)
                    ORDER BY COALESCE(cjr.applied_at, cjr.tracked_at) DESC
                    LIMIT {MAX_CONTEXT_TRACKED_JOBS}
                """),
                {"cid": candidate_id},
            )
            tracked_rows = [dict(row) for row in tracked.mappings().fetchall()]
    except Exception:
        logger.warning("[eve-chat] saved-job context unavailable", exc_info=True)
        tracked_rows = []
    seen = {_job_key(row) for row in match_rows}
    match_rows.extend(row for row in tracked_rows if _job_key(row) not in seen)
    return match_rows, passed_rows


def _job_key(row: dict[str, Any]) -> tuple[str, str]:
    return (
        str(row.get("title") or "").strip().lower(),
        str(row.get("company_name") or "").strip().lower(),
    )


def format_job_context(
    match_rows: list[dict[str, Any]], passed_rows: list[dict[str, Any]]
) -> str:
    lines = [line for line in (_job_line(row) for row in match_rows) if line]
    passed_lines = []
    for row in passed_rows:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        company = str(row.get("company_name") or "").strip()
        reason = " ".join(str(row.get("hidden_reason") or "").split())[:160]
        passed_lines.append(
            "- "
            + (f"{title} at {company}" if company else title)
            + (f"; their reason: {reason}" if reason else "")
        )
    sections = []
    if lines:
        sections.append(
            "Matches they can open now (requirements are as the employer "
            "posted them):\n" + "\n".join(lines)
        )
    if passed_lines:
        sections.append("Recently marked Not for me:\n" + "\n".join(passed_lines))
    return "\n".join(sections)


async def load_job_context(candidate_id: str, candidate: dict[str, Any]) -> str:
    """The matches the candidate can already open on the New jobs tab."""
    return format_job_context(*await load_job_rows(candidate_id, candidate))


def focused_job(jobs: list[dict[str, Any]], message: str) -> dict[str, Any] | None:
    """The listed match the candidate's message names, by company or title."""
    text_value = (message or "").lower()
    if not text_value:
        return None
    for row in jobs:
        company = str(row.get("company_name") or "").strip().lower()
        if len(company) >= 3 and re.search(
            rf"(?<![a-z0-9]){re.escape(company)}(?![a-z0-9])", text_value
        ):
            return row
    for row in jobs:
        title = str(row.get("title") or "").strip().lower()
        if len(title) >= 6 and title in text_value:
            return row
    return None


def focused_job_note(row: dict[str, Any] | None) -> str:
    """The full posting of the job the candidate is asking about."""
    if not row:
        return ""
    title = str(row.get("title") or "").strip()
    company = str(row.get("company_name") or "").strip()
    lines = [
        "\n\n# The job they are asking about",
        f"{title} at {company}" if company else title,
    ]
    experience = _job_experience(row)
    if experience:
        lines.append(f"Experience asked: {experience}")
    skills = _job_skills(row)
    if skills:
        lines.append("Key skills: " + ", ".join(skills))
    for label, value in (
        ("Requirements", _job_requirements(row, _FOCUSED_JOB_CHARS)),
        ("Responsibilities", _plain(row.get("responsibilities"), _FOCUSED_JOB_CHARS)),
        ("Description", _plain(row.get("description"), _FOCUSED_JOB_CHARS)),
    ):
        if value:
            lines.append(f"{label}: {value}")
    lines.append(
        "Answer from this posting: say what the job is, what it asks for, and "
        "how their resume and profile compare, plainly naming what they have "
        "and what is missing. Never invent a requirement that is not listed."
    )
    return "\n".join(lines)


def _meter(
    candidate: dict[str, Any], raw: dict[str, Any], preferences: dict[str, Any]
) -> dict[str, Any]:
    """The same profile-strength detail the dashboard shows."""
    try:
        from profile_strength_service import calculate_profile_strength_v2

        return calculate_profile_strength_v2(candidate, raw, preferences or None)
    except Exception:
        logger.warning("[eve-chat] profile strength failed", exc_info=True)
        return {}


def _strength(
    candidate: dict[str, Any],
    raw: dict[str, Any],
    preferences: dict[str, Any] | None = None,
    meter: dict[str, Any] | None = None,
) -> tuple[int, str]:
    detail = meter if meter is not None else _meter(candidate, raw, preferences or {})
    percent = int(detail.get("percent") or 0)
    label = str(detail.get("label") or "")
    if not label:
        from app.profile.profile_meter import label_for

        label = label_for(percent)
    return percent, label


def story_notes(
    candidate: dict[str, Any],
    writer: dict[str, Any],
    review: Any,
    *,
    known: KnownFacts,
    asked_before: list[str],
) -> str:
    """The prepared questions Eve has not raised yet, as system-note text.

    Timeline facts come from the profile as it is now; the last story review
    adds its own observations and says which ones are already answered. A
    question Eve already asked in this chat or on the call is left out even
    before the next review catches up.
    """
    return story_review.format_prepared_notes(
        story_questions(
            candidate, writer, review, known=known, asked_before=asked_before
        ),
        plan=story_review.is_plan(eve_context._as_dict(review)),
    )


def story_questions(
    candidate: dict[str, Any],
    writer: dict[str, Any],
    review: Any,
    *,
    known: KnownFacts,
    asked_before: list[str],
    said: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The open questions, in the order Eve raises them (see ``story_notes``).

    With a question plan this is everything still missing: story, search
    details and checks. The plan lags a turn behind, so a search detail
    already saved on the profile, or said by the candidate in any words the
    answer patterns recognise, is left out at once. The planner numbers its
    own, check and role questions afresh on every run, so the id Eve stored
    when she asked one says nothing next time: one close to a question she
    already asked is left out, so it is never asked twice.
    """
    prepared = story_review.prepared_questions(
        story_review.candidate_timeline(candidate, writer),
        eve_context._as_dict(review),
        skip=lambda ask: detail_already_covered(
            ask, known=known, asked_before=asked_before
        ),
    )
    return [
        item
        for item in prepared
        if not (
            item.get("kind") == "search"
            and search_detail_known(str(item.get("topic") or ""), known, said or [])
        )
        and not (
            item.get("kind") in _RENUMBERED_KINDS
            and any(
                _similarity(str(item.get("ask") or ""), question)
                >= OWN_STORY_ASKED_SIMILARITY
                for question in asked_before
            )
        )
    ]


OWN_STORY_ASKED_SIMILARITY = 0.35
# Plan items whose ids change between planner runs.
_RENUMBERED_KINDS = frozenset({"own", "check", "role"})


def search_detail_known(topic: str, known: KnownFacts, said: list[str]) -> bool:
    """True when a search detail is saved, said, or does not apply."""
    if topic in known.facts:
        return True
    if topic == "work authorization" and not known.foreign_countries:
        return True  # only matters for roles abroad
    answer = _ANSWER_PATTERNS.get(topic)
    return bool(answer and any(answer.search(line) for line in said))


# Meter dimensions whose gaps are search details: the question plan, or the
# code's own search list, already covers them.
_SEARCH_DIMENSIONS = frozenset(
    {"target_direction", "location_auth", "comp_logistics", "preferences"}
)
# With a question plan these are on it too (why looking now, certifications).
_PLAN_DIMENSIONS = frozenset({"story_motivation", "education_credentials"})
# Below Strong, Eve keeps asking for what would raise the profile.
STRONG_PERCENT = 90


def profile_gaps(
    meter: dict[str, Any] | None,
    writer: dict[str, Any],
    *,
    percent: int,
    plan_active: bool,
    covered: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """What would lift the profile to Strong, as questions Eve can still ask.

    The search details come from the plan or the code's list, so only the
    meter's other gaps are kept, and never one the resume already answers
    or the candidate already covered. Empty once the profile is Strong.
    """
    if percent >= STRONG_PERCENT:
        return []
    items = ((meter or {}).get("ninety_percent_guidance") or {}).get("items") or []
    skip = _SEARCH_DIMENSIONS | (_PLAN_DIMENSIONS if plan_active else frozenset())
    gaps: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda entry: -float(entry.get("points") or 0)):
        detail = str(item.get("question") or "").strip()
        topic = str(item.get("topic_id") or "")
        if not detail or topic in skip:
            continue
        if eve_context.resume_answers(detail, writer) or (covered and covered(detail)):
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", detail.lower()).strip("-")[:40]
        gaps.append(
            {
                "id": f"profile:{topic}:{slug}",
                "kind": "profile",
                "about": detail,
                "ask": _as_question(detail),
            }
        )
    return gaps


def _as_question(detail: str) -> str:
    """A meter detail ("what they own in their most recent role") as a question."""
    text_value = re.sub(r"\btheir\b", "your", detail)
    text_value = re.sub(r"\bthey\b", "you", text_value)
    text_value = re.sub(r"\bthem\b", "you", text_value)
    return f"Could you tell me {text_value.rstrip('.?')}?"


def _said(history: list[dict[str, Any]], voice: str) -> list[str]:
    """Everything the candidate said, in chat and on the voice call."""
    lines = [
        str(item.get("content") or "") for item in history if item.get("role") == "user"
    ]
    lines.extend(
        line[len("Caller:") :]
        for line in (voice or "").splitlines()
        if line.startswith("Caller:")
    )
    return lines


def chat_system_prompt(rendered_prompt: str) -> str:
    """The filled chat prompt, then the app guide, then the conversation plan."""
    return (
        rendered_prompt + APP_GUIDE + "\n\n# Current conversation plan\n" + SEARCH_PLAN
    )


def sheet_questions(memory: eve_memory.Memory) -> list[dict[str, Any]]:
    """The questions still open on Eve's sheet, in the shape of the plan."""
    return [
        {
            "id": item["id"],
            "kind": item["kind"],
            "topic": item["topic"],
            "observation": item["about"],
            "ask": item["ask"],
            "priority": item["priority"],
        }
        for item in eve_memory.still_open(memory, datetime.now(UTC))
    ]


async def build_context(
    candidate_id: str, memory: eve_memory.Memory | None = None
) -> ChatContext:
    """Everything Eve knows for one reply.

    With ``memory`` her question sheet decides what is open; it is brought in
    line with the profile here, so an edit saved a moment ago counts.
    """
    service = _service()
    candidate = await service._get_candidate_row(candidate_id)
    raw = service._parse_raw_data(candidate.get("raw_data"))
    writer = eve_context._as_dict(raw.get("profile_writer"))
    eve_ai_state = eve_context._as_dict(raw.get("eve_ai"))
    analyst = eve_context._as_dict(eve_ai_state.get("analyst"))
    preferences = await _load_preferences(candidate_id)
    voice = await eve_context.load_voice_transcript(service.SessionLocal, candidate_id)
    history, last_chat_at = await eve_context.load_chat_history(
        service.SessionLocal, candidate_id
    )
    not_suitable = await eve_context.count_not_suitable_in_a_row(
        service.SessionLocal, candidate_id
    )

    display = eve_context._as_dict(writer.get("display"))
    filters = eve_context._as_dict(writer.get("filters"))
    summary = " ".join(
        part
        for part in (
            str(display.get("headline") or ""),
            str(display.get("summary") or ""),
        )
        if part
    )
    primary_role = resolve_primary_role(raw, preferences)
    titles = (
        [primary_role]
        if primary_role
        else (filters.get("target_titles") or preferences.get("preferred_roles") or [])
    )
    scoring_candidate = {
        **candidate,
        "candidate_certificates": await _load_certificates(candidate_id),
    }
    meter = _meter(scoring_candidate, raw, preferences)
    percent, label = _strength(candidate, raw, preferences, meter)
    known = KnownFacts.build(writer, preferences, candidate)
    # With her memory, a question is covered when it was answered there, not
    # because it was asked.
    asked_before = previous_questions(history, voice) if memory is None else []
    job_rows, passed_rows = await load_job_rows(candidate_id, candidate)
    job_matches = format_job_context(job_rows, passed_rows)
    review = eve_context._as_dict(eve_ai_state.get("story_review"))
    plan_active = story_review.is_plan(review)
    prepared = story_questions(
        candidate,
        writer,
        review,
        known=known,
        asked_before=asked_before,
        said=_said(history, voice),
    )
    gaps = profile_gaps(
        meter,
        writer,
        percent=int(percent or 0),
        plan_active=plan_active or memory is not None,
        covered=lambda detail: detail_already_covered(
            detail, known=known, asked_before=asked_before
        ),
    )
    memory_sync: Callable[[eve_memory.Memory], None] | None = None
    if memory is not None:
        timeline = story_review.candidate_timeline(candidate, writer)

        def memory_sync(stored: eve_memory.Memory) -> None:
            eve_memory.sync(
                stored,
                facts=timeline,
                known=known.facts,
                foreign=bool(known.foreign_countries),
                gaps=gaps,
            )

        memory_sync(memory)
        plan_active = True
        prepared = sheet_questions(memory)
        gaps = []  # on the sheet now, with everything else
    notes = eve_context.build_system_notes(
        prepared=story_review.format_prepared_notes(prepared, plan=plan_active),
        plan=plan_active,
        writer=writer,
        analyst=analyst,
        meter=meter,
        preferences=preferences,
        not_suitable_in_a_row=not_suitable,
        returning_after_break=eve_context.is_returning_after_break(last_chat_at),
        away=eve_context.away_for(last_chat_at),
        already_covered=lambda detail: detail_already_covered(
            detail, known=known, asked_before=asked_before
        ),
    )
    role_evaluation = validate_snapshot(
        eve_context._as_dict(eve_ai_state.get("role_evaluation")),
        role=primary_role,
        fingerprint=evidence_fingerprint(candidate, primary_role)
        if primary_role
        else "",
    )
    if role_evaluation:
        notes += (
            "\nRole-specific gaps from the latest validated evaluation:\n"
            + json.dumps(
                {
                    "role": role_evaluation.get("role"),
                    "missing": role_evaluation.get("missing", []),
                    "partially_demonstrated": role_evaluation.get(
                        "partially_demonstrated", []
                    ),
                    "underrepresented": role_evaluation.get("underrepresented", []),
                    # With a question plan, the planner already chose which
                    # of these questions are worth asking.
                    "questions": []
                    if plan_active
                    else role_evaluation.get("questions", []),
                },
                ensure_ascii=False,
            )
        )
    system_prompt = chat_system_prompt(
        eve_prompts.render_chat_prompt(
            current_date=datetime.now(UTC).strftime("%A, %B %d, %Y"),
            candidate_name=str(candidate.get("name") or ""),
            resume_text=eve_context.resume_text(candidate),
            voice_transcript=eve_context.keep_newest(
                voice, eve_context.VOICE_TRANSCRIPT_BUDGET
            ),
            profile_summary=summary,
            target_titles=", ".join(map(str, titles)),
            strength=str(percent),
            label=label,
            system_notes=notes,
            job_matches=job_matches,
        )
    )
    system_prompt += (
        "\n\n# Saved candidate facts\n"
        + (
            json.dumps(known.facts, ensure_ascii=False)
            if known.facts
            else "No structured search facts saved yet."
        )
        + "\nThese are saved facts, not a checklist. An absent field may still "
        "be answered "
        "in the resume, voice call, or conversation. Read those before asking. "
        + (
            eve_memory.note(memory)
            if memory is not None
            else "A refusal, uncertainty, or change of subject is a reason to move "
            "on, not to repeat the question.\n# Questions already discussed\n"
            + (answered_evidence(history, voice) or "None yet.")
        )
    )
    billing = await _load_billing_snapshot(candidate_id)
    application_feedback = await _load_application_feedback(candidate_id)
    system_prompt += (
        "\n# Live account and document state\n"
        "These facts belong to the authenticated candidate. Answer account questions "
        "from these facts directly. If a section is unavailable, say you cannot "
        "verify it right now; never guess. Do not expose internal identifiers.\n"
        "Billing: " + json.dumps(billing, ensure_ascii=False) + "\n"
        "Uploaded certificates: "
        + json.dumps(
            [item["file_name"] for item in scoring_candidate["candidate_certificates"]],
            ensure_ascii=False,
        )
        + "\nResume present: "
        + str(
            bool(
                candidate.get("resume_path")
                or candidate.get("parsed_resume_text")
                or candidate.get("resume_text")
            )
        )
        + "\nDiscuss a new or removed document when its change appears in the "
        "conversation notes. Ask one useful question about what it means for "
        "their search, without assuming its contents.\n"
    )
    system_prompt += (
        "\n# Candidate application feedback\n"
        + json.dumps(application_feedback, ensure_ascii=False, default=str)
        + "\nUse explicit objections to improve the search. A candidate who plans "
        "to apply later has not rejected the job. Ask one relevant follow-up "
        "when needed, acknowledge their answer, and do not repeat a question "
        "already answered in the conversation. Ask how suggestions are working "
        "once profile details are sufficient.\n"
    )
    # A replaced resume: what is new, and what to ask about it.
    system_prompt += resume_update.note(resume_update.pending(raw))
    return ChatContext(
        system_prompt=system_prompt,
        history=history,
        voice_transcript=voice,
        known=known,
        candidate_name=str(candidate.get("name") or ""),
        jobs=job_rows,
        prepared=prepared,
        plan_active=plan_active,
        strength=int(percent or 0),
        profile_gaps=gaps,
        memory=memory,
        memory_sync=memory_sync,
    )


async def load_memory(
    candidate_id: str, *, wait_seconds: float
) -> tuple[eve_memory.Memory | None, bool]:
    """Eve's memory once she has read the resume and every call; best-effort.

    Without it the chat falls back to its own word patterns.
    """
    try:
        return await eve_runner.ensure_memory(candidate_id, wait_seconds=wait_seconds)
    except Exception:
        logger.warning("[eve-chat] memory unavailable", exc_info=True)
        return None, False


async def context_with_memory(candidate_id: str, *, wait_seconds: float) -> ChatContext:
    memory, fresh = await load_memory(candidate_id, wait_seconds=wait_seconds)
    if memory is None:
        return await build_context(candidate_id)
    context = await build_context(candidate_id, memory=memory)
    context.memory_fresh = fresh
    return context


async def save_memory(
    context: ChatContext,
    candidate_id: str,
    *,
    asked: str = "",
    first: Callable[[eve_memory.Memory], None] | None = None,
) -> None:
    """Store what this turn learned and asked; best-effort.

    The changes are replayed on the stored memory, never written over it, so a
    planner run that finished meanwhile is kept.
    """
    if context.memory is None:
        return

    def change(stored: eve_memory.Memory) -> None:
        if first is not None:
            first(stored)
        if context.memory_sync is not None:
            context.memory_sync(stored)
        if asked:
            eve_memory.mark_asked(stored, asked)

    try:
        await eve_memory.update(_service().SessionLocal, candidate_id, change)
    except Exception:
        logger.warning(
            "[eve-chat] memory not saved candidate=%s", candidate_id, exc_info=True
        )


# ---------------------------------------------------------------------------
# Length: a reply is as long as a person would make it
# ---------------------------------------------------------------------------

# Eve decides how long a reply should be, the way a person does: a few words
# for "ok", a short paragraph for a real question or a worry. These limits
# only catch drafts that run away; they are not a target.
MAX_REPLY_CHARS = 700
MAX_QUESTION_CHARS = 200
MAX_REPLY_SENTENCES = 7
BREVITY_CORRECTION = (
    "That is longer than anyone would type in a chat. Say the same thing the "
    "way you would to a friend: shorter, plain words, no lists, at most one "
    f"question, under {MAX_REPLY_CHARS} characters. Keep the part that "
    "actually responds to them."
)
REPLY_NOTE = (
    "\n\n# How to write this reply\n"
    "Write like a real person typing in a chat, not like a system. Match them: "
    "a quick message gets a quick, warm reply; a question, a request for help "
    "or a worry gets a proper answer with specifics from their own resume, "
    "call, profile and matches, still in a few short sentences of plain text "
    "with no lists or headings. Use contractions and everyday words. It is "
    "fine to start with a natural reaction (oh nice, ah okay, makes sense), "
    "just do not start every reply the same way or reuse a line you already "
    "sent. React to the specifics of what they said, the way a friend who "
    "is genuinely interested would: pick up a detail, show you get why it "
    "matters, and when it fits, say in a few words what it means for their "
    "search. Take their answers at face value; never check them against "
    "their resume or ask them to confirm what they just told you. If they "
    "did not understand you, say it again more simply with a small example. "
    "Only if you truly cannot tell what they mean, ask one short question "
    "about that same thing. Ask at most one question. When a note names "
    "your next question, end with it in your own words after responding to "
    "what they said, unless they are saying goodbye; a short bridge from "
    "what they said to it makes it feel like a conversation, not a form. If "
    "they asked where something is or how the app works, answer from the app "
    "guide. If they asked about something outside their search and this "
    "app, follow the rules for questions outside the job search."
)


# ---------------------------------------------------------------------------
# "I didn't get you": asking the last question again is right, not a repeat
# ---------------------------------------------------------------------------

CONFUSED_TURN = "confused"
_CONFUSED = re.compile(
    r"\b(?:did\s*n[o']?t|didnt|do\s*n[o']?t|dont|not|can'?t|cannot)\s+"
    r"(?:get|understand|follow|catch)\s+(?:you|that|it|this|what you)\b"
    r"|\bwhat\s+do\s+you\s+mean\b|\bconfus(?:ed|ing)\b|^\s*huh\b"
    r"|\bcome\s+again\b|\bsay\s+(?:that\s+)?again\b"
    r"|^\s*\?+\s*$",
    re.I,
)


def turn_type(message: str) -> str:
    """CONFUSED_TURN when they did not understand Eve's last message, else "".

    Only the repeat check uses this: re-asking a question in simpler words is
    the right reply to "what do you mean?". How to reply is left to Eve.
    """
    text_value = (message or "").strip()
    if text_value and _CONFUSED.search(text_value):
        return CONFUSED_TURN
    return ""


# The details that matter for the job search, most useful first. Each key is
# a KnownFacts topic and each question matches that topic's pattern in
# _TOPICS, so once it is asked and answered (or skipped) it counts as asked
# and is never asked again.
_NEXT_STEP_QUESTIONS = (
    ("target roles", "What kind of role do you want next?"),
    ("where they are based", "Which city are you based in right now?"),
    ("work mode", "What work setup suits you best: remote, hybrid or in office?"),
    ("availability", "How soon could you start a new role?"),
    ("pay expectation", "What pay are you aiming for in your next role?"),
    ("relocation", "Would you relocate to another city for the right role?"),
    (
        "employment type",
        "Are you looking for full-time, contract or freelance work?",
    ),
    ("work authorization", "Do you need visa sponsorship to work in {country}?"),
    (
        "certifications",
        "Do you hold any certifications worth adding to your profile?",
    ),
)
# How a candidate's own words answer a topic before the profile writer has
# saved it ("I'm on a 30 day notice period"). Only topics whose answers are
# recognisable without guessing are listed.
_ANSWER_PATTERNS: dict[str, re.Pattern[str]] = {
    "work mode": _TOPIC_PATTERNS["work mode"],
    "relocation": _TOPIC_PATTERNS["relocation"],
    "availability": re.compile(
        r"\b(notice period|serving notice|immediate(ly)? (joiner|join|start)"
        r"|can (join|start))\b",
        re.I,
    ),
    "pay expectation": re.compile(
        r"\b(salary|ctc|lpa|lakhs?|per annum|compensation)\b", re.I
    ),
    "employment type": _TOPIC_PATTERNS["employment type"],
    "work authorization": _TOPIC_PATTERNS["work authorization"],
}
_NEXT_STEP_JOBS = "Want to look through the roles on your New jobs tab together?"
# Next steps once no detail is missing, tried in order, skipping any Eve has
# already offered so the candidate never sees the same line twice in a row.
_CLOSING_OFFERS = (
    _NEXT_STEP_JOBS,
    "How have the job suggestions felt so far? What should I improve?",
    "Is there anything else you'd like help with in your job search?",
    "Is there anything on your profile you'd like to change?",
)


def _candidate_lines(context: ChatContext, latest_message: str) -> list[str]:
    """Everything the candidate said, in chat and on the voice call."""
    lines = [
        str(item.get("content") or "")
        for item in context.history
        if item.get("role") == "user"
    ]
    lines.extend(
        line[len("Caller:") :]
        for line in (context.voice_transcript or "").splitlines()
        if line.startswith("Caller:")
    )
    if latest_message:
        lines.append(latest_message)
    return lines


def missing_questions(
    context: ChatContext, latest_message: str = ""
) -> list[tuple[str, str]]:
    """(topic, question) for every search detail not yet known, said or asked.

    A detail counts as answered when it is on file, when the candidate said
    it (in chat or on the call), or when Eve already asked about it and the
    candidate replied, even with "I don't know" or a change of subject.
    """
    history = list(context.history)
    if latest_message:
        history.append({"role": "user", "content": latest_message})
    asked = previous_questions(history, context.voice_transcript)
    said = _candidate_lines(context, latest_message)
    missing: list[tuple[str, str]] = []
    for topic, question in _NEXT_STEP_QUESTIONS:
        if topic in context.known.facts:
            continue
        if topic == "work authorization":
            if not context.known.foreign_countries:
                continue  # only matters for roles abroad
            question = question.format(
                country=" or ".join(context.known.foreign_countries[:2])
            )
        answer = _ANSWER_PATTERNS.get(topic)
        if answer and any(answer.search(line) for line in said):
            continue
        if find_repeats(
            question, known=context.known, asked_before=asked, latest_message=""
        ):
            continue
        missing.append((topic, question))
    return missing


def closing_offer(
    context: ChatContext, offers: tuple[str, ...] = _CLOSING_OFFERS
) -> str:
    """The first next-step offer Eve has not already made in this chat."""
    offered = " ".join(
        str(item.get("content") or "")
        for item in context.history
        if item.get("role") == "assistant"
    )
    return next((offer for offer in offers if offer not in offered), offers[0])


def next_step_question(context: ChatContext, latest_message: str) -> str:
    """The most useful question not yet answered or asked, else a next step."""
    missing = missing_questions(context, latest_message)
    return missing[0][1] if missing else closing_offer(context)


# A reply made only of these says nothing about what the candidate wrote.
_STOCK = (
    r"(?:got it|noted|good to know|nice to know|sounds good|okay|ok|sure"
    r"|understood|makes sense|great|perfect|cool|alright|all right|awesome"
    r"|no problem|of course|that'?s (?:great|good|helpful|fine|noted)"
    r"|thanks?(?: you)?(?: so much)?"
    r"(?: for (?:sharing|that|letting me know|the update|telling me))?)"
)
_FILLER_ONLY = re.compile(rf"^\s*(?:{_STOCK}[\s,.!]*)*$", re.I)
FILLER_CORRECTION = (
    "That reply only acknowledges them and says nothing about what they "
    "actually wrote. Respond to it the way a person would: a few words that "
    "show you took in what they said, and, if it helps, one natural next step."
)


def is_filler_only(reply: str) -> bool:
    return bool(_FILLER_ONLY.match(reply or ""))


def ensure_next_step(reply: str, context: ChatContext, latest_message: str) -> str:
    """Send Eve's reply as she wrote it; only an empty reply gets a question.

    A reply can end up empty when a false promise was its only sentence.
    """
    text_value = (reply or "").strip()
    if not text_value:
        if context.next_question is not None:
            return context.next_question.ask
        return next_step_question(context, latest_message)
    return text_value


def missing_details_note(context: ChatContext, latest_message: str) -> str:
    """The search details still unknown, for Eve to raise in her own words."""
    if context.memory is not None:
        missing = [
            str(item["topic"])
            for item in context.prepared
            if item["kind"] == "search" and item["topic"]
        ]
    elif context.plan_active:
        missing = [
            str(item.get("topic"))
            for item in context.prepared
            if item.get("kind") == "search"
            and item.get("topic")
            and not search_detail_known(
                str(item["topic"]),
                context.known,
                [latest_message] if latest_message else [],
            )
        ]
    else:
        missing = [topic for topic, _ in missing_questions(context, latest_message)]
    if not missing:
        return (
            "\n\n# Search details still unknown\nNone: the details their search "
            "needs are known. Do not ask for more profile details unless they "
            "bring something up; just help."
        )
    return (
        "\n\n# Search details still unknown\nMost useful first: "
        + ", ".join(missing[:4])
        + ". Get them one at a time, in your own words, after you respond to "
        "what they said. If they asked you something, want help or shared a "
        "worry, answer that first, then move on to the next one."
    )


# ---------------------------------------------------------------------------
# Eve leads: every reply ends with the next question
# ---------------------------------------------------------------------------

# Markers stored on Eve's chat messages, so a story question is raised once
# and the offer of help is made once.
STORY_ITEM_FIELD = "story_item_id"
JOB_HELP_FIELD = "job_help_offer"
JOB_HELP_QUESTION = (
    "Would you like my help with your job search now, like going through your "
    "matches or getting ready for a role?"
)
_SIGN_OFF = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|thanks?(?: you)?|cool|great)\W+)*"
    r"(?:bye|goodbye|good night|gn|see (?:you|ya)|talk (?:to you )?later|ttyl"
    r"|that'?s all|that is all|done for (?:now|today)|i'?m done|nothing else"
    r"|no more questions|leave it for now|catch you later)\b",
    re.I,
)


@dataclass(frozen=True)
class NextQuestion:
    """The one question Eve ends this reply with.

    ``kind`` is "story" (a prepared question about their story), "detail" (a
    search detail still unknown) or "job_help" (everything is known).
    """

    kind: str
    ask: str
    about: str = ""
    story_id: str = ""
    # From the question sheet: "" for a first ask, "again" when they asked for
    # something else instead, "ignored" when they passed over it, "follow_up"
    # for the missing part of an answer, "later" on a later visit, "confirm"
    # for something heard unclearly on the call.
    sheet: bool = False
    mode: str = ""


# How long to wait for Eve to finish reading a new resume or call: before a
# message she sends first, and before a reply they are waiting for.
READ_WAIT_FIRST_MESSAGE = 45.0
READ_WAIT_REPLY = 12.0
# How long the two small checks inside a reply may take before Eve goes on
# without them: reading the message, and checking her own question.
READING_SECONDS = 25.0
QUESTION_CHECK_SECONDS = 12.0


def sheet_question(
    context: ChatContext, reading: eve_memory.Reading | None = None
) -> NextQuestion | None:
    """The next question on Eve's sheet; None when nothing is left to ask."""
    memory = context.memory
    if memory is None:
        return None
    questions = eve_memory.still_open(memory, datetime.now(UTC))
    if not questions:
        return None
    if eve_memory.shared_private(reading) and questions[0]["status"] != "waiting":
        # Not another question about their past right after that.
        questions.sort(key=lambda item: item["kind"] not in {"search", "profile"})
    question = questions[0]
    ask, mode = question["ask"], ""
    if question["status"] == "parked" or question.get("last_try"):
        mode = "later"
    elif question.get("follow_up"):
        ask, mode = question["follow_up"], "follow_up"
    elif question["status"] == "waiting":
        ignored = reading is not None and reading.open_question == "ignored"
        mode = "ignored" if ignored else "again"
    elif question.get("confirm"):
        mode = "confirm"
    kind = {"search": "detail", "profile": "profile"}.get(question["kind"], "story")
    return NextQuestion(
        kind, ask, question["about"], question["id"], sheet=True, mode=mode
    )


def unprompted_question(
    context: ChatContext, messages: list[dict[str, Any]], *, returning: bool = False
) -> NextQuestion | None:
    """The question for a message Eve sends first.

    One they have not answered yet is the only one she may ask, and she stops
    repeating it while they stay silent, until they are back (``returning``).
    """
    if (
        context.memory is not None
        and not returning
        and not eve_memory.may_repeat_unprompted(context.memory)
    ):
        return None
    question = pick_next_question(context, "", messages)
    if question is not None and question.mode == "again":
        return replace(question, mode="reminder")
    return question


UNREAD_NOTE = (
    "\n\n# No question this time\nThis message may already answer your last "
    "question. Respond to what they wrote and ask nothing about them."
)
UPSET_NOTE = (
    "\n\n# They are upset: no question this time\nThis comes before every other "
    "note about questions. Respond only to what upset them, like a friend: name "
    "the actual cause (never a private matter), say sorry in a few words if "
    "you got something wrong, fix "
    "or answer what you can, and make no excuses. Ask nothing at all in this "
    "message and do not mention what is still missing; you can carry on once "
    "they are calm."
)
PRIVATE_NOTE = (
    "\n\n# They just shared something private\nFirst say one or two warm, human "
    "sentences to them as a person. Do not name the illness or the matter back, "
    "do not mention their profile, resume, dates, recruiters or how it looks, "
    "and never ask more about it. Only then, gently, move on."
)
DECLINED_NOTE = (
    "\n\n# They would rather not answer\nAccept it in a few easy words. The "
    "question is closed: never say you will come back to it or leave it for "
    "later. Then move on."
)
NO_QUESTION_NOTE = (
    "\n\n# No question this time\nThey still have your last question to answer "
    "and you already reminded them. Do not ask it again and do not ask anything "
    "else in this message."
)


def is_sign_off(message: str) -> bool:
    return bool(_SIGN_OFF.match(message or ""))


def asked_story_ids(messages: list[dict[str, Any]]) -> set[str]:
    """Prepared story questions Eve already raised in this chat."""
    return {
        str(item[STORY_ITEM_FIELD])
        for item in messages
        if isinstance(item, dict)
        and item.get("role") == "assistant"
        and item.get(STORY_ITEM_FIELD)
    }


def job_help_offered(messages: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(item, dict)
        and item.get("role") == "assistant"
        and item.get(JOB_HELP_FIELD)
        for item in messages
    )


def drop_raised_story_questions(
    context: ChatContext, messages: list[dict[str, Any]]
) -> None:
    """Take story questions Eve already raised out of the context and notes.

    The notes are written before this chat window is read, so a question she
    raised a moment ago could otherwise be asked twice before the next story
    review marks it answered.
    """
    asked = asked_story_ids(messages)
    if not asked:
        return
    still_open = [
        item for item in context.prepared if str(item.get("id") or "") not in asked
    ]
    if len(still_open) == len(context.prepared):
        return
    plan = context.plan_active
    written = story_review.format_prepared_notes(context.prepared, plan=plan)
    if written:
        context.system_prompt = context.system_prompt.replace(
            written, story_review.format_prepared_notes(still_open, plan=plan), 1
        )
    context.prepared = still_open


def pick_next_question(
    context: ChatContext,
    latest_message: str,
    session_messages: list[dict[str, Any]],
    reading: eve_memory.Reading | None = None,
) -> NextQuestion | None:
    """What Eve asks next: her story questions, then the missing details,
    then, once, whether they want help with their search.

    With a question sheet, the one still waiting for an answer comes first.
    """
    if context.turn == CONFUSED_TURN or is_sign_off(latest_message):
        return None
    if context.memory is not None:
        from_sheet = sheet_question(context, reading)
        if from_sheet is not None:
            return from_sheet
        if not job_help_offered(session_messages):
            return NextQuestion("job_help", JOB_HELP_QUESTION)
        return NextQuestion("next_step", closing_offer(context))
    asked = asked_story_ids(session_messages)
    for item in context.prepared:
        story_id = str(item.get("id") or "")
        ask = str(item.get("ask") or "").strip()
        if not story_id or not ask or story_id in asked:
            continue
        if item.get("kind") == "search":
            # The plan was made before this message: it may answer it.
            if search_detail_known(
                str(item.get("topic") or ""),
                context.known,
                [latest_message] if latest_message else [],
            ):
                continue
            return NextQuestion(
                "detail", ask, str(item.get("observation") or ""), story_id
            )
        return NextQuestion("story", ask, str(item.get("observation") or ""), story_id)
    # With a question plan, nothing missing is left once it is done.
    missing = [] if context.plan_active else missing_questions(context, latest_message)
    if missing:
        topic, question = missing[0]
        return NextQuestion("detail", question, topic)
    # Below Strong, what would raise the profile comes before any offer.
    for gap in context.profile_gaps:
        if gap["id"] not in asked:
            return NextQuestion("profile", gap["ask"], gap["about"], gap["id"])
    if not job_help_offered(session_messages):
        return NextQuestion("job_help", JOB_HELP_QUESTION)
    # Everything is known and help was offered: the chat still moves on.
    return NextQuestion("next_step", closing_offer(context))


def remaining_asks(context: ChatContext | None, limit: int = 3) -> list[str]:
    """What is still to learn, in the order Eve will ask it."""
    if context is None:
        return []
    asks = [str(item.get("ask") or "") for item in context.prepared]
    if not context.plan_active:
        asks.extend(question for _topic, question in missing_questions(context))
    asks.extend(gap["ask"] for gap in context.profile_gaps)
    return [ask for ask in asks if ask][:limit]


def progress_note(context: ChatContext | None) -> str:
    """Where they stand, for Eve to tell them after an edit or when asked."""
    if context is None:
        return ""
    left = remaining_asks(context)
    standing = (
        f"Their profile is at {context.strength}%"
        + (" (Strong)" if context.strength >= STRONG_PERCENT else "")
        + "."
    )
    still = (
        " Still to learn, in this order: " + " | ".join(left) + "."
        if left
        else " Nothing more to learn for their profile."
    )
    return (
        "\n\n# Where they stand\n"
        + standing
        + still
        + " When an edit was just saved, or they ask what is missing or what "
        "is next, tell them in a few words where they stand and what comes "
        "next, naming up to three of these in plain words, then ask the next "
        "question. Never say everything is in place while anything is still "
        "to learn. Do not mention the percentage in every message."
    )


# How Eve comes back to a question on her sheet, by NextQuestion.mode.
_ASK_AGAIN = {
    "reminder": (
        "You already asked them this and they have not answered yet: "
        '"{ask}". End with it again, lightly and in fresh words, making clear '
        "there is no rush"
    ),
    "again": (
        "You already asked them this and they have not answered it: "
        '"{ask}". First deal with what they just wrote, completely: if they '
        "asked for a change and the note above says it is saved, tell them it "
        "is done; if they asked something, answer it. Then come back to your "
        "question in a few friendly words of your own and end with it, the way "
        "a person says: Done, that's off your profile. And coming back to my "
        "question, how soon could you join? Use new, shorter words, never the "
        "same sentence as before."
    ),
    "ignored": (
        "You asked them this and their message passed over it: "
        '"{ask}". Respond to what they wrote, then ask it once more, lighter '
        "and shorter, in new words, never the same sentence as before, saying in "
        "a few words how it helps you find better jobs."
    ),
    "follow_up": (
        "They answered your question only in part. Take what they said, then "
        'ask just for the missing part, in your own words: "{ask}"'
    ),
    "later": (
        "On an earlier visit they did not answer this. Respond to what they "
        "wrote, if anything, then ask it one last time, lightly, making clear "
        'it is fine to skip it: "{ask}"'
    ),
    "confirm": (
        "They told you this on the call, but the recording was unclear. Do not "
        "ask it as if they never said it. Respond to what they wrote, if "
        'anything, then check what you heard, in your own words: "{ask}"'
    ),
}


def next_question_note(
    question: NextQuestion | None, context: ChatContext | None = None
) -> str:
    """Tell Eve the question this reply ends with, to ask in her own words."""
    if question is None:
        return progress_note(context)
    if question.mode:
        return (
            "\n\n# Your next question\n"
            + _ASK_AGAIN[question.mode].format(ask=question.ask)
            + " Ask nothing else in this message."
        ) + progress_note(context)
    if question.kind == "story":
        about = question.about
        kind = question.story_id.partition(":")[0]
        if question.sheet and kind not in eve_memory.INVENTED_KINDS:
            about = "there is something in their dates to ask about."
        what = (
            f"From your read of their story (your own note, never quote it): "
            f"{about} Ask about it "
            "openly, with curiosity, and accept any answer"
        )
    elif question.kind == "detail":
        what = (
            f"Their search still needs this: {question.about} Nothing they "
            "have said or written covers it yet"
        )
    elif question.kind == "profile":
        what = (
            f"Their profile is not Strong yet; this would raise it: "
            f"{question.about}. Ask it once; if they do not have it, accept "
            "that and move on"
        )
    elif question.kind == "next_step":
        what = (
            "Everything is known and you already offered help. Keep the chat "
            "moving with one concrete next step for their search, such as "
            "their New jobs tab, an application or getting ready for a role"
        )
    else:
        what = (
            "Everything their search needs is known, their story included. "
            "Ask once whether they would like your help with their job search"
        )
    return (
        "\n\n# Your next question\n"
        f"{what}. First respond to what they just said; if they asked "
        "something or shared a worry, answer it well. Then end your message "
        f'with this question in your own words, for example: "{question.ask}". '
        "If the conversation above already answers it after all, do not ask "
        "it; use what they said instead."
    ) + progress_note(context)


def _proper_names(value: str) -> set[str]:
    """Capitalised words that do not start a sentence: employers, degrees."""
    names: set[str] = set()
    sentence_start = True
    for word in re.findall(r"[\w.&+-]+|[.!?]", value or ""):
        if word in {".", "!", "?"}:
            sentence_start = True
            continue
        word = word.strip(".")
        if (
            word
            and word[0].isupper()
            and not sentence_start
            and word
            not in {
                "I",
                "Eve",
            }
        ):
            names.add(word.lower())
        sentence_start = False
    return names


def asks_next_question(reply: str, question: NextQuestion | None) -> bool:
    """True when one of the reply's questions asks the planned one."""
    if question is None:
        return False
    names = _proper_names(question.ask)
    for asked in _questions(reply):
        if _similarity(asked, question.ask) >= 0.3:
            return True
        words = {word.strip(".").lower() for word in re.findall(r"[\w.&+-]+", asked)}
        if names & words:
            return True
    return False


NO_QUESTION_CORRECTION = (
    "Your reply has no question, so the chat stalls. Keep what you wrote and "
    "end it with one short question in your own words about this: {ask}"
)


def ending_on(reply: str, ask: str) -> str:
    """The reply with the question at its end, no part of it said twice.

    "On the call I heard X. What was it?" is two sentences, and the reply may
    hold the first one already.
    """
    for sentence in _sentences(ask):
        reply = reply.replace(sentence, "")
    return f"{' '.join(reply.split())} {ask}".strip()


async def with_next_question(
    reply: str,
    context: ChatContext,
    conversation: list[dict[str, str]],
    outcome: command_service.CommandOutcome,
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
) -> str:
    """Make sure the reply moves the chat on with the planned question.

    Eve normally asks it herself. When her draft has no question, she is
    asked once to add it in her own words; only if that fails is the planned
    question added as it is.
    """
    question = context.next_question
    if question is None or _questions(reply):
        return reply
    text_value = (reply or "").strip()
    if not text_value:
        return question.ask
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": text_value},
                {
                    "role": "system",
                    "content": NO_QUESTION_CORRECTION.format(ask=question.ask),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        rewritten = ""
    if (
        rewritten
        and _questions(rewritten)
        and not is_too_long(rewritten)
        and not _repeats(rewritten, context, latest_message)
        and (outcome.applied or not promises_unsaved_edit(rewritten))
    ):
        return rewritten
    if text_value[-1] not in ".!":
        text_value += "."
    return ending_on(text_value, question.ask)


def next_question_fields(reply: str, question: NextQuestion | None) -> dict[str, Any]:
    """Markers for Eve's stored message: which planned question she asked."""
    if question is None or not _questions(reply):
        return {}
    if (
        question.kind in {"story", "detail", "profile"}
        and question.story_id
        and asks_next_question(reply, question)
    ):
        return {STORY_ITEM_FIELD: question.story_id}
    if question.kind == "job_help":
        return {JOB_HELP_FIELD: True}
    return {}


# What a question in Eve's draft does, next to the one her sheet planned.
ASKS_PLANNED = "PLANNED"
ASKS_ON_SHEET = "ON_SHEET"  # another question that is still open on the sheet
ASKS_CLARIFY = "CLARIFY"
ASKS_REPEAT = "REPEAT"
ASKS_OTHER = "OTHER"
SAME_WORDING = 0.5

QUESTION_CHECK_PROMPT = eve_prompts.QUESTION_CHECK_PROMPT


class QuestionCheck(BaseModel):
    same_as: str = ""
    already_known: bool = False
    clarifies: bool = False


async def _judge_question(
    asked: str,
    context: ChatContext,
    latest_message: str,
    *,
    candidate_id: str,
    session_id: str,
) -> tuple[str, str]:
    """What the draft's question does, judged by meaning, not by its words.

    Returns the verdict and the id of the sheet question it asks, if any.
    """
    question = context.next_question
    memory = context.memory or eve_memory.empty()
    planned_id = question.story_id if question is not None and question.sheet else ""
    if question is not None and _similarity(asked, question.ask) >= SAME_WORDING:
        return ASKS_PLANNED, planned_id
    sheet = {
        item["id"]: item for item in memory["questions"] if item.get("active", True)
    }
    payload = {
        "question": asked,
        "sheet": [
            {
                "id": item["id"],
                "ask": question.ask
                if question is not None and item["id"] == planned_id
                else item["ask"],
                **(
                    {"answer": item.get("answer") or "answered"}
                    if item["status"] in eve_memory.CLOSED
                    else {}
                ),
            }
            for item in sheet.values()
        ],
        "known": [item["text"] for item in memory["facts"]],
        "latest_message": latest_message,
    }
    try:
        content = await asyncio.wait_for(
            _complete_json(
                [
                    {"role": "system", "content": QUESTION_CHECK_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                candidate_id=candidate_id,
                session_id=session_id,
            ),
            QUESTION_CHECK_SECONDS,
        )
        start, end = content.find("{"), content.rfind("}")
        check = QuestionCheck.model_validate_json(content[start : end + 1])
    except Exception as error:  # provider and validation failures alike
        logger.warning("[eve-chat] question check failed %s", type(error).__name__)
        # Eve was told to ask it, so she most likely did.
        return ASKS_PLANNED, planned_id
    same = sheet.get(check.same_as)
    if same is not None:
        if same["id"] == planned_id:
            return ASKS_PLANNED, planned_id
        if same["status"] in eve_memory.CLOSED or same["status"] == "parked":
            return ASKS_REPEAT, ""
        if question is not None and question.kind == "detail":
            if context.private_turn and same["kind"] not in {"search", "profile"}:
                return ASKS_OTHER, ""  # not about their past right after that
        return ASKS_ON_SHEET, same["id"]
    if check.clarifies:
        return ASKS_CLARIFY, ""
    return (ASKS_REPEAT if check.already_known else ASKS_OTHER), ""


WRONG_QUESTION_CORRECTION = (
    "Your draft asks something you should not ask now: {asked} It is already "
    "answered, or it is not your next question. Keep the rest of what you wrote "
    "and end with this question instead, in your own words: {ask}"
)


NEW_WORDS_CORRECTION = (
    "Your draft asks its question in nearly the same sentence as your last "
    "message, which sounds like a machine: {asked} Write the message again with "
    "that question in clearly different, shorter words, the way a person comes "
    "back to something. Keep everything else."
)
SAME_SENTENCE = 0.7


async def _in_new_words(
    reply: str,
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    candidate_id: str,
    session_id: str,
) -> str:
    """Reword a question Eve is asking again in the words she used last time."""
    last = next(
        (m["content"] for m in reversed(conversation) if m["role"] == "assistant"), ""
    )
    before = _questions(last)

    def repeated(value: str) -> bool:
        asked = _questions(value)
        return bool(
            before and asked and _similarity(asked[-1], before[-1]) >= SAME_SENTENCE
        )

    if not repeated(reply):
        return reply
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": reply},
                {
                    "role": "system",
                    "content": NEW_WORDS_CORRECTION.format(asked=_questions(reply)[-1]),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        return reply
    usable = (
        len(_questions(rewritten)) == 1
        and not repeated(rewritten)
        and not is_too_long(rewritten)
        and not promises_unsaved_edit(rewritten)
    )
    return rewritten if usable else reply


async def keep_to_sheet(
    reply: str,
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
    request_done: bool = False,
) -> tuple[str, str]:
    """Make sure the reply asks the sheet's question and nothing answered.

    Returns the reply and the id of the sheet question it asks, "" when it
    asks none. A question about what they just wrote is left as it is; the
    sheet's question then simply stays open. ``request_done``: what they asked
    for is saved, so there is nothing left to ask about it.
    """
    question = context.next_question
    asked = _questions(reply)
    if context.memory is None or question is None or not asked:
        return reply, ""
    planned_id = question.story_id if question.sheet else ""

    async def judge(text_value: str) -> tuple[str, str]:
        return await _judge_question(
            _questions(text_value)[-1],
            context,
            latest_message,
            candidate_id=candidate_id,
            session_id=session_id,
        )

    verdict, asked_id = await judge(reply)
    if verdict == ASKS_PLANNED:
        if question.mode in {"again", "ignored", "follow_up"}:
            reply = await _in_new_words(
                reply,
                context,
                conversation,
                candidate_id=candidate_id,
                session_id=session_id,
            )
        return reply, planned_id
    if verdict == ASKS_ON_SHEET and eve_memory.waiting(context.memory) is None:
        return reply, asked_id  # hers to ask too, just not the next in line
    may_clarify = not (request_done and question.sheet)
    if (verdict == ASKS_CLARIFY and may_clarify) or (
        verdict == ASKS_OTHER and not question.sheet
    ):
        return reply, ""
    logger.info(
        "[eve-chat] sheet_check fired candidate=%s verdict=%s", candidate_id, verdict
    )
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": reply},
                {
                    "role": "system",
                    "content": WRONG_QUESTION_CORRECTION.format(
                        asked=asked[-1], ask=question.ask
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        rewritten = ""
    if (
        rewritten
        and _questions(rewritten)
        and not is_too_long(rewritten)
        and not promises_unsaved_edit(rewritten)
        and (await judge(rewritten))[0] == ASKS_PLANNED
    ):
        return rewritten, planned_id
    return ending_on(remove_questions(reply, asked), question.ask), planned_id


QUIET_CORRECTION = (
    "Your draft asks a question, but this is not the moment: they are upset or "
    "saying goodbye. Write the message again: keep the kind part and answer "
    "what they raised, with no question at all and no mention of anything you "
    "still want to know, check or make clear."
)


async def without_question(
    reply: str,
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    candidate_id: str,
    session_id: str,
) -> str:
    """A reply for someone upset or leaving: it asks nothing."""
    asked = _questions(reply)
    if not asked:
        return reply
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": reply},
                {"role": "system", "content": QUIET_CORRECTION},
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        rewritten = ""
    if (
        rewritten
        and not _questions(rewritten)
        and not is_too_long(rewritten)
        and not promises_unsaved_edit(rewritten)
    ):
        return rewritten
    return remove_questions(reply, asked) or reply


def _sentences(reply: str) -> list[str]:
    return [part for part in re.split(r"(?<=[.!?])\s+", reply.strip()) if part]


def is_too_long(reply: str) -> bool:
    questions = _questions(reply)
    return (
        len(reply) > MAX_REPLY_CHARS
        or len(_sentences(reply)) > MAX_REPLY_SENTENCES
        or len(questions) > 1
        or any(len(question) > MAX_QUESTION_CHARS for question in questions)
    )


def shorten_reply(reply: str) -> str:
    """Last resort: whole sentences in their order, then the closing question."""
    sentences = _sentences(reply)
    if not sentences:
        return reply
    questions = [s for s in sentences if s.rstrip().endswith("?")]
    question = next(
        (q for q in reversed(questions) if len(q) <= MAX_QUESTION_CHARS), ""
    )
    budget_chars = MAX_REPLY_CHARS - (len(question) + 1 if question else 0)
    budget_sentences = MAX_REPLY_SENTENCES - (1 if question else 0)
    kept: list[str] = []
    for sentence in sentences:
        if sentence.rstrip().endswith("?"):
            continue
        if len(kept) >= budget_sentences:
            break
        if len(" ".join([*kept, sentence])) > budget_chars:
            break
        kept.append(sentence)
    if question:
        kept.append(question)
    return " ".join(kept) or sentences[0][:MAX_REPLY_CHARS]


async def _generate(
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
) -> str:
    """Generate Eve's reply; fix it only when it is empty talk or runs away."""
    reply = await _generate_checked(
        context,
        conversation,
        latest_message=latest_message,
        candidate_id=candidate_id,
        session_id=session_id,
    )
    if is_filler_only(reply):
        logger.info("[eve-chat] filler_check fired candidate=%s", candidate_id)
        try:
            fuller = await _complete(
                [
                    {"role": "system", "content": context.system_prompt},
                    *conversation,
                    {"role": "assistant", "content": reply},
                    {"role": "system", "content": FILLER_CORRECTION},
                ],
                candidate_id=candidate_id,
                session_id=session_id,
            )
        except HTTPException:
            fuller = ""
        if (
            fuller
            and not is_filler_only(fuller)
            and not _repeats(fuller, context, latest_message)
        ):
            reply = fuller
    if not is_too_long(reply):
        return reply
    logger.info(
        "[eve-chat] brevity_check fired candidate=%s chars=%d",
        candidate_id,
        len(reply),
    )
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": reply},
                {"role": "system", "content": BREVITY_CORRECTION},
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        # The draft is already a valid reply; never fail the turn over length.
        return shorten_reply(reply)
    # The draft passed the repeat check; the rewrite must not undo that.
    if _repeats(rewritten, context, latest_message):
        return shorten_reply(reply)
    if not is_too_long(rewritten):
        return rewritten
    return shorten_reply(rewritten)


def without_planned(
    repeats: list[tuple[str, str]], context: ChatContext
) -> list[tuple[str, str]]:
    """Drop the planned story or job-help question from the repeat findings.

    It was picked because it is still open. Eve's own wording of a gap
    question ("before joining Wipro", "freelancing then?") can look like a
    known search detail to the word patterns, and must not be removed.
    Missing-detail questions keep the check: their topics are the patterns.
    """
    question = context.next_question
    if question is None or question.kind == "detail":
        return repeats
    return [
        (asked, reason)
        for asked, reason in repeats
        if not asks_next_question(asked, question)
    ]


def _repeats(reply: str, context: ChatContext, latest_message: str) -> bool:
    """True when ``reply`` asks again about something already answered.

    With a question sheet, ``keep_to_sheet`` judges this by meaning instead.
    """
    if context.turn == CONFUSED_TURN or context.memory is not None:
        return False
    asked = previous_questions(
        [*context.history, {"role": "user", "content": latest_message}],
        context.voice_transcript,
    )
    return bool(
        without_planned(
            find_repeats(
                reply,
                known=context.known,
                asked_before=asked,
                latest_message=latest_message,
            ),
            context,
        )
    )


async def _generate_checked(
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
) -> str:
    messages = [{"role": "system", "content": context.system_prompt}, *conversation]
    reply = await _complete(messages, candidate_id=candidate_id, session_id=session_id)
    if context.turn == CONFUSED_TURN or context.memory is not None:
        # They did not understand the last question, so asking it again in
        # simpler words is the right reply, not a repeat. With a question
        # sheet, repeats are judged by meaning in ``keep_to_sheet``.
        return reply
    # The latest message answers Eve's previous question, but history was
    # loaded before it was saved; add it so that question counts as answered.
    answered_history = [
        *context.history,
        {"role": "user", "content": latest_message},
    ]
    asked = previous_questions(answered_history, context.voice_transcript)
    repeats = without_planned(
        find_repeats(
            reply,
            known=context.known,
            asked_before=asked,
            latest_message=latest_message,
        ),
        context,
    )
    # The planned next question (a story question or a missing detail) was
    # picked because it is still open, so it is never a revisit.
    if (
        not repeats
        and _questions(reply)
        and len(asked) >= 2
        and not asks_next_question(reply, context.next_question)
    ):
        if await _revisits_answered_topic(
            _questions(reply)[0],
            answered_evidence(answered_history, context.voice_transcript),
            latest_message,
            candidate_id=candidate_id,
            session_id=session_id,
        ):
            repeats = [(_questions(reply)[0], "an already explored topic")]
    if not repeats:
        return reply
    logger.info(
        "[eve-chat] repeat_check fired candidate=%s reasons=%s",
        candidate_id,
        [reason.split(",")[0] for _, reason in repeats],
    )
    correction = (
        "Your draft asked again about something the candidate already answered ("
        + "; ".join(reason for _, reason in repeats)
        + "). Rewrite your message: respond to what they just said, do not ask about "
        "that again, and if a question helps, ask about something still unclear."
    )
    second = await _complete(
        [
            *messages,
            {"role": "assistant", "content": reply},
            {"role": "system", "content": correction},
        ],
        candidate_id=candidate_id,
        session_id=session_id,
    )
    still = without_planned(
        find_repeats(
            second,
            known=context.known,
            asked_before=asked,
            latest_message=latest_message,
        ),
        context,
    )
    if (
        not still
        and _questions(second)
        and len(asked) >= 2
        and not asks_next_question(second, context.next_question)
    ):
        if await _revisits_answered_topic(
            _questions(second)[0],
            answered_evidence(answered_history, context.voice_transcript),
            latest_message,
            candidate_id=candidate_id,
            session_id=session_id,
        ):
            still = [(_questions(second)[0], "an already explored topic")]
    if not still:
        return second
    trimmed = remove_questions(second, [question for question, _ in still])
    logger.info(
        "[eve-chat] repeat_check removed_question candidate=%s remaining_chars=%d",
        candidate_id,
        len(trimmed),
    )
    # Never send the repeated question back when removing it leaves nothing;
    # ask the next detail that is still missing instead.
    return trimmed or next_step_question(context, latest_message)


# ---------------------------------------------------------------------------
# No promises of edits that are not happening
# ---------------------------------------------------------------------------

# "I'll add your hobbies shortly" when nothing was saved: Eve has no way to
# make that edit after the reply, so the promise is always false.
_EDIT_VERB = (
    r"(?:add|update|save|note|change|put|include|record|edit|remove|delete|set"
    r"|reflect)\w*"
)
_FALSE_PROMISE = re.compile(
    r"\b(?:i'?ll|i\s+will|i\s+am\s+going\s+to|i'?m\s+going\s+to|we'?ll|we\s+will"
    rf"|i'?ll\s+go\s+ahead\s+and)\s+(?:\w+\s+){{0,3}}?{_EDIT_VERB}\b"
    r"|\b(?:i'?ll|i\s+will|let\s+me)\s+(?:make\s+sure|ensure)\b[^.!?]*"
    r"\b(?:profile|resume|story|reflected|noted|saved|added|updated|recorded)\b"
    r"|\b(?:will|would|is\s+going\s+to)\s+be\s+(?:added|updated|saved|noted|changed"
    r"|reflected|recorded|included)\b"
    r"|\bwhile\s+we(?:'re|\s+are)\s+updating\b"
    r"|\b(?:updating|adding|saving)\s+(?:it|that|this|them|your\s+\w+)\s+"
    r"(?:shortly|soon|in\s+a\s+moment|right\s+away)\b",
    re.IGNORECASE,
)
FALSE_PROMISE_CORRECTION = (
    "Your draft promised a profile change that is not happening: nothing was "
    "saved this turn and nothing will be saved after your reply. Rewrite it "
    "without promising to add, update, note or save anything. If the candidate "
    "asked for a change without saying exactly what it should say, ask for that "
    "one detail in one short question."
)


def with_offer_question(reply: str, offer: dict[str, Any]) -> str:
    """Eve's own offer when it names the line and asks; else the fixed one.

    The candidate's yes or no must clearly answer this one offer, so the
    reply has to quote the exact line and end on that single question.
    """
    questions = _questions(reply)
    line = str(offer.get("text") or "").strip()
    if (
        line
        and len(questions) == 1
        and line.casefold() in reply.casefold()
        and reply.rstrip().endswith("?")
    ):
        return reply
    offer_question = experience_offer.question(offer)
    if offer_question in reply:
        return reply
    reaction = remove_questions(reply, questions).strip()
    return f"{reaction} {offer_question}".strip()


def with_check_question(reply: str, question: str | None) -> str:
    """A check must end on a yes-or-no question, so a yes can save the edit."""
    if reply.rstrip().endswith("?") or not question:
        return reply
    return f"{reply.rstrip()} {question}".strip()


def promises_unsaved_edit(reply: str) -> bool:
    """True when a reply promises a profile edit Eve cannot make later."""
    return bool(_FALSE_PROMISE.search(reply or ""))


def remove_false_promises(reply: str) -> str:
    """Drop the sentences that promise an edit; keep the rest of the reply."""
    kept = [part for part in _sentences(reply) if not promises_unsaved_edit(part)]
    return " ".join(kept)


_CLAIMS_SAVED = re.compile(
    r"\b(?:noted|added|updated|saved|recorded|put|changed|included|reflected)\b"
    r"[^.!?]*\b(?:profile|resume|story)\b",
    re.I,
)
_ABOUT_THE_RECORD = re.compile(r"\b(?:profile|resume|noted|recorded|on file)\b", re.I)


def without_untrue_claims(
    reply: str,
    message: str,
    outcome: command_service.CommandOutcome,
    *,
    private: bool,
) -> str:
    """Drop "I've noted that on your profile" when nothing was saved this turn.

    After something private nothing about the record belongs in the reply at
    all. A question of theirs may be about an earlier edit, so it is left.
    """

    def untrue(sentence: str) -> bool:
        if sentence.rstrip().endswith("?"):
            return False
        if private and _ABOUT_THE_RECORD.search(sentence):
            return True
        if outcome.applied:
            return False
        return promises_unsaved_edit(sentence) or bool(
            "?" not in message and _CLAIMS_SAVED.search(sentence)
        )

    sentences = _sentences(reply)
    kept = [sentence for sentence in sentences if not untrue(sentence)]
    return " ".join(kept) if kept and len(kept) < len(sentences) else reply


async def without_false_promises(
    reply: str,
    context: ChatContext,
    conversation: list[dict[str, str]],
    outcome: command_service.CommandOutcome,
    *,
    candidate_id: str,
    session_id: str,
) -> str:
    """Make sure a reply never promises an edit that was not saved."""
    if outcome.applied or not promises_unsaved_edit(reply):
        return reply
    logger.info(
        "[eve-chat] false_promise_check fired candidate=%s status=%s",
        candidate_id,
        outcome.status,
    )
    correction = FALSE_PROMISE_CORRECTION
    if outcome.clarification and outcome.status in {"clarify", "check"}:
        correction += (
            " What you need from them: " + outcome.clarification + " Ask for it "
            "in your own words."
        )
    try:
        rewritten = await _complete(
            [
                {"role": "system", "content": context.system_prompt},
                *conversation,
                {"role": "assistant", "content": reply},
                {"role": "system", "content": correction},
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        rewritten = ""
    if rewritten and not promises_unsaved_edit(rewritten):
        return rewritten
    kept = remove_false_promises(rewritten or reply)
    if not kept and outcome.clarification and outcome.status in {"clarify", "check"}:
        # Nothing of Eve's own is left; the question is still what they need.
        return outcome.clarification
    # An empty result is fine: ensure_next_step turns it into the next question.
    return kept


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


# Eve asks about a big dashboard change only in an ordinary turn: never on top
# of a question the system already made her ask, and never after advice.
_BUSY_OUTCOMES = {
    "clarify",
    "offer",
    "undo_options",
    "refused",
    "failed",
    "unsupported",
    "check",
    "check_declined",
}


# Replies that must end on their own question (the clarification, the line
# offer, the undo choices, the "just to check" question), so no other is added.
_OWN_QUESTION_OUTCOMES = {"clarify", "offer", "undo_options", "check"}


async def _dashboard_change_turn(
    context: ChatContext,
    candidate_id: str,
    message: str,
    session_messages: list[dict[str, Any]],
    outcome: command_service.CommandOutcome,
    *,
    may_ask: bool = True,
) -> dict[str, Any] | None:
    """Save the reason for a change Eve asked about, or pick one to ask about.

    Returns the change to ask about in this reply, if any.
    """
    session_factory = getattr(_service(), "SessionLocal", None)
    if session_factory is None:
        return None
    answered, change = change_log.asked_change(session_messages)
    if answered is not None:
        await change_log.save_reason(session_factory, candidate_id, answered, message)
        context.system_prompt += change_log.REASON_NOTE.format(change=change)
        return None
    if (
        "?" in message
        or context.turn
        or outcome.status in _BUSY_OUTCOMES
        or not may_ask
    ):
        # They asked something: answer it, never stack a question on top.
        return None
    pending = await change_log.next_to_ask(session_factory, candidate_id)
    note = change_log.ask_note(pending)
    if not note:
        return None
    context.system_prompt += note
    return pending


async def _within(
    task: asyncio.Task[eve_memory.Reading | None], seconds: float
) -> eve_memory.Reading | None:
    """The reading, if it comes in time: they are waiting for Eve's reply."""
    try:
        return await asyncio.wait_for(task, seconds)
    except TimeoutError:
        logger.warning("[eve-chat] message reading took too long")
        return None


async def _read_message(
    memory: eve_memory.Memory,
    message: str,
    candidate_id: str,
    request: Any,
    session_messages: list[dict[str, Any]],
) -> eve_memory.Reading | None:
    async def complete_json(messages: list[dict[str, str]]) -> str:
        return await _complete_json(
            messages, candidate_id=candidate_id, session_id=request.session_id
        )

    return await eve_memory.read_message(
        memory, message, _before(session_messages, message), complete_json
    )


# A number or a date may need one more word before it is saved.
_NEEDS_EXACT = frozenset({"pay expectation", "availability"})


def _needs_no_clarifying(
    memory: eve_memory.Memory | None,
    reading: eve_memory.Reading | None,
    message: str,
) -> bool:
    """Whether "what should I change?" would be asked about a plain answer.

    "No certifications" answers Eve and leaves nothing to put on the profile.
    """
    if memory is None or reading is None or edit_requests.asks_for_edit(message):
        return False
    question = eve_memory.waiting(memory)
    answered = {
        str((eve_memory.find(memory, item.id) or {}).get("topic") or "")
        for item in reading.also_answered
    }
    if question is not None and reading.open_question == "answered":
        answered.add(str(question.get("topic") or ""))
    return bool(answered) and not answered & _NEEDS_EXACT


def _before(messages: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    """The chat before ``message``, which may already be stored."""
    if (
        messages
        and messages[-1].get("role") == "user"
        and str(messages[-1].get("content") or "").strip() == message
    ):
        return messages[:-1]
    return messages


def _last_asked_id(messages: list[dict[str, Any]], message: str) -> str:
    """The sheet question Eve's last message asked, "" when it asked none."""
    before = _before(messages, message)
    if not before or before[-1].get("role") != "assistant":
        return ""
    return str(before[-1].get(STORY_ITEM_FIELD) or "")


def sheet_fields(
    reply: str, question: NextQuestion | None, asked_id: str
) -> dict[str, Any]:
    """Markers for Eve's stored message, with a question sheet."""
    if asked_id:
        return {STORY_ITEM_FIELD: asked_id}
    if question is not None and question.kind == "job_help" and _questions(reply):
        return {JOB_HELP_FIELD: True}
    return {}


async def chat_turn(request: Any) -> Any:
    """Answer one candidate message; the caller owns request idempotency.

    When the reply cannot be written, what the message told is still kept, so
    Eve never asks for it again.
    """
    learned: list[Callable[[eve_memory.Memory], None]] = []
    try:
        return await _answer(request, learned)
    except Exception:
        for change in learned:
            try:
                await eve_memory.update(
                    _service().SessionLocal, str(request.candidate_id), change
                )
            except Exception:
                logger.warning("[eve-chat] answer not kept", exc_info=True)
        raise


async def _answer(
    request: Any, learned: list[Callable[[eve_memory.Memory], None]]
) -> Any:
    """The turn itself. ``learned`` is what to keep should the reply fail."""
    service = _service()
    candidate_id = str(request.candidate_id)
    latest = next((m for m in reversed(request.messages) if m.role == "user"), None)
    if latest is None or not latest.content.strip():
        raise HTTPException(status_code=400, detail="Please type a message for Eve.")
    message = latest.content.strip()[:MAX_CANDIDATE_MESSAGE_CHARS]

    from app.chat import better_jobs, role_change

    session_messages = await service._load_chat_window(candidate_id, request.session_id)
    # The profile before any edit, so a role switch can be told apart from an
    # extra role. Best-effort: without it, edits still apply as usual.
    before_candidate: dict[str, Any] = {}
    before_raw: dict[str, Any] = {}
    before_preferences: dict[str, Any] = {}
    try:
        before_candidate = await service._get_candidate_row(candidate_id)
        before_raw = service._parse_raw_data(before_candidate.get("raw_data"))
        before_preferences = await _load_preferences(candidate_id)
    except Exception:
        logger.warning("[eve-chat] profile before edit unavailable", exc_info=True)
    # Explicit edits are applied by code, before Eve replies, so the reply can
    # only describe what is actually on the profile now.
    report = _progress_reporter(request)
    # A better-jobs request, the candidate's answer to "what's not working
    # with these?" and their yes to Eve's proposal belong to the better-jobs
    # flow: it applies changes only once they say yes, so this message must
    # not also run as an edit here.
    jobs_flow = better_jobs.owns_turn(message, session_messages, before_raw)
    # A yes or no to Eve's question "Should I add ... to your experience?"
    # decides that one line; anything else goes to the edit planner as usual.
    line_offer = experience_offer.pending_offer(session_messages)
    line_choice = experience_offer.choice(message) if line_offer else None
    # A plain yes or no to Eve's "just to check, you mean ...?" decides the
    # held edit; "no, I meant 2023" goes to the planner as a fresh request.
    held_check = edit_check.pending_check(session_messages)
    check_choice = edit_check.choice(message) if held_check else None
    # While the edit runs, the model reads the same message for the question
    # sheet: does it answer the open question, and what else does it tell?
    # A plain yes or no to one of Eve's own offers answers only that offer.
    turn_at = datetime.now(UTC)
    memory, memory_fresh = await load_memory(candidate_id, wait_seconds=READ_WAIT_REPLY)
    decides_offer = line_choice is not None or check_choice is not None
    reading_task = (
        asyncio.create_task(
            _read_message(memory, message, candidate_id, request, session_messages)
        )
        if memory is not None and not decides_offer
        else None
    )
    if jobs_flow:
        outcome = command_service.CommandOutcome(status="none")
    elif held_check is not None and check_choice is True:
        outcome = await _apply_checked_edit(held_check, candidate_id, report=report)
    elif held_check is not None and check_choice is False:
        outcome = command_service.CommandOutcome(status="check_declined")
    elif line_offer is not None and line_choice is True:
        outcome = await _apply_experience_offer(line_offer, candidate_id, report=report)
    elif line_offer is not None and line_choice is False:
        outcome = command_service.CommandOutcome(status="declined")
    else:
        outcome = await _run_profile_commands(
            message, candidate_id, request.session_id, session_messages, report=report
        )

    async def remember_unlock() -> None:
        from app.jobs.router import _roles_are_open
        from app.jobs.unlock import remember_unlock as remember

        if _roles_are_open(before_candidate):
            await remember(service.SessionLocal, candidate_id)

    role_turn: role_change.TurnResult | None = None
    if before_raw:
        try:
            role_turn = await role_change.after_edit(
                message,
                outcome,
                candidate_id=candidate_id,
                session_id=request.session_id,
                before_raw=before_raw,
                preferences=before_preferences,
                remember_unlock=remember_unlock,
            )
        except Exception:
            logger.warning("[eve-chat] role switch check failed", exc_info=True)
    if report is not None:
        stage, label = (
            ("confirming", "Saved to your profile. Eve is confirming the change…")
            if outcome.applied
            else ("replying", "Eve is writing her reply…")
        )
        try:
            await report(stage, label)
        except Exception:
            logger.debug("[eve-chat] progress report failed", exc_info=True)

    reading = await _within(reading_task, READING_SECONDS) if reading_task else None
    if outcome.status == "offer" and eve_memory.shared_private(reading):
        # Something private is never offered as a line for their profile.
        outcome = command_service.CommandOutcome(status="none")
    if outcome.status == "clarify" and _needs_no_clarifying(memory, reading, message):
        outcome = command_service.CommandOutcome(status="none")
    if (
        reading is not None
        and reading.open_question == "ignored"
        and outcome.status not in {"none", "offer"}
    ):
        # "Delete Java" is a request, whatever the reader made of it.
        reading.open_question = "request"
    was_asked = asked_nothing_since = False

    def apply_reading(stored: eve_memory.Memory) -> None:
        eve_memory.apply_reading(
            stored,
            reading,
            was_asked=was_asked,
            asked_nothing_since=asked_nothing_since,
            now=turn_at,
            message=message,
        )
        if reading_task is not None and reading is None:
            # The planner, which reads the whole chat, picks up what it said.
            stored["unread"] = True

    if memory is not None:
        open_question = eve_memory.waiting(memory)
        was_asked = bool(
            open_question
            and _last_asked_id(session_messages, message) == open_question["id"]
        )
        asked_nothing_since = not _questions(
            next(
                (
                    str(item.get("content") or "")
                    for item in reversed(session_messages)
                    if item.get("role") == "assistant"
                ),
                "",
            )
        )
        apply_reading(memory)
        if eve_memory.closes_something(reading):
            learned.append(apply_reading)
        context = await build_context(candidate_id, memory=memory)
        context.memory_fresh = memory_fresh
    else:
        context = await build_context(candidate_id)
        drop_raised_story_questions(context, session_messages)
    # The model could not read the message: they may well have answered, so
    # Eve does not repeat the open question on this turn.
    unread = reading_task is not None and reading is None and was_asked
    context.system_prompt += profile_command_note(outcome)
    context.system_prompt += focused_job_note(focused_job(context.jobs, message))
    context.system_prompt += better_jobs.context_note(before_raw)
    context.turn = turn_type(message)
    context.system_prompt += missing_details_note(context, message)
    # Nobody wants the next question while they are upset; it stays open.
    # An edit that is waiting for their yes still needs its own question.
    upset = (
        reading is not None
        and reading.upset
        and outcome.status not in _OWN_QUESTION_OUTCOMES
    )
    ask_change = await _dashboard_change_turn(
        context,
        candidate_id,
        message,
        session_messages,
        outcome,
        # Never a second question while one is waiting for an answer.
        may_ask=not upset and (memory is None or eve_memory.waiting(memory) is None),
    )
    asked_id = ""
    if (
        ask_change is None
        and outcome.status not in _OWN_QUESTION_OUTCOMES
        and not unread
        and not upset
    ):
        # Eve leads the chat: after responding, she asks the next story
        # question or missing detail, then offers help with the search.
        context.next_question = pick_next_question(
            context, message, session_messages, reading
        )
        context.system_prompt += next_question_note(context.next_question, context)
    shared_private = eve_memory.shared_private(reading)
    context.private_turn = shared_private
    if shared_private:
        context.system_prompt += PRIVATE_NOTE
    elif reading is not None and reading.open_question == "declined":
        context.system_prompt += DECLINED_NOTE
    if upset:
        context.system_prompt += UPSET_NOTE
    if unread:
        context.system_prompt += UNREAD_NOTE
    context.system_prompt += REPLY_NOTE
    asked_fields: dict[str, Any] = {}
    next_fields: dict[str, Any] = {}
    conversation = context.history[-eve_context.CHAT_HISTORY_MESSAGES :]
    already_saved = bool(
        session_messages
        and session_messages[-1].get("role") == "user"
        and str(session_messages[-1].get("content") or "").strip() == message
    )
    if not already_saved:
        conversation = [*conversation, {"role": "user", "content": message}]

    async def run_edit(edit_text: str) -> command_service.CommandOutcome:
        return await _run_profile_commands(
            edit_text, candidate_id, request.session_id, session_messages, report=report
        )

    searching = jobs_flow
    if role_turn is None and not searching:
        # During a switch to an unrelated role, this message answers Eve's
        # last question about it.
        try:
            role_turn = await role_change.handle_turn(
                message,
                context,
                candidate_id=candidate_id,
                session_id=request.session_id,
                raw=service._parse_raw_data(
                    (await service._get_candidate_row(candidate_id)).get("raw_data")
                ),
                edited=outcome.applied,
            )
        except Exception:
            logger.warning("[eve-chat] role switch question failed", exc_info=True)
    if role_turn is not None and role_turn.note:
        context.system_prompt += role_turn.note
    if report is not None and searching:
        try:
            await report("searching", "Eve is checking your matches…")
        except Exception:
            logger.debug("[eve-chat] progress report failed", exc_info=True)
    jobs_turn = await better_jobs.handle_turn(
        message,
        context,
        candidate_id=candidate_id,
        session_id=request.session_id,
        session_messages=session_messages,
        run_profile_commands=run_edit,
        raw=before_raw or None,
    )
    if jobs_turn is not None or (role_turn is not None and role_turn.reply):
        reply = jobs_turn.reply if jobs_turn is not None else role_turn.reply
        # These replies are written by their own flows; one that ends without
        # a question still moves the chat on with the next one.
        reply = await with_next_question(
            reply,
            context,
            conversation,
            outcome,
            latest_message=message,
            candidate_id=candidate_id,
            session_id=request.session_id,
        )
        next_fields = next_question_fields(reply, context.next_question)
        asked_id = str(next_fields.get(STORY_ITEM_FIELD) or "")
    else:
        reply = await _generate(
            context,
            conversation,
            latest_message=message,
            candidate_id=candidate_id,
            session_id=request.session_id,
        )
        reply = await without_false_promises(
            reply,
            context,
            conversation,
            outcome,
            candidate_id=candidate_id,
            session_id=request.session_id,
        )
        if outcome.status == "offer" and outcome.offer:
            # The offer question is the reply's only question, word for word,
            # so the candidate's yes or no clearly answers it.
            reply = with_offer_question(reply, outcome.offer)
        if outcome.status == "check":
            reply = with_check_question(reply, outcome.clarification)
        reply = ensure_next_step(reply, context, message)
        reply = await with_next_question(
            reply,
            context,
            conversation,
            outcome,
            latest_message=message,
            candidate_id=candidate_id,
            session_id=request.session_id,
        )
        if (
            context.next_question is None
            and ask_change is None
            and outcome.status not in _OWN_QUESTION_OUTCOMES
            and (upset or is_sign_off(message))
        ):
            reply = await without_question(
                reply,
                context,
                conversation,
                candidate_id=candidate_id,
                session_id=request.session_id,
            )
        if context.memory is not None:
            reply, asked_id = await keep_to_sheet(
                reply,
                context,
                conversation,
                latest_message=message,
                candidate_id=candidate_id,
                session_id=request.session_id,
                request_done=outcome.status == "applied",
            )
            reply = without_untrue_claims(
                reply, message, outcome, private=shared_private
            )
            open_question = eve_memory.waiting(context.memory)
            if context.turn == CONFUSED_TURN and open_question and _questions(reply):
                # Asked again in simpler words, because they did not follow.
                asked_id = open_question["id"]
            next_fields = sheet_fields(reply, context.next_question, asked_id)
        else:
            next_fields = next_question_fields(reply, context.next_question)
        if ask_change is not None:
            await change_log.mark_asked(
                service.SessionLocal, candidate_id, ask_change["id"]
            )
            asked_fields = change_log.asked_fields(ask_change)

    updated = list(session_messages)
    if not already_saved:
        updated.append({"role": "user", "content": message})
    updated.append(
        {
            "role": "assistant",
            "content": reply,
            **(
                jobs_turn.fields
                if jobs_turn is not None
                else role_turn.fields
                if role_turn is not None and role_turn.reply
                else experience_offer.fields(outcome.offer)
                if outcome.status == "offer" and outcome.offer
                else edit_check.fields(outcome.clarification, outcome.pending)
                if outcome.status == "check" and outcome.pending
                else {}
            ),
            **asked_fields,
            **next_fields,
        }
    )
    await service._save_chat_window(candidate_id, request.session_id, updated)
    learned.clear()  # kept with the rest of the turn from here on
    await save_memory(context, candidate_id, asked=asked_id, first=apply_reading)
    # The canonical profile update has already been committed above. Queue the
    # richer resume/voice/chat projection without making the chat response wait
    # for another model call; the client uses this sequence to refresh later.
    if resume_update.NOTE_HEADING in context.system_prompt:
        await _mark_resume_update(candidate_id)
    # An applied edit is already saved and verified on the profile
    # (command_service._save_resolved), so Eve replies now. The profile writer
    # rebuild runs in the background; it re-applies chat edits on every save,
    # and the client polls profile_refresh_seq to pick up its result.
    seq = await eve_runner.request_profile_ai(candidate_id, source="chat")
    profile_edits = (
        outcome.public()
        if outcome.status
        not in {"none", "offer", "declined", "unsupported", "check", "check_declined"}
        else None
    )
    if jobs_turn is not None and jobs_turn.profile_edits:
        profile_edits = jobs_turn.profile_edits
    return service.ChatResponse(
        reply=reply,
        session_id=request.session_id,
        request_id=request.request_id,
        profile_refresh_seq=seq,
        profile_edits=profile_edits,
        jobs_refresh=jobs_turn.jobs_refresh if jobs_turn is not None else None,
    )


MAX_UNDO_EDITS = 20


def undo_reply(outcome: command_service.CommandOutcome) -> str:
    """Eve's confirmation of an undo, built from what was actually restored."""
    if not outcome.changes:
        problem = " ".join(outcome.problems) or "Nothing was changed."
        return f"I couldn't undo that. {problem}"
    labels = [
        str(change["label"]).removeprefix("Undone: ") for change in outcome.changes
    ]
    shown = ", ".join(labels[:3]) + (
        f" and {len(labels) - 3} more" if len(labels) > 3 else ""
    )
    reply = f"Done, I've undone: {shown}."
    if outcome.rebuild:
        reply += " I'm restoring the original from your resume, give it a minute."
    if outcome.problems:
        reply += " " + " ".join(outcome.problems)
    return reply


async def undo_profile_edits(
    candidate_id: str, session_id: str, edit_ids: list[str]
) -> dict[str, Any]:
    """Undo the chat edits the candidate ticked, then confirm it in the chat."""
    service = _service()
    runner = eve_runner._deps()
    outcome = await command_service.undo_edits(
        candidate_id,
        list(edit_ids)[:MAX_UNDO_EDITS],
        get_profile_payload=service._get_candidate_profile_payload,
        session_factory=runner.session_factory,
        increment_matching_profile_revision=runner.increment_matching_profile_revision,
        invalidate_profile_cache=service.profile_cache.invalidate,
    )
    reply = undo_reply(outcome)
    messages = await service._load_chat_window(candidate_id, session_id)
    fields: dict[str, Any] = {}
    try:
        # An undo confirmation still says what comes next.
        context = await build_context(candidate_id)
        drop_raised_story_questions(context, messages)
        question = pick_next_question(context, "", messages)
        if question is not None and question.ask:
            reply = f"{reply} {question.ask}"
            fields = next_question_fields(reply, question)
    except Exception:
        logger.warning("[eve-chat] next question after undo failed", exc_info=True)
    await service._save_chat_window(
        candidate_id,
        session_id,
        [*messages, {"role": "assistant", "content": reply, **fields}],
    )
    seq = None
    if outcome.applied:
        # The writer reads the chat, including this confirmation, so it keeps
        # the restored values; for older edits it rebuilds them from the resume.
        seq = await eve_runner.request_profile_ai(candidate_id, source="chat")
    return {
        "reply": reply,
        "profile_edits": outcome.public(),
        "profile_refresh_seq": seq,
    }


WELCOME_BACK_KIND = "welcome_back"


async def _latest_message_kind(db: Any, candidate_id: str) -> str:
    """The ``kind`` marker of the newest stored chat message, if any."""
    result = await db.execute(
        text("""
            SELECT messages -> -1 ->> 'kind'
            FROM candidate_chat_sessions
            WHERE candidate_id = :cid AND jsonb_array_length(messages) > 0
            ORDER BY updated_at DESC
            LIMIT 1
        """),
        {"cid": candidate_id},
    )
    row = result.fetchone()
    return str(row[0] or "") if row else ""


async def welcome_back_message(
    candidate_id: str, session_id: str, last_chat_at: datetime | None
) -> dict[str, Any]:
    """Greet a candidate who returns after a break, before they type.

    Written at most once per break: the message is stored with a marker, and
    storing it moves the chat's last activity to now, so it is not repeated
    until the candidate has been away for another full break.
    """
    service = _service()
    if not eve_context.is_returning_after_break(last_chat_at):
        return {"reply": None, "created": False}
    async with service.SessionLocal() as db:
        if await _latest_message_kind(db, candidate_id) == WELCOME_BACK_KIND:
            return {"reply": None, "created": False}
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    if context.memory is not None:
        context.next_question = unprompted_question(
            context, context.history, returning=True
        )
        context.system_prompt += next_question_note(context.next_question, context)
    context.system_prompt += REPLY_NOTE
    conversation = [
        *context.history[-eve_context.CHAT_HISTORY_MESSAGES :],
        {"role": "user", "content": WELCOME_BACK_INSTRUCTION},
    ]
    reply = await _generate(
        context,
        conversation,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    reply, asked_id = await keep_to_sheet(
        reply,
        context,
        conversation,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    message = {
        "role": "assistant",
        "content": reply,
        "kind": WELCOME_BACK_KIND,
        **({STORY_ITEM_FIELD: asked_id} if asked_id else {}),
    }
    async with service.SessionLocal() as db:
        async with db.begin():
            # Same lock order as the first message, then the session lock the
            # chat turn uses, so a welcome and a reply never overwrite each other.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat:{candidate_id}:{session_id}"},
            )
            latest = await db.execute(
                text(
                    "SELECT max(updated_at) FROM candidate_chat_sessions "
                    "WHERE candidate_id = :cid"
                ),
                {"cid": candidate_id},
            )
            latest_at = latest.scalar()
            if not eve_context.is_returning_after_break(latest_at) or (
                await _latest_message_kind(db, candidate_id) == WELCOME_BACK_KIND
            ):
                return {"reply": None, "created": False}
            payload = json.dumps([message], ensure_ascii=False)
            updated = await db.execute(
                text("""
                    UPDATE candidate_chat_sessions
                    SET messages = COALESCE(messages, '[]'::jsonb)
                                   || CAST(:message AS jsonb),
                        updated_at = now()
                    WHERE candidate_id = :cid AND session_id = :sid
                """),
                {"cid": candidate_id, "sid": session_id, "message": payload},
            )
            if getattr(updated, "rowcount", 0) == 0:
                await db.execute(
                    text("""
                        INSERT INTO candidate_chat_sessions
                            (id, candidate_id, session_id, messages)
                        VALUES (gen_random_uuid(), :cid, :sid, CAST(:message AS jsonb))
                    """),
                    {"cid": candidate_id, "sid": session_id, "message": payload},
                )
    await save_memory(context, candidate_id, asked=asked_id)
    return {"reply": reply, "created": True, "kind": WELCOME_BACK_KIND}


# ---------------------------------------------------------------------------
# First message: fixed wording, never a question already answered
# ---------------------------------------------------------------------------

# The first message is written by code, not the model, so it always thanks
# the candidate and never asks for something they already gave. Each kind has
# four wordings with the same meaning, picked at random, so two people who
# compare their chats don't see the same text. {name} is ", Priya" (or "")
# and {hi} is "Hi Priya" (or "Hi").
OPENING_CALL = "call"  # the call covered their target role and more
OPENING_SHORT_CALL = "short_call"  # the call ended early or covered little
OPENING_RESUME = "resume"  # no voice call, only the resume
OPENING_COMPLETE = "complete"  # nothing important is missing
OPENING_TEMPLATES: dict[str, tuple[str, ...]] = {
    OPENING_CALL: (
        "Thanks{name}! I've got a good picture of you from our call. A few "
        "more details will help me find you better matches. {question}",
        "Thanks for the chat{name}! I learned a lot about you on the call. "
        "Just a few more details and your matches will get sharper. {question}",
        "Great talking with you{name}! I have a solid picture of what you're "
        "after. A couple more details will help me find better matches. "
        "{question}",
        "Thanks{name}, that call gave me plenty to work with. A few more "
        "answers and I can find you even better matches. {question}",
    ),
    OPENING_SHORT_CALL: (
        "Thanks{name}! We only had a quick chat, so let's cover a few basics "
        "to get your matches right. {question}",
        "Thanks for jumping on the call{name}! It was short, so I'd like to "
        "fill in a few basics for better matches. {question}",
        "Thanks{name}! Our call was brief, so a few quick details will help "
        "me find the right roles for you. {question}",
        "Good to meet you{name}! We didn't get to cover much on the call, so "
        "let's fill in a few basics. {question}",
    ),
    OPENING_RESUME: (
        "{hi}, I've gone through your resume. A few quick details will help "
        "me find you the right roles. {question}",
        "{hi}! Your resume gives me a good start. A few more details will "
        "help me find you better matches. {question}",
        "{hi}, thanks for sharing your resume. Let's add a few details so I "
        "can find the right roles for you. {question}",
        "{hi}! I've read through your resume. A few quick answers and your "
        "matches will get sharper. {question}",
    ),
    OPENING_COMPLETE: (
        "Thanks{name}! Your profile looks complete. {question}",
        "Thanks{name}! I have everything I need for now. {question}",
        "Thanks{name}, your profile is in great shape. {question}",
        "Thanks{name}! You're all set for now. {question}",
    ),
}
# Replaced in tests to pick a fixed wording.
_choose_wording = random.choice
# At most this many model checks for paraphrased answers per first message.
OPENING_MAX_CHECKS = 4


def first_name(name: str) -> str:
    """The candidate's first name for a greeting, or "" when there is none."""
    value = (name or "").strip()
    if not value or "@" in value:
        return ""
    first = value.split()[0].strip(",.")
    if first.islower() or first.isupper():
        first = first.capitalize()
    return first


def opening_kind(context: ChatContext, covered: set[str]) -> str:
    """Which first message fits what Eve learned on the call, if there was one."""
    if not (context.voice_transcript or "").strip():
        return OPENING_RESUME
    if "target roles" in covered and len(covered) >= 2:
        return OPENING_CALL
    return OPENING_SHORT_CALL


async def _sheet_opening_question(
    context: ChatContext, *, candidate_id: str, session_id: str
) -> tuple[str, set[str]]:
    """The sheet's question for a first message, and the search topics covered.

    Sets ``context.next_question`` so the caller can mark it as asked. If the
    newest call is not on the sheet yet, each pick is checked against it.
    """
    memory = context.memory or eve_memory.empty()
    covered = {
        item["topic"]
        for item in memory["questions"]
        if item["kind"] == "search" and item["status"] == "answered"
    }
    evidence = answered_evidence(context.history, context.voice_transcript)
    checks = 0
    while (question := sheet_question(context)) is not None:
        if (
            context.memory_fresh
            or checks >= OPENING_MAX_CHECKS
            or not await _revisits_answered_topic(
                question.ask,
                evidence,
                "",
                candidate_id=candidate_id,
                session_id=session_id,
            )
        ):
            context.next_question = question
            return question.ask, covered
        checks += 1
        passed = eve_memory.find(memory, question.story_id)
        if passed is None:
            break
        # Only skipped here; the reading decides how the call answered it.
        passed["active"] = False
    return "", covered


def opening_fields(context: ChatContext) -> dict[str, Any]:
    """The marker for a first message that asks a question from the sheet."""
    question = context.next_question
    return {STORY_ITEM_FIELD: question.story_id} if question and question.sheet else {}


async def save_opening_question(context: ChatContext, candidate_id: str) -> None:
    question = context.next_question
    await save_memory(
        context,
        candidate_id,
        asked=question.story_id if question and question.sheet else "",
    )


async def opening_question(
    context: ChatContext, *, candidate_id: str, session_id: str
) -> tuple[str, set[str]]:
    """The first missing detail to ask about, and the details already covered.

    The code filter knows what is on file, said or asked. The call can answer
    a topic in words the filter misses ("I want backend work" to "What are
    you looking for?"), so a model check confirms each pick before it is used.
    With a question sheet the model has read the whole call already, and the
    question is the sheet's.
    """
    if context.memory is not None:
        return await _sheet_opening_question(
            context, candidate_id=candidate_id, session_id=session_id
        )
    topics = [topic for topic, _ in _NEXT_STEP_QUESTIONS]
    missing = missing_questions(context)
    covered = set(topics) - {topic for topic, _ in missing}
    if not context.known.foreign_countries:
        covered.discard("work authorization")
    evidence = answered_evidence(context.history, context.voice_transcript)
    for index, (topic, question) in enumerate(missing):
        if index >= OPENING_MAX_CHECKS or not evidence:
            return question, covered
        if not await _revisits_answered_topic(
            question,
            evidence,
            "",
            candidate_id=candidate_id,
            session_id=session_id,
        ):
            return question, covered
        covered.add(topic)
    return "", covered


# When matches are already in New jobs as the first message is written, one
# message carries both, instead of two Eve messages back to back. {sites} is
# "112 company career sites", or "company career sites" for a small count.
OPENING_WITH_JOBS_TEMPLATES: dict[str, tuple[str, ...]] = {
    OPENING_CALL: (
        "Thanks{name}! I've got a good picture of you from our call, and I've "
        "already gone through openings from {sites}. Your strongest matches "
        "are in the New jobs tab. A few more details will sharpen them "
        "further. {question}",
        "Thanks for the chat{name}! I learned a lot about you, and I've "
        "already searched {sites} for you. Your best matches are waiting in "
        "the New jobs tab. A couple more details will make them even better. "
        "{question}",
        "Great talking with you{name}! I've already gone through {sites} and "
        "picked your strongest matches. They're in the New jobs tab. Just a "
        "few more details will sharpen them. {question}",
        "Thanks{name}, that call gave me plenty to work with. I've already "
        "scanned openings across {sites}, and your top matches are in the New "
        "jobs tab. A few more answers will make them even sharper. {question}",
    ),
    OPENING_SHORT_CALL: (
        "Thanks{name}! Even from our quick chat, I've gone through openings "
        "from {sites} and picked your best matches. They're in the New jobs "
        "tab. Let's cover a few basics to sharpen them. {question}",
        "Thanks for jumping on the call{name}! I've already searched {sites}, "
        "and your first matches are in the New jobs tab. The call was short, "
        "so a few basics will improve them. {question}",
        "Thanks{name}! I've gone through {sites} and shortlisted matches for "
        "you in the New jobs tab. Our call was brief, so a few quick details "
        "will make them better. {question}",
        "Good to meet you{name}! I've already scanned openings across {sites}, "
        "and your matches are in the New jobs tab. We didn't cover much on the "
        "call, so let's fill in a few basics. {question}",
    ),
    OPENING_RESUME: (
        "{hi}, I've gone through your resume and searched {sites} for you. "
        "Your strongest matches are in the New jobs tab. A few quick details "
        "will sharpen them. {question}",
        "{hi}! Using your resume, I've gone through openings from {sites}. "
        "Your best matches are waiting in the New jobs tab. A few more details "
        "will make them even better. {question}",
        "{hi}, thanks for sharing your resume. I've already searched {sites} "
        "and put your top matches in the New jobs tab. Let's add a few details "
        "to sharpen them. {question}",
        "{hi}! I've read your resume and scanned openings across {sites}. "
        "Your matches are ready in the New jobs tab. A few quick answers will "
        "make them sharper. {question}",
    ),
    OPENING_COMPLETE: (
        "Thanks{name}! Your profile looks complete, and I've gone through "
        "openings from {sites}. Your strongest matches are in the New jobs "
        "tab. {question}",
        "Thanks{name}! I have everything I need, and I've already searched "
        "{sites} for you. Your best matches are waiting in the New jobs tab. "
        "{question}",
        "Thanks{name}, your profile is in great shape. I've scanned openings "
        "across {sites} and put your top matches in the New jobs tab. "
        "{question}",
        "Thanks{name}! You're all set. I've gone through {sites} and "
        "shortlisted your best fits in the New jobs tab. {question}",
    ),
}


async def build_opening(
    context: ChatContext,
    *,
    candidate_id: str,
    session_id: str,
    jobs_ready: bool = False,
    sites: int | None = None,
) -> str:
    """Eve's first message: thanks by name, then one detail still missing.

    With ``jobs_ready`` the message also says the matches are in New jobs,
    quoting how many company career sites were searched.
    """
    question, covered = await opening_question(
        context, candidate_id=candidate_id, session_id=session_id
    )
    kind = opening_kind(context, covered)
    if not question:
        kind = OPENING_COMPLETE
        question = JOBS_READY_NEXT if jobs_ready else closing_offer(context)
    name = first_name(context.candidate_name)
    templates = OPENING_WITH_JOBS_TEMPLATES if jobs_ready else OPENING_TEMPLATES
    return _choose_wording(templates[kind]).format(
        name=f", {name}" if name else "",
        hi=f"Hi {name}" if name else "Hi",
        question=question,
        sites=sites_phrase(sites),
    )


# ---------------------------------------------------------------------------
# "Your matches are ready": one message, the first time jobs are available
# ---------------------------------------------------------------------------

JOBS_READY_KIND = "jobs_ready"
# Below this many sites, a number would undersell the search; say it without.
JOBS_READY_MIN_SITES = 20
JOBS_READY_TEMPLATES = (
    "I went through openings from {sites} and picked the strongest matches "
    "for your profile. They're waiting for you in the New jobs tab.",
    "I've searched {sites} and brought together the roles that fit you best. "
    "You'll find them in your New jobs tab.",
    "Good news! After going through openings on {sites}, I've shortlisted "
    "your strongest matches. They're ready in your New jobs tab.",
    "I scanned openings across {sites} and picked the best fits for your "
    "profile. Take a look in your New jobs tab.",
)
JOBS_READY_NEXT = "Want me to walk you through the top few?"
# When Eve's last question is still unanswered, point back to it instead of
# asking a second one.
JOBS_READY_PENDING = (
    "Whenever you're ready, I'd still love your answer to my question above."
)


def sites_phrase(sites: int | None) -> str:
    return (
        f"{sites} company career sites"
        if sites and sites >= JOBS_READY_MIN_SITES
        else "company career sites"
    )


def jobs_ready_text(sites: int | None, *, question_pending: bool) -> str:
    message = _choose_wording(JOBS_READY_TEMPLATES).format(sites=sites_phrase(sites))
    return f"{message} {JOBS_READY_PENDING if question_pending else JOBS_READY_NEXT}"


async def _has_message(db: Any, candidate_id: str, probe: dict[str, Any]) -> bool:
    """Whether any stored chat message carries every key/value in ``probe``."""
    result = await db.execute(
        text("""
            SELECT 1 FROM candidate_chat_sessions
            WHERE candidate_id = :cid AND messages @> CAST(:probe AS jsonb)
            LIMIT 1
        """),
        {"cid": candidate_id, "probe": json.dumps([probe])},
    )
    return result.fetchone() is not None


async def _has_message_kind(db: Any, candidate_id: str, kind: str) -> bool:
    return await _has_message(db, candidate_id, {"kind": kind})


async def _append_assistant_message(
    db: Any, candidate_id: str, session_id: str, message: dict[str, Any]
) -> None:
    payload = json.dumps([message], ensure_ascii=False)
    updated = await db.execute(
        text("""
            UPDATE candidate_chat_sessions
            SET messages = COALESCE(messages, '[]'::jsonb)
                           || CAST(:message AS jsonb),
                updated_at = now()
            WHERE candidate_id = :cid AND session_id = :sid
        """),
        {"cid": candidate_id, "sid": session_id, "message": payload},
    )
    if getattr(updated, "rowcount", 0) == 0:
        await db.execute(
            text("""
                INSERT INTO candidate_chat_sessions
                    (id, candidate_id, session_id, messages)
                VALUES (gen_random_uuid(), :cid, :sid, CAST(:message AS jsonb))
            """),
            {"cid": candidate_id, "sid": session_id, "message": payload},
        )


async def _latest_batch_summary(candidate_id: str) -> tuple[int | None, int]:
    """Sites searched for the newest batch, and how many matches New jobs shows.

    Refreshes are additive, so New jobs holds every match not hidden, from
    any batch.
    """
    from app.job_ingestion.lifecycle import candidate_visible_where

    service = _service()
    try:
        async with service.SessionLocal() as db:
            result = await db.execute(
                text(f"""
                    SELECT
                        (SELECT batch.sites_searched
                         FROM candidate_recommendation_batches batch
                         WHERE batch.candidate_id = :cid
                           AND batch.sites_searched IS NOT NULL
                         ORDER BY batch.generated_at DESC, batch.id DESC
                         LIMIT 1) AS sites_searched,
                        (SELECT COUNT(*)
                         FROM candidate_job_recommendations cjr
                         JOIN job_descriptions jd ON jd.id = cjr.job_id
                         WHERE cjr.candidate_id = :cid
                           AND cjr.hidden_at IS NULL
                           AND {candidate_visible_where("jd")}) AS visible
                """),
                {"cid": candidate_id},
            )
            row = result.mappings().fetchone()
    except Exception:
        logger.warning("[eve-chat] batch summary unavailable", exc_info=True)
        return None, 0
    if not row:
        return None, 0
    sites = row.get("sites_searched")
    return (int(sites) if sites is not None else None), int(row.get("visible") or 0)


async def jobs_ready_state(candidate_id: str) -> tuple[bool, int | None]:
    """Whether New jobs is open to them and holds matches, and sites searched."""
    from app.jobs.router import _roles_are_open

    candidate = await _service()._get_candidate_row(candidate_id)
    if not _roles_are_open(candidate):
        return False, None
    sites, visible = await _latest_batch_summary(candidate_id)
    return bool(visible), sites


async def jobs_ready_message(candidate_id: str, session_id: str) -> dict[str, Any]:
    """Tell the candidate about matches in New jobs, before they type.

    The first time: their matches are ready (once, stored with a marker).
    After that: new matches have arrived since Eve promised to keep looking
    for better ones. Sent only after the conversation has started (the first
    message comes first) and only when New jobs is open to them and holds
    matches.
    """
    from app.chat import better_jobs

    service = _service()
    none: dict[str, Any] = {"reply": None, "created": False}
    history, _ = await eve_context.load_chat_history(service.SessionLocal, candidate_id)
    if not history:
        return none
    ready, sites = await jobs_ready_state(candidate_id)
    if not ready:
        return none
    last = history[-1]
    question_pending = last["role"] == "assistant" and bool(_questions(last["content"]))
    try:
        memory = await eve_memory.load(service.SessionLocal, candidate_id)
        question_pending = question_pending or bool(
            memory and eve_memory.waiting(memory)
        )
    except Exception:
        logger.warning("[eve-chat] memory unavailable", exc_info=True)
    async with service.SessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-jobs-ready:{candidate_id}"},
            )
            if not await _has_message_kind(db, candidate_id, JOBS_READY_KIND):
                kind = JOBS_READY_KIND
                reply = jobs_ready_text(sites, question_pending=question_pending)
            else:
                follow_up = await better_jobs.follow_up_text(candidate_id)
                if not follow_up:
                    return none
                kind, reply = better_jobs.NEW_MATCHES_KIND, follow_up
            await _append_assistant_message(
                db,
                candidate_id,
                session_id,
                {"role": "assistant", "content": reply, "kind": kind},
            )
    return {"reply": reply, "created": True, "kind": kind}


# ---------------------------------------------------------------------------
# After a voice call: the call-based first message, even when a chat exists
# ---------------------------------------------------------------------------

AFTER_CALL_KIND = "after_call"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def latest_call_at(candidate_id: str) -> datetime | None:
    """When the candidate's newest voice call with a transcript was saved."""
    service = _service()
    try:
        async with service.SessionLocal() as db:
            result = await db.execute(
                text("""
                    SELECT max(created_at) FROM candidate_voice_intakes
                    WHERE candidate_id = :cid
                      AND transcript IS NOT NULL AND transcript <> ''
                """),
                {"cid": candidate_id},
            )
            value = result.scalar()
    except Exception:
        logger.warning("[eve-chat] latest voice call unavailable", exc_info=True)
        return None
    return _aware(value) if isinstance(value, datetime) else None


async def _chat_coverage(candidate_id: str) -> tuple[datetime | None, datetime | None]:
    """Up to when calls are covered by chat messages, and the last chat activity.

    The first message and every after-call message carry ``call_at``: the
    call they followed up, or for a first message without a call, when it was
    written. The last activity is only used for chats from before that marker
    existed.
    """
    service = _service()
    async with service.SessionLocal() as db:
        result = await db.execute(
            text("""
                SELECT messages, updated_at FROM candidate_chat_sessions
                WHERE candidate_id = :cid
            """),
            {"cid": candidate_id},
        )
        rows = [dict(row) for row in result.mappings().fetchall()]
    covered: datetime | None = None
    last_activity: datetime | None = None
    for row in rows:
        messages = eve_context._as_list(row.get("messages"))
        if not messages:
            continue
        updated = row.get("updated_at")
        if isinstance(updated, datetime):
            updated = _aware(updated)
            last_activity = max(last_activity or updated, updated)
        for item in messages:
            raw = item.get("call_at") if isinstance(item, dict) else None
            try:
                marked = _aware(datetime.fromisoformat(str(raw))) if raw else None
            except ValueError:
                marked = None
            if marked is not None:
                covered = max(covered or marked, marked)
    return covered, last_activity


async def after_call_due(candidate_id: str) -> datetime | None:
    """The newest voice call, if Eve has not yet followed it up in the chat.

    A candidate who chatted first (resume only, Maybe later) and talked to
    Eve later gets the call-based first message, not a welcome back.
    """
    call_at = await latest_call_at(candidate_id)
    if call_at is None:
        return None
    try:
        covered, last_activity = await _chat_coverage(candidate_id)
    except Exception:
        logger.warning("[eve-chat] chat call coverage unavailable", exc_info=True)
        return None
    if covered is not None:
        return call_at if call_at > covered else None
    if last_activity is None:
        return None  # no chat yet: the ordinary first message covers the call
    return call_at if call_at > last_activity else None


async def after_call_message(
    candidate_id: str, session_id: str, call_at: datetime
) -> dict[str, Any]:
    """Thank the candidate for the call and ask one detail still missing.

    Added to the existing conversation, once per call. Says the matches are
    in New jobs too, unless Eve already told them.
    """
    service = _service()
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    jobs_ready, sites = await jobs_ready_state(candidate_id)
    if jobs_ready:
        async with service.SessionLocal() as db:
            jobs_ready = not await _has_message_kind(db, candidate_id, JOBS_READY_KIND)
    reply = await build_opening(
        context,
        candidate_id=candidate_id,
        session_id=session_id,
        jobs_ready=jobs_ready,
        sites=sites,
    )
    marker = call_at.isoformat()
    message = {
        "role": "assistant",
        "content": reply,
        "kind": JOBS_READY_KIND if jobs_ready else AFTER_CALL_KIND,
        "call_at": marker,
        **opening_fields(context),
    }
    async with service.SessionLocal() as db:
        async with db.begin():
            # Same lock order as the first message and the welcome back.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat:{candidate_id}:{session_id}"},
            )
            if await _has_message(db, candidate_id, {"call_at": marker}):
                return {"reply": None, "created": False}
            await _append_assistant_message(db, candidate_id, session_id, message)
    await save_opening_question(context, candidate_id)
    return {"reply": reply, "created": True, "kind": message["kind"]}


# ---------------------------------------------------------------------------
# After a replaced resume: what is new, and one question about it
# ---------------------------------------------------------------------------

AFTER_RESUME_KIND = "after_resume"


async def _mark_resume_update(candidate_id: str, *, introduced: bool = False) -> None:
    service = _service()
    await resume_update.mark(service.SessionLocal, candidate_id, introduced=introduced)
    cache = getattr(service, "profile_cache", None)
    if cache is not None:
        try:
            await cache.invalidate(candidate_id)
        except Exception:
            logger.debug("[eve-chat] cache invalidation failed", exc_info=True)


async def after_resume_due(candidate_id: str) -> bool:
    """True when the candidate replaced their resume and Eve has not said so yet."""
    service = _service()
    try:
        candidate = await service._get_candidate_row(candidate_id)
        # resume_update reads raw_data itself, whether a dict or JSON text.
        return resume_update.opening_due(candidate.get("raw_data"))
    except Exception:
        logger.warning(
            "[eve-chat] candidate unavailable for resume check", exc_info=True
        )
        return False


async def after_resume_message(candidate_id: str, session_id: str) -> dict[str, Any]:
    """Tell the candidate what is new in their resume and ask about it, once."""
    service = _service()
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    instruction = resume_update.OPENING_INSTRUCTION
    if context.memory is not None and eve_memory.waiting(context.memory):
        # Never a second question while one is waiting: say what is new and
        # come back to it. The resume's own questions follow in later replies.
        context.next_question = unprompted_question(
            context, context.history, returning=True
        )
        context.system_prompt += next_question_note(context.next_question, context)
        instruction = resume_update.OPENING_INSTRUCTION_NO_QUESTION
    context.system_prompt += REPLY_NOTE
    conversation = [
        *context.history[-eve_context.CHAT_HISTORY_MESSAGES :],
        {"role": "user", "content": instruction},
    ]
    reply = await _generate(
        context,
        conversation,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    reply, asked_id = await keep_to_sheet(
        reply,
        context,
        conversation,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    message = {
        "role": "assistant",
        "content": reply,
        "kind": AFTER_RESUME_KIND,
        **({STORY_ITEM_FIELD: asked_id} if asked_id else {}),
    }
    async with service.SessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat:{candidate_id}:{session_id}"},
            )
            if not await after_resume_due(candidate_id):
                return {"reply": None, "created": False}
            await _append_assistant_message(db, candidate_id, session_id, message)
    await _mark_resume_update(candidate_id, introduced=True)
    await save_memory(context, candidate_id, asked=asked_id)
    return {"reply": reply, "created": True, "kind": AFTER_RESUME_KIND}


# ---------------------------------------------------------------------------
# Check-in: a note on their progress after a quiet half hour
# ---------------------------------------------------------------------------

CHECK_IN_KIND = "check_in"
CHECK_IN_AFTER = timedelta(minutes=30)
# Unanswered check-ins in a row before Eve waits for the candidate to write.
MAX_CHECK_INS_IN_A_ROW = 3
CHECK_IN_INSTRUCTION = (
    "(This is not a message from the candidate. They have not written for a "
    "while, so Eve checks in.) Write a short, warm check-in in your own words, "
    "like a recruiter dropping them a line: one specific thing about where "
    "their search stands right now, such as their profile strength, their "
    "matches or what you are working out together, then your next question, "
    "or, if nothing is left to ask, how you can help them next. "
    "Never say they have been away or quiet, never pressure them, and do not "
    "greet them as if they were new."
)


def _quiet_for(last_activity: datetime | None, now: datetime | None = None) -> bool:
    if last_activity is None:
        return False
    now = now or datetime.now(UTC)
    if last_activity.tzinfo is None:
        last_activity = last_activity.replace(tzinfo=UTC)
    return now - last_activity >= CHECK_IN_AFTER


def check_in_due(
    messages: list[dict[str, Any]],
    last_activity: datetime | None,
    now: datetime | None = None,
) -> bool:
    """True when Eve should check in on this chat now.

    The chat must have started, Eve must have had the last word (a message
    of theirs still waiting for a reply is never talked over), the whole
    chat must have been quiet for half an hour, and fewer than
    ``MAX_CHECK_INS_IN_A_ROW`` check-ins can be unanswered.
    """
    if not messages or not _quiet_for(last_activity, now):
        return False
    if messages[-1].get("role") != "assistant":
        return False
    unanswered = 0
    for item in reversed(messages):
        if item.get("role") == "user":
            break
        if item.get("kind") == CHECK_IN_KIND:
            unanswered += 1
    return unanswered < MAX_CHECK_INS_IN_A_ROW


async def check_in_message(candidate_id: str, session_id: str) -> dict[str, Any]:
    """Eve's note on their progress after 30 quiet minutes, with her next question.

    The client asks every half hour of inactivity; the backend decides. Storing
    the message moves the chat's last activity to now, so the next one is due
    only after another quiet half hour.
    """
    service = _service()
    messages = await service._load_chat_window(candidate_id, session_id)
    _, last_activity = await eve_context.load_chat_history(
        service.SessionLocal, candidate_id
    )
    if not check_in_due(messages, last_activity):
        return {"reply": None, "created": False}
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    if context.memory is None:
        drop_raised_story_questions(context, messages)
    context.next_question = unprompted_question(context, messages)
    context.system_prompt += (
        next_question_note(context.next_question, context)
        if context.next_question
        else NO_QUESTION_NOTE
    ) + REPLY_NOTE
    conversation = [
        *context.history[-eve_context.CHAT_HISTORY_MESSAGES :],
        {"role": "user", "content": CHECK_IN_INSTRUCTION},
    ]
    outcome = command_service.CommandOutcome(status="none")
    reply = await _generate(
        context,
        conversation,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    reply = await without_false_promises(
        reply,
        context,
        conversation,
        outcome,
        candidate_id=candidate_id,
        session_id=session_id,
    )
    reply = await with_next_question(
        ensure_next_step(reply, context, ""),
        context,
        conversation,
        outcome,
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
    asked_id = ""
    if context.memory is not None:
        reply, asked_id = await keep_to_sheet(
            reply,
            context,
            conversation,
            latest_message="",
            candidate_id=candidate_id,
            session_id=session_id,
        )
        if context.next_question is None:
            # Already reminded: a note on their progress, with no question.
            reply = remove_questions(reply, _questions(reply)) or reply
    message = {
        "role": "assistant",
        "content": reply,
        "kind": CHECK_IN_KIND,
        **(
            sheet_fields(reply, context.next_question, asked_id)
            if context.memory is not None
            else next_question_fields(reply, context.next_question)
        ),
    }
    async with service.SessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat:{candidate_id}:{session_id}"},
            )
            # The candidate may have written while Eve was drafting.
            latest = await db.execute(
                text(
                    "SELECT max(updated_at) FROM candidate_chat_sessions "
                    "WHERE candidate_id = :cid"
                ),
                {"cid": candidate_id},
            )
            if not _quiet_for(latest.scalar()):
                return {"reply": None, "created": False}
            await _append_assistant_message(db, candidate_id, session_id, message)
    await save_memory(context, candidate_id, asked=asked_id)
    logger.info(
        "[eve-chat] check_in sent candidate=%s next=%s",
        candidate_id,
        context.next_question.kind if context.next_question else "none",
    )
    return {"reply": reply, "created": True, "kind": CHECK_IN_KIND}


# ---------------------------------------------------------------------------
# Came through a job link and wants other jobs too: one greeting about it
# ---------------------------------------------------------------------------

JOB_LINK_TEMPLATE = (
    "{hi}, I saw you came here for {job}. To find you better opportunities, I "
    "need a few more details from you. You can answer me right here, or use "
    "the voice button below. {question}"
)
JOB_LINK_COMPLETE_TEMPLATE = (
    "{hi}, I saw you came here for {job}. Your profile already tells me what I "
    "need to look for similar roles. You can keep chatting with me here, or use "
    "the voice button below. {question}"
)


async def job_link_greeting_due(candidate_id: str) -> str | None:
    """The linked job Eve should greet them about, or None.

    Due once they said yes to other jobs, until the greeting is in the chat.
    """
    service = _service()
    try:
        candidate = await service._get_candidate_row(candidate_id)
        job_id = job_link.linked_job_id(candidate)
        if job_id is None:
            return None
        # Asked for right after the answer is saved: a request that was already
        # running can put the older candidate back in the cache.
        choice = job_link.choice_for(candidate, job_id) or (
            await job_link.stored_choice(service.SessionLocal, candidate_id, job_id)
        )
        if choice != job_link.CHOICE_YES or await job_link.greeted(
            service.SessionLocal, candidate_id, job_id
        ):
            return None
        return job_id
    except Exception:
        logger.warning("[eve-chat] job link state unavailable", exc_info=True)
        return None


async def job_link_message(
    candidate_id: str, session_id: str, job_id: str
) -> dict[str, Any]:
    """Greet them about the job they came for and ask the first missing detail."""
    service = _service()
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    question, _covered = await opening_question(
        context, candidate_id=candidate_id, session_id=session_id
    )
    title, company = await job_link.job_title(service.SessionLocal, job_id)
    job = f"the {title} role" if title else "a job"
    if company:
        job += f" at {company}"
    name = first_name(context.candidate_name)
    template = JOB_LINK_TEMPLATE if question else JOB_LINK_COMPLETE_TEMPLATE
    reply = template.format(
        hi=f"Hi {name}" if name else "Hi",
        job=job,
        question=question or closing_offer(context),
    )
    # Like the first message, it covers any call up to now, so a later call
    # is still followed up.
    covered_until = await latest_call_at(candidate_id) or datetime.now(UTC)
    message = {
        "role": "assistant",
        "content": reply,
        "kind": job_link.GREETING_KIND,
        "job_id": job_id,
        "call_at": covered_until.isoformat(),
        **opening_fields(context),
    }
    async with service.SessionLocal() as db:
        async with db.begin():
            # Same lock order as the first message and the welcome back.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat:{candidate_id}:{session_id}"},
            )
            if await _has_message(
                db, candidate_id, {"kind": job_link.GREETING_KIND, "job_id": job_id}
            ):
                return {"reply": None, "created": False}
            await _append_assistant_message(db, candidate_id, session_id, message)
    await save_opening_question(context, candidate_id)
    return {"reply": reply, "created": True, "kind": job_link.GREETING_KIND}


async def opening_message(candidate_id: str, session_id: str) -> dict[str, Any]:
    """Return Eve's first message, an after-call message, or a welcome back.

    A candidate with no chat gets a first message, created once: fixed
    wording that thanks them and asks one detail they have not given yet.
    When their matches are already in New jobs it says so too, so the
    separate jobs-ready message is not needed. A candidate who already chatted
    and has since talked to Eve on a call gets the same kind of message for
    that call. Otherwise, one returning after a break gets a welcome back.
    One who came through a job link and wants other jobs is greeted about that
    job first.
    """
    service = _service()
    job_id = await job_link_greeting_due(candidate_id)
    if job_id is not None:
        return await job_link_message(candidate_id, session_id, job_id)
    history, last_chat_at = await eve_context.load_chat_history(
        service.SessionLocal, candidate_id
    )
    if history:
        call_at = await after_call_due(candidate_id)
        if call_at is not None:
            return await after_call_message(candidate_id, session_id, call_at)
        if await after_resume_due(candidate_id):
            return await after_resume_message(candidate_id, session_id)
        return await welcome_back_message(candidate_id, session_id, last_chat_at)
    context = await context_with_memory(
        candidate_id, wait_seconds=READ_WAIT_FIRST_MESSAGE
    )
    jobs_ready, sites = await jobs_ready_state(candidate_id)
    reply = await build_opening(
        context,
        candidate_id=candidate_id,
        session_id=session_id,
        jobs_ready=jobs_ready,
        sites=sites,
    )
    message: dict[str, Any] = {"role": "assistant", "content": reply}
    if jobs_ready:
        # The opening already says the matches are ready; the marker stops
        # the separate jobs-ready message from repeating it.
        message["kind"] = JOBS_READY_KIND
    # Calls up to here are covered by this message: the latest call, or now
    # when there was none (resume only), so a later call is followed up.
    covered_until = await latest_call_at(candidate_id) or datetime.now(UTC)
    message["call_at"] = covered_until.isoformat()
    message.update(opening_fields(context))
    async with service.SessionLocal() as db:
        async with db.begin():
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"eve-chat-opening:{candidate_id}"},
            )
            existing = await db.execute(
                text("""
                    SELECT 1 FROM candidate_chat_sessions
                    WHERE candidate_id = :cid AND jsonb_array_length(messages) > 0
                    LIMIT 1
                """),
                {"cid": candidate_id},
            )
            if existing.fetchone():
                return {"reply": None, "created": False}
            payload = json.dumps([message])
            updated = await db.execute(
                text("""
                    UPDATE candidate_chat_sessions
                    SET messages = CAST(:messages AS jsonb), updated_at = now()
                    WHERE candidate_id = :cid AND session_id = :sid
                """),
                {"cid": candidate_id, "sid": session_id, "messages": payload},
            )
            if getattr(updated, "rowcount", 0) == 0:
                await db.execute(
                    text("""
                        INSERT INTO candidate_chat_sessions
                            (id, candidate_id, session_id, messages)
                        VALUES (gen_random_uuid(), :cid, :sid, CAST(:messages AS jsonb))
                    """),
                    {"cid": candidate_id, "sid": session_id, "messages": payload},
                )
    await save_opening_question(context, candidate_id)
    return {"reply": reply, "created": True, "jobs_ready": jobs_ready}
