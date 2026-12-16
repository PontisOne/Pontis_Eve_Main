"""Eve as a helping hand: reply styles, matches, resume facts, welcome back."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.chat import eve_v3
from app.profile import eve_prompts

# ---------------------------------------------------------------------------
# Reply styles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "How should I explain my move from QA into development?",
        "Can you help me prepare for the Acme interview",
        "Any tips for negotiating pay",
        "which of these jobs should I apply to first",
    ],
)
def test_questions_and_advice_requests_use_help_style(message: str) -> None:
    assert eve_v3.reply_style(message) == eve_v3.HELP_STYLE


@pytest.mark.parametrize(
    "message",
    ["ok", "I want remote backend roles in Pune", "Around 15 LPA", ""],
)
def test_plain_answers_use_conversation_style(message: str) -> None:
    assert eve_v3.reply_style(message) == eve_v3.CHAT_STYLE


HELP_ANSWER = (
    "Lead with the automation work, since it is the bridge between testing "
    "and building. Frame the switch as a step you have been taking for two "
    "years, not a jump. Mention the Selenium framework you wrote and the "
    "CI pipeline you own. Keep the testing years as proof you ship reliable "
    "code. Want to practise the answer for the Acme role?"
)


def test_help_answer_fits_help_style_but_not_conversation_style() -> None:
    assert not eve_v3.is_too_long(HELP_ANSWER, eve_v3.HELP_STYLE)
    assert eve_v3.is_too_long(HELP_ANSWER, eve_v3.CHAT_STYLE)
    assert eve_v3.is_too_long(HELP_ANSWER)


def test_help_style_still_allows_only_one_question() -> None:
    assert eve_v3.is_too_long(
        "Good question. Where are you based? Do you want remote work?",
        eve_v3.HELP_STYLE,
    )


def test_shortening_a_help_answer_keeps_the_answer_and_one_question() -> None:
    long_answer = " ".join(
        [f"Point number {index} is worth making clearly." for index in range(12)]
        + ["Is that useful?", "Shall we practise?"]
    )
    short = eve_v3.shorten_reply(long_answer, eve_v3.HELP_STYLE)
    assert not eve_v3.is_too_long(short, eve_v3.HELP_STYLE)
    assert short.startswith("Point number 0")
    assert eve_v3._questions(short) == ["Shall we practise?"]


@pytest.mark.asyncio
async def test_long_help_answer_is_rewritten_with_the_help_correction(
    monkeypatch,
) -> None:
    calls: list[list[dict[str, str]]] = []
    too_long = HELP_ANSWER + " " + HELP_ANSWER.replace("?", ".")

    async def fake_checked(*_args, **_kwargs):
        return too_long

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return HELP_ANSWER

    monkeypatch.setattr(eve_v3, "_generate_checked", fake_checked)
    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    reply = await eve_v3._generate(
        eve_v3.ChatContext("sys", [], "", eve_v3.KnownFacts({})),
        [{"role": "user", "content": "How do I pitch my switch?"}],
        latest_message="How do I pitch my switch?",
        candidate_id="c",
        session_id="s",
        style=eve_v3.HELP_STYLE,
    )
    assert reply == HELP_ANSWER
    assert calls[0][-1]["content"] == eve_v3.HELP_BREVITY_CORRECTION


@pytest.mark.asyncio
async def test_help_answer_within_limits_is_not_cut(monkeypatch) -> None:
    async def fake_checked(*_args, **_kwargs):
        return HELP_ANSWER

    async def no_rewrite(*_args, **_kwargs):
        raise AssertionError("a valid help answer must not be rewritten")

    monkeypatch.setattr(eve_v3, "_generate_checked", fake_checked)
    monkeypatch.setattr(eve_v3, "_complete", no_rewrite)
    reply = await eve_v3._generate(
        eve_v3.ChatContext("sys", [], "", eve_v3.KnownFacts({})),
        [{"role": "user", "content": "How do I pitch my switch?"}],
        latest_message="How do I pitch my switch?",
        candidate_id="c",
        session_id="s",
        style=eve_v3.HELP_STYLE,
    )
    assert reply == HELP_ANSWER


@pytest.mark.asyncio
async def test_chat_turn_tells_eve_the_reply_style(monkeypatch) -> None:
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
        return "Lead with the automation work."

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [
            type("M", (), {"role": "user", "content": "How do I pitch my switch?"})
        ]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    await eve_v3.chat_turn(Request())
    assert seen["style"] == eve_v3.HELP_STYLE
    assert seen["prompt"].endswith(eve_v3.STYLE_NOTES[eve_v3.HELP_STYLE])


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


def _render(job_matches: str = "") -> str:
    return eve_prompts.render_chat_prompt(
        current_date="today",
        candidate_name="Asha",
        resume_text="resume",
        voice_transcript="",
        profile_summary="",
        target_titles="",
        strength="50",
        label="Good",
        system_notes="",
        job_matches=job_matches,
    )


def test_prompt_lists_matches_and_no_longer_says_jobs_are_invisible() -> None:
    prompt = _render("Matches they can open now:\n- Backend Engineer at Acme")
    assert "- Backend Engineer at Acme" in prompt
    assert "You cannot see job listings" not in prompt
    assert "Fix My Resume" in prompt
    assert "{job matches}" not in prompt


def test_prompt_without_matches_says_none_yet() -> None:
    assert "None yet." in _render()


# ---------------------------------------------------------------------------
# Matches in context
# ---------------------------------------------------------------------------


def test_job_line_describes_a_match_without_scores() -> None:
    line = eve_v3._job_line(
        {
            "title": "Backend Engineer",
            "company_name": "Acme",
            "location": "Pune",
            "remote_policy": "hybrid",
            "match_reason": "Python and FastAPI   overlap",
            "match_score": 91,
            "tracked_at": datetime.now(UTC),
        }
    )
    assert line == (
        "- Backend Engineer at Acme; Pune; hybrid; why it matched: Python and "
        "FastAPI overlap; candidate has saved it"
    )
    assert "91" not in line


class _Result:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def mappings(self):
        return self

    def fetchall(self):
        return self._rows


def _fake_service(statements: list[str], rows: list[list[dict[str, Any]]]):
    queue = list(rows)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, _params=None):
            statements.append(str(statement))
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return _Result(result)

    class Service:
        SessionLocal = Session

    return Service


@pytest.mark.asyncio
async def test_free_candidate_sees_only_unlocked_matches(monkeypatch) -> None:
    statements: list[str] = []
    service = _fake_service(
        statements,
        [
            [{"title": "Backend Engineer", "company_name": "Acme"}],
            [
                {
                    "title": "Sales Lead",
                    "company_name": "Beta",
                    "hidden_reason": "not tech",
                }
            ],
        ],
    )
    monkeypatch.setattr(eve_v3, "_service", lambda: service)
    monkeypatch.setattr(eve_v3, "_has_active_subscription", lambda _c: False)
    context = await eve_v3.load_job_context("c", {})
    assert "candidate_daily_job_access" in statements[0]
    assert "- Backend Engineer at Acme" in context
    assert (
        "Recently marked Not for me:\n- Sales Lead at Beta; their reason: not tech"
        in context
    )


@pytest.mark.asyncio
async def test_subscriber_sees_all_current_matches(monkeypatch) -> None:
    statements: list[str] = []
    service = _fake_service(statements, [[], []])
    monkeypatch.setattr(eve_v3, "_service", lambda: service)
    monkeypatch.setattr(eve_v3, "_has_active_subscription", lambda _c: True)
    assert await eve_v3.load_job_context("c", {}) == ""
    assert "candidate_daily_job_access" not in statements[0]


@pytest.mark.asyncio
async def test_job_context_failure_never_breaks_the_chat(monkeypatch) -> None:
    service = _fake_service([], [RuntimeError("no table"), RuntimeError("no column")])
    monkeypatch.setattr(eve_v3, "_service", lambda: service)
    monkeypatch.setattr(eve_v3, "_has_active_subscription", lambda _c: False)
    assert await eve_v3.load_job_context("c", {}) == ""


@pytest.mark.asyncio
async def test_missing_reason_column_keeps_the_matches(monkeypatch) -> None:
    service = _fake_service(
        [], [[{"title": "Backend Engineer"}], RuntimeError("no hidden_reason")]
    )
    monkeypatch.setattr(eve_v3, "_service", lambda: service)
    monkeypatch.setattr(eve_v3, "_has_active_subscription", lambda _c: False)
    assert "- Backend Engineer" in await eve_v3.load_job_context("c", {})


# ---------------------------------------------------------------------------
# Resume facts in the repeat check
# ---------------------------------------------------------------------------


RESUME_CANDIDATE = {
    "location": "Pune, India",
    "skills": ["Python", "FastAPI", "PostgreSQL"],
    "education": [{"degree": "B.Tech Computer Science"}],
    "current_role": "Backend Engineer",
    "current_company": "Acme",
}


def test_resume_facts_are_known_before_the_writer_saves_them() -> None:
    known = eve_v3.KnownFacts.build({}, {}, RESUME_CANDIDATE)
    assert known.facts["where they are based"] == "Pune, India"
    assert known.facts["key skills"] == "Python, FastAPI, PostgreSQL"
    assert known.facts["education"] == "B.Tech Computer Science"
    assert known.facts["current job"] == "Backend Engineer at Acme"


def test_writer_display_wins_over_resume_columns() -> None:
    writer = {
        "display": {
            "skills": [{"name": "Go"}],
            "education": [{"credential": "M.Sc Data Science"}],
            "experience": [
                {"kind": "internship", "title": "Intern", "company": "Old"},
                {"kind": "job", "title": "Platform Engineer", "company": "Zeta"},
            ],
        }
    }
    known = eve_v3.KnownFacts.build(writer, {}, RESUME_CANDIDATE)
    assert known.facts["key skills"] == "Go"
    assert known.facts["education"] == "M.Sc Data Science"
    assert known.facts["current job"] == "Platform Engineer at Zeta"


@pytest.mark.parametrize(
    "question",
    [
        "What are your key skills?",
        "Which programming languages do you use?",
        "What did you study?",
        "Where do you currently work?",
        "Where are you based?",
    ],
)
def test_questions_answered_by_the_resume_are_repeats(question: str) -> None:
    known = eve_v3.KnownFacts.build({}, {}, RESUME_CANDIDATE)
    repeats = eve_v3.find_repeats(
        f"Nice. {question}", known=known, asked_before=[], latest_message="ok"
    )
    assert [item[0] for item in repeats] == [question]


def test_resume_topic_raised_by_the_candidate_is_not_a_repeat() -> None:
    known = eve_v3.KnownFacts.build({}, {}, RESUME_CANDIDATE)
    assert not eve_v3.find_repeats(
        "Sure. What are your key skills for this role?",
        known=known,
        asked_before=[],
        latest_message="Can we go over what are your key skills recruiters see?",
    )


def test_deeper_follow_ups_on_known_topics_are_still_allowed() -> None:
    known = eve_v3.KnownFacts.build({}, {}, RESUME_CANDIDATE)
    assert not eve_v3.find_repeats(
        "What did you achieve in your current role at Acme?",
        known=known,
        asked_before=[],
        latest_message="ok",
    )


def test_unknown_resume_topics_are_not_blocked() -> None:
    assert not eve_v3.find_repeats(
        "What are your key skills?",
        known=eve_v3.KnownFacts.build({}, {}, {}),
        asked_before=[],
        latest_message="ok",
    )


# ---------------------------------------------------------------------------
# Welcome back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_welcome_back_without_a_break(monkeypatch) -> None:
    async def fail(*_args, **_kwargs):
        raise AssertionError("no message should be generated")

    monkeypatch.setattr(eve_v3, "build_context", fail)
    result = await eve_v3.welcome_back_message(
        "c", "s", datetime.now(UTC) - timedelta(days=2)
    )
    assert result == {"reply": None, "created": False}


class _Scalar:
    def __init__(self, value: Any):
        self.value = value
        self.rowcount = 1

    def scalar(self):
        return self.value

    def fetchone(self):
        return (self.value,) if self.value is not None else None


def _welcome_service(
    statements: list[tuple[str, dict]], *, kind: str | None, latest_at
):
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            return Transaction()

        async def execute(self, statement, params=None):
            sql = str(statement)
            statements.append((sql, params or {}))
            if "->> 'kind'" in sql:
                return _Scalar(kind)
            if "max(updated_at)" in sql:
                return _Scalar(latest_at)
            return _Scalar(None)

    class Service:
        SessionLocal = Session

    return Service


@pytest.mark.asyncio
async def test_returning_candidate_gets_one_welcome_back(monkeypatch) -> None:
    away_since = datetime.now(UTC) - timedelta(days=9)
    statements: list[tuple[str, dict]] = []
    seen: dict[str, Any] = {}

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext(
            "base",
            [
                {"role": "assistant", "content": "What roles next?"},
                {"role": "user", "content": "Backend roles."},
            ],
            "",
            eve_v3.KnownFacts({}),
        )

    async def fake_generate(context, conversation, **_kwargs):
        seen["prompt"] = context.system_prompt
        seen["conversation"] = conversation
        return "Welcome back, Asha! Has anything changed in what you're looking for?"

    monkeypatch.setattr(
        eve_v3,
        "_service",
        lambda: _welcome_service(statements, kind=None, latest_at=away_since),
    )
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    result = await eve_v3.welcome_back_message("c", "s", away_since)
    assert result["created"] is True
    assert result["kind"] == eve_v3.WELCOME_BACK_KIND
    assert seen["conversation"][-1]["content"] == eve_v3.WELCOME_BACK_INSTRUCTION
    assert seen["prompt"].endswith(eve_v3.STYLE_NOTES[eve_v3.CHAT_STYLE])
    saved = [
        params for sql, params in statements if "UPDATE candidate_chat_sessions" in sql
    ]
    assert saved and '"kind": "welcome_back"' in saved[0]["message"]


@pytest.mark.asyncio
async def test_unanswered_welcome_back_is_not_repeated(monkeypatch) -> None:
    away_since = datetime.now(UTC) - timedelta(days=20)

    async def fail(*_args, **_kwargs):
        raise AssertionError("no second welcome back")

    monkeypatch.setattr(
        eve_v3,
        "_service",
        lambda: _welcome_service(
            [], kind=eve_v3.WELCOME_BACK_KIND, latest_at=away_since
        ),
    )
    monkeypatch.setattr(eve_v3, "build_context", fail)
    result = await eve_v3.welcome_back_message("c", "s", away_since)
    assert result == {"reply": None, "created": False}


@pytest.mark.asyncio
async def test_welcome_back_written_by_another_tab_is_not_duplicated(
    monkeypatch,
) -> None:
    away_since = datetime.now(UTC) - timedelta(days=9)
    statements: list[tuple[str, dict]] = []

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}))

    async def fake_generate(*_args, **_kwargs):
        return "Welcome back!"

    # Another tab stored its welcome while this one was generating.
    monkeypatch.setattr(
        eve_v3,
        "_service",
        lambda: _welcome_service(statements, kind=None, latest_at=datetime.now(UTC)),
    )
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    result = await eve_v3.welcome_back_message("c", "s", away_since)
    assert result == {"reply": None, "created": False}
    assert not any("UPDATE candidate_chat_sessions" in sql for sql, _ in statements)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("days_away", "messages", "expected"),
    [
        (9, [{"role": "user", "content": "Hi"}], True),
        (2, [{"role": "user", "content": "Hi"}], False),
        (9, [], False),
    ],
)
async def test_chat_history_tells_the_client_when_to_welcome_back(
    monkeypatch, days_away: int, messages: list[dict[str, str]], expected: bool
) -> None:
    from app.chat import service
    from app.profile import eve_context

    async def fake_history(_factory, _candidate_id):
        return messages, datetime.now(UTC) - timedelta(days=days_away)

    async def fake_row(_candidate_id):
        return {}

    for name, value in (
        ("_authorize_candidate", lambda *_a: None),
        ("_get_candidate_row", fake_row),
        ("SessionLocal", object()),
    ):
        monkeypatch.setattr(service, name, value, raising=False)
    monkeypatch.setattr(eve_context, "load_chat_history", fake_history)
    monkeypatch.setattr(eve_v3, "prompt_first_chat_enabled", lambda: True)
    result = await service.get_candidate_chat("c", session_id="s", authorization=None)
    assert result["messages"] == messages
    assert result["returning_after_break"] is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("messages", "due", "expected"),
    [
        ([{"role": "user", "content": "Hi"}], datetime(2026, 12, 15, tzinfo=UTC), True),
        ([{"role": "user", "content": "Hi"}], None, False),
        ([], datetime(2026, 12, 15, tzinfo=UTC), False),
    ],
)
async def test_chat_history_tells_the_client_about_a_new_call(
    monkeypatch, messages, due, expected
) -> None:
    from app.chat import service
    from app.profile import eve_context

    async def fake_history(_factory, _candidate_id):
        return messages, datetime.now(UTC)

    async def fake_row(_candidate_id):
        return {}

    async def fake_due(_candidate_id):
        return due

    for name, value in (
        ("_authorize_candidate", lambda *_a: None),
        ("_get_candidate_row", fake_row),
        ("SessionLocal", object()),
    ):
        monkeypatch.setattr(service, name, value, raising=False)
    monkeypatch.setattr(eve_context, "load_chat_history", fake_history)
    monkeypatch.setattr(eve_v3, "prompt_first_chat_enabled", lambda: True)
    monkeypatch.setattr(eve_v3, "after_call_due", fake_due)
    result = await service.get_candidate_chat("c", session_id="s", authorization=None)
    assert result["after_call"] is expected
    assert result["returning_after_break"] is False
