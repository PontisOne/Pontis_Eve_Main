"""Explicit chat profile commands: exact edits, everywhere, and never undone."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from app.chat import eve_v3
from app.profile import command_planner, command_service, commands
from app.profile.command_service import CommandOutcome


@pytest.mark.parametrize(
    ("sent", "saved"),
    [("false", False), ("no", False), (False, False), ("true", True), (True, True)],
)
def test_a_no_to_relocating_is_never_saved_as_a_yes(sent: Any, saved: bool) -> None:
    planned = {"op": "set_field", "field": "willing_to_relocate", "value": sent}
    command = commands.resolve(planned, {"willing_to_relocate": None})
    assert command.op["value"] is saved
    preferences: dict[str, Any] = {}
    commands.apply_to_preferences(preferences, command.op)
    assert preferences["willing_to_relocate"] is saved


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _payload() -> dict[str, Any]:
    return {
        "name": "Asha",
        "headline": "Backend Engineer at Viral Bug",
        "bio": "Backend engineer at Viral Bug building Python services.",
        "location": "Pune",
        "availability": "60 days",
        "keySkills": ["Python", "Java"],
        "certifications": ["AWS Certification"],
        "preferred_roles": ["Backend Engineer"],
        "employment_types": ["Full-time"],
        "experience": [
            {
                "id": "exp-0",
                "title": "Backend Engineer",
                "company": "Viral Bug",
                "start_date": "2022-01",
                "end_date": "",
                "dates": "2022-01 — Present",
                "description": "Builds APIs.\nLed migration to FastAPI.\nWrote tests.",
            },
            {
                "id": "exp-1",
                "title": "Intern",
                "company": "TCS",
                "start_date": "2020-01",
                "end_date": "2021-01",
                "dates": "2020-01 — 2021-01",
                "description": "Fixed bugs in billing.",
            },
        ],
        "education": [
            {"id": "edu-0", "degree": "BTech", "institution": "VIT", "end_date": "2020"}
        ],
    }


def _writer() -> dict[str, Any]:
    return {
        "display": {
            "headline": "Backend Engineer at Viral Bug",
            "summary": "Backend engineer at Viral Bug building Python services.",
            "highlights": [],
            "experience": [
                {
                    "kind": "job",
                    "title": "Backend Engineer",
                    "company": "Viral Bug",
                    "start": "2022-01",
                    "end": "present",
                    "scope": "Builds APIs",
                    "bullets": [
                        {"text": "Led migration to FastAPI", "number_status": "none"},
                        {"text": "Wrote tests", "number_status": "none"},
                    ],
                },
                {
                    "kind": "internship",
                    "title": "Intern",
                    "company": "TCS",
                    "start": "2020-01",
                    "end": "2021-01",
                    "scope": "Fixed bugs in billing",
                    "bullets": [],
                },
            ],
            "skills": [{"name": "Python"}, {"name": "Java"}],
            "education": [
                {"credential": "BTech", "institution": "VIT", "year": "2020"}
            ],
            "certifications": [{"name": "AWS Certification"}],
        },
        "filters": {
            "target_titles": ["Backend Engineer"],
            "employment_types": ["full_time"],
        },
        "semantic_documents": [
            {
                "type": "role",
                "ref": "Viral Bug|2022-01",
                "text": "At Viral Bug the candidate builds APIs.",
            }
        ],
    }


def _resolve(
    planned: dict[str, Any], payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    return commands.resolve(planned, commands.build_view(payload or _payload())).op


def _lines(record: dict[str, Any]) -> list[str]:
    return commands.split_lines(record["description"])


# ---------------------------------------------------------------------------
# View and resolution
# ---------------------------------------------------------------------------


def test_view_numbers_every_visible_line() -> None:
    view = commands.build_view(_payload())
    role = view["experience"][0]
    assert role["id"] == "exp-0"
    assert role["end"] == "present"
    assert [line["line"] for line in role["lines"]] == [1, 2, 3]
    assert role["lines"][1]["text"] == "Led migration to FastAPI."


def test_resolution_names_records_by_identity_not_position() -> None:
    op = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 2, "text": "Shipped X"}
    )
    assert op["role"] == {
        "company": "Viral Bug",
        "title": "Backend Engineer",
        "start": "2022-01",
    }
    assert op["old"] == "Led migration to FastAPI."
    assert op["index"] == 1


@pytest.mark.parametrize(
    ("planned", "message"),
    [
        ({"op": "set_line", "role_id": "exp-0", "line": 9, "text": "x"}, "no line 9"),
        (
            {"op": "set_line", "role_id": "exp-7", "line": 1, "text": "x"},
            "couldn't find that role",
        ),
        (
            {"op": "set_line", "role_id": "exp-0", "line": 1, "text": " "},
            "What should the new line say",
        ),
        ({"op": "remove_item", "field": "skills", "value": "Go"}, 'I don\'t see "Go"'),
        (
            {"op": "replace_text", "find": "Infosys", "replace": "Pontis"},
            'couldn\'t find "Infosys"',
        ),
        ({"op": "set_field", "field": "email", "value": "a@b.co"}, "can't be edited"),
        (
            {"op": "add_item", "field": "employment_types", "value": "gig"},
            "Employment type must",
        ),
        ({"op": "add_role", "value": {"title": "Lead"}}, "job title and the company"),
        ({"op": "explode"}, "couldn't work out"),
    ],
)
def test_unresolvable_requests_explain_why(planned, message) -> None:
    with pytest.raises(commands.CommandError, match=message):
        commands.resolve(planned, commands.build_view(_payload()))


@pytest.mark.parametrize(
    "value",
    [
        "Call me on +91 98765 43210",
        "Mail asha@example.com",
        "I am married with two kids",
        "Born on 1 May 1995",
    ],
)
def test_personal_data_is_refused_even_on_request(value) -> None:
    op = _resolve({"op": "set_field", "field": "summary", "value": value})
    with pytest.raises(commands.CommandError, match="never include"):
        commands.check_allowed(op)


def test_removals_are_always_allowed() -> None:
    commands.check_allowed(
        _resolve({"op": "remove_line", "role_id": "exp-1", "line": 1})
    )


# ---------------------------------------------------------------------------
# Exactly one line, exact wording
# ---------------------------------------------------------------------------


def test_set_line_changes_only_that_line_in_every_store() -> None:
    op = _resolve(
        {
            "op": "set_line",
            "role_id": "exp-0",
            "line": 2,
            "text": "Built a FastAPI service handling 2M requests/day",
        }
    )
    payload = _payload()
    writer = _writer()
    legacy = commands.LegacyState(
        columns={"work_experience": copy.deepcopy(_payload()["experience"])},
        raw={},
        parsed={},
    )
    assert commands.apply_to_payload(payload, op)
    commands.apply_to_writer(writer, op)
    commands.apply_to_legacy(legacy, op)

    assert _lines(payload["experience"][0]) == [
        "Builds APIs.",
        "Built a FastAPI service handling 2M requests/day",
        "Wrote tests.",
    ]
    role = writer["display"]["experience"][0]
    assert role["scope"] == "Builds APIs"
    assert [bullet["text"] for bullet in role["bullets"]] == [
        "Built a FastAPI service handling 2M requests/day",
        "Wrote tests",
    ]
    assert role["bullets"][0]["number_status"] == "stated"
    assert (
        _lines(legacy.columns["work_experience"][0])[1]
        == "Built a FastAPI service handling 2M requests/day"
    )
    # The other role is untouched.
    assert payload["experience"][1] == _payload()["experience"][1]


def test_line_inside_a_multi_sentence_bullet_is_edited_alone() -> None:
    payload = _payload()
    payload["experience"][0]["description"] = (
        "Owns billing. Runs on-call.\nWrote tests."
    )
    op = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 2, "text": "Leads on-call"},
        payload,
    )
    commands.apply_to_payload(payload, op)
    assert (
        payload["experience"][0]["description"]
        == "Owns billing. Leads on-call\nWrote tests."
    )


def test_add_and_remove_lines() -> None:
    payload = _payload()
    add = _resolve(
        {
            "op": "add_line",
            "role_id": "exp-0",
            "text": "Mentors two juniors",
            "after_line": 1,
        },
        payload,
    )
    commands.apply_to_payload(payload, add)
    assert _lines(payload["experience"][0])[1] == "Mentors two juniors"
    remove = _resolve({"op": "remove_line", "role_id": "exp-0", "line": 4}, payload)
    commands.apply_to_payload(payload, remove)
    assert _lines(payload["experience"][0]) == [
        "Builds APIs.",
        "Mentors two juniors",
        "Led migration to FastAPI.",
    ]
    top = _resolve(
        {"op": "add_line", "role_id": "exp-1", "text": "First", "after_line": 0},
        payload,
    )
    commands.apply_to_payload(payload, top)
    assert _lines(payload["experience"][1])[0] == "First"


# ---------------------------------------------------------------------------
# Everywhere
# ---------------------------------------------------------------------------


def test_rename_reaches_every_store_including_search_documents() -> None:
    op = _resolve({"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"})
    payload, writer = _payload(), _writer()
    legacy = commands.LegacyState(
        columns={
            "current_role": "Backend Engineer at Viral Bug",
            "summary": "At Viral Bug.",
            "work_experience": copy.deepcopy(_payload()["experience"]),
        },
        raw={},
        parsed={"work_experience": [{"company": "Viral Bug"}]},
    )
    commands.apply_to_payload(payload, op)
    commands.apply_to_writer(writer, op)
    commands.apply_to_legacy(legacy, op)

    assert "Viral Bug" not in json.dumps(payload)
    assert payload["headline"] == "Backend Engineer at Pontis"
    assert payload["experience"][0]["company"] == "Pontis"
    assert "Viral Bug" not in json.dumps(writer)
    assert writer["semantic_documents"][0]["ref"] == "Pontis|2022-01"
    assert "Viral Bug" not in json.dumps(legacy.columns)
    assert legacy.parsed["work_experience"][0]["company"] == "Pontis"


def test_rename_matches_whole_words_only() -> None:
    payload = _payload()
    payload["keySkills"] = ["Java", "JavaScript"]
    commands.apply_to_payload(
        payload,
        _resolve({"op": "replace_text", "find": "Java", "replace": "Kotlin"}, payload),
    )
    assert payload["keySkills"] == ["Kotlin", "JavaScript"]


def test_rename_to_a_longer_name_containing_the_old_is_idempotent() -> None:
    payload = _payload()
    op = _resolve(
        {"op": "replace_text", "find": "Viral Bug", "replace": "Viral Bug Labs"},
        payload,
    )
    for _ in range(3):
        commands.apply_to_payload(payload, op)
    assert payload["headline"] == "Backend Engineer at Viral Bug Labs"


# ---------------------------------------------------------------------------
# Never undone: replay over a writer run that reverted the edit
# ---------------------------------------------------------------------------


def test_replay_restores_edits_a_writer_run_reverted_and_is_idempotent() -> None:
    overrides = [
        _resolve(
            {
                "op": "set_line",
                "role_id": "exp-0",
                "line": 2,
                "text": "Built the 2M req/day API",
            }
        ),
        _resolve({"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"}),
        _resolve({"op": "remove_item", "field": "skills", "value": "Java"}),
        _resolve(
            {"op": "set_field", "field": "headline", "value": "Senior Backend Engineer"}
        ),
    ]
    reverted = _writer()  # a fresh run built from the old resume
    commands.replay(reverted, overrides, commands.apply_to_writer)
    display = reverted["display"]
    assert display["headline"] == "Senior Backend Engineer"
    assert display["experience"][0]["company"] == "Pontis"
    assert display["experience"][0]["bullets"][0]["text"] == "Built the 2M req/day API"
    assert [skill["name"] for skill in display["skills"]] == ["Python"]

    again = copy.deepcopy(reverted)
    commands.replay(again, overrides, commands.apply_to_writer)
    assert again == reverted


def test_set_line_replay_survives_a_reworded_line() -> None:
    op = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 2, "text": "Shipped the API"}
    )
    writer = _writer()
    writer["display"]["experience"][0]["bullets"][0]["text"] = (
        "Moved services to FastAPI"
    )
    commands.apply_to_writer(writer, op)
    assert writer["display"]["experience"][0]["bullets"][0]["text"] == "Shipped the API"


def test_role_field_change_replays_after_it_landed() -> None:
    op = _resolve(
        {
            "op": "set_role_field",
            "role_id": "exp-1",
            "field": "company",
            "value": "Tata Consultancy",
        }
    )
    payload = _payload()
    for _ in range(2):
        assert commands.apply_to_payload(payload, op)
    assert payload["experience"][1]["company"] == "Tata Consultancy"


def test_dates_are_recomputed_when_a_role_date_changes() -> None:
    payload = _payload()
    commands.apply_to_payload(
        payload,
        _resolve(
            {
                "op": "set_role_field",
                "role_id": "exp-1",
                "field": "end",
                "value": "2021-06",
            }
        ),
    )
    assert payload["experience"][1]["dates"] == "2020-01 — 2021-06"


def test_add_and_remove_roles_and_education() -> None:
    payload, writer = _payload(), _writer()
    add = _resolve(
        {
            "op": "add_role",
            "value": {
                "title": "Lead",
                "company": "Pontis",
                "start": "2025-01",
                "end": "present",
                "lines": ["Leads"],
            },
        }
    )
    remove = _resolve({"op": "remove_role", "role_id": "exp-1"})
    edu = _resolve(
        {
            "op": "set_education_field",
            "education_id": "edu-0",
            "field": "degree",
            "value": "B.Tech CSE",
        }
    )
    for op in (add, remove, edu, add):
        commands.apply_to_payload(payload, op)
        commands.apply_to_writer(writer, op)
    assert [role["company"] for role in payload["experience"]] == [
        "Pontis",
        "Viral Bug",
    ]
    assert [role["company"] for role in writer["display"]["experience"]] == [
        "Pontis",
        "Viral Bug",
    ]
    assert writer["display"]["experience"][0]["bullets"][0]["text"] == "Leads"
    assert payload["education"][0]["degree"] == "B.Tech CSE"
    assert writer["display"]["education"][0]["credential"] == "B.Tech CSE"


# ---------------------------------------------------------------------------
# Lists, preferences and certifications
# ---------------------------------------------------------------------------


def test_lists_and_preferences_follow_the_candidate() -> None:
    payload, writer = _payload(), _writer()
    legacy = commands.LegacyState(
        columns={"skills": ["Python", "Java"]}, raw={}, parsed={}
    )
    preferences = {
        "employment_types": ["Full-time"],
        "preferred_roles": ["Backend Engineer"],
    }
    ops = [
        _resolve({"op": "add_item", "field": "skills", "value": "Docker"}),
        _resolve({"op": "add_item", "field": "employment_types", "value": "contract"}),
        _resolve(
            {
                "op": "remove_item",
                "field": "preferred_roles",
                "value": "backend engineer",
            }
        ),
        _resolve({"op": "set_field", "field": "remote_preference", "value": "remote"}),
    ]
    for op in ops:
        commands.apply_to_payload(payload, op)
        commands.apply_to_writer(writer, op)
        commands.apply_to_legacy(legacy, op)
        commands.apply_to_preferences(preferences, op)
    assert payload["keySkills"] == ["Python", "Java", "Docker"]
    assert legacy.columns["skills"] == ["Python", "Java", "Docker"]
    assert writer["display"]["skills"][-1]["source"] == "candidate"
    assert writer["filters"]["employment_types"] == ["full_time", "contract"]
    assert preferences["employment_types"] == ["Full-time", "Contract"]
    assert preferences["preferred_roles"] == []
    assert writer["filters"]["target_titles"] == []
    assert payload["remote_preference"] == "Remote"
    assert writer["filters"]["work_modes"] == ["remote"]
    assert preferences["remote_preference"] == "Remote"


def test_certification_removal_leaves_a_tombstone_and_readding_clears_it() -> None:
    legacy = commands.LegacyState(
        columns={}, raw={"certifications": ["AWS Certification"]}, parsed={}
    )
    remove = _resolve(
        {"op": "remove_item", "field": "certifications", "value": "aws certification"}
    )
    commands.apply_to_legacy(legacy, remove)
    assert legacy.raw["certifications"] == []
    assert legacy.raw["certifications_removed"] == ["AWS Certification"]
    commands.apply_to_legacy(legacy, {**remove, "type": "add_item"})
    assert legacy.raw["certifications"] == ["AWS Certification"]
    assert legacy.raw["certifications_removed"] == []


def test_adding_an_existing_item_reports_unchanged() -> None:
    command = commands.resolve(
        {"op": "add_item", "field": "skills", "value": "python"},
        commands.build_view(_payload()),
    )
    assert command.change["unchanged"] is True


# ---------------------------------------------------------------------------
# Override bookkeeping
# ---------------------------------------------------------------------------


def test_newer_overrides_supersede_older_ones() -> None:
    first = _resolve({"op": "set_field", "field": "headline", "value": "A"})
    second = _resolve({"op": "set_field", "field": "headline", "value": "B"})
    add = _resolve({"op": "add_item", "field": "skills", "value": "Docker"})
    remove = {**add, "type": "remove_item", "id": "x"}
    merged = commands.merge_overrides([first, add], [second, remove])
    assert merged == [second, remove]


def test_editing_a_line_again_drops_the_previous_edit_of_it() -> None:
    payload = _payload()
    first = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 2, "text": "Version one"},
        payload,
    )
    commands.apply_to_payload(payload, first)
    second = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 2, "text": "Version two"},
        payload,
    )
    assert commands.merge_overrides([first], [second]) == [second]


def test_manual_editor_save_wins_over_earlier_chat_overrides() -> None:
    raw = {
        "candidate_overrides": [
            _resolve({"op": "set_field", "field": "summary", "value": "Chat summary"}),
            _resolve({"op": "set_line", "role_id": "exp-0", "line": 1, "text": "x"}),
            _resolve({"op": "add_item", "field": "skills", "value": "Docker"}),
        ]
    }
    command_service.drop_overrides_for_manual_edit(raw, {"bio", "work_experience"})
    assert [op["type"] for op in raw["candidate_overrides"]] == ["add_item"]


def test_payload_enforcement_reads_overrides_from_the_row() -> None:
    payload = _payload()
    op = _resolve({"op": "set_field", "field": "headline", "value": "Staff Engineer"})
    command_service.apply_overrides_to_payload(
        payload, {"raw_data": json.dumps({"candidate_overrides": [op]})}
    )
    assert payload["headline"] == "Staff Engineer"


# ---------------------------------------------------------------------------
# Planner parsing
# ---------------------------------------------------------------------------


def test_planner_parse_accepts_fenced_json_and_drops_unknown_ops() -> None:
    parsed = command_planner._parse(
        '```json\n{"intent":"edit","operations":[{"op":"set_field","field":"name","value":"A"},'
        '{"op":"hack"}],"clarification":null,"refusal":null}\n```'
    )
    assert parsed["operations"] == [{"op": "set_field", "field": "name", "value": "A"}]
    assert parsed["invalid_operations"] == 1


@pytest.mark.asyncio
async def test_planner_retries_once_then_gives_up() -> None:
    calls = []

    async def complete(_messages):
        calls.append(1)
        return "not json"

    with pytest.raises(command_planner.PlannerUnavailable):
        await command_planner.plan("hi", {}, [], complete)
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Persistence: one transaction over every store, then verification
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, row: Any = None, mapping: dict | None = None) -> None:
        self._row, self._mapping = row, mapping

    def fetchone(self) -> Any:
        return self._row

    def mappings(self) -> _Result:
        return _Result(self._mapping)


class _FakeDB:
    """In-memory candidates + candidate_preferences rows."""

    def __init__(self, row: dict[str, Any], prefs: dict[str, Any] | None) -> None:
        self.row, self.prefs, self.statements = row, prefs, []

    def __call__(self) -> _FakeDB:
        return self

    async def __aenter__(self) -> _FakeDB:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> _FakeDB:
        return self

    async def execute(self, statement: Any, params: dict | None = None) -> _Result:
        sql = " ".join(str(statement).split())
        params = params or {}
        self.statements.append(sql)
        if sql.startswith("SELECT raw_data->'candidate_overrides'"):
            return _Result((self.row["raw_data"].get("candidate_overrides"),))
        if sql.startswith("SELECT name,"):
            return _Result(mapping=copy.deepcopy(self.row))
        if sql.startswith("SELECT") and "candidate_preferences" in sql:
            return _Result(mapping=copy.deepcopy(self.prefs))
        if sql.startswith("UPDATE candidates"):
            for name, value in params.items():
                if name in {"skills", "work_experience", "education"}:
                    self.row[name] = json.loads(value)
                elif name == "raw_data":
                    self.row["raw_data"] = json.loads(value)
                elif name == "parsed":
                    self.row["parsed_resume_json"] = json.loads(value)
                elif name != "cid":
                    self.row[name] = value
        elif sql.startswith("UPDATE candidate_preferences"):
            for name, value in params.items():
                if name != "cid":
                    self.prefs[name] = (
                        json.loads(value)
                        if name
                        in {
                            "preferred_roles",
                            "preferred_locations",
                            "employment_types",
                        }
                        else value
                    )
        return _Result()


def _db() -> _FakeDB:
    payload = _payload()
    return _FakeDB(
        {
            "name": "Asha",
            "current_role": "Backend Engineer at Viral Bug",
            "summary": payload["bio"],
            "location": "Pune",
            "skills": ["Python", "Java"],
            "work_experience": copy.deepcopy(payload["experience"]),
            "education": [{"degree": "BTech", "institution": "VIT"}],
            "raw_data": {
                "profile_writer": _writer(),
                "certifications": ["AWS Certification"],
            },
            "parsed_resume_json": {},
        },
        {
            "preferred_roles": ["Backend Engineer"],
            "preferred_locations": [],
            "employment_types": ["Full-time"],
            "remote_preference": None,
            "expected_salary": None,
            "notice_period": "60 days",
            "willing_to_relocate": None,
        },
    )


def _payload_from(db: _FakeDB):
    """A stand-in projection: the static payload plus the row's overrides."""

    async def get_profile_payload(_candidate_id: str) -> dict[str, Any]:
        return command_service.apply_overrides_to_payload(_payload(), db.row)

    return get_profile_payload


async def _execute(
    db: _FakeDB,
    plan: dict[str, Any],
    *,
    payload_getter=None,
    message: str = "message",
    recent: list[dict[str, str]] | None = None,
) -> tuple[CommandOutcome, list]:
    revisions: list[str] = []
    invalidated: list[str] = []

    async def complete(_messages):
        return json.dumps(plan)

    async def increment(_db, candidate_id):
        revisions.append(candidate_id)

    async def invalidate(candidate_id):
        invalidated.append(candidate_id)

    outcome = await command_service.execute_chat_commands(
        "c1",
        message,
        recent or [],
        complete_json=complete,
        get_profile_payload=payload_getter or _payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
        invalidate_profile_cache=invalidate,
    )
    return outcome, [revisions, invalidated]


@pytest.mark.asyncio
async def test_execute_applies_to_every_store_and_records_overrides() -> None:
    db = _db()
    outcome, (revisions, invalidated) = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"},
                {
                    "op": "set_line",
                    "role_id": "exp-0",
                    "line": 2,
                    "text": "Built the 2M req/day API",
                },
                {"op": "set_field", "field": "availability", "value": "Immediately"},
            ],
        },
    )
    assert outcome.status == "applied", outcome.problems
    assert [change["label"] for change in outcome.changes] == [
        "Backend Engineer at Viral Bug · line 2",
        "Availability",
        "Everywhere on your profile",
    ]
    row = db.row
    assert row["current_role"] == "Backend Engineer at Pontis"
    assert row["work_experience"][0]["company"] == "Pontis"
    assert "Built the 2M req/day API" in row["work_experience"][0]["description"]
    writer = row["raw_data"]["profile_writer"]
    assert writer["display"]["experience"][0]["company"] == "Pontis"
    assert (
        writer["display"]["experience"][0]["bullets"][0]["text"]
        == "Built the 2M req/day API"
    )
    assert writer["filters"]["availability_text"] == "Immediately"
    assert row["raw_data"]["availability"] == "Immediately"
    assert db.prefs["notice_period"] == "Immediately"
    assert len(row["raw_data"]["candidate_overrides"]) == 3
    assert revisions == ["c1"] and invalidated == ["c1"]
    public = outcome.public()
    assert "profile-work-experience" in public["sections"]


@pytest.mark.asyncio
async def test_writer_save_puts_back_what_a_run_reverted() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"}
            ],
        },
    )
    db.row["raw_data"]["profile_writer"] = (
        _writer()
    )  # a run rebuilt from the old resume
    assert await command_service.reapply_overrides(db, "c1")
    assert "Viral Bug" not in json.dumps(db.row["raw_data"]["profile_writer"])
    assert not await command_service.reapply_overrides(db, "c1")


@pytest.mark.asyncio
async def test_line_edit_and_rename_both_survive_a_fully_reverted_store() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_line",
                    "role_id": "exp-0",
                    "line": 2,
                    "text": "Built the 2M req/day API",
                },
                {"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"},
            ],
        },
    )
    # A later run (or resume upload) rebuilds everything from the old resume.
    db.row["raw_data"]["profile_writer"] = _writer()
    db.row["work_experience"] = copy.deepcopy(_payload()["experience"])
    await command_service.reapply_overrides(db, "c1")
    role = db.row["raw_data"]["profile_writer"]["display"]["experience"][0]
    assert role["company"] == "Pontis"
    assert role["bullets"][0]["text"] == "Built the 2M req/day API"
    assert db.row["work_experience"][0]["company"] == "Pontis"
    assert "Built the 2M req/day API" in db.row["work_experience"][0]["description"]


def test_a_second_edit_of_a_renamed_role_keeps_working() -> None:
    rename = _resolve({"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"})
    line = _resolve(
        {"op": "set_line", "role_id": "exp-0", "line": 1, "text": "Owns the API"}
    )
    merged = commands.merge_overrides([line], [rename])
    assert [op["type"] for op in merged] == ["replace_text", "set_line"]
    assert merged[1]["role"]["company"] == "Pontis"


@pytest.mark.asyncio
async def test_ambiguous_request_asks_and_changes_nothing() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [],
            "clarification": "Which role: Viral Bug or TCS?",
        },
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == "Which role: Viral Bug or TCS?"
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_invalid_target_becomes_a_clarification_with_the_reason() -> None:
    db = _db()
    outcome, _ = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "set_line", "role_id": "exp-0", "line": 7, "text": "x"}
            ],
        },
    )
    assert outcome.status == "clarify"
    assert "no line 7" in outcome.clarification


@pytest.mark.asyncio
async def test_partial_success_reports_the_part_that_failed() -> None:
    db = _db()
    outcome, _ = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "add_item", "field": "skills", "value": "Docker"},
                {"op": "remove_item", "field": "skills", "value": "Rust"},
            ],
        },
    )
    assert outcome.status == "partial"
    assert outcome.changes[0]["after"] == "Docker"
    assert any("Rust" in problem for problem in outcome.problems)
    assert db.row["skills"] == ["Python", "Java", "Docker"]


@pytest.mark.asyncio
async def test_sensitive_request_is_refused_and_not_saved() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, _ = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_field",
                    "field": "summary",
                    "value": "Reach me at asha@example.com",
                }
            ],
        },
    )
    assert outcome.status == "refused"
    assert db.row == before


@pytest.mark.asyncio
async def test_planner_refusal_is_passed_through() -> None:
    outcome, _ = await _execute(
        _db(),
        {
            "intent": "edit",
            "operations": [],
            "refusal": "Profiles never include your age.",
        },
    )
    assert (
        outcome.status == "refused"
        and outcome.refusal == "Profiles never include your age."
    )


@pytest.mark.asyncio
async def test_plain_conversation_is_not_an_edit() -> None:
    db = _db()
    outcome, (revisions, _) = await _execute(db, {"intent": "none", "operations": []})
    assert outcome.status == "none" and revisions == []


@pytest.mark.asyncio
async def test_planner_failure_is_reported_not_hidden() -> None:
    db = _db()

    async def broken(_messages):
        return "nope"

    outcome = await command_service.execute_chat_commands(
        "c1",
        "change my headline",
        [],
        complete_json=broken,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=lambda *_a: None,
    )
    assert outcome.status == "failed"


@pytest.mark.asyncio
async def test_edit_that_does_not_show_on_the_profile_is_reported_as_failed() -> None:
    db = _db()

    async def stale_payload(_candidate_id):
        return _payload()  # ignores overrides: the edit never becomes visible

    outcome, _ = await _execute(
        db,
        {
            "intent": "edit",
            "operations": [{"op": "set_field", "field": "headline", "value": "Lead"}],
        },
        payload_getter=stale_payload,
    )
    assert outcome.status == "failed"
    assert "could not be shown" in outcome.problems[0]


# ---------------------------------------------------------------------------
# Eve's note for each outcome
# ---------------------------------------------------------------------------


def test_eve_notes_match_what_happened() -> None:
    applied = eve_v3.profile_command_note(
        CommandOutcome(
            status="partial",
            changes=[{"label": "Headline", "before": "A", "after": "B"}],
            problems=['"Rust" isn\'t listed.'],
        )
    )
    assert (
        "ALREADY SAVED" in applied
        and '"A" -> "B"' in applied
        and "NOT applied" in applied
    )
    clarify = eve_v3.profile_command_note(
        CommandOutcome(status="clarify", clarification="Which role?")
    )
    assert "Which role?" in clarify and "in your own words" in clarify
    check = eve_v3.profile_command_note(
        CommandOutcome(status="check", clarification="You mean 2032?")
    )
    assert "HELD UNTIL THEY CONFIRM" in check and "You mean 2032?" in check
    assert "never suggest they made a mistake" in check
    assert "NOT SAVED" in eve_v3.profile_command_note(
        CommandOutcome(status="check_declined")
    )
    assert "REFUSED" in eve_v3.profile_command_note(
        CommandOutcome(status="refused", refusal="No.")
    )
    assert "not saved" in eve_v3.profile_command_note(CommandOutcome(status="failed"))
    assert "Never claim" in eve_v3.profile_command_note(CommandOutcome(status="none"))


# ---------------------------------------------------------------------------
# Live progress
# ---------------------------------------------------------------------------


async def _execute_with_progress(plan: dict[str, Any]) -> tuple[CommandOutcome, list]:
    db = _db()
    stages: list[tuple[str, str]] = []

    async def complete(_messages):
        return json.dumps(plan)

    async def increment(*_args):
        return None

    async def report(stage, label):
        stages.append((stage, label))

    outcome = await command_service.execute_chat_commands(
        "c1",
        "message",
        [],
        complete_json=complete,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
        report=report,
    )
    return outcome, stages


@pytest.mark.asyncio
async def test_edit_reports_each_real_step_in_order() -> None:
    outcome, stages = await _execute_with_progress(
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_line",
                    "role_id": "exp-0",
                    "line": 2,
                    "text": "Shipped the API",
                }
            ],
        }
    )
    assert outcome.status == "applied"
    assert [stage for stage, _ in stages] == [
        "reading",
        "locating",
        "found",
        "saving",
        "verifying",
    ]
    assert dict(stages)["found"] == "Found it: Backend Engineer at Viral Bug · line 2"


@pytest.mark.asyncio
async def test_plain_chat_only_reports_reading() -> None:
    _, stages = await _execute_with_progress({"intent": "none", "operations": []})
    assert [stage for stage, _ in stages] == ["reading"]


@pytest.mark.asyncio
async def test_a_broken_progress_reporter_never_blocks_the_edit() -> None:
    db = _db()

    async def complete(_messages):
        return json.dumps(
            {
                "intent": "edit",
                "operations": [
                    {"op": "set_field", "field": "headline", "value": "Lead"}
                ],
            }
        )

    async def increment(*_args):
        return None

    async def broken(*_args):
        raise RuntimeError("progress table missing")

    outcome = await command_service.execute_chat_commands(
        "c1",
        "message",
        [],
        complete_json=complete,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
        report=broken,
    )
    assert outcome.status == "applied"
    assert db.row["current_role"] == "Lead"


@pytest.mark.asyncio
async def test_progress_endpoint_returns_the_latest_stage(monkeypatch) -> None:
    from app.chat import service as chat_service

    rows = {
        "r1": {
            "status": "processing",
            "edit_progress": json.dumps(
                {"stage": "saving", "label": "Updating your profile…"}
            ),
        },
    }

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement, params):
            return _Result(mapping=rows.get(params["rid"]))

    authorized = []
    monkeypatch.setattr(chat_service, "SessionLocal", Session, raising=False)
    monkeypatch.setattr(
        chat_service,
        "_authorize_candidate",
        lambda cid, auth: authorized.append(cid),
        raising=False,
    )
    found = await chat_service.get_chat_request_progress("c1", "s1", "r1", "Bearer x")
    missing = await chat_service.get_chat_request_progress(
        "c1", "s1", "nope", "Bearer x"
    )
    assert found == {
        "status": "processing",
        "stage": "saving",
        "label": "Updating your profile…",
    }
    assert missing == {"status": "pending", "stage": None, "label": None}
    assert authorized == ["c1", "c1"]


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------


async def _undo(db: _FakeDB, ids: list[str]) -> CommandOutcome:
    async def increment(_db, _candidate_id):
        return None

    return await command_service.undo_edits(
        "c1",
        ids,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
    )


def _overrides(db: _FakeDB) -> list[dict[str, Any]]:
    return db.row["raw_data"].get("candidate_overrides") or []


@pytest.mark.asyncio
async def test_undo_request_lists_edits_and_never_deletes_anything() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_role_field",
                    "role_id": "exp-0",
                    "field": "title",
                    "value": "Workflow Developer",
                }
            ],
        },
    )
    edit_id = _overrides(db)[0]["id"]
    before = copy.deepcopy(db.row)
    outcome, _ = await _execute(
        db, {"intent": "undo", "operations": [], "undo_ids": [edit_id]}
    )
    assert outcome.status == "undo_options"
    assert db.row == before  # asking to undo changes nothing by itself
    [option] = outcome.undo_options
    assert option["id"] == edit_id
    assert option["selected"] is True
    assert option["exact"] is True
    assert option["before"] == "Backend Engineer"
    assert option["after"] == "Workflow Developer"
    assert outcome.public()["undo_options"] == outcome.undo_options


@pytest.mark.asyncio
async def test_undo_with_no_chat_edits_says_so() -> None:
    outcome, _ = await _execute(_db(), {"intent": "undo", "operations": []})
    assert outcome.status == "undo_empty"


@pytest.mark.asyncio
async def test_undo_title_change_restores_the_original_everywhere() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {
                    "op": "set_role_field",
                    "role_id": "exp-0",
                    "field": "title",
                    "value": "Workflow Developer",
                }
            ],
        },
    )
    assert db.row["work_experience"][0]["title"] == "Workflow Developer"
    outcome = await _undo(db, [_overrides(db)[0]["id"]])
    assert outcome.status == "applied", outcome.problems
    assert db.row["work_experience"][0]["title"] == "Backend Engineer"
    writer = db.row["raw_data"]["profile_writer"]["display"]["experience"][0]
    assert writer["title"] == "Backend Engineer"
    assert len(db.row["work_experience"]) == 2  # nothing deleted
    payload = await _payload_from(db)("c1")
    assert payload["experience"][0]["title"] == "Backend Engineer"
    [change] = outcome.changes
    assert change["before"] == "Workflow Developer"
    assert change["after"] == "Backend Engineer"
    # The undone edit is no longer offered and its reversal stays in force.
    assert commands.undo_options(_overrides(db)) == []


@pytest.mark.asyncio
async def test_undo_removed_role_brings_it_back_with_its_lines() -> None:
    db = _db()
    await _execute(
        db,
        {"intent": "edit", "operations": [{"op": "remove_role", "role_id": "exp-1"}]},
    )
    assert [r["company"] for r in db.row["work_experience"]] == ["Viral Bug"]
    outcome = await _undo(db, [_overrides(db)[0]["id"]])
    assert outcome.status == "applied", outcome.problems
    restored = [r for r in db.row["work_experience"] if r["company"] == "TCS"]
    assert restored and restored[0]["title"] == "Intern"
    payload = await _payload_from(db)("c1")
    role = next(r for r in payload["experience"] if r["company"] == "TCS")
    assert "Fixed bugs in billing" in role["description"]


@pytest.mark.asyncio
async def test_undo_one_of_several_edits_keeps_the_others() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "set_field", "field": "availability", "value": "Immediately"},
                {
                    "op": "set_line",
                    "role_id": "exp-0",
                    "line": 2,
                    "text": "Built the 2M req/day API",
                },
            ],
        },
    )
    line_edit = next(op for op in _overrides(db) if op["type"] == "set_line")
    outcome = await _undo(db, [line_edit["id"]])
    assert outcome.status == "applied", outcome.problems
    payload = await _payload_from(db)("c1")
    description = payload["experience"][0]["description"]
    assert "Led migration to FastAPI" in description
    assert "Built the 2M req/day API" not in description
    assert payload["availability"] == "Immediately"


@pytest.mark.asyncio
async def test_undo_rename_also_moves_later_edits_back() -> None:
    db = _db()
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"}
            ],
        },
    )
    rename = _overrides(db)[0]
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "add_line", "role_id": "exp-0", "text": "Mentored two juniors"}
            ],
        },
    )
    outcome = await _undo(db, [rename["id"]])
    assert outcome.status == "applied", outcome.problems
    payload = await _payload_from(db)("c1")
    role = payload["experience"][0]
    assert role["company"] == "Viral Bug"
    assert "Mentored two juniors" in role["description"]


@pytest.mark.asyncio
async def test_undo_older_edit_without_history_asks_for_a_rebuild() -> None:
    db = _db()
    db.row["raw_data"]["candidate_overrides"] = [
        {
            "id": "old-1",
            "at": "2026-12-12T05:00:00+00:00",
            "type": "remove_role",
            "role": {"company": "TCS", "title": "Intern", "start": "2020-01"},
        }
    ]
    outcome = await _undo(db, ["old-1"])
    assert outcome.status == "applied"
    assert outcome.rebuild is True
    assert outcome.public()["rebuild"] is True
    assert _overrides(db) == []  # no longer enforced, so a rebuild can restore it


@pytest.mark.asyncio
async def test_undo_unknown_edit_is_reported() -> None:
    outcome = await _undo(_db(), ["missing"])
    assert outcome.status == "failed"
    assert outcome.problems


def test_every_reversible_edit_has_an_inverse() -> None:
    view = commands.build_view(_payload())
    planned = [
        {"op": "set_field", "field": "location", "value": "Delhi"},
        {"op": "add_item", "field": "skills", "value": "Go"},
        {"op": "remove_item", "field": "skills", "value": "Java"},
        {"op": "replace_text", "find": "Viral Bug", "replace": "Pontis"},
        {"op": "set_role_field", "role_id": "exp-0", "field": "title", "value": "X"},
        {"op": "set_line", "role_id": "exp-0", "line": 1, "text": "New"},
        {"op": "add_line", "role_id": "exp-0", "text": "Extra"},
        {"op": "remove_line", "role_id": "exp-0", "line": 2},
        {"op": "remove_role", "role_id": "exp-1"},
        {"op": "add_role", "value": {"title": "Dev", "company": "Acme"}},
    ]
    for item in planned:
        op = commands.resolve(item, view).op
        assert commands.inverse_ops(op), item
        assert commands.describe_op(op)["label"]


# ---------------------------------------------------------------------------
# Changing a rename back ("X -> Y", then "Y -> X")
# ---------------------------------------------------------------------------


def _rename(find: str, replace: str) -> dict[str, Any]:
    return {
        "intent": "edit",
        "operations": [{"op": "replace_text", "find": find, "replace": replace}],
    }


def _db_with_existing_new_text() -> _FakeDB:
    """A profile that already says "Platform Engineer" before any edit."""
    db = _db()
    db.row["summary"] = "Backend engineer at Viral Bug, mentoring a Platform Engineer."
    db.row["raw_data"]["preferred_roles"] = ["Backend Engineer", "Platform Engineer"]
    db.prefs["preferred_roles"] = ["Backend Engineer", "Platform Engineer"]
    return db


@pytest.mark.asyncio
async def test_changing_a_rename_back_restores_only_what_it_changed() -> None:
    db = _db_with_existing_new_text()
    original = copy.deepcopy(db.row)
    original_prefs = copy.deepcopy(db.prefs)

    outcome, _ = await _execute(db, _rename("Backend Engineer", "Platform Engineer"))
    assert outcome.status == "applied", outcome.problems
    assert db.prefs["preferred_roles"] == ["Platform Engineer", "Platform Engineer"]

    outcome, _ = await _execute(db, _rename("Platform Engineer", "Backend Engineer"))
    assert outcome.status == "applied", outcome.problems
    # The text that said "Platform Engineer" from the start keeps saying it.
    assert db.prefs == original_prefs
    assert db.row["summary"] == original["summary"]
    assert db.row["raw_data"]["preferred_roles"] == [
        "Backend Engineer",
        "Platform Engineer",
    ]
    assert db.row["current_role"] == original["current_role"]
    assert db.row["work_experience"] == original["work_experience"]
    assert (
        db.row["raw_data"]["profile_writer"] == original["raw_data"]["profile_writer"]
    )
    # The two edits cancel out: no rule is left rewriting either name.
    assert _overrides(db) == []
    assert commands.undo_options(_overrides(db)) == []


@pytest.mark.asyncio
async def test_a_cancelled_rename_does_not_rewrite_later_text() -> None:
    db = _db_with_existing_new_text()
    await _execute(db, _rename("Backend Engineer", "Platform Engineer"))
    await _execute(db, _rename("Platform Engineer", "Backend Engineer"))
    # A later writer run or resume upload legitimately says "Platform Engineer".
    db.row["raw_data"]["profile_writer"]["display"]["headline"] = "Platform Engineer"
    restored = await command_service.reapply_overrides(db, "c1")
    assert restored is False
    assert (
        db.row["raw_data"]["profile_writer"]["display"]["headline"]
        == "Platform Engineer"
    )


@pytest.mark.asyncio
async def test_changing_a_rename_back_keeps_edits_made_in_between() -> None:
    db = _db()
    await _execute(db, _rename("Viral Bug", "Pontis"))
    await _execute(
        db,
        {
            "intent": "edit",
            "operations": [
                {"op": "add_line", "role_id": "exp-0", "text": "Mentored two juniors"}
            ],
        },
    )
    outcome, _ = await _execute(db, _rename("Pontis", "Viral Bug"))
    assert outcome.status == "applied", outcome.problems
    [line_edit] = _overrides(db)
    assert line_edit["type"] == "add_line"
    assert line_edit["role"]["company"] == "Viral Bug"
    payload = await _payload_from(db)("c1")
    role = payload["experience"][0]
    assert role["company"] == "Viral Bug"
    assert "Mentored two juniors" in role["description"]
    assert db.row["work_experience"][0]["company"] == "Viral Bug"


@pytest.mark.asyncio
async def test_text_the_rename_never_saw_is_changed_back_plainly() -> None:
    db = _db()
    await _execute(db, _rename("Viral Bug", "Pontis"))
    # A writer run after the rename produced new text with the new name.
    db.row["raw_data"]["profile_writer"]["display"]["summary"] = "Pontis builds APIs."
    outcome, _ = await _execute(db, _rename("Pontis", "Viral Bug"))
    assert outcome.status == "applied", outcome.problems
    writer = db.row["raw_data"]["profile_writer"]["display"]
    assert writer["summary"] == "Viral Bug builds APIs."
    assert writer["headline"] == "Backend Engineer at Viral Bug"


@pytest.mark.asyncio
async def test_undoing_a_rename_restores_only_what_it_changed() -> None:
    db = _db_with_existing_new_text()
    original_prefs = copy.deepcopy(db.prefs)
    original_summary = db.row["summary"]
    await _execute(db, _rename("Backend Engineer", "Platform Engineer"))
    outcome = await _undo(db, [_overrides(db)[0]["id"]])
    assert outcome.status == "applied", outcome.problems
    assert db.prefs == original_prefs
    assert db.row["summary"] == original_summary
    # Undo does not pin a "Platform Engineer -> Backend Engineer" rule.
    assert _overrides(db) == []


def test_a_different_rename_of_the_new_name_is_not_a_revert() -> None:
    saved = [
        {"id": "a", "type": "replace_text", "find": "Viral Bug", "replace": "Pontis"}
    ]
    other = {"type": "replace_text", "find": "Pontis", "replace": "Acme"}
    assert commands.reverted_rename(saved, other) is None
    back = {"type": "replace_text", "find": "pontis", "replace": "viral bug"}
    assert commands.reverted_rename(saved, back) == saved[0]


def test_replace_spans_point_at_each_inserted_text() -> None:
    pattern = commands._replace_pattern("Bug")
    text, spans = commands.replace_with_spans("Bug and bug Labs", pattern, "Bug Labs")
    assert text == "Bug Labs and bug Labs"
    assert spans == [[0, "Bug"]]
    assert commands.undo_spans(text, spans, "Bug Labs") == "Bug and bug Labs"


# ---------------------------------------------------------------------------
# Pay expectations: tidy wording, and ask before saving an unclear one
# ---------------------------------------------------------------------------


def _salary_plan(value: str) -> dict[str, Any]:
    return {
        "intent": "edit",
        "operations": [
            {"op": "set_field", "field": "salary_expectation", "value": value}
        ],
    }


def _payload_in(db: _FakeDB, location: str):
    async def get_profile_payload(_candidate_id: str) -> dict[str, Any]:
        payload = command_service.apply_overrides_to_payload(_payload(), db.row)
        return {**payload, "location": location}

    return get_profile_payload


def _saved_salary(outcome: CommandOutcome) -> Any:
    return next(
        change["after"]
        for change in outcome.changes
        if change["label"] == "Salary expectation"
    )


@pytest.mark.asyncio
async def test_clear_pay_expectation_is_saved_without_around() -> None:
    db = _db()
    outcome, _ = await _execute(
        db, _salary_plan("around 5 lakhs per annum"), message="around 5 lakhs per annum"
    )
    assert outcome.status == "applied", outcome.problems
    assert _saved_salary(outcome) == "₹5 LPA"


@pytest.mark.asyncio
async def test_pay_without_a_period_is_asked_about_before_saving() -> None:
    db = _db()
    before = copy.deepcopy(db.row)
    outcome, (revisions, _) = await _execute(
        db, _salary_plan("around 5lakhs"), message="around 5lakhs"
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == (
        "Just to confirm, is that ₹5 lakh a year or a month?"
    )
    assert db.row == before and revisions == []


@pytest.mark.asyncio
async def test_rupees_for_a_candidate_in_canada_are_confirmed_first() -> None:
    db = _db()
    outcome, (revisions, _) = await _execute(
        db,
        _salary_plan("1 lakh rupes"),
        payload_getter=_payload_in(db, "Toronto, Canada"),
        message="1 lakh rupes",
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == (
        "Just to confirm, is ₹1 lakh a year or a month, and in Indian rupees "
        "even for jobs in Canada?"
    )
    assert revisions == []


@pytest.mark.asyncio
async def test_short_reply_completes_the_pay_expectation() -> None:
    db = _db()
    question = (
        "Just to confirm, is ₹1 lakh a year or a month, and in Indian rupees "
        "even for jobs in Canada?"
    )
    outcome, _ = await _execute(
        db,
        {"intent": "none", "operations": []},
        payload_getter=_payload_in(db, "Toronto, Canada"),
        message="a month, rupees is fine",
        recent=[{"role": "assistant", "content": question}],
    )
    assert outcome.status == "applied", outcome.problems
    assert _saved_salary(outcome) == "₹1 lakh per month"


@pytest.mark.asyncio
async def test_other_currency_after_rupees_asks_for_the_amount() -> None:
    db = _db()
    question = (
        "Just to confirm, do you mean ₹12 LPA in Indian rupees, "
        "even for jobs in Canada?"
    )
    outcome, (revisions, _) = await _execute(
        db,
        {"intent": "none", "operations": []},
        payload_getter=_payload_in(db, "Toronto, Canada"),
        message="no, canadian dollars",
        recent=[{"role": "assistant", "content": question}],
    )
    assert outcome.status == "clarify"
    assert outcome.clarification == (
        "How much would you expect in Canadian dollars, a year or a month?"
    )
    assert revisions == []


@pytest.mark.asyncio
async def test_unclear_pay_is_held_back_while_other_edits_save() -> None:
    db = _db()
    plan = _salary_plan("around 5lakhs")
    plan["operations"].append(
        {"op": "set_field", "field": "availability", "value": "Immediately"}
    )
    outcome, _ = await _execute(db, plan, message="around 5lakhs, can join now")
    assert [change["label"] for change in outcome.changes] == ["Availability"]
    assert any("a year or a month" in problem for problem in outcome.problems)


# ---------------------------------------------------------------------------
# Edits Eve double-checks before saving
# ---------------------------------------------------------------------------


_CHECKED_PLAN = {
    "intent": "edit",
    "operations": [
        {"op": "set_field", "field": "availability", "value": "In 300 days"}
    ],
    "check": "Just to check, you can start in 300 days, not 30?",
}


def test_planner_parse_keeps_the_check_question() -> None:
    parsed = command_planner._parse(json.dumps(_CHECKED_PLAN))
    assert parsed["check"] == "Just to check, you can start in 300 days, not 30?"
    assert command_planner._parse('{"intent": "none"}')["check"] is None
    assert '"check": string or null' in command_planner.PLANNER_PROMPT


@pytest.mark.asyncio
async def test_a_possible_slip_is_held_and_nothing_is_saved() -> None:
    db = _db()
    outcome, (revisions, _invalidated) = await _execute(db, _CHECKED_PLAN)
    assert outcome.status == "check"
    assert outcome.clarification == _CHECKED_PLAN["check"]
    assert not outcome.applied and outcome.pending
    assert db.prefs is not None
    assert db.prefs["notice_period"] == "60 days"
    assert "candidate_overrides" not in db.row["raw_data"]
    assert revisions == []


@pytest.mark.asyncio
async def test_yes_saves_exactly_the_held_edit() -> None:
    db = _db()
    held, _ = await _execute(db, _CHECKED_PLAN)
    # It is stored on Eve's chat message, so it must survive JSON.
    pending = json.loads(json.dumps(held.pending))
    revisions: list[str] = []

    async def increment(_db, candidate_id):
        revisions.append(candidate_id)

    outcome = await command_service.apply_checked_edit(
        "c1",
        pending,
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=increment,
    )
    assert outcome.status == "applied", outcome.problems
    assert db.prefs is not None
    assert db.prefs["notice_period"] == "In 300 days"
    assert revisions == ["c1"]
    assert outcome.public()["sections"]


@pytest.mark.asyncio
async def test_a_broken_held_edit_is_reported_not_saved() -> None:
    db = _db()
    outcome = await command_service.apply_checked_edit(
        "c1",
        [{"op": {}, "change": {}}],
        get_profile_payload=_payload_from(db),
        session_factory=db,
        increment_matching_profile_revision=lambda *_a: None,
    )
    assert outcome.status == "failed"
