"""Chat never rewords experience; Eve asks before adding a job fact to it."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.chat import eve_v3, experience_offer
from app.profile import command_service, eve_context, eve_runner, role_evidence
from app.profile.command_service import CommandOutcome
from tests.test_profile_commands import _db, _execute, _payload_from
from tests.test_profile_resume_voice_experience import (
    _async_value,
    _candidate,
    _configure_runner,
    _writer,
    _writer_role,
)

CALL = "Eve: Tell me about Acme.\nCaller: I moved billing to Kubernetes."

# ---------------------------------------------------------------------------
# Freeze
# ---------------------------------------------------------------------------


def _previous_writer() -> dict[str, Any]:
    writer = _writer(
        _writer_role(
            start="2022-01",
            bullets=[
                {"text": "Built REST APIs in Python.", "number_status": "none"},
                {"text": "Migrated billing to Kubernetes.", "number_status": "none"},
            ],
        )
    )
    writer["semantic_documents"] = [
        {"type": "role", "ref": "Acme|2022-01", "text": "Original role document."},
        {"type": "overview", "ref": None, "text": "Old overview."},
    ]
    return writer


def _reworded_writer() -> dict[str, Any]:
    writer = _writer(
        _writer_role(
            start="2022-01",
            scope="Reworded scope line.",
            bullets=[
                {"text": "Developed Python REST services.", "number_status": "none"}
            ],
        )
    )
    writer["semantic_documents"] = [
        {"type": "role", "ref": "Acme|2022-01", "text": "Reworded role document."},
        {"type": "overview", "ref": None, "text": "New overview."},
    ]
    return writer


def _absorbed(**eve_ai: Any) -> dict[str, Any]:
    """A candidate whose call and resume the last saved profile already absorbed."""
    candidate = _candidate(
        profile_writer=_previous_writer(),
        eve_ai={"writer_voice_fingerprint": role_evidence.voice_fingerprint(CALL)},
    )
    candidate["raw_data"]["eve_ai"].update(eve_ai)
    return candidate


def _resume_fingerprint(candidate: dict[str, Any]) -> str:
    return role_evidence.voice_fingerprint(eve_context.resume_identity_text(candidate))


@pytest.mark.asyncio
async def test_chat_message_keeps_every_experience_line_word_for_word(
    monkeypatch,
) -> None:
    candidate = _absorbed()
    candidate["raw_data"]["eve_ai"]["writer_resume_fingerprint"] = _resume_fingerprint(
        candidate
    )
    seen = _configure_runner(monkeypatch, candidate, [_reworded_writer()])

    await eve_runner.run_latest("c1")

    saved = seen["saved"]["writer"]
    assert (
        saved["display"]["experience"] == (_previous_writer()["display"]["experience"])
    )
    documents = {doc["type"]: doc["text"] for doc in saved["semantic_documents"]}
    assert documents["role"] == "Original role document."
    # Only experience is frozen; the rest of the profile may still update.
    assert documents["overview"] == "New overview."
    assert seen["saved"]["resume_fingerprint"] == _resume_fingerprint(candidate)


@pytest.mark.asyncio
async def test_profile_saved_before_fingerprints_is_frozen_too(monkeypatch) -> None:
    seen = _configure_runner(monkeypatch, _absorbed(), [_reworded_writer()])

    await eve_runner.run_latest("c1")

    assert (
        seen["saved"]["writer"]["display"]["experience"]
        == (_previous_writer()["display"]["experience"])
    )


@pytest.mark.asyncio
async def test_new_resume_rebuilds_experience(monkeypatch) -> None:
    candidate = _absorbed(writer_resume_fingerprint="older-resume")
    seen = _configure_runner(monkeypatch, candidate, [_reworded_writer()])

    await eve_runner.run_latest("c1")

    role = seen["saved"]["writer"]["display"]["experience"][0]
    assert role["scope"] == "Reworded scope line."


@pytest.mark.asyncio
async def test_manual_experience_edit_reaches_the_profile(monkeypatch) -> None:
    seen = _configure_runner(monkeypatch, _absorbed(), [_reworded_writer()])
    monkeypatch.setattr(
        eve_runner,
        "get_state",
        _async_value(
            {
                "requested_seq": 2,
                "completed_seq": 1,
                "pending_edits": [
                    {"seq": 2, "changes": {"work_experience": [{"title": "X"}]}}
                ],
            }
        ),
    )

    await eve_runner.run_latest("c1")

    role = seen["saved"]["writer"]["display"]["experience"][0]
    assert role["scope"] == "Reworded scope line."


@pytest.mark.parametrize(
    ("kwargs", "frozen"),
    [
        ({}, True),
        ({"new_voice_call": True}, False),
        ({"saved_resume_fingerprint": "old"}, False),
        ({"saved_resume_fingerprint": "same"}, True),
        ({"edits": [{"changes": {"work_experience": []}}]}, False),
        ({"edits": [{"changes": {"skills": ["Go"]}}]}, True),
    ],
)
def test_freeze_rules(kwargs: dict[str, Any], frozen: bool) -> None:
    arguments = {
        "new_voice_call": False,
        "resume_fingerprint": "same",
        "saved_resume_fingerprint": "",
        "edits": [],
        **kwargs,
    }
    assert eve_runner.experience_is_frozen(_previous_writer(), **arguments) is frozen


def test_first_profile_is_never_frozen() -> None:
    assert not eve_runner.experience_is_frozen(
        {},
        new_voice_call=False,
        resume_fingerprint="same",
        saved_resume_fingerprint="",
        edits=[],
    )


# ---------------------------------------------------------------------------
# Offer: nothing is added until the candidate says yes
# ---------------------------------------------------------------------------

TEAM_LINE = "Led a team of 5 engineers."


def _offer_plan(**operation: Any) -> dict[str, Any]:
    return {
        "intent": "offer",
        "operations": [
            {
                "op": "add_line",
                "role_id": "exp-1",
                "text": TEAM_LINE,
                "after_line": None,
                **operation,
            }
        ],
    }


@pytest.mark.asyncio
async def test_job_fact_becomes_an_offer_and_saves_nothing() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db, _offer_plan(), message="I also led a team of 5 at TCS"
    )
    assert outcome.status == "offer"
    assert outcome.offer == {
        "role": {"company": "TCS", "title": "Intern", "start": "2020-01"},
        "label": "Intern at TCS",
        "text": TEAM_LINE,
    }
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_fact_already_on_the_role_is_not_offered() -> None:
    outcome, _ = await _execute(_db(), _offer_plan(text="Fixed bugs in billing."))
    assert outcome.status == "none"


@pytest.mark.asyncio
async def test_offer_with_unclear_role_asks_which_role() -> None:
    outcome, _ = await _execute(
        _db(),
        {
            "intent": "offer",
            "operations": [],
            "clarification": "Was that at Viral Bug or TCS?",
        },
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == "Was that at Viral Bug or TCS?"


@pytest.mark.asyncio
async def test_yes_adds_exactly_the_offered_line() -> None:
    db = _db()
    outcome, _ = await _execute(db, _offer_plan())

    async def increment(_db, _candidate_id):
        return None

    applied = await command_service.apply_experience_offer(
        "c1",
        outcome.offer,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
    )
    assert applied.status == "applied"
    assert applied.changes[0]["after"] == TEAM_LINE
    tcs = next(role for role in db.row["work_experience"] if role["company"] == "TCS")
    assert TEAM_LINE.rstrip(".") in tcs["description"]


@pytest.mark.asyncio
async def test_yes_after_the_role_was_removed_says_so() -> None:
    db = _db()

    async def increment(_db, _candidate_id):
        return None

    applied = await command_service.apply_experience_offer(
        "c1",
        {"role": {"company": "Gone Corp", "title": "Lead"}, "text": TEAM_LINE},
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
    )
    assert applied.status == "failed"
    assert "couldn't find that role" in applied.problems[0]


# ---------------------------------------------------------------------------
# Chat side: the question, the yes and the no
# ---------------------------------------------------------------------------

OFFER = {
    "role": {"company": "TCS", "title": "Intern"},
    "label": "Intern at TCS",
    "text": TEAM_LINE,
}
OFFER_MESSAGE = {
    "role": "assistant",
    "content": experience_offer.question(OFFER),
    **experience_offer.fields(OFFER),
}


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("yes", True),
        ("Yes please", True),
        ("sure, add it", True),
        ("no", False),
        ("no thanks", False),
        ("don't add it", False),
        ("leave it", False),
        ("what jobs do you have for me in Pune right now", None),
        ("yes and also add Docker to my skills please", None),
    ],
)
def test_offer_answers(message: str, expected: bool | None) -> None:
    assert experience_offer.choice(message) is expected


def test_offer_is_found_on_eves_last_message_even_after_the_answer_is_saved() -> None:
    assert experience_offer.pending_offer([OFFER_MESSAGE]) == OFFER
    assert (
        experience_offer.pending_offer(
            [OFFER_MESSAGE, {"role": "user", "content": "yes"}]
        )
        == OFFER
    )
    later = {"role": "assistant", "content": "Anything else?"}
    assert experience_offer.pending_offer([OFFER_MESSAGE, later]) is None


def test_offer_question_names_the_line_and_the_role() -> None:
    assert experience_offer.question(OFFER) == (
        'Should I add "Led a team of 5 engineers." to your Intern at TCS experience?'
    )


def test_reply_keeps_its_reaction_and_asks_only_the_offer_question() -> None:
    reply = eve_v3.with_offer_question(
        "That's a big step up. What else did you do there?", OFFER
    )
    assert reply == "That's a big step up. " + experience_offer.question(OFFER)


def test_eves_own_offer_is_kept_when_it_quotes_the_line() -> None:
    reply = (
        "Nice, leading five people at TCS is real. Want me to add "
        '"Led a team of 5 engineers." to that role?'
    )
    assert eve_v3.with_offer_question(reply, OFFER) == reply


def test_an_offer_with_a_second_question_gets_the_fixed_wording() -> None:
    reply = (
        'Nice! Should I add "Led a team of 5 engineers." there? '
        "And what else did you do?"
    )
    assert eve_v3.with_offer_question(reply, OFFER).endswith(
        experience_offer.question(OFFER)
    )


def test_eve_is_told_what_was_offered_and_what_was_declined() -> None:
    offered = eve_v3.profile_command_note(CommandOutcome(status="offer", offer=OFFER))
    assert "NOT SAVED" in offered and f'"{OFFER["text"]}"' in offered
    declined = eve_v3.profile_command_note(CommandOutcome(status="declined"))
    assert "NOT ADDED" in declined


def test_planner_knows_about_offers() -> None:
    from app.profile import command_planner

    assert '"offer"' in command_planner.PLANNER_PROMPT
    parsed = command_planner._parse('{"intent": "offer", "operations": []}')
    assert parsed["intent"] == "offer"
