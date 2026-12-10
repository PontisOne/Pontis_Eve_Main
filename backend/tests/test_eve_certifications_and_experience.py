"""Regression tests: chat certifications reach the profile, roles keep their
descriptions, and Eve does not re-ask the question the candidate just answered."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import eve_ai, eve_context, eve_prompts
from tests.test_eve_ai_contracts import _valid_writer_payload


def _writer_with(**display_changes) -> dict:
    payload = _valid_writer_payload()
    payload["display"].update(display_changes)
    return payload


# ---------------------------------------------------------------------------
# Writer contract
# ---------------------------------------------------------------------------


def test_writer_schema_requires_certifications() -> None:
    schema: Any = eve_ai.WRITER_SCHEMA
    filters = schema["json_schema"]["schema"]["properties"]["filters"]
    assert filters["properties"]["willing_to_relocate"] == {
        "type": ["boolean", "null"]
    }
    display = schema["json_schema"]["schema"]["properties"]["display"]
    assert "certifications" in display["required"]
    item = display["properties"]["certifications"]["items"]
    assert set(item["required"]) == {"name", "issuer", "year", "source"}


def test_writer_accepts_certifications() -> None:
    payload = _writer_with(
        certifications=[
            {
                "name": "AWS Certification",
                "issuer": None,
                "year": None,
                "source": "candidate",
            }
        ]
    )
    result = eve_ai._validate_writer_shape(payload)
    assert result["display"]["certifications"][0]["name"] == "AWS Certification"


def test_writer_without_certifications_key_is_still_valid() -> None:
    payload = _valid_writer_payload()
    payload["display"].pop("certifications", None)
    result = eve_ai._validate_writer_shape(payload)
    assert result["display"]["certifications"] == []


@pytest.mark.parametrize(
    ("bad", "expected"),
    [
        ("AWS", [{"name": "AWS", "issuer": None, "year": None, "source": "candidate"}]),
        (
            [{"name": "AWS", "issuer": None, "year": None, "source": "guess"}],
            [{"name": "AWS", "issuer": None, "year": None, "source": "candidate"}],
        ),
        (
            [{"name": "AWS", "issuer": None, "source": "candidate"}],
            [{"name": "AWS", "issuer": None, "year": None, "source": "candidate"}],
        ),
        ([{"name": None, "issuer": None, "year": None, "source": "candidate"}], []),
        (
            [
                "Google Data Analytics",
                {"title": "CKA", "issuer": "CNCF", "source": "both"},
            ],
            [
                {
                    "name": "Google Data Analytics",
                    "issuer": None,
                    "year": None,
                    "source": "candidate",
                },
                {"name": "CKA", "issuer": "CNCF", "year": None, "source": "both"},
            ],
        ),
    ],
)
def test_writer_repairs_malformed_certifications(bad, expected) -> None:
    """A malformed certification must never throw away the whole writer run."""
    result = eve_ai._validate_writer_shape(
        _writer_with(certifications=copy.deepcopy(bad))
    )
    assert result["display"]["certifications"] == expected


def test_prompts_cover_certifications_and_not_reasking() -> None:
    assert (
        "19. display.certifications lists every certification" in eve_ai.WRITER_PROMPT
    )
    assert "drop that item and do not add it again" in eve_ai.WRITER_PROMPT
    assert "Ask each question once." in eve_prompts.CHAT_PROMPT
    assert "missing from their profile" in eve_prompts.CHAT_PROMPT


# ---------------------------------------------------------------------------
# Profile projection
# ---------------------------------------------------------------------------


def _candidate(writer: dict, **raw) -> dict:
    return {
        "id": "candidate-cert",
        "skills": ["Python"],
        "work_experience": [
            {
                "title": "AWS DevOps Intern",
                "company": "Infoz IT",
                "start_date": "2024-02",
                "end_date": "2024-09",
                "description": "Managed EC2 instances and wrote shell scripts.",
            }
        ],
        "education": [],
        "raw_data": {"profile_writer": writer, **raw},
    }


def _role(**changes) -> dict:
    role = {
        "kind": "job",
        "title": "AI Automation Engineer",
        "equivalent_titles": [],
        "company": "Viral Bug",
        "start": "2025-08",
        "end": "present",
        "location": None,
        "industry": None,
        "scope": "Builds HR automation workflows with n8n and Python",
        "bullets": [
            {"text": "Automated candidate screening emails", "number_status": "none"},
            {
                "text": "Integrated Google Calendar API for interviews.",
                "number_status": "none",
            },
        ],
        "skills_used": [],
        "counts_toward_experience": "yes",
    }
    role.update(changes)
    return role


def test_projection_shows_writer_certifications() -> None:
    import server

    writer = _writer_with(
        certifications=[
            {
                "name": "AWS Certification",
                "issuer": None,
                "year": None,
                "source": "candidate",
            }
        ]
    )
    profile = server._normalize_for_frontend(_candidate(writer))
    # The shared certification normalizer drops the "Certification" suffix.
    assert profile["certifications"] == ["AWS"]


def test_projection_keeps_legacy_certifications_when_writer_has_none() -> None:
    import server

    writer = _writer_with(certifications=[])
    profile = server._normalize_for_frontend(
        _candidate(writer, certifications=["Google Data Analytics Certificate"])
    )
    assert profile["certifications"] == ["Google Data Analytics"]


def test_projection_builds_role_description_from_scope_and_bullets() -> None:
    import server

    profile = server._normalize_for_frontend(
        _candidate(_writer_with(experience=[_role()]))
    )
    assert profile["experience"][0]["description"] == (
        "Builds HR automation workflows with n8n and Python.\n"
        "Automated candidate screening emails.\n"
        "Integrated Google Calendar API for interviews."
    )


def test_projection_falls_back_to_resume_description_for_empty_writer_role() -> None:
    import server

    intern = _role(
        title="AWS DevOps Intern",
        company="Infoz IT",
        start="2024-02",
        end="2024-09",
        scope=None,
        bullets=[],
        kind="internship",
    )
    profile = server._normalize_for_frontend(
        _candidate(_writer_with(experience=[intern]))
    )
    assert profile["experience"][0]["description"] == (
        "Managed EC2 instances and wrote shell scripts."
    )


def test_projection_leaves_description_empty_when_nothing_is_known() -> None:
    import server

    role = _role(
        company="Self-employed", title="n8n Workflow Developer", scope=None, bullets=[]
    )
    profile = server._normalize_for_frontend(
        _candidate(_writer_with(experience=[role]))
    )
    assert profile["experience"][0]["description"] == ""


# ---------------------------------------------------------------------------
# Chat: known facts and repeat check
# ---------------------------------------------------------------------------


CERT_WRITER = {
    "display": {
        "certifications": [
            {
                "name": "AWS Certification",
                "issuer": None,
                "year": None,
                "source": "candidate",
            }
        ]
    },
    "filters": {},
}


def test_already_known_lists_certifications() -> None:
    known = eve_context.build_already_known(CERT_WRITER, None, None)
    assert "certifications AWS Certification" in known


def test_repeat_check_flags_certification_question_once_on_file() -> None:
    known = eve_v3.KnownFacts.build(CERT_WRITER, {})
    repeats = eve_v3.find_repeats(
        "Thanks. Do you have any professional certifications?",
        known=known,
        asked_before=[],
        latest_message="I mostly build with n8n.",
    )
    assert repeats and repeats[0][1].startswith("certifications")


@pytest.mark.asyncio
async def test_generate_treats_the_question_just_answered_as_asked(monkeypatch) -> None:
    """The exact production case: Eve re-asked the HR question after a complaint."""
    previous = (
        "Got it. To help round out your profile, do you have even a rough sense "
        "of how many tasks or people your HR automation actually affected?"
    )
    repeat = (
        "I've noted your AWS certification. To help round out the details, do you "
        "have a rough sense of how many HR tasks or people that automation "
        "actually affected?"
    )
    calls: list[list[dict[str, str]]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return repeat

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    latest = (
        "but you have not updated my profile with the certification that i have done."
    )
    context = eve_v3.ChatContext(
        system_prompt="system",
        history=[
            {"role": "user", "content": "no"},
            {"role": "assistant", "content": previous},
        ],
        voice_transcript="",
        known=eve_v3.KnownFacts(),
    )
    reply = await eve_v3._generate(
        context,
        [*context.history, {"role": "user", "content": latest}],
        latest_message=latest,
        candidate_id="c1",
        session_id="s1",
    )
    assert len(calls) == 2
    assert reply == "I've noted your AWS certification."
