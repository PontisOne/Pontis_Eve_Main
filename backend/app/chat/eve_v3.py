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
from app.profile.role_evaluation import (
    evidence_fingerprint,
    resolve_primary_role,
    validate_snapshot,
)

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
OPENING_INSTRUCTION = (
    "The candidate has just opened the chat on their dashboard and has not "
    "written anything yet. Write your first message."
)

SEARCH_PLAN = (
    "Before writing, privately compare the candidate's latest answer with the "
    "resume, voice transcript, saved facts and every answered exchange. Treat "
    "each specific detail as known if stated in any of those sources, even if "
    "the profile writer has not saved it yet. Treat 'I don't know', refusal, "
    "deflection and a changed subject as closed for this visit. Never ask the "
    "same information again through a paraphrase or another angle. A missing "
    "detail hint is stale if the conversation already answered or declined it. "
    "Choose a question only if its answer would add a useful unknown job-search "
    "fact. Prioritize next roles or concrete directions, locations and work "
    "mode, work authorization where relevant, compensation, employment type, "
    "availability and deal-breakers. Do not turn one achievement into a chain "
    "of implementation, tuning and metric questions. After one useful follow-up, "
    "move to another unknown search detail. If the candidate wants something "
    "new, explore their next direction. If they are unsure, offer grounded "
    "directions once, then move on. If nothing useful remains unknown, respond "
    "naturally without a question. Answer the candidate's own question first. "
    "Write only the conversational reply, never your analysis."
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


async def _explicit_profile_changes(
    message: str,
    candidate_id: str,
    session_id: str,
) -> dict[str, Any]:
    """Interpret explicit edits, then resolve deletions against saved identities."""
    if not re.search(
        r"\b(remove|delete|take off|drop|join|start|available|notice)\b",
        message,
        re.I,
    ):
        return {}
    service = _service()
    candidate = await service._get_candidate_row(candidate_id)
    raw = service._parse_raw_data(candidate.get("raw_data"))
    writer = eve_context._as_dict(raw.get("profile_writer"))
    display = eve_context._as_dict(writer.get("display"))
    names = [
        str(item.get("name") or "").strip()
        for item in display.get("certifications") or []
        if isinstance(item, dict)
    ]
    names.extend(
        str(item.get("name") if isinstance(item, dict) else item).strip()
        for item in raw.get("certifications") or []
    )
    from app.profile.service import certification_key

    names = list({certification_key(name): name for name in names if name}.values())
    try:
        decision = await _complete(
            [
                {
                    "role": "system",
                    "content": (
                        "Extract only explicit candidate requests from the latest message. "
                        "Return JSON with certification_to_remove (a name or null) and "
                        "availability (a string or null). Never infer a deletion from "
                        "discussion. Availability must be the candidate's own stated "
                        "start time, such as 'immediately'. No other keys."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "message": message,
                            "saved_certifications": names,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
        extracted = json.loads(decision)
    except (HTTPException, ValueError, TypeError):
        return {}
    if not isinstance(extracted, dict):
        return {}
    updates: dict[str, Any] = {}
    target = extracted.get("certification_to_remove")
    if (
        isinstance(target, str)
        and target.strip()
        and re.search(r"\b(remove|delete|take off|drop)\b", message, re.I)
    ):
        target_key = certification_key(target)
        matches = [name for name in names if certification_key(name) == target_key]
        if len(matches) == 1 and target_key in certification_key(message):
            updates["profile_deletions"] = {"certifications": matches}
    availability = extracted.get("availability")
    if (
        isinstance(availability, str)
        and availability.strip()
        and availability.casefold().strip() in message.casefold()
        and not re.search(
            r"\b(?:cannot|can't|not)\s+(?:join|start|be available)\s+immediately\b",
            message,
            re.I,
        )
    ):
        updates["availability"] = availability.strip()[:200]
    return updates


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
        response = await service.openai_client.chat.completions.create(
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
    primary_role = resolve_primary_role(raw, preferences)
    titles = [primary_role] if primary_role else (
        filters.get("target_titles") or preferences.get("preferred_roles") or []
    )
    scoring_candidate = {
        **candidate,
        "candidate_certificates": await _load_certificates(candidate_id),
    }
    meter = _meter(scoring_candidate, raw, preferences)
    percent, label = _strength(candidate, raw, preferences, meter)
    notes = eve_context.build_system_notes(
        writer=writer,
        analyst=analyst,
        meter=meter,
        preferences=preferences,
        not_suitable_in_a_row=not_suitable,
        returning_after_break=eve_context.is_returning_after_break(last_chat_at),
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
                    "questions": role_evaluation.get("questions", []),
                },
                ensure_ascii=False,
            )
        )
    system_prompt = (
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
        )
        + "\n\n# Current conversation plan\n"
        + SEARCH_PLAN
    )
    known = KnownFacts.build(writer, preferences)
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
        "A refusal, uncertainty, or change of subject is a reason to move on, "
        "not to repeat the question.\n# Questions already discussed\n"
        + (conversation_evidence(history) or "None yet.")
    )
    return ChatContext(
        system_prompt=system_prompt,
        history=history,
        voice_transcript=voice,
        known=known,
    )


# ---------------------------------------------------------------------------
# Brevity: every message fits in two lines of the chat panel
# ---------------------------------------------------------------------------

# The chat panel shows roughly 80 characters per line. A message may be at
# most two lines; the question in it must fit on one.
MAX_REPLY_CHARS = 180
MAX_QUESTION_CHARS = 110
MAX_REPLY_SENTENCES = 2
BREVITY_CORRECTION = (
    "Your draft is too long. Rewrite it in at most two short lines (under "
    f"{MAX_REPLY_CHARS} characters in total): at most one short reaction, then "
    "one simple, clear question of one line (under 15 words) with no lists, "
    "options or sub-questions. Keep the same meaning and the same question topic."
)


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
    """Last-resort trim: one short lead sentence and one question, in order."""
    sentences = _sentences(reply)
    if not sentences:
        return reply
    questions = [s for s in sentences if s.rstrip().endswith("?")]
    question = (
        min(questions, key=len)
        if len(questions) > 1
        else (questions[0] if questions else "")
    )
    leads = [s for s in sentences if not s.rstrip().endswith("?")]
    if question:
        lead = next(
            (s for s in leads if len(s) + 1 + len(question) <= MAX_REPLY_CHARS),
            "",
        )
        return f"{lead} {question}".strip()
    kept: list[str] = []
    for sentence in sentences[:MAX_REPLY_SENTENCES]:
        if len(" ".join([*kept, sentence])) <= MAX_REPLY_CHARS:
            kept.append(sentence)
    return " ".join(kept) or sentences[0]


async def _generate(
    context: ChatContext,
    conversation: list[dict[str, str]],
    *,
    latest_message: str,
    candidate_id: str,
    session_id: str,
) -> str:
    """Generate a reply, then make sure it is at most two short lines."""
    reply = await _generate_checked(
        context,
        conversation,
        latest_message=latest_message,
        candidate_id=candidate_id,
        session_id=session_id,
    )
    if not is_too_long(reply):
        return reply
    logger.info(
        "[eve-chat] brevity_check fired candidate=%s chars=%d", candidate_id, len(reply)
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
    asked = previous_questions(
        [*context.history, {"role": "user", "content": latest_message}],
        context.voice_transcript,
    )
    if find_repeats(
        rewritten,
        known=context.known,
        asked_before=asked,
        latest_message=latest_message,
    ):
        return shorten_reply(reply)
    if not is_too_long(rewritten):
        return rewritten
    return shorten_reply(rewritten)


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
    if not repeats and _questions(reply) and len(asked) >= 2:
        if await _revisits_answered_topic(
            _questions(reply)[0],
            conversation_evidence(answered_history),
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
    still = find_repeats(
        second, known=context.known, asked_before=asked, latest_message=latest_message
    )
    if not still and _questions(second) and len(asked) >= 2:
        if await _revisits_answered_topic(
            _questions(second)[0],
            conversation_evidence(answered_history),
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

    updates = await _explicit_profile_changes(message, candidate_id, request.session_id)
    applied_updates: dict[str, Any] = {}
    if updates:
        result = await service._persist_chat_profile_update_background(
            candidate_id, updates
        )
        if result.get("deleted", {}).get("certifications"):
            applied_updates["profile_deletions"] = {
                "certifications": result["deleted"]["certifications"]
            }
        if "availability" in updates and result.get("updated"):
            applied_updates["availability"] = updates["availability"]

    context = await build_context(candidate_id)
    if applied_updates:
        context.system_prompt += (
            "\nThe candidate's explicit profile edit has been saved: "
            + json.dumps(applied_updates, ensure_ascii=False)
            + ". Acknowledge it as saved."
        )
    elif re.search(
        r"\b(remove|delete|take off|drop|join|start|available|notice)\b",
        message,
        re.I,
    ):
        context.system_prompt += (
            "\nNo profile edit was confirmed for this message. Do not claim "
            "that the requested change was saved or will certainly be saved. "
            "Ask for the exact detail if the request is ambiguous."
        )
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
    # The canonical profile update has already been committed above. Queue the
    # richer resume/voice/chat projection without making the chat response wait
    # for another model call; the client uses this sequence to refresh later.
    seq = await eve_runner.request_profile_ai(candidate_id, source="chat")
    return service.ChatResponse(
        reply=reply,
        session_id=request.session_id,
        request_id=request.request_id,
        profile_refresh_seq=seq,
        profile_updates=applied_updates,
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
