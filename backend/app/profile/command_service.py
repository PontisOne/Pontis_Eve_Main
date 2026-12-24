"""Persist explicit profile commands and keep them in force.

``execute_chat_commands`` interprets one chat message, applies the resulting
operations to every profile store in one transaction and records them as
candidate overrides. ``reapply_overrides`` runs inside every profile-writer
save so a model run can never undo an explicit edit, and
``apply_overrides_to_payload`` enforces them on every profile read.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

from app.profile import (
    change_log,
    command_planner,
    commands,
    edit_limits,
    edit_requests,
    salary,
    story_review,
)

logger = logging.getLogger(__name__)

# Edits that change what matching uses; others skip the matching refresh.
_NON_MATCHING_FIELDS = {"name", "hobbies", "additional_information"}

_CANDIDATE_COLUMNS = (
    "name",
    "current_role",
    "summary",
    "location",
    "skills",
    "work_experience",
    "education",
)
_JSON_COLUMNS = {"skills", "work_experience", "education"}
_PREFERENCE_JSON_COLUMNS = {
    "preferred_roles",
    "preferred_locations",
    "employment_types",
}
_APPLY_ORDER = {
    "set_role_field": 1,
    "set_education_field": 1,
    "remove_role": 2,
    "remove_education": 2,
    "replace_text": 3,
}
# Payload keys the verification compares (generated record ids are ignored).
_VERIFY_KEYS = (
    *commands.PAYLOAD_REPLACE_KEYS,
    "availability",
    "salary_expectation",
    "remote_preference",
    "willing_to_relocate",
    "preferred_locations",
    "employment_types",
    "notice_period",
)


ProgressReporter = Callable[[str, str], Awaitable[None]]


def _places(resolved: list[Any]) -> str:
    """Name where the edit lands, e.g. "Backend Engineer at Pontis · line 2"."""
    labels = list(dict.fromkeys(command.change["label"] for command in resolved))
    shown = "; ".join(labels[:3])
    return shown + (f" and {len(labels) - 3} more" if len(labels) > 3 else "")


def _comparable(payload: dict[str, Any]) -> str:
    def strip_ids(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip_ids(v) for k, v in value.items() if k != "id"}
        if isinstance(value, list):
            return [strip_ids(item) for item in value]
        return value

    return json.dumps(
        {name: strip_ids(payload.get(name)) for name in _VERIFY_KEYS},
        sort_keys=True,
        default=str,
    )


@dataclass
class CommandOutcome:
    """What happened to one chat message, in candidate-safe terms."""

    # none | applied | partial | clarify | refused | failed | undo_options
    # | unsupported (only the app can do it; clarification says where)
    # | undo_empty | offer (an experience line Eve asks before adding)
    # | declined (the candidate said no to that line)
    # | check (Eve checks she understood before saving; ``pending`` holds it)
    # | check_declined (the candidate said that is not what they meant)
    status: str = "none"
    changes: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    clarification: str | None = None
    refusal: str | None = None
    undo_options: list[dict[str, Any]] = field(default_factory=list)
    rebuild: bool = False
    # For "offer": {"role": {company, title, start}, "label", "text"}.
    offer: dict[str, Any] | None = None
    # For "check": the resolved edits, saved only after the candidate says yes.
    pending: list[dict[str, Any]] | None = None

    @property
    def applied(self) -> bool:
        return bool(self.changes)

    def public(self) -> dict[str, Any]:
        sections: list[str] = []
        anywhere = False
        for change in self.changes:
            if change.get("section"):
                sections.append(change["section"])
            elif change.get("sections"):
                # A rename lists the sections it really changed.
                sections.extend(change["sections"])
            else:
                anywhere = True
        if anywhere:
            sections.extend(
                [
                    commands.EXPERIENCE_SECTION,
                    "profile-summary",
                    commands.EDUCATION_SECTION,
                ]
            )
        public: dict[str, Any] = {
            "status": self.status,
            "changes": self.changes,
            "sections": list(dict.fromkeys(sections)),
            "problems": self.problems,
        }
        if self.undo_options:
            public["undo_options"] = self.undo_options
        if self.rebuild:
            public["rebuild"] = True
        return public


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return value if isinstance(value, list) else []


def _for_update(db: Any) -> str:
    bind = getattr(db, "bind", None)
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    return " FOR UPDATE" if dialect == "postgresql" else ""


@dataclass
class _Loaded:
    legacy: commands.LegacyState
    preferences: dict[str, Any] | None


async def _load(db: Any, candidate_id: str) -> _Loaded | None:
    result = await db.execute(
        text(
            'SELECT name, "current_role", summary, location, skills, work_experience, '
            "education, raw_data, parsed_resume_json FROM candidates WHERE id = :cid"
            + _for_update(db)
        ),
        {"cid": candidate_id},
    )
    row = result.mappings().fetchone()
    if not row:
        return None
    row = dict(row)
    columns = {name: copy.deepcopy(row.get(name)) for name in _CANDIDATE_COLUMNS}
    for name in _JSON_COLUMNS:
        columns[name] = _as_list(columns.get(name))
    prefs_result = await db.execute(
        text(
            "SELECT "
            + ", ".join(commands.PREFERENCE_COLUMNS)
            + " FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"
        ),
        {"cid": candidate_id},
    )
    prefs_row = prefs_result.mappings().fetchone()
    preferences = None
    if prefs_row is not None:
        preferences = dict(prefs_row)
        for name in _PREFERENCE_JSON_COLUMNS:
            preferences[name] = _as_list(preferences.get(name))
    return _Loaded(
        legacy=commands.LegacyState(
            columns=columns,
            raw=_as_dict(row.get("raw_data")),
            parsed=_as_dict(row.get("parsed_resume_json")),
        ),
        preferences=preferences,
    )


def _roots(loaded: _Loaded) -> dict[str, Any]:
    """Every store a rename can touch, addressable by one path."""
    roots: dict[str, Any] = {
        "columns": loaded.legacy.columns,
        "raw": loaded.legacy.raw,
        "parsed": loaded.legacy.parsed,
    }
    if loaded.preferences is not None:
        roots["preferences"] = loaded.preferences
    return roots


def _plain_rename(find: Any, replace: Any) -> dict[str, Any]:
    return {"type": "replace_text", "find": find, "replace": replace}


def _apply_rename(loaded: _Loaded, op: dict[str, Any]) -> None:
    """Apply a new rename and record exactly which text it changed."""
    before = _copy(loaded)
    _apply(loaded, op)
    # Text that already said the new value: a plain reverse rename would
    # change it, so it is recorded as off-limits for an exact revert.
    probe = _copy(before)
    _apply(probe, _plain_rename(op["replace"], op["find"]))
    op["changed"] = commands.record_replacement(
        commands.string_changes(_roots(before), _roots(loaded)),
        commands.string_changes(_roots(before), _roots(probe)),
        op,
    )


def _restore(loaded: _Loaded, op: dict[str, Any]) -> None:
    """Revert a rename: put back only the text it changed.

    Everything a plain reverse rename would touch is considered. Text the
    rename recorded is restored span by span (or left alone when it already
    said the new value before the rename); text it never saw, such as a later
    writer run, gets the plain reverse rename.
    """
    plain = _copy(loaded)
    _apply(plain, _plain_rename(op["find"], op["replace"]))
    roots = _roots(loaded)
    for path, current, renamed in commands.string_changes(roots, _roots(plain)):
        spans = commands.recorded_spans(op.get("changed"), path, current)
        restored = (
            commands.undo_spans(current, spans, str(op["find"]))
            if spans is not None
            else None
        )
        commands.set_at_path(roots, path, renamed if restored is None else restored)


def _apply(loaded: _Loaded, op: dict[str, Any]) -> None:
    if op["type"] == "restore_text":
        _restore(loaded, op)
        return
    commands.apply_to_legacy(loaded.legacy, op)
    writer = loaded.legacy.raw.get("profile_writer")
    if isinstance(writer, dict):
        commands.apply_to_writer(writer, op)
    if loaded.preferences is not None:
        commands.apply_to_preferences(loaded.preferences, op)


async def _write(db: Any, candidate_id: str, loaded: _Loaded, before: _Loaded) -> bool:
    legacy, previous = loaded.legacy, before.legacy
    changed_columns = {
        name: legacy.columns.get(name)
        for name in _CANDIDATE_COLUMNS
        if legacy.columns.get(name) != previous.columns.get(name)
    }
    raw_changed = legacy.raw != previous.raw
    parsed_changed = legacy.parsed != previous.parsed
    wrote = False
    if changed_columns or raw_changed or parsed_changed:
        assignments = []
        params: dict[str, Any] = {"cid": candidate_id}
        for name, value in changed_columns.items():
            column = '"current_role"' if name == "current_role" else name
            if name in _JSON_COLUMNS:
                assignments.append(f"{column} = CAST(:{name} AS json)")
                params[name] = json.dumps(value)
            else:
                assignments.append(f"{column} = :{name}")
                params[name] = value
        if raw_changed:
            assignments.append("raw_data = CAST(:raw_data AS jsonb)")
            params["raw_data"] = json.dumps(legacy.raw)
        if parsed_changed:
            assignments.append("parsed_resume_json = CAST(:parsed AS jsonb)")
            params["parsed"] = json.dumps(legacy.parsed)
        await db.execute(
            text(
                f"UPDATE candidates SET {', '.join(assignments)}, updated_at = now() "
                "WHERE id = :cid"
            ),
            params,
        )
        wrote = True
    if loaded.preferences is not None and loaded.preferences != before.preferences:
        changes = {
            name: value
            for name, value in loaded.preferences.items()
            if value != (before.preferences or {}).get(name)
        }
        assignments = ", ".join(
            f"{name} = CAST(:{name} AS jsonb)"
            if name in _PREFERENCE_JSON_COLUMNS
            else f"{name} = :{name}"
            for name in changes
        )
        params = {
            name: json.dumps(value) if name in _PREFERENCE_JSON_COLUMNS else value
            for name, value in changes.items()
        }
        await db.execute(
            text(
                f"UPDATE candidate_preferences SET {assignments}, updated_at = now() "
                "WHERE candidate_id = :cid"
            ),
            {"cid": candidate_id, **params},
        )
        wrote = True
    return wrote


def _copy(loaded: _Loaded) -> _Loaded:
    return copy.deepcopy(loaded)


def _matching_relevant(op: dict[str, Any]) -> bool:
    return op.get("field") not in _NON_MATCHING_FIELDS


async def apply_operations(
    candidate_id: str,
    operations: list[dict[str, Any]],
    *,
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
) -> dict[str, dict[str, Any]]:
    """Apply resolved operations to every store and save them as overrides.

    Returns the saved form of each new operation by id (rebased onto any
    rename in the same batch), which is what later replays will apply.
    """
    async with session_factory() as db:
        async with db.begin():
            loaded = await _load(db, candidate_id)
            if loaded is None:
                raise commands.CommandError("Your profile could not be found.")
            before = _copy(loaded)
            saved = _as_list(loaded.legacy.raw.get("candidate_overrides"))
            kept_ops: list[dict[str, Any]] = []
            for op in operations:
                if op["type"] == "restore_text":
                    rename = next(
                        (
                            item
                            for item in saved
                            if isinstance(item, dict)
                            and item.get("id") == op.get("reverts")
                        ),
                        None,
                    )
                    if rename is not None:
                        # "X -> Y" then "Y -> X": the two cancel out. Neither is
                        # kept, so no rule keeps rewriting Y on later reads.
                        _apply(loaded, op)
                        saved = commands.drop_reverted(saved, rename)
                        continue
                    # The rename went away meanwhile: apply as asked.
                    for item_key in ("changed", "reverts"):
                        op.pop(item_key, None)
                    op["type"] = "replace_text"
                if op["type"] == "replace_text":
                    _apply_rename(loaded, op)
                else:
                    _apply(loaded, op)
                kept_ops.append(op)
            merged = commands.merge_overrides(saved, kept_ops)
            loaded.legacy.raw["candidate_overrides"] = merged
            await _write(db, candidate_id, loaded, before)
            if any(_matching_relevant(op) for op in operations):
                await increment_matching_profile_revision(db, candidate_id)
    new_ids = {op["id"] for op in operations}
    return {op["id"]: op for op in merged if op.get("id") in new_ids}


async def reapply_overrides(db: Any, candidate_id: str) -> bool:
    """Re-apply saved overrides inside the caller's transaction.

    Called after the profile writer saves, so its output can never undo an
    explicit candidate edit. Returns True when anything had to be restored.
    """
    result = await db.execute(
        text(
            "SELECT raw_data->'candidate_overrides' FROM candidates WHERE id = :cid"
            + _for_update(db)
        ),
        {"cid": candidate_id},
    )
    row = result.fetchone()
    overrides = _as_list(row[0]) if row else []
    if not overrides:
        return False
    loaded = await _load(db, candidate_id)
    if loaded is None:
        return False
    before = _copy(loaded)
    commands.replay(loaded, overrides, _apply)
    restored = await _write(db, candidate_id, loaded, before)
    if restored:
        logger.info(
            "[profile-commands] restored candidate overrides candidate=%s count=%d",
            candidate_id,
            len(overrides),
        )
    return restored


def apply_overrides_to_payload(
    payload: dict[str, Any], candidate: dict[str, Any]
) -> dict[str, Any]:
    """Enforce saved overrides on the profile payload the frontend renders."""
    raw = _as_dict(candidate.get("raw_data"))
    overrides = _as_list(raw.get("candidate_overrides"))
    if overrides:
        commands.replay(payload, overrides, commands.apply_to_payload)
    return payload


def drop_overrides_for_manual_edit(
    raw: dict[str, Any], changed_fields: set[str]
) -> None:
    """A later manual profile-editor save wins over earlier chat overrides."""
    overrides = _as_list(raw.get("candidate_overrides"))
    if not overrides or not changed_fields:
        return
    scalar_fields = {"bio": "summary"}
    scalars = {scalar_fields.get(name, name) for name in changed_fields}

    def superseded(op: dict[str, Any]) -> bool:
        op_type = op.get("type")
        if op_type == "set_field":
            return op.get("field") in scalars
        if op_type in {"add_item", "remove_item"}:
            return op.get("field") in changed_fields
        if op_type in {
            "set_role_field",
            "set_line",
            "add_line",
            "remove_line",
            "add_role",
            "remove_role",
        }:
            return "work_experience" in changed_fields
        if op_type in {"set_education_field", "add_education", "remove_education"}:
            return "education" in changed_fields
        return False

    raw["candidate_overrides"] = [
        op for op in overrides if isinstance(op, dict) and not superseded(op)
    ]


def _is_salary_op(operation: dict[str, Any]) -> bool:
    return (
        operation.get("op") == "set_field"
        and operation.get("field") == "salary_expectation"
    )


def _check_salary_ops(
    planned: dict[str, Any], view: dict[str, Any], recent: list[dict[str, str]]
) -> str | None:
    """Tidy planned pay expectations; hold back any that are unclear.

    Returns the question to ask when a pay expectation was held back.
    """
    question = None
    kept = []
    for item in planned["operations"]:
        parsed = salary.parse(item.get("value")) if _is_salary_op(item) else None
        if parsed is None:
            kept.append(item)
            continue
        parsed = salary.with_question_context(parsed, recent)
        doubt = salary.doubt(parsed, view)
        if doubt:
            question = question or doubt
            continue
        kept.append({**item, "value": parsed.text()})
    planned["operations"] = kept
    return question


async def execute_chat_commands(
    candidate_id: str,
    message: str,
    recent: list[dict[str, str]],
    *,
    complete_json: command_planner.CompleteJson,
    get_profile_payload: Callable[[str], Awaitable[dict[str, Any]]],
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None = None,
    report: ProgressReporter | None = None,
) -> CommandOutcome:
    """Interpret one message and apply any explicit profile edit it asks for.

    ``report(stage, label)`` is called as each real step starts, so the
    candidate can watch the edit happen.
    """

    async def progress(stage: str, label: str) -> None:
        if report is None:
            return
        try:
            await report(stage, label)
        except Exception:  # progress is cosmetic; never fail the edit for it
            logger.debug("[profile-commands] progress report failed", exc_info=True)

    place = edit_limits.unsupported(message)
    if place:
        # Only the app does this (a switch, a file, a job action): say where.
        return CommandOutcome(status="unsupported", clarification=place)
    await progress("reading", "Reading your message…")
    try:
        payload = await get_profile_payload(candidate_id)
        view = commands.build_view(payload)
        try:
            saved_overrides = await load_overrides(session_factory, candidate_id)
            options = commands.undo_options(saved_overrides)
        except Exception:  # undo needs them; a normal edit does not
            logger.warning(
                "[profile-commands] could not load past edits candidate=%s",
                candidate_id,
            )
            saved_overrides, options = [], []
        planned = await command_planner.plan(
            message, view, recent, complete_json, recent_edits=options
        )
    except command_planner.PlannerUnavailable:
        return CommandOutcome(status="failed")
    except Exception:
        logger.exception(
            "[profile-commands] planning failed candidate=%s", candidate_id
        )
        return CommandOutcome(status="failed")

    if planned["intent"] == "unsupported":
        return CommandOutcome(status="unsupported")
    if planned["intent"] == "undo":
        if not options:
            return CommandOutcome(status="undo_empty")
        await progress("found", "Found your recent edits")
        meant = set(planned["undo_ids"])
        return CommandOutcome(
            status="undo_options",
            undo_options=[
                {**item, "selected": item["id"] in meant} for item in options
            ],
        )
    pay_answer = salary.follow_up(message, recent)
    if pay_answer is not None:
        # The candidate answered Eve's question about their pay expectation.
        if pay_answer.clarification:
            return CommandOutcome(
                status="clarify", clarification=pay_answer.clarification
            )
        planned["intent"] = "edit"
        planned["refusal"] = None
        planned["operations"] = [
            item for item in planned["operations"] if not _is_salary_op(item)
        ] + [
            {
                "op": "set_field",
                "field": "salary_expectation",
                "value": pay_answer.value,
            }
        ]
        pay_question = None
    else:
        pay_question = _check_salary_ops(planned, view, recent)
        if pay_question and not planned["operations"]:
            return CommandOutcome(status="clarify", clarification=pay_question)
    if planned["intent"] == "offer":
        return experience_offer(planned, view, message)
    vague_question = edit_requests.vague_edit_request(message)
    if planned["intent"] != "edit":
        # "Add something to my hobbies" is an edit without a value: ask for
        # it, so Eve never promises an edit that will not happen.
        if vague_question:
            return CommandOutcome(status="clarify", clarification=vague_question)
        if edit_requests.vague_start_answer(message, recent):
            # "within some days" answers Eve's start question without a time.
            return CommandOutcome(
                status="clarify", clarification=edit_requests.AVAILABILITY_QUESTION
            )
        return CommandOutcome(status="none")
    if planned["refusal"] and not planned["operations"]:
        return CommandOutcome(status="refused", refusal=planned["refusal"])
    placeholders = [
        item
        for item in planned["operations"]
        if edit_requests.placeholder_operation(item)
    ]
    if placeholders:
        # Never save a stand-in such as "Something" as real profile content.
        planned["operations"] = [
            item for item in planned["operations"] if item not in placeholders
        ]
        if not planned["operations"]:
            return CommandOutcome(
                status="clarify",
                clarification=vague_question
                or edit_requests.operation_clarification(placeholders[0]),
            )

    await progress("locating", "Checking where this goes on your profile…")
    resolved: list[commands.ResolvedCommand] = []
    problems: list[str] = [
        "Part of the request did not say what the profile should say. "
        + edit_requests.operation_clarification(item)
        for item in placeholders[:1]
    ]
    if pay_question:
        problems.append("The pay expectation was not saved yet. " + pay_question)
    for item in planned["operations"]:
        try:
            command = commands.resolve(item, view)
            commands.check_allowed(command.op)
        except commands.CommandError as error:
            problems.append(str(error))
            continue
        rename = commands.reverted_rename(saved_overrides, command.op)
        if rename is not None:
            # Changing Y back to X after "X -> Y" restores exactly what that
            # rename changed, not every Y on the profile.
            command.op.update(commands.restore_op(rename))
        resolved.append(command)
    if planned["invalid_operations"]:
        problems.append("Part of the request wasn't clear enough to apply.")

    # Records are referenced by identity as the candidate saw them, so edits
    # inside a record go before edits that rename it, and renames run last.
    resolved.sort(key=lambda command: _APPLY_ORDER.get(command.op["type"], 0))

    if not resolved:
        if problems and any("never include" in problem for problem in problems):
            return CommandOutcome(status="refused", refusal=problems[0])
        clarification = planned["clarification"] or (problems[0] if problems else None)
        return CommandOutcome(
            status="clarify",
            clarification=clarification
            or "What exactly should I change on your profile, and what should it say?",
            problems=problems,
        )

    if planned.get("check") and not _plainly_removes(message, planned["operations"]):
        # It may be a slip or a misreading: Eve says it back and saves it only
        # when the candidate says yes.
        return CommandOutcome(
            status="check",
            clarification=planned["check"],
            problems=problems,
            pending=[
                {"op": command.op, "change": command.change} for command in resolved
            ],
        )

    return await _save_resolved(
        candidate_id,
        resolved,
        problems,
        planned["clarification"],
        get_profile_payload=get_profile_payload,
        session_factory=session_factory,
        increment_matching_profile_revision=increment_matching_profile_revision,
        invalidate_profile_cache=invalidate_profile_cache,
        progress=progress,
    )


async def _save_resolved(
    candidate_id: str,
    resolved: list[commands.ResolvedCommand],
    problems: list[str],
    clarification: str | None,
    *,
    get_profile_payload: Callable[[str], Awaitable[dict[str, Any]]],
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None,
    progress: Callable[[str, str], Awaitable[None]],
) -> CommandOutcome:
    """Save resolved edits, then check each one shows on the profile."""
    await progress("found", "Found it: " + _places(resolved))
    await progress("saving", "Updating your profile…")
    try:
        stored = await apply_operations(
            candidate_id,
            [command.op for command in resolved],
            session_factory=session_factory,
            increment_matching_profile_revision=increment_matching_profile_revision,
        )
    except commands.CommandError as error:
        return CommandOutcome(status="failed", problems=[str(error)])
    except Exception:
        logger.exception("[profile-commands] apply failed candidate=%s", candidate_id)
        return CommandOutcome(status="failed")
    if invalidate_profile_cache is not None:
        try:
            await invalidate_profile_cache(candidate_id)
        except Exception:
            logger.warning(
                "[profile-commands] cache invalidation failed candidate=%s",
                candidate_id,
            )

    # Verify against what the candidate will actually see. Operations are
    # idempotent, so re-applying one to the fresh payload changes nothing
    # exactly when the edit holds.
    failed: set[str] = set()
    try:
        await progress("verifying", "Making sure it shows on your profile…")
        fresh = await get_profile_payload(candidate_id)
        for command in resolved:
            probe = copy.deepcopy(fresh)
            holds = commands.apply_to_payload(
                probe, stored.get(command.op["id"], command.op)
            )
            if not holds or _comparable(probe) != _comparable(fresh):
                failed.add(command.op["id"])
    except Exception:
        logger.exception(
            "[profile-commands] verification failed candidate=%s", candidate_id
        )
    if failed:
        logger.warning(
            "[profile-commands] edit did not hold candidate=%s count=%d",
            candidate_id,
            len(failed),
        )
        for command in resolved:
            if command.op["id"] in failed:
                problems.append(
                    f"{command.change['label']} could not be shown on your profile."
                )
        resolved = [command for command in resolved if command.op["id"] not in failed]
        if not resolved:
            return CommandOutcome(status="failed", problems=problems)

    changes = [
        command.change for command in resolved if not command.change.get("unchanged")
    ]
    await change_log.record(
        session_factory,
        candidate_id,
        change_log.CHAT,
        change_log.chat_changes(
            (command.op, command.change)
            for command in resolved
            if not command.change.get("unchanged")
        ),
    )
    unchanged = [
        command.change for command in resolved if command.change.get("unchanged")
    ]
    for change in unchanged:
        problems.append(f'"{change.get("after")}" was already on your profile.')
    logger.info(
        "[profile-commands] applied candidate=%s operations=%d problems=%d",
        candidate_id,
        len(resolved),
        len(problems),
    )
    return CommandOutcome(
        status="partial" if problems else "applied",
        changes=changes or unchanged,
        problems=problems,
        clarification=clarification if problems else None,
    )


# ---------------------------------------------------------------------------
# Experience lines Eve asks about first
# ---------------------------------------------------------------------------


def _plainly_removes(message: str, operations: list[dict[str, Any]]) -> bool:
    """Whether they named each item to take off ("delete Java")."""
    said = f" {commands.key(message)} "
    return (
        bool(operations)
        and edit_requests.asks_removal(message)
        and all(
            item.get("op") == "remove_item"
            and f" {commands.key(item.get('value'))} " in said
            for item in operations
        )
    )


def experience_offer(
    planned: dict[str, Any], view: dict[str, Any], message: str = ""
) -> CommandOutcome:
    """Turn a fact the candidate told about a job into a line Eve offers to add.

    Nothing is saved here: Eve asks first and ``apply_experience_offer`` adds
    the line only after the candidate says yes. Something private, such as an
    illness in the family, is never offered.
    """
    if story_review.PRIVATE_MATTER.search(
        f"{message} {json.dumps(planned['operations'], ensure_ascii=False)}"
    ):
        return CommandOutcome(status="none")
    lines = [item for item in planned["operations"] if item.get("op") == "add_line"]
    if not lines:
        if planned["clarification"]:
            return CommandOutcome(
                status="clarify", clarification=planned["clarification"]
            )
        return CommandOutcome(status="none")
    item = lines[0]
    if edit_requests.placeholder_operation(item):
        return CommandOutcome(status="none")
    try:
        command = commands.resolve(item, view)
        commands.check_allowed(command.op)
    except commands.CommandError:
        return CommandOutcome(status="none")
    role = next(
        entry for entry in view["experience"] if entry["id"] == str(item["role_id"])
    )
    text_value = command.op["text"]
    if commands.key(text_value) in {
        commands.key(line["text"]) for line in role["lines"]
    }:
        return CommandOutcome(status="none")
    label = " at ".join(part for part in (role["title"], role["company"]) if part)
    return CommandOutcome(
        status="offer",
        offer={"role": command.op["role"], "label": label, "text": text_value},
    )


async def apply_experience_offer(
    candidate_id: str,
    offer: dict[str, Any],
    *,
    get_profile_payload: Callable[[str], Awaitable[dict[str, Any]]],
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None = None,
    report: ProgressReporter | None = None,
) -> CommandOutcome:
    """Add the experience line the candidate just agreed to."""

    async def progress(stage: str, label: str) -> None:
        if report is None:
            return
        try:
            await report(stage, label)
        except Exception:  # progress is cosmetic; never fail the edit for it
            logger.debug("[profile-commands] progress report failed", exc_info=True)

    role = _as_dict(offer.get("role"))
    try:
        view = commands.build_view(await get_profile_payload(candidate_id))
        match = next(
            (
                entry
                for entry in view["experience"]
                if commands.key(entry["company"]) == commands.key(role.get("company"))
                and commands.key(entry["title"]) == commands.key(role.get("title"))
            ),
            None,
        )
        if match is None:
            return CommandOutcome(
                status="failed",
                problems=["I couldn't find that role on your profile any more."],
            )
        command = commands.resolve(
            {
                "op": "add_line",
                "role_id": match["id"],
                "text": offer.get("text"),
                "after_line": None,
            },
            view,
        )
        commands.check_allowed(command.op)
    except commands.CommandError as error:
        return CommandOutcome(status="failed", problems=[str(error)])
    except Exception:
        logger.exception(
            "[profile-commands] experience offer failed candidate=%s", candidate_id
        )
        return CommandOutcome(status="failed")
    return await _save_resolved(
        candidate_id,
        [command],
        [],
        None,
        get_profile_payload=get_profile_payload,
        session_factory=session_factory,
        increment_matching_profile_revision=increment_matching_profile_revision,
        invalidate_profile_cache=invalidate_profile_cache,
        progress=progress,
    )


# ---------------------------------------------------------------------------
# Edits Eve checked with the candidate first
# ---------------------------------------------------------------------------


async def apply_checked_edit(
    candidate_id: str,
    pending: list[dict[str, Any]],
    *,
    get_profile_payload: Callable[[str], Awaitable[dict[str, Any]]],
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None = None,
    report: ProgressReporter | None = None,
) -> CommandOutcome:
    """Save exactly the edit Eve said back, now that the candidate said yes."""

    async def progress(stage: str, label: str) -> None:
        if report is None:
            return
        try:
            await report(stage, label)
        except Exception:  # progress is cosmetic; never fail the edit for it
            logger.debug("[profile-commands] progress report failed", exc_info=True)

    resolved: list[commands.ResolvedCommand] = []
    for item in pending or []:
        op, change = _as_dict(item.get("op")), _as_dict(item.get("change"))
        if not op.get("type") or not op.get("id"):
            continue
        try:
            commands.check_allowed(op)
        except commands.CommandError:
            continue
        resolved.append(commands.ResolvedCommand(op=op, change=change))
    if not resolved:
        return CommandOutcome(status="failed")
    resolved.sort(key=lambda command: _APPLY_ORDER.get(command.op["type"], 0))
    return await _save_resolved(
        candidate_id,
        resolved,
        [],
        None,
        get_profile_payload=get_profile_payload,
        session_factory=session_factory,
        increment_matching_profile_revision=increment_matching_profile_revision,
        invalidate_profile_cache=invalidate_profile_cache,
        progress=progress,
    )


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------


async def load_overrides(session_factory: Callable[[], Any], candidate_id: str) -> list:
    async with session_factory() as db:
        result = await db.execute(
            text(
                "SELECT raw_data->'candidate_overrides' FROM candidates WHERE id = :cid"
            ),
            {"cid": candidate_id},
        )
        row = result.fetchone()
    return _as_list(row[0]) if row else []


def _undo_change(op: dict[str, Any], *, exact: bool) -> dict[str, Any]:
    described = commands.describe_op(op)
    restored = described["before"]
    return {
        "section": commands.edit_section(op),
        "label": f"Undone: {described['label']}",
        "before": described["after"],
        "after": restored,
        "highlight": restored if exact and isinstance(restored, str) else None,
        "match": "substring",
        **({} if exact else {"rebuild": True}),
    }


def _pins(op: dict[str, Any]) -> bool:
    """Whether an undo operation is kept in force like any chat edit.

    Putting an original value back is pinned, so a later model run cannot
    re-apply the undone edit from the chat history. Restoring an empty field
    is not pinned, so the field can still be filled in later.
    """
    if op["type"] == "restore_text":
        # Pinning it would keep rewriting the renamed text everywhere, even
        # where the candidate later uses it on purpose.
        return False
    return not (op["type"] == "set_field" and op.get("value") in ("", None))


async def undo_edits(
    candidate_id: str,
    edit_ids: list[str],
    *,
    get_profile_payload: Callable[[str], Awaitable[dict[str, Any]]],
    session_factory: Callable[[], Any],
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]],
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None = None,
) -> CommandOutcome:
    """Undo the selected chat edits, newest first, on every profile store.

    An edit that recorded what it replaced is reversed exactly. An older edit
    that did not is dropped from the overrides and ``rebuild`` is set, so the
    caller rebuilds that part from the resume, voice call and chat.
    """
    wanted = {str(edit_id) for edit_id in edit_ids if edit_id}
    if not wanted:
        return CommandOutcome(
            status="clarify", clarification="Pick at least one change to undo."
        )
    try:
        async with session_factory() as db:
            async with db.begin():
                loaded = await _load(db, candidate_id)
                if loaded is None:
                    raise commands.CommandError("Your profile could not be found.")
                before = _copy(loaded)
                overrides = _as_list(loaded.legacy.raw.get("candidate_overrides"))
                selected = [
                    op
                    for op in overrides
                    if isinstance(op, dict)
                    and op.get("id") in wanted
                    and not op.get("undo_of")
                ]
                if not selected:
                    return CommandOutcome(
                        status="failed",
                        problems=[
                            "Those changes were already undone or replaced by a "
                            "newer edit."
                        ],
                    )
                remaining = list(overrides)
                for op in reversed(selected):
                    if op.get("type") == "replace_text" and commands.text_value(
                        op.get("replace")
                    ):
                        remaining = commands.drop_reverted(remaining, op)
                remaining = [
                    op
                    for op in remaining
                    if not (isinstance(op, dict) and op.get("id") in wanted)
                ]
                inverses: list[dict[str, Any]] = []
                changes: list[dict[str, Any]] = []
                rebuild = False
                for op in reversed(selected):
                    reverse = commands.inverse_ops(op)
                    if reverse is None:
                        rebuild = True
                        changes.append(_undo_change(op, exact=False))
                        continue
                    for item in reverse:
                        inverses.append(
                            {
                                **item,
                                "id": commands.uuid.uuid4().hex,
                                "at": commands._now(),
                                "undo_of": op["id"],
                            }
                        )
                    changes.append(_undo_change(op, exact=True))
                for op in inverses:
                    _apply(loaded, op)
                loaded.legacy.raw["candidate_overrides"] = commands.merge_overrides(
                    remaining, [op for op in inverses if _pins(op)]
                )
                await _write(db, candidate_id, loaded, before)
                if any(_matching_relevant(op) for op in selected):
                    await increment_matching_profile_revision(db, candidate_id)
    except commands.CommandError as error:
        return CommandOutcome(status="failed", problems=[str(error)])
    except Exception:
        logger.exception("[profile-commands] undo failed candidate=%s", candidate_id)
        return CommandOutcome(status="failed")
    if invalidate_profile_cache is not None:
        try:
            await invalidate_profile_cache(candidate_id)
        except Exception:
            logger.warning(
                "[profile-commands] cache invalidation failed candidate=%s",
                candidate_id,
            )

    problems: list[str] = []
    try:
        fresh = await get_profile_payload(candidate_id)
        for op in inverses:
            probe = copy.deepcopy(fresh)
            holds = commands.apply_to_payload(probe, op)
            if not holds or _comparable(probe) != _comparable(fresh):
                problems.append(
                    f"{commands.describe_op(op)['label']} could not be fully "
                    "restored on your profile."
                )
    except Exception:
        logger.exception("[profile-commands] undo verification failed")
    logger.info(
        "[profile-commands] undone candidate=%s edits=%d rebuild=%s",
        candidate_id,
        len(selected),
        rebuild,
    )
    return CommandOutcome(
        status="partial" if problems else "applied",
        changes=changes,
        problems=problems,
        rebuild=rebuild,
    )
