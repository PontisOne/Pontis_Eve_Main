"""Eve reads the whole story: timeline facts, the story reviewer and the chat notes."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.profile import eve_context, eve_prompts, eve_runner, story_review
from app.profile.story_review import StoryItem

TODAY = date(2026, 12, 21)


def _job(title: str, company: str, start: str, end: str, kind: str = "job") -> dict:
    return {
        "kind": kind,
        "title": title,
        "company": company,
        "start": start,
        "end": end,
    }


def _kinds(facts: list[dict[str, Any]]) -> list[str]:
    return [fact["kind"] for fact in facts]


# ---------------------------------------------------------------------------
# Timeline facts
# ---------------------------------------------------------------------------


def test_last_role_years_ago_is_found_against_today() -> None:
    facts = story_review.timeline_facts(
        [_job("Analyst", "Acme", "2018-03", "2021-06")], [], today=TODAY
    )
    assert _kinds(facts) == ["not_working_now"]
    assert "ended June 2021" in facts[0]["observation"]
    assert "about 6 years ago" in facts[0]["observation"]
    assert facts[0]["ask"] == "What have you been up to since Acme?"


def test_gap_after_graduation_before_the_first_role() -> None:
    facts = story_review.timeline_facts(
        [_job("Developer", "Beta", "2024-03", "present")],
        [{"credential": "B.Tech", "institution": "IIT", "year": "2022"}],
        today=TODAY,
    )
    assert _kinds(facts) == ["gap_after_education"]
    assert "Finished B.Tech in 2022" in facts[0]["observation"]
    assert "March 2024" in facts[0]["observation"]
    assert "before Beta" in facts[0]["ask"]


def test_gap_between_roles_mentions_a_degree_inside_it_once() -> None:
    facts = story_review.timeline_facts(
        [
            _job("Intern", "Acme", "2022-01", "2022-06", kind="internship"),
            _job("Developer", "Beta", "2024-03", "present"),
        ],
        [{"credential": "B.Tech", "year": "2022"}],
        today=TODAY,
    )
    assert _kinds(facts) == ["gap_between_roles"]
    assert "July 2022 to February 2024" in facts[0]["observation"]
    assert "B.Tech finished in 2022" in facts[0]["observation"]
    assert facts[0]["ask"] == "What were you up to between Acme and Beta?"


def test_overlap_and_short_role_are_found() -> None:
    facts = story_review.timeline_facts(
        [
            _job("Engineer", "Acme", "2019-01", "2023-12"),
            _job("Consultant", "Gamma", "2023-06", "2023-11"),
            _job("Engineer", "Delta", "2024-01", "present"),
        ],
        today=TODAY,
    )
    assert set(_kinds(facts)) == {"overlap", "short_role"}
    short = next(fact for fact in facts if fact["kind"] == "short_role")
    assert "Gamma" in short["ask"]


def test_continuous_history_has_no_facts() -> None:
    facts = story_review.timeline_facts(
        [
            _job("Engineer", "Acme", "2018-01", "2021-12"),
            _job("Senior Engineer", "Beta", "2022-01", "present"),
            _job("Mentor", "NGO", "2015-01", "2015-02", kind="volunteer_or_community"),
        ],
        [{"credential": "B.E.", "year": "2017"}],
        today=TODAY,
    )
    assert facts == []


def test_unknown_end_is_current_and_bare_years_are_never_short() -> None:
    facts = story_review.timeline_facts(
        [
            {
                "title": "Engineer",
                "company": "Acme",
                "start_date": "2019",
                "end_date": "2019",
            },
            {
                "title": "Lead",
                "company": "Beta",
                "start_date": "Jan 2020",
                "end_date": "",
            },
        ],
        today=TODAY,
    )
    assert facts == []


def test_degree_in_progress_or_this_year_is_not_a_gap() -> None:
    for year in ("2023 - pursuing", "2026", "2028"):
        assert (
            story_review.timeline_facts(
                [], [{"credential": "MBA", "year": year}], today=TODAY
            )
            == []
        )


def test_fresher_with_no_role_since_graduating() -> None:
    facts = story_review.timeline_facts(
        [], [{"degree": "B.Sc", "end_date": "2023"}], today=TODAY
    )
    assert _kinds(facts) == ["not_working_now"]
    assert "Finished B.Sc in 2023" in facts[0]["observation"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2021-06", (2021 * 12 + 6, True)),
        ("2021-06-15", (2021 * 12 + 6, True)),
        ("06/2021", (2021 * 12 + 6, True)),
        ("Jun 2021", (2021 * 12 + 6, True)),
        ("September, 2021", (2021 * 12 + 9, True)),
        ("2021", (2021 * 12 + 12, False)),
        ("Present", (2026 * 12 + 12, True)),
        ("", (None, False)),
        ("sometime", (None, False)),
    ],
)
def test_parse_month(value: str, expected: tuple[int | None, bool]) -> None:
    assert story_review.parse_month(value, is_end=True, today=TODAY) == expected


def test_candidate_timeline_falls_back_to_the_parsed_resume() -> None:
    candidate = {
        "parsed_resume_json": json.dumps(
            {
                "work_experience": [
                    {"company": "Acme", "start_date": "2018-01", "end_date": "2021-06"}
                ]
            }
        )
    }
    facts = story_review.candidate_timeline(candidate, None, today=TODAY)
    assert _kinds(facts) == ["not_working_now"]
    writer = {"display": {"experience": [_job("Lead", "Beta", "2020-01", "present")]}}
    assert story_review.candidate_timeline(candidate, writer, today=TODAY) == []


# ---------------------------------------------------------------------------
# Reviewer
# ---------------------------------------------------------------------------


def _fact(fact_id: str = "not_working_now:24258") -> dict[str, Any]:
    return {
        "id": fact_id,
        "kind": "not_working_now",
        "anchor": 1,
        "observation": "Code observation.",
        "ask": "Code ask?",
    }


def _item(**overrides: Any) -> StoryItem:
    values = {
        "id": "not_working_now:24258",
        "kind": "not_working_now",
        "observation": "Reviewer observation.",
        "ask": "Reviewer ask?",
        "status": "pending",
        "priority": 1,
    }
    return StoryItem(**{**values, **overrides})


def test_merge_keeps_every_fact_and_caps_own_items() -> None:
    own = [
        _item(id=f"own-{n}", kind="own", ask=f"Own {n}?", priority=2) for n in range(6)
    ]
    merged = story_review.merge_review(
        [_fact(), _fact("short_role:1:2")], [_item(status="answered"), *own]
    )
    assert merged[0]["status"] == "answered"
    assert merged[0]["ask"] == "Reviewer ask?"
    # The reviewer left this fact out: it stays open with the code's question.
    assert merged[1] == {
        "id": "short_role:1:2",
        "kind": "not_working_now",
        "observation": "Code observation.",
        "ask": "Code ask?",
        "status": "pending",
        "priority": 1,
    }
    assert [item["id"] for item in merged[2:]] == ["own-0", "own-1", "own-2", "own-3"]


def test_merge_ignores_a_fact_id_with_the_wrong_kind() -> None:
    merged = story_review.merge_review(
        [_fact()], [_item(kind="overlap", status="answered")]
    )
    assert merged[0]["status"] == "pending"
    assert merged[0]["ask"] == "Code ask?"


def test_prepared_questions_drop_answered_and_declined() -> None:
    facts = [_fact("a"), _fact("b"), _fact("c")]
    review = {
        "items": [
            {"id": "a", "kind": "not_working_now", "status": "answered"},
            {"id": "b", "kind": "not_working_now", "status": "declined"},
            {
                "id": "own-1",
                "kind": "own",
                "status": "pending",
                "observation": "Switched field.",
                "ask": "What drew you to sales?",
                "priority": 1,
            },
            {
                "id": "own-2",
                "kind": "own",
                "status": "answered",
                "observation": "x",
                "ask": "y?",
                "priority": 1,
            },
        ]
    }
    prepared = story_review.prepared_questions(facts, review)
    assert [item["id"] for item in prepared] == ["c", "own-1"]
    # An unseen fact uses the code's own wording until a review covers it.
    assert prepared[0]["ask"] == "Code ask?"


def test_prepared_questions_skip_what_was_already_asked_and_sort() -> None:
    facts = [_fact("a"), _fact("b")]
    review = {
        "items": [
            {
                "id": "a",
                "kind": "not_working_now",
                "status": "pending",
                "ask": "Later?",
                "priority": 3,
            }
        ]
    }
    prepared = story_review.prepared_questions(
        facts, review, skip=lambda ask: ask == "Code ask?"
    )
    assert [item["id"] for item in prepared] == ["a"]
    assert story_review.prepared_questions(facts, None)[0]["id"] == "a"


def test_prepared_notes_show_three_in_order() -> None:
    items = [
        {"observation": f"Obs {n}.", "ask": f"Ask {n}?", "priority": 1}
        for n in range(5)
    ]
    notes = story_review.format_prepared_notes(items)
    assert notes.startswith("Prepared questions")
    assert "- Obs 0. Ask: Ask 0?" in notes
    assert "Ask 2?" in notes and "Ask 3?" not in notes
    assert story_review.format_prepared_notes([]) == ""


class _Client:
    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        content = self.contents.pop(0)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop"
                )
            ]
        )


def _review_json(*items: dict[str, Any]) -> str:
    return json.dumps({"items": list(items)})


@pytest.mark.asyncio
async def test_run_story_review_merges_with_the_facts() -> None:
    client = _Client(
        [
            _review_json(
                {
                    "id": "not_working_now:24258",
                    "kind": "not_working_now",
                    "observation": "Out of work since Acme.",
                    "ask": "What have you been doing since Acme?",
                    "status": "pending",
                    "priority": 1,
                }
            )
        ]
    )
    inputs = {
        "TODAY": "2026-12-21",
        "RESUME": {"resume_text": "Analyst at Acme"},
        "TIMELINE_FACTS": [_fact()],
        "CHAT_TRANSCRIPT": "Eve: Hi",
    }
    result = await story_review.run_story_review(client, "m", inputs)
    assert result["items"][0]["ask"] == "What have you been doing since Acme?"
    call = client.calls[0]
    assert call["messages"][0]["content"] == eve_prompts.STORY_REVIEW_PROMPT
    assert call["response_format"] == story_review.STORY_REVIEW_SCHEMA
    message = call["messages"][1]["content"]
    assert "TODAY:\n2026-12-21" in message
    assert '"id": "not_working_now:24258"' in message
    assert "Analyst at Acme" in message


@pytest.mark.asyncio
async def test_run_story_review_retries_with_json_object_then_raises() -> None:
    client = _Client(["not json", _review_json()])
    result = await story_review.run_story_review(
        client, "m", {"TIMELINE_FACTS": [_fact()]}
    )
    assert result["items"][0]["status"] == "pending"
    assert client.calls[1]["response_format"] == {"type": "json_object"}

    with pytest.raises(ValueError):
        await story_review.run_story_review(_Client(["{}", "nope"]), "m", {})


# ---------------------------------------------------------------------------
# Chat notes and prompts
# ---------------------------------------------------------------------------


def test_system_notes_put_prepared_questions_first() -> None:
    notes = eve_context.build_system_notes(
        writer={}, analyst={}, prepared="Prepared questions (x):\n- A. Ask: B?"
    )
    assert notes.startswith("Prepared questions")


def test_chat_prompt_raises_every_prepared_question_without_digging() -> None:
    prompt = eve_prompts.CHAT_PROMPT
    assert "Raise every one of them over the conversation, one per message" in prompt
    assert "never dig for more" in prompt
    assert "that is usually the first of them" in prompt


def test_reviewer_prompt_keeps_privacy_and_trusts_code_dates() -> None:
    prompt = eve_prompts.STORY_REVIEW_PROMPT
    assert "never redo the date arithmetic" in prompt
    assert "Never guess a reason" in prompt
    assert "health, disability" in prompt


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _async_value(value: Any):
    async def _call(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _call


def _configure(monkeypatch, review: Any) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    candidate = {
        "raw_data": {},
        "parsed_resume_text": "Analyst at Acme 2018-2021",
        "parsed_resume_json": {
            "work_experience": [
                {"company": "Acme", "start_date": "2018-01", "end_date": "2021-06"}
            ]
        },
    }
    eve_runner.configure_dependencies(
        eve_runner.EveRunnerDependencies(
            session_factory=lambda: None,
            client=object(),
            model="model",
            get_candidate_row=_async_value(candidate),
            increment_matching_profile_revision=_async_value(None),
        )
    )

    async def failing_writer(*_args: Any) -> Any:
        raise ValueError("writer down")

    async def run_review(_client: Any, _model: str, inputs: dict[str, Any]) -> Any:
        seen["review_inputs"] = inputs
        if isinstance(review, BaseException):
            raise review
        return review

    async def save(_candidate_id: str, _seq: int, **kwargs: Any) -> bool:
        seen["saved"] = kwargs
        return False

    monkeypatch.setattr(
        eve_runner,
        "get_state",
        _async_value({"requested_seq": 2, "completed_seq": 1, "pending_edits": []}),
    )
    monkeypatch.setattr(eve_context, "load_voice_transcript", _async_value(""))
    monkeypatch.setattr(eve_context, "load_chat_history", _async_value(([], None)))
    monkeypatch.setattr(eve_runner.eve_ai, "run_analyst", _async_value({"analyst": {}}))
    monkeypatch.setattr(eve_runner.eve_ai, "run_writer", failing_writer)
    monkeypatch.setattr(eve_runner.story_review, "run_story_review", run_review)
    monkeypatch.setattr(eve_runner, "_save", save)
    return seen


@pytest.mark.asyncio
async def test_runner_reviews_the_new_resume_and_saves_the_review(monkeypatch) -> None:
    review = {"items": [{"id": "x", "status": "pending"}]}
    seen = _configure(monkeypatch, review)
    await eve_runner.run_latest("c1")
    assert seen["saved"]["story_review"] == review
    # No saved profile has absorbed this resume yet: its own dates are used.
    assert [fact["kind"] for fact in seen["review_inputs"]["TIMELINE_FACTS"]] == [
        "not_working_now"
    ]


@pytest.mark.asyncio
async def test_runner_keeps_the_last_review_when_the_reviewer_fails(
    monkeypatch,
) -> None:
    seen = _configure(monkeypatch, ValueError("reviewer down"))
    await eve_runner.run_latest("c1")
    assert seen["saved"]["story_review"] is None
    assert seen["saved"]["error"] == "writer: ValueError"


# ---------------------------------------------------------------------------
# Chat context
# ---------------------------------------------------------------------------


def test_chat_story_notes_show_the_gap_until_eve_has_asked_it() -> None:
    from app.chat import eve_v3

    writer = {
        "display": {
            "experience": [_job("Analyst", "Acme", "2018-03", "2021-06")],
            "education": [],
        }
    }
    known = eve_v3.KnownFacts.build(writer, {}, {})
    notes = eve_v3.story_notes({}, writer, None, known=known, asked_before=[])
    assert notes.startswith("Prepared questions")
    assert "What have you been up to since Acme?" in notes

    asked = eve_v3.story_notes(
        {},
        writer,
        None,
        known=known,
        asked_before=["What have you been up to since leaving Acme?"],
    )
    assert asked == ""
