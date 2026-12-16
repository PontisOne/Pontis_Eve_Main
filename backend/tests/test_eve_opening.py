"""Eve's first chat message: fixed wording that thanks and asks what's missing."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from app.chat import eve_v3

CALL = (
    "Eve: What kind of roles are you looking for next?\n"
    "Caller: Backend developer roles, mostly Python.\n"
    "Eve: Are you open to remote, hybrid or on-site roles?\n"
    "Caller: Hybrid in Pune works best."
)


def _context(
    voice: str = "", facts: dict[str, str] | None = None, name: str = "priya sharma"
) -> eve_v3.ChatContext:
    return eve_v3.ChatContext(
        "base", [], voice, eve_v3.KnownFacts(facts or {}), candidate_name=name
    )


@pytest.fixture
def first_wording(monkeypatch):
    """Pick the first wording of each kind, and fail on any model call."""
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])

    async def no_model(*_args, **_kwargs):
        raise AssertionError("no model call expected")

    monkeypatch.setattr(eve_v3, "_complete", no_model)


def _verifier(monkeypatch, verdicts: list[str]) -> list[str]:
    """Script the paraphrase check: one YES/NO verdict per question checked."""
    checked: list[str] = []

    async def fake_complete(messages, **_kwargs):
        checked.append(messages[-1]["content"])
        return verdicts.pop(0)

    monkeypatch.setattr(eve_v3, "_complete", fake_complete)
    return checked


async def _opening(context: eve_v3.ChatContext) -> str:
    return await eve_v3.build_opening(context, candidate_id="c", session_id="s")


@pytest.mark.asyncio
async def test_resume_only_candidate_gets_the_resume_opening(first_wording) -> None:
    reply = await _opening(_context())
    assert reply == (
        "Hi Priya, I've gone through your resume. A few quick details will help "
        "me find you the right roles. What kind of role do you want next?"
    )


@pytest.mark.asyncio
async def test_a_good_call_gets_thanks_and_the_next_missing_detail(
    first_wording, monkeypatch
) -> None:
    checked = _verifier(monkeypatch, ["NO"])
    reply = await _opening(_context(CALL))
    assert reply == (
        "Thanks, Priya! I've got a good picture of you from our call. A few "
        "more details will help me find you better matches. "
        "Which city are you based in right now?"
    )
    # Target role and work mode were answered on the call, so neither is asked.
    assert len(checked) == 1


@pytest.mark.asyncio
async def test_a_short_call_gets_the_short_call_opening(
    first_wording, monkeypatch
) -> None:
    _verifier(monkeypatch, ["NO"])
    voice = "Eve: Hi, I'm Eve. Ready to begin?\nCaller: Yes."
    reply = await _opening(_context(voice))
    assert reply.startswith("Thanks, Priya! We only had a quick chat")
    assert reply.endswith("What kind of role do you want next?")


@pytest.mark.asyncio
async def test_a_paraphrased_answer_on_the_call_is_not_asked(
    first_wording, monkeypatch
) -> None:
    voice = (
        "Eve: Where are you living these days?\n"
        "Caller: Bangalore, and I want backend roles."
    )
    # The code filter can't tell "living these days" asks the city; the
    # check can.
    checked = _verifier(monkeypatch, ["YES", "NO"])
    context = _context(voice, facts={"target roles": "Backend Developer"})
    reply = await _opening(context)
    assert "Which city" not in reply
    assert reply.endswith(
        "What work setup suits you best: remote, hybrid or in office?"
    )
    assert len(checked) == 2
    # Role and city count as covered, so this was a good call.
    assert reply.startswith("Thanks, Priya! I've got a good picture")


@pytest.mark.asyncio
async def test_nothing_missing_points_to_the_jobs(first_wording) -> None:
    facts = {topic: "x" for topic, _ in eve_v3._NEXT_STEP_QUESTIONS}
    reply = await _opening(_context(facts=facts))
    assert reply == (
        "Thanks, Priya! Your profile looks complete. "
        "Want to look through the roles on your New jobs tab together?"
    )


@pytest.mark.asyncio
async def test_a_missing_name_still_reads_naturally(first_wording) -> None:
    reply = await _opening(_context(name=""))
    assert reply.startswith("Hi, I've gone through your resume.")
    facts = {topic: "x" for topic, _ in eve_v3._NEXT_STEP_QUESTIONS}
    complete = await _opening(_context(facts=facts, name=""))
    assert complete.startswith("Thanks! Your profile looks complete.")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("priya sharma", "Priya"),
        ("RAHUL", "Rahul"),
        ("McKenzie Li", "McKenzie"),
        ("someone@example.com", ""),
        ("  ", ""),
    ],
)
def test_first_name(name: str, expected: str) -> None:
    assert eve_v3.first_name(name) == expected


def test_each_kind_has_four_different_short_wordings() -> None:
    longest = max(
        (question for _, question in eve_v3._NEXT_STEP_QUESTIONS), key=len
    ).format(country="Germany")
    for kind, wordings in eve_v3.OPENING_TEMPLATES.items():
        assert len(set(wordings)) == 4, kind
        for wording in wordings:
            text = wording.format(name=", Priyanka", hi="Hi Priyanka", question=longest)
            assert len(text.split()) <= 60, text
            assert "got it" not in text.lower()


@pytest.mark.asyncio
async def test_ready_matches_are_announced_in_the_first_message(first_wording) -> None:
    reply = await eve_v3.build_opening(
        _context(), candidate_id="c", session_id="s", jobs_ready=True, sites=112
    )
    assert reply == (
        "Hi Priya, I've gone through your resume and searched 112 company "
        "career sites for you. Your strongest matches are in the New jobs tab. "
        "A few quick details will sharpen them. What kind of role do you want next?"
    )


@pytest.mark.asyncio
async def test_a_complete_profile_with_matches_offers_a_walkthrough(
    first_wording,
) -> None:
    facts = {topic: "x" for topic, _ in eve_v3._NEXT_STEP_QUESTIONS}
    reply = await eve_v3.build_opening(
        _context(facts=facts),
        candidate_id="c",
        session_id="s",
        jobs_ready=True,
        sites=5,  # too few to quote
    )
    assert reply == (
        "Thanks, Priya! Your profile looks complete, and I've gone through "
        "openings from company career sites. Your strongest matches are in the "
        "New jobs tab. Want me to walk you through the top few?"
    )


def test_each_merged_opening_has_four_short_wordings() -> None:
    longest = max(
        (question for _, question in eve_v3._NEXT_STEP_QUESTIONS), key=len
    ).format(country="Germany")
    for kind, wordings in eve_v3.OPENING_WITH_JOBS_TEMPLATES.items():
        assert len(set(wordings)) == 4, kind
        for wording in wordings:
            text = wording.format(
                name=", Priyanka",
                hi="Hi Priyanka",
                question=longest,
                sites="112 company career sites",
            )
            assert "112 company career sites" in text and "New jobs tab" in text
            assert len(text.split()) <= 60, text


def _opening_env(monkeypatch, jobs_ready: tuple[bool, int | None]):
    saved: list[dict[str, Any]] = []

    class Result:
        rowcount = 1

        @staticmethod
        def fetchone():
            return None

    class Db:
        async def execute(self, _statement, params=None):
            if params and "messages" in params:
                saved.append(params)
            return Result()

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Service:
        SessionLocal = Db

    async def no_history(*_args):
        return [], None

    async def fake_context(_candidate_id):
        return _context()

    async def fake_state(_candidate_id):
        return jobs_ready

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", no_history)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "jobs_ready_state", fake_state)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])
    return saved


@pytest.mark.asyncio
async def test_a_merged_opening_is_stored_with_the_jobs_ready_marker(
    monkeypatch,
) -> None:
    saved = _opening_env(monkeypatch, (True, 112))
    result = await eve_v3.opening_message("c", "s")
    assert result["jobs_ready"] is True
    [stored] = json.loads(saved[0]["messages"])
    # The first message records up to when voice calls are covered.
    datetime.fromisoformat(stored.pop("call_at"))
    assert stored == {
        "role": "assistant",
        "content": result["reply"],
        "kind": eve_v3.JOBS_READY_KIND,
    }
    assert "112 company career sites" in result["reply"]


@pytest.mark.asyncio
async def test_opening_message_saves_the_fixed_wording_once(monkeypatch) -> None:
    saved: list[dict[str, Any]] = []

    class Result:
        rowcount = 1

        @staticmethod
        def fetchone():
            return None

    class Db:
        async def execute(self, _statement, params=None):
            if params and "messages" in params:
                saved.append(params)
            return Result()

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Service:
        SessionLocal = Db

    async def no_history(*_args):
        return [], None

    async def fake_context(_candidate_id):
        return _context()

    async def no_generation(*_args, **_kwargs):
        raise AssertionError("the first message is not generated")

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", no_history)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)

    async def no_jobs_yet(_candidate_id):
        return False, None

    monkeypatch.setattr(eve_v3, "_generate", no_generation)
    monkeypatch.setattr(eve_v3, "jobs_ready_state", no_jobs_yet)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[1])

    result = await eve_v3.opening_message("c", "s")

    assert result["created"] is True
    assert result["reply"] == (
        "Hi Priya! Your resume gives me a good start. A few more details will "
        "help me find you better matches. What kind of role do you want next?"
    )
    assert len(saved) == 1
    # No matches yet: no marker, so the jobs-ready message comes later.
    [stored] = json.loads(saved[0]["messages"])
    datetime.fromisoformat(stored.pop("call_at"))
    assert stored == {"role": "assistant", "content": result["reply"]}
