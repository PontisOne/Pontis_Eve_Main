"""Switching target roles in the chat: score, New jobs, and Eve's questions."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from fastapi import HTTPException

from app.chat import eve_v3, role_change
from app.jobs import unlock
from app.profile import command_service, eve_runner
from app.profile.role_evaluation import evidence_fingerprint
from profile_strength_service import calculate_profile_strength_v2
from tests.test_profile_meter import _candidate, _writer

# ---------------------------------------------------------------------------
# Telling a switch from an extra role
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "before", "after", "expected"),
    [
        (
            "I want to switch to graphic design, add Graphic Designer",
            ["Backend Engineer"],
            ["Backend Engineer", "Graphic Designer"],
            ("Backend Engineer", "Graphic Designer"),
        ),
        (
            "Replace Backend Engineer with Data Analyst",
            ["Backend Engineer"],
            ["Data Analyst"],
            ("Backend Engineer", "Data Analyst"),
        ),
        (
            "I'm now looking for product manager roles",
            ["Backend Engineer"],
            ["Backend Engineer", "Product Manager"],
            ("Backend Engineer", "Product Manager"),
        ),
        (
            "Also add Platform Engineer",
            ["Backend Engineer"],
            ["Backend Engineer", "Platform Engineer"],
            None,
        ),
        (
            "remove Kafka from my skills",
            ["Backend Engineer"],
            ["Backend Engineer"],
            None,
        ),
    ],
)
def test_detect_switch(message, before, after, expected) -> None:
    switch = role_change.detect_switch(
        message, before=before, after=after, old_primary=before[0]
    )
    assert (switch and (switch.old, switch.new)) == expected


def test_replacing_an_explicit_main_role_is_a_switch() -> None:
    # The explicit main role stays listed until the switch moves it.
    switch = role_change.detect_switch(
        "Replace Backend Engineer with Data Analyst",
        before=["Backend Engineer"],
        after=["Backend Engineer", "Data Analyst"],
        old_primary="Backend Engineer",
    )
    assert switch is not None and switch.new == "Data Analyst"


def test_the_role_named_in_the_message_wins() -> None:
    switch = role_change.detect_switch(
        "switch me to UX designer",
        before=["Backend Engineer"],
        after=["Backend Engineer", "Graphic Designer", "UX Designer"],
        old_primary="Backend Engineer",
    )
    assert switch is not None and switch.new == "UX Designer"


def test_a_first_role_is_not_a_switch() -> None:
    assert (
        role_change.detect_switch(
            "switch to Data Analyst", before=[], after=["Data Analyst"], old_primary=""
        )
        is None
    )


def test_target_roles_lists_the_main_role_first_once() -> None:
    raw = {
        "primary_target_role": "Data Analyst",
        "profile_writer": {
            "filters": {"target_titles": ["Backend Engineer", "data analyst"]}
        },
        "preferred_roles": ["Backend Engineer", "SRE"],
    }
    assert role_change.target_roles(raw, {"preferred_roles": ["ML Engineer"]}) == [
        "Data Analyst",
        "Backend Engineer",
        "ML Engineer",
        "SRE",
    ]


# ---------------------------------------------------------------------------
# Related or not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_role_words_are_related_without_asking(monkeypatch) -> None:
    async def no_llm(*_args, **_kwargs):
        raise AssertionError("not needed")

    monkeypatch.setattr(eve_v3, "_complete", no_llm)
    assert await role_change.roles_related(
        "Backend Developer", "Senior Backend Engineer", candidate_id="c", session_id="s"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "related"), [("NO", False), ("YES", True), ("yes\n", True)]
)
async def test_the_llm_decides_otherwise(monkeypatch, verdict, related) -> None:
    async def fake(*_args, **_kwargs):
        return verdict

    monkeypatch.setattr(eve_v3, "_complete", fake)
    assert (
        await role_change.roles_related(
            "Software Engineer", "Graphic Designer", candidate_id="c", session_id="s"
        )
        is related
    )


@pytest.mark.asyncio
async def test_a_failed_check_never_marks_the_candidate_down(monkeypatch) -> None:
    async def down(*_args, **_kwargs):
        raise HTTPException(status_code=503)

    monkeypatch.setattr(eve_v3, "_complete", down)
    assert await role_change.roles_related(
        "Accountant", "Data Scientist", candidate_id="c", session_id="s"
    )


# ---------------------------------------------------------------------------
# Role questions
# ---------------------------------------------------------------------------


def _context() -> eve_v3.ChatContext:
    return eve_v3.ChatContext("base", [], "", eve_v3.KnownFacts({"location": "Pune"}))


@pytest.mark.asyncio
async def test_role_questions_come_from_the_llm(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def fake(messages, **_kwargs):
        seen["payload"] = json.loads(messages[1]["content"])
        return (
            '{"questions": ["Which design tools do you use?", "not a question", '
            '"Have you designed anything for a client?", "Any courses?", "More?"]}'
        )

    monkeypatch.setattr(eve_v3, "_complete", fake)
    state = {
        "from": "Backend Engineer",
        "to": "Graphic Designer",
        "reason": "I love art",
    }
    questions = await role_change.role_questions(
        state, _context(), candidate_id="c", session_id="s"
    )
    assert questions == [
        "Which design tools do you use?",
        "Have you designed anything for a client?",
        "Any courses?",
    ]
    assert seen["payload"] == {
        "previous_role": "Backend Engineer",
        "new_role": "Graphic Designer",
        "why_switching": "I love art",
        "profile_already_says": {"location": "Pune"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["no json here", '{"questions": []}', None])
async def test_role_questions_fall_back_to_fixed_ones(monkeypatch, reply) -> None:
    async def fake(*_args, **_kwargs):
        if reply is None:
            raise HTTPException(status_code=503)
        return reply

    monkeypatch.setattr(eve_v3, "_complete", fake)
    state = {"from": "Backend Engineer", "to": "Graphic Designer"}
    assert await role_change.role_questions(
        state, _context(), candidate_id="c", session_id="s"
    ) == role_change.fallback_questions("Graphic Designer", "Backend Engineer")


# ---------------------------------------------------------------------------
# After the edit: the switch itself
# ---------------------------------------------------------------------------


ROLE_EDIT = command_service.CommandOutcome(
    status="applied",
    changes=[{"label": "Preferred roles", "section": "profile-preferred-roles"}],
)


@pytest.fixture
def switch_env(monkeypatch):
    state: dict[str, Any] = {
        "saved": [],
        "unlocked": 0,
        "related": False,
        "after_raw": {
            "profile_writer": {
                "filters": {"target_titles": ["Backend Engineer", "Graphic Designer"]}
            }
        },
    }

    class Service:
        @staticmethod
        async def _get_candidate_row(_cid):
            return {"raw_data": state["after_raw"]}

        @staticmethod
        def _parse_raw_data(value):
            return value or {}

    async def related(*_args, **_kwargs):
        return state["related"]

    async def save(cid, patch, *, switching_role=None):
        state["saved"].append((patch, switching_role))

    async def unlock_jobs():
        state["unlocked"] += 1

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(role_change, "roles_related", related)
    monkeypatch.setattr(role_change, "save_state", save)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])
    state["unlock"] = unlock_jobs
    return state


async def _after_edit(state, message, outcome=ROLE_EDIT):
    return await role_change.after_edit(
        message,
        outcome,
        candidate_id="c",
        session_id="s",
        before_raw={
            "profile_writer": {"filters": {"target_titles": ["Backend Engineer"]}}
        },
        preferences={},
        remember_unlock=state["unlock"],
    )


@pytest.mark.asyncio
async def test_an_unrelated_switch_asks_why_and_keeps_jobs_open(switch_env) -> None:
    result = await _after_edit(switch_env, "I want to switch to graphic design")
    assert result.reply == (
        "I've made Graphic Designer your main target role. That's quite a change "
        "from Backend Engineer, so your profile strength may dip until your "
        "profile shows Graphic Designer experience; your New jobs stay open. "
        "What's drawing you to Graphic Designer?"
    )
    assert result.fields == {"kind": role_change.SWITCH_KIND}
    assert switch_env["unlocked"] == 1
    [(patch, switching)] = switch_env["saved"]
    assert switching == "Graphic Designer"
    assert patch["from"] == "Backend Engineer" and patch["to"] == "Graphic Designer"
    assert patch["related"] is False and patch["stage"] == role_change.WHY_STAGE


@pytest.mark.asyncio
async def test_a_related_switch_just_confirms(switch_env) -> None:
    switch_env["related"] = True
    result = await _after_edit(switch_env, "I want to switch to graphic design")
    assert result.reply == ""
    assert "closely related" in result.note and "Graphic Designer" in result.note
    assert switch_env["unlocked"] == 0
    [(patch, switching)] = switch_env["saved"]
    assert switching == "Graphic Designer" and patch["stage"] == role_change.DONE_STAGE


@pytest.mark.asyncio
async def test_other_edits_are_not_switches(switch_env) -> None:
    skills = command_service.CommandOutcome(
        status="applied", changes=[{"label": "Skills", "section": "profile-skills"}]
    )
    assert await _after_edit(switch_env, "switch Kafka to RabbitMQ", skills) is None
    assert await _after_edit(switch_env, "Also add Graphic Designer") is None
    assert switch_env["saved"] == []


# ---------------------------------------------------------------------------
# The questions, one per turn
# ---------------------------------------------------------------------------


@pytest.fixture
def question_env(monkeypatch):
    state: dict[str, Any] = {"saved": []}

    async def save(cid, patch, *, switching_role=None):
        state["saved"].append(patch)

    async def questions(*_args, **_kwargs):
        return ["Which design tools do you use?", "Any design courses?"]

    monkeypatch.setattr(role_change, "save_state", save)
    monkeypatch.setattr(role_change, "role_questions", questions)
    monkeypatch.setattr(eve_v3, "_choose_wording", lambda options: options[0])
    return state


def _raw(**state: Any) -> dict[str, Any]:
    base = {"from": "Backend Engineer", "to": "Graphic Designer", "related": False}
    return {"role_change": {**base, **state}}


async def _answer(message, raw, *, edited=False):
    return await role_change.handle_turn(
        message, _context(), candidate_id="c", session_id="s", raw=raw, edited=edited
    )


@pytest.mark.asyncio
async def test_the_reason_leads_to_the_first_question(question_env) -> None:
    result = await _answer("I have always loved design", _raw(stage="why"))
    assert result.reply == (
        "Thanks, that helps. A few quick questions so your profile shows your "
        "fit for Graphic Designer. Which design tools do you use?"
    )
    [saved] = question_env["saved"]
    assert saved["reason"] == "I have always loved design"
    assert saved["stage"] == role_change.QUESTIONS_STAGE and saved["next"] == 0


@pytest.mark.asyncio
async def test_each_answer_is_kept_and_the_next_question_asked(question_env) -> None:
    raw = _raw(
        stage="questions",
        questions=["Which design tools do you use?", "Any design courses?"],
        next=0,
        answers=[],
    )
    result = await _answer("Figma and Illustrator", raw, edited=True)
    assert (
        result.reply
        == "I've added that to your profile. Thanks, noted. Any design courses?"
    )
    [saved] = question_env["saved"]
    assert saved["answers"] == [
        {
            "question": "Which design tools do you use?",
            "answer": "Figma and Illustrator",
        }
    ]
    assert saved["next"] == 1


@pytest.mark.asyncio
async def test_the_last_answer_finishes_the_switch(question_env) -> None:
    raw = _raw(
        stage="questions",
        questions=["Which design tools do you use?", "Any design courses?"],
        next=1,
        answers=[{"question": "Which design tools do you use?", "answer": "Figma"}],
    )
    result = await _answer("A Coursera UX course", raw)
    assert result.reply.startswith(
        "Thanks, that's everything I needed. I'll add your answers to your "
        "profile so it reflects your move into Graphic Designer"
    )
    [saved] = question_env["saved"]
    assert saved["stage"] == role_change.DONE_STAGE
    assert len(saved["answers"]) == 2


@pytest.mark.asyncio
async def test_skipping_ends_the_questions(question_env) -> None:
    result = await _answer("skip", _raw(stage="questions", questions=["Q?"], next=0))
    assert result.reply.startswith("No problem, we can come back to this anytime.")
    assert question_env["saved"][0]["stage"] == role_change.DONE_STAGE


@pytest.mark.asyncio
async def test_a_question_back_is_answered_by_eve_who_asks_again(question_env) -> None:
    raw = _raw(stage="questions", questions=["Which design tools do you use?"], next=0)
    result = await _answer("Do I need a portfolio for this?", raw)
    assert result.reply == ""
    assert "Which design tools do you use?" in result.note
    assert question_env["saved"] == []


@pytest.mark.asyncio
async def test_nothing_happens_without_an_open_switch(question_env) -> None:
    assert await _answer("hello", {}) is None
    assert await _answer("hello", _raw(stage="done")) is None


# ---------------------------------------------------------------------------
# Profile meter: only an unrelated switch lowers Skills, Recent work and Domain
# ---------------------------------------------------------------------------


def _switched(role: str, related: bool | None, demonstrated: list[str]):
    writer = _writer(filters__target_titles=[role])
    extra: dict[str, Any] = {}
    if related is not None:
        extra["role_change"] = {
            "from": "Backend Engineer",
            "to": role,
            "related": related,
        }
    candidate = _candidate(writer, **extra)
    candidate["raw_data"]["eve_ai"]["role_evaluation"] = {
        "role": role,
        "competencies": [
            {"name": "Figma", "importance": "required", "evidence_expected": ""},
            {"name": "Typography", "importance": "required", "evidence_expected": ""},
        ],
        "demonstrated": demonstrated,
        "missing": [],
        "partially_demonstrated": [],
        "underrepresented": [],
        "questions": [],
        "confidence": 0.8,
        "evidence_fingerprint": evidence_fingerprint(candidate, role),
    }
    return calculate_profile_strength_v2(candidate, candidate["raw_data"], None)


def test_an_unrelated_switch_lowers_recent_work_and_domain() -> None:
    related = _switched("Graphic Designer", True, [])
    unrelated = _switched("Graphic Designer", False, [])
    assert unrelated["percent"] < related["percent"]
    for dim in ("recent_impact", "domain_scope"):
        assert (
            unrelated["dimensions"][dim]["score"] < related["dimensions"][dim]["score"]
        )
    assert unrelated["dimensions"]["recent_impact"]["score"] == 50
    assert unrelated["dimensions"]["domain_scope"]["score"] == 60
    assert "Graphic Designer" in unrelated["dimensions"]["recent_impact"]["gap"]
    # Skills are judged against the role either way.
    assert (
        unrelated["dimensions"]["skills_depth"] == related["dimensions"]["skills_depth"]
    )


def test_without_a_switch_record_the_meter_is_unchanged() -> None:
    assert _switched("Graphic Designer", None, []) == _switched(
        "Graphic Designer", True, []
    )


def test_evidence_for_the_new_role_wins_the_points_back() -> None:
    none = _switched("Graphic Designer", False, [])
    half = _switched("Graphic Designer", False, ["Figma"])
    full = _switched("Graphic Designer", False, ["Figma", "Typography"])
    assert none["percent"] < half["percent"] < full["percent"]
    assert half["dimensions"]["recent_impact"]["score"] == 75
    assert (
        full["dimensions"]["domain_scope"]
        == _switched("Graphic Designer", True, ["Figma", "Typography"])["dimensions"][
            "domain_scope"
        ]
    )


def test_a_stale_switch_record_for_another_role_is_ignored() -> None:
    writer = _writer(filters__target_titles=["Graphic Designer"])
    candidate = _candidate(writer, role_change={"to": "Data Analyst", "related": False})
    assert profile_meter_unrelated(candidate) is False


def profile_meter_unrelated(candidate: dict[str, Any]) -> bool:
    from app.profile.profile_meter import unrelated_switch

    return unrelated_switch(candidate["raw_data"], "Graphic Designer")


# ---------------------------------------------------------------------------
# New jobs stays open
# ---------------------------------------------------------------------------


def test_new_jobs_stays_open_once_unlocked(monkeypatch) -> None:
    import app.jobs.router as jobs_router
    import profile_strength_service

    monkeypatch.setattr(
        profile_strength_service,
        "calculate_profile_strength_v2",
        lambda _c: {"percent": 40},
    )
    assert jobs_router._roles_are_open({"raw_data": {}}) is False
    assert jobs_router._roles_are_open(
        {"raw_data": {unlock.UNLOCKED_KEY: "2026-12-01"}}
    )
    assert jobs_router._roles_are_open(
        {"raw_data": json.dumps({unlock.UNLOCKED_KEY: "2026-12-01"})}
    )


def test_the_meter_keeps_new_jobs_open_once_unlocked() -> None:
    writer = _writer(filters__target_titles=[], filters__base_location={})
    locked = _candidate(copy.deepcopy(writer))
    opened = _candidate(copy.deepcopy(writer), jobs_unlocked_at="2026-12-01")
    assert (
        calculate_profile_strength_v2(locked, locked["raw_data"], None)["roles_open"]
        is False
    )
    assert (
        calculate_profile_strength_v2(opened, opened["raw_data"], None)["roles_open"]
        is True
    )


@pytest.mark.asyncio
async def test_remember_unlock_records_once_and_never_fails() -> None:
    statements: list[str] = []

    class Db:
        async def execute(self, statement, params):
            statements.append(str(statement))

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    await unlock.remember_unlock(Db, "c")
    [sql] = statements
    assert "jobs_unlocked_at" in sql and "NOT (" in sql

    class Broken:
        async def __aenter__(self):
            raise RuntimeError("db down")

        async def __aexit__(self, *_args):
            return False

    await unlock.remember_unlock(Broken, "c")


# ---------------------------------------------------------------------------
# Runner: the saved role is evaluated, not the one from before the run
# ---------------------------------------------------------------------------


@pytest.fixture
def runner_env(monkeypatch):
    state: dict[str, Any] = {"evaluated": [], "patches": [], "candidate": None}

    class Db:
        async def execute(self, statement, params):
            state["patches"].append(json.loads(params["patch"]))

        def begin(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def get_row(_cid):
        return state["candidate"]

    async def no_bump(*_args):
        return None

    async def evaluate(_client, _model, inputs):
        state["evaluated"].append(inputs)
        return {"role": inputs["PRIMARY_TARGET_ROLE"], "fresh": True}

    monkeypatch.setattr(
        eve_runner,
        "_dependencies",
        eve_runner.EveRunnerDependencies(
            session_factory=Db,
            client=object(),
            model="m",
            get_candidate_row=get_row,
            increment_matching_profile_revision=no_bump,
        ),
    )
    monkeypatch.setattr(eve_runner.eve_ai, "run_role_evaluation", evaluate)
    return state


def _runner_candidate(role: str, evaluated_role: str) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "skills": ["Python"],
        "raw_data": {"primary_target_role": role, "eve_ai": {}},
    }
    candidate["raw_data"]["eve_ai"]["role_evaluation"] = {
        "role": evaluated_role,
        "competencies": [],
        "demonstrated": [],
        "missing": [],
        "partially_demonstrated": [],
        "underrepresented": [],
        "questions": [],
        "confidence": 0.5,
        "evidence_fingerprint": evidence_fingerprint(candidate, evaluated_role),
    }
    return candidate


@pytest.mark.asyncio
async def test_a_stale_evaluation_is_redone_for_the_saved_role(runner_env) -> None:
    runner_env["candidate"] = _runner_candidate("Graphic Designer", "Backend Engineer")
    assert await eve_runner.refresh_role_evaluation("c") is True
    [inputs] = runner_env["evaluated"]
    assert inputs["PRIMARY_TARGET_ROLE"] == "Graphic Designer"
    assert inputs["ROLE_EVIDENCE_FINGERPRINT"] == evidence_fingerprint(
        runner_env["candidate"], "Graphic Designer"
    )
    assert runner_env["patches"] == [
        {"role_evaluation": {"role": "Graphic Designer", "fresh": True}}
    ]


@pytest.mark.asyncio
async def test_a_current_evaluation_is_kept(runner_env) -> None:
    runner_env["candidate"] = _runner_candidate("Graphic Designer", "Graphic Designer")
    assert await eve_runner.refresh_role_evaluation("c") is False
    assert runner_env["evaluated"] == []


@pytest.mark.asyncio
async def test_a_failed_re_evaluation_keeps_the_last_one(
    runner_env, monkeypatch
) -> None:
    runner_env["candidate"] = _runner_candidate("Graphic Designer", "Backend Engineer")

    async def broken(*_args):
        raise ValueError("bad output")

    monkeypatch.setattr(eve_runner.eve_ai, "run_role_evaluation", broken)
    assert await eve_runner.refresh_role_evaluation("c") is False
    assert runner_env["patches"] == []


# ---------------------------------------------------------------------------
# chat_turn wiring
# ---------------------------------------------------------------------------


@pytest.fixture
def chat_env(monkeypatch):
    from app.profile import eve_runner as runner

    state: dict[str, Any] = {"saved": None, "after": [], "handled": [], "notes": []}

    class Service:
        @staticmethod
        async def _load_chat_window(*_args):
            return []

        @staticmethod
        async def _save_chat_window(_cid, _sid, messages):
            state["saved"] = messages

        @staticmethod
        async def _get_candidate_row(_cid):
            return {"raw_data": {"primary_target_role": "Backend Engineer"}}

        @staticmethod
        def _parse_raw_data(value):
            return value or {}

        class ChatResponse:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

    async def commands(*_args, **_kwargs):
        return state.get("outcome", command_service.CommandOutcome(status="none"))

    async def prefs(_cid):
        return {}

    async def fake_context(_cid):
        return _context()

    async def generate(context, *_args, **_kwargs):
        state["notes"].append(context.system_prompt)
        return "Eve's own reply. What else can I help with?"

    async def fake_queue(*_args, **_kwargs):
        return 1

    async def after(message, outcome, **kwargs):
        state["after"].append(kwargs["before_raw"])
        return state.get("switch")

    async def handle(message, context, **kwargs):
        state["handled"].append(kwargs)
        return state.get("question")

    monkeypatch.setattr(eve_v3, "_service", lambda: Service)
    monkeypatch.setattr(eve_v3, "_run_profile_commands", commands)
    monkeypatch.setattr(eve_v3, "_load_preferences", prefs)
    monkeypatch.setattr(eve_v3, "build_context", fake_context)
    monkeypatch.setattr(eve_v3, "_generate", generate)
    monkeypatch.setattr(runner, "request_profile_ai", fake_queue)
    monkeypatch.setattr(role_change, "after_edit", after)
    monkeypatch.setattr(role_change, "handle_turn", handle)
    return state


def _request(message: str):
    class Request:
        candidate_id = "c"
        session_id = "s"
        request_id = None
        messages = [type("M", (), {"role": "user", "content": message})]

    return Request()


@pytest.mark.asyncio
async def test_chat_turn_uses_the_switch_reply_and_stores_its_kind(chat_env) -> None:
    chat_env["switch"] = role_change.TurnResult(
        "What's drawing you to Graphic Designer?", {"kind": role_change.SWITCH_KIND}
    )
    response = await eve_v3.chat_turn(_request("switch me to graphic design"))
    assert response.reply == "What's drawing you to Graphic Designer?"
    assert chat_env["saved"][-1]["kind"] == role_change.SWITCH_KIND
    assert chat_env["after"] == [{"primary_target_role": "Backend Engineer"}]
    assert chat_env["handled"] == []


@pytest.mark.asyncio
async def test_chat_turn_passes_a_related_switch_note_to_eve(chat_env) -> None:
    chat_env["switch"] = role_change.TurnResult("", note="\n\nRole switch: related.")
    response = await eve_v3.chat_turn(_request("switch me to platform engineering"))
    assert response.reply.startswith("Eve's own reply.")
    assert "Role switch: related." in chat_env["notes"][0]
    assert "kind" not in chat_env["saved"][-1]


@pytest.mark.asyncio
async def test_chat_turn_hands_answers_to_the_switch_questions(chat_env) -> None:
    chat_env["question"] = role_change.TurnResult(
        "Thanks, noted. Any design courses?", {"kind": role_change.QUESTION_KIND}
    )
    response = await eve_v3.chat_turn(_request("Figma and Illustrator"))
    assert response.reply == "Thanks, noted. Any design courses?"
    [handled] = chat_env["handled"]
    assert handled["raw"] == {"primary_target_role": "Backend Engineer"}
    assert handled["edited"] is False


@pytest.mark.asyncio
async def test_a_better_jobs_request_skips_the_switch_questions(
    chat_env, monkeypatch
) -> None:
    from app.chat import better_jobs

    async def jobs(*_args, **_kwargs):
        return better_jobs.TurnResult("Here are new matches. Want a walkthrough?", {})

    monkeypatch.setattr(better_jobs, "handle_turn", jobs)
    response = await eve_v3.chat_turn(_request("show me better jobs"))
    assert response.reply == "Here are new matches. Want a walkthrough?"
    assert chat_env["handled"] == []
