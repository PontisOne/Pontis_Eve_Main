"""Prompt-first Eve flow: context, runner, repeat check and manual edits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import eve_context, eve_runner
from app.profile.service import _manual_edit_changes


def test_conversation_evidence_keeps_answered_and_declined_topics():
    history = [
        {"role": "assistant", "content": "How many candidates used the interviewer?"},
        {"role": "user", "content": "Around 700 candidates."},
        {"role": "assistant", "content": "How did you tune its scoring?"},
        {"role": "user", "content": "I would rather discuss something new."},
    ]
    evidence = eve_v3.conversation_evidence(history)
    assert "Around 700 candidates" in evidence
    assert "I would rather discuss something new" in evidence
    assert evidence.count("Asked:") == 2


@pytest.mark.asyncio
async def test_semantic_review_moves_off_answered_project(monkeypatch) -> None:
    history = [
        {"role": "assistant", "content": "What did you build?"},
        {"role": "user", "content": "An AI interviewer."},
        {"role": "assistant", "content": "How many people used it?"},
    ]
    calls = iter(
        [
            "Did that volume change how you tuned the model?",
            "YES",
            "What roles would you like to explore next?",
            "NO",
        ]
    )

    async def fake_complete(_messages, **_kwargs):
        return next(calls)

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    context = eve_v3.ChatContext(
        system_prompt="system",
        history=history,
        voice_transcript="",
        known=eve_v3.KnownFacts(),
    )
    reply = await eve_v3._generate_checked(
        context,
        [*history, {"role": "user", "content": "Around 700."}],
        latest_message="Around 700.",
        candidate_id="candidate",
        session_id="session",
    )
    assert reply == "What roles would you like to explore next?"


@pytest.mark.asyncio
async def test_chat_turn_applies_edit_before_claiming_saved(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.profile.command_service import CommandOutcome

    applied = []
    change = {
        "section": "profile-certifications",
        "label": "Certifications",
        "before": "AWS DevOps intern",
        "after": None,
    }

    class Service:
        ChatResponse = SimpleNamespace

        @staticmethod
        async def _load_chat_window(_candidate_id, _session_id):
            return []

        @staticmethod
        async def _save_chat_window(_candidate_id, _session_id, _messages):
            return None

    async def fake_commands(message, _candidate_id, _session_id, _recent, **_kwargs):
        applied.append(message)
        return CommandOutcome(status="applied", changes=[change])

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext(
            system_prompt="system",
            history=[],
            voice_transcript="",
            known=eve_v3.KnownFacts(),
        )

    async def fake_generate(context, _conversation, **_kwargs):
        assert applied, "the edit must be applied before Eve writes her reply"
        assert "PROFILE EDIT ALREADY SAVED" in context.system_prompt
        assert "AWS DevOps intern" in context.system_prompt
        return "I've removed that certification from your profile."

    async def fake_queue(_candidate_id, **_kwargs):
        return 3

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    result = await eve_v3.chat_turn(
        SimpleNamespace(
            candidate_id="candidate",
            session_id="session",
            request_id="request",
            messages=[SimpleNamespace(role="user", content="Remove AWS DevOps intern")],
        )
    )
    assert result.profile_edits["status"] == "applied"
    assert result.profile_edits["changes"] == [change]
    assert result.profile_edits["sections"] == ["profile-certifications"]
    assert result.profile_refresh_seq == 3


@pytest.mark.asyncio
async def test_chat_turn_without_edit_forbids_claiming_a_save(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.profile.command_service import CommandOutcome

    class Service:
        ChatResponse = SimpleNamespace

        @staticmethod
        async def _load_chat_window(_candidate_id, _session_id):
            return []

        @staticmethod
        async def _save_chat_window(_candidate_id, _session_id, _messages):
            return None

    async def fake_commands(*_args, **_kwargs):
        return CommandOutcome(status="none")

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext(
            system_prompt="system",
            history=[],
            voice_transcript="",
            known=eve_v3.KnownFacts(),
        )

    prompts = []

    async def fake_generate(context, _conversation, **_kwargs):
        prompts.append(context.system_prompt)
        return "Happy to help."

    async def fake_queue(_candidate_id, **_kwargs):
        return 1

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    result = await eve_v3.chat_turn(
        SimpleNamespace(
            candidate_id="candidate",
            session_id="session",
            request_id="request",
            messages=[SimpleNamespace(role="user", content="What roles suit me?")],
        )
    )
    assert "Never claim" in prompts[0]
    assert result.profile_edits is None


WRITER = {
    "filters": {
        "base_location": {"city": "Pune", "region": "Maharashtra", "country": "India"},
        "work_modes": ["hybrid"],
        "target_countries": ["India"],
        "work_authorization": [{"country": "India", "status": "citizen"}],
        "licences": [],
        "target_titles": ["Product Manager"],
        "target_levels": [],
        "industries": ["Fintech"],
        "salary": {
            "min": 30,
            "max": 35,
            "currency": "INR",
            "period": "year",
            "stated_as": "30-35 LPA",
        },
        "employment_types": ["full_time"],
        "availability_text": "60 days notice",
        "search_context": "",
    },
    "to_confirm": [
        {"field": "industries", "ask": "Is fintech the only industry you want?"}
    ],
}

ANALYST = {
    "dimensions": [
        {
            "id": "target_direction",
            "resume_level": 2,
            "conversation_level": 3,
            "evidence": "",
            "gap": "",
        },
        {
            "id": "location_auth",
            "resume_level": 1,
            "conversation_level": 2,
            "evidence": "",
            "gap": "",
        },
    ]
}


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


def test_voice_transcript_speakers_are_normalised() -> None:
    raw = "Assistant: Hi there\nUser: Hello\nAI: Where are you based?\nCustomer: Pune"
    assert eve_context.normalize_voice_transcript(raw) == (
        "Eve: Hi there\nCaller: Hello\nEve: Where are you based?\nCaller: Pune"
    )


def test_keep_newest_drops_the_oldest_text() -> None:
    value = "old line\n" * 50 + "newest answer"
    kept = eve_context.keep_newest(value, 40)
    assert kept.startswith("[Earlier conversation omitted]")
    assert kept.endswith("newest answer")
    assert kept.count("old line") < 5


def test_already_known_lists_facts_not_questions() -> None:
    known = eve_context.build_already_known(
        WRITER, ANALYST, {"willing_to_relocate": False}
    )
    assert known.startswith("Already known, do not ask again:")
    for fact in (
        "based in Pune",
        "work mode hybrid",
        "pay expectation 30-35 LPA",
        "availability 60 days notice",
        "target roles Product Manager",
        "not open to relocating",
        "already covered well",
    ):
        assert fact in known
    assert "?" not in known


def test_already_known_falls_back_to_preferences() -> None:
    known = eve_context.build_already_known(
        None, None, {"preferred_roles": ["Data Analyst"], "notice_period": "Immediate"}
    )
    assert "target roles Data Analyst" in known
    assert "notice period Immediate" in known


def test_system_notes_include_open_questions_and_signals() -> None:
    notes = eve_context.build_system_notes(
        writer=WRITER,
        analyst=ANALYST,
        not_suitable_in_a_row=3,
        returning_after_break=True,
    )
    assert "Open questions:" in notes
    assert "Roles marked not suitable in a row: 3" in notes
    assert "Returning after a break: yes" in notes
    assert "Already known" in notes


_METER_GAPS = {
    "ninety_percent_guidance": {
        "items": [
            {
                "question": "the pay they are looking for",
                "topic_id": "comp_logistics",
                "points": 4,
            },
            {
                "question": "the city and country they are based in",
                "topic_id": "location_auth",
                "points": 4,
            },
            {
                "question": "what they own in their most recent role",
                "topic_id": "recent_impact",
                "points": 3,
            },
        ]
    }
}


def test_missing_detail_skips_what_the_voice_call_already_answered() -> None:
    voice = "Eve: What pay are you looking for?\nCaller: Around 18 LPA."
    asked = eve_v3.previous_questions([], voice)
    notes = eve_context.build_system_notes(
        writer=None,
        analyst=None,
        meter=_METER_GAPS,
        already_covered=lambda detail: eve_v3.detail_already_covered(
            detail, known=eve_v3.KnownFacts(), asked_before=asked
        ),
    )
    assert "Missing detail: the city and country they are based in" in notes
    assert "pay they are looking for" not in notes


def test_missing_detail_skips_saved_facts_and_chat_answers() -> None:
    chat = [
        {"role": "assistant", "content": "Where are you based these days?"},
        {"role": "user", "content": "Pune"},
    ]
    asked = eve_v3.previous_questions(chat, "")
    known = eve_v3.KnownFacts({"pay expectation": "18 LPA"})
    notes = eve_context.build_system_notes(
        writer=None,
        analyst=None,
        meter=_METER_GAPS,
        already_covered=lambda detail: eve_v3.detail_already_covered(
            detail, known=known, asked_before=asked
        ),
    )
    assert "Missing detail: what they own in their most recent role" in notes


def test_unanswered_question_is_still_missing() -> None:
    chat = [{"role": "assistant", "content": "What pay are you looking for?"}]
    asked = eve_v3.previous_questions(chat, "")
    assert not eve_v3.detail_already_covered(
        "the pay they are looking for", known=eve_v3.KnownFacts(), asked_before=asked
    )


def test_no_missing_detail_when_everything_is_covered() -> None:
    notes = eve_context.build_system_notes(
        writer=None,
        analyst=None,
        meter=_METER_GAPS,
        already_covered=lambda _detail: True,
    )
    assert "Missing detail" not in notes


def test_returning_after_break_uses_one_hour() -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    # Back the next morning: a welcome back, then where they left off.
    assert eve_context.is_returning_after_break(now - timedelta(hours=12), now)
    assert eve_context.is_returning_after_break(now - timedelta(hours=1), now)
    assert not eve_context.is_returning_after_break(now - timedelta(minutes=40), now)
    assert not eve_context.is_returning_after_break(None, now)


def test_away_time_is_said_in_plain_words() -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)
    assert eve_context.away_for(now - timedelta(hours=12), now) == "about 12 hours"
    assert eve_context.away_for(now - timedelta(days=3), now) == "about 3 days"
    assert eve_context.away_for(now - timedelta(minutes=20), now) == ""
    notes = eve_context.build_system_notes(
        writer=None, analyst=None, returning_after_break=True, away="about 12 hours"
    )
    assert "Returning after a break: yes (away about 12 hours)" in notes


# ---------------------------------------------------------------------------
# Repeat check
# ---------------------------------------------------------------------------


def _known() -> eve_v3.KnownFacts:
    return eve_v3.KnownFacts.build(WRITER, {})


def test_repeat_check_flags_known_topic() -> None:
    repeats = eve_v3.find_repeats(
        "Great to hear. What is your expected salary?",
        known=_known(),
        asked_before=[],
        latest_message="I enjoyed the last project.",
    )
    assert repeats and "pay expectation" in repeats[0][1]


def test_repeat_check_allows_topic_the_candidate_raised() -> None:
    repeats = eve_v3.find_repeats(
        "Would 40 LPA be a better salary target for you?",
        known=_known(),
        asked_before=[],
        latest_message="Actually I want to revisit my salary.",
    )
    assert repeats == []


def test_repeat_check_flags_answered_question() -> None:
    history = [
        {"role": "assistant", "content": "Which project at Acme are you proudest of?"},
        {"role": "user", "content": "The payments rebuild."},
    ]
    asked = eve_v3.previous_questions(history, "")
    repeats = eve_v3.find_repeats(
        "Which Acme project are you proudest of?",
        known=eve_v3.KnownFacts(),
        asked_before=asked,
        latest_message="ok",
    )
    assert repeats


def test_voice_questions_count_as_asked() -> None:
    voice = "Eve: Which team did you lead at Acme?\nCaller: The payments team."
    assert eve_v3.previous_questions([], voice) == ["Which team did you lead at Acme?"]


def test_unanswered_question_is_not_counted() -> None:
    history = [{"role": "assistant", "content": "Which team did you lead?"}]
    assert eve_v3.previous_questions(history, "") == []


def _context() -> eve_v3.ChatContext:
    return eve_v3.ChatContext(
        system_prompt="system", history=[], voice_transcript="", known=_known()
    )


@pytest.mark.asyncio
async def test_generate_regenerates_once_when_reply_repeats(monkeypatch) -> None:
    replies = iter(
        ["What is your expected salary?", "Thanks. Which project are you proudest of?"]
    )
    calls: list[list[dict[str, str]]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return next(replies)

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    reply = await eve_v3._generate(
        _context(),
        [{"role": "user", "content": "hi"}],
        latest_message="hi",
        candidate_id="c1",
        session_id="s1",
    )
    assert reply == "Thanks. Which project are you proudest of?"
    assert len(calls) == 2
    assert calls[1][-1]["role"] == "system"


@pytest.mark.asyncio
async def test_generate_removes_question_that_still_repeats(monkeypatch) -> None:
    async def fake_complete(messages, **_kwargs):
        return "That sounds great. What salary are you expecting?"

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    reply = await eve_v3._generate(
        _context(),
        [{"role": "user", "content": "hi"}],
        latest_message="hi",
        candidate_id="c1",
        session_id="s1",
    )
    assert reply == "That sounds great."


def test_clean_reply_strips_reasoning_and_markdown() -> None:
    assert (
        eve_v3.clean_reply("<think>plan</think>**Hi** there\n- one") == "Hi there\none"
    )


@pytest.mark.asyncio
async def test_provider_failure_returns_503(monkeypatch) -> None:
    class Failing:
        class chat:  # noqa: N801 - mirrors the OpenAI client shape
            class completions:  # noqa: N801
                @staticmethod
                async def create(**_kwargs):
                    raise RuntimeError("provider down")

    class Service:
        openai_client = Failing()
        SARVAM_MODEL = "model"

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    with pytest.raises(eve_v3.HTTPException) as caught:
        await eve_v3._complete(
            [{"role": "user", "content": "hi"}], candidate_id="c", session_id="s"
        )
    assert caught.value.status_code == 503


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def test_preferences_follow_writer_filters() -> None:
    assert eve_runner.preferences_from_filters(WRITER["filters"]) == {
        "preferred_roles": ["Product Manager"],
        "preferred_locations": ["Pune", "India"],
        "preferred_industries": ["Fintech"],
        "employment_types": ["Full-time"],
        "remote_preference": "Hybrid",
        "expected_salary": "30-35 LPA",
        "notice_period": "60 days notice",
    }


def test_preferences_ignore_unknown_values() -> None:
    assert eve_runner.preferences_from_filters(
        {"work_modes": ["remote", "hybrid"]}
    ) == {"remote_preference": "Flexible"}


def test_relocation_answer_maps_to_its_preference() -> None:
    assert eve_runner.preferences_from_filters({"willing_to_relocate": False}) == {
        "willing_to_relocate": False
    }


class _Result:
    def __init__(self, row: Any = None) -> None:
        self._row = row

    def fetchone(self) -> Any:
        return self._row


class _Session:
    def __init__(self, completed_seq: int, log: list[str]) -> None:
        self.completed_seq = completed_seq
        self.log = log

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> _Session:
        return self

    async def execute(self, statement: Any, _params: Any = None) -> _Result:
        sql = " ".join(str(statement).split())
        self.log.append(sql)
        if sql.startswith("SELECT completed_seq"):
            return _Result((self.completed_seq,))
        return _Result()


def _configure(
    monkeypatch, *, completed_seq: int, analyst: Any, writer: Any
) -> list[str]:
    log: list[str] = []
    eve_runner.configure_dependencies(
        eve_runner.EveRunnerDependencies(
            session_factory=lambda: _Session(completed_seq, log),
            client=object(),
            model="model",
            get_candidate_row=_async_value({"id": "c1", "raw_data": {}}),
            increment_matching_profile_revision=_async_value(None),
        )
    )

    async def state(_cid):
        return {"requested_seq": 4, "completed_seq": 0, "pending_edits": []}

    async def voice(*_args):
        return ""

    async def history(*_args):
        return [], None

    async def run(result):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(eve_runner, "get_state", state)
    monkeypatch.setattr(eve_context, "load_voice_transcript", voice)
    monkeypatch.setattr(eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_runner.eve_ai, "run_analyst", lambda *_a: run(analyst))
    monkeypatch.setattr(eve_runner.eve_ai, "run_writer", lambda *_a: run(writer))
    return log


def _async_value(value: Any):
    async def _call(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _call


@pytest.mark.asyncio
async def test_run_finishing_after_a_newer_run_is_discarded(monkeypatch) -> None:
    analyst = {"analyst": {"dimensions": []}, "meter": {"percent": 50}}
    log = _configure(
        monkeypatch, completed_seq=5, analyst=analyst, writer=RuntimeError("x")
    )
    await eve_runner.run_latest("c1")
    assert any(sql.startswith("SELECT completed_seq") for sql in log)
    assert not any("UPDATE candidates" in sql for sql in log)


@pytest.mark.asyncio
async def test_failed_run_keeps_previous_profile(monkeypatch) -> None:
    log = _configure(
        monkeypatch,
        completed_seq=0,
        analyst=RuntimeError("a"),
        writer=RuntimeError("w"),
    )
    await eve_runner.run_latest("c1")
    assert any("failed_seq = GREATEST" in sql for sql in log)
    assert not any("UPDATE candidates" in sql for sql in log)


def test_edit_message_is_candidate_authored() -> None:
    message = eve_runner._edit_message({"changes": {"headline": "Senior PM"}})
    assert message.startswith("I edited my profile directly")
    assert '"Senior PM"' in message


# ---------------------------------------------------------------------------
# Manual edits
# ---------------------------------------------------------------------------


def test_manual_edit_changes_keep_only_supplied_changed_fields() -> None:
    changes = _manual_edit_changes(
        {"headline", "bio", "skills"},
        {
            "headline": ("Senior PM", "PM"),
            "bio": ("Same", "Same"),
            "skills": (["SQL"], ["SQL", "Python"]),
            "location": ("Delhi", "Pune"),
        },
    )
    assert changes == {"headline": "Senior PM", "skills": ["SQL"]}


def test_pending_edits_overlay_the_writer_display_newest_first_wins() -> None:
    payload: dict[str, Any] = {
        "headline": "Writer headline",
        "keySkills": ["A"],
        "experience": [],
    }
    eve_runner.apply_pending_edits(
        payload,
        [
            {"seq": 7, "changes": {"headline": "Newest"}},
            {"seq": 3, "changes": {"headline": "Older", "skills": ["SQL"]}},
            {
                "seq": 5,
                "changes": {
                    "work_experience": [
                        {"title": "PM", "company": "Acme", "dates": "2020 - 2024"}
                    ],
                    "availability": "Immediate",
                },
            },
        ],
    )
    assert payload["headline"] == "Newest"
    assert payload["keySkills"] == ["SQL"]
    assert payload["skills"] == ["SQL"]
    assert payload["experience"][0]["company"] == "Acme"
    assert payload["availability"] == payload["notice_period"] == "Immediate"


@pytest.mark.asyncio
async def test_run_profile_commands_calls_the_real_command_service(monkeypatch) -> None:
    """The chat turn and the command service must agree on the call signature."""
    from app.profile import command_service

    seen: dict[str, Any] = {}

    async def fake_payload(_candidate_id):
        return {"name": "A", "experience": []}

    class Service:
        _get_candidate_profile_payload = staticmethod(fake_payload)

        class profile_cache:  # noqa: N801
            @staticmethod
            async def invalidate(_candidate_id):
                return None

    class Deps:
        session_factory = object
        increment_matching_profile_revision = staticmethod(lambda *_a: None)

    async def fake_plan(message, view, recent, complete_json, **_kwargs):
        seen["planned"] = message
        return {
            "intent": "none",
            "operations": [],
            "clarification": None,
            "refusal": None,
            "invalid_operations": 0,
        }

    async def report(stage, label):
        seen.setdefault("stages", []).append(stage)

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_runner, "_deps", lambda: Deps)
    monkeypatch.setattr(command_service.command_planner, "plan", fake_plan)
    outcome = await eve_v3._run_profile_commands(
        "hello", "cand-1", "sess-1", [], report=report
    )
    assert outcome.status == "none"
    assert seen["planned"] == "hello"
    assert seen["stages"]


def test_undo_notes_never_claim_a_restore() -> None:
    from app.profile.command_service import CommandOutcome

    note = eve_v3.profile_command_note(
        CommandOutcome(status="undo_options", undo_options=[{"id": "a"}])
    )
    assert "NOTHING UNDONE YET" in note
    assert "tick" in note
    assert "NOTHING TO UNDO" in eve_v3.profile_command_note(
        CommandOutcome(status="undo_empty")
    )


def test_undo_reply_names_what_was_restored() -> None:
    from app.profile.command_service import CommandOutcome

    reply = eve_v3.undo_reply(
        CommandOutcome(
            status="applied",
            changes=[{"label": "Undone: Backend Engineer at Pontis · title"}],
        )
    )
    assert reply == "Done, I've undone: Backend Engineer at Pontis · title."
    rebuilt = eve_v3.undo_reply(
        CommandOutcome(
            status="applied", changes=[{"label": "Undone: Role removed"}], rebuild=True
        )
    )
    assert "from your resume" in rebuilt
    failed = eve_v3.undo_reply(CommandOutcome(status="failed", problems=["Gone."]))
    assert failed == "I couldn't undo that. Gone."


@pytest.mark.asyncio
async def test_undo_turn_saves_confirmation_and_refreshes_profile(monkeypatch) -> None:
    from app.profile import command_service

    saved: list[Any] = []
    queued: list[str] = []

    class Service:
        _get_candidate_profile_payload = None

        class profile_cache:  # noqa: N801
            invalidate = None

        @staticmethod
        async def _load_chat_window(_candidate_id, _session_id):
            return [{"role": "user", "content": "undo that"}]

        @staticmethod
        async def _save_chat_window(_candidate_id, _session_id, messages):
            saved.append(messages)

    class Deps:
        session_factory = None
        increment_matching_profile_revision = None

    async def fake_undo(candidate_id, edit_ids, **_kwargs):
        assert edit_ids == ["e1"]
        return command_service.CommandOutcome(
            status="applied", changes=[{"label": "Undone: Location", "section": None}]
        )

    async def fake_queue(candidate_id, **_kwargs):
        queued.append(candidate_id)
        return 7

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_runner, "_deps", lambda: Deps)
    monkeypatch.setattr(command_service, "undo_edits", fake_undo)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    result = await eve_v3.undo_profile_edits("cand-1", "sess-1", ["e1"])
    assert result["reply"] == "Done, I've undone: Location."
    assert result["profile_refresh_seq"] == 7
    assert result["profile_edits"]["status"] == "applied"
    assert saved[0][-1] == {"role": "assistant", "content": result["reply"]}
    assert queued == ["cand-1"]
