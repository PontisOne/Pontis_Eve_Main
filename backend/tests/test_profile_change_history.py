"""Change history, the replaced-resume comparison and what Eve is told."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import change_log, resume_update

# ---------------------------------------------------------------------------
# Which dashboard changes are big
# ---------------------------------------------------------------------------

INFOSYS = {"title": "Data Analyst", "company": "Infosys"}
TCS = {"title": "Developer", "company": "TCS"}
ZETA = {"title": "Platform Engineer", "company": "Zeta"}


@pytest.mark.parametrize(
    ("field", "before", "after", "expected"),
    [
        (
            "work_experience",
            [INFOSYS, TCS],
            [TCS],
            "removed the Data Analyst role at Infosys",
        ),
        (
            "work_experience",
            [INFOSYS],
            [ZETA],
            "replaced the Data Analyst role at Infosys with the Platform Engineer "
            "role at Zeta",
        ),
        (
            "work_experience",
            [{**TCS, "description": "old"}],
            [{**TCS, "description": "new wording"}],
            None,
        ),
        ("work_experience", [TCS], [TCS, ZETA], None),
        (
            "education",
            [{"degree": "MBA", "institution": "IIM"}],
            [],
            "removed MBA at IIM from education",
        ),
        ("skills", ["Python", "Java"], ["Python"], "removed the skill Java"),
        ("skills", ["Python"], ["Python", "Go"], None),
        (
            "preferred_roles",
            ["Backend Engineer"],
            ["Product Manager"],
            "changed their target roles from Backend Engineer to Product Manager",
        ),
        ("location", "Pune", "Toronto", "changed their location from Pune to Toronto"),
        ("location", "", "Pune", None),
        ("salary_expectation", "₹5 LPA", "₹8 LPA", None),
        ("resume", "cv.pdf", None, "deleted the resume cv.pdf"),
    ],
)
def test_big_changes_are_described(field, before, after, expected) -> None:
    assert change_log.big_change(field, before, after) == expected


def test_manual_changes_keep_before_after_and_labels() -> None:
    changes = change_log.manual_changes(
        {"skills": (["Python"], ["Python", "Java"]), "bio": ("New", "Old")},
        ["skills", "bio"],
    )
    assert [(c.field, c.label, c.before, c.after) for c in changes] == [
        ("skills", "Skills", ["Python", "Java"], ["Python"]),
        ("bio", "Summary", "Old", "New"),
    ]
    assert changes[0].big_change == "removed the skill Java"
    assert changes[1].big_change is None


def test_chat_changes_are_recorded_but_never_asked_about() -> None:
    [change] = change_log.chat_changes(
        [
            (
                {"type": "remove_role", "role": INFOSYS},
                {"label": "Role removed", "before": INFOSYS, "after": None},
            )
        ]
    )
    assert change.field == "remove_role"
    assert change.big_change is None


class _Session:
    def __init__(self, log: list[tuple[str, dict]], fail: bool = False):
        self.log, self.fail = log, fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, params=None):
        if self.fail:
            raise RuntimeError("no table")
        self.log.append((str(statement), params or {}))

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_record_stores_every_change_with_its_source() -> None:
    log: list[tuple[str, dict]] = []
    stored = await change_log.record(
        lambda: _Session(log),
        "c1",
        change_log.MANUAL,
        change_log.manual_changes(
            {"skills": (["Python"], ["Python", "Java"])}, ["skills"]
        ),
    )
    assert stored == 1
    sql, params = log[0]
    assert "INSERT INTO candidate_profile_changes" in sql
    assert params["source"] == "manual" and params["big"] == "removed the skill Java"
    assert json.loads(params["before"]) == ["Python", "Java"]


@pytest.mark.asyncio
async def test_record_never_breaks_the_change_itself() -> None:
    stored = await change_log.record(
        lambda: _Session([], fail=True),
        "c1",
        change_log.CHAT,
        [change_log.Change("bio", "a", "b")],
    )
    assert stored == 0


# ---------------------------------------------------------------------------
# Comparing the old and new resume
# ---------------------------------------------------------------------------

OLD = {
    "work_experience": [
        {
            "title": "Backend Engineer",
            "company": "Acme",
            "start_date": "2021-01",
            "end_date": "Present",
            "description": "Built REST APIs in FastAPI.\nOwned the billing service.",
        },
        {"title": "Data Analyst", "company": "Infosys", "start_date": "2019-01"},
    ],
    "skills": ["Python", "FastAPI", "Excel"],
    "certifications": ["AWS Certification"],
    "education": [{"degree": "BTech", "institution": "VIT"}],
    "projects": [],
}
NEW = {
    "work_experience": [
        {
            "title": "Platform Engineer",
            "company": "Zeta",
            "start_date": "2025-02",
            "end_date": "Present",
            "description": "Runs Kubernetes clusters for 40 services.",
        },
        {
            "title": "Senior Backend Engineer",
            "company": "Acme",
            "start_date": "2021-01",
            "end_date": "2025-01",
            "description": (
                "Built REST APIs in FastAPI.\nOwned the billing service.\n"
                "Led the migration from Heroku to AWS for 12 services."
            ),
        },
    ],
    "skills": ["Python", "FastAPI", "Kubernetes"],
    "certifications": ["AWS Certification", "CKA"],
    "education": [{"degree": "BTech", "institution": "VIT"}],
    "projects": [{"title": "Rate limiter"}],
}


def test_compare_finds_what_is_new_changed_and_gone() -> None:
    diff = resume_update.compare(OLD, NEW)
    assert [role["company"] for role in diff["new_roles"]] == ["Zeta"]
    assert [role["company"] for role in diff["removed_roles"]] == ["Infosys"]
    [acme] = diff["role_updates"]
    assert acme["role"] == "Senior Backend Engineer at Acme"
    assert acme["title_from"] == "Backend Engineer"
    assert acme["new_lines"] == [
        "Led the migration from Heroku to AWS for 12 services."
    ]
    assert acme["dates_from"] == "2021-01 to Present"
    assert acme["dates_to"] == "2021-01 to 2025-01"
    assert diff["new_skills"] == ["Kubernetes"]
    assert diff["removed_skills"] == ["Excel"]
    assert diff["new_certifications"] == ["CKA"]
    assert diff["removed_certifications"] == []
    assert diff["new_education"] == [] and diff["removed_education"] == []
    assert diff["new_projects"] == ["Rate limiter"]


def test_the_same_resume_has_no_changes() -> None:
    assert not resume_update.has_changes(resume_update.compare(OLD, OLD))


def test_reworded_lines_are_not_new() -> None:
    old = {"work_experience": [{**OLD["work_experience"][0]}]}
    new = {
        "work_experience": [
            {
                **OLD["work_experience"][0],
                "description": (
                    "Built the REST APIs in FastAPI.\nOwned the billing service."
                ),
            }
        ]
    }
    assert resume_update.compare(old, new)["role_updates"] == []


def test_snapshot_falls_back_to_candidate_columns() -> None:
    row = {
        "parsed_resume_json": None,
        "work_experience": json.dumps([INFOSYS]),
        "skills": ["Python"],
        "raw_data": {"certifications": ["AWS"]},
    }
    old = resume_update.snapshot(row)
    assert old["work_experience"] == [INFOSYS]
    assert old["skills"] == ["Python"] and old["certifications"] == ["AWS"]


def test_history_lists_every_difference() -> None:
    labels = [
        change.label
        for change in resume_update.history(resume_update.compare(OLD, NEW))
    ]
    assert "New role: Platform Engineer at Zeta" in labels
    assert "Not on new resume: Data Analyst at Infosys" in labels
    assert "Updated: Senior Backend Engineer at Acme" in labels
    assert "New skill: Kubernetes" in labels
    assert "Not on new resume: Excel" in labels
    assert "New certification: CKA" in labels


@pytest.mark.asyncio
async def test_save_stores_the_comparison_and_the_history() -> None:
    log: list[tuple[str, dict]] = []
    await resume_update.save(
        lambda: _Session(log), "c1", resume_update.compare(OLD, NEW), "new.pdf"
    )
    assert "'{resume_update}'" in log[0][0]
    stored = json.loads(log[0][1]["update"])
    assert stored["filename"] == "new.pdf" and stored["introduced"] is False
    assert any("candidate_profile_changes" in sql for sql, _ in log[1:])


# ---------------------------------------------------------------------------
# Nothing leaves the profile without a yes
# ---------------------------------------------------------------------------


def _writer(experience: list[dict[str, Any]], skills: list[str]) -> dict[str, Any]:
    return {
        "display": {
            "experience": experience,
            "skills": [{"name": name} for name in skills],
        }
    }


def test_roles_and_skills_missing_from_the_new_resume_stay() -> None:
    previous = _writer(
        [
            {"title": "Backend Engineer", "company": "Acme", "start": "2021-01"},
            {"title": "Data Analyst", "company": "Infosys", "start": "2019-01"},
        ],
        ["Python", "Excel"],
    )
    writer = _writer(
        [
            {"title": "Platform Engineer", "company": "Zeta", "start": "2025-02"},
            {"title": "Senior Backend Engineer", "company": "Acme", "start": "2021-01"},
        ],
        ["Python", "Kubernetes"],
    )
    raw = {"resume_update": resume_update.compare(OLD, NEW)}
    kept = resume_update.keep_unconfirmed(writer, previous, raw)
    assert kept == ["Data Analyst at Infosys", "Excel"]
    assert [role["company"] for role in writer["display"]["experience"]] == [
        "Zeta",
        "Acme",
        "Infosys",
    ]
    assert [skill["name"] for skill in writer["display"]["skills"]] == [
        "Python",
        "Kubernetes",
        "Excel",
    ]


def test_nothing_is_put_back_without_a_resume_update() -> None:
    writer = _writer([ZETA], ["Go"])
    assert (
        resume_update.keep_unconfirmed(writer, _writer([INFOSYS], ["Excel"]), {}) == []
    )
    assert writer == _writer([ZETA], ["Go"])


# ---------------------------------------------------------------------------
# What Eve is told
# ---------------------------------------------------------------------------


def _update(**extra: Any) -> dict[str, Any]:
    return {
        **resume_update.compare(OLD, NEW),
        "filename": "new.pdf",
        "introduced": False,
        "turns": 0,
        **extra,
    }


def test_note_lists_what_is_new_and_what_to_confirm() -> None:
    note = resume_update.note(resume_update.pending({"resume_update": _update()}))
    assert note.startswith(f"\n\n{resume_update.NOTE_HEADING}\n")
    assert "New roles: Platform Engineer at Zeta (2025-02 to Present)" in note
    assert "title was Backend Engineer" in note
    assert "Led the migration from Heroku to AWS for 12 services." in note
    assert "New skills: Kubernetes" in note
    assert (
        "Not in the new resume, still on their profile until they confirm: "
        "Data Analyst at Infosys role; the skill Excel"
    ) in note
    assert "one at a time" in note and "it stays unless they say yes" in note


def test_note_ends_after_enough_replies() -> None:
    raw = {"resume_update": _update(turns=resume_update.MAX_TURNS)}
    assert resume_update.pending(raw) is None
    assert resume_update.note(resume_update.pending(raw)) == ""


def test_opening_is_due_once() -> None:
    assert resume_update.opening_due({"resume_update": _update()})
    assert not resume_update.opening_due({"resume_update": _update(introduced=True)})
    assert not resume_update.opening_due({})


@pytest.mark.asyncio
async def test_opening_after_a_replaced_resume_is_written_once(monkeypatch) -> None:
    seen: dict[str, Any] = {}
    marked: list[bool] = []
    raw = {"resume_update": _update()}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            return self

        async def execute(self, *_args, **_kwargs):
            return None

    class Service:
        SessionLocal = Session

        @staticmethod
        async def _get_candidate_row(_candidate_id):
            return {"raw_data": raw}

        @staticmethod
        def _parse_raw_data(value):
            return value

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}))

    async def fake_generate(context, conversation, **_kwargs):
        seen["prompt"] = context.system_prompt
        seen["instruction"] = conversation[-1]["content"]
        return "I see you joined Zeta as Platform Engineer. What do you own there?"

    async def fake_append(_db, _candidate_id, _session_id, message):
        seen["message"] = message

    async def fake_mark(_candidate_id, *, introduced=False):
        marked.append(introduced)

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_v3, "_append_assistant_message", fake_append)
    monkeypatch.setattr(eve_v3, "_mark_resume_update", fake_mark)

    assert await eve_v3.after_resume_due("c1")
    result = await eve_v3.after_resume_message("c1", "s1")
    assert result["created"] is True and result["kind"] == eve_v3.AFTER_RESUME_KIND
    assert seen["instruction"] == resume_update.OPENING_INSTRUCTION
    assert seen["message"]["kind"] == eve_v3.AFTER_RESUME_KIND
    assert marked == [True]

    raw["resume_update"]["introduced"] = True
    assert not await eve_v3.after_resume_due("c1")


# ---------------------------------------------------------------------------
# The resume replace route
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replacing_the_resume_compares_saves_and_rebuilds(monkeypatch) -> None:
    from app.profile import eve_runner
    from app.resumes import router

    calls: list[Any] = []

    async def fake_save(_factory, candidate_id, diff, filename):
        calls.append(
            ("save", candidate_id, [r["company"] for r in diff["new_roles"]], filename)
        )

    async def fake_writer(candidate_id, *, source, wait=False):
        calls.append(("writer", candidate_id, source))
        return 1

    class Cache:
        async def invalidate(self, candidate_id):
            calls.append(("cache", candidate_id))

    deps = type("Deps", (), {"session_local": object(), "profile_cache": Cache()})()
    monkeypatch.setattr(resume_update, "save", fake_save)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_writer)
    await router._after_resume_replaced(
        deps, "c1", {"parsed_resume_json": OLD}, NEW, "new.pdf"
    )
    assert calls == [
        ("save", "c1", ["Zeta"], "new.pdf"),
        ("cache", "c1"),
        ("writer", "c1", "resume"),
    ]


@pytest.mark.asyncio
async def test_a_failed_follow_up_never_fails_the_replacement(monkeypatch) -> None:
    from app.profile import eve_runner
    from app.resumes import router

    async def broken(*_args, **_kwargs):
        raise RuntimeError("writer down")

    class Cache:
        async def invalidate(self, _candidate_id):
            return None

    deps = type("Deps", (), {"session_local": object(), "profile_cache": Cache()})()
    monkeypatch.setattr(eve_runner, "request_profile_ai", broken)
    await router._after_resume_replaced(
        deps, "c1", {"parsed_resume_json": OLD}, OLD, "a.pdf"
    )


# ---------------------------------------------------------------------------
# Eve asks why about a big dashboard change, once, and keeps the answer
# ---------------------------------------------------------------------------


def test_ask_note_names_the_change_and_asks_once() -> None:
    note = change_log.ask_note({"id": 7, "big_change": "removed the TCS role"})
    assert "The candidate recently removed the TCS role on their dashboard." in note
    assert "ask kindly and briefly why" in note and "only this once" in note
    assert change_log.ask_note(None) == ""


def test_eves_question_is_linked_to_the_next_reply() -> None:
    fields = change_log.asked_fields({"id": 7, "big_change": "removed the TCS role"})
    messages = [{"role": "assistant", "content": "Why?", **fields}]
    assert change_log.asked_change(messages) == (7, "removed the TCS role")
    later = [
        *messages,
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": "ok"},
    ]
    assert change_log.asked_change(later) == (None, "")


def _chat_harness(monkeypatch, session_messages, pending_change):
    from app.profile import command_service, eve_runner

    seen: dict[str, Any] = {"asked": [], "reasons": []}

    class Service:
        SessionLocal = object()

        @staticmethod
        async def _load_chat_window(*_args):
            return list(session_messages)

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            seen["saved"] = messages

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def fake_commands(*_args, **_kwargs):
        return command_service.CommandOutcome(status="none")

    async def fake_context(_candidate_id):
        return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({}))

    async def fake_generate(context, _conversation, **_kwargs):
        seen["prompt"] = context.system_prompt
        return "Thanks for sharing. Why did you remove the TCS role?"

    async def fake_next(_factory, _cid):
        return pending_change

    async def fake_mark(_factory, _cid, change_id):
        seen["asked"].append(change_id)

    async def fake_reason(_factory, _cid, change_id, reason):
        seen["reasons"].append((change_id, reason))

    async def fake_queue(*_args, **_kwargs):
        return 1

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", fake_commands)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", fake_generate)
    monkeypatch.setattr(eve_runner, "request_profile_ai", fake_queue)
    monkeypatch.setattr(change_log, "next_to_ask", fake_next)
    monkeypatch.setattr(change_log, "mark_asked", fake_mark)
    monkeypatch.setattr(change_log, "save_reason", fake_reason)
    return seen


def _request(text_value: str):
    class Request:
        candidate_id = "c1"
        session_id = "s1"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": text_value})]

    return Request()


@pytest.mark.asyncio
async def test_chat_asks_about_a_big_dashboard_change_once(monkeypatch) -> None:
    change = {"id": 7, "big_change": "removed the Developer role at TCS"}
    seen = _chat_harness(monkeypatch, [], change)
    await eve_v3.chat_turn(_request("I want remote backend roles"))
    assert "# A big change on their dashboard" in seen["prompt"]
    assert seen["asked"] == [7]
    assert seen["saved"][-1]["asked_change_id"] == 7


@pytest.mark.asyncio
async def test_the_reply_is_saved_as_the_reason(monkeypatch) -> None:
    asked = {
        "role": "assistant",
        "content": "Why did you remove the TCS role?",
        **change_log.asked_fields({"id": 7, "big_change": "removed the TCS role"}),
    }
    seen = _chat_harness(monkeypatch, [asked], {"id": 9, "big_change": "other"})
    await eve_v3.chat_turn(_request("It was a short contract, not relevant now"))
    assert seen["reasons"] == [(7, "It was a short contract, not relevant now")]
    assert "# Why they made a dashboard change" in seen["prompt"]
    assert "# A big change on their dashboard" not in seen["prompt"]
    assert seen["asked"] == []


@pytest.mark.asyncio
async def test_no_change_question_after_advice(monkeypatch) -> None:
    seen = _chat_harness(monkeypatch, [], {"id": 7, "big_change": "removed X"})
    await eve_v3.chat_turn(_request("How should I prepare for the Acme interview?"))
    assert "# A big change on their dashboard" not in seen["prompt"]
    assert seen["asked"] == []


@pytest.mark.asyncio
async def test_resume_note_counts_each_reply(monkeypatch) -> None:
    marked: list[str] = []
    seen = _chat_harness(monkeypatch, [], None)

    async def context_with_note(_candidate_id):
        return eve_v3.ChatContext(
            "base" + resume_update.note(_update()), [], "", eve_v3.KnownFacts({})
        )

    async def fake_mark(candidate_id, *, introduced=False):
        marked.append(candidate_id)

    monkeypatch.setattr(eve_v3, "build_context", context_with_note)
    monkeypatch.setattr(eve_v3, "_mark_resume_update", fake_mark)
    await eve_v3.chat_turn(_request("ok"))
    assert resume_update.NOTE_HEADING in seen["prompt"]
    assert marked == ["c1"]


# ---------------------------------------------------------------------------
# Every section on the Profile tab can be changed from the chat
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("section", "operation"),
    [
        ("Summary", '"field":F,"value":V}  F is one of name, headline, summary'),
        ("Preferred Roles", "preferred_roles"),
        ("Employment Types", "employment_types"),
        ("Relocation", "willing_to_relocate"),
        ("Skills", "skills"),
        ("Work Experience", '{"op":"add_role"'),
        ("Work Experience", '{"op":"remove_role"'),
        ("Work Experience", '{"op":"set_line"'),
        ("Work Experience", '{"op":"add_line"'),
        ("Work Experience", '{"op":"remove_line"'),
        ("Education", '{"op":"add_education"'),
        ("Education", '{"op":"remove_education"'),
        ("Certifications", "certifications"),
        ("Additional Information", "additional_information"),
        ("Hobbies & Interests", "hobbies"),
        ("Location", "location"),
        ("Pay", "salary_expectation"),
        ("Start date", "availability"),
        ("Work mode", "remote_preference"),
    ],
)
def test_chat_can_edit_every_profile_section(section: str, operation: str) -> None:
    from app.profile import command_planner

    assert operation in command_planner.PLANNER_PROMPT, section
