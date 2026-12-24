"""Eve's private memory: her question sheet and what the candidate told her.

The model does the judging. The question planner (``story_review``) reads the
resume, the whole call and the chat and decides what is missing; ``read_message``
reads each chat message and decides whether it answers the open question. This
module keeps their judgments and enforces the rules around them:

- a question that was answered or refused stays closed, whatever a later
  planner run says;
- only one question is open ("waiting") at a time, and it stays open until it
  is answered, refused, or ignored twice;
- a request ("delete Java") is never counted as ignoring the question.

Question statuses:
  open      not asked yet
  waiting   asked, no answer yet
  answered  closed, with the answer
  declined  they do not want to say; closed for good
  parked    ignored twice; asked one last time on a later visit
  dropped   ignored on that last try; closed for good

Everything except loading and saving is plain data in, plain data out.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text

from app.profile import eve_prompts
from app.profile.eve_context import RETURNING_AFTER
from app.profile.story_review import (
    PERSONAL_ANSWER,
    PRIVATE_MATTER,
    AnswerChecks,
    FoundAnswers,
    kept_answer,
    names_it,
    plain_yes_or_no,
    quoted,
)

logger = logging.getLogger(__name__)

VERSION = 1
CLOSED = frozenset({"answered", "declined", "dropped"})
# Kinds the planner invents, on top of the dates and the search topics.
INVENTED_KINDS = frozenset({"own", "check", "role"})
MAX_OPEN_INVENTED = 8
# Ignored this many times in one visit, a question waits for a later visit.
MAX_IGNORED = 2
# Eve sends the same unanswered question at most this many times while the
# candidate stays silent.
MAX_ASKS_WITHOUT_REPLY = 2
MAX_FACTS = 200
MAX_FACT_CHARS = 300
MAX_FACTS_IN_NOTE = 80
SAME_QUESTION_SIMILARITY = 0.6
PERSONAL = "Personal; they need not say more"

# "They want Java removed from their profile" is a request, not a detail.
_EDIT_REQUEST = re.compile(
    r"\b(?:wants?|asks?|asked|requests?|requested|would like)\b.*"
    r"\b(?:removed?|deleted?|updated?|changed?|added?|corrected)\b",
    re.I,
)

# "Wants to know where the applied jobs are" is a question, not a detail.
_ASKS_EVE = re.compile(
    r"\b(?:wants?|asks?|asked|asking|would like|wondering|wonders)\s+"
    r"(?:to (?:know|see|find|understand|check|view)|about|where|how|why|when|what|if|"
    r"whether|eve)\b",
    re.I,
)
# Nothing to rule out, no certificates: a complete answer to these topics.
_NOTHING = re.compile(
    r"\W*(?:(?:no|nope|nah|um+|well|ok|okay)\W+)?"
    r"(?:no|nope|nah|none|nothing|not really|not any|no idea|"
    r"can'?t think of any(?:thing)?)"
    r"(?:\W+(?:really|much|as such|special|specific|in particular|at all|else|for now|"
    r"right now|comes to mind))*\W*",
    re.I,
)
_ASKS_WHAT_THEY_WANT = re.compile(
    r"\bhands-on\b|\b(?:lead|kind of|type of) (?:role|job|position)s?\b", re.I
)
_MAY_BE_NOTHING = frozenset({"wants and deal-breakers", "certifications"})
_ALREADY_TOLD = re.compile(
    r"\b(?:already|just)\s+(?:told|said|answered|mentioned|shared|gave|explained)\b"
    r"|\b(?:told|answered)\s+(?:you|that|this|it)\s+(?:already|before|earlier)\b"
    r"|\b(?:asked|asking)\s+(?:me\s+)?(?:that|this|the same)\b.*"
    r"\b(?:already|again|before)\b",
    re.I,
)

Memory = dict[str, Any]
Question = dict[str, Any]


def _clean(value: Any, limit: int = MAX_FACT_CHARS) -> str:
    return " ".join(str(value or "").split())[:limit]


def slug(value: Any, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:limit]


def _words(value: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", value.lower()) if len(word) > 3}


def _same_question(first: str, second: str) -> bool:
    a, b = _words(first), _words(second)
    return bool(a and b) and len(a & b) / len(a | b) >= SAME_QUESTION_SIMILARITY


def empty() -> Memory:
    return {"version": VERSION, "questions": [], "facts": [], "read": {}, "visit": 1}


def normalise(value: Any) -> Memory:
    memory = empty()
    if isinstance(value, dict):
        memory.update(value)
    memory["questions"] = [
        item
        for item in memory.get("questions") or []
        if isinstance(item, dict) and item.get("id") and item.get("ask")
    ]
    memory["facts"] = [
        item for item in memory.get("facts") or [] if isinstance(item, dict)
    ]
    return memory


def find(memory: Memory, question_id: str) -> Question | None:
    return next(
        (item for item in memory["questions"] if item["id"] == question_id), None
    )


def waiting(memory: Memory) -> Question | None:
    """The question Eve asked that they have not answered yet."""
    return next(
        (
            item
            for item in memory["questions"]
            if item["status"] == "waiting" and item.get("active", True)
        ),
        None,
    )


def _close(question: Question, status: str, answer: str = "", source: str = "") -> None:
    question["status"] = status
    if answer:
        question["answer"] = _clean(answer)
    if source:
        question["source"] = source
    question.pop("follow_up", None)


def _new_question(question_id: str, item: dict[str, Any]) -> Question:
    return {
        "id": question_id,
        "kind": str(item.get("kind") or "own"),
        "topic": str(item.get("topic") or ""),
        "about": _clean(item.get("observation"), 500),
        "ask": _clean(item.get("ask")),
        "priority": int(item.get("priority") or 3),
        "order": int(item.get("order") or 0),
        "status": "open",
        "ignored": 0,
        **({"fact_id": str(item["id"])} if item.get("key") else {}),
    }


# ---------------------------------------------------------------------------
# From the question planner
# ---------------------------------------------------------------------------


def _match(memory: Memory, item: dict[str, Any]) -> tuple[str, Question | None]:
    """The id an item has on the sheet, and the question if it is there.

    A date fact is the same one when its employers or its months match, so
    neither correcting a date nor renaming an employer reopens it. The planner
    numbers its own questions afresh, so one that is new gets an id made from
    its wording.
    """
    question_id = str(item.get("key") or item.get("id") or "")
    found = find(memory, question_id)
    if found is None and item.get("key"):
        found = next(
            (
                question
                for question in memory["questions"]
                if question.get("fact_id") == item.get("id")
            ),
            None,
        )
    if found is not None or item.get("kind") not in INVENTED_KINDS:
        return question_id, found
    ask = _clean(item.get("ask"))
    question_id = f"{item['kind']}:{slug(ask)}"
    found = find(memory, question_id) or next(
        (
            other
            for other in memory["questions"]
            if other["kind"] in INVENTED_KINDS and _same_question(other["ask"], ask)
        ),
        None,
    )
    return question_id, found


def _confirming(ask: str, heard: Any) -> str:
    """An unclear call detail is checked, never asked as if they never said it."""
    heard = _clean(heard, 120).strip(" .\"'")
    if not heard:
        return ask
    return f'On the call I heard "{heard}" but the line was not clear. What was it?'


def merge_plan(
    memory: Memory, plan: dict[str, Any], *, source: str = "", answers: bool = True
) -> None:
    """Fold a planner run into the sheet. Closed questions stay closed.

    Without ``answers`` the run adds and rewords questions but closes none,
    apart from what would lift the profile, which it checks on the resume.
    """
    invented = sum(
        1
        for item in memory["questions"]
        if item["kind"] in INVENTED_KINDS and item["status"] not in CLOSED
    )
    for item in plan.get("items") or []:
        if not isinstance(item, dict) or not _clean(item.get("ask")):
            continue
        question_id, question = _match(memory, item)
        status = str(item.get("status") or "pending")
        if (
            status in {"answered", "declined"}
            and not answers
            and item.get("kind") != "profile"
        ):
            continue
        if question is None:
            if item.get("kind") == "profile":
                continue  # only the profile meter adds these (``sync``)
            if item.get("kind") in INVENTED_KINDS and status in {"pending", "unclear"}:
                if invented >= MAX_OPEN_INVENTED:
                    continue
                invented += 1
            question = _new_question(question_id, item)
            memory["questions"].append(question)
        if question["status"] in CLOSED:
            continue
        if status in {"answered", "declined"}:
            _close(question, status, str(item.get("answer") or ""), source)
            continue
        if question["status"] == "open":
            fresh = _new_question(question["id"], {**item, "kind": question["kind"]})
            heard = _clean(item.get("answer"), 120)
            if status == "unclear" and heard == PERSONAL_ANSWER:
                status = "pending"  # a private matter is never said back
            if question.get("heard") == PERSONAL_ANSWER:
                question.pop("confirm", None)
            confirming = question.get("confirm") and status != "unclear"
            for key in ("about", "ask", "priority", "order"):
                if key != "ask" or not confirming:  # still to be checked
                    question[key] = fresh[key]
            if status == "unclear":
                question["confirm"] = True
                question["heard"] = heard
                question["ask"] = _confirming(question["ask"], heard)


def add_facts(memory: Memory, facts: Any, *, source: str, now: datetime) -> None:
    """Remember what they said. A personal reason is kept only as "personal"."""
    known = {_clean(item.get("text")).lower() for item in memory["facts"]}
    for item in facts or []:
        if not isinstance(item, dict):
            continue
        text_value = _clean(item.get("text"))
        personal = bool(item.get("personal") or PRIVATE_MATTER.search(text_value))
        topic = _clean(item.get("topic"), 80)
        fact = (
            f"{topic or 'Something they shared'}: {PERSONAL}"
            if personal
            else text_value
        )
        if not fact or fact.lower() in known:
            continue
        known.add(fact.lower())
        memory["facts"].append(
            {
                "text": fact,
                "topic": topic,
                "source": str(item.get("source") or source),
                "at": now.isoformat(),
            }
        )
    memory["facts"] = memory["facts"][-MAX_FACTS:]


def absorb_plan(
    memory: Memory, plan: dict[str, Any], read: dict[str, str], now: datetime
) -> None:
    """Merge a planner run; keep its answers and facts only for something new.

    The planner reruns after every chat message, but ``read_message`` has
    judged that message already, with the open question in front of it. The
    planner's word counts for a new resume or call, and when a chat message
    could not be read.
    """
    new_sources = memory.get("read") != read
    missed_message = bool(memory.pop("unread", False))
    merge_plan(memory, plan, answers=new_sources or missed_message)
    if new_sources or missed_message:
        add_facts(memory, plan.get("facts"), source="call", now=now)
    if plan.get("incomplete"):
        memory["unread"] = True  # the next run looks for answers again
    memory["read"] = dict(read)


def _only_what_was_heard(question: Question, value: str) -> bool:
    """Whether a saved value is just the unclear call detail, not an answer.

    The profile is written from the same call, so it may hold the very words
    Eve still has to check. A value that is saved later settles the question.
    """
    if not question.get("confirm"):
        return False
    heard = _words(str(question.get("heard") or ""))
    first = question.setdefault("heard_as", value)
    return value == first or bool(heard and heard <= _words(value))


def sync(
    memory: Memory,
    *,
    facts: list[dict[str, Any]],
    known: dict[str, str],
    foreign: bool,
    gaps: list[dict[str, Any]],
) -> None:
    """Line the sheet up with the profile as it is now.

    A search detail saved on the profile is answered. A date question goes
    away when the dates no longer show it, a profile gap when it is filled.
    """
    current: set[str] = set()
    for item in [*facts, *gaps]:
        question_id, question = _match(memory, item)
        if question is None:
            question = _new_question(
                question_id,
                {"observation": item.get("about"), "priority": 3, "order": 900, **item},
            )
            memory["questions"].append(question)
        elif item.get("key"):
            question["fact_id"] = str(item["id"])
        current.add(question["id"])
    for question in memory["questions"]:
        if question["kind"] == "search":
            value = known.get(question["topic"])
            if (
                value
                and question["status"] not in CLOSED
                and not _only_what_was_heard(question, value)
            ):
                _close(question, "answered", value, "profile")
            if question["topic"] == "work authorization":
                question["active"] = foreign
        elif question["kind"] not in INVENTED_KINDS:
            question["active"] = question["id"] in current


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------


def current_visit(memory: Memory, now: datetime) -> int:
    """The visit number: an hour without a message from them starts a new one."""
    visit = int(memory.get("visit") or 1)
    try:
        last = datetime.fromisoformat(str(memory.get("last_message_at") or ""))
    except ValueError:
        return visit
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return visit + 1 if now - last >= RETURNING_AFTER else visit


def still_open(memory: Memory, now: datetime) -> list[Question]:
    """Every question left to ask, in the order Eve asks them.

    The one waiting for an answer comes first, then the open ones, then any
    they ignored on an earlier visit.
    """
    visit = current_visit(memory, now)
    active = [item for item in memory["questions"] if item.get("active", True)]

    def ordered(status: str) -> list[Question]:
        return sorted(
            (item for item in active if item["status"] == status),
            key=lambda item: (item["priority"], item["order"]),
        )

    parked = [
        item for item in ordered("parked") if int(item.get("parked_visit") or 0) < visit
    ]
    return [*ordered("waiting"), *ordered("open"), *parked]


def mark_asked(memory: Memory, question_id: str) -> None:
    question = find(memory, question_id)
    if question is None or question["status"] in CLOSED:
        return
    if question["status"] == "parked":
        question["last_try"] = True
    question["status"] = "waiting"
    question["asks_without_reply"] = int(question.get("asks_without_reply") or 0) + 1


def may_repeat_unprompted(memory: Memory) -> bool:
    """Whether a message Eve sends first may ask the waiting question again."""
    question = waiting(memory)
    return (
        question is None
        or int(question.get("asks_without_reply") or 0) < MAX_ASKS_WITHOUT_REPLY
    )


# ---------------------------------------------------------------------------
# Reading a chat message
# ---------------------------------------------------------------------------


Verdict = Literal["answered", "partial", "declined", "request", "ignored", "none"]


class ReadAnswer(BaseModel):
    id: str = Field(max_length=120)
    quote: str = Field(default="", max_length=600)
    answer: str = Field(default="", max_length=600)


class ReadFact(BaseModel):
    quote: str = Field(default="", max_length=600)
    text: str = Field(max_length=600)
    topic: str = Field(default="", max_length=120)
    personal: bool = False


class Reading(BaseModel):
    """What one candidate message does to the sheet."""

    # What the model says, in simple questions; ``checked`` turns them into
    # ``open_question``, the verdict the sheet works with.
    wants_something: bool = False
    leaving_or_lost: bool = False
    upset: bool = False
    answers: Literal["fully", "vaguely", "no"] | None = None
    refuses: bool = False
    open_question: Verdict = "none"
    answer: str = Field(default="", max_length=600)
    personal: bool = False
    follow_up: str = Field(default="", max_length=300)
    also_answered: list[ReadAnswer] = Field(default_factory=list, max_length=20)
    facts: list[ReadFact] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def _tolerate(cls, value: Any) -> Any:
        """One odd field never costs the whole reading."""
        if not isinstance(value, dict):
            return value
        value = {key: item for key, item in value.items() if item is not None}
        if "answers" in value and value["answers"] not in ("fully", "vaguely", "no"):
            value["refuses"] = value.get("refuses") is True or str(
                value["answers"]
            ).lower().startswith(("refus", "declin"))
            value["answers"] = "no"
        for key, needed in (("also_answered", "id"), ("facts", "text")):
            if key in value:
                rows = value[key] if isinstance(value[key], list) else []
                value[key] = [
                    {name: item for name, item in row.items() if item is not None}
                    for row in rows
                    if isinstance(row, dict) and row.get(needed)
                ]
        return value


def _verdict(reading: Reading, *, asked: bool) -> Verdict:
    if not asked:
        return "none"
    if reading.answers == "fully":
        return "answered"
    if reading.refuses:
        return "declined"
    if reading.leaving_or_lost:
        return "none"
    if reading.answers == "vaguely" and reading.answer.strip():
        return "partial"
    return "request" if reading.wants_something else "ignored"


def shared_private(reading: Reading | None) -> bool:
    """Whether they just told something personal, such as an illness at home."""
    return reading is not None and (
        reading.personal
        or reading.answer == PERSONAL_ANSWER
        or any(fact.personal for fact in reading.facts)
        or any(item.answer == PERSONAL_ANSWER for item in reading.also_answered)
    )


def checked(reading: Reading, message: str, *, kind: str = "") -> Reading:
    """The reading with what the model must not get wrong enforced in code.

    A detail counts only with words from the message, so nothing invented is
    remembered. A message that wants something never counts as ignoring the
    question. A private reason is a full answer, kept only as "personal".
    ``kind`` is the kind of the open question.
    """
    if reading.answers is not None:
        reading.open_question = _verdict(reading, asked=bool(kind))
    reading.facts = [
        fact
        for fact in reading.facts
        if quoted(fact.quote, message)
        and not _EDIT_REQUEST.search(fact.text)
        and not _ASKS_EVE.search(fact.text)
    ]
    reading.also_answered = [
        item
        for item in reading.also_answered
        if quoted(item.quote, message) and names_it(item.id, item.quote)
    ]
    for item in reading.also_answered:
        item.answer = kept_answer(
            item.answer,
            kind=item.id.partition(":")[0],
            personal=bool(PRIVATE_MATTER.search(item.quote)),
        )
    if reading.open_question == "declined":
        # Refusing to answer is not itself something private.
        reading.personal = False
        for fact in reading.facts:
            fact.personal = bool(PRIVATE_MATTER.search(fact.quote))
    if reading.open_question == "ignored" and (
        reading.wants_something or "?" in message
    ):
        reading.open_question = "request"
    if (
        reading.open_question == "ignored"
        and kind != "search"
        and any(fact.personal for fact in reading.facts)
    ):
        reading.open_question = "answered"  # "personal stuff" is an answer
    if reading.open_question == "ignored" and reading.upset:
        reading.open_question = "request"  # venting is not ignoring the question
    if reading.open_question in {"answered", "partial"} and (
        reading.personal
        or PRIVATE_MATTER.search(reading.answer)
        or any(fact.personal for fact in reading.facts)
    ):
        reading.open_question = "answered"
        reading.answer = kept_answer(reading.answer, kind=kind, personal=True)
        if kind == "search" and reading.answer == PERSONAL_ANSWER:
            reading.answer = plain_yes_or_no(message) or PERSONAL_ANSWER
        reading.personal = True
        reading.follow_up = ""
    return reading


async def read_message(
    memory: Memory,
    message: str,
    recent: list[dict[str, Any]],
    complete_json: Callable[[list[dict[str, str]]], Awaitable[str]],
) -> Reading | None:
    """What the message answers and tells, judged by the model; None if it fails."""
    question = waiting(memory)
    payload = {
        "OPEN_QUESTION": question
        and {
            "ask": question.get("follow_up") or question["ask"],
            "about": question["about"],
        },
        "QUESTIONS": [
            {
                "id": item["id"],
                "ask": item["ask"],
                **({"about": item["topic"]} if item.get("topic") else {}),
                **({"answer": item["answer"]} if item.get("answer") else {}),
            }
            for item in memory["questions"]
            if item is not question and item.get("active", True)
        ],
        "RECENT_CONVERSATION": [
            {
                "role": "Eve" if item.get("role") == "assistant" else "Candidate",
                "content": str(item.get("content") or "")[:1500],
            }
            for item in recent[-6:]
        ],
        "MESSAGE": message,
    }
    messages = [
        {"role": "system", "content": eve_prompts.MESSAGE_READER_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    for attempt in range(2):
        try:
            content = await complete_json(messages)
            start, end = content.find("{"), content.rfind("}")
            reading = checked(
                Reading.model_validate_json(content[start : end + 1]),
                message,
                kind=question["kind"] if question else "",
            )
        except Exception as error:  # provider and validation failures alike
            # The raw output holds candidate data, so only the type is logged.
            logger.warning(
                "[eve-memory] message reading failed attempt=%d error=%s",
                attempt + 1,
                type(error).__name__,
            )
            continue
        if (
            question
            and question["kind"] != "search"
            and _ASKS_WHAT_THEY_WANT.search(reading.follow_up)
        ):
            # It strayed to another topic: ask about this one once more.
            reading.follow_up = question["ask"]
        if (
            question
            and question.get("topic") in _MAY_BE_NOTHING
            and _NOTHING.fullmatch(message.strip())
        ):
            reading.open_question = "answered"
            reading.answer, reading.follow_up = "Nothing in particular", ""
        if (
            reading.facts
            and not reading.also_answered
            and reading.open_question not in {"answered", "partial"}
        ):
            await _find_answered(memory, reading, message, recent, complete_json)
        if reading.also_answered:
            await _prove_also_answered(memory, reading, recent, complete_json)
        return reading
    return None


async def _find_answered(
    memory: Memory,
    reading: Reading,
    message: str,
    recent: list[dict[str, Any]],
    complete_json: Callable[[list[dict[str, str]]], Awaitable[str]],
) -> None:
    """Find the question a detail belongs to when Eve had asked another one.

    They told her something, but it answered nothing she can see. Looking only
    for the question it fits finds it more often. Best-effort.
    """
    questions = [
        {"id": item["id"], "about": item.get("topic") or "", "ask": item["ask"]}
        for item in memory["questions"]
        if item["status"] not in CLOSED and item.get("active", True)
    ]
    before = str(recent[-1].get("content") or "")[:1500] if recent else ""
    payload = {
        "QUESTIONS": questions,
        "TRANSCRIPT": f"Eve: {before}\nCandidate: {message}",
    }
    messages = [
        {"role": "system", "content": eve_prompts.ANSWER_CHECK_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    try:
        content = await complete_json(messages)
        start, end = content.find("{"), content.rfind("}")
        found = FoundAnswers.model_validate_json(content[start : end + 1]).answers
    except Exception as error:  # provider and validation failures alike
        logger.warning("[eve-memory] second look failed %s", type(error).__name__)
        return
    asked = {item["id"] for item in questions}
    reading.also_answered = [
        ReadAnswer(
            id=item.id,
            quote=item.quote,
            answer=kept_answer(
                item.answer,
                kind=item.id.partition(":")[0],
                personal=item.personal or bool(PRIVATE_MATTER.search(item.quote)),
                quote=item.quote,
            ),
        )
        for item in found
        if item.id in asked
        and quoted(item.quote, message)
        and names_it(item.id, item.quote)
    ]


async def _prove_also_answered(
    memory: Memory,
    reading: Reading,
    recent: list[dict[str, Any]],
    complete_json: Callable[[list[dict[str, str]]], Awaitable[str]],
) -> None:
    """Keep an answer to a question Eve did not just ask only if it fits.

    These close questions, and can replace an answer she has, so a second
    look checks that the words are about that question. When that look fails,
    nothing already answered is replaced.
    """
    said_before = str(recent[-1].get("content") or "")[:1500] if recent else ""
    pairs = []
    for item in reading.also_answered:
        question = find(memory, item.id)
        if question is not None:
            pairs.append(
                {
                    "id": item.id,
                    "wants_to_know": f"{question.get('topic', '')} {question['ask']}",
                    "said_before": said_before,
                    "words": item.quote,
                }
            )
    messages = [
        {"role": "system", "content": eve_prompts.ANSWER_PROOF_PROMPT},
        {"role": "user", "content": json.dumps(pairs, ensure_ascii=False)},
    ]
    try:
        content = await complete_json(messages)
        start, end = content.find("{"), content.rfind("}")
        checks = AnswerChecks.model_validate_json(content[start : end + 1]).checks
        kept = {check.id for check in checks if check.answers}
    except Exception as error:  # provider and validation failures alike
        logger.warning("[eve-memory] answer proof failed %s", type(error).__name__)
        kept = {
            item["id"] for item in memory["questions"] if item["status"] not in CLOSED
        }
    reading.also_answered = [item for item in reading.also_answered if item.id in kept]


def says_already_told(message: str) -> bool:
    return bool(_ALREADY_TOLD.search(message))


def closes_something(reading: Reading | None) -> bool:
    """Whether the message told anything that must not be asked for again."""
    return reading is not None and bool(
        reading.open_question in {"answered", "declined"}
        or reading.also_answered
        or reading.facts
    )


def apply_reading(
    memory: Memory,
    reading: Reading | None,
    *,
    was_asked: bool,
    now: datetime,
    message: str = "",
    asked_nothing_since: bool = False,
) -> None:
    """Update the sheet with what their message did.

    ``was_asked`` is true when Eve's last message asked the waiting question.
    Only then can the message have ignored it. "I already told you" ends the
    question for this visit, and has the whole chat read again for the answer.
    It is about the waiting question too when Eve's last message asked nothing
    (``asked_nothing_since``), as after they were upset.
    """
    memory["visit"] = current_visit(memory, now)
    memory["last_message_at"] = now.isoformat()
    question = waiting(memory)
    if question is not None:
        question["asks_without_reply"] = 0
    if reading is None:
        return
    if question is not None:
        result = reading.open_question
        if result == "answered":
            _close(question, "answered", reading.answer or "Answered in chat", "chat")
        elif result == "declined":
            _close(question, "declined", source="chat")
        elif result == "partial":
            if question.get("follow_up") or not reading.follow_up:
                # Asked once for the missing part already: take what they gave.
                _close(question, "answered", reading.answer or "Not sure", "chat")
            else:
                question["follow_up"] = _clean(reading.follow_up)
                question["answer"] = _clean(reading.answer)
        elif (was_asked or asked_nothing_since) and says_already_told(message):
            memory["unread"] = True
            question["status"] = "parked"
            question["parked_visit"] = memory["visit"]
            question.pop("follow_up", None)
        elif result == "ignored" and was_asked:
            question["ignored"] = int(question.get("ignored") or 0) + 1
            if question.get("last_try"):
                _close(question, "dropped")
            elif question["ignored"] >= MAX_IGNORED:
                question["status"] = "parked"
                question["parked_visit"] = memory["visit"]
                question.pop("follow_up", None)
    for item in reading.also_answered:
        other = find(memory, item.id)
        if (
            other is not None
            and _clean(item.answer)
            and (other is not question or other["status"] == "waiting")
        ):
            _close(other, "answered", item.answer, "chat")
    add_facts(
        memory,
        [fact.model_dump() for fact in reading.facts],
        source="chat",
        now=now,
    )


# ---------------------------------------------------------------------------
# What Eve and the planner are told
# ---------------------------------------------------------------------------


def note(memory: Memory) -> str:
    """Everything already answered or told, for Eve to check before she asks."""
    answered = [
        f"- {item['ask']} -> {item.get('answer') or 'already answered'}"
        for item in memory["questions"]
        if item["status"] == "answered"
    ]
    refused = [
        f"- {item['ask']}"
        for item in memory["questions"]
        if item["status"] in {"declined", "dropped", "parked"}
    ]
    facts = [f"- {item['text']}" for item in memory["facts"][-MAX_FACTS_IN_NOTE:]]
    lines = [
        "\n\n# Your private memory of them",
        "Everything below is already known, from their resume, the call, the "
        "chat and their profile. Check it before you ask anything. Never ask "
        "for any of it again, in the same or other words; use it instead. It "
        "is private to you: never say these notes are on their profile.",
        "Questions already answered:",
        *(answered or ["None yet."]),
    ]
    if refused:
        lines += ["Do not ask these now, they did not want to answer:", *refused]
    if facts:
        lines += ["What they told you:", *facts]
    return "\n".join(lines)


def for_planner(memory: Memory) -> dict[str, Any]:
    """The sheet and facts as the question planner reads them."""
    status = {"open": "pending", "waiting": "pending", "parked": "pending"}
    return {
        "questions": [
            {
                "id": item["id"],
                "kind": item["kind"],
                "ask": item["ask"],
                "status": status.get(item["status"], item["status"]),
                **({"answer": item["answer"]} if item.get("answer") else {}),
            }
            for item in memory["questions"]
        ],
        "facts": [item["text"] for item in memory["facts"]],
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _decode(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def load(session_factory: Callable[[], Any], candidate_id: str) -> Memory | None:
    """The stored memory, or None when Eve has not read this candidate yet."""
    async with session_factory() as db:
        result = await db.execute(
            text("SELECT memory FROM candidate_eve_memory WHERE candidate_id = :cid"),
            {"cid": candidate_id},
        )
        value = result.scalar()
    value = _decode(value)
    return normalise(value) if isinstance(value, dict) and value else None


async def update(
    session_factory: Callable[[], Any],
    candidate_id: str,
    change: Callable[[Memory], None],
) -> Memory:
    """Apply ``change`` to the stored memory under a row lock.

    Changes are applied to what is stored now, never to an older copy, so a
    planner run that finishes during a chat turn cannot undo its answers.
    """
    async with session_factory() as db:
        async with db.begin():
            await db.execute(
                text(
                    "INSERT INTO candidate_eve_memory (candidate_id) VALUES (:cid) "
                    "ON CONFLICT (candidate_id) DO NOTHING"
                ),
                {"cid": candidate_id},
            )
            result = await db.execute(
                text(
                    "SELECT memory FROM candidate_eve_memory "
                    "WHERE candidate_id = :cid FOR UPDATE"
                ),
                {"cid": candidate_id},
            )
            memory = normalise(_decode(result.scalar()))
            change(memory)
            await db.execute(
                text(
                    "UPDATE candidate_eve_memory SET memory = CAST(:memory AS jsonb), "
                    "updated_at = now() WHERE candidate_id = :cid"
                ),
                {
                    "cid": candidate_id,
                    "memory": json.dumps(memory, ensure_ascii=False),
                },
            )
    return memory
