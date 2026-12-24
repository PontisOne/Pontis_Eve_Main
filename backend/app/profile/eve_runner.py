"""Versioned analyst + profile-writer runs for every candidate input.

Every channel (resume upload, voice call, chat message, manual edit) calls
``request_profile_ai``. A request takes the next sequence number for the
candidate in ``candidate_eve_ai_state`` and starts a run. A finished run is
saved only when its sequence is newer than the last saved one, so an older run
that finishes late can never overwrite a newer profile. When the writer
succeeds, its filters are copied into ``candidate_preferences`` and a matching
refresh is queued in the durable recommendation-refresh retry table.

If the process stops mid-run, the request stays pending (requested_seq is
ahead of completed_seq) and ``resume_stale_runs`` picks it up again.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text

from app.profile import (
    command_service,
    eve_ai,
    eve_context,
    eve_memory,
    private_matters,
    resume_update,
    role_evidence,
    story_review,
)
from app.profile.role_evaluation import (
    evidence_fingerprint,
    resolve_primary_role,
    validate_snapshot,
)

logger = logging.getLogger(__name__)

STALE_RUN_SECONDS = 600


@dataclass(frozen=True)
class EveRunnerDependencies:
    session_factory: Callable[[], Any]
    client: Any
    model: str
    get_candidate_row: Callable[[str], Awaitable[dict[str, Any]]]
    increment_matching_profile_revision: Callable[[Any, str], Awaitable[None]]
    invalidate_profile_cache: Callable[[str], Awaitable[Any]] | None = None


_dependencies: EveRunnerDependencies | None = None
# In-process coalescing: one active run per candidate; extra requests made
# while it runs collapse into a single follow-up run.
_active: dict[str, asyncio.Task[Any]] = {}
_rerun: set[str] = set()


def configure_dependencies(dependencies: EveRunnerDependencies) -> None:
    global _dependencies
    _dependencies = dependencies


def _deps() -> EveRunnerDependencies:
    if _dependencies is None:
        raise RuntimeError("Eve runner dependencies are not configured")
    return _dependencies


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


async def _bump_sequence(
    candidate_id: str, source: str, edit: dict[str, Any] | None
) -> int:
    async with _deps().session_factory() as db:
        async with db.begin():
            result = await db.execute(
                text("""
                    INSERT INTO candidate_eve_ai_state
                        (candidate_id, requested_seq, status, last_source,
                         pending_edits, requested_at, updated_at)
                    VALUES (:cid, 1, 'pending', :source,
                            CASE WHEN CAST(:edit AS jsonb) IS NULL THEN '[]'::jsonb
                                 ELSE jsonb_build_array(
                                     CAST(:edit AS jsonb)
                                     || jsonb_build_object('seq', 1))
                            END,
                            now(), now())
                    ON CONFLICT (candidate_id) DO UPDATE SET
                        requested_seq = candidate_eve_ai_state.requested_seq + 1,
                        status = 'pending',
                        last_source = EXCLUDED.last_source,
                        pending_edits = CASE
                            WHEN CAST(:edit AS jsonb) IS NULL
                                THEN candidate_eve_ai_state.pending_edits
                            ELSE candidate_eve_ai_state.pending_edits
                                || jsonb_build_array(
                                CAST(:edit AS jsonb)
                                || jsonb_build_object(
                                    'seq', candidate_eve_ai_state.requested_seq + 1))
                        END,
                        requested_at = now(),
                        updated_at = now()
                    RETURNING requested_seq
                """),
                {
                    "cid": candidate_id,
                    "source": source,
                    "edit": json.dumps(edit) if edit else None,
                },
            )
            row = result.fetchone()
    return int(row[0])


async def request_profile_ai(
    candidate_id: str,
    *,
    source: str,
    edit: dict[str, Any] | None = None,
    wait: bool = False,
) -> int:
    """Queue an analyst + writer run for the candidate and return its sequence.

    ``edit`` records a manual profile edit; the writer receives it as a
    candidate-authored NEW_MESSAGES entry so the edit becomes part of the
    profile instead of being overwritten by the next run.
    """
    seq = await _bump_sequence(candidate_id, source, edit)
    logger.info(
        "[eve-runner] requested candidate=%s seq=%d source=%s",
        candidate_id,
        seq,
        source,
    )
    _schedule(candidate_id)
    if wait:
        task = _active.get(candidate_id)
        if task is not None:
            await task
    return seq


def _schedule(candidate_id: str) -> None:
    active = _active.get(candidate_id)
    if active is not None and not active.done():
        _rerun.add(candidate_id)
        return
    task = asyncio.create_task(_drain(candidate_id))
    _active[candidate_id] = task


async def _drain(candidate_id: str) -> None:
    from sarvam_client import background_priority

    try:
        # A profile rebuild runs in the background: its model calls wait
        # behind anyone's live chat reply or resume parse, never the reverse.
        with background_priority():
            while True:
                _rerun.discard(candidate_id)
                await run_latest(candidate_id)
                if candidate_id not in _rerun:
                    return
    finally:
        _active.pop(candidate_id, None)


async def get_state(candidate_id: str) -> dict[str, Any]:
    async with _deps().session_factory() as db:
        result = await db.execute(
            text("""
                SELECT requested_seq, completed_seq, failed_seq, status, last_error,
                       writer_seen_candidate_messages, pending_edits, updated_at
                FROM candidate_eve_ai_state WHERE candidate_id = :cid
            """),
            {"cid": candidate_id},
        )
        row = result.mappings().fetchone()
    if not row:
        return {
            "requested_seq": 0,
            "completed_seq": 0,
            "failed_seq": 0,
            "status": "idle",
            "last_error": None,
            "writer_seen_candidate_messages": 0,
            "pending_edits": [],
        }
    state = dict(row)
    state["pending_edits"] = _as_list(state.get("pending_edits"))
    return state


_EDIT_OVERLAY_KEYS: dict[str, tuple[str, ...]] = {
    "name": ("name",),
    "headline": ("headline",),
    "location": ("location",),
    "bio": ("bio",),
    "experience_years": ("experience_years",),
    "skills": ("keySkills", "skills"),
    "certifications": ("certifications",),
    "preferred_roles": ("preferred_roles",),
    "hobbies": ("hobbies",),
    "availability": ("availability", "notice_period"),
    "salary_expectation": ("salary_expectation",),
    "additional_information": ("additional_information",),
}


def _overlay_experience(records: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": f"exp-{index}",
            "title": record.get("title", ""),
            "company": record.get("company", ""),
            "start_date": record.get("start_date") or record.get("startDate") or "",
            "end_date": record.get("end_date") or record.get("endDate") or "",
            "dates": record.get("dates", ""),
            "description": record.get("description", ""),
        }
        for index, record in enumerate(records)
        if isinstance(record, dict)
    ]


def _overlay_education(records: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "degree": record.get("degree", ""),
            "institution": record.get("institution", ""),
            "dates": record.get("dates", ""),
            "end_date": record.get("end_date") or record.get("endDate") or "",
        }
        for record in records
        if isinstance(record, dict)
    ]


def apply_pending_edits(payload: dict[str, Any], edits: list[Any]) -> dict[str, Any]:
    """Show manual edits immediately, before the writer has absorbed them.

    The writer's display overrides the legacy columns, so without this overlay
    a saved edit would vanish from the profile until the next run completes.
    Edits apply oldest first, so the newest value wins.
    """
    ordered = sorted(
        (edit for edit in edits if isinstance(edit, dict)),
        key=lambda edit: int(edit.get("seq") or 0),
    )
    for edit in ordered:
        changes = _as_dict(edit.get("changes"))
        for field, value in changes.items():
            if field == "work_experience" and isinstance(value, list):
                payload["experience"] = _overlay_experience(value)
            elif field == "education" and isinstance(value, list):
                payload["education"] = _overlay_education(value)
            else:
                for key in _EDIT_OVERLAY_KEYS.get(field, ()):
                    payload[key] = value
    return payload


def _edit_message(edit: dict[str, Any]) -> str:
    changes = _as_dict(edit.get("changes"))
    rendered = "; ".join(
        f"{field.replace('_', ' ')}: {json.dumps(value, ensure_ascii=False)}"
        for field, value in changes.items()
    )
    return (
        "I edited my profile directly and want these values used, replacing "
        f"anything earlier: {rendered}"
    )


def _experience_of(writer: dict[str, Any] | None) -> list[Any]:
    display = _as_dict(_as_dict(writer).get("display"))
    experience = display.get("experience")
    return experience if isinstance(experience, list) else []


def experience_is_frozen(
    previous_writer: dict[str, Any],
    *,
    new_voice_call: bool,
    resume_fingerprint: str,
    saved_resume_fingerprint: str,
    edits: list[dict[str, Any]],
) -> bool:
    """True when nothing in this run may change the experience lines.

    Experience comes from the resume and the voice call; the chat changes it
    only through explicit edits, which are re-applied on top after the save.
    So an ordinary chat message keeps every role's lines word for word. A new
    call, a new resume or a manual editor change to experience rebuilds them.
    A profile saved before resume fingerprints were recorded counts as having
    the same resume.
    """
    return (
        experience_rebuild_reason(
            previous_writer,
            new_voice_call=new_voice_call,
            resume_fingerprint=resume_fingerprint,
            saved_resume_fingerprint=saved_resume_fingerprint,
            edits=edits,
        )
        is None
    )


def experience_rebuild_reason(
    previous_writer: dict[str, Any],
    *,
    new_voice_call: bool,
    resume_fingerprint: str,
    saved_resume_fingerprint: str,
    edits: list[dict[str, Any]],
) -> str | None:
    """Why this run may rewrite the experience lines; None when it may not."""
    if not _experience_of(previous_writer):
        return "first profile"
    if new_voice_call:
        return "new voice call"
    if saved_resume_fingerprint and saved_resume_fingerprint != resume_fingerprint:
        return "new resume"
    if any("work_experience" in _as_dict(edit.get("changes")) for edit in edits):
        return "manual experience edit"
    return None


def _role_key(role: dict[str, Any]) -> tuple[str, str]:
    def norm(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

    return norm(role.get("company")), norm(role.get("title"))


def _has_lines(role: dict[str, Any]) -> bool:
    if str(role.get("scope") or "").strip():
        return True
    return any(
        str((bullet.get("text") if isinstance(bullet, dict) else bullet) or "").strip()
        for bullet in role.get("bullets") or []
    )


def keep_role_lines(
    writer: dict[str, Any], previous_writer: dict[str, Any]
) -> list[str]:
    """Give back the lines of a role a rebuild left empty; returns the roles.

    A rebuild (new call, new resume, manual edit) may reword a role's lines,
    but it never wipes them: the lines come from the resume and the call, and
    only the candidate can remove one, through an explicit chat edit. That
    edit is an override re-applied on every save, so it still wins.
    """
    experience = _as_dict(writer.get("display")).get("experience")
    if not isinstance(experience, list):
        return []
    previous_roles = [
        role for role in _experience_of(previous_writer) if isinstance(role, dict)
    ]
    restored: list[str] = []
    for role in experience:
        if not isinstance(role, dict) or _has_lines(role):
            continue
        company, title = _role_key(role)
        same = [
            item
            for item in previous_roles
            if _has_lines(item) and _role_key(item) == (company, title)
        ]
        if not same and company:
            by_company = [
                item
                for item in previous_roles
                if _has_lines(item) and _role_key(item)[0] == company
            ]
            same = by_company if len(by_company) == 1 else []
        if not same:
            continue
        role["scope"] = copy.deepcopy(same[0].get("scope"))
        role["bullets"] = copy.deepcopy(same[0].get("bullets") or [])
        restored.append(f"{role.get('title') or ''} at {role.get('company') or ''}")
    return restored


def keep_previous_experience(
    writer: dict[str, Any], previous_writer: dict[str, Any]
) -> None:
    """Put the previous experience lines and role documents back unchanged."""
    display = writer.get("display")
    if not isinstance(display, dict):
        return
    display["experience"] = copy.deepcopy(_experience_of(previous_writer))
    previous_roles = [
        document
        for document in _as_list(previous_writer.get("semantic_documents"))
        if isinstance(document, dict) and document.get("type") == "role"
    ]
    if previous_roles and isinstance(writer.get("semantic_documents"), list):
        writer["semantic_documents"] = [
            document
            for document in writer["semantic_documents"]
            if not (isinstance(document, dict) and document.get("type") == "role")
        ] + copy.deepcopy(previous_roles)


def _writer_certification_names(writer: dict[str, Any] | None) -> list[str]:
    display = _as_dict(_as_dict(writer).get("display"))
    return [
        str(item.get("name")).strip()
        for item in display.get("certifications") or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]


def merge_certifications(
    *,
    saved: list[Any],
    removed: list[Any],
    previous_writer: list[str],
    writer: list[str],
    new_text: str,
) -> tuple[list[str], list[str]]:
    """Fold one writer run's certifications into the saved list.

    Returns ``(certifications, certifications_removed)``. New writer
    certifications are added unless the candidate removed them earlier. A
    certification the previous run had and this run dropped is removed only
    when the candidate's new messages mention it (an explicit request); a
    silent omission by the model never deletes anything. A removed
    certification comes back when the candidate mentions it again.
    """
    from app.profile.service import certification_key

    mentioned_text = certification_key(new_text)

    def mentioned(name: str) -> bool:
        key = certification_key(name)
        return bool(key) and f" {key} " in f" {mentioned_text} "

    def name_of(item: Any) -> str:
        value = item.get("name") if isinstance(item, dict) else item
        return str(value or "").strip()

    saved_names = [name for name in map(name_of, saved) if name]
    tombstones = {
        certification_key(name): name
        for name in map(name_of, removed)
        if certification_key(name)
    }
    writer_keys = {certification_key(name) for name in writer}
    for name in previous_writer:
        key = certification_key(name)
        if key and key not in writer_keys and mentioned(name):
            tombstones.setdefault(key, name)
    removing = bool(re.search(r"\b(?:remove|delete|take off|drop)\b", new_text, re.I))
    for name in writer:
        key = certification_key(name)
        if key in tombstones and mentioned(name) and not removing:
            tombstones.pop(key)

    output: list[str] = []
    seen: set[str] = set()
    for name in [*saved_names, *writer]:
        key = certification_key(name)
        if not key or key in seen or key in tombstones:
            continue
        seen.add(key)
        output.append(name)
    return output, list(tombstones.values())


def sources_read(candidate: dict[str, Any], voice: str) -> dict[str, str]:
    """Which resume and which calls a planner run has read."""
    return {
        "resume": role_evidence.voice_fingerprint(
            eve_context.resume_identity_text(candidate)
        ),
        "voice": role_evidence.voice_fingerprint(voice),
    }


async def _load_memory(candidate_id: str) -> eve_memory.Memory | None:
    try:
        return await eve_memory.load(_deps().session_factory, candidate_id)
    except Exception:
        logger.warning("[eve-runner] memory unavailable", exc_info=True)
        return None


async def _absorb_plan(
    candidate_id: str, plan: dict[str, Any], read: dict[str, str]
) -> eve_memory.Memory | None:
    """Fold a planner run into Eve's memory; best-effort, never fails the run."""
    now = datetime.now(UTC)
    for item in plan.get("items") or []:
        item.pop("quote", None)  # their words, private ones too, are not kept
    try:
        return await eve_memory.update(
            _deps().session_factory,
            candidate_id,
            lambda memory: eve_memory.absorb_plan(memory, plan, read, now),
        )
    except Exception:
        logger.warning(
            "[eve-runner] memory update failed candidate=%s",
            candidate_id,
            exc_info=True,
        )
        return None


def _review_inputs(
    candidate: dict[str, Any],
    *,
    voice: str,
    chat_messages: list[dict[str, str]],
    role_evaluation: dict[str, Any] | None,
    memory: eve_memory.Memory | None,
) -> dict[str, Any]:
    """Everything the question planner reads about a candidate.

    It reads the profile as last saved; after a new resume, the new resume's
    own dates instead.
    """
    raw = _as_dict(candidate.get("raw_data"))
    resume_is_new = sources_read(candidate, voice)["resume"] != str(
        _as_dict(raw.get("eve_ai")).get("writer_resume_fingerprint") or ""
    )
    writer = None if resume_is_new else _as_dict(raw.get("profile_writer"))
    return {
        "TODAY": date.today().isoformat(),
        "RESUME": {"resume_text": eve_context.resume_text(candidate)},
        "PROFILE": _as_dict(_as_dict(writer).get("display")),
        "TIMELINE_FACTS": story_review.candidate_timeline(candidate, writer),
        # The planner decides which of these are still worth asking, so the
        # chat has one list of questions instead of several.
        "WRITER_CHECKS": _as_dict(writer).get("to_confirm") or [],
        "ROLE_GAPS": {
            key: value
            for key, value in (role_evaluation or {}).items()
            if key in {"role", "missing", "partially_demonstrated", "underrepresented"}
        },
        "EVE_MEMORY": eve_memory.for_planner(memory) if memory else {},
        "VOICE_TRANSCRIPT": eve_context.keep_newest(
            voice, eve_context.VOICE_TRANSCRIPT_BUDGET
        ),
        "CHAT_TRANSCRIPT": eve_context.keep_newest(
            eve_context.chat_transcript(chat_messages),
            eve_context.CHAT_TRANSCRIPT_BUDGET,
        ),
    }


async def _tick_missed_answers(
    plan: dict[str, Any], voice: str, chat_messages: list[dict[str, str]]
) -> None:
    transcript = f"{voice}\n{eve_context.chat_transcript(chat_messages)}"
    client, model = _deps().client, _deps().model
    # When it fails, absorb_plan keeps a mark so the next run looks again.
    plan["incomplete"] = not await story_review.tick_missed_answers(
        client, model, plan, transcript
    )
    await story_review.drop_wrong_answers(client, model, plan, transcript)


# One reading per candidate at a time, shared by every request that needs it.
_readings: dict[str, asyncio.Task[eve_memory.Memory | None]] = {}


async def _read_candidate(candidate_id: str) -> eve_memory.Memory | None:
    """Read the resume, every call and the chat, and write Eve's question sheet."""
    deps = _deps()
    candidate = await deps.get_candidate_row(candidate_id)
    voice = await eve_context.load_voice_transcript(deps.session_factory, candidate_id)
    chat_messages, _ = await eve_context.load_chat_history(
        deps.session_factory, candidate_id
    )
    plan = await story_review.run_story_review(
        deps.client,
        deps.model,
        _review_inputs(
            candidate,
            voice=voice,
            chat_messages=chat_messages,
            role_evaluation=None,
            memory=await _load_memory(candidate_id),
        ),
    )
    await _tick_missed_answers(plan, voice, chat_messages)
    return await _absorb_plan(candidate_id, plan, sources_read(candidate, voice))


def _reading_done(candidate_id: str, task: asyncio.Task[Any]) -> None:
    _readings.pop(candidate_id, None)
    if not task.cancelled():
        # Retrieved here because nobody may be waiting for it any more.
        task.exception()


async def ensure_memory(
    candidate_id: str, *, wait_seconds: float
) -> tuple[eve_memory.Memory | None, bool]:
    """Eve's memory, after she has read the latest resume and call.

    Returns ``(memory, fresh)``. When she has not read them yet this waits for
    the reading, up to ``wait_seconds``; past that the reading goes on in the
    background and the last memory, if any, is returned as not fresh.
    """
    deps = _deps()
    memory = await _load_memory(candidate_id)
    candidate = await deps.get_candidate_row(candidate_id)
    voice = await eve_context.load_voice_transcript(deps.session_factory, candidate_id)
    if memory is not None and memory["read"] == sources_read(candidate, voice):
        return memory, True
    task = _readings.get(candidate_id)
    if task is None:
        task = asyncio.create_task(_read_candidate(candidate_id))
        _readings[candidate_id] = task
        task.add_done_callback(lambda done: _reading_done(candidate_id, done))
    try:
        read = await asyncio.wait_for(asyncio.shield(task), wait_seconds)
    except TimeoutError:
        logger.info("[eve-runner] reading still running candidate=%s", candidate_id)
        return memory, False
    except Exception as error:
        logger.warning(
            "[eve-runner] reading failed candidate=%s error=%s",
            candidate_id,
            type(error).__name__,
        )
        return memory, False
    return (read, True) if read is not None else (memory, False)


async def run_latest(candidate_id: str) -> None:
    """Run the analyst and writer for the candidate's newest requested sequence."""
    deps = _deps()
    state = await get_state(candidate_id)
    seq = int(state.get("requested_seq") or 0)
    if seq <= int(state.get("completed_seq") or 0):
        return
    try:
        candidate = await deps.get_candidate_row(candidate_id)
    except Exception:
        logger.exception(
            "[eve-runner] candidate lookup failed candidate=%s", candidate_id
        )
        await _mark_failed(candidate_id, seq, "candidate lookup failed")
        return
    raw = _as_dict(candidate.get("raw_data"))
    previous_writer = _as_dict(raw.get("profile_writer"))

    voice = await eve_context.load_voice_transcript(deps.session_factory, candidate_id)
    # The writer keeps PREVIOUS_PROFILE wording unless something new arrives.
    # A voice call is new input just like a chat message: when the transcript
    # differs from the one the last saved profile absorbed, the writer rebuilds
    # experience from the resume and the call together.
    voice_fingerprint = role_evidence.voice_fingerprint(voice)
    new_voice_call = bool(voice_fingerprint) and voice_fingerprint != _as_dict(
        raw.get("eve_ai")
    ).get("writer_voice_fingerprint")
    evidence = role_evidence.build_role_evidence(candidate)
    # Fingerprint the uploaded resume itself, never data a chat edit changes.
    resume_fingerprint = role_evidence.voice_fingerprint(
        eve_context.resume_identity_text(candidate)
    )
    chat_messages, _ = await eve_context.load_chat_history(
        deps.session_factory, candidate_id
    )
    candidate_messages = [item for item in chat_messages if item["role"] == "user"]
    seen = int(state.get("writer_seen_candidate_messages") or 0)
    if seen > len(candidate_messages):
        seen = 0
    new_messages: list[dict[str, str]] = [
        {"role": "user", "content": item["content"]}
        for item in candidate_messages[seen:]
    ]
    edits = [
        edit for edit in state.get("pending_edits") or [] if isinstance(edit, dict)
    ]
    new_messages.extend(
        {"role": "user", "content": _edit_message(edit)} for edit in edits
    )

    inputs = {
        "RESUME": {"resume_text": eve_context.resume_text(candidate)},
        "PREVIOUS_PROFILE": previous_writer,
        "VOICE_TRANSCRIPT": eve_context.keep_newest(
            voice, eve_context.VOICE_TRANSCRIPT_BUDGET
        ),
        "CHAT_TRANSCRIPT": eve_context.keep_newest(
            eve_context.chat_transcript(chat_messages),
            eve_context.CHAT_TRANSCRIPT_BUDGET,
        ),
        "NEW_MESSAGES": new_messages,
        "ROLE_EVIDENCE": role_evidence.format_role_evidence(evidence),
        "NEW_VOICE_CALL": new_voice_call,
    }
    primary_role = resolve_primary_role(raw)
    inputs["PRIMARY_TARGET_ROLE"] = primary_role
    inputs["ROLE_CANDIDATE_EVIDENCE"] = role_candidate_evidence(candidate)
    inputs["ROLE_EVIDENCE_FINGERPRINT"] = (
        evidence_fingerprint(candidate, primary_role) if primary_role else ""
    )
    cached_role_evaluation = (
        validate_snapshot(
            _as_dict(raw.get("eve_ai")).get("role_evaluation"),
            role=primary_role,
            fingerprint=inputs["ROLE_EVIDENCE_FINGERPRINT"],
        )
        if primary_role
        else None
    )

    memory = await _load_memory(candidate_id)
    review_inputs = _review_inputs(
        candidate,
        voice=voice,
        chat_messages=chat_messages,
        role_evaluation=cached_role_evaluation,
        memory=memory,
    )

    analyst: dict[str, Any] | None = None
    writer: dict[str, Any] | None = None
    errors: list[str] = []
    results: list[dict[str, Any] | BaseException | None] = await asyncio.gather(
        eve_ai.run_analyst(deps.client, deps.model, inputs),
        eve_ai.run_writer(deps.client, deps.model, inputs),
        asyncio.sleep(0, result=cached_role_evaluation)
        if cached_role_evaluation
        else eve_ai.run_role_evaluation(deps.client, deps.model, inputs)
        if primary_role
        else asyncio.sleep(0, result=None),
        story_review.run_story_review(deps.client, deps.model, review_inputs),
        return_exceptions=True,
    )
    analyst_result, writer_result, role_evaluation, review_result = results
    review: dict[str, Any] | None = None
    if isinstance(review_result, BaseException):
        # Not an error for the run: the chat keeps the last good review and
        # the timeline facts are computed again at chat time.
        logger.warning(
            "[eve-runner] story review failed candidate=%s seq=%d; keeping last review",
            candidate_id,
            seq,
        )
    else:
        review = review_result
        if review and (
            (memory or {}).get("read") != sources_read(candidate, voice)
            or (memory or {}).get("unread")
        ):
            # A new resume or call, or a message that could not be read: look
            # once more for answers the plan missed.
            await _tick_missed_answers(review, voice, chat_messages)
        await _absorb_plan(candidate_id, review or {}, sources_read(candidate, voice))
    if isinstance(analyst_result, BaseException):
        errors.append(f"analyst: {type(analyst_result).__name__}")
        logger.warning(
            "[eve-runner] analyst failed candidate=%s seq=%d; keeping last good result",
            candidate_id,
            seq,
        )
    else:
        analyst = analyst_result
    if isinstance(writer_result, BaseException):
        errors.append(f"writer: {type(writer_result).__name__}")
        logger.warning(
            "[eve-runner] writer failed candidate=%s seq=%d; keeping previous profile",
            candidate_id,
            seq,
        )
    else:
        writer = await _complete_writer(
            deps, candidate_id, inputs, writer_result, evidence, new_voice_call
        )
        rebuild_reason = experience_rebuild_reason(
            previous_writer,
            new_voice_call=new_voice_call,
            resume_fingerprint=resume_fingerprint,
            saved_resume_fingerprint=str(
                _as_dict(raw.get("eve_ai")).get("writer_resume_fingerprint") or ""
            ),
            edits=edits,
        )
        if rebuild_reason is None:
            # A chat message never rewords experience; explicit chat edits
            # are re-applied on top of these lines when the run is saved.
            keep_previous_experience(writer, previous_writer)
            logger.info(
                "[eve-runner] experience kept candidate=%s seq=%d", candidate_id, seq
            )
        else:
            restored = keep_role_lines(writer, previous_writer)
            logger.info(
                "[eve-runner] experience rebuilt candidate=%s seq=%d reason=%s "
                "roles_kept_lines=%d",
                candidate_id,
                seq,
                rebuild_reason,
                len(restored),
            )
        # A replaced resume never drops a role or skill on its own: it stays
        # until the candidate tells Eve to remove it.
        resume_update.keep_unconfirmed(writer, previous_writer, raw)
        chat_said = eve_context.chat_transcript(chat_messages)
        private_matters.scrub_profile(
            writer,
            eve_context.resume_text(candidate),
            story_review.spoken_by_them(f"{voice}\n{chat_said}").splitlines(),
        )
    if isinstance(role_evaluation, BaseException):
        role_evaluation = None

    if analyst is None and writer is None:
        await _mark_failed(candidate_id, seq, "; ".join(errors))
        return

    saved = await _save(
        candidate_id,
        seq,
        analyst=analyst,
        writer=writer,
        role_evaluation=role_evaluation,
        story_review=review,
        seen_candidate_messages=len(candidate_messages) if writer is not None else seen,
        consumed_edit_seqs=[int(edit.get("seq") or 0) for edit in edits]
        if writer is not None
        else [],
        error="; ".join(errors) or None,
        previous_documents=previous_writer.get("semantic_documents"),
        previous_certifications=_writer_certification_names(previous_writer),
        new_messages_text="\n".join(item["content"] for item in new_messages),
        voice_fingerprint=voice_fingerprint,
        resume_fingerprint=resume_fingerprint,
    )
    if not saved:
        return
    # The writer may have changed the target role or the evidence; score the
    # role as it is now saved, not as it was when this run started.
    await refresh_role_evaluation(candidate_id)
    if deps.invalidate_profile_cache is not None:
        try:
            await deps.invalidate_profile_cache(candidate_id)
        except Exception:
            logger.warning(
                "[eve-runner] profile cache invalidation failed candidate=%s",
                candidate_id,
            )


def role_candidate_evidence(candidate: dict[str, Any]) -> dict[str, Any]:
    """The profile evidence the role evaluation judges the target role on."""
    evidence = {
        key: candidate.get(key) or _as_dict(candidate.get("raw_data")).get(key) or []
        for key in (
            "skills",
            "work_experience",
            "projects",
            "education",
            "certifications",
        )
    }
    evidence["summary"] = candidate.get("summary") or candidate.get("bio") or ""
    return evidence


async def refresh_role_evaluation(candidate_id: str) -> bool:
    """Evaluate the saved target role again if the stored evaluation is stale.

    The evaluation runs alongside the writer on the profile as it was when
    the run started. When the run changes the target role (a new role from
    the chat or a call) or the evidence, that evaluation no longer matches
    and the meter would ignore it until the next run. Best-effort; returns
    True when a fresh evaluation was saved.
    """
    deps = _deps()
    try:
        candidate = await deps.get_candidate_row(candidate_id)
        raw = _as_dict(candidate.get("raw_data"))
        role = resolve_primary_role(raw)
        if not role:
            return False
        fingerprint = evidence_fingerprint(candidate, role)
        if validate_snapshot(
            _as_dict(raw.get("eve_ai")).get("role_evaluation"),
            role=role,
            fingerprint=fingerprint,
        ):
            return False
        evaluation = await eve_ai.run_role_evaluation(
            deps.client,
            deps.model,
            {
                "PRIMARY_TARGET_ROLE": role,
                "ROLE_EVIDENCE_FINGERPRINT": fingerprint,
                "ROLE_CANDIDATE_EVIDENCE": role_candidate_evidence(candidate),
            },
        )
        async with deps.session_factory() as db:
            async with db.begin():
                await db.execute(
                    text("""
                        UPDATE candidates
                        SET raw_data = jsonb_set(
                                COALESCE(raw_data, '{}'::jsonb),
                                '{eve_ai}',
                                COALESCE(raw_data->'eve_ai', '{}'::jsonb)
                                    || CAST(:patch AS jsonb),
                                true),
                            updated_at = now()
                        WHERE id = :cid
                    """),
                    {
                        "cid": candidate_id,
                        "patch": json.dumps({"role_evaluation": evaluation}),
                    },
                )
    except Exception as error:
        logger.warning(
            "[eve-runner] role re-evaluation failed candidate=%s error=%s",
            candidate_id,
            type(error).__name__,
        )
        return False
    logger.info("[eve-runner] role re-evaluated candidate=%s", candidate_id)
    return True


async def _complete_writer(
    deps: EveRunnerDependencies,
    candidate_id: str,
    inputs: dict[str, Any],
    writer: dict[str, Any],
    evidence: list[dict[str, Any]],
    new_voice_call: bool,
) -> dict[str, Any]:
    """Check a writer result against the resume and the call before saving.

    After a new call, a role whose call details were left out entirely gets one
    writer retry with feedback naming it; if the retry fails, the first result
    is kept. Resume periods are then copied onto every matching role. Chat
    commands are re-applied after the save, so explicit chat edits still win.
    """
    if new_voice_call:
        missing = role_evidence.roles_missing_call_details(writer, evidence)
        if missing:
            logger.info(
                "[eve-runner] writer left out call details "
                "candidate=%s roles=%d; retrying",
                candidate_id,
                len(missing),
            )
            feedback = (
                "Your previous attempt left out everything the candidate said on "
                "the call about these roles: "
                + "; ".join(missing)
                + ". Rewrite their scope line and bullets so each combines its "
                "resume points and call points (rule 10)."
            )
            try:
                writer = await eve_ai.run_writer(
                    deps.client, deps.model, {**inputs, "WRITER_FEEDBACK": feedback}
                )
            except Exception as error:
                logger.warning(
                    "[eve-runner] writer retry failed candidate=%s error=%s; "
                    "keeping first result",
                    candidate_id,
                    type(error).__name__,
                )
        # Whatever the writer still dropped goes in as a short bullet, so the
        # call is never silently lost (the call fingerprint is saved after
        # this run and the call is not offered to the writer as new again).
        filled = role_evidence.add_missing_call_points(
            writer,
            evidence,
            shorten=eve_ai.concise_line,
            max_bullets=eve_ai.MAX_ROLE_BULLETS,
        )
        if filled:
            logger.info(
                "[eve-runner] added call details candidate=%s roles=%d",
                candidate_id,
                len(filled),
            )
    added = role_evidence.add_missing_resume_roles(
        writer,
        evidence,
        shorten=eve_ai.concise_line,
        max_bullets=eve_ai.MAX_ROLE_BULLETS,
    )
    if added:
        logger.info(
            "[eve-runner] added resume roles the writer left out candidate=%s roles=%d",
            candidate_id,
            len(added),
        )
    changed = role_evidence.enforce_resume_periods(writer, evidence)
    if changed:
        logger.info(
            "[eve-runner] restored resume periods candidate=%s roles=%d",
            candidate_id,
            len(changed),
        )
    return writer


async def _mark_failed(candidate_id: str, seq: int, error: str) -> None:
    async with _deps().session_factory() as db:
        async with db.begin():
            await db.execute(
                text("""
                    UPDATE candidate_eve_ai_state
                    SET failed_seq = GREATEST(failed_seq, :seq),
                        status = CASE WHEN requested_seq <= :seq
                                      THEN 'failed' ELSE status END,
                        last_error = :error, updated_at = now()
                    WHERE candidate_id = :cid
                """),
                {"cid": candidate_id, "seq": seq, "error": error[:500]},
            )
    logger.error(
        "[eve-runner] run failed candidate=%s seq=%d error=%s", candidate_id, seq, error
    )


def preferences_from_filters(filters: dict[str, Any]) -> dict[str, Any]:
    """Map writer filters onto candidate_preferences columns (only known values)."""
    values: dict[str, Any] = {}
    titles = [
        str(item).strip()
        for item in filters.get("target_titles") or []
        if str(item).strip()
    ]
    if titles:
        values["preferred_roles"] = titles
    base = _as_dict(filters.get("base_location"))
    locations = [str(base.get("city") or "").strip()] + [
        str(item).strip() for item in filters.get("target_countries") or []
    ]
    locations = list(dict.fromkeys(item for item in locations if item))
    if locations:
        values["preferred_locations"] = locations
    industries = [
        str(item).strip()
        for item in filters.get("industries") or []
        if str(item).strip()
    ]
    if industries:
        values["preferred_industries"] = industries
    employment_labels = {
        "full_time": "Full-time",
        "part_time": "Part-time",
        "contract": "Contract",
        "freelance": "Freelance",
        "internship": "Internship",
    }
    employment = [
        employment_labels[item]
        for item in filters.get("employment_types") or []
        if item in employment_labels
    ]
    if employment:
        values["employment_types"] = employment
    modes = [
        item
        for item in filters.get("work_modes") or []
        if item in {"remote", "hybrid", "on_site"}
    ]
    if len(modes) == 1:
        values["remote_preference"] = {
            "remote": "Remote",
            "hybrid": "Hybrid",
            "on_site": "On-site",
        }[modes[0]]
    elif len(modes) > 1:
        values["remote_preference"] = "Flexible"
    salary = eve_context._salary_text(_as_dict(filters.get("salary")))
    if salary:
        values["expected_salary"] = salary
    availability = str(filters.get("availability_text") or "").strip()
    if availability:
        values["notice_period"] = availability
    if isinstance(filters.get("willing_to_relocate"), bool):
        values["willing_to_relocate"] = filters["willing_to_relocate"]
    return values


async def _sync_preferences(
    db: Any, candidate_id: str, filters: dict[str, Any]
) -> bool:
    """Replace candidate_preferences values with the writer's latest filters.

    The writer already applies "later statements win", so its values replace
    older ones instead of being merged with them. Unknown values never clear
    an existing column. Returns True when anything changed.
    """
    values = preferences_from_filters(filters)
    if not values:
        return False
    result = await db.execute(
        text("""
            SELECT preferred_roles, preferred_locations, preferred_industries,
                   employment_types, remote_preference, expected_salary, notice_period,
                   willing_to_relocate
            FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1
        """),
        {"cid": candidate_id},
    )
    existing = result.mappings().fetchone()
    json_columns = {
        "preferred_roles",
        "preferred_locations",
        "preferred_industries",
        "employment_types",
    }
    if existing is None:
        columns = ", ".join(values)
        placeholders = ", ".join(
            f"CAST(:{key} AS jsonb)" if key in json_columns else f":{key}"
            for key in values
        )
        params = {
            key: json.dumps(value) if key in json_columns else value
            for key, value in values.items()
        }
        await db.execute(
            text(
                "INSERT INTO candidate_preferences "
                f"(id, candidate_id, {columns}, updated_at) "
                f"VALUES (gen_random_uuid(), :cid, {placeholders}, now())"
            ),
            {"cid": candidate_id, **params},
        )
        return True
    changes = {}
    for key, value in values.items():
        current = existing.get(key)
        if key in json_columns:
            current = _as_list(current)
        if current != value:
            changes[key] = value
    if not changes:
        return False
    assignments = ", ".join(
        f"{key} = CAST(:{key} AS jsonb)" if key in json_columns else f"{key} = :{key}"
        for key in changes
    )
    params = {
        key: json.dumps(value) if key in json_columns else value
        for key, value in changes.items()
    }
    await db.execute(
        text(
            f"UPDATE candidate_preferences SET {assignments}, updated_at = now() "
            "WHERE candidate_id = :cid"
        ),
        {"cid": candidate_id, **params},
    )
    return True


async def _sync_certifications(
    db: Any,
    candidate_id: str,
    *,
    previous: list[str],
    writer: list[str],
    new_text: str,
) -> None:
    """Persist the writer's certifications into raw_data.certifications."""
    row = await db.execute(
        text("""
            SELECT raw_data->'certifications' AS certifications,
                   raw_data->'certifications_removed' AS removed
            FROM candidates WHERE id = :cid
        """),
        {"cid": candidate_id},
    )
    current = row.mappings().fetchone() or {}
    saved = _as_list(current.get("certifications"))
    removed = _as_list(current.get("removed"))
    certifications, tombstones = merge_certifications(
        saved=saved,
        removed=removed,
        previous_writer=previous,
        writer=writer,
        new_text=new_text,
    )
    if certifications == saved and tombstones == removed:
        return
    await db.execute(
        text("""
            UPDATE candidates
            SET raw_data = jsonb_set(
                    jsonb_set(COALESCE(raw_data, '{}'::jsonb), '{certifications}',
                              CAST(:certifications AS jsonb), true),
                    '{certifications_removed}', CAST(:removed AS jsonb), true),
                updated_at = now()
            WHERE id = :cid
        """),
        {
            "cid": candidate_id,
            "certifications": json.dumps(certifications),
            "removed": json.dumps(tombstones),
        },
    )


async def _save(
    candidate_id: str,
    seq: int,
    *,
    analyst: dict[str, Any] | None,
    writer: dict[str, Any] | None,
    seen_candidate_messages: int,
    consumed_edit_seqs: list[int],
    error: str | None,
    previous_documents: Any = None,
    previous_certifications: list[str] | None = None,
    new_messages_text: str = "",
    role_evaluation: dict[str, Any] | None = None,
    story_review: dict[str, Any] | None = None,
    voice_fingerprint: str = "",
    resume_fingerprint: str = "",
) -> bool:
    deps = _deps()
    async with deps.session_factory() as db:
        async with db.begin():
            locked = await db.execute(
                text(
                    "SELECT completed_seq FROM candidate_eve_ai_state "
                    "WHERE candidate_id = :cid FOR UPDATE"
                ),
                {"cid": candidate_id},
            )
            row = locked.fetchone()
            if row is None or int(row[0]) >= seq:
                logger.info(
                    "[eve-runner] discarded stale run candidate=%s seq=%d",
                    candidate_id,
                    seq,
                )
                return False
            eve_ai_patch: dict[str, Any] = {"input_seq": seq}
            if role_evaluation is not None:
                eve_ai_patch["role_evaluation"] = role_evaluation
            if story_review is not None:
                # The facts live in Eve's memory, without anything private.
                eve_ai_patch["story_review"] = {**story_review, "facts": []}
            if analyst is not None:
                # The analyst guides Eve's questions only. Profile strength is
                # computed from the saved profile (app.profile.profile_meter).
                eve_ai_patch["analyst"] = analyst["analyst"]
            if writer is not None:
                dates = eve_ai.analyse_experience_dates(writer["display"]["experience"])
                eve_ai_patch["resume_notes"] = eve_ai.resume_notes(dates)
                eve_ai_patch["experience_total"] = {
                    "years": dates["years"],
                    "months": dates["months"],
                }
                # Record which voice transcript this profile absorbed, so the
                # next run knows whether a call is new.
                eve_ai_patch["writer_voice_fingerprint"] = voice_fingerprint
                # And which resume, so a new resume rebuilds experience.
                eve_ai_patch["writer_resume_fingerprint"] = resume_fingerprint
            set_writer = (
                "jsonb_set(base, '{profile_writer}', CAST(:writer AS jsonb), true)"
                if writer is not None
                else "base"
            )
            await db.execute(
                text(f"""
                    UPDATE candidates
                    SET raw_data = (
                        SELECT jsonb_set({set_writer}, '{{eve_ai}}',
                            COALESCE(base->'eve_ai', '{{}}'::jsonb)
                                || CAST(:patch AS jsonb),
                            true)
                        FROM (
                            SELECT COALESCE(raw_data, '{{}}'::jsonb) AS base
                        ) AS current
                    ),
                    updated_at = now()
                    WHERE id = :cid
                """),
                {
                    "cid": candidate_id,
                    "patch": json.dumps(eve_ai_patch),
                    **({"writer": json.dumps(writer)} if writer is not None else {}),
                },
            )
            await db.execute(
                text("""
                    UPDATE candidate_eve_ai_state
                    SET completed_seq = :seq,
                        status = CASE WHEN requested_seq <= :seq
                                      THEN 'completed' ELSE 'pending' END,
                        last_error = :error,
                        writer_seen_candidate_messages = :seen,
                        pending_edits = COALESCE((
                            SELECT jsonb_agg(edit)
                            FROM jsonb_array_elements(pending_edits) AS edit
                            WHERE NOT ((edit->>'seq')::bigint
                                       = ANY(CAST(:consumed AS bigint[])))
                        ), '[]'::jsonb),
                        completed_at = now(), updated_at = now()
                    WHERE candidate_id = :cid
                """),
                {
                    "cid": candidate_id,
                    "seq": seq,
                    "error": error,
                    "seen": seen_candidate_messages,
                    "consumed": consumed_edit_seqs,
                },
            )
            if writer is not None:
                await _sync_certifications(
                    db,
                    candidate_id,
                    previous=previous_certifications or [],
                    writer=_writer_certification_names(writer),
                    new_text=new_messages_text,
                )
            matching_changed = False
            if writer is not None:
                preferences_changed = await _sync_preferences(
                    db, candidate_id, writer["filters"]
                )
                documents_changed = writer["semantic_documents"] != previous_documents
                if preferences_changed or documents_changed:
                    # The writer rewrites prose on most turns; only re-match
                    # when structured matching inputs actually moved.
                    from candidate_job_matching_service import (
                        matching_inputs_differ_from_latest_batch,
                    )

                    matching_changed = await matching_inputs_differ_from_latest_batch(
                        db, candidate_id
                    )
            # Explicit candidate edits (chat commands) outrank the writer: put
            # back anything this run changed, in the same transaction.
            if await command_service.reapply_overrides(db, candidate_id):
                matching_changed = True
            if matching_changed:
                await deps.increment_matching_profile_revision(db, candidate_id)
    logger.info(
        "[eve-runner] saved candidate=%s seq=%d analyst=%s writer=%s "
        "matching_refresh=%s",
        candidate_id,
        seq,
        analyst is not None,
        writer is not None,
        matching_changed,
    )
    return True


async def resume_stale_runs(limit: int = 20) -> int:
    """Restart runs left pending by a stopped process. Returns how many restarted."""
    async with _deps().session_factory() as db:
        result = await db.execute(
            text("""
                SELECT candidate_id FROM candidate_eve_ai_state
                WHERE requested_seq > GREATEST(completed_seq, failed_seq)
                  AND updated_at < now() - (:stale * interval '1 second')
                ORDER BY updated_at
                LIMIT :limit
            """),
            {"stale": STALE_RUN_SECONDS, "limit": limit},
        )
        candidates = [str(row[0]) for row in result.fetchall()]
    for candidate_id in candidates:
        if candidate_id in _active:
            continue
        await request_profile_ai(candidate_id, source="recovery")
    return len(candidates)
