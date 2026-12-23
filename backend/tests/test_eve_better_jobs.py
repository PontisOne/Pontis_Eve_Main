"""'Show me better jobs': fresh matches, widening offers and the follow-up."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import candidate_job_matching_service as matcher
from app.chat import better_jobs, eve_v3
from app.profile import command_service

BANGALORE = {
    "key": "city",
    "label": "Bangalore",
    "phrase": "roles in Bangalore",
    "edit": "Add Bangalore to my preferred locations.",
}
REMOTE = {
    "key": "remote",
    "label": "remote",
    "phrase": "remote roles",
    "edit": "I'm also open to remote roles, so please include remote in my work mode.",
}


# ---------------------------------------------------------------------------
# Recognising the request and the answer to an offer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "show me better jobs",
        "Can you find me some different jobs?",
        "I need more matches",
        "better jobs please",
        "these jobs are bad",
        "the recommendations are not relevant at all",
        "My matches don't fit me",
        "any new openings?",
        "can you please recommend me better jobs other than the one's now.",
        "recommend better jobs",
        "suggest some other jobs",
        "jobs better than these",
        "can you look for better matches",
        "I don't like these jobs",
        "these roles are too junior for me",
    ],
)
def test_requests_for_better_jobs_are_recognised(message: str) -> None:
    assert better_jobs.asks_for_better_jobs(message)


@pytest.mark.parametrize(
    "message",
    [
        "I want a new role in sales",
        "what roles suit me?",
        "add Python to my skills",
        "how do I prepare for the Razorpay interview?",
        "",
    ],
)
def test_other_messages_are_not_better_job_requests(message: str) -> None:
    assert not better_jobs.asks_for_better_jobs(message)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("yes", [BANGALORE, REMOTE]),
        ("Sure, go ahead", [BANGALORE, REMOTE]),
        ("only bangalore", [BANGALORE]),
        ("remote please", [REMOTE]),
        ("no, but Bangalore is fine", [BANGALORE]),
        ("no thanks", []),
        ("I'll wait", []),
        ("what does the Razorpay job need?", None),
    ],
)
def test_offer_choice(message: str, expected) -> None:
    assert better_jobs.offer_choice(message, [BANGALORE, REMOTE]) == expected


def test_only_an_answer_to_the_latest_offer_counts() -> None:
    offer = {"role": "assistant", "content": "…", "kind": better_jobs.OFFER_KIND}
    offer["offer"] = [BANGALORE]
    assert better_jobs.answers_offer("yes", [offer])
    assert not better_jobs.answers_offer("tell me more", [offer])
    later = {"role": "assistant", "content": "Anything else?"}
    assert not better_jobs.answers_offer("yes", [offer, later])
    assert not better_jobs.answers_offer("yes", [])


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ("Senior Backend Developer, Python Developer", ["%backend%"]),
        ("Data Analyst", ["%data%", "%analyst%"]),
        ("Developer", ["%developer%"]),
        ("", []),
    ],
)
def test_role_patterns(roles: str, expected: list[str]) -> None:
    assert better_jobs._role_patterns(roles) == expected


def test_count_words_agree_with_the_number() -> None:
    assert better_jobs.count_words(1) == {
        "count": "1 new match",
        "they_are": "it's",
        "them": "it",
    }
    assert better_jobs.count_words(7)["count"] == "7 new matches"


# ---------------------------------------------------------------------------
# Turn handling
# ---------------------------------------------------------------------------


def _context() -> eve_v3.ChatContext:
    context = eve_v3.ChatContext(
        "base", [], "", eve_v3.KnownFacts({"target roles": "Backend Developer"})
    )
    context.jobs = [
        {"title": "Junior Backend Developer", "company_name": "TCS", "location": "Pune"}
    ]
    return context


@pytest.fixture
def turn_env(monkeypatch):
    """Roles open, scripted answers, search results and widening options."""
    import app.jobs.router as jobs_router

    state: dict[str, Any] = {
        "roles_open": True,
        "searches": [],
        "options": [],
        "edits": [],
        "edit_applied": True,
        "plans": [],
        "read": [],
        "saved_notes": [],
        "raw": {},
        "fail_notes": False,
    }

    class Service:
        SessionLocal = object

        @staticmethod
        async def _get_candidate_row(_cid):
            return {}

    async def fake_search(candidate_id, session_id=None):
        state.setdefault("search_sessions", []).append(session_id)
        return state["searches"].pop(0)

    async def fake_options(*_args):
        return state["options"]

    async def fake_preferences(_cid):
        return {}

    async def fake_read(message, _context, _preferences, **kwargs):
        state["read"].append((message, kwargs["eve_asked"]))
        return state["plans"].pop(0) if state["plans"] else better_jobs.Plan()

    async def fake_save_notes(_cid, notes):
        if state["fail_notes"]:
            raise RuntimeError("db down")
        state["saved_notes"].append(notes)

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(jobs_router, "_roles_are_open", lambda _c: state["roles_open"])
    monkeypatch.setattr(better_jobs, "fresh_search", fake_search)
    monkeypatch.setattr(better_jobs, "widen_options", fake_options)
    monkeypatch.setattr(better_jobs, "read_answer", fake_read)
    monkeypatch.setattr(better_jobs, "save_notes", fake_save_notes)
    monkeypatch.setattr(eve_v3, "_load_preferences", fake_preferences)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])
    return state


async def _turn(state, message: str, session_messages=None):
    async def run_edit(text_value: str):
        state["edits"].append(text_value)
        if not state["edit_applied"]:
            return command_service.CommandOutcome(status="failed")
        return command_service.CommandOutcome(
            status="applied",
            changes=[
                {"label": "Preferred locations", "section": "profile-preferred-roles"}
            ],
        )

    return await better_jobs.handle_turn(
        message,
        _context(),
        candidate_id="c",
        session_id="s",
        session_messages=session_messages or [],
        run_profile_commands=run_edit,
        raw=state["raw"],
    )


def _offer_message(options) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "Want me to widen your search?",
        "kind": better_jobs.OFFER_KIND,
        "offer": options,
    }


def _ask_message(attempt: int = 1) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": better_jobs.ASK_TEMPLATES[0],
        "kind": better_jobs.ASK_KIND,
        "attempt": attempt,
    }


PUNE_EDIT = {
    "label": "add Pune to your preferred locations",
    "done": "added Pune to your preferred locations",
    "edit": "Add Pune to my preferred location.",
}
JUNIOR_NOTE = {"kind": "level", "value": "more_senior"}
TCS_NOTE = {"kind": "avoid_company", "value": "TCS"}


def _plan(edits=(), notes=(), just_search=False) -> better_jobs.Plan:
    return better_jobs.Plan(list(edits), list(notes), just_search)


def _confirm_message(plan: better_jobs.Plan) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "Shall I go ahead?",
        "kind": better_jobs.CONFIRM_KIND,
        "plan": plan.to_fields(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "show me better jobs",
        "can you please recommend me better jobs other than the one's now.",
    ],
)
async def test_a_request_is_answered_with_a_question_first(turn_env, message) -> None:
    result = await _turn(turn_env, message)
    assert result.reply == better_jobs.ASK_TEMPLATES[0]
    assert result.fields == {"kind": better_jobs.ASK_KIND, "attempt": 1}
    assert result.jobs_refresh is None
    # Nothing is searched or read before the candidate says what is off.
    assert turn_env["read"] == []
    assert turn_env["edits"] == []


@pytest.mark.asyncio
async def test_a_request_that_says_why_goes_straight_to_a_proposal(turn_env) -> None:
    turn_env["plans"] = [_plan(notes=[JUNIOR_NOTE])]
    result = await _turn(turn_env, "show me better jobs, these are all too junior")
    assert result.reply == (
        "Got it. I'll leave out junior roles, then look for matches you haven't "
        "seen yet. Shall I go ahead?"
    )
    assert result.fields == {
        "kind": better_jobs.CONFIRM_KIND,
        "plan": {"edits": [], "notes": [JUNIOR_NOTE]},
    }
    assert turn_env["saved_notes"] == []


@pytest.mark.asyncio
async def test_a_request_with_no_usable_reason_still_asks(turn_env) -> None:
    result = await _turn(turn_env, "show me better jobs, not these")
    assert len(turn_env["read"]) == 1
    assert result.fields["kind"] == better_jobs.ASK_KIND


@pytest.mark.asyncio
async def test_the_answer_becomes_a_proposal_and_nothing_changes_yet(turn_env) -> None:
    turn_env["plans"] = [_plan([PUNE_EDIT], [TCS_NOTE, JUNIOR_NOTE])]
    result = await _turn(
        turn_env, "wrong city and too junior, and no TCS", [_ask_message()]
    )
    assert turn_env["read"] == [
        ("wrong city and too junior, and no TCS", better_jobs.ASK_TEMPLATES[0])
    ]
    assert result.reply == (
        "Got it. I'll add Pune to your preferred locations and leave out jobs at "
        "TCS and junior roles, then look for matches you haven't seen yet. Shall "
        "I go ahead?"
    )
    assert turn_env["edits"] == []
    assert turn_env["saved_notes"] == []
    assert turn_env["searches"] == []


@pytest.mark.asyncio
async def test_yes_applies_the_changes_then_searches(turn_env) -> None:
    turn_env["searches"] = [("found", 3)]
    turn_env["raw"] = {"search_notes": [{"kind": "avoid_keyword", "value": "Java"}]}
    plan = _plan([PUNE_EDIT], [JUNIOR_NOTE])
    result = await _turn(turn_env, "yes please", [_confirm_message(plan)])
    assert turn_env["edits"] == ["Add Pune to my preferred location."]
    [saved] = turn_env["saved_notes"]
    assert [(note["kind"], note["value"]) for note in saved] == [
        ("avoid_keyword", "Java"),
        ("level", "more_senior"),
    ]
    assert result.reply == (
        "Done, I've added Pune to your preferred locations and left out junior "
        "roles. I found 3 new matches, and they're in your New jobs tab now, with "
        "the earlier ones under Earlier matches. Want me to walk you through them?"
    )
    assert result.jobs_refresh == "done"
    assert result.profile_edits["status"] == "applied"


@pytest.mark.asyncio
async def test_yes_with_no_new_matches_offers_to_widen(turn_env) -> None:
    turn_env["searches"] = [("none", 0)]
    turn_env["options"] = [REMOTE]
    result = await _turn(turn_env, "ok", [_confirm_message(_plan(notes=[TCS_NOTE]))])
    assert result.reply == (
        "Done, I've left out jobs at TCS. There aren't any new matches for your "
        "current preferences right now. If you're open to remote roles, I can "
        "widen your search. Want me to do that?"
    )
    assert result.fields == {"kind": better_jobs.OFFER_KIND, "offer": [REMOTE]}


@pytest.mark.asyncio
async def test_a_failed_edit_does_not_search_and_keeps_the_proposal(turn_env) -> None:
    turn_env["edit_applied"] = False
    plan = _plan([PUNE_EDIT], [JUNIOR_NOTE])
    result = await _turn(turn_env, "yes", [_confirm_message(plan)])
    assert result.reply == better_jobs.CHANGE_FAILED_TEXT
    assert result.fields == {"kind": better_jobs.CONFIRM_KIND, "plan": plan.to_fields()}
    assert turn_env["saved_notes"] == []


@pytest.mark.asyncio
async def test_notes_that_cannot_be_saved_are_not_searched(turn_env) -> None:
    turn_env["fail_notes"] = True
    result = await _turn(turn_env, "yes", [_confirm_message(_plan(notes=[TCS_NOTE]))])
    assert result.reply == better_jobs.NOTES_SAVE_FAILED_TEXT
    assert result.fields["plan"]["notes"] == [TCS_NOTE]


@pytest.mark.asyncio
async def test_no_to_the_proposal_changes_nothing(turn_env) -> None:
    result = await _turn(turn_env, "no", [_confirm_message(_plan([PUNE_EDIT]))])
    assert result.reply == better_jobs.CONFIRM_DECLINED_TEXT
    assert result.fields == {"kind": better_jobs.ASK_KIND, "attempt": 2}
    assert turn_env["edits"] == []


@pytest.mark.asyncio
async def test_also_adds_to_the_proposal(turn_env) -> None:
    turn_env["plans"] = [_plan(notes=[TCS_NOTE])]
    result = await _turn(
        turn_env,
        "yes, and also leave out TCS please",
        [_confirm_message(_plan([PUNE_EDIT]))],
    )
    assert result.fields["plan"] == {"edits": [PUNE_EDIT], "notes": [TCS_NOTE]}
    assert turn_env["edits"] == []


@pytest.mark.asyncio
async def test_a_different_answer_replaces_the_proposal(turn_env) -> None:
    turn_env["plans"] = [_plan(notes=[TCS_NOTE])]
    result = await _turn(
        turn_env,
        "actually the city is fine, it's the TCS jobs I don't want",
        [_confirm_message(_plan([PUNE_EDIT]))],
    )
    assert result.fields["plan"] == {"edits": [], "notes": [TCS_NOTE]}


@pytest.mark.asyncio
async def test_a_vague_answer_gets_one_more_question_then_a_search(turn_env) -> None:
    first = await _turn(turn_env, "they just feel off", [_ask_message(1)])
    assert first.reply == better_jobs.CLARIFY_TEXT
    assert first.fields == {"kind": better_jobs.ASK_KIND, "attempt": 2}
    turn_env["searches"] = [("found", 2)]
    second = await _turn(turn_env, "not sure really", [_ask_message(2)])
    assert second.reply == (
        "I've found 2 new matches you haven't seen yet, and they're now in your "
        "New jobs tab. Your earlier matches are saved under Earlier matches. "
        "Want me to walk you through them?"
    )
    assert second.jobs_refresh == "done"


@pytest.mark.asyncio
async def test_just_other_jobs_searches_with_current_preferences(turn_env) -> None:
    turn_env["plans"] = [_plan(just_search=True)]
    turn_env["searches"] = [("none", 0)]
    result = await _turn(turn_env, "nothing specific, just others", [_ask_message()])
    assert result.reply == f"{better_jobs.NONE_TEXT} {better_jobs.WAIT_TEXT}"
    assert result.fields["kind"] == better_jobs.WAIT_KIND
    datetime.fromisoformat(result.fields["at"])
    assert turn_env["edits"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "text", "refresh"),
    [
        ("pending", better_jobs.PENDING_TEXT, "pending"),
        ("busy", better_jobs.BUSY_TEXT, None),
        ("failed", better_jobs.FAILED_TEXT, None),
    ],
)
async def test_search_still_running_or_failing(turn_env, status, text, refresh) -> None:
    turn_env["plans"] = [_plan(just_search=True)]
    turn_env["searches"] = [(status, 0)]
    result = await _turn(turn_env, "just show me others", [_ask_message()])
    assert result.reply == text
    assert result.jobs_refresh == refresh
    assert result.reply.endswith("?")


@pytest.mark.asyncio
async def test_a_question_about_something_else_is_left_to_eve(turn_env) -> None:
    assert (
        await _turn(turn_env, "how do I prepare for interviews?", [_ask_message()])
        is None
    )
    assert turn_env["read"] == []


@pytest.mark.asyncio
async def test_asking_for_left_out_jobs_back(turn_env) -> None:
    turn_env["raw"] = {"search_notes": [TCS_NOTE, JUNIOR_NOTE]}
    result = await _turn(turn_env, "show me jobs at TCS again")
    assert turn_env["saved_notes"] == [[JUNIOR_NOTE]]
    assert result.reply == (
        "Done, jobs at TCS can show up in your matches again. Shall I look for "
        "new matches now?"
    )
    assert result.fields == {
        "kind": better_jobs.CONFIRM_KIND,
        "plan": {"edits": [], "notes": []},
    }
    turn_env["searches"] = [("found", 1)]
    turn_env["raw"] = {"search_notes": [JUNIOR_NOTE]}
    after = await _turn(turn_env, "yes", [result.fields | {"role": "assistant"}])
    assert after.jobs_refresh == "done"
    assert turn_env["edits"] == []


# ---------------------------------------------------------------------------
# Reading the answer and owning the turn
# ---------------------------------------------------------------------------


def test_plan_keeps_only_new_valid_changes() -> None:
    plan = better_jobs.plan_from_payload(
        {
            "locations": ["Pune", "Mumbai", 7],
            "work_mode": "remote",
            "min_salary": "12 LPA",
            "add_roles": ["Backend Developer"],
            "add_industries": [],
            "avoid_companies": ["TCS", "tcs"],
            "avoid_keywords": ["Java"],
            "avoid_industries": ["Insurance"],
            "level": "far_too_junior",
        },
        {"preferred_locations": ["mumbai"], "preferred_roles": ["Backend Developer"]},
    )
    assert [edit["edit"] for edit in plan.edits] == [
        "Add Pune to my preferred location.",
        "I want remote roles, so please set my work mode to remote.",
        "Set my expected salary to 12 LPA.",
    ]
    assert plan.notes == [
        {"kind": "avoid_company", "value": "TCS"},
        {"kind": "avoid_keyword", "value": "Java"},
        {"kind": "avoid_industry", "value": "Insurance"},
    ]
    assert plan.labels()[-1] == (
        "leave out jobs at TCS, roles mentioning Java and the Insurance industry"
    )


def test_plan_skips_a_work_mode_they_already_have() -> None:
    plan = better_jobs.plan_from_payload(
        {"work_mode": "onsite"}, {"remote_preference": "On-site"}
    )
    assert not plan.changes


def test_an_unreadable_answer_is_an_empty_plan() -> None:
    assert not better_jobs.plan_from_payload("nonsense", {}).changes
    assert not better_jobs.plan_from_payload(None, {}).just_search


@pytest.mark.asyncio
async def test_read_answer_sends_the_current_matches(monkeypatch) -> None:
    seen: list[Any] = []

    async def complete(messages, **_kwargs):
        seen.append(json.loads(messages[1]["content"]))
        return '{"level": "more_senior", "avoid_companies": ["TCS"]}'

    monkeypatch.setattr(eve_v3, "_complete_json", complete)
    plan = await better_jobs.read_answer(
        "too junior and no TCS",
        _context(),
        {"preferred_locations": ["Pune"], "notes": "x"},
        eve_asked="What's off?",
        candidate_id="c",
        session_id="s",
    )
    assert plan.notes == [TCS_NOTE, JUNIOR_NOTE]
    [payload] = seen
    assert payload["current_matches"] == [
        {"title": "Junior Backend Developer", "company": "TCS", "location": "Pune"}
    ]
    assert payload["preferences"] == {"preferred_locations": ["Pune"]}


@pytest.mark.asyncio
async def test_read_answer_survives_a_bad_reply(monkeypatch) -> None:
    async def complete(*_args, **_kwargs):
        return "not json {"

    monkeypatch.setattr(eve_v3, "_complete_json", complete)
    plan = await better_jobs.read_answer(
        "x", _context(), {}, eve_asked="", candidate_id="c", session_id="s"
    )
    assert not plan.changes


def test_the_answer_to_eves_question_belongs_to_the_flow() -> None:
    ask = [_ask_message(), {"role": "user", "content": "Pune please"}]
    assert better_jobs.owns_turn("Pune please", ask)
    assert better_jobs.owns_turn("yes", [_confirm_message(_plan([PUNE_EDIT]))])
    assert not better_jobs.owns_turn("what's your name?", ask)
    assert better_jobs.owns_turn("can you show remote roles?", ask)
    assert not better_jobs.owns_turn("add Python to my skills", [])
    assert better_jobs.owns_turn(
        "show jobs at TCS again", [], {"search_notes": [TCS_NOTE]}
    )


def test_eve_is_told_about_the_search_notes() -> None:
    assert better_jobs.context_note({}) == ""
    note = better_jobs.context_note({"search_notes": [TCS_NOTE, JUNIOR_NOTE]})
    assert "leave out jobs at TCS and junior roles" in note


@pytest.mark.asyncio
async def test_yes_widens_the_search_through_a_normal_edit(turn_env) -> None:
    turn_env["searches"] = [("found", 1)]
    result = await _turn(turn_env, "yes please", [_offer_message([BANGALORE, REMOTE])])
    assert turn_env["edits"] == [f"{BANGALORE['edit']} {REMOTE['edit']}"]
    assert result.reply == (
        "Done, I've widened your search to include roles in Bangalore and remote "
        "roles. I found 1 new match, and it's in your New jobs tab now. Want me "
        "to walk you through it?"
    )
    assert result.jobs_refresh == "done"
    assert result.profile_edits["status"] == "applied"


@pytest.mark.asyncio
async def test_picking_one_option_widens_only_that_one(turn_env) -> None:
    turn_env["searches"] = [("none", 0)]
    result = await _turn(
        turn_env, "just Bangalore", [_offer_message([BANGALORE, REMOTE])]
    )
    assert turn_env["edits"] == [BANGALORE["edit"]]
    assert result.reply.startswith(
        "I've widened your search to include roles in Bangalore, but there "
        "aren't any new matches just yet."
    )
    assert result.fields["kind"] == better_jobs.WAIT_KIND


@pytest.mark.asyncio
async def test_a_failed_edit_does_not_search(turn_env) -> None:
    turn_env["edit_applied"] = False
    result = await _turn(turn_env, "yes", [_offer_message([BANGALORE])])
    assert result.reply == (
        "I couldn't update your preferences just now. Could you tell me which "
        "you'd like to add: roles in Bangalore?"
    )
    assert turn_env["searches"] == []


@pytest.mark.asyncio
async def test_declining_keeps_preferences_and_promises_to_look(turn_env) -> None:
    result = await _turn(turn_env, "no thanks", [_offer_message([BANGALORE])])
    assert result.reply == f"{better_jobs.DECLINE_TEXT} {better_jobs.WAIT_TEXT}"
    assert result.fields["kind"] == better_jobs.WAIT_KIND
    assert turn_env["edits"] == []


@pytest.mark.asyncio
async def test_other_messages_are_left_to_eve(turn_env) -> None:
    assert await _turn(turn_env, "how do I prepare for interviews?") is None
    assert (
        await _turn(turn_env, "what does Razorpay need?", [_offer_message([BANGALORE])])
        is None
    )


@pytest.mark.asyncio
async def test_nothing_happens_before_new_jobs_is_open(turn_env) -> None:
    turn_env["roles_open"] = False
    assert await _turn(turn_env, "show me better jobs") is None


# ---------------------------------------------------------------------------
# The search itself
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, status: str, persisted: int = 0):
        self.status = status
        self.recommendations_persisted = persisted


@pytest.fixture
def search_env(monkeypatch):
    state: dict[str, Any] = {"calls": [], "replaced": [], "result": None, "delay": 0}

    async def trigger(candidate_id, exclude_job_ids=None):
        state["calls"].append(exclude_job_ids)
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        return state["result"]

    class Service:
        SessionLocal = object
        _trigger_matching = staticmethod(trigger)

    async def seen(_factory, _cid):
        return {"job-1", "job-2"}

    async def mark(_factory, cid, job_ids):
        state["replaced"].append(set(job_ids))
        return len(job_ids)

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(better_jobs, "seen_job_ids", seen)
    monkeypatch.setattr(matcher, "mark_recommendations_replaced", mark)
    return state


@pytest.mark.asyncio
async def test_found_matches_replace_the_seen_ones(search_env) -> None:
    search_env["result"] = _Result("completed", 4)
    assert await better_jobs.fresh_search("c") == ("found", 4)
    assert search_env["calls"] == [{"job-1", "job-2"}]
    assert search_env["replaced"] == [{"job-1", "job-2"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_Result("completed", 0), ("none", 0)),
        (_Result("lease_contention"), ("busy", 0)),
        (_Result("retrieval_failed"), ("failed", 0)),
    ],
)
async def test_no_new_matches_keeps_the_current_list(search_env, result, expected):
    search_env["result"] = result
    assert await better_jobs.fresh_search("c") == expected
    assert search_env["replaced"] == []


@pytest.mark.asyncio
async def test_a_slow_search_finishes_in_the_background(search_env, monkeypatch):
    monkeypatch.setattr(better_jobs, "SEARCH_TIMEOUT_SECONDS", 0.01)
    search_env["result"] = _Result("completed", 2)
    search_env["delay"] = 0.05
    assert await better_jobs.fresh_search("c") == ("pending", 0)
    await asyncio.sleep(0.1)
    assert search_env["replaced"] == [{"job-1", "job-2"}]
    assert not better_jobs._running


class _LockedSession:
    """A session that takes the chat lock and records what was added."""

    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def begin(self):
        return self

    async def execute(self, *_args, **_kwargs):
        self.store.setdefault("sql", []).append(_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "kind", "words"),
    [
        (_Result("completed", 2), better_jobs.NEW_MATCHES_KIND, "I found 2"),
        (_Result("completed", 0), better_jobs.WAIT_KIND, "aren't any new matches"),
    ],
)
async def test_a_slow_search_says_in_the_chat_what_it_found(
    search_env, monkeypatch, result, kind, words
):
    monkeypatch.setattr(better_jobs, "SEARCH_TIMEOUT_SECONDS", 0.01)
    search_env["result"] = result
    search_env["delay"] = 0.05
    added: list[tuple[str, dict]] = []

    async def append(_db, _cid, session_id, message):
        added.append((session_id, message))

    service = eve_v3._service()
    monkeypatch.setattr(service, "SessionLocal", lambda: _LockedSession(search_env))
    monkeypatch.setattr(eve_v3, "_append_assistant_message", append)

    assert await better_jobs.fresh_search("c", "s") == ("pending", 0)
    await asyncio.sleep(0.15)

    [(session_id, message)] = added
    assert session_id == "s"
    assert message["kind"] == kind
    assert words in message["content"]
    assert not better_jobs._running


def test_pending_reply_does_not_promise_jobs_will_appear() -> None:
    # The search may find nothing new: Eve says she will report back.
    assert "minute or two" in better_jobs.PENDING_TEXT
    assert "They'll appear" not in better_jobs.PENDING_TEXT
    assert "tell you here" in better_jobs.PENDING_TEXT


@pytest.mark.asyncio
async def test_asking_for_a_city_they_already_chose_searches_now(
    turn_env, monkeypatch
) -> None:
    async def preferences(_cid):
        return {"preferred_locations": ["Hyderabad", "Bengaluru"]}

    monkeypatch.setattr(eve_v3, "_load_preferences", preferences)
    turn_env["searches"] = [("found", 3)]

    result = await _turn(
        turn_env, "i want roles that are in hyderabad", [_ask_message()]
    )

    # No "could you tell me more?": Hyderabad is set, so Eve searches.
    assert turn_env["searches"] == []
    assert turn_env["search_sessions"] == ["s"]
    assert result.jobs_refresh == "done"
    assert result.reply.startswith("Hyderabad is already in your preferences")
    assert better_jobs.already_set("jobs for hyd location", {
        "preferred_locations": ["Hyderabad"]
    }) == ["Hyderabad"]


# ---------------------------------------------------------------------------
# Follow-up after Eve promised to keep looking
# ---------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


def _session_with(rows):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, *_args, **_kwargs):
            return _Rows(rows)

    return Session


@pytest.mark.asyncio
async def test_the_latest_open_promise_is_found() -> None:
    earlier = datetime(2026, 12, 10, tzinfo=UTC)
    later = earlier + timedelta(days=2)
    rows = [
        (json.dumps([{"kind": better_jobs.WAIT_KIND, "at": earlier.isoformat()}]),),
        (
            [
                {"role": "user", "content": "hi"},
                {"kind": better_jobs.WAIT_KIND, "at": later.isoformat()},
            ],
        ),
    ]
    assert await better_jobs._open_wait_since(_session_with(rows), "c") == later


@pytest.mark.asyncio
async def test_a_promise_already_followed_up_is_closed() -> None:
    at = datetime(2026, 12, 10, tzinfo=UTC).isoformat()
    rows = [
        (
            [
                {"kind": better_jobs.WAIT_KIND, "at": at},
                {"kind": better_jobs.NEW_MATCHES_KIND},
            ],
        )
    ]
    assert await better_jobs._open_wait_since(_session_with(rows), "c") is None


@pytest.mark.asyncio
async def test_follow_up_text_when_matches_arrived(monkeypatch) -> None:
    since = datetime(2026, 12, 10, tzinfo=UTC)

    class Service:
        SessionLocal = object

    async def open_since(*_args):
        return since

    async def added(_factory, _cid, value):
        assert value == since
        return 3

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(better_jobs, "_open_wait_since", open_since)
    monkeypatch.setattr(better_jobs, "_matches_added_since", added)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])
    assert await better_jobs.follow_up_text("c") == (
        "Good news! Since we last spoke, I've found 3 new matches for you. "
        "You'll find them in your New jobs tab. Want me to walk you through them?"
    )

    async def none_added(*_args):
        return 0

    monkeypatch.setattr(better_jobs, "_matches_added_since", none_added)
    assert await better_jobs.follow_up_text("c") is None


@pytest.mark.asyncio
async def test_jobs_ready_endpoint_sends_the_follow_up_once_announced(
    monkeypatch,
) -> None:
    appended: list[dict[str, Any]] = []

    class Db:
        async def execute(self, *_args, **_kwargs):
            return None

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Service:
        SessionLocal = Db

    async def history(*_args):
        return [{"role": "user", "content": "ok"}], None

    async def ready(_cid):
        return True, 112

    async def already_announced(*_args):
        return True

    async def follow_up(_cid):
        return "Good news! Since we last spoke, I've found 2 new matches for you."

    async def append(_db, _cid, _sid, message):
        appended.append(message)

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "jobs_ready_state", ready)
    monkeypatch.setattr(eve_v3, "_has_message_kind", already_announced)
    monkeypatch.setattr(better_jobs, "follow_up_text", follow_up)
    monkeypatch.setattr(eve_v3, "_append_assistant_message", append)
    result = await eve_v3.jobs_ready_message("c", "s")
    assert result["kind"] == better_jobs.NEW_MATCHES_KIND
    assert appended == [
        {
            "role": "assistant",
            "content": result["reply"],
            "kind": better_jobs.NEW_MATCHES_KIND,
        }
    ]


# ---------------------------------------------------------------------------
# chat_turn wiring
# ---------------------------------------------------------------------------


@pytest.fixture
def chat_env(monkeypatch):
    from app.profile import eve_runner

    state: dict[str, Any] = {"command_messages": [], "saved": None, "window": []}

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return state["window"]

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            state["saved"] = messages

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def commands(message, *_args, **_kwargs):
        state["command_messages"].append(message)
        return command_service.CommandOutcome(status="none")

    async def fake_context(_cid):
        return _context()

    async def no_generation(*_args, **_kwargs):
        raise AssertionError("a better-jobs reply is not generated")

    async def fake_queue(*_args, **_kwargs):
        return 1

    async def handled(message, _context, **_kwargs):
        return better_jobs.TurnResult(
            "Want me to do that?",
            {"kind": better_jobs.OFFER_KIND, "offer": [BANGALORE]},
            jobs_refresh="done",
        )

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", no_generation)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    monkeypatch.setattr(better_jobs, "handle_turn", handled)
    return state


def _request(message: str):
    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": message})]

    return Request()


@pytest.mark.asyncio
async def test_chat_turn_stores_the_offer_and_reports_the_jobs_change(chat_env):
    response = await eve_v3.chat_turn(_request("show me better jobs"))
    assert response.reply == "Want me to do that?"
    assert response.jobs_refresh == "done"
    assert chat_env["saved"][-1] == {
        "role": "assistant",
        "content": "Want me to do that?",
        "kind": better_jobs.OFFER_KIND,
        "offer": [BANGALORE],
    }
    # What the request asks to change waits for a yes to Eve's proposal.
    assert chat_env["command_messages"] == []


@pytest.mark.asyncio
async def test_yes_to_an_offer_is_not_also_run_as_an_edit(chat_env) -> None:
    chat_env["window"] = [_offer_message([BANGALORE])]
    await eve_v3.chat_turn(_request("yes"))
    assert chat_env["command_messages"] == []


@pytest.mark.asyncio
async def test_the_answer_to_whats_off_is_not_run_as_an_edit(chat_env) -> None:
    chat_env["window"] = [_ask_message()]
    await eve_v3.chat_turn(_request("I only want jobs in Pune"))
    assert chat_env["command_messages"] == []


@pytest.mark.asyncio
async def test_an_ordinary_message_still_runs_as_an_edit(chat_env) -> None:
    await eve_v3.chat_turn(_request("add Python to my skills"))
    assert chat_env["command_messages"] == ["add Python to my skills"]


# ---------------------------------------------------------------------------
# Matcher: seen and replaced jobs are left out
# ---------------------------------------------------------------------------


def test_mark_replaced_skips_applied_saved_and_dismissed_jobs() -> None:
    statements: list[tuple[str, dict[str, Any]]] = []

    class Db:
        async def execute(self, statement, params):
            statements.append((str(statement), params))
            return type("R", (), {"rowcount": 2})()

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    count = asyncio.run(matcher.mark_recommendations_replaced(Db, "c", {"j1", "j2"}))
    assert count == 2
    [(sql, params)] = statements
    for clause in (
        "hidden_at IS NULL",
        "applied_at IS NULL",
        "tracked_at IS NULL",
        "replaced_at = now()",
    ):
        assert clause in sql
    assert params["reason"] == matcher.REPLACED_REASON
    assert sorted(params["job_ids"]) == ["j1", "j2"]
    assert asyncio.run(matcher.mark_recommendations_replaced(Db, "c", set())) == 0


# ---------------------------------------------------------------------------
# Earlier matches endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("subscribed", [True, False])
async def test_earlier_jobs_lists_replaced_matches(monkeypatch, subscribed) -> None:
    import app.jobs.router as jobs_router

    seen: list[str] = []
    replaced_at = datetime(2026, 12, 15, tzinfo=UTC)
    row = {
        "rec_id": "r1",
        "job_id": "j1",
        "match_score": 0.82,
        "replaced_at": replaced_at,
        "title": "Backend Engineer",
        "company_name": "Acme",
        "location": "Pune",
        "salary_range": None,
        "job_url": "https://jobs.example.com/1",
        "company_logo_url": None,
    }

    class Result:
        def mappings(self):
            return self

        def fetchall(self):
            return [row]

    class Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, statement, params):
            seen.append(str(statement))
            assert params == {"cid": "c"}
            return Result()

    async def candidate(_cid):
        return {}

    monkeypatch.setattr(jobs_router, "SessionLocal", Db)
    monkeypatch.setattr(jobs_router, "_authorize_candidate", lambda *_args: None)
    monkeypatch.setattr(jobs_router, "_get_candidate_row", candidate)
    monkeypatch.setattr(jobs_router, "_has_active_subscription", lambda _c: subscribed)

    jobs = await jobs_router.get_earlier_jobs("c", authorization="Bearer t")
    assert jobs == [
        {
            "id": "r1",
            "job_id": "j1",
            "title": "Backend Engineer",
            "company": "Acme",
            "location": "Pune",
            "salary": "",
            "job_url": "https://jobs.example.com/1",
            "logo": None,
            "match_score": 0.82,
            "replaced_at": replaced_at.isoformat(),
        }
    ]
    [sql] = seen
    assert "hidden_reason = 'replaced'" in sql
    assert ("candidate_daily_job_access" in sql) is not subscribed
