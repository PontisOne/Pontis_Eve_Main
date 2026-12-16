"""Eve reads her matches' requirements and announces them once they are ready."""

from __future__ import annotations

import json
from typing import Any

import pytest

import candidate_job_matching_service as matcher
from app.chat import eve_v3

JOB = {
    "title": "Backend Engineer",
    "company_name": "Razorpay",
    "location": "Bengaluru",
    "experience_required": "3",
    "skills_required": ["Python"],
    "requirements": "Long raw requirements text.",
    "responsibilities": "Own the payouts service.",
    "description": "Razorpay is hiring a backend engineer for payouts.",
    "structured_data": {
        "ai_key_skills": ["Python", "Kafka", "PostgreSQL"],
        "ai_requirements_summary": "3+ years building Python services; Kafka.",
    },
}


# ---------------------------------------------------------------------------
# Job details in context
# ---------------------------------------------------------------------------


def test_job_line_carries_the_posted_requirements() -> None:
    line = eve_v3._job_line(JOB)
    assert line == (
        "- Backend Engineer at Razorpay; Bengaluru; experience asked: 3 years; "
        "key skills: Python, Kafka, PostgreSQL; "
        "requirements: 3+ years building Python services; Kafka."
    )


def test_job_line_falls_back_to_raw_fields_and_json_text() -> None:
    row = {
        "title": "Data Analyst",
        "experience_level": "mid",
        "skills_required": json.dumps(["SQL", "Tableau"]),
        "requirements": ["SQL daily", "Dashboards"],
        "structured_data": "not json",
    }
    assert eve_v3._job_line(row) == (
        "- Data Analyst; experience asked: mid; key skills: SQL, Tableau; "
        "requirements: SQL daily; Dashboards"
    )


def test_long_requirements_are_cut_at_a_word() -> None:
    row = {"title": "X Engineer", "requirements": "word " * 200}
    requirements = eve_v3._job_line(row).split("requirements: ", 1)[1]
    assert len(requirements) <= eve_v3._JOB_REQUIREMENTS_CHARS + 1
    assert requirements.endswith("word…")


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("what does the razorpay job need?", "Razorpay"),
        ("tell me about the Backend Engineer role", "Razorpay"),
        ("is the data analyst one remote?", "Acme"),
        ("I searched everywhere", None),  # "arc" inside a word is not Arc
        ("", None),
    ],
)
def test_focused_job_is_found_by_company_or_title(message, expected) -> None:
    jobs = [
        JOB,
        {"title": "Data Analyst", "company_name": "Acme"},
        {
            "title": "Designer",
            "company_name": "Arc",
        },
    ]
    row = eve_v3.focused_job(jobs, message)
    assert (row or {}).get("company_name") == expected


def test_focused_job_note_gives_the_full_posting() -> None:
    note = eve_v3.focused_job_note(JOB)
    assert note.startswith(
        "\n\n# The job they are asking about\nBackend Engineer at Razorpay"
    )
    assert "Responsibilities: Own the payouts service." in note
    assert "Description: Razorpay is hiring a backend engineer for payouts." in note
    assert "Never invent a requirement" in note
    assert eve_v3.focused_job_note(None) == ""


@pytest.mark.asyncio
async def test_chat_turn_adds_the_job_they_ask_about(monkeypatch) -> None:
    from app.profile import command_service, eve_runner

    seen: dict[str, str] = {}

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return []

        @staticmethod
        async def _save_chat_window(*_args):
            return None

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def fake_commands(*_args, **_kwargs):
        return command_service.CommandOutcome(status="none")

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}), jobs=[JOB])

    async def fake_generate(context, _conversation, **_kwargs):
        seen["prompt"] = context.system_prompt
        return "It asks for 3+ years of Python and Kafka. Want tips on the Kafka gap?"

    async def fake_queue(*_args, **_kwargs):
        return 1

    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [
            type("M", (), {"role": "user", "content": "What does Razorpay want?"})
        ]

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    await eve_v3.chat_turn(Request())
    assert (
        "# The job they are asking about\nBackend Engineer at Razorpay"
        in seen["prompt"]
    )


# ---------------------------------------------------------------------------
# Sites searched
# ---------------------------------------------------------------------------


def test_sites_are_counted_by_company_domain() -> None:
    details = {
        "1": {"structured_data": {"domain_derived": "https://www.acme.com/careers"}},
        "2": {"structured_data": {"domain_derived": "acme.com"}},
        # Two companies on the same ATS host are two sites.
        "3": {
            "structured_data": {
                "domain_derived": "beta.io",
                "source_domain": "boards.greenhouse.io",
            }
        },
        "4": {
            "structured_data": {
                "domain_derived": "gamma.dev",
                "source_domain": "boards.greenhouse.io",
            }
        },
        "5": {"structured_data": json.dumps({"source_domain": "jobs.delta.com"})},
        "6": {"structured_data": None, "company_name": "Epsilon Labs"},
        "7": {"structured_data": {}, "company_name": "epsilon labs"},
        "8": {"structured_data": {}},
    }
    assert matcher.count_source_sites(details) == 5


# ---------------------------------------------------------------------------
# Jobs-ready message
# ---------------------------------------------------------------------------


def _first(options):
    return options[0]


def test_jobs_ready_text_quotes_a_real_site_count(monkeypatch) -> None:
    monkeypatch.setattr(eve_v3, "_choose_wording", _first)
    assert eve_v3.jobs_ready_text(112, question_pending=False) == (
        "I went through openings from 112 company career sites and picked the "
        "strongest matches for your profile. They're waiting for you in the New "
        "jobs tab. Want me to walk you through the top few?"
    )


@pytest.mark.parametrize("sites", [None, 0, 7, eve_v3.JOBS_READY_MIN_SITES - 1])
def test_jobs_ready_text_drops_a_small_or_unknown_count(monkeypatch, sites) -> None:
    monkeypatch.setattr(eve_v3, "_choose_wording", _first)
    text = eve_v3.jobs_ready_text(sites, question_pending=False)
    assert text.startswith("I went through openings from company career sites ")


def test_jobs_ready_text_points_back_to_an_open_question(monkeypatch) -> None:
    monkeypatch.setattr(eve_v3, "_choose_wording", _first)
    text = eve_v3.jobs_ready_text(40, question_pending=True)
    assert text.endswith(eve_v3.JOBS_READY_PENDING)
    assert eve_v3._questions(text) == []


def test_every_jobs_ready_wording_names_the_tab_and_the_count() -> None:
    assert len(set(eve_v3.JOBS_READY_TEMPLATES)) == 4
    for template in eve_v3.JOBS_READY_TEMPLATES:
        text = template.format(sites="112 company career sites")
        assert "112 company career sites" in text
        assert "New jobs tab" in text


@pytest.fixture
def jobs_ready_env(monkeypatch):
    """A candidate with an open New jobs tab, a started chat and 9 matches."""
    import app.jobs.router as jobs_router

    state: dict[str, Any] = {
        "roles_open": True,
        "history": [
            {"role": "assistant", "content": "Thanks! Which city are you in?"},
            {"role": "user", "content": "Pune"},
        ],
        "summary": (112, 9),
        "sent": False,
        "appended": [],
    }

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

        @staticmethod
        async def _get_candidate_row(_cid):
            return {}

    async def history(*_args):
        return state["history"], None

    async def summary(_cid):
        return state["summary"]

    async def has_kind(_db, _cid, kind):
        assert kind == eve_v3.JOBS_READY_KIND
        return state["sent"]

    async def append(_db, cid, sid, message):
        state["appended"].append((cid, sid, message))

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(jobs_router, "_roles_are_open", lambda _c: state["roles_open"])
    monkeypatch.setattr(eve_v3.eve_context, "load_chat_history", history)
    monkeypatch.setattr(eve_v3, "_latest_batch_summary", summary)
    monkeypatch.setattr(eve_v3, "_has_message_kind", has_kind)
    monkeypatch.setattr(eve_v3, "_append_assistant_message", append)
    monkeypatch.setattr(eve_v3, "_choose_wording", _first)
    return state


@pytest.mark.asyncio
async def test_jobs_ready_message_is_stored_once_with_its_marker(
    jobs_ready_env,
) -> None:
    result = await eve_v3.jobs_ready_message("c", "s")
    assert result["created"] is True
    assert "112 company career sites" in result["reply"]
    assert result["reply"].endswith(eve_v3.JOBS_READY_NEXT)
    [(cid, sid, message)] = jobs_ready_env["appended"]
    assert (cid, sid) == ("c", "s")
    assert message == {
        "role": "assistant",
        "content": result["reply"],
        "kind": eve_v3.JOBS_READY_KIND,
    }


@pytest.mark.asyncio
async def test_jobs_ready_message_waits_for_an_open_question(jobs_ready_env) -> None:
    jobs_ready_env["history"] = [
        {"role": "assistant", "content": "Thanks! Which city are you in?"}
    ]
    result = await eve_v3.jobs_ready_message("c", "s")
    assert result["reply"].endswith(eve_v3.JOBS_READY_PENDING)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"sent": True},  # already told them
        {"history": []},  # the first message comes first
        {"summary": (112, 0)},  # no matches to point at
        {"roles_open": False},  # New jobs is not open to them
    ],
)
async def test_jobs_ready_message_is_skipped_when_not_due(
    jobs_ready_env, change
) -> None:
    jobs_ready_env.update(change)
    result = await eve_v3.jobs_ready_message("c", "s")
    assert result == {"reply": None, "created": False}
    assert jobs_ready_env["appended"] == []
