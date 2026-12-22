"""Eve leads the chat: she asks her story questions and the missing details one
at a time, offers help once everything is known, and checks in after a quiet
half hour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException

from app.chat import eve_v3
from app.profile import eve_prompts
from app.profile.command_service import CommandOutcome

GAP = {
    "id": "gap_between_roles:24244:24252",
    "kind": "gap_between_roles",
    "observation": "No work listed from April 2020 to January 2021.",
    "ask": "What were you up to between Infosys and Wipro?",
    "priority": 1,
}
ALL_FACTS = {topic: "x" for topic, _ in eve_v3._NEXT_STEP_QUESTIONS}


def _context(*, facts=None, prepared=None, history=None, turn=""):
    return eve_v3.ChatContext(
        "base",
        history or [],
        "",
        eve_v3.KnownFacts(facts or {}),
        turn=turn,
        prepared=list(prepared or []),
    )


# ---------------------------------------------------------------------------
# Picking the next question
# ---------------------------------------------------------------------------


def test_story_question_comes_first() -> None:
    question = eve_v3.pick_next_question(_context(prepared=[GAP]), "ok", [])
    assert question == eve_v3.NextQuestion(
        "story", GAP["ask"], GAP["observation"], GAP["id"]
    )


def test_a_story_question_already_raised_is_not_asked_again() -> None:
    asked = [{"role": "assistant", "content": "...", "story_item_id": GAP["id"]}]
    question = eve_v3.pick_next_question(_context(prepared=[GAP]), "ok", asked)
    assert question is not None
    assert question.kind == "detail"
    assert question.about == "target roles"


def test_a_raised_story_question_leaves_the_prompt_notes() -> None:
    from app.profile import story_review

    other = {**GAP, "id": "short_role:1:2", "ask": "What made you move on?"}
    context = _context(prepared=[GAP, other])
    context.system_prompt = (
        "base " + story_review.format_prepared_notes([GAP, other]) + " end"
    )
    asked = [{"role": "assistant", "content": "...", "story_item_id": GAP["id"]}]
    eve_v3.drop_raised_story_questions(context, asked)
    assert context.prepared == [other]
    assert GAP["ask"] not in context.system_prompt
    assert other["ask"] in context.system_prompt
    eve_v3.drop_raised_story_questions(
        context, [*asked, {"role": "assistant", "story_item_id": other["id"]}]
    )
    assert context.prepared == []
    assert context.system_prompt == "base  end"


def test_job_help_is_offered_once_everything_is_known() -> None:
    context = _context(facts=ALL_FACTS)
    question = eve_v3.pick_next_question(context, "ok", [])
    assert question is not None and question.kind == "job_help"
    offered = [{"role": "assistant", "content": "...", "job_help_offer": True}]
    # After the offer the chat still moves on, with a concrete next step.
    after = eve_v3.pick_next_question(context, "ok", offered)
    assert after.kind == "next_step" and after.ask


@pytest.mark.parametrize("message", ["bye", "ok thanks, that's all", "Talk later!"])
def test_no_question_when_they_sign_off(message: str) -> None:
    assert eve_v3.pick_next_question(_context(prepared=[GAP]), message, []) is None


def test_no_new_question_when_they_did_not_understand() -> None:
    context = _context(prepared=[GAP], turn=eve_v3.CONFUSED_TURN)
    assert eve_v3.pick_next_question(context, "what?", []) is None


def test_an_ordinary_message_is_not_a_sign_off() -> None:
    assert not eve_v3.is_sign_off("I left Infosys to study")
    assert not eve_v3.is_sign_off("okay, what next?")


def test_note_names_the_question_and_puts_their_message_first() -> None:
    story = eve_v3.next_question_note(
        eve_v3.NextQuestion("story", GAP["ask"], GAP["observation"], GAP["id"])
    )
    assert story.startswith("\n\n# Your next question\n")
    assert GAP["observation"] in story and GAP["ask"] in story
    assert "First respond to what they just said" in story
    assert "accept any answer" in story
    detail = eve_v3.next_question_note(
        eve_v3.NextQuestion("detail", "Which city?", "where they are based")
    )
    assert "Their search still needs this: where they are based" in detail
    help_note = eve_v3.next_question_note(
        eve_v3.NextQuestion("job_help", eve_v3.JOB_HELP_QUESTION)
    )
    assert "would like your help with their job search" in help_note
    assert eve_v3.next_question_note(None) == ""


# ---------------------------------------------------------------------------
# Recognising the planned question in Eve's own words
# ---------------------------------------------------------------------------


def test_eves_own_wording_of_a_story_question_is_recognised() -> None:
    question = eve_v3.NextQuestion("story", GAP["ask"], "", GAP["id"])
    reply = "Nice. Out of curiosity, what kept you busy after Infosys?"
    assert eve_v3.asks_next_question(reply, question)
    assert eve_v3.next_question_fields(reply, question) == {
        eve_v3.STORY_ITEM_FIELD: GAP["id"]
    }


def test_a_different_question_is_not_the_story_question() -> None:
    question = eve_v3.NextQuestion("story", GAP["ask"], "", GAP["id"])
    reply = "Nice. Which city are you based in?"
    assert not eve_v3.asks_next_question(reply, question)
    assert eve_v3.next_question_fields(reply, question) == {}


def test_job_help_offer_is_marked_when_asked() -> None:
    question = eve_v3.NextQuestion("job_help", eve_v3.JOB_HELP_QUESTION)
    fields = eve_v3.next_question_fields("Want me to go through matches?", question)
    assert fields == {eve_v3.JOB_HELP_FIELD: True}
    assert eve_v3.next_question_fields("All set.", question) == {}


# ---------------------------------------------------------------------------
# Every reply moves the chat on
# ---------------------------------------------------------------------------


def _planned(context, kind="detail", ask="Which city are you based in right now?"):
    context.next_question = eve_v3.NextQuestion(kind, ask, "where they are based")
    return context


async def _with_next(reply, context, monkeypatch, complete):
    monkeypatch.setattr(eve_v3, "_complete", complete)
    return await eve_v3.with_next_question(
        reply,
        context,
        [{"role": "user", "content": "ok"}],
        CommandOutcome(status="none"),
        latest_message="ok",
        candidate_id="c",
        session_id="s",
    )


@pytest.mark.asyncio
async def test_reply_with_a_question_is_sent_as_written(monkeypatch) -> None:
    async def no_call(*_args, **_kwargs):
        raise AssertionError("no rewrite needed")

    reply = "Nice. Anything else you want in your next role?"
    assert await _with_next(reply, _planned(_context()), monkeypatch, no_call) == reply


@pytest.mark.asyncio
async def test_reply_without_a_question_is_rewritten_by_eve(monkeypatch) -> None:
    seen: list[Any] = []

    async def rewrite(messages, **_kwargs):
        seen.append(messages)
        return "Nice, backend it is. Which city are you in these days?"

    context = _planned(_context())
    reply = await _with_next("Nice, backend it is.", context, monkeypatch, rewrite)
    assert reply == "Nice, backend it is. Which city are you in these days?"
    assert "Which city are you based in right now?" in seen[0][-1]["content"]
    assert seen[0][-2] == {"role": "assistant", "content": "Nice, backend it is."}


@pytest.mark.asyncio
async def test_planned_question_is_added_when_the_rewrite_fails(monkeypatch) -> None:
    async def broken(*_args, **_kwargs):
        raise HTTPException(status_code=503)

    context = _planned(_context())
    reply = await _with_next("Nice, backend it is", context, monkeypatch, broken)
    assert reply == "Nice, backend it is. Which city are you based in right now?"


@pytest.mark.asyncio
async def test_a_rewrite_that_promises_an_edit_is_not_used(monkeypatch) -> None:
    async def promises(*_args, **_kwargs):
        return "I'll update your city soon. Which city are you in?"

    reply = await _with_next("Nice.", _planned(_context()), monkeypatch, promises)
    assert reply == "Nice. Which city are you based in right now?"


@pytest.mark.asyncio
async def test_nothing_planned_leaves_the_reply_alone(monkeypatch) -> None:
    async def no_call(*_args, **_kwargs):
        raise AssertionError("nothing to ask")

    assert await _with_next("Bye for now!", _context(), monkeypatch, no_call) == (
        "Bye for now!"
    )


@pytest.mark.asyncio
async def test_planned_question_is_never_blocked_as_a_revisit(monkeypatch) -> None:
    """The story question was picked because it is still open."""

    async def complete(*_args, **_kwargs):
        return "Got it. What were you doing between Infosys and Wipro?"

    async def revisit(*_args, **_kwargs):
        raise AssertionError("the planned question skips the revisit check")

    history = [
        {"role": "assistant", "content": "What do you do at Wipro?"},
        {"role": "user", "content": "Backend APIs."},
        {"role": "assistant", "content": "What did you do at Infosys?"},
        {"role": "user", "content": "Testing."},
    ]
    context = _context(history=history)
    context.next_question = eve_v3.NextQuestion("story", GAP["ask"], "", GAP["id"])
    monkeypatch.setattr(eve_v3, "_complete", complete)
    monkeypatch.setattr(eve_v3, "_revisits_answered_topic", revisit)
    reply = await eve_v3._generate_checked(
        context,
        [{"role": "user", "content": "ok"}],
        latest_message="ok",
        candidate_id="c",
        session_id="s",
    )
    assert reply.endswith("between Infosys and Wipro?")


@pytest.mark.asyncio
async def test_chat_turn_marks_the_story_question_eve_asked(monkeypatch) -> None:
    from app.profile import command_service, eve_runner

    saved: list[Any] = []

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return []

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            saved.extend(messages)

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def fake_commands(*_args, **_kwargs):
        return command_service.CommandOutcome(status="none")

    async def fake_context(_candidate_id):
        return _context(prepared=[GAP])

    async def fake_generate(context, *_args, **_kwargs):
        assert GAP["ask"] in context.system_prompt
        return "Makes sense. What were you up to between Infosys and Wipro?"

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": "I like backend"})]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    await eve_v3.chat_turn(Request())
    assert saved[-1]["role"] == "assistant"
    assert saved[-1][eve_v3.STORY_ITEM_FIELD] == GAP["id"]


@pytest.mark.asyncio
async def test_a_clarification_turn_gets_no_extra_question(monkeypatch) -> None:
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
        return command_service.CommandOutcome(
            status="clarify", clarification="Which role should I change?"
        )

    async def fake_context(_candidate_id):
        return _context(prepared=[GAP])

    async def fake_generate(context, *_args, **_kwargs):
        seen["prompt"] = context.system_prompt
        return "Sure. Which role should I change: Wipro or Infosys?"

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": "change my title"})]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    await eve_v3.chat_turn(Request())
    assert "# Your next question" not in seen["prompt"]


# ---------------------------------------------------------------------------
# Check-in after a quiet half hour
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
CHAT = [
    {"role": "assistant", "content": "Which city are you in?"},
    {"role": "user", "content": "Pune"},
    {"role": "assistant", "content": "Nice. What pay are you aiming for?"},
]


def test_check_in_is_due_after_thirty_quiet_minutes() -> None:
    assert eve_v3.check_in_due(CHAT, NOW - timedelta(minutes=30), NOW)
    assert not eve_v3.check_in_due(CHAT, NOW - timedelta(minutes=29), NOW)


def test_no_check_in_before_the_chat_starts_or_over_their_message() -> None:
    old = NOW - timedelta(hours=2)
    assert not eve_v3.check_in_due([], old, NOW)
    assert not eve_v3.check_in_due(CHAT[:2], old, NOW)
    assert not eve_v3.check_in_due(CHAT, None, NOW)


def test_check_ins_stop_after_three_unanswered() -> None:
    old = NOW - timedelta(hours=2)
    check_in = {"role": "assistant", "content": "...", "kind": eve_v3.CHECK_IN_KIND}
    assert eve_v3.check_in_due([*CHAT, check_in, check_in], old, NOW)
    assert not eve_v3.check_in_due([*CHAT, check_in, check_in, check_in], old, NOW)
    # Once they write again, the count starts over.
    answered = [*CHAT, check_in, check_in, check_in, *CHAT[1:]]
    assert eve_v3.check_in_due(answered, old, NOW)


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Db:
    def __init__(self, latest):
        self.latest = latest

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def begin(self):
        return self

    async def execute(self, statement, *_args):
        return _Result(self.latest if "max(updated_at)" in str(statement) else None)


def _check_in_service(messages, latest):
    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return list(messages)

        @staticmethod
        def SessionLocal():
            return _Db(latest)

    return Service


@pytest.mark.asyncio
async def test_check_in_is_written_and_stored(monkeypatch) -> None:
    quiet = datetime.now(UTC) - timedelta(minutes=45)
    stored: list[Any] = []

    async def history(*_args):
        return CHAT, quiet

    async def fake_context(_candidate_id):
        return _context(prepared=[GAP], history=CHAT)

    async def fake_generate(context, conversation, **_kwargs):
        assert conversation[-1]["content"] == eve_v3.CHECK_IN_INSTRUCTION
        assert GAP["ask"] in context.system_prompt
        assert context.system_prompt.endswith(eve_v3.REPLY_NOTE)
        return (
            "Your profile's at 70% now. What were you up to between Infosys and Wipro?"
        )

    async def append(_db, _cid, _sid, message):
        stored.append(message)

    monkeypatch.setattr(eve_v3, "_service", lambda: _check_in_service(CHAT, quiet))
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_v3, "_append_assistant_message", append)
    result = await eve_v3.check_in_message("c", "session-1")
    assert result["created"] is True and result["kind"] == eve_v3.CHECK_IN_KIND
    assert stored == [
        {
            "role": "assistant",
            "content": result["reply"],
            "kind": eve_v3.CHECK_IN_KIND,
            eve_v3.STORY_ITEM_FIELD: GAP["id"],
        }
    ]


@pytest.mark.asyncio
async def test_no_check_in_while_the_chat_is_active(monkeypatch) -> None:
    recent = datetime.now(UTC) - timedelta(minutes=5)

    async def history(*_args):
        return CHAT, recent

    async def no_context(_candidate_id):
        raise AssertionError("nothing is written when no check-in is due")

    monkeypatch.setattr(eve_v3, "_service", lambda: _check_in_service(CHAT, recent))
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "build_context", no_context)
    assert await eve_v3.check_in_message("c", "session-1") == {
        "reply": None,
        "created": False,
    }


@pytest.mark.asyncio
async def test_check_in_is_dropped_if_they_wrote_while_eve_drafted(monkeypatch) -> None:
    quiet = datetime.now(UTC) - timedelta(minutes=45)
    just_now = datetime.now(UTC)

    async def history(*_args):
        return CHAT, quiet

    async def fake_context(_candidate_id):
        return _context(history=CHAT)

    async def fake_generate(*_args, **_kwargs):
        return "How's the search going? Any city in mind?"

    async def append(*_args):
        raise AssertionError("never stored over their new message")

    monkeypatch.setattr(eve_v3, "_service", lambda: _check_in_service(CHAT, just_now))
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_v3, "_append_assistant_message", append)
    result = await eve_v3.check_in_message("c", "session-1")
    assert result == {"reply": None, "created": False}


def test_check_in_route_is_registered() -> None:
    from app.chat.router import router

    paths = {getattr(route, "path", "") for route in router.routes}
    assert "/candidate/{candidate_id}/chat/check-in" in paths


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def test_prompts_tell_eve_to_lead_not_wait() -> None:
    assert "A reply with no question is often the most natural one" not in (
        eve_v3.SEARCH_PLAN
    )
    assert "You lead the conversation" in eve_v3.SEARCH_PLAN
    assert "only when it follows from what they said" not in eve_v3.REPLY_NOTE
    assert "When a note names your next question" in eve_v3.REPLY_NOTE
    prompt = eve_prompts.CHAT_PROMPT
    assert "You lead this conversation" in prompt
    assert "Prepared questions about their story are still asked" in prompt
    assert "ask once whether they would like your help with their job search" in prompt


# ---------------------------------------------------------------------------
# A whole conversation, through the real chat turn
# ---------------------------------------------------------------------------

PROFILE = {
    "display": {
        "experience": [
            {
                "title": "Analyst",
                "company": "Infosys",
                "start": "Jun 2018",
                "end": "Mar 2020",
            },
            {
                "title": "Engineer",
                "company": "Wipro",
                "start": "Feb 2021",
                "end": "Aug 2025",
            },
        ],
        "education": [{"credential": "B.Tech", "year": "2018"}],
    }
}


def _next_question_in(prompt: str) -> str | None:
    marker = "# Your next question\n"
    if marker not in prompt:
        return None
    note = prompt.split(marker, 1)[1]
    return note.split('for example: "', 1)[1].split('"', 1)[0]


@pytest.mark.asyncio
async def test_eve_asks_every_gap_then_every_detail_then_offers_help(
    monkeypatch,
) -> None:
    """Eve raises both gaps, then each missing detail, one per message, then
    offers help once; nothing she asked is lost to the repeat checks."""
    from datetime import date

    from app.profile import command_service, eve_runner, story_review

    stored: list[dict[str, Any]] = []
    asked: list[str] = []

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return [dict(item) for item in stored]

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            stored[:] = messages

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    facts = story_review.timeline_facts(
        PROFILE["display"]["experience"],
        PROFILE["display"]["education"],
        today=date(2026, 12, 21),
    )
    prepared = story_review.prepared_questions(facts, None)
    assert [item["kind"] for item in prepared] == [
        "not_working_now",
        "gap_between_roles",
    ]

    async def fake_context(_candidate_id):
        history = [
            {"role": item["role"], "content": item["content"]} for item in stored
        ]
        notes = story_review.format_prepared_notes(prepared)
        return eve_v3.ChatContext(
            "base\n" + notes,
            history,
            "",
            eve_v3.KnownFacts({"availability": "30 days"}),
            prepared=list(prepared),
        )

    async def fake_commands(*_args, **_kwargs):
        return command_service.CommandOutcome(status="none")

    async def fake_complete(messages, **_kwargs):
        # Eve follows the note, in her own words for the second gap.
        planned = _next_question_in(messages[0]["content"])
        if planned is None:
            return "Happy to help any time."
        if "between Infosys and Wipro" in planned:
            return (
                "Thanks for sharing. What did you do in the months before "
                "joining Wipro?"
            )
        return f"Thanks for sharing. {planned}"

    async def no_revisit(*_args, **_kwargs):
        return True  # the strictest check: everything looks like a revisit

    async def fake_queue(*_args, **_kwargs):
        return 1

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    monkeypatch.setattr(eve_v3, "_revisits_answered_topic", no_revisit)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)

    answers = iter(
        ["I was freelancing", "I was studying for a certificate", *["sure"] * 20]
    )
    for _turn in range(12):
        message = next(answers)

        class Request:
            candidate_id = "c"
            session_id = "s"
            request_id = None
            messages = [type("M", (), {"role": "user", "content": message})]

        response = await eve_v3.chat_turn(Request())
        asked.append(response.reply)

    # Both gaps first, in order, each once, the second in Eve's own words.
    assert asked[0] == "Thanks for sharing. What have you been up to since Wipro?"
    assert asked[1] == (
        "Thanks for sharing. What did you do in the months before joining Wipro?"
    )
    assert stored[1][eve_v3.STORY_ITEM_FIELD] == prepared[0]["id"]
    assert stored[3][eve_v3.STORY_ITEM_FIELD] == prepared[1]["id"]
    # Then every missing detail, one per message (availability is known).
    details = [
        q
        for topic, q in eve_v3._NEXT_STEP_QUESTIONS
        if topic
        not in {
            "availability",
            "work authorization",
        }
    ]
    assert asked[2 : 2 + len(details)] == [
        f"Thanks for sharing. {question}" for question in details
    ]
    # Then help with the search, once; after that Eve just helps.
    offer = 2 + len(details)
    assert asked[offer] == f"Thanks for sharing. {eve_v3.JOB_HELP_QUESTION}"
    assert stored[2 * offer + 1][eve_v3.JOB_HELP_FIELD] is True
    assert eve_v3.JOB_HELP_QUESTION not in " ".join(asked[offer + 1 :])
    assert all("?" in reply for reply in asked[: offer + 1])


# ---------------------------------------------------------------------------
# Below Strong, Eve keeps going; every reply says what comes next
# ---------------------------------------------------------------------------

_ALL_KNOWN = {
    "target roles": "AI Engineer",
    "where they are based": "Hyderabad",
    "work mode": "hybrid",
    "availability": "immediately",
    "pay expectation": "10 LPA",
    "relocation": "yes",
    "employment type": "full-time",
    "certifications": "AWS",
}
_METER = {
    "ninety_percent_guidance": {
        "items": [
            {
                "question": (
                    "one result from their most recent role, with a rough number"
                ),
                "topic_id": "recent_impact",
                "points": 4,
            },
            {
                "question": "how and where they used their key skills",
                "topic_id": "skills_depth",
                "points": 5,
            },
            {
                "question": "the pay they are looking for",
                "topic_id": "comp_logistics",
                "points": 6,
            },
        ]
    }
}
_WRITER = {
    "display": {
        "experience": [
            {"company": "Pontisone", "bullets": [{"text": "Built AI products."}]}
        ]
    }
}


def test_below_strong_the_profile_gap_comes_before_job_help() -> None:
    gaps = eve_v3.profile_gaps(_METER, _WRITER, percent=86, plan_active=True)
    # Search details and what the resume shows are not profile gaps.
    assert [gap["about"] for gap in gaps] == [
        "one result from their most recent role, with a rough number"
    ]
    assert gaps[0]["ask"] == (
        "Could you tell me one result from your most recent role, with a rough number?"
    )
    context = _context(facts=_ALL_KNOWN)
    context.profile_gaps = gaps
    question = eve_v3.pick_next_question(context, "ok", [])
    assert question.kind == "profile"
    # Asked once in this chat: then help is offered, never the same ask again.
    asked = [
        {"role": "assistant", "content": "x?", eve_v3.STORY_ITEM_FIELD: gaps[0]["id"]}
    ]
    assert eve_v3.pick_next_question(context, "no idea", asked).kind == "job_help"


def test_strong_profile_has_no_profile_gaps() -> None:
    assert eve_v3.profile_gaps(_METER, _WRITER, percent=92, plan_active=True) == []


def test_progress_note_names_what_is_left() -> None:
    context = _context(facts=_ALL_KNOWN)
    context.strength = 86
    context.profile_gaps = eve_v3.profile_gaps(
        _METER, _WRITER, percent=86, plan_active=True
    )
    note = eve_v3.next_question_note(
        eve_v3.pick_next_question(context, "ok", []), context
    )
    assert "Their profile is at 86%." in note
    assert "one result from your most recent role" in note
    assert "Never say everything is in place" in note
