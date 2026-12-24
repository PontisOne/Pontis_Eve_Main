"""Eve asks only what the resume, the call and the chat do not already say."""

from __future__ import annotations

from app.chat import eve_v3
from app.profile import eve_context, eve_prompts

_WRITER = {
    "display": {
        "experience": [
            {
                "title": "Founder & CEO",
                "company": "Viral Bug",
                "scope": "Ran a 12-person digital marketing agency for 45 clients.",
                "bullets": [{"text": "Led Meta Ads and Google Ads strategy."}],
            }
        ]
    }
}


def _meter(*questions: str) -> dict:
    return {
        "ninety_percent_guidance": {
            "items": [
                {"question": question, "topic_id": "x", "points": 10 - index}
                for index, question in enumerate(questions)
            ]
        }
    }


def test_resume_answers_work_details_but_not_search_details() -> None:
    for detail in (
        "how and where they used their key skills",
        "which skills they used in their recent work",
        "what they own in their most recent role",
        "two or three things they did in their most recent role",
        "a short summary of their background",
    ):
        assert eve_context.resume_answers(detail, _WRITER), detail
    for detail in (
        "one result from their most recent role, with a rough number",
        "the job titles or kinds of role they want next",
        "whether they want remote, hybrid or on-site work",
        "the pay they are looking for",
        "why they are looking now and what they want next",
    ):
        assert not eve_context.resume_answers(detail, _WRITER), detail


def test_with_no_described_work_the_skill_question_is_still_asked() -> None:
    assert not eve_context.resume_answers(
        "how and where they used their key skills", {"display": {"experience": []}}
    )


def test_missing_detail_skips_what_the_resume_shows() -> None:
    notes = eve_context.build_system_notes(
        writer=_WRITER,
        analyst={},
        meter=_meter(
            "how and where they used their key skills",
            "whether they want remote, hybrid or on-site work",
        ),
    )
    assert "Missing detail: whether they want remote, hybrid or on-site work" in notes
    assert "used their key skills" not in notes


def test_skill_mapping_open_question_is_dropped_when_the_resume_shows_it() -> None:
    writer = {
        **_WRITER,
        "to_confirm": [
            {"kind": "skill_mapping", "ask": "which tools they used for SEO"},
            {"kind": "date_unclear", "ask": "when the Hire Engine role ended"},
        ],
    }
    assert eve_context.open_questions(writer) == "when the Hire Engine role ended"


def test_prompts_ask_only_what_is_missing() -> None:
    assert "Ask only what is missing" in eve_prompts.CHAT_PROMPT
    assert "not already in the resume" in eve_prompts.ANALYST_PROMPT
    assert "never check them against their resume dates" in eve_v3.SEARCH_PLAN


def test_never_asking_again_is_the_first_rule_and_the_past_is_not_judged() -> None:
    chat = eve_prompts.CHAT_PROMPT
    first = chat.index("# The first rule: never ask what you already know")
    assert first < chat.index("# Personality") < chat.index("## Questions")
    assert "take their word" in chat
    assert "the call recording left unclear" in chat
    assert "While they are upset, ask no question at all" in chat
    assert "Never ask them to justify it." in chat
    assert "cannot share it is also an answer" in eve_prompts.STORY_REVIEW_PROMPT
    # What her memory needs from the planner must stay in its prompt.
    for needed in ("quote:", "personal:", "facts:", "unclear", "EVE_MEMORY"):
        assert needed in eve_prompts.STORY_REVIEW_PROMPT
