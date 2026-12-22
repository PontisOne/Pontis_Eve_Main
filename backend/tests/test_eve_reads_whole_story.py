"""Eve works things out from the whole story instead of only following notes."""

from __future__ import annotations

from app.chat import eve_v3
from app.profile import eve_prompts


def _rendered() -> str:
    return eve_prompts.render_chat_prompt(
        current_date="Monday, December 21, 2026",
        candidate_name="Test",
        resume_text="Analyst, Acme, 2018-03 to 2021-06",
        voice_transcript="",
        profile_summary="",
        target_titles="",
        strength="40",
        label="Getting there",
        system_notes="Missing detail: roles they want",
    )


def test_chat_prompt_asks_eve_to_read_the_story_herself() -> None:
    prompt = eve_prompts.CHAT_PROMPT
    assert "## Reading their story" in prompt
    assert "Work things out for yourself." in prompt
    # Dates are worked out by code; the notes are not the whole picture.
    assert "Dates are already worked out for you" in prompt
    assert "They are not the whole picture" in prompt
    # Privacy and accuracy still hold for what she notices.
    assert "never about personal reasons or circumstances" in prompt
    assert "never state it as fact" in prompt


def test_story_reading_comes_before_the_today_context_it_uses() -> None:
    rendered = _rendered()
    assert "Today is Monday, December 21, 2026." in rendered
    assert rendered.index("Today is") < rendered.index("## Reading their story")


def test_first_message_and_plan_allow_her_own_findings() -> None:
    assert "something you noticed yourself" in eve_prompts.CHAT_PROMPT
    # Her own findings never include date arithmetic.
    assert "never work them out yourself" in eve_v3.SEARCH_PLAN
