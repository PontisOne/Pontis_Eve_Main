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


def test_move_on_turn_drops_the_stock_opener_and_keeps_eves_words() -> None:
    context = _context(eve_v3.CONTINUE_TURN, {"target roles": "Python Developer"})
    reply = eve_v3.ensure_next_step(
        "Got it, open to anything then. Want me to check the Acme role with you?",
        context,
        "anything",
    )
    assert reply == "Open to anything then. Want me to check the Acme role with you?"


def test_a_reply_without_a_question_is_sent_as_written() -> None:
    """No canned question is bolted on: responding alone is how people talk."""
    reply = eve_v3.ensure_next_step(
        "Noted on your flexibility.", _context(), "anything works"
    )
    assert reply == "Noted on your flexibility."


def test_a_reply_with_a_question_stands() -> None:
    question = "Do you prefer building core products or internal tooling?"
    assert eve_v3.ensure_next_step(question, _context(), "ok") == question


@pytest.mark.parametrize(
    "filler",
    ["Got it.", "Noted, thanks!", "Thanks for sharing.", "Okay! Sounds good.", ""],
)
def test_a_bare_acknowledgement_becomes_the_next_question(filler: str) -> None:
    reply = eve_v3.ensure_next_step(filler, _context(), "I like backend work")
    assert reply == "What kind of role do you want next?"


def test_stock_openers_are_dropped_and_the_rest_kept() -> None:
    reply = eve_v3.ensure_next_step(
        "Got it, which city are you based in?", _context(), "I'm a backend dev"
    )
    assert reply == "Which city are you based in?"


def test_an_edit_confirmation_gets_no_canned_question() -> None:
    context = _context(facts={"target roles": "Backend Developer"})
    reply = eve_v3.ensure_next_step(
        "Got it, that will be added to your profile shortly.", context, "add it"
    )
    assert reply == "That will be added to your profile shortly."


def test_a_real_answer_is_kept_whole() -> None:
    answer = (
        "This role fits because it leans on your FastAPI and n8n automation work, "
        "and the team builds the same kind of AI agents you shipped at Viral Bug."
    )
    reply = eve_v3.ensure_next_step(answer, _context(eve_v3.CONTINUE_TURN), "yes")
    assert reply == answer


def test_advice_gets_no_canned_offer() -> None:
    advice = "Lead with the payments platform you scaled, then the team you led."
    reply = eve_v3.ensure_next_step(
        advice, _context(), "how do I pitch myself?", style=eve_v3.HELP_STYLE
    )
    assert reply == advice


@pytest.mark.parametrize(
    "message",
    [
        "but my profile is not strong.",
        "but my profile is not excellent",
        "my resume is weak",
        "I'm not good enough for these roles",
        "no one will hire me",
        "I'm really stuck",
        "not getting any interviews",
    ],
)
def test_doubts_and_worries_are_a_feeling_turn(message: str) -> None:
    assert eve_v3.turn_type(message) == eve_v3.FEELING_TURN


@pytest.mark.parametrize(
    "message",
    ["my profile is in Pune", "I'm a backend developer", "both", "any time"],
)
def test_ordinary_answers_are_not_a_feeling_turn(message: str) -> None:
    assert eve_v3.turn_type(message) != eve_v3.FEELING_TURN


def test_missing_details_note_names_topics_not_canned_questions() -> None:
    note = eve_v3.missing_details_note(_context(), "hi")
    assert "target roles, where they are based, work mode, availability" in note
    assert "in your own words" in note
    assert "What kind of role do you want next?" not in note


def test_missing_details_note_when_nothing_is_missing() -> None:
    note = eve_v3.missing_details_note(_context(facts=ALL_FACTS), "hi")
    assert "None" in note and "just help" in note


ALL_FACTS = {topic: "x" for topic, _ in eve_v3._NEXT_STEP_QUESTIONS}


def test_next_step_skips_known_facts_and_falls_back_to_jobs() -> None:
    assert eve_v3.next_step_question(_context(facts=ALL_FACTS), "yes") == (
        eve_v3._NEXT_STEP_JOBS
    )


def test_closing_offer_never_repeats_the_one_just_made() -> None:
    history = [{"role": "assistant", "content": eve_v3._NEXT_STEP_JOBS}]
    context = _context(facts=ALL_FACTS, history=history)
    assert eve_v3.next_step_question(context, "no") == eve_v3._CLOSING_OFFERS[1]


def test_every_search_detail_is_asked_in_order() -> None:
    known = eve_v3.KnownFacts({}, ["Germany"])
    context = eve_v3.ChatContext("base", [], "", known)
    topics = [topic for topic, _ in eve_v3.missing_questions(context)]
    assert topics == [topic for topic, _ in eve_v3._NEXT_STEP_QUESTIONS]
    questions = dict(eve_v3.missing_questions(context))
    assert questions["work authorization"] == (
        "Do you need visa sponsorship to work in Germany?"
    )


def test_each_question_counts_as_asked_once_answered() -> None:
    """A question asked and answered in chat, even with "not sure", is closed."""
    for topic, question in eve_v3._NEXT_STEP_QUESTIONS:
        history = [
            {"role": "assistant", "content": question.format(country="Germany")},
            {"role": "user", "content": "not sure yet"},
        ]
        known = eve_v3.KnownFacts({}, ["Germany"])
        context = eve_v3.ChatContext("base", history, "", known)
        assert topic not in dict(eve_v3.missing_questions(context)), topic


def test_work_authorization_is_skipped_without_roles_abroad() -> None:
    topics = dict(eve_v3.missing_questions(_context()))
    assert "work authorization" not in topics


def test_details_the_candidate_already_said_are_not_asked() -> None:
    voice = (
        "Eve: Tell me about yourself.\n"
        "Caller: I'm on a 30 day notice period and want hybrid work, 18 LPA."
    )
    context = eve_v3.ChatContext("base", [], voice, eve_v3.KnownFacts({}))
    topics = dict(eve_v3.missing_questions(context))
    assert "availability" not in topics
    assert "work mode" not in topics
    assert "pay expectation" not in topics
    assert "target roles" in topics


def test_known_facts_find_target_countries_abroad() -> None:
    writer = {
        "filters": {
            "base_location": {"city": "Pune", "country": "India"},
            "target_countries": ["India", "Germany"],
        }
    }
    assert eve_v3.KnownFacts.build(writer, {}).foreign_countries == ["Germany"]
    no_home = {"filters": {"target_countries": ["Germany"]}}
    assert eve_v3.KnownFacts.build(no_home, {}).foreign_countries == []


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
async def test_chat_turn_adds_turn_note_and_keeps_eves_reply(monkeypatch) -> None:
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
        return "Good to know, you're targeting Python developer roles."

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
    assert "# Search details still unknown" in seen["prompt"]
    assert seen["prompt"].endswith(eve_v3.STYLE_NOTES[eve_v3.CHAT_STYLE])
    assert response.reply == "You're targeting Python developer roles."


@pytest.mark.asyncio
async def test_chat_turn_edit_confirmation_is_sent_as_written(monkeypatch) -> None:
    from app.profile import command_service, eve_runner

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
        return command_service.CommandOutcome(
            status="applied",
            changes=[{"label": "Notice period", "section": "profile-preferences"}],
        )

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext(
            "base", [], "", eve_v3.KnownFacts({"target roles": "Backend Developer"})
        )

    async def fake_generate(*_args, **_kwargs):
        return "Done, I've updated your notice period to 30 days."

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [
            type("M", (), {"role": "user", "content": "my notice period is 30 days"})
        ]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    response = await eve_v3.chat_turn(Request())
    assert response.reply == "Done, I've updated your notice period to 30 days."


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
    # Not "Got it, thanks": the next detail still missing (work mode and pay
    # were answered on the call).
    assert reply == "What kind of role do you want next?"
