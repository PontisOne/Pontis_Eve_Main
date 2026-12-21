"""Eve double-checks a possible slip before it reaches the profile."""

from __future__ import annotations

from typing import Any

import pytest

from app.chat import edit_check, eve_v3
from app.profile import command_service, eve_runner
from app.profile.command_service import CommandOutcome

PENDING = [
    {
        "op": {"type": "set_field", "id": "op-1", "field": "availability"},
        "change": {"label": "Availability", "section": "profile-preferences"},
    }
]
QUESTION = "Just to check, you can start in 300 days, not 30?"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("yes", True),
        ("Yes, that's right", True),
        ("yeah correct", True),
        ("ok", True),
        ("no", False),
        ("nope, that's wrong", False),
        # A new detail is a fresh request for the planner, not a yes or no.
        ("No, I meant 30 days", None),
        ("yes but make it 45 days", None),
        ("30", None),
    ],
)
def test_only_a_plain_yes_or_no_decides_the_held_edit(
    message: str, expected: bool | None
) -> None:
    assert edit_check.choice(message) is expected


def test_held_edit_is_found_on_eves_last_message() -> None:
    messages = [
        {"role": "user", "content": "I can start in 300 days"},
        {
            "role": "assistant",
            "content": QUESTION,
            **edit_check.fields(QUESTION, PENDING),
        },
        {"role": "user", "content": "yes"},
    ]
    assert edit_check.pending_check(messages)["pending"] == PENDING
    assert edit_check.pending_check(messages[:1]) is None
    later = [*messages, {"role": "assistant", "content": "Done."}]
    assert edit_check.pending_check(later) is None


def test_a_check_reply_always_ends_on_the_question() -> None:
    assert eve_v3.with_check_question("Oh, 300 days?", QUESTION) == "Oh, 300 days?"
    assert eve_v3.with_check_question("Hmm, long notice.", QUESTION) == (
        "Hmm, long notice. " + QUESTION
    )


def test_eve_is_told_to_double_check_like_a_person() -> None:
    note = eve_v3.profile_command_note(
        CommandOutcome(status="check", clarification=QUESTION)
    )
    assert QUESTION in note and "nothing was saved yet" in note
    assert "Just to check" in note


def test_prompt_tells_eve_to_check_instead_of_guessing() -> None:
    from app.profile import eve_prompts

    assert "# Checking you understood" in eve_prompts.CHAT_PROMPT
    assert "A good copilot does not guess" in eve_prompts.CHAT_PROMPT
    assert "You do not need to verify every claim" not in eve_prompts.CHAT_PROMPT
    assert "done straight away and highlighted" in eve_prompts.CHAT_PROMPT


def _wire(monkeypatch, session: list[dict[str, Any]], message: str) -> dict[str, Any]:
    seen: dict[str, Any] = {"planner_calls": 0, "applied": []}

    class Service:
        SessionLocal = None

        @staticmethod
        async def _load_chat_window(*_args):
            return list(session)

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            seen["saved"] = messages

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def fake_commands(*_args, **_kwargs):
        seen["planner_calls"] += 1
        return seen.get("planned", CommandOutcome(status="none"))

    async def fake_apply(check, _candidate_id, **_kwargs):
        seen["applied"].append(check)
        return CommandOutcome(
            status="applied",
            changes=[{"label": "Availability", "section": "profile-preferences"}],
        )

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}))

    async def fake_generate(context, _conversation, **_kwargs):
        seen["prompt"] = context.system_prompt
        return seen.get("reply", "Done, it's on your profile now.")

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": message})]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "_apply_checked_edit", fake_apply)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    seen["request"] = Request()
    return seen


HELD = [
    {"role": "user", "content": "I can start in 300 days"},
    {
        "role": "assistant",
        "content": QUESTION,
        **edit_check.fields(QUESTION, PENDING),
    },
]


@pytest.mark.asyncio
async def test_a_possible_slip_is_asked_about_and_kept_on_eves_message(
    monkeypatch,
) -> None:
    seen = _wire(monkeypatch, [], "I can start in 300 days")
    seen["planned"] = CommandOutcome(
        status="check", clarification=QUESTION, pending=PENDING
    )
    seen["reply"] = "Oh, that's quite a long notice."
    response = await eve_v3.chat_turn(seen["request"])
    assert response.reply == "Oh, that's quite a long notice. " + QUESTION
    assert response.profile_edits is None
    assert "HELD UNTIL THEY CONFIRM" in seen["prompt"]
    stored = seen["saved"][-1]
    assert stored["kind"] == edit_check.CHECK_KIND
    assert stored["check"]["pending"] == PENDING


@pytest.mark.asyncio
async def test_yes_saves_the_held_edit_without_planning_again(monkeypatch) -> None:
    seen = _wire(monkeypatch, HELD, "yes")
    response = await eve_v3.chat_turn(seen["request"])
    assert seen["planner_calls"] == 0
    assert seen["applied"] and seen["applied"][0]["pending"] == PENDING
    assert response.profile_edits["status"] == "applied"
    assert "profile-preferences" in response.profile_edits["sections"]
    assert "ALREADY SAVED" in seen["prompt"]


@pytest.mark.asyncio
async def test_no_saves_nothing_and_eve_asks_what_they_meant(monkeypatch) -> None:
    seen = _wire(monkeypatch, HELD, "no")
    response = await eve_v3.chat_turn(seen["request"])
    assert seen["planner_calls"] == 0 and not seen["applied"]
    assert response.profile_edits is None
    assert "HELD EDIT NOT SAVED" in seen["prompt"]


@pytest.mark.asyncio
async def test_a_corrected_answer_goes_to_the_planner(monkeypatch) -> None:
    seen = _wire(monkeypatch, HELD, "No, I meant 30 days")
    await eve_v3.chat_turn(seen["request"])
    assert seen["planner_calls"] == 1 and not seen["applied"]


def test_held_edit_is_never_shown_as_a_profile_change() -> None:
    outcome = command_service.CommandOutcome(status="check", pending=PENDING)
    assert not outcome.applied
