"""The candidate switches to a different target role in the chat.

When a chat edit adds a role and the message says they are switching
("I want to move into data analytics", "switch my role to UX designer"), or
the edit drops their old main role, the new role becomes the main target
role (``raw_data.primary_target_role``), so matching and the profile meter
use it straight away.

* A related role (most skills carry over): Eve confirms and moves on. The
  score does not change for the switch.
* An unrelated role: the meter counts Skills, Recent work and Domain against
  the new role, so the score can drop (``app.profile.profile_meter``). New
  jobs stays open if it was open (``app.jobs.unlock``). Eve first asks why
  they are switching, then a few questions about the new role, one per turn.
  The answers are in the chat, so the profile writer adds them to the
  profile; they are also kept with the switch on the profile.

The state of the questions lives in ``raw_data.role_change``.
"""

from __future__ import annotations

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
from app.profile.role_evaluation import resolve_primary_role

logger = logging.getLogger(__name__)

STATE_KEY = "role_change"
WHY_STAGE = "why"
QUESTIONS_STAGE = "questions"
DONE_STAGE = "done"
MAX_QUESTIONS = 3
MAX_ANSWER_CHARS = 600

SWITCH_KIND = "role_switch"
QUESTION_KIND = "role_switch_question"

_SWITCH = re.compile(
    r"\b(?:switch\w*|chang\w*|replac\w*|mov\w*|transition\w*|pivot\w*|instead|rather|"
    r"no longer|any ?more|from now|career change|new (?:career|direction|field)|"
    r"only (?:want|look\w*)|focus\w* on|now (?:want|look\w*|interested|aiming))\b",
    re.I,
)
_SKIP = re.compile(
    r"^(?:skip|later|not now|no more questions?|stop|pass|i'?d rather not|"
    r"don'?t want to (?:say|answer)|prefer not to (?:say|answer))\b",
    re.I,
)
# Words that say nothing about what a role does; two roles sharing only
# these ("Software Engineer", "Sales Engineer") are not related by them.
_GENERIC_ROLE_WORDS = {
    "senior",
    "junior",
    "lead",
    "head",
    "chief",
    "principal",
    "staff",
    "sr",
    "jr",
    "associate",
    "assistant",
    "executive",
    "officer",
    "specialist",
    "consultant",
    "engineer",
    "engineering",
    "developer",
    "development",
    "manager",
    "management",
    "analyst",
    "intern",
    "trainee",
    "fresher",
    "i",
    "ii",
    "iii",
    "iv",
    "of",
    "and",
    "the",
    "a",
    "an",
    "for",
    "in",
    "at",
    "role",
    "roles",
    "job",
    "jobs",
    "team",
    "professional",
    "expert",
    "coordinator",
    "representative",
    "worker",
    "member",
}

SWITCH_TEMPLATES = (
    "I've made {to} your main target role. That's quite a change from {old}, "
    "so your profile strength may dip until your profile shows {to} "
    "experience; your New jobs stay open. What's drawing you to {to}?",
    "Done, your main target role is now {to}. Since it's quite different from "
    "{old}, your profile strength may dip for a while, but New jobs stays "
    "open. What made you decide to move into {to}?",
    "{to} is now your main target role. It's a real shift from {old}, so your "
    "profile strength may dip until we add {to} experience; New jobs stays "
    "open. What's prompting the switch?",
    "I've set {to} as your main target role. Coming from {old}, your profile "
    "strength may dip a little for now, and New jobs stays open. What's "
    "pulling you towards {to}?",
)
RELATED_NOTE = (
    "\n\nRole switch: the candidate just made {to} their main target role "
    "instead of {old}. The two are closely related, so their experience "
    "carries over and their profile strength is unchanged. Confirm the new "
    "role in one short sentence."
)
FIRST_QUESTION_TEMPLATES = (
    "Thanks, that helps. A few quick questions so your profile shows your fit "
    "for {to}. {question}",
    "That makes sense, thank you. Let me ask a few short questions about {to}. "
    "{question}",
    "Thanks for sharing that. A few quick questions to show your fit for {to}. "
    "{question}",
    "Good to know, thank you. I have a few short questions about {to}. {question}",
)
NEXT_QUESTION_TEMPLATES = (
    "Thanks, noted. {question}",
    "Got that down, thank you. {question}",
    "That's useful, thanks. {question}",
    "Noted, thank you. {question}",
)
DONE_TEXT = (
    "Thanks, that's everything I needed. I'll add your answers to your "
    "profile so it reflects your move into {to}, and your matches will "
    "follow. {next_step}"
)
SKIPPED_TEXT = "No problem, we can come back to this anytime. {next_step}"
EDITED_PREFIX = "I've added that to your profile. "
PENDING_NOTE = (
    "\n\nRole switch in progress: after answering the candidate, end your "
    "reply with exactly this question: {question}"
)

QUESTIONS_PROMPT = (
    "You help a job seeker who is switching careers. Given their previous role, "
    "their new target role, why they are switching and what their profile "
    "already says, write {count} short questions (one sentence each, under 20 "
    "words) that find evidence they can do the new role: transferable "
    "experience, related projects, courses or certifications, and the tools of "
    "the new role. Never ask about something the profile already answers. "
    'Reply only with JSON: {{"questions": ["...", "..."]}}'
)


def fallback_questions(to: str, old: str) -> list[str]:
    return [
        f"Have you done any work, projects or freelancing related to {to}? "
        "Tell me about one.",
        f"Have you taken any courses or certifications for {to}?",
        f"Which skills from your {old} work do you think carry over to {to}?",
    ]


@dataclass
class TurnResult:
    reply: str
    fields: dict[str, Any] = field(default_factory=dict)
    # Extra system note for Eve when she writes the reply herself.
    note: str = ""


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def target_roles(raw: dict[str, Any], preferences: dict[str, Any]) -> list[str]:
    """Every target role on the profile, main role first, without repeats."""
    writer = _as_dict(raw.get("profile_writer"))
    filters = _as_dict(writer.get("filters"))
    roles: list[str] = []
    seen: set[str] = set()
    for value in (
        raw.get("primary_target_role"),
        *_as_list(filters.get("target_titles")),
        *_as_list(preferences.get("preferred_roles")),
        *_as_list(raw.get("preferred_roles")),
    ):
        role = " ".join(str(value or "").split())
        if role and _key(role) not in seen:
            seen.add(_key(role))
            roles.append(role)
    return roles


def _role_words(role: str) -> set[str]:
    return {word for word in _key(role).split() if word not in _GENERIC_ROLE_WORDS}


def _mentioned(role: str, message: str) -> bool:
    words = _role_words(role) or set(_key(role).split())
    text_words = set(_key(message).split())
    return bool(words) and words <= text_words


@dataclass
class RoleSwitch:
    old: str
    new: str


def detect_switch(
    message: str,
    *,
    before: list[str],
    after: list[str],
    old_primary: str,
) -> RoleSwitch | None:
    """The switch a just-applied edit made, if it made one.

    ``before`` and ``after`` are the target roles before and after the edit.
    Adding a role is a switch when the message says so, or when the edit also
    took the old main role off the profile; otherwise it is an extra role.
    """
    if not old_primary:
        return None
    before_keys = {_key(role) for role in before}
    added = [role for role in after if _key(role) not in before_keys]
    if not added:
        return None
    old_dropped = _key(old_primary) not in {_key(role) for role in after}
    if not (old_dropped or _SWITCH.search(message)):
        return None
    new = next((role for role in added if _mentioned(role, message)), added[0])
    if _key(new) == _key(old_primary):
        return None
    return RoleSwitch(old=old_primary, new=new)


async def roles_related(
    old: str, new: str, *, candidate_id: str, session_id: str
) -> bool:
    """Whether most of the old role's skills count for the new one.

    Shared role words ("Backend Developer" and "Senior Backend Engineer")
    settle it; otherwise the LLM decides. If it cannot, the roles are treated
    as related, so a candidate is never marked down by mistake.
    """
    if _role_words(old) & _role_words(new):
        return True
    try:
        verdict = await eve_v3._complete(
            [
                {
                    "role": "system",
                    "content": (
                        "You compare two job roles. Reply only YES or NO. YES if "
                        "they are in the same career family, so most core skills "
                        "and experience from the first count directly for the "
                        "second (Backend Developer and Full Stack Developer, "
                        "Sales Executive and Account Manager). NO if the second "
                        "needs mostly different skills (Software Engineer and "
                        "Graphic Designer, Accountant and Data Scientist)."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {"previous_role": old, "new_role": new}, ensure_ascii=False
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
    except HTTPException:
        return True
    return verdict.strip().upper() != "NO"


async def role_questions(
    state: dict[str, Any],
    context: eve_v3.ChatContext,
    *,
    candidate_id: str,
    session_id: str,
) -> list[str]:
    """A few questions about the new role; fixed ones if the LLM fails."""
    to, old = str(state.get("to") or ""), str(state.get("from") or "")
    fallback = fallback_questions(to, old)
    try:
        reply = await eve_v3._complete(
            [
                {
                    "role": "system",
                    "content": QUESTIONS_PROMPT.format(count=MAX_QUESTIONS),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "previous_role": old,
                            "new_role": to,
                            "why_switching": state.get("reason") or "",
                            "profile_already_says": dict(context.known.facts),
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            candidate_id=candidate_id,
            session_id=session_id,
        )
        match = re.search(r"\{.*\}", reply, re.S)
        payload = json.loads(match.group(0)) if match else {}
    except (HTTPException, ValueError):
        return fallback
    questions = [
        " ".join(str(item).split())
        for item in _as_list(payload.get("questions"))
        if isinstance(item, str) and str(item).strip().endswith("?")
    ]
    questions = [item for item in questions if 0 < len(item.split()) <= 30]
    return questions[:MAX_QUESTIONS] or fallback


async def save_state(
    candidate_id: str, patch: dict[str, Any], *, switching_role: str | None = None
) -> None:
    """Store the switch state (and, when switching, the new main role)."""
    service = eve_v3._service()
    values: dict[str, Any] = {STATE_KEY: patch}
    if switching_role:
        values["primary_target_role"] = switching_role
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
                {"cid": candidate_id, "values": json.dumps(values, ensure_ascii=False)},
            )
            if switching_role:
                from app.profile import eve_runner

                # Matching follows the main role.
                await eve_runner._deps().increment_matching_profile_revision(
                    db, candidate_id
                )
    try:
        await service.profile_cache.invalidate(candidate_id)
    except Exception:
        logger.debug("[role-change] cache invalidation failed", exc_info=True)


def active_state(raw: dict[str, Any]) -> dict[str, Any] | None:
    state = _as_dict(raw.get(STATE_KEY))
    if state.get("stage") in {WHY_STAGE, QUESTIONS_STAGE}:
        return state
    return None


def _pending_question(state: dict[str, Any]) -> str:
    if state.get("stage") == WHY_STAGE:
        return f"What's drawing you to {state.get('to')}?"
    questions = _as_list(state.get("questions"))
    index = int(state.get("next") or 0)
    return str(questions[index]) if index < len(questions) else ""


async def after_edit(
    message: str,
    outcome: Any,
    *,
    candidate_id: str,
    session_id: str,
    before_raw: dict[str, Any],
    preferences: dict[str, Any],
    remember_unlock: Callable[[], Awaitable[None]],
) -> TurnResult | None:
    """Turn a just-applied role edit into a switch, if it is one."""
    if not getattr(outcome, "applied", False) or not any(
        change.get("section") == "profile-preferred-roles"
        for change in getattr(outcome, "changes", [])
    ):
        return None
    service = eve_v3._service()
    after_raw = service._parse_raw_data(
        (await service._get_candidate_row(candidate_id)).get("raw_data")
    )
    old_primary = resolve_primary_role(before_raw, preferences)
    switch = detect_switch(
        message,
        before=target_roles(before_raw, preferences),
        after=target_roles(after_raw, preferences),
        old_primary=old_primary,
    )
    if switch is None:
        return None
    related = await roles_related(
        switch.old, switch.new, candidate_id=candidate_id, session_id=session_id
    )
    if not related:
        # Keep New jobs open through the dip that follows.
        await remember_unlock()
    state = {
        "from": switch.old,
        "to": switch.new,
        "related": related,
        "at": datetime.now(UTC).isoformat(),
        "stage": DONE_STAGE if related else WHY_STAGE,
        "questions": [],
        "next": 0,
        "answers": [],
    }
    await save_state(candidate_id, state, switching_role=switch.new)
    logger.info("[role-change] candidate=%s related=%s", candidate_id, related)
    if related:
        return TurnResult(
            reply="", note=RELATED_NOTE.format(to=switch.new, old=switch.old)
        )
    reply = eve_v3._choose_wording(SWITCH_TEMPLATES).format(
        to=switch.new, old=switch.old
    )
    return TurnResult(reply=reply, fields={"kind": SWITCH_KIND})


async def handle_turn(
    message: str,
    context: eve_v3.ChatContext,
    *,
    candidate_id: str,
    session_id: str,
    raw: dict[str, Any],
    edited: bool,
) -> TurnResult | None:
    """Take the candidate's answer during a switch and ask the next question.

    A message that is itself a question is left to Eve, who answers it and
    asks the pending question again.
    """
    state = active_state(raw)
    if state is None:
        return None
    pending = _pending_question(state)
    if message.rstrip().endswith("?"):
        return TurnResult(reply="", note=PENDING_NOTE.format(question=pending))
    to = str(state.get("to") or "")
    if _SKIP.search(message.strip()):
        await save_state(candidate_id, {**state, "stage": DONE_STAGE})
        return TurnResult(
            reply=SKIPPED_TEXT.format(next_step=eve_v3.closing_offer(context))
        )
    answer = message.strip()[:MAX_ANSWER_CHARS]
    prefix = EDITED_PREFIX if edited else ""
    if state.get("stage") == WHY_STAGE:
        state = {**state, "reason": answer}
        questions = await role_questions(
            state, context, candidate_id=candidate_id, session_id=session_id
        )
        state = {**state, "stage": QUESTIONS_STAGE, "questions": questions, "next": 0}
        await save_state(candidate_id, state)
        reply = eve_v3._choose_wording(FIRST_QUESTION_TEMPLATES).format(
            to=to, question=questions[0]
        )
        return TurnResult(reply=prefix + reply, fields={"kind": QUESTION_KIND})
    questions = [str(item) for item in _as_list(state.get("questions"))]
    index = int(state.get("next") or 0)
    answers = [
        *_as_list(state.get("answers")),
        {"question": pending, "answer": answer},
    ]
    index += 1
    if index < len(questions):
        await save_state(candidate_id, {**state, "answers": answers, "next": index})
        reply = eve_v3._choose_wording(NEXT_QUESTION_TEMPLATES).format(
            question=questions[index]
        )
        return TurnResult(reply=prefix + reply, fields={"kind": QUESTION_KIND})
    await save_state(
        candidate_id,
        {**state, "answers": answers, "next": index, "stage": DONE_STAGE},
    )
    return TurnResult(
        reply=prefix + DONE_TEXT.format(to=to, next_step=eve_v3.closing_offer(context))
    )
