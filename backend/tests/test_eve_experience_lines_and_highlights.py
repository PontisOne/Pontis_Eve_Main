"""Experience lines survive rebuilds; a chat edit highlights only what changed."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.profile import commands, eve_context, eve_runner, role_evidence
from app.profile.command_planner import PLANNER_PROMPT
from app.profile.command_service import CommandOutcome
from tests.test_eve_experience_freeze import _absorbed, _previous_writer
from tests.test_profile_commands import _payload
from tests.test_profile_resume_voice_experience import (
    _configure_runner,
    _writer,
    _writer_role,
)

# ---------------------------------------------------------------------------
# The resume fingerprint ignores chat edits
# ---------------------------------------------------------------------------


def _fingerprint(candidate: dict[str, Any]) -> str:
    return role_evidence.voice_fingerprint(eve_context.resume_identity_text(candidate))


def test_chat_edit_to_the_parsed_resume_keeps_the_same_resume() -> None:
    candidate: dict[str, Any] = {
        "parsed_resume_json": {
            "name": "Asha",
            "summary": "Backend engineer.",
            "work_experience": [{"company": "Acme", "start_date": "2021-03"}],
            "skills": ["Python"],
        },
        "raw_data": {"original_resume_storage_key": "resumes/asha-1.pdf"},
    }
    before = _fingerprint(candidate)
    edited = copy.deepcopy(candidate)
    edited["parsed_resume_json"]["work_experience"][0]["start_date"] = "2021-06"
    edited["parsed_resume_json"]["skills"].append("Kafka")

    assert _fingerprint(edited) == before


def test_a_new_uploaded_file_is_a_new_resume() -> None:
    candidate = {
        "parsed_resume_json": {"name": "Asha"},
        "raw_data": {"original_resume_storage_key": "resumes/asha-1.pdf"},
    }
    replaced = copy.deepcopy(candidate)
    replaced["raw_data"]["original_resume_storage_key"] = "resumes/asha-2.pdf"

    assert _fingerprint(replaced) != _fingerprint(candidate)


def test_resume_text_wins_when_there_is_one() -> None:
    candidate = {"parsed_resume_text": "  Asha resume  ", "parsed_resume_json": {}}
    assert eve_context.resume_identity_text(candidate) == "Asha resume"


@pytest.mark.asyncio
async def test_chat_edit_to_the_parsed_resume_does_not_rebuild_lines(
    monkeypatch,
) -> None:
    candidate = _absorbed()
    candidate["raw_data"]["eve_ai"]["writer_resume_fingerprint"] = _fingerprint(
        candidate
    )
    # A chat start-date edit lands in parsed_resume_json too.
    candidate["parsed_resume_json"]["work_experience"][0]["start_date"] = "2019-01"
    rebuilt = _writer(_writer_role(start="2022-01", scope="Reworded.", bullets=[]))
    seen = _configure_runner(monkeypatch, candidate, [rebuilt])

    await eve_runner.run_latest("c1")

    assert (
        seen["saved"]["writer"]["display"]["experience"]
        == _previous_writer()["display"]["experience"]
    )


# ---------------------------------------------------------------------------
# A rebuild never wipes a role's lines
# ---------------------------------------------------------------------------


def _empty_role(**overrides: Any) -> dict[str, Any]:
    return _writer_role(start="2022-01", scope=None, bullets=[], **overrides)


def test_rebuild_that_empties_a_role_keeps_its_lines() -> None:
    writer = _writer(_empty_role())

    restored = eve_runner.keep_role_lines(writer, _previous_writer())

    role = writer["display"]["experience"][0]
    previous = _previous_writer()["display"]["experience"][0]
    assert role["scope"] == previous["scope"]
    assert role["bullets"] == previous["bullets"]
    assert restored == ["Software Engineer at Acme Technologies Pvt Ltd"]


def test_rebuild_that_rewords_a_role_is_kept() -> None:
    writer = _writer(
        _writer_role(
            start="2022-01",
            scope="Billing platform work, from the resume and the call.",
            bullets=[{"text": "Moved billing to Kubernetes.", "number_status": "none"}],
        )
    )
    expected = copy.deepcopy(writer)

    assert eve_runner.keep_role_lines(writer, _previous_writer()) == []
    assert writer == expected


def test_renamed_title_still_finds_the_role_by_company() -> None:
    writer = _writer(_empty_role(title="Senior Software Engineer"))

    assert eve_runner.keep_role_lines(writer, _previous_writer())
    assert writer["display"]["experience"][0]["bullets"]


def test_a_new_role_without_lines_stays_empty() -> None:
    writer = _writer(_empty_role(company="Pontis", title="Lead"))

    assert eve_runner.keep_role_lines(writer, _previous_writer()) == []
    assert writer["display"]["experience"][0]["bullets"] == []


@pytest.mark.asyncio
async def test_new_resume_rebuild_keeps_lines_the_writer_dropped(monkeypatch) -> None:
    candidate = _absorbed(writer_resume_fingerprint="older-resume")
    seen = _configure_runner(monkeypatch, candidate, [_writer(_empty_role())])

    await eve_runner.run_latest("c1")

    role = seen["saved"]["writer"]["display"]["experience"][0]
    assert role["bullets"] == _previous_writer()["display"]["experience"][0]["bullets"]


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({}, None),
        ({"new_voice_call": True}, "new voice call"),
        ({"saved_resume_fingerprint": "old"}, "new resume"),
        (
            {"edits": [{"changes": {"work_experience": []}}]},
            "manual experience edit",
        ),
    ],
)
def test_rebuild_reasons(kwargs: dict[str, Any], reason: str | None) -> None:
    arguments = {
        "new_voice_call": False,
        "resume_fingerprint": "same",
        "saved_resume_fingerprint": "",
        "edits": [],
        **kwargs,
    }
    assert (
        eve_runner.experience_rebuild_reason(_previous_writer(), **arguments) == reason
    )


def test_first_profile_rebuild_reason() -> None:
    assert (
        eve_runner.experience_rebuild_reason(
            {},
            new_voice_call=False,
            resume_fingerprint="",
            saved_resume_fingerprint="",
            edits=[],
        )
        == "first profile"
    )


# ---------------------------------------------------------------------------
# Highlights point at exactly what changed
# ---------------------------------------------------------------------------


def _change(planned: dict[str, Any]) -> dict[str, Any]:
    return commands.resolve(planned, commands.build_view(_payload())).change


def test_start_date_edit_targets_that_roles_dates() -> None:
    change = _change(
        {
            "op": "set_role_field",
            "role_id": "exp-0",
            "field": "start",
            "value": "2021-06",
        }
    )

    assert change["section"] == commands.EXPERIENCE_SECTION
    assert change["highlight"] is None
    assert change["target"] == {
        "company": "Viral Bug",
        "title": "Backend Engineer",
        "field": "start",
    }


def test_title_edit_targets_the_role_by_its_new_title() -> None:
    change = _change(
        {"op": "set_role_field", "role_id": "exp-0", "field": "title", "value": "Lead"}
    )

    assert change["highlight"] == "Lead"
    assert change["target"] == {
        "company": "Viral Bug",
        "title": "Lead",
        "field": "title",
    }


def test_added_line_targets_its_role() -> None:
    change = _change({"op": "add_line", "role_id": "exp-1", "text": "Wrote docs."})

    assert change["highlight"] == "Wrote docs."
    assert change["target"]["company"] == "TCS"
    assert change["target"]["field"] == "line"


def test_rename_lists_only_the_sections_it_changes() -> None:
    change = _change({"op": "replace_text", "find": "TCS", "replace": "Infosys"})

    assert change["sections"] == [commands.EXPERIENCE_SECTION]


def test_rename_in_summary_and_experience_lists_both() -> None:
    change = _change({"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"})

    assert change["sections"] == ["profile-summary", commands.EXPERIENCE_SECTION]


def test_public_outcome_uses_the_rename_sections() -> None:
    change = _change({"op": "replace_text", "find": "TCS", "replace": "Infosys"})

    public = CommandOutcome(status="applied", changes=[change]).public()

    assert public["sections"] == [commands.EXPERIENCE_SECTION]


def test_change_without_known_sections_still_marks_the_likely_ones() -> None:
    public = CommandOutcome(
        status="applied", changes=[{"section": None, "label": "Undone"}]
    ).public()

    assert public["sections"] == [
        commands.EXPERIENCE_SECTION,
        "profile-summary",
        commands.EDUCATION_SECTION,
    ]


def test_planner_tells_joining_a_role_from_availability() -> None:
    assert "A joining date for a role already in PROFILE" in PLANNER_PROMPT
    assert "set_role_field with field start on that role, never availability" in (
        PLANNER_PROMPT
    )
    assert "Do you mean when you joined" in PLANNER_PROMPT
    assert "notice period or start date" not in PLANNER_PROMPT
