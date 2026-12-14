"""Experience is built from the resume and the voice call together.

The resume gives each role its title, company and period; the call adds what
the person did. Lines stay short, and chat edits are applied afterwards.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from app.profile import eve_ai, eve_context, eve_runner, role_evidence

RESUME_ROLES = [
    {
        "title": "Software Engineer",
        "company": "Acme Technologies Pvt Ltd",
        "start_date": "Jan 2022",
        "end_date": "Present",
        "description": "Built REST APIs in Python. Maintained the billing service.",
    },
    {
        "title": "Intern",
        "company": "Globex",
        "start_date": "06/2021",
        "end_date": "12/2021",
        "description": "Wrote unit tests.",
    },
]
CALL_ROLES = [
    {
        "title": "Software Engineer",
        "company": "Acme Technologies",
        "start_date": "March 2022",
        "end_date": "Present",
        "description": (
            "Migrated the billing service to Kubernetes. Led a team of four engineers."
        ),
    },
    {
        "title": "Freelance Developer",
        "company": "Self-employed",
        "start_date": "2020",
        "end_date": "2021",
        "description": "Built Shopify stores for local shops.",
    },
]


def _candidate(**raw: Any) -> dict[str, Any]:
    return {
        "id": "c1",
        "parsed_resume_json": {"work_experience": copy.deepcopy(RESUME_ROLES)},
        "work_experience": [],
        "raw_data": {
            "voice_intake_summary": {"work_experience": copy.deepcopy(CALL_ROLES)},
            **raw,
        },
    }


def _writer_role(**overrides: Any) -> dict[str, Any]:
    role = {
        "kind": "job",
        "title": "Software Engineer",
        "equivalent_titles": [],
        "company": "Acme Technologies Pvt Ltd",
        "start": "2022-03",
        "end": "present",
        "location": None,
        "industry": None,
        "scope": "Backend engineering for billing systems.",
        "bullets": [{"text": "Built REST APIs in Python.", "number_status": "none"}],
        "skills_used": [],
        "counts_toward_experience": "yes",
    }
    role.update(overrides)
    return role


def _writer(*roles: dict[str, Any]) -> dict[str, Any]:
    return {
        "display": {"experience": list(roles), "certifications": []},
        "filters": {},
        "semantic_documents": [],
        "to_confirm": [],
        "change_summary": [],
    }


# ---------------------------------------------------------------------------
# Role evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Jan 2022", "2022-01"),
        ("September, 2019", "2019-09"),
        ("06/2021", "2021-06"),
        ("2021-6", "2021-06"),
        ("2020", "2020"),
        ("Present", "present"),
        ("till date", "present"),
        ("", None),
        ("sometime", None),
    ],
)
def test_resume_periods_are_normalised_for_the_writer(value, expected) -> None:
    assert role_evidence.normalize_period(value) == expected


def test_call_points_join_the_matching_resume_role_with_resume_dates() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())

    acme = evidence[0]
    assert acme["source"] == "resume"
    assert (acme["start"], acme["end"]) == ("2022-01", "present")
    assert acme["resume_points"] == [
        "Built REST APIs in Python.",
        "Maintained the billing service.",
    ]
    assert acme["call_points"] == [
        "Migrated the billing service to Kubernetes.",
        "Led a team of four engineers.",
    ]
    assert evidence[1]["company"] == "Globex"
    assert evidence[1]["call_points"] == []
    # A job described only on the call is listed after the resume roles.
    assert evidence[2]["source"] == "call"
    assert evidence[2]["company"] == "Self-employed"


def test_role_evidence_text_labels_each_source() -> None:
    text = role_evidence.format_role_evidence(
        role_evidence.build_role_evidence(_candidate())
    )
    assert (
        "Role 1 (resume): Software Engineer | Acme Technologies Pvt Ltd | "
        "2022-01 to present"
    ) in text
    assert "- Resume: Built REST APIs in Python." in text
    assert "- Call: Led a team of four engineers." in text
    assert "Role 3 (call): Freelance Developer | Self-employed" in text


def test_falls_back_to_saved_work_experience_without_a_parsed_resume() -> None:
    candidate = _candidate()
    candidate["parsed_resume_json"] = None
    candidate["work_experience"] = copy.deepcopy(RESUME_ROLES)
    evidence = role_evidence.build_role_evidence(candidate)
    assert [item["company"] for item in evidence[:2]] == [
        "Acme Technologies Pvt Ltd",
        "Globex",
    ]


def test_resume_periods_replace_dates_taken_from_the_call() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    writer = _writer(_writer_role(start="2022-03"))
    changed = role_evidence.enforce_resume_periods(writer, evidence)
    role = writer["display"]["experience"][0]
    assert (role["start"], role["end"]) == ("2022-01", "present")
    assert changed == ["Acme Technologies Pvt Ltd"]


def test_call_only_role_keeps_its_own_dates() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    freelance = _writer_role(
        title="Freelance Developer", company="Self-employed", start="2020", end="2021"
    )
    writer = _writer(freelance)
    assert role_evidence.enforce_resume_periods(writer, evidence) == []
    assert writer["display"]["experience"][0]["start"] == "2020"


def test_role_without_call_details_is_reported() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    assert role_evidence.roles_missing_call_details(
        _writer(_writer_role()), evidence
    ) == ["Software Engineer at Acme Technologies Pvt Ltd"]


def test_role_that_carries_a_call_detail_is_covered() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    role = _writer_role(
        bullets=[
            {"text": "Built REST APIs in Python.", "number_status": "none"},
            {"text": "Migrated billing to Kubernetes.", "number_status": "none"},
        ]
    )
    assert role_evidence.roles_missing_call_details(_writer(role), evidence) == []


# ---------------------------------------------------------------------------
# Writer message and concise experience lines
# ---------------------------------------------------------------------------


def test_writer_message_adds_call_sections_before_new_messages() -> None:
    message = eve_ai.format_writer_message(
        {
            "RESUME": {"resume_text": "Resume"},
            "NEW_MESSAGES": [{"role": "user", "content": "hi"}],
            "NEW_VOICE_CALL": True,
            "ROLE_EVIDENCE": "Role 1 (resume): A | B | 2022-01 to present",
            "WRITER_FEEDBACK": "Add call details.",
        }
    )
    assert message.index("NEW_VOICE_CALL:") < message.index("ROLE_EVIDENCE:")
    assert message.index("ROLE_EVIDENCE:") < message.index("WRITER_FEEDBACK:")
    assert message.endswith("NEW_MESSAGES:\nhi")


def test_writer_message_omits_empty_call_sections() -> None:
    message = eve_ai.format_writer_message(
        {"RESUME": {"resume_text": "Resume"}, "NEW_VOICE_CALL": False}
    )
    for section in ("NEW_VOICE_CALL", "ROLE_EVIDENCE", "WRITER_FEEDBACK"):
        assert section not in message


def test_prompt_builds_experience_from_resume_and_call() -> None:
    prompt = eve_ai.WRITER_PROMPT
    assert "3a. A new voice call is new input." in prompt
    assert (
        "an explicit chat correction wins over both the resume and the call" in prompt
    )
    assert "10b. Periods come from the resume." in prompt
    assert "at least one line of that role must carry it" in prompt


def test_paragraph_bullets_become_one_short_line_and_are_capped() -> None:
    paragraph = (
        "Designed and shipped the payments reconciliation pipeline. "
        "It handled millions of rows every night and was owned end to end "
        "by a small team that also supported finance operations directly."
    )
    role = _writer_role(
        scope=paragraph,
        bullets=[
            {"text": paragraph, "number_status": "none"},
            {"text": "Cut deploy time with CI.", "number_status": "none"},
            {"text": "Mentored two interns.", "number_status": "none"},
            {"text": "Wrote runbooks.", "number_status": "none"},
        ],
    )
    eve_ai._sanitize_experience_writing([role])
    assert role["scope"] == "Designed and shipped the payments reconciliation pipeline."
    # The first bullet repeats the scope once shortened, so it is dropped.
    assert [bullet["text"] for bullet in role["bullets"]] == [
        "Cut deploy time with CI.",
        "Mentored two interns.",
        "Wrote runbooks.",
    ]


def test_long_single_sentence_is_cut_at_a_clause_break() -> None:
    sentence = (
        "Built internal tooling for the support organisation using Python and "
        "FastAPI, which reduced manual ticket triage for agents across three "
        "regions and several product lines that previously relied on shared "
        "email inboxes and spreadsheets"
    )
    assert len(sentence.split()) > eve_ai.MAX_EXPERIENCE_LINE_WORDS
    line = eve_ai._concise_line(sentence)
    assert line == (
        "Built internal tooling for the support organisation using Python and FastAPI."
    )


def test_short_lines_are_left_alone() -> None:
    assert eve_ai._concise_line("Built REST APIs.") == "Built REST APIs."
    assert eve_ai._concise_line(None) is None


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _async_value(value: Any):
    async def _call(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _call


def _configure_runner(
    monkeypatch, candidate: dict[str, Any], writers: list[dict[str, Any]]
) -> dict[str, Any]:
    seen: dict[str, Any] = {"writer_inputs": [], "saved": None}
    eve_runner.configure_dependencies(
        eve_runner.EveRunnerDependencies(
            session_factory=lambda: None,
            client=object(),
            model="model",
            get_candidate_row=_async_value(candidate),
            increment_matching_profile_revision=_async_value(None),
        )
    )
    responses = iter(writers)

    async def run_writer(_client, _model, inputs):
        seen["writer_inputs"].append(inputs)
        return copy.deepcopy(next(responses))

    async def save(candidate_id, seq, **kwargs):
        seen["saved"] = kwargs
        return True

    monkeypatch.setattr(
        eve_runner,
        "get_state",
        _async_value({"requested_seq": 2, "completed_seq": 1, "pending_edits": []}),
    )
    monkeypatch.setattr(
        eve_context,
        "load_voice_transcript",
        _async_value(
            "Eve: Tell me about Acme.\nCaller: I moved billing to Kubernetes."
        ),
    )
    monkeypatch.setattr(eve_context, "load_chat_history", _async_value(([], None)))
    monkeypatch.setattr(eve_runner.eve_ai, "run_analyst", _async_value({"analyst": {}}))
    monkeypatch.setattr(eve_runner.eve_ai, "run_writer", run_writer)
    monkeypatch.setattr(eve_runner, "_save", save)
    return seen


@pytest.mark.asyncio
async def test_new_call_rebuilds_experience_and_retries_when_call_is_ignored(
    monkeypatch,
) -> None:
    ignored = _writer(_writer_role())
    combined = _writer(
        _writer_role(
            start="2022-03",
            bullets=[
                {"text": "Built REST APIs in Python.", "number_status": "none"},
                {"text": "Migrated billing to Kubernetes.", "number_status": "none"},
            ],
        )
    )
    seen = _configure_runner(monkeypatch, _candidate(), [ignored, combined])

    await eve_runner.run_latest("c1")

    first, retry = seen["writer_inputs"]
    assert first["NEW_VOICE_CALL"] is True
    assert "- Call: Led a team of four engineers." in first["ROLE_EVIDENCE"]
    assert "WRITER_FEEDBACK" not in first
    assert "Software Engineer at Acme Technologies Pvt Ltd" in retry["WRITER_FEEDBACK"]

    saved = seen["saved"]
    role = saved["writer"]["display"]["experience"][0]
    assert role["start"] == "2022-01"  # the resume period, not the call's
    assert "Migrated billing to Kubernetes." in [b["text"] for b in role["bullets"]]
    assert saved["voice_fingerprint"] == role_evidence.voice_fingerprint(
        "Eve: Tell me about Acme.\nCaller: I moved billing to Kubernetes."
    )


@pytest.mark.asyncio
async def test_call_already_absorbed_is_not_treated_as_new(monkeypatch) -> None:
    fingerprint = role_evidence.voice_fingerprint(
        "Eve: Tell me about Acme.\nCaller: I moved billing to Kubernetes."
    )
    candidate = _candidate(eve_ai={"writer_voice_fingerprint": fingerprint})
    seen = _configure_runner(monkeypatch, candidate, [_writer(_writer_role())])

    await eve_runner.run_latest("c1")

    (inputs,) = seen["writer_inputs"]
    assert inputs["NEW_VOICE_CALL"] is False
    # Dates are still held to the resume on every run.
    assert seen["saved"]["writer"]["display"]["experience"][0]["start"] == "2022-01"


@pytest.mark.asyncio
async def test_failed_retry_keeps_the_first_writer_result(monkeypatch) -> None:
    seen = _configure_runner(monkeypatch, _candidate(), [_writer(_writer_role())])

    calls = {"count": 0}
    original = eve_runner.eve_ai.run_writer

    async def flaky(client, model, inputs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("provider down")
        return await original(client, model, inputs)

    monkeypatch.setattr(eve_runner.eve_ai, "run_writer", flaky)

    await eve_runner.run_latest("c1")

    assert calls["count"] == 2
    role = seen["saved"]["writer"]["display"]["experience"][0]
    assert role["start"] == "2022-01"
    # The call is never lost: its first new point is added as a bullet.
    assert [b["text"] for b in role["bullets"]] == [
        "Built REST APIs in Python.",
        "Migrated the billing service to Kubernetes.",
    ]


def test_missing_call_point_is_added_as_a_short_bullet() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    writer = _writer(_writer_role())
    filled = role_evidence.add_missing_call_points(writer, evidence)
    assert filled == ["Software Engineer at Acme Technologies Pvt Ltd"]
    bullets = writer["display"]["experience"][0]["bullets"]
    assert bullets[-1] == {
        "text": "Migrated the billing service to Kubernetes.",
        "number_status": "none",
    }


def test_full_role_swaps_its_last_bullet_for_the_call_point() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    bullets = [{"text": f"Resume line {n}.", "number_status": "none"} for n in range(3)]
    writer = _writer(_writer_role(bullets=bullets))
    role_evidence.add_missing_call_points(writer, evidence, max_bullets=3)
    texts = [b["text"] for b in writer["display"]["experience"][0]["bullets"]]
    assert texts == [
        "Resume line 0.",
        "Resume line 1.",
        "Migrated the billing service to Kubernetes.",
    ]


def test_role_already_carrying_the_call_is_left_alone() -> None:
    evidence = role_evidence.build_role_evidence(_candidate())
    role = _writer_role(
        bullets=[{"text": "Led four engineers.", "number_status": "none"}]
    )
    writer = _writer(role)
    assert role_evidence.add_missing_call_points(writer, evidence) == []
    assert len(writer["display"]["experience"][0]["bullets"]) == 1


# ---------------------------------------------------------------------------
# Dashboard fallback
# ---------------------------------------------------------------------------


def test_legacy_description_fallback_is_short_lines() -> None:
    from app.profile.projection import _legacy_role_description

    legacy = [
        {
            "title": "Engineer",
            "company": "Acme",
            "description": (
                "Built APIs. Wrote tests for payments. Deployed to AWS. "
                "Mentored juniors on code review. Ran the on-call rotation."
            ),
        }
    ]
    text = _legacy_role_description({"title": "Engineer", "company": "Acme"}, legacy)
    assert text.split("\n") == [
        "Built APIs.",
        "Wrote tests for payments.",
        "Deployed to AWS.",
        "Mentored juniors on code review.",
    ]
