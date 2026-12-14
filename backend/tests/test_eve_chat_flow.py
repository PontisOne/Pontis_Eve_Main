"""Eve keeps the chat moving: no stalled acknowledgements, real rephrasing."""

from __future__ import annotations

from typing import Any

import pytest

from app.chat import eve_v3


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("i didn't get you", eve_v3.CONFUSED_TURN),
        ("what do you mean?", eve_v3.CONFUSED_TURN),
        ("done", eve_v3.CONTINUE_TURN),
        ("yes", eve_v3.CONTINUE_TURN),
        ("yes whats next now", eve_v3.CONTINUE_TURN),
        ("anything is fine", eve_v3.CONTINUE_TURN),
        ("ok sure", eve_v3.CONTINUE_TURN),
        ("mainly python developer roles", ""),
        ("lets complete building the profile", ""),
        ("Yes, show me the jobs", ""),
        ("love you", ""),
    ],
)
def test_turn_type(message: str, expected: str) -> None:
    assert eve_v3.turn_type(message) == expected


def _context(turn: str = "", facts: dict[str, str] | None = None, history=None):
    return eve_v3.ChatContext(
        "base", history or [], "", eve_v3.KnownFacts(facts or {}), turn=turn
    )


def test_move_on_turn_never_ends_on_a_bare_acknowledgement() -> None:
    context = _context(eve_v3.CONTINUE_TURN, {"target roles": "Python Developer"})
    reply = eve_v3.ensure_next_step("Got it, anything works for you.", context, "yes")
    assert reply.endswith("?")
    assert "Got it" not in reply
    assert "role do you want" not in reply  # target roles are already known


def test_bare_acknowledgement_on_ordinary_turn_gets_a_question() -> None:
    reply = eve_v3.ensure_next_step(
        "Noted on your flexibility.", _context(), "anything works"
    )
    assert reply.startswith("Noted on your flexibility.")
    assert reply.endswith("?")


def test_replies_that_should_stand_are_unchanged() -> None:
    context = _context()
    question = "Do you prefer building core products or internal tooling?"
    assert eve_v3.ensure_next_step(question, context, "ok") == question
    confirmation = "Got it, that will be added to your profile shortly."
    assert eve_v3.ensure_next_step(confirmation, context, "add it") == confirmation
    answer = (
        "This role fits because it leans on your FastAPI and n8n automation work, "
        "and the team builds the same kind of AI agents you shipped at Viral Bug."
    )
    move_on = _context(eve_v3.CONTINUE_TURN)
    assert eve_v3.ensure_next_step(answer, move_on, "yes") == answer


def test_next_step_skips_known_facts_and_falls_back_to_jobs() -> None:
    facts = {
        "target roles": "x",
        "where they are based": "x",
        "work mode": "x",
        "availability": "x",
        "pay expectation": "x",
    }
    assert eve_v3.next_step_question(_context(facts=facts), "yes") == (
        eve_v3._NEXT_STEP_JOBS
    )


@pytest.mark.asyncio
async def test_confused_turn_skips_the_repeat_check(monkeypatch) -> None:
    rephrased = (
        "Sorry. Which kind of work would you hate doing, like constant meetings?"
    )
    calls: list[Any] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return rephrased

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    history = [
        {
            "role": "assistant",
            "content": "What's one thing you definitely don't want in your next role?",
        }
    ]
    reply = await eve_v3._generate_checked(
        _context(eve_v3.CONFUSED_TURN, history=history),
        [{"role": "user", "content": "i didn't get you"}],
        latest_message="i didn't get you",
        candidate_id="c",
        session_id="s",
    )
    assert reply == rephrased
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_chat_turn_adds_turn_note_and_moves_on(monkeypatch) -> None:
    from app.profile import command_service, eve_runner

    seen: dict[str, Any] = {}

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return []

        @staticmethod
        async def _save_chat_window(*_args):
            return None

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def fake_commands(*_args, **_kwargs):
        return command_service.CommandOutcome(status="none")

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}))

    async def fake_generate(context, _conversation, **kwargs):
        seen["prompt"] = context.system_prompt
        seen["style"] = kwargs["style"]
        return "Good to know you're targeting Python developer roles."

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": "yes whats next now"})]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    response = await eve_v3.chat_turn(Request())
    assert seen["style"] == eve_v3.CHAT_STYLE
    assert eve_v3.TURN_NOTES[eve_v3.CONTINUE_TURN] in seen["prompt"]
    assert seen["prompt"].endswith(eve_v3.STYLE_NOTES[eve_v3.CHAT_STYLE])
    assert response.reply.endswith("?")
    assert "Good to know" not in response.reply


VOICE = (
    "Eve: Are you open to remote, hybrid or on-site roles?\n"
    "Caller: Remote only, please.\n"
    "Eve: What salary are you expecting?\n"
    "Caller: Around 12 LPA."
)


def test_topic_answered_on_the_call_is_a_repeat_before_the_profile_saves() -> None:
    asked = eve_v3.previous_questions([], VOICE)
    repeats = eve_v3.find_repeats(
        "Nice. Would you prefer a hybrid setup or fully remote?",
        known=eve_v3.KnownFacts({}),
        asked_before=asked,
        latest_message="I built an n8n workflow last month",
    )
    assert repeats and repeats[0][1].startswith("work mode")


def test_topic_the_candidate_raises_again_is_not_a_repeat() -> None:
    asked = eve_v3.previous_questions([], VOICE)
    assert not eve_v3.find_repeats(
        "Should I switch you to hybrid roles then?",
        known=eve_v3.KnownFacts({}),
        asked_before=asked,
        latest_message="actually I'm fine with hybrid now",
    )


def test_answered_evidence_includes_the_voice_call() -> None:
    evidence = eve_v3.answered_evidence(
        [
            {"role": "assistant", "content": "Which city are you based in?"},
            {"role": "user", "content": "Pune"},
            {"role": "user", "content": "next"},
        ],
        VOICE,
    )
    lines = evidence.splitlines()
    assert lines[0] == (
        "Asked on call: Are you open to remote, hybrid or on-site roles? "
        "Answered: Remote only, please."
    )
    assert (
        "Asked on call: What salary are you expecting? Answered: Around 12 LPA."
        in lines
    )
    assert lines[-1] == "Asked: Which city are you based in? Answered: Pune"


@pytest.mark.asyncio
async def test_repeat_that_leaves_nothing_is_never_sent_back(monkeypatch) -> None:
    repeated = "What salary are you expecting?"

    async def fake_complete(messages, **_kwargs):
        return repeated

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    context = eve_v3.ChatContext("base", [], VOICE, eve_v3.KnownFacts({}))
    reply = await eve_v3._generate_checked(
        context,
        [{"role": "user", "content": "ok"}],
        latest_message="ok",
        candidate_id="c",
        session_id="s",
    )
    assert reply == eve_v3.NO_REPEAT_FALLBACK
