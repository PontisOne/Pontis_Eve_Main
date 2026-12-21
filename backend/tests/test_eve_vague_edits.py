"""Vague or confusing edit requests get one specific question, never a false promise."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import command_planner, edit_requests
from app.profile.command_service import CommandOutcome
from tests.test_profile_commands import _db, _execute

# ---------------------------------------------------------------------------
# Spotting a request with no value
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "question"),
    [
        (
            "i want you to add something to hobbies",
            "Sure, which hobbies should I add to your profile?",
        ),
        (
            "can you add something to my skills?",
            "Sure, which skills should I add to your profile?",
        ),
        (
            "please add some stuff in my certifications",
            "Sure, which certifications should I add to your profile?",
        ),
        ("remove something from my skills", "Which skill should I remove?"),
        (
            "update my experience",
            "Which role should I change, and what should it say?",
        ),
        ("add more to my summary", "What should your summary say?"),
        (
            "add a hobby to my profile",
            "Sure, which hobbies should I add to your profile?",
        ),
        (
            "update my profile",
            "What would you like me to change on your profile, and what should it say?",
        ),
    ],
)
def test_edit_request_without_a_value_gets_a_specific_question(
    message: str, question: str
) -> None:
    assert edit_requests.vague_edit_request(message) == question


@pytest.mark.parametrize(
    "message",
    [
        "add cricket to my hobbies",
        "change my location to Pune",
        "change my name to Vaibhav K",
        "add python",
        "how do I update my profile?",
        "i want to change jobs",
        "list my skills",
        "I'll update my profile later",
        "i am open for relocation",
        "",
    ],
)
def test_concrete_requests_questions_and_chat_are_left_alone(message: str) -> None:
    assert edit_requests.vague_edit_request(message) is None


@pytest.mark.parametrize(
    ("operation", "placeholder"),
    [
        ({"op": "add_item", "field": "hobbies", "value": "Something"}, True),
        ({"op": "add_item", "field": "hobbies", "value": "some stuff"}, True),
        ({"op": "set_field", "field": "summary", "value": ""}, True),
        ({"op": "add_line", "role_id": "exp-0", "text": "something"}, True),
        ({"op": "replace_text", "find": "X", "replace": "it"}, True),
        ({"op": "add_item", "field": "hobbies", "value": "Cricket"}, False),
        ({"op": "set_field", "field": "willing_to_relocate", "value": True}, False),
        ({"op": "replace_text", "find": "X", "replace": ""}, False),
        ({"op": "remove_role", "role_id": "exp-0"}, False),
    ],
)
def test_placeholder_operations_are_recognised(
    operation: dict[str, Any], placeholder: bool
) -> None:
    assert edit_requests.placeholder_operation(operation) is placeholder


# ---------------------------------------------------------------------------
# Nothing vague is ever saved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vague_request_the_planner_missed_asks_instead_of_dropping() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db,
        {"intent": "none", "operations": []},
        message="i want you to add something to hobbies",
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == "Sure, which hobbies should I add to your profile?"
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_placeholder_value_is_never_saved() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "add_item", "field": "hobbies", "value": "Something"}
            ],
        },
        message="add something to my hobbies",
    )
    assert outcome.status == "clarify"
    assert "which hobbies" in outcome.clarification
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_placeholder_is_dropped_and_reported_when_the_rest_applies() -> None:
    db = _db()
    outcome, _ = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "add_item", "field": "skills", "value": "Docker"},
                {"op": "add_item", "field": "hobbies", "value": "stuff"},
            ],
        },
        message="add Docker to skills and some stuff to hobbies",
    )
    assert outcome.status == "partial"
    assert [change["after"] for change in outcome.changes] == ["Docker"]
    assert any("which hobbies" in problem for problem in outcome.problems)
    assert "stuff" not in str(db.row).casefold()


@pytest.mark.asyncio
async def test_relocation_answer_planned_as_an_edit_is_saved() -> None:
    outcome, _ = await _execute(
        _db(),
        {
            "intent": "edit",
            "operations": [
                {"op": "set_field", "field": "willing_to_relocate", "value": True}
            ],
        },
        message="but i haven't answered regarding relocation. i am open for relocation",
    )
    assert outcome.status == "applied"
    assert outcome.changes[0]["after"] is True


START_QUESTION = [
    {"role": "assistant", "content": "How soon are you looking to start a new role?"}
]


@pytest.mark.parametrize(
    ("value", "vague"),
    [
        ("within some days", True),
        ("soon", True),
        ("after some time", True),
        ("15 days", False),
        ("immediately", False),
        ("1 month", False),
        ("two weeks", False),
        ("next month", False),
    ],
)
def test_start_time_must_say_how_soon(value: str, vague: bool) -> None:
    assert edit_requests.vague_availability(value) is vague


@pytest.mark.asyncio
async def test_vague_start_time_from_the_planner_is_not_saved() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_field",
                    "field": "availability",
                    "value": "within some days",
                }
            ],
        },
        message="i can start within some days",
        recent=START_QUESTION,
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == edit_requests.AVAILABILITY_QUESTION
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_vague_start_answer_the_planner_missed_still_gets_the_question() -> None:
    outcome, _ = await _execute(
        _db(),
        {"intent": "none", "operations": []},
        message="i can start within some days",
        recent=START_QUESTION,
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == edit_requests.AVAILABILITY_QUESTION


@pytest.mark.asyncio
async def test_concrete_start_time_is_saved() -> None:
    outcome, _ = await _execute(
        _db(),
        {
            "intent": "edit",
            "operations": [
                {"op": "set_field", "field": "availability", "value": "15 days"}
            ],
        },
        message="15 days",
        recent=START_QUESTION,
    )
    assert outcome.status == "applied"
    assert outcome.changes[0]["after"] == "15 days"


@pytest.mark.asyncio
async def test_days_mentioned_without_a_start_question_are_plain_chat() -> None:
    outcome, _ = await _execute(
        _db(),
        {"intent": "none", "operations": []},
        message="it took some days to finish that project",
        recent=[{"role": "assistant", "content": "What did you build there?"}],
    )
    assert outcome.status == "none"


def test_planner_is_told_to_save_answers_and_ask_for_missing_values() -> None:
    prompt = command_planner.PLANNER_PROMPT
    assert "Answers to Eve's own profile questions are edits" in prompt
    assert "Never save a placeholder as a value" in prompt
    assert "availability must say how soon" in prompt


# ---------------------------------------------------------------------------
# Eve never promises an edit that is not happening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "promises"),
    [
        ("I'll add your hobbies to your profile shortly.", True),
        (
            "Is there anything else you'd like me to note while we're updating it?",
            True,
        ),
        ("Your salary will be updated.", True),
        ("I'll update it once you tell me.", True),
        ("Which hobbies should I add?", False),
        ("Let me know what to add.", False),
        ("I can add Python if you like?", False),
        ("Added Cricket to your hobbies.", False),
        ("I will look for roles in Pune.", False),
    ],
)
def test_false_promises_are_recognised(reply: str, promises: bool) -> None:
    assert eve_v3.promises_unsaved_edit(reply) is promises


def _context() -> eve_v3.ChatContext:
    return eve_v3.ChatContext("sys", [], "", eve_v3.KnownFacts({}))


PROMISE = (
    "I'll add your hobbies to your profile shortly. Is there anything else "
    "you'd like me to note while we're updating it?"
)


@pytest.mark.asyncio
async def test_promise_is_rewritten_to_ask_for_the_missing_detail(
    monkeypatch,
) -> None:
    calls: list[list[dict[str, str]]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return "Love that. Which hobbies should go on there?"

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    reply = await eve_v3.without_false_promises(
        PROMISE,
        _context(),
        [],
        CommandOutcome(
            status="clarify",
            clarification="Sure, which hobbies should I add to your profile?",
        ),
        candidate_id="c",
        session_id="s",
    )
    assert reply == "Love that. Which hobbies should go on there?"
    correction = calls[0][-1]["content"]
    assert "which hobbies should I add" in correction
    assert "in your own words" in correction


@pytest.mark.asyncio
async def test_promise_with_nothing_left_falls_back_to_the_question(
    monkeypatch,
) -> None:
    async def failing(*_args, **_kwargs):
        raise eve_v3.HTTPException(status_code=503, detail="down")

    monkeypatch.setattr(eve_v3, "_complete", failing)
    reply = await eve_v3.without_false_promises(
        PROMISE,
        _context(),
        [],
        CommandOutcome(
            status="clarify",
            clarification="Sure, which hobbies should I add to your profile?",
        ),
        candidate_id="c",
        session_id="s",
    )
    assert reply == "Sure, which hobbies should I add to your profile?"


@pytest.mark.asyncio
async def test_promise_without_an_edit_is_rewritten(monkeypatch) -> None:
    calls: list[list[dict[str, str]]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return "What would you like me to add to your hobbies?"

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    reply = await eve_v3.without_false_promises(
        PROMISE,
        _context(),
        [{"role": "user", "content": "add to hobbies"}],
        CommandOutcome(status="none"),
        candidate_id="c",
        session_id="s",
    )
    assert reply == "What would you like me to add to your hobbies?"
    assert calls[0][-1]["content"] == eve_v3.FALSE_PROMISE_CORRECTION


@pytest.mark.asyncio
async def test_rewrite_that_still_promises_has_the_promise_removed(
    monkeypatch,
) -> None:
    async def stubborn(*_args, **_kwargs):
        return "Thanks for sharing. I'll update your hobbies soon."

    monkeypatch.setattr(eve_v3, "_complete", stubborn)
    reply = await eve_v3.without_false_promises(
        PROMISE,
        _context(),
        [],
        CommandOutcome(status="none"),
        candidate_id="c",
        session_id="s",
    )
    assert reply == "Thanks for sharing."
    # A reply left empty still ends with a next step.
    assert eve_v3.ensure_next_step("", _context(), "ok").endswith("?")


@pytest.mark.asyncio
async def test_saved_edit_reply_is_not_checked(monkeypatch) -> None:
    async def no_rewrite(*_args, **_kwargs):
        raise AssertionError("an applied edit must not trigger the promise check")

    monkeypatch.setattr(eve_v3, "_complete", no_rewrite)
    outcome = CommandOutcome(
        status="applied", changes=[{"label": "Hobbies", "after": "Cricket"}]
    )
    reply = "Added Cricket to your hobbies. I'll update your matches next."
    assert (
        await eve_v3.without_false_promises(
            reply, _context(), [], outcome, candidate_id="c", session_id="s"
        )
        == reply
    )


def test_no_edit_note_forbids_promises() -> None:
    note = eve_v3.profile_command_note(CommandOutcome(status="none"))
    assert "never promise" in note
