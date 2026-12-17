"""Requests only the app can do: Eve says so kindly and names the place."""

from __future__ import annotations

import json

import pytest

from app.chat import eve_v3
from app.profile import command_planner, command_service, edit_limits


@pytest.mark.parametrize(
    ("message", "place"),
    [
        ("Turf off the open to opportunities", edit_limits.OPEN_TO_OPPORTUNITIES),
        ("turn on open to opportunities", edit_limits.OPEN_TO_OPPORTUNITIES),
        ("I'm not open to opportunities right now", edit_limits.OPEN_TO_OPPORTUNITIES),
        ("change my photo", edit_limits.PHOTO),
        ("delete my resume", edit_limits.RESUME_FILE),
        ("upload my certificate", edit_limits.CERTIFICATE_FILE),
        ("track the Acme job", edit_limits.JOB_ACTIONS),
        ("apply to the Zeta role", edit_limits.JOB_ACTIONS),
        ("cancel my subscription", edit_limits.BILLING),
        ("log out", edit_limits.ACCOUNT),
        ("delete my account", edit_limits.ACCOUNT),
    ],
)
def test_app_only_requests_name_the_place(message: str, place: str) -> None:
    assert edit_limits.unsupported(message) == place


@pytest.mark.parametrize(
    "message",
    [
        "I'm open to work in Pune",
        "I want to apply for a role in sales",
        "replace my resume summary",
        "remove the AWS certification",
        "remove Excel from my skills",
        "add Python to skills",
        "Where is Documents tab",
        "how do I upload my resume",
        "",
    ],
)
def test_profile_edits_and_questions_are_not_blocked(message: str) -> None:
    assert edit_limits.unsupported(message) is None


@pytest.mark.asyncio
async def test_app_only_request_skips_the_planner() -> None:
    async def never(*_args, **_kwargs):
        raise AssertionError("no model call, no profile read")

    outcome = await command_service.execute_chat_commands(
        "c1",
        "Turf off the open to opportunities",
        [],
        complete_json=never,
        get_profile_payload=never,
        session_factory=never,
        increment_matching_profile_revision=never,
    )
    assert outcome.status == "unsupported"
    assert outcome.clarification == edit_limits.OPEN_TO_OPPORTUNITIES
    assert not outcome.applied


def test_planner_accepts_unsupported_and_knows_switches_are_not_personal() -> None:
    parsed = command_planner._parse(
        json.dumps({"intent": "unsupported", "operations": []})
    )
    assert parsed["intent"] == "unsupported" and parsed["operations"] == []
    assert "a switch, a setting or a job is never personal information" in (
        command_planner.PLANNER_PROMPT
    )
    assert 'return intent "unsupported"' in command_planner.PLANNER_PROMPT


@pytest.mark.asyncio
async def test_planner_unsupported_becomes_the_same_outcome(monkeypatch) -> None:
    async def plan(*_args, **_kwargs):
        return {
            "intent": "unsupported",
            "operations": [],
            "invalid_operations": 0,
            "clarification": None,
            "refusal": None,
            "undo_ids": [],
        }

    async def payload(_candidate_id):
        return {}

    async def no_overrides(*_args):
        return []

    monkeypatch.setattr(command_planner, "plan", plan)
    monkeypatch.setattr(command_service, "load_overrides", no_overrides)
    outcome = await command_service.execute_chat_commands(
        "c1",
        "make my profile glow",
        [],
        complete_json=None,
        get_profile_payload=payload,
        session_factory=object,
        increment_matching_profile_revision=None,
    )
    assert outcome.status == "unsupported" and outcome.clarification is None


def test_eve_is_told_to_say_where_without_refusing() -> None:
    note = eve_v3.profile_command_note(
        command_service.CommandOutcome(
            status="unsupported", clarification=edit_limits.OPEN_TO_OPPORTUNITIES
        )
    )
    assert note.startswith("\nCANNOT BE DONE IN CHAT.")
    assert edit_limits.OPEN_TO_OPPORTUNITIES in note
    assert "do not mention fairness or privacy" in note
    assert "do not ask which profile field to change" in note
    general = eve_v3.profile_command_note(
        command_service.CommandOutcome(status="unsupported")
    )
    assert "use the app guide" in general and "say so plainly" in general


def test_no_change_question_on_top_of_an_unsupported_request() -> None:
    assert "unsupported" in eve_v3._BUSY_OUTCOMES
