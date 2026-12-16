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
    return eve_v3.ChatContext(
        "base", [], "", eve_v3.KnownFacts({"target roles": "Backend Developer"})
    )


@pytest.fixture
def turn_env(monkeypatch):
    """Roles open, scripted search results and widening options."""
    import app.jobs.router as jobs_router

    state: dict[str, Any] = {
        "roles_open": True,
        "searches": [],
        "options": [],
        "edits": [],
        "edit_applied": True,
    }

    class Service:
        SessionLocal = object

        @staticmethod
        async def _get_candidate_row(_cid):
            return {}

    async def fake_search(candidate_id):
        return state["searches"].pop(0)

    async def fake_options(*_args):
        return state["options"]

    async def fake_preferences(_cid):
        return {}

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(jobs_router, "_roles_are_open", lambda _c: state["roles_open"])
    monkeypatch.setattr(better_jobs, "fresh_search", fake_search)
    monkeypatch.setattr(better_jobs, "widen_options", fake_options)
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
    )


def _offer_message(options) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "Want me to widen your search?",
        "kind": better_jobs.OFFER_KIND,
        "offer": options,
    }


@pytest.mark.asyncio
async def test_fresh_matches_are_announced(turn_env) -> None:
    turn_env["searches"] = [("found", 6)]
    result = await _turn(turn_env, "show me better jobs")
    assert result.reply == (
        "I've found 6 new matches you haven't seen yet, and they're now in your "
        "New jobs tab. Your earlier matches are saved under Earlier matches. "
        + better_jobs.FOUND_QUESTION
    )
    assert result.jobs_refresh == "done"
    assert result.fields == {}


@pytest.mark.asyncio
async def test_no_matches_offers_to_widen_the_search(turn_env) -> None:
    turn_env["searches"] = [("none", 0)]
    turn_env["options"] = [BANGALORE, REMOTE]
    result = await _turn(turn_env, "these jobs are bad")
    assert result.reply == (
        "There aren't any new matches for your current preferences right now. "
        "If you're open to roles in Bangalore or remote roles, I can widen your "
        "search. Want me to do that?"
    )
    assert result.fields == {
        "kind": better_jobs.OFFER_KIND,
        "offer": [BANGALORE, REMOTE],
    }
    assert result.jobs_refresh is None


@pytest.mark.asyncio
async def test_no_matches_and_nothing_to_widen_promises_to_keep_looking(
    turn_env,
) -> None:
    turn_env["searches"] = [("none", 0)]
    result = await _turn(turn_env, "show me better jobs")
    assert result.reply == f"{better_jobs.NONE_TEXT} {better_jobs.WAIT_TEXT}"
    assert result.fields["kind"] == better_jobs.WAIT_KIND
    datetime.fromisoformat(result.fields["at"])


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
    turn_env["searches"] = [(status, 0)]
    result = await _turn(turn_env, "show me better jobs")
    assert result.reply == text
    assert result.jobs_refresh == refresh
    assert result.reply.endswith("?")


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
    assert chat_env["command_messages"] == ["show me better jobs"]


@pytest.mark.asyncio
async def test_yes_to_an_offer_is_not_also_run_as_an_edit(chat_env) -> None:
    chat_env["window"] = [_offer_message([BANGALORE])]
    await eve_v3.chat_turn(_request("yes"))
    assert chat_env["command_messages"] == []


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
