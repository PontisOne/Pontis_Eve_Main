"""Eve's private memory: one open question at a time, real answers only, and
nothing asked again once it was answered on the call or in the chat."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from app.chat import eve_v3
from app.profile import (
    command_service,
    eve_memory,
    eve_prompts,
    eve_runner,
    private_matters,
    story_review,
)
from app.profile.eve_memory import Reading

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
JOIN = "search:availability"
AVOID = "search:wants and deal-breakers"


def _item(question_id: str, ask: str, **extra: Any) -> dict[str, Any]:
    kind = question_id.split(":")[0]
    return {
        "id": question_id,
        "kind": kind,
        "topic": question_id.partition(":")[2] if kind == "search" else "",
        "observation": "Not known yet.",
        "ask": ask,
        "status": "pending",
        "priority": 1,
        **extra,
    }


def _memory(*items: dict[str, Any]) -> eve_memory.Memory:
    memory = eve_memory.empty()
    eve_memory.merge_plan(memory, {"items": list(items)})
    return memory


def _join_and_avoid() -> eve_memory.Memory:
    return _memory(
        _item(JOIN, "How soon could you join?", order=0),
        _item(AVOID, "What would make a role an instant no?", order=1),
    )


def _read(memory: eve_memory.Memory, was_asked: bool = True, at=NOW, **reading: Any):
    eve_memory.apply_reading(
        memory, Reading.model_validate(reading), was_asked=was_asked, now=at
    )


def _next(memory: eve_memory.Memory, at: datetime = NOW) -> str | None:
    questions = eve_memory.still_open(memory, at)
    return questions[0]["id"] if questions else None


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def test_a_request_keeps_the_question_open_however_often() -> None:
    memory = _join_and_avoid()
    for _ in range(4):
        eve_memory.mark_asked(memory, JOIN)
        _read(memory, open_question="request")
        assert _next(memory) == JOIN
    assert eve_memory.find(memory, JOIN)["ignored"] == 0


def test_an_answer_closes_it_and_the_next_question_follows() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="answered", answer="15 days")
    assert eve_memory.find(memory, JOIN)["answer"] == "15 days"
    assert _next(memory) == AVOID


def test_ignored_twice_waits_for_a_later_visit_then_is_dropped() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="ignored")
    assert _next(memory) == JOIN  # once more
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="ignored")
    assert _next(memory) == AVOID  # left for this visit
    eve_memory.mark_asked(memory, AVOID)
    _read(memory, open_question="answered", answer="Night shifts")
    assert _next(memory) is None
    later = NOW + timedelta(days=1)
    assert _next(memory, later) == JOIN  # one last try
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="ignored", at=later)
    assert eve_memory.find(memory, JOIN)["status"] == "dropped"
    assert _next(memory, later + timedelta(days=9)) is None


def test_only_a_reply_to_the_question_can_ignore_it() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    for _ in range(3):
        _read(memory, was_asked=False, open_question="ignored")
    assert _next(memory) == JOIN


def test_a_refusal_closes_the_question_for_good() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="declined")
    eve_memory.merge_plan(memory, {"items": [_item(JOIN, "When can you join?")]})
    assert _next(memory, NOW + timedelta(days=30)) == AVOID


def test_a_vague_answer_is_followed_up_once() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    vague: dict[str, Any] = {
        "open_question": "partial",
        "answer": "soon",
        "follow_up": "Which week?",
    }
    _read(memory, **vague)
    question = eve_memory.still_open(memory, NOW)[0]
    assert (question["id"], question["follow_up"]) == (JOIN, "Which week?")
    _read(memory, **{**vague, "answer": "not decided"})
    assert eve_memory.find(memory, JOIN)["status"] == "answered"
    assert eve_memory.find(memory, JOIN)["answer"] == "not decided"


def test_one_message_can_answer_other_questions_and_change_an_answer() -> None:
    memory = _join_and_avoid()
    _read(memory, also_answered=[{"id": AVOID, "answer": "Sales roles"}])
    assert eve_memory.find(memory, AVOID)["status"] == "answered"
    _read(memory, also_answered=[{"id": AVOID, "answer": "Night shifts"}])
    assert eve_memory.find(memory, AVOID)["answer"] == "Night shifts"


def test_a_later_planner_run_never_reopens_an_answer() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    _read(memory, open_question="answered", answer="15 days")
    eve_memory.merge_plan(memory, {"items": [_item(JOIN, "When could you start?")]})
    assert eve_memory.find(memory, JOIN)["status"] == "answered"


def test_the_planner_cannot_add_the_same_question_in_other_numbers() -> None:
    ask = "What drew you from tax into marketing?"
    memory = _memory(_item("own-1", ask, kind="own"))
    question = memory["questions"][0]
    eve_memory.mark_asked(memory, question["id"])
    _read(memory, open_question="answered", answer="Liked campaigns")
    again = _item("own-3", "What drew you from tax to marketing work?", kind="own")
    eve_memory.merge_plan(memory, {"items": [again]})
    assert len(memory["questions"]) == 1


# ---------------------------------------------------------------------------
# Gaps
# ---------------------------------------------------------------------------


def _gaps(first: str, end: str) -> list[dict[str, Any]]:
    today = datetime(2026, 12, 24).date()
    return story_review.timeline_facts(
        [
            {"title": "Dev", "company": first, "start": "2018-01", "end": end},
            {"title": "Dev", "company": "Wipro", "start": "2023-01", "end": "present"},
        ],
        today=today,
    )


def _sync(memory: eve_memory.Memory, facts: list[dict[str, Any]], **known: str) -> None:
    eve_memory.sync(memory, facts=facts, known=known, foreign=False, gaps=[])


@pytest.mark.parametrize(
    ("employer", "end"), [("Infosys", "2021-04"), ("Infosys Ltd", "2021-03")]
)
def test_an_explained_gap_stays_closed_when_dates_or_names_change(
    employer: str, end: str
) -> None:
    memory = eve_memory.empty()
    _sync(memory, _gaps("Infosys", "2021-03"))
    gap_id = _next(memory)
    assert gap_id and gap_id.startswith("gap_between_roles")
    eve_memory.mark_asked(memory, gap_id)
    _read(memory, open_question="answered", answer="Studied for GATE")
    _sync(memory, _gaps(employer, end))
    assert _next(memory) is None
    assert "Studied for GATE" in eve_memory.note(memory)


def test_a_gap_that_is_no_longer_there_is_not_asked() -> None:
    memory = eve_memory.empty()
    _sync(memory, _gaps("Infosys", "2021-03"))
    _sync(memory, _gaps("Infosys", "2022-12"))
    assert _next(memory) is None


def test_a_detail_saved_on_the_profile_is_ticked() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    _sync(memory, [], availability="15 days")
    assert _next(memory) == AVOID


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def test_private_reasons_are_kept_only_as_personal() -> None:
    memory = eve_memory.empty()
    fact = {"text": "Had surgery", "topic": "2021 gap", "personal": True}
    eve_memory.add_facts(memory, [fact], source="chat", now=NOW)
    assert "surgery" not in json.dumps(memory)
    assert "2021 gap" in eve_memory.note(memory)


def test_planner_facts_are_stored_once_per_reading() -> None:
    memory = eve_memory.empty()
    read = {"resume": "a", "voice": "b"}
    first = {"items": [], "facts": [{"text": "Wants to move to Pune."}]}
    second = {"items": [], "facts": [{"text": "Would like to relocate to Pune."}]}
    eve_memory.absorb_plan(memory, first, read, NOW)
    eve_memory.absorb_plan(memory, second, read, NOW)
    assert [fact["text"] for fact in memory["facts"]] == ["Wants to move to Pune."]
    eve_memory.absorb_plan(memory, second, {**read, "voice": "c"}, NOW)
    assert len(memory["facts"]) == 2


def test_a_planner_rerun_after_a_chat_message_ticks_nothing() -> None:
    memory = _join_and_avoid()
    read = {"resume": "a", "voice": "b"}
    memory["read"] = dict(read)
    plan = {"items": [_item(JOIN, "When?", status="answered", answer="?")]}
    eve_memory.absorb_plan(memory, plan, read, NOW)
    assert eve_memory.find(memory, JOIN)["status"] == "open"
    # The reader failed on a message, so the planner may close it instead.
    memory["unread"] = True
    eve_memory.absorb_plan(memory, plan, read, NOW)
    assert eve_memory.find(memory, JOIN)["status"] == "answered"


def test_planner_answers_need_real_words() -> None:
    def item(topic: str, quote: str) -> story_review.StoryItem:
        return story_review.StoryItem(
            id=f"search:{topic}",
            kind="search",
            topic=topic,
            observation="x",
            ask="x?",
            status="answered",
            priority=1,
            answer="something",
            quote=quote,
        )

    items = [
        item("availability", "thirty days notice"),
        item("relocation", ""),
        item("work mode", "do you like remote"),
        item("pay expectation", "seven [inaudible] teen lakhs"),
    ]
    voice = (
        "Eve: do you like remote?\nCaller: Thirty days notice. "
        "I want seven [inaudible] teen lakhs."
    )
    story_review.ground_answers(items, {"VOICE_TRANSCRIPT": voice})
    assert [entry.status for entry in items] == [
        "answered",
        "pending",
        "pending",
        "unclear",
    ]


def test_eve_never_says_noted_on_your_profile_when_nothing_was_saved() -> None:
    nothing = command_service.CommandOutcome()
    saved = command_service.CommandOutcome(changes=[{"section": "x"}])
    draft = "I'm so sorry. I've noted that in your profile. Why move now?"
    clean = "I'm so sorry. Why move now?"

    def check(message: str, outcome: Any, *, private: bool = False) -> str:
        return eve_v3.without_untrue_claims(draft, message, outcome, private=private)

    assert check("he was ill", nothing) == clean
    assert check("make it Pune", saved) == draft
    assert check("did you add it?", nothing) == draft
    assert check("he was ill", saved, private=True) == clean


def test_after_something_private_eve_does_not_ask_about_the_past() -> None:
    gap = _item("own-1", "What drew you to sales?", kind="own")
    memory = _memory(gap, _item(JOIN, "How soon could you join?"))
    context = eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts(), memory=memory)

    def asks(reading: Reading | None) -> str:
        question = eve_v3.sheet_question(context, reading)
        return question.ask if question else ""

    assert asks(None) == "What drew you to sales?"
    assert asks(Reading(personal=True)) == "How soon could you join?"


@pytest.mark.parametrize(
    ("said", "verdict"),
    [
        (
            {"answers": "fully", "answer": "15 days", "wants_something": True},
            "answered",
        ),
        ({"answers": "fully", "answer": "No", "refuses": True}, "answered"),
        ({"answers": "no", "refuses": True}, "declined"),
        ({"answers": "no", "leaving_or_lost": True, "wants_something": True}, "none"),
        ({"answers": "vaguely", "answer": "soon"}, "partial"),
        ({"answers": "no", "wants_something": True}, "request"),
        ({"answers": "no"}, "ignored"),
    ],
)
def test_the_verdict_comes_from_simple_questions(
    said: dict[str, Any], verdict: str
) -> None:
    reading = eve_memory.checked(Reading(**said), "message", kind="search")
    assert reading.open_question == verdict
    assert eve_memory.checked(Reading(**said), "message").open_question == "none"


def test_an_odd_field_does_not_cost_the_whole_reading() -> None:
    reading = Reading.model_validate(
        {
            "answers": "refuses",
            "answer": None,
            "also_answered": [{"id": JOIN, "answer": None}, {"id": None}],
            "facts": None,
        }
    )
    reading = eve_memory.checked(reading, "skip that", kind="search")
    assert reading.open_question == "declined"


def test_a_no_with_a_private_reason_keeps_the_no() -> None:
    for answer, kept in (
        ("No, wants to stay in Pune", "No, wants to stay in Pune"),
        ("No, looks after his mother", "No"),
    ):
        reading = Reading(open_question="answered", answer=answer, personal=True)
        eve_memory.checked(reading, "no, my mother is here", kind="search")
        assert reading.answer == kept
        assert eve_memory.shared_private(reading)
    gap = Reading(open_question="answered", answer="Was at home", personal=True)
    assert eve_memory.checked(gap, "x", kind="own").answer == "Personal reason"


@pytest.mark.parametrize(
    "promise",
    [
        "I'll make sure that's reflected.",
        "I'll make sure they come through in your profile.",
        "I'll make sure that context is kept in mind for your story.",
    ],
)
def test_eve_never_promises_to_save_something_later(promise: str) -> None:
    nothing = command_service.CommandOutcome()
    reply = f"Got it. {promise} Would you move?"
    clean = eve_v3.without_untrue_claims(reply, "ok", nothing, private=False)
    assert clean == "Got it. Would you move?"


@pytest.mark.asyncio
async def test_words_that_answer_something_else_reopen_the_question() -> None:
    from types import SimpleNamespace

    gap = "gap_between_roles:a>b"
    sent: list[Any] = []
    plan = {
        "items": [
            _item(JOIN, "When?", status="answered", answer="30 days", quote="30 days"),
            _item(gap, "Gap?", status="answered", answer="30 days", quote="30 days"),
        ]
    }

    async def create(**kwargs):
        sent.extend(json.loads(kwargs["messages"][1]["content"]))
        # The first look doubts both; the second, one by one, only the gap.
        content = json.dumps(
            {
                "checks": [
                    {"id": JOIN, "answers": len(sent) != 2},
                    {"id": gap, "answers": False},
                ]
            }
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop"
                )
            ]
        )

    client: Any = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    transcript = "Eve: When could you join?\nCaller: 30 days notice."
    await story_review.drop_wrong_answers(client, "m", plan, transcript)
    assert [item["status"] for item in plan["items"]] == ["answered", "pending"]
    assert sent[0]["said_before"] == "Eve: When could you join?"
    assert "quote" not in json.dumps(plan)


def test_a_detail_hidden_for_no_reason_is_kept() -> None:
    def kept(quote: str) -> str:
        return story_review.kept_answer(
            "Personal reason", kind="search", personal=True, quote=quote
        )

    assert kept("Not shifting, my house is here") == "Not shifting, my house is here"
    assert kept("my mother is here") == "Personal reason"
    assert kept("because of my surgery") == "Personal reason"


@pytest.mark.parametrize("proof_works", [True, False])
@pytest.mark.asyncio
async def test_an_answer_to_another_question_needs_proof(proof_works: bool) -> None:
    memory = _join_and_avoid()
    eve_memory._close(eve_memory.find(memory, JOIN), "answered", "15 days")
    said = "no certifications"
    outputs = [
        json.dumps(
            {
                "answers": "no",
                "also_answered": [{"id": JOIN, "quote": said, "answer": said}],
            }
        ),
        json.dumps({"checks": [{"id": JOIN, "answers": False}]})
        if proof_works
        else "sorry",
    ]

    async def complete(_messages: list[dict[str, str]]) -> str:
        return outputs.pop(0)

    reading = await eve_memory.read_message(memory, said, [], complete)
    assert reading is not None and reading.also_answered == []


@pytest.mark.asyncio
async def test_a_detail_told_out_of_turn_closes_its_own_question() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    said = "never night shifts"
    seen: list[str] = []
    outputs = [
        {"answers": "no", "facts": [{"quote": said, "text": "No night shifts."}]},
        {"answers": [{"id": AVOID, "quote": said, "answer": "Night shifts"}]},
        {"checks": [{"id": AVOID, "answers": True}]},
    ]

    async def complete(messages: list[dict[str, str]]) -> str:
        seen.append(messages[0]["content"])
        return json.dumps(outputs[len(seen) - 1])

    reading = await eve_memory.read_message(memory, said, [], complete)
    eve_memory.apply_reading(memory, reading, was_asked=False, now=NOW)
    assert eve_memory.find(memory, AVOID)["answer"] == "Night shifts"
    assert eve_memory.waiting(memory)["id"] == JOIN
    assert len(seen) == 3


def test_a_private_detail_the_model_missed_is_not_stored() -> None:
    memory = eve_memory.empty()
    fact = {"text": "Stayed home to care for their mother.", "topic": "gap"}
    eve_memory.add_facts(memory, [fact], source="chat", now=NOW)
    assert "mother" not in json.dumps(memory)


def test_an_unclear_call_detail_is_checked_not_asked_afresh() -> None:
    memory = eve_memory.empty()
    item = _item(AVOID, "What pay are you aiming for?", status="unclear")
    eve_memory.merge_plan(memory, {"items": [{**item, "answer": "7 or 17 lakhs"}]})
    question = memory["questions"][0]
    assert question["confirm"] and 'I heard "7 or 17 lakhs"' in question["ask"]


GAP_ASK = "What were you up to between A and B?"


@pytest.mark.parametrize(
    ("quote", "personal", "status"),
    [
        ("", True, "pending"),  # they never said anything about it
        ("something else entirely", False, "pending"),  # not their words
        ("my mother was [inaudible] ill", True, "answered"),  # never dug into
        ("I did some [inaudible] work", False, "unclear"),
    ],
)
def test_only_their_own_words_are_said_back_and_never_a_private_matter(
    quote: str, personal: bool, status: str
) -> None:
    item = story_review.StoryItem.model_validate(
        {
            **_item("gap_between_roles:1:2", GAP_ASK, status="unclear"),
            "answer": "Personal reason" if personal else "Some work",
            "quote": quote,
            "personal": personal,
        }
    )
    voice = "Caller: my mother was [inaudible] ill. I did some [inaudible] work."
    story_review.ground_answers([item], {"VOICE_TRANSCRIPT": voice})
    assert item.status == status


def test_a_private_label_never_ends_up_in_a_question() -> None:
    memory = eve_memory.empty()
    gap = _item("gap_between_roles:1:2", GAP_ASK, status="unclear")
    eve_memory.merge_plan(memory, {"items": [{**gap, "answer": "Personal reason"}]})
    question = memory["questions"][0]
    assert question["ask"] == GAP_ASK and not question.get("confirm")
    # One saved like that before is put right by the next planner run.
    question.update(confirm=True, heard="Personal reason", ask='I heard "Personal..."')
    eve_memory.merge_plan(memory, {"items": [{**gap, "status": "pending"}]})
    assert question["ask"] == GAP_ASK and not question.get("confirm")


def test_code_corrects_what_the_model_must_not_get_wrong() -> None:
    asks = Reading(open_question="ignored", wants_something=True)
    assert eve_memory.checked(asks, "my city is wrong").open_question == "request"
    private = Reading(
        open_question="partial",
        answer="Cared for ill mother",
        personal=True,
        follow_up="What did you do for work?",
    )
    eve_memory.checked(private, "my mother was ill")
    assert (private.open_question, private.answer, private.follow_up) == (
        "answered",
        "Personal reason",
        "",
    )


@pytest.mark.asyncio
async def test_answers_the_planner_missed_need_the_candidates_own_words() -> None:
    from types import SimpleNamespace

    plan = {"items": [_item(JOIN, "When?"), _item(AVOID, "Avoid?")]}
    found = {
        "answers": [
            {"id": JOIN, "quote": "last day is the 15th", "answer": "After the 15th"},
            {"id": AVOID, "quote": "no night shifts", "answer": "Night shifts"},
        ]
    }

    async def create(**_kwargs):
        message = SimpleNamespace(content=json.dumps(found))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")]
        )

    client: Any = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    transcript = "Eve: no night shifts?\nCaller: My last day is the 15th."
    await story_review.tick_missed_answers(client, "m", plan, transcript)
    assert [item["status"] for item in plan["items"]] == ["answered", "pending"]


@pytest.mark.asyncio
async def test_the_reader_sees_the_open_question_and_retries_bad_output() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    seen: list[Any] = []
    outputs = ["sorry", '{"open_question": "request"}']

    async def complete(messages: list[dict[str, str]]) -> str:
        seen.append(messages)
        return outputs.pop(0)

    reading = await eve_memory.read_message(memory, "delete Java", [], complete)
    assert reading is not None and reading.open_question == "request"
    assert seen[0][0]["content"] == eve_prompts.MESSAGE_READER_PROMPT
    payload = json.loads(seen[0][1]["content"])
    assert payload["OPEN_QUESTION"]["ask"] == "How soon could you join?"
    assert [item["id"] for item in payload["QUESTIONS"]] == [AVOID]


# ---------------------------------------------------------------------------
# The planner
# ---------------------------------------------------------------------------


def test_the_plan_keeps_the_answer_and_an_unclear_call_detail() -> None:
    items = [
        story_review.StoryItem.model_validate(value)
        for value in (
            _item(JOIN, "When?", status="answered", answer="Notice ends on the 15th"),
            _item(
                "search:pay expectation",
                "On the call I heard 7 lakhs, is that right?",
                status="unclear",
            ),
        )
    ]
    memory = eve_memory.empty()
    eve_memory.merge_plan(memory, {"items": story_review.merge_review([], items)})
    assert eve_memory.find(memory, JOIN)["answer"] == "Notice ends on the 15th"
    pay = eve_memory.find(memory, "search:pay expectation")
    assert pay["confirm"] and pay["status"] == "open"
    context = eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts(), memory=memory)
    question = eve_v3.sheet_question(context)
    assert question is not None and question.mode == "confirm"
    assert "Do not ask it as if they never said it" in eve_v3.next_question_note(
        question
    )


def test_the_planner_is_given_the_sheet() -> None:
    message = story_review.format_review_message(
        {"EVE_MEMORY": eve_memory.for_planner(_join_and_avoid())}
    )
    assert JOIN in message.split("EVE_MEMORY:")[1]


# ---------------------------------------------------------------------------
# Whole conversations, with a scripted model
# ---------------------------------------------------------------------------


class Chat:
    """A candidate's chat with storage in memory and a scripted model."""

    def __init__(self, monkeypatch, memory: eve_memory.Memory) -> None:
        self.stored: list[dict[str, Any]] = []
        self.memory = memory
        self.outcome = command_service.CommandOutcome(status="none")
        self.reading: dict[str, Any] | None = {}
        self.draft: Any = None  # callable(planned ask) -> Eve's draft
        self.judged: list[str] = []
        self.prompt = ""
        self.verdicts: list[dict[str, Any]] = []
        self.known: dict[str, str] = {}
        self.last_activity: datetime | None = None
        chat = self

        class Service:
            SessionLocal = None

            @staticmethod
            async def _load_chat_window(*_args):
                return copy.deepcopy(chat.stored)

            @staticmethod
            async def _save_chat_window(_cid, _sid, messages):
                chat.stored = copy.deepcopy(messages)

            class ChatResponse:
                def __init__(self, **kwargs):
                    self.__dict__.update(kwargs)

        async def ensure(_cid, *, wait_seconds):
            return copy.deepcopy(chat.memory), True

        async def update(_factory, _cid, change):
            change(chat.memory)
            return chat.memory

        async def context(_cid, memory=None):
            def sync(stored):
                eve_memory.sync(
                    stored, facts=[], known=chat.known, foreign=False, gaps=[]
                )

            sync(memory)
            history = [
                {"role": item["role"], "content": item["content"]}
                for item in chat.stored
            ]
            return eve_v3.ChatContext(
                "base" + eve_memory.note(memory),
                history,
                "",
                eve_v3.KnownFacts(dict(chat.known)),
                prepared=eve_v3.sheet_questions(memory),
                plan_active=True,
                memory=memory,
                memory_sync=sync,
            )

        async def commands(*_args, **_kwargs):
            return chat.outcome

        async def complete_json(messages, **_kwargs):
            if messages[0]["content"] == eve_v3.QUESTION_CHECK_PROMPT:
                chat.judged.append(json.loads(messages[1]["content"])["question"])
                return json.dumps(chat.verdicts.pop(0))
            if chat.reading is None:
                raise ValueError("model down")
            return json.dumps(chat.reading)

        async def complete(messages, **_kwargs):
            chat.prompt = messages[0]["content"]
            return chat.draft(messages)

        async def queue(*_args, **_kwargs):
            return 1

        monkeypatch.setattr(eve_v3, "_service", lambda: Service)
        monkeypatch.setattr(eve_v3, "_run_profile_commands", commands)
        monkeypatch.setattr(eve_v3, "_complete_json", complete_json)
        monkeypatch.setattr(eve_v3, "_complete", complete)
        monkeypatch.setattr(eve_v3, "build_context", context)
        monkeypatch.setattr(eve_runner, "ensure_memory", ensure)
        monkeypatch.setattr(eve_runner, "request_profile_ai", queue)
        monkeypatch.setattr(eve_memory, "update", update)

    async def say(self, message: str, draft: str, **reading: Any) -> str:
        self.reading = reading
        self.draft = lambda _messages: draft

        class Request:
            candidate_id = "c"
            session_id = "s"
            request_id = None
            messages = [type("M", (), {"role": "user", "content": message})]

        return (await eve_v3.chat_turn(Request())).reply


def _asked_join(monkeypatch) -> Chat:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    chat = Chat(monkeypatch, memory)
    chat.stored = [
        {
            "role": "assistant",
            "content": "How soon could you join?",
            eve_v3.STORY_ITEM_FIELD: JOIN,
        }
    ]
    return chat


@pytest.mark.asyncio
async def test_delete_java_is_done_then_eve_returns_to_her_question(
    monkeypatch,
) -> None:
    chat = _asked_join(monkeypatch)
    chat.outcome = command_service.CommandOutcome(
        status="applied", changes=[{"label": "Skills", "before": "Java"}]
    )
    reply = await chat.say(
        "delete Java from my profile",
        "Done, Java is off your profile. And how soon could you join?",
        open_question="request",
    )
    assert reply.endswith("how soon could you join?")
    assert "PROFILE EDIT ALREADY SAVED" in chat.prompt
    assert "they have not answered it" in chat.prompt
    assert eve_memory.waiting(chat.memory)["id"] == JOIN
    assert chat.stored[-1][eve_v3.STORY_ITEM_FIELD] == JOIN

    chat.outcome = command_service.CommandOutcome(status="none")
    chat.verdicts = [{"same_as": AVOID}]
    await chat.say(
        "15 days",
        "Nice, that's quick. Anything you'd never want in a job?",
        open_question="answered",
        answer="15 days",
        facts=[
            {"quote": "15 days", "text": "Can join in 15 days.", "topic": "joining"},
            {"quote": "", "text": "Took 2021 off to study.", "topic": "gap"},
        ],
    )
    assert eve_memory.find(chat.memory, JOIN)["answer"] == "15 days"
    # Reworded, and still recognised as the next question on the sheet.
    assert eve_memory.waiting(chat.memory)["id"] == AVOID
    # The second fact quotes nothing they said, so it is not remembered.
    assert [fact["text"] for fact in chat.memory["facts"]] == ["Can join in 15 days."]


@pytest.mark.asyncio
async def test_no_question_while_they_are_upset_then_eve_returns_to_it(
    monkeypatch,
) -> None:
    chat = _asked_join(monkeypatch)
    calm = "That's on me, sorry. I'll keep it to what helps you."
    reply = await chat.say(
        "this is useless, 40 applications and nothing",
        calm,
        answers="no",
        upset=True,
    )
    assert reply == calm  # the planned question is not added to it
    assert eve_v3.UPSET_NOTE in chat.prompt
    assert "# Your next question" not in chat.prompt
    open_question = eve_memory.waiting(chat.memory)
    assert open_question["id"] == JOIN and not open_question.get("ignored")

    reply = await chat.say(
        "ok", "No worries. So how soon could you join?", answers="no"
    )
    assert reply.endswith("how soon could you join?")
    assert eve_v3.UPSET_NOTE not in chat.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "reading"),
    [
        ("this is useless, im so tired", {"answers": "no", "upset": True}),
        ("ok thanks, bye", {"answers": "no", "leaving_or_lost": True}),
    ],
)
async def test_a_question_eve_adds_to_a_quiet_reply_never_goes_out(
    monkeypatch, message: str, reading: dict[str, Any]
) -> None:
    chat = _asked_join(monkeypatch)
    reply = await chat.say(
        message, "I hear you, that's hard. How soon could you join?", **reading
    )
    assert reply == "I hear you, that's hard."
    assert eve_v3.STORY_ITEM_FIELD not in chat.stored[-1]
    assert eve_memory.waiting(chat.memory)["id"] == JOIN

    # "I already told you" a message later still means that question.
    chat.verdicts = [{"same_as": AVOID}]
    reply = await chat.say(
        "i already told you that",
        "You did, sorry. Anything you'd never want in a job?",
        answers="no",
    )
    assert eve_memory.find(chat.memory, JOIN)["status"] == "parked"
    assert reply.endswith("Anything you'd never want in a job?")


@pytest.mark.asyncio
async def test_an_edit_waiting_for_a_yes_is_checked_even_when_upset(
    monkeypatch,
) -> None:
    chat = _asked_join(monkeypatch)
    chat.outcome = command_service.CommandOutcome(
        status="clarify", clarification="Which role should I change?"
    )
    await chat.say(
        "ugh, I told you, fix my title",
        "Sorry about that. Which role should I change?",
        wants_something=True,
        answers="no",
        upset=True,
    )
    assert eve_v3.UPSET_NOTE not in chat.prompt


@pytest.mark.asyncio
async def test_a_reworded_answered_question_never_goes_out(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    _read(chat.memory, open_question="answered", answer="15 days")
    eve_memory.mark_asked(chat.memory, AVOID)
    chat.verdicts = [{"already_known": True}, {"already_known": True}]
    reply = await chat.say(
        "show me something", "Sure. What's your notice like?", open_question="request"
    )
    assert "notice" not in reply
    assert reply == "Sure. What would make a role an instant no?"


@pytest.mark.asyncio
async def test_a_question_about_their_request_leaves_the_sheet_open(
    monkeypatch,
) -> None:
    chat = _asked_join(monkeypatch)
    chat.verdicts = [{"clarifies": True}]
    reply = await chat.say(
        "compare those two", "Which two do you mean?", open_question="request"
    )
    assert reply == "Which two do you mean?"
    assert eve_v3.STORY_ITEM_FIELD not in chat.stored[-1]
    assert eve_memory.waiting(chat.memory)["id"] == JOIN


@pytest.mark.asyncio
async def test_an_unread_message_never_repeats_the_question(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    chat.draft = lambda _messages: "Got that, thanks for telling me about it."
    chat.reading = None

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": "two weeks"})]

    reply = (await eve_v3.chat_turn(Request())).reply
    assert "?" not in reply
    assert eve_memory.waiting(chat.memory)["id"] == JOIN


@pytest.mark.asyncio
async def test_first_message_asks_from_the_sheet(monkeypatch) -> None:
    chat = Chat(monkeypatch, _join_and_avoid())
    context = await eve_v3.context_with_memory("c", wait_seconds=1)
    question, _ = await eve_v3.opening_question(
        context, candidate_id="c", session_id="s"
    )
    assert question == "How soon could you join?"
    assert eve_v3.opening_fields(context) == {eve_v3.STORY_ITEM_FIELD: JOIN}
    await eve_v3.save_opening_question(context, "c")
    assert eve_memory.waiting(chat.memory)["id"] == JOIN


@pytest.mark.asyncio
async def test_check_in_repeats_the_same_question_once_then_stays_quiet(
    monkeypatch,
) -> None:
    """The welcome asked one question; the check-in must not ask another."""
    chat = _asked_join(monkeypatch)
    context = await eve_v3.context_with_memory("c", wait_seconds=1)
    question = eve_v3.unprompted_question(context, chat.stored)
    assert question is not None
    assert (question.story_id, question.mode) == (JOIN, "reminder")
    await eve_v3.save_memory(context, "c", asked=JOIN)
    context = await eve_v3.context_with_memory("c", wait_seconds=1)
    assert eve_v3.unprompted_question(context, chat.stored) is None
    back = eve_v3.unprompted_question(context, chat.stored, returning=True)
    assert back is not None and back.story_id == JOIN


@pytest.mark.asyncio
async def test_without_memory_the_chat_still_works(monkeypatch) -> None:
    async def broken(*_args, **_kwargs):
        raise RuntimeError("table missing")

    monkeypatch.setattr(eve_runner, "ensure_memory", broken)
    assert await eve_v3.load_memory("c", wait_seconds=1) == (None, False)


# ---------------------------------------------------------------------------
# Reading the call before the first message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_call_is_read_once_before_eve_writes(monkeypatch) -> None:
    reads: list[str] = []
    finish = asyncio.Event()
    done = _join_and_avoid()

    async def value(*_args, **_kwargs):
        return {"parsed_resume_text": "x"}

    async def voice(*_args):
        return "Caller: I can join in 15 days"

    async def load(_cid):
        return None

    async def read(cid):
        reads.append(cid)
        await finish.wait()
        return done

    monkeypatch.setattr(eve_runner, "_load_memory", load)
    monkeypatch.setattr(eve_runner.eve_context, "load_voice_transcript", voice)
    monkeypatch.setattr(eve_runner, "_read_candidate", read)
    eve_runner.configure_dependencies(
        eve_runner.EveRunnerDependencies(
            session_factory=lambda: None,
            client=object(),
            model="m",
            get_candidate_row=value,
            increment_matching_profile_revision=value,
        )
    )
    asyncio.get_running_loop().call_later(0.02, finish.set)
    both = await asyncio.gather(
        eve_runner.ensure_memory("c", wait_seconds=30),
        eve_runner.ensure_memory("c", wait_seconds=30),
    )
    assert both == [(done, True), (done, True)]
    assert reads == ["c"]
    # Too slow: the caller goes on, the reading is not cancelled.
    finish.clear()
    assert await eve_runner.ensure_memory("c", wait_seconds=0.001) == (None, False)
    slow = eve_runner._readings["c"]
    finish.set()
    assert await slow == done
    await asyncio.sleep(0)  # its done callback runs
    assert reads == ["c", "c"] and not eve_runner._readings


# ---------------------------------------------------------------------------
# Found by running it live
# ---------------------------------------------------------------------------

PAY = "search:pay expectation"
VIEW = {
    "experience": [
        {
            "id": "r1",
            "title": "Senior Frontend Developer",
            "company": "Wipro",
            "start": "2023-01",
            "end": "present",
            "lines": [],
        }
    ],
    "education": [],
}


def _offer(text_value: str, message: str) -> command_service.CommandOutcome:
    planned = {
        "operations": [{"op": "add_line", "role_id": "r1", "text": text_value}],
        "clarification": None,
    }
    return command_service.experience_offer(planned, VIEW, message)


def test_a_family_illness_is_never_offered_for_the_profile() -> None:
    message = "I was taking care of my mother, she had cancer"
    assert _offer("Took care of mother who had cancer", message).status == "none"
    assert _offer("Worked as a full-time caregiver", message).status == "none"
    assert _offer("Led a team of 5", "I also led a team of 5").status == "offer"


@pytest.mark.asyncio
async def test_a_private_detail_only_the_model_sees_is_not_offered(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    chat.outcome = command_service.CommandOutcome(
        status="offer",
        offer={"role": {}, "label": "Wipro", "text": "Recovered from burnout"},
    )
    reply = await chat.say(
        "I was burnt out",
        "I'm sorry to hear that. How soon could you join?",
        answers="no",
        facts=[{"quote": "I was burnt out", "text": "Burnt out", "personal": True}],
    )
    assert "burnout" not in reply
    assert "Should I add" not in reply


@pytest.mark.parametrize(
    "message,checks",
    [("delete Java", False), ("remove the old stuff", True), ("add Java", True)],
)
def test_naming_what_to_delete_needs_no_second_yes(message, checks) -> None:
    operations = [{"op": "remove_item", "field": "skills", "value": "Java"}]
    assert command_service._plainly_removes(message, operations) is not checks


def test_an_unclear_pay_saved_from_the_call_is_still_checked() -> None:
    memory = _memory(
        _item(PAY, "What pay?", status="unclear", answer="seven teen lakhs")
    )

    def sync(value: str) -> str:
        eve_memory.sync(
            memory, facts=[], known={"pay expectation": value}, foreign=False, gaps=[]
        )
        return eve_memory.find(memory, PAY)["status"]

    # The profile was written from the same unclear words.
    assert sync("700000-1300000 INR per year (seven teen lakhs)") == "open"
    # A planner run after a chat message does not forget that it was unclear.
    eve_memory.merge_plan(memory, {"items": [_item(PAY, "What pay?")]}, answers=False)
    assert "seven teen lakhs" in eve_memory.find(memory, PAY)["ask"]
    assert sync("700000-1300000 INR per year (seven teen lakhs)") == "open"
    assert sync("1700000 INR per year") == "answered"


@pytest.mark.asyncio
async def test_an_answer_is_kept_when_the_reply_fails(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)

    async def down(*_args, **_kwargs):
        raise HTTPException(status_code=503, detail="Eve couldn't reply just now.")

    with monkeypatch.context() as broken:
        broken.setattr(eve_v3, "_complete", down)
        with pytest.raises(HTTPException):
            await chat.say("in 15 days", "", open_question="answered", answer="15 days")
    assert eve_memory.find(chat.memory, JOIN)["answer"] == "15 days"
    assert len(chat.stored) == 1  # they can send it again

    chat.verdicts = [{"same_as": AVOID}]
    await chat.say("in 15 days", "Nice. What would be an instant no?")
    assert eve_memory.waiting(chat.memory)["id"] == AVOID


@pytest.mark.asyncio
async def test_a_failed_reply_keeps_nothing_when_they_said_nothing(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    before = copy.deepcopy(chat.memory)

    async def down(*_args, **_kwargs):
        raise HTTPException(status_code=503, detail="Eve couldn't reply just now.")

    monkeypatch.setattr(eve_v3, "_complete", down)
    with pytest.raises(HTTPException):
        await chat.say("ok", "", open_question="ignored")
    assert chat.memory == before


def test_i_already_told_you_has_the_chat_read_again() -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, JOIN)
    eve_memory.apply_reading(
        memory,
        Reading(open_question="ignored"),
        was_asked=True,
        now=NOW,
        message="I already told you that",
    )
    assert memory["unread"] is True
    assert eve_memory.find(memory, JOIN)["status"] == "parked"
    plan = {"items": [_item(JOIN, "When?", status="answered", answer="15 days")]}
    eve_memory.absorb_plan(memory, plan, memory["read"], NOW)
    assert eve_memory.find(memory, JOIN)["answer"] == "15 days"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,verdict",
    [
        ("nothing really", "answered"),
        ("no, nothing special", "answered"),
        ("Nope", "answered"),
        ("nothing below 20 lakhs", "partial"),
    ],
)
async def test_nothing_really_answers_what_would_be_a_no(message, verdict) -> None:
    memory = _join_and_avoid()
    eve_memory.mark_asked(memory, AVOID)

    async def vague(_messages):
        return json.dumps({"answers": "vaguely", "answer": message, "follow_up": "Eh?"})

    reading = await eve_memory.read_message(memory, message, [], vague)
    assert reading.open_question == verdict


def test_a_question_to_eve_is_not_a_detail_about_them() -> None:
    message = "where do I see my applied jobs?"
    reading = Reading.model_validate(
        {
            "facts": [
                {
                    "quote": message,
                    "text": "The candidate wants to know where to view applied jobs.",
                }
            ]
        }
    )
    assert eve_memory.checked(reading, message).facts == []


@pytest.mark.parametrize(
    "ask",
    [
        "Can you confirm the exact end date for your Wipro role?",
        "Can you confirm your exact annual salary expectation?",
        "What specific target title or track do you want?",
        "Would you be fine with hybrid?",
    ],
)
def test_no_extra_question_about_what_has_its_own(ask: str) -> None:
    items = [
        story_review.StoryItem(
            id=question_id,
            kind="check",
            observation="Doubt.",
            ask=wording,
            status="pending",
            priority=2,
        )
        for question_id, wording in (("c1", ask), ("c2", "Did you lead the team?"))
    ]
    plan = story_review.merge_review([], items)
    assert [item["id"] for item in plan if item["kind"] == "check"] == ["c2"]


@pytest.mark.parametrize(
    "ask",
    [
        "On the call I heard 'seven teen lakhs', is that 17 lakhs or 7 lakhs?",
        "What were you doing between graduating in 2017 and starting at Infosys?",
        "Should Java be removed from your skills entirely?",
        "When you first said 'something good', what were you hoping for?",
        "Are you targeting Senior Frontend Developer or Frontend Architect?",
        "Can you confirm the exact month your Infosys role ended?",
    ],
)
def test_the_planner_adds_no_empty_questions(ask: str) -> None:
    item = _item("own-1", ask, kind="own")
    plan = story_review.merge_review([], [story_review.StoryItem(**item)])
    assert not [entry for entry in plan if entry["kind"] == "own"]


def test_eve_says_back_what_she_heard_not_a_guess_at_it() -> None:
    item = story_review.StoryItem(
        **_item(PAY, "Is it 7 or 13?", status="unclear", answer="7 or 13 lakhs"),
        quote="looking at seven [inaudible] teen lakhs",
    )
    voice = "Caller: I am looking at seven [inaudible] teen lakhs, like that."
    story_review.ground_answers([item], {"VOICE_TRANSCRIPT": voice})
    memory = _memory(*story_review.merge_review([], [item])[:1])
    ask = eve_memory.find(memory, PAY)["ask"]
    assert '"looking at seven ... teen lakhs"' in ask
    assert "13" not in ask


@pytest.mark.parametrize(
    "message,known", [("senior react roles", False), ("permanent only", True)]
)
def test_a_role_does_not_say_full_time(message: str, known: bool) -> None:
    answer = {"id": "search:employment type", "quote": message, "answer": "full-time"}
    reading = eve_memory.checked(Reading(also_answered=[answer]), message)
    assert bool(reading.also_answered) is known


@pytest.mark.asyncio
async def test_after_a_saved_edit_eve_returns_to_her_question(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    chat.outcome = command_service.CommandOutcome(
        status="applied", changes=[{"label": "Skills", "before": "Java"}]
    )
    chat.verdicts = [{"clarifies": True}, {"clarifies": True}]
    reply = await chat.say(
        "delete Java",
        "Done, Java is off. What else should I trim?",
        open_question="request",
    )
    assert reply == "Done, Java is off. How soon could you join?"


@pytest.mark.parametrize(
    "said,status",
    [
        ("anything above eighteen lakhs", "answered"),
        ("around twenty five lakhs", "answered"),
        ("at seven teen lakhs", "unclear"),
        ("seven or seventeen lakhs", "unclear"),
        ("seven [inaudible] teen lakhs", "unclear"),
    ],
)
def test_a_clear_amount_is_not_checked_again(said: str, status: str) -> None:
    item = story_review.StoryItem(
        **_item(PAY, "What pay?", status="unclear", answer=said), quote=said
    )
    story_review.ground_answers([item], {"VOICE_TRANSCRIPT": f"Caller: {said}."})
    assert item.status == status


@pytest.mark.asyncio
async def test_no_certifications_is_not_met_with_what_to_change(monkeypatch) -> None:
    memory = _memory(_item("search:certifications", "Any certifications?", order=0))
    eve_memory.merge_plan(memory, {"items": [_item(JOIN, "When?", order=1)]})
    eve_memory.mark_asked(memory, "search:certifications")
    chat = Chat(monkeypatch, memory)
    chat.outcome = command_service.CommandOutcome(
        status="clarify", clarification="Which certification should I add?"
    )
    reply = await chat.say(
        "no certifications",
        "No problem at all.",
        open_question="answered",
        answer="None",
    )
    assert reply == "No problem at all. When?"
    assert eve_memory.waiting(chat.memory)["id"] == JOIN


@pytest.mark.asyncio
async def test_a_hanging_or_limited_call_is_tried_once_more(monkeypatch) -> None:
    monkeypatch.setattr(eve_v3, "CHAT_CALL_SECONDS", 0.05)
    monkeypatch.setattr(eve_v3, "RATE_LIMIT_PAUSE_SECONDS", 0)
    calls: list[int] = []

    async def hangs_first() -> str:
        calls.append(1)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return "hi"

    async def limited() -> str:
        calls.append(1)
        raise eve_v3.SarvamRateLimitError("limit")

    assert await eve_v3._live_call(hangs_first) == "hi"
    calls.clear()
    with pytest.raises(eve_v3.SarvamRateLimitError):
        await eve_v3._live_call(limited)
    assert len(calls) == 2


def _model(*replies: Any) -> Any:
    """A client whose replies are given in order; an exception is raised."""
    left = list(replies)

    class Completions:
        @staticmethod
        async def create(**_kwargs):
            reply = left.pop(0)
            if isinstance(reply, Exception):
                raise reply
            message = type("M", (), {"content": json.dumps(reply)})
            return type("R", (), {"choices": [type("C", (), {"message": message})]})

    return type("Client", (), {"chat": type("Ch", (), {"completions": Completions})})


GAP = "gap_between_roles:infosys>wipro"
CALL = "Caller: After Infosys I ran my own web design business for two years."


@pytest.mark.asyncio
async def test_the_look_for_missed_answers_survives_odd_output() -> None:
    plan = {"items": [_item(GAP, "What were you up to then?", topic="")]}
    said = "ran my own web design business"
    odd = {
        "answers": [
            {"id": None, "quote": "x"},
            "nothing",
            {"id": GAP, "quote": said, "answer": None, "personal": None},
        ]
    }
    client = _model(ValueError("provider down"), odd)
    assert await story_review.tick_missed_answers(client, "m", plan, CALL) is True
    assert plan["items"][0]["status"] == "answered"
    assert plan["items"][0]["answer"] == said


@pytest.mark.asyncio
async def test_a_call_that_could_not_be_checked_is_looked_at_again(monkeypatch) -> None:
    plan = {"items": [_item(GAP, "What were you up to then?", topic="")]}
    down = _model(ValueError("down"), ValueError("down"))
    monkeypatch.setattr(
        eve_runner, "_deps", lambda: type("D", (), {"client": down, "model": "m"})
    )
    await eve_runner._tick_missed_answers(plan, CALL, [])
    memory, read = eve_memory.empty(), {"resume": "r", "voice": "v"}
    eve_memory.absorb_plan(memory, plan, read, NOW)
    assert memory["unread"] is True

    # The next run, with nothing new on file, may still tick it.
    again = {"items": [_item(GAP, "?", topic="", status="answered", answer="Own shop")]}
    eve_memory.absorb_plan(memory, again, read, NOW)
    assert eve_memory.find(memory, GAP)["answer"] == "Own shop"
    assert "unread" not in memory


@pytest.mark.asyncio
async def test_a_done_request_never_counts_as_ignoring_her(monkeypatch) -> None:
    chat = _asked_join(monkeypatch)
    eve_memory.find(chat.memory, JOIN)["ignored"] = eve_memory.MAX_IGNORED - 1
    chat.outcome = command_service.CommandOutcome(
        status="applied", changes=[{"label": "Skills", "before": "Java"}]
    )
    reply = await chat.say(
        "delete Java",
        "Done, it's gone. How soon could you join?",
        open_question="ignored",
    )
    assert reply.endswith("How soon could you join?")
    assert eve_memory.waiting(chat.memory)["id"] == JOIN


@pytest.mark.parametrize("told", ["Personal reason", "No, my mother is here"])
def test_a_no_stays_a_no_when_only_the_reason_was_private(told: str) -> None:
    message = "No, my mother is here so I must stay in Pune"
    asked = Reading(answers="fully", answer=told, personal=True)
    assert eve_memory.checked(asked, message, kind="search").answer == "No"
    # Anything else private keeps nothing but that.
    reason = Reading(answers="fully", answer=told, personal=True)
    kept = eve_memory.checked(reason, "my mother was unwell", kind="own")
    assert kept.answer == "Personal reason"


def test_no_private_reason_reaches_the_saved_profile() -> None:
    text_value = (
        "They are based in Pune and are not willing to relocate because their "
        "mother is in Pune. They want clear growth."
    )
    writer = {
        "semantic_documents": [{"type": "target", "ref": None, "text": text_value}],
        "change_summary": [
            "Updated location to Pune based on new message stating mother is there.",
            "Her mother had cancer.",
            "Removed Java.",
        ],
        "to_confirm": [{"kind": "other", "ask": "How is the mother?", "why": "x"}],
        "display": {
            "summary": "Frontend developer. Took a break to care for family member.",
            "highlights": ["Cut page load by 40%", "Family caregiver for two years"],
            "experience": [
                {
                    "scope": "Built dashboards.",
                    "bullets": [{"text": "Cared for mother", "number_status": "none"}],
                }
            ],
        },
        "filters": {"search_context": "Stays in Pune for his mother"},
    }
    private_matters.scrub_profile(
        writer, "Frontend developer, Wipro", ["Caller: my mother had cancer"]
    )
    saved = json.dumps(writer).lower()
    for word in ("mother", "cancer", "family", "caregiver"):
        assert word not in saved
    document = writer["semantic_documents"][0]["text"]
    assert "not willing to relocate. They want" in document
    assert writer["change_summary"] == [
        "Updated location to Pune based on new message.",
        "Removed Java.",
    ]
    assert writer["display"]["highlights"] == ["Cut page load by 40%"]
    assert writer["display"]["summary"].startswith("Frontend developer.")
    assert writer["filters"]["search_context"] == "Stays in Pune."


def test_work_with_patients_and_families_is_not_private() -> None:
    lines = ["Supported mother and baby on a ward of 20.", "Ran the cancer clinic."]
    writer: dict[str, Any] = {"display": {"highlights": list(lines)}}
    private_matters.scrub_profile(
        writer, "Midwife: care of mother and baby", ["Caller: I ran the cancer clinic"]
    )
    assert writer["display"]["highlights"] == lines


@pytest.mark.parametrize(
    "quote,source,status",
    [
        ("Senior React developer", "VOICE_TRANSCRIPT", "pending"),
        ("Full-time, Wipro", "RESUME", "pending"),
        ("only a permanent job", "VOICE_TRANSCRIPT", "answered"),
    ],
)
def test_full_time_is_ticked_only_when_they_said_so(quote, source, status) -> None:
    item = story_review.StoryItem(
        **_item("search:employment type", "?", status="answered", answer="Full-time"),
        quote=quote,
    )
    inputs = {
        "VOICE_TRANSCRIPT": {"VOICE_TRANSCRIPT": f"Caller: {quote}."},
        "RESUME": {"RESUME": {"resume_text": quote}},
    }[source]
    story_review.ground_answers([item], inputs)
    assert item.status == status


@pytest.mark.asyncio
async def test_a_follow_up_stays_on_the_question() -> None:
    memory = _memory(_item(GAP, "What were you up to then?", topic=""))
    eve_memory.mark_asked(memory, GAP)

    async def strays(_messages):
        return json.dumps(
            {
                "answers": "vaguely",
                "answer": "something good",
                "follow_up": "A lead role, or more hands-on coding?",
            }
        )

    reading = await eve_memory.read_message(memory, "something good", [], strays)
    assert reading.follow_up == "What were you up to then?"


def test_the_question_is_never_said_twice() -> None:
    ask = 'On the call I heard "7 teen" but the line was not clear. What was it?'
    lead = ask.removesuffix(" What was it?")
    assert eve_v3.ending_on(f"Fair enough. {lead}", ask) == f"Fair enough. {ask}"
    assert eve_v3.ending_on("", ask) == ask
