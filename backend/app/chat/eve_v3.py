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
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from app.profile import eve_context, eve_prompts, eve_runner

logger = logging.getLogger(__name__)

CHAT_TEMPERATURE = 0.7
CHAT_MAX_TOKENS = 2500
CHAT_REASONING_EFFORT = "low"
MAX_CANDIDATE_MESSAGE_CHARS = 4000
OPENING_INSTRUCTION = (
    "The candidate has just opened the chat on their dashboard and has not "
    "written anything yet. Write your first message."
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
)


@dataclass
class KnownFacts:
    """Facts already on file, keyed by the repeat-check topic names."""

    facts: dict[str, str] = field(default_factory=dict)

    @classmethod
    def build(cls, writer: dict[str, Any], preferences: dict[str, Any]) -> KnownFacts:
        filters = eve_context._as_dict(writer.get("filters"))
        prefs = preferences or {}
        facts: dict[str, str] = {}
        base = eve_context._as_dict(filters.get("base_location"))
        base_text = ", ".join(
            str(base[key]) for key in ("city", "region", "country") if base.get(key)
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
        return cls(facts)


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
            if (
                topic in known.facts
                and pattern.search(question)
                and not pattern.search(latest_message)
            ):
                reason = f"{topic}, already known: {known.facts[topic]}"
                break
        if not reason:
            for earlier in asked_before:
                if _similarity(question, earlier) >= 0.6:
                    reason = f'already asked and answered: "{earlier}"'
                    break
        if reason:
            repeats.append((question, reason))
    return repeats


def remove_questions(reply: str, questions: list[str]) -> str:
    remaining = [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", reply.strip())
        if sentence not in questions
    ]
    return " ".join(remaining).strip()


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


async def _complete(
    messages: list[dict[str, str]], *, candidate_id: str, session_id: str
) -> str:
    service = _service()
    try:
        response = await service.openai_client.chat.completions.create(
            model=service.SARVAM_MODEL,
            messages=messages,
            temperature=CHAT_TEMPERATURE,
            max_tokens=CHAT_MAX_TOKENS,
            reasoning_effort=CHAT_REASONING_EFFORT,
            _telemetry={
                "workflow": "chat_generation",
                "function_name": "eve_v3_chat_turn",
                "candidate_id": candidate_id,
                "session_id": session_id,
                "endpoint": "/api/chat",
            },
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
    reply = clean_reply(content)
    if not reply:
        raise HTTPException(
            status_code=503, detail="Eve couldn't reply just now. Please try again."
        )
    return reply


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


@dataclass
class ChatContext:
    system_prompt: str
    history: list[dict[str, str]]
    voice_transcript: str
    known: KnownFacts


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


def _strength(candidate: dict[str, Any], raw: dict[str, Any]) -> tuple[int, str]:
    eve_ai_state = eve_context._as_dict(raw.get("eve_ai"))
    meter = (
        eve_ai_state.get("meter")
        if isinstance(eve_ai_state.get("meter"), dict)
        else None
    )
    if meter and meter.get("percent") is not None:
        return int(meter["percent"]), str(meter.get("label") or "")
    try:
        from profile_strength_service import calculate_profile_strength_v2

        detail = calculate_profile_strength_v2(candidate)
        percent = int(detail.get("percent") or 0)
    except Exception:
        percent = 0
    label = "Weak" if percent < 70 else "Developing" if percent < 90 else "Strong"
    return percent, label


async def build_context(candidate_id: str) -> ChatContext:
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
    titles = filters.get("target_titles") or preferences.get("preferred_roles") or []
    percent, label = _strength(candidate, raw)
    notes = eve_context.build_system_notes(
        writer=writer,
        analyst=analyst,
        preferences=preferences,
        not_suitable_in_a_row=not_suitable,
        returning_after_break=eve_context.is_returning_after_break(last_chat_at),
    )
    system_prompt = eve_prompts.render_chat_prompt(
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
    )
    return ChatContext(
        system_prompt=system_prompt,
        history=history,
        voice_transcript=voice,
        known=KnownFacts.build(writer, preferences),
    )


async def _generate(
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
) -> str:
    messages = [{"role": "system", "content": context.system_prompt}, *conversation]
    reply = await _complete(messages, candidate_id=candidate_id, session_id=session_id)
    # The latest message answers Eve's previous question, but history was
    # loaded before it was saved; add it so that question counts as answered.
    answered_history = [
        *context.history,
        {"role": "user", "content": latest_message},
    ]
    asked = previous_questions(answered_history, context.voice_transcript)
    repeats = find_repeats(
        reply, known=context.known, asked_before=asked, latest_message=latest_message
    )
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
    still = find_repeats(
        second, known=context.known, asked_before=asked, latest_message=latest_message
    )
    if not still:
        return second
    trimmed = remove_questions(second, [question for question, _ in still])
    logger.info(
        "[eve-chat] repeat_check removed_question candidate=%s remaining_chars=%d",
        candidate_id,
        len(trimmed),
    )
    return trimmed or second


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


async def chat_turn(request: Any) -> Any:
    """Answer one candidate message; the caller owns request idempotency."""
    service = _service()
    candidate_id = str(request.candidate_id)
    latest = next((m for m in reversed(request.messages) if m.role == "user"), None)
    if latest is None or not latest.content.strip():
        raise HTTPException(status_code=400, detail="Please type a message for Eve.")
    message = latest.content.strip()[:MAX_CANDIDATE_MESSAGE_CHARS]

    context = await build_context(candidate_id)
    conversation = context.history[-eve_context.CHAT_HISTORY_MESSAGES :]
    session_messages = await service._load_chat_window(candidate_id, request.session_id)
    already_saved = bool(
        session_messages
        and session_messages[-1].get("role") == "user"
        and str(session_messages[-1].get("content") or "").strip() == message
    )
    if not already_saved:
        conversation = [*conversation, {"role": "user", "content": message}]
    reply = await _generate(
        context,
        conversation,
        latest_message=message,
        candidate_id=candidate_id,
        session_id=request.session_id,
    )

    updated = list(session_messages)
    if not already_saved:
        updated.append({"role": "user", "content": message})
    updated.append({"role": "assistant", "content": reply})
    await service._save_chat_window(candidate_id, request.session_id, updated)
    seq = await eve_runner.request_profile_ai(candidate_id, source="chat")
    return service.ChatResponse(
        reply=reply,
        session_id=request.session_id,
        request_id=request.request_id,
        profile_refresh_seq=seq,
    )


async def opening_message(candidate_id: str, session_id: str) -> dict[str, Any]:
    """Return Eve's first message, generated once for a candidate with no chat."""
    service = _service()
    history, _ = await eve_context.load_chat_history(service.SessionLocal, candidate_id)
    if history:
        return {"reply": None, "created": False}
    context = await build_context(candidate_id)
    reply = await _generate(
        context,
        [{"role": "user", "content": OPENING_INSTRUCTION}],
        latest_message="",
        candidate_id=candidate_id,
        session_id=session_id,
    )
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
            payload = json.dumps([{"role": "assistant", "content": reply}])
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
    return {"reply": reply, "created": True}
