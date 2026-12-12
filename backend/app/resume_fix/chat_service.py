"""Job-scoped Eve chat for Fix My Resume.

A session belongs to exactly one (candidate, recommendation) pair and is
stored separately from Eve's main chat. Eve explains how the candidate's
resume compares with the selected job and proposes resume changes. Nothing
is applied here: proposals are validated, returned to the editor, and only
saved after the candidate approves them.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import text

from skill_normalization import canonical_skill_key

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 40
MAX_CHANGES_PER_REPLY = 5
MAX_CHANGE_CHARS = 1200

DOCUMENT_SECTIONS = (
    "summary",
    "skills",
    "work_experience",
    "projects",
    "education",
    "certifications",
)
DOCUMENT_ACTIONS = (
    "add_entry",
    "update_entry",
    "add_detail",
    "add_skill",
    "replace_text",
)
# Which actions make sense for each section of the editable resume.
SECTION_ACTIONS = {
    "summary": {"replace_text", "add_detail"},
    "skills": {"add_skill"},
    "work_experience": {"add_entry", "update_entry", "add_detail", "replace_text"},
    "projects": {"add_entry", "update_entry", "add_detail", "replace_text"},
    "education": {"add_entry"},
    "certifications": {"add_entry"},
}
ENTRY_SECTIONS = ("work_experience", "projects", "education")
ENTRY_LABEL_FIELDS = (
    "company",
    "employer",
    "title",
    "role",
    "name",
    "institution",
    "degree",
)
DETAIL_FIELDS = ("description", "responsibilities", "details", "bullets")

START_INSTRUCTION = "Start the Fix My Resume session for this job."
OPENING_INSTRUCTION = (
    "This is the start of the session. Greet the candidate (by first name if "
    "known), give the current match score for this job if it is available, "
    "explain the two to four most important gaps between their resume and this "
    "job and why each matters, mention honestly anything that editing cannot "
    "fix, and ask one focused first question. Do not propose document changes yet."
)

SYSTEM_PROMPT = (
    (Path(__file__).with_name("system_prompt.txt")).read_text(encoding="utf-8").strip()
)

_CHANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "section": {"type": "string", "enum": list(DOCUMENT_SECTIONS)},
        "action": {"type": "string", "enum": list(DOCUMENT_ACTIONS)},
        "target_entry_identifier": {"type": ["string", "null"]},
        "original_text": {"type": ["string", "null"]},
        "content": {"type": "string"},
        "candidate_evidence": {"type": "string"},
    },
    "required": [
        "section",
        "action",
        "target_entry_identifier",
        "original_text",
        "content",
        "candidate_evidence",
    ],
    "additionalProperties": False,
}

RESPONSE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "eve_fix_my_resume",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "question": {"type": ["string", "null"]},
                "document_changes": {"type": "array", "items": _CHANGE_SCHEMA},
            },
            "required": ["message", "question", "document_changes"],
            "additionalProperties": False,
        },
    },
}

SessionFactory = Callable[[], Any]


# ---------------------------------------------------------------------------
# Session storage
# ---------------------------------------------------------------------------


def _parse_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _serialize_message(row: Any) -> dict[str, Any]:
    created_at = row.get("created_at")
    return {
        "id": str(row.get("id")),
        "role": row.get("role"),
        "content": row.get("content"),
        "document_changes": _parse_payload(row.get("payload")).get("document_changes")
        or [],
        "created_at": created_at.isoformat()
        if hasattr(created_at, "isoformat")
        else created_at,
    }


async def load_messages(
    session_factory: SessionFactory,
    candidate_id: str,
    recommendation_id: str,
    limit: int = MAX_HISTORY_MESSAGES,
) -> list[dict[str, Any]]:
    """Return the most recent messages of this job's session, oldest first."""
    async with session_factory() as db:
        result = await db.execute(
            text("""
                SELECT id, role, content, payload, created_at FROM (
                    SELECT id, seq, role, content, payload, created_at
                    FROM resume_fix_chat_messages
                    WHERE candidate_id = :cid AND recommendation_id = :rid
                    ORDER BY seq DESC
                    LIMIT :limit
                ) recent
                ORDER BY seq ASC
            """),
            {"cid": candidate_id, "rid": recommendation_id, "limit": limit},
        )
        rows = result.mappings().all()
    return [_serialize_message(row) for row in rows]


async def append_messages(
    session_factory: SessionFactory,
    candidate_id: str,
    recommendation_id: str,
    messages: Iterable[dict[str, Any]],
) -> None:
    """Append one exchange atomically so the stored turns always alternate."""
    async with session_factory() as db:
        for message in messages:
            await db.execute(
                text("""
                    INSERT INTO resume_fix_chat_messages
                        (candidate_id, recommendation_id, role, content, payload)
                    VALUES (:cid, :rid, :role, :content, CAST(:payload AS jsonb))
                """),
                {
                    "cid": candidate_id,
                    "rid": recommendation_id,
                    "role": message["role"],
                    "content": message["content"],
                    "payload": json.dumps(
                        {"document_changes": message.get("document_changes") or []},
                        default=str,
                    ),
                },
            )
        await db.commit()


async def insert_opening_message(
    session_factory: SessionFactory,
    candidate_id: str,
    recommendation_id: str,
    content: str,
) -> None:
    """Store Eve's opening message only if the session is still empty."""
    async with session_factory() as db:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-chat:{candidate_id}:{recommendation_id}"},
        )
        await db.execute(
            text("""
                INSERT INTO resume_fix_chat_messages
                    (candidate_id, recommendation_id, role, content, payload)
                SELECT :cid, :rid, 'assistant', :content, '{}'::jsonb
                WHERE NOT EXISTS (
                    SELECT 1 FROM resume_fix_chat_messages
                    WHERE candidate_id = :cid AND recommendation_id = :rid
                )
            """),
            {"cid": candidate_id, "rid": recommendation_id, "content": content},
        )
        await db.commit()


async def clear_messages(
    session_factory: SessionFactory, candidate_id: str, recommendation_id: str
) -> None:
    async with session_factory() as db:
        await db.execute(
            text("""
                DELETE FROM resume_fix_chat_messages
                WHERE candidate_id = :cid AND recommendation_id = :rid
            """),
            {"cid": candidate_id, "rid": recommendation_id},
        )
        await db.commit()


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw or "").strip())
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError("Eve returned no JSON object") from None
        payload = json.loads(match.group())
    if not isinstance(payload, dict):
        raise ValueError("Eve returned a non-object payload")
    return payload


def build_llm_messages(
    context: dict[str, Any],
    history: list[dict[str, Any]],
    latest_message: str | None,
) -> list[dict[str, str]]:
    """Build the chat turns: system prompt + context, history, latest turn."""
    system = (
        SYSTEM_PROMPT
        + "\n\nCONTEXT (authoritative JSON):\n"
        + json.dumps(context, ensure_ascii=False, default=str)
    )
    messages = [{"role": "system", "content": system}]
    turns = [item for item in history if item.get("role") in {"user", "assistant"}]
    if turns and turns[0]["role"] == "assistant":
        messages.append({"role": "user", "content": START_INSTRUCTION})
    messages.extend(
        {"role": item["role"], "content": str(item["content"])} for item in turns
    )
    messages.append(
        {
            "role": "user",
            "content": latest_message if latest_message else OPENING_INSTRUCTION,
        }
    )
    return messages


async def generate_reply(
    client: Any,
    model: str,
    context: dict[str, Any],
    history: list[dict[str, Any]],
    latest_message: str | None,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask Eve for the next turn. ``latest_message=None`` starts a session."""
    response = await client.chat.completions.create(
        model=model,
        messages=build_llm_messages(context, history, latest_message),
        temperature=0.3,
        max_tokens=1500,
        response_format=RESPONSE_SCHEMA,
        _telemetry=telemetry or {},
    )
    payload = _parse_json_object(response.choices[0].message.content or "")
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Eve returned an empty message")
    changes = payload.get("document_changes")
    return {
        "message": message.strip(),
        "question": payload.get("question")
        if isinstance(payload.get("question"), str)
        else None,
        "document_changes": changes if isinstance(changes, list) else [],
    }


def fallback_opening_message(
    job_title: str | None, gap_report: list[dict[str, Any]]
) -> str:
    """Deterministic opening used when Eve's model is unavailable."""
    role = job_title or "this role"
    if not gap_report:
        return (
            f"Hi! I compared your resume with {role} and found no clear gaps. "
            "I can help you sharpen your summary or experience bullets for this job. "
            "What would you like to improve?"
        )
    lines = [f"Hi! I compared your resume with {role}. Here is what stands out:"]
    lines.extend(f"- {gap['label']}: {gap['detail']}" for gap in gap_report[:6])
    lines.append(
        "Tell me about any of these you have real experience with, "
        "and I'll suggest how to show it."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validation of proposed changes
# ---------------------------------------------------------------------------


def _normalize_space(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _tokens(value: Any) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9+#.]+", str(value or "").casefold())
        if len(token) > 2
    }


_UUID_PATTERN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)


def _numbers(value: Any) -> set[str]:
    # Identifiers are not facts; ignore them so they cannot "support" a metric.
    without_ids = _UUID_PATTERN.sub(" ", str(value or ""))
    return set(re.findall(r"\d+(?:[.,]\d+)?", without_ids))


def _find_once(haystack: str, needle: str) -> re.Match[str] | None:
    """Find ``needle`` in ``haystack`` ignoring whitespace and case differences."""
    words = _normalize_space(needle).split(" ")
    if not words or not words[0]:
        return None
    pattern = r"\s+".join(re.escape(word) for word in words)
    return re.search(pattern, str(haystack or ""), re.IGNORECASE)


def _replace_once(haystack: str, needle: str, replacement: str) -> str | None:
    match = _find_once(haystack, needle)
    if not match:
        return None
    return haystack[: match.start()] + replacement + haystack[match.end() :]


def entry_label(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if not isinstance(entry, dict):
        return ""
    return " ".join(
        str(entry.get(field) or "").strip()
        for field in ENTRY_LABEL_FIELDS
        if str(entry.get(field) or "").strip()
    )


def find_entry_index(entries: list[Any], identifier: str | None) -> int | None:
    """Return the single entry whose company/title/name matches ``identifier``."""
    target = _normalize_space(identifier).casefold()
    if not target:
        return None
    matches = []
    for index, entry in enumerate(entries):
        label = _normalize_space(entry_label(entry)).casefold()
        if label and (target in label or label in target):
            matches.append(index)
    return matches[0] if len(matches) == 1 else None


def _entry_text(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        return ""
    parts = []
    for field in (*ENTRY_LABEL_FIELDS, *DETAIL_FIELDS):
        value = entry.get(field)
        parts.append(
            "\n".join(map(str, value)) if isinstance(value, list) else str(value or "")
        )
    return "\n".join(parts)


def _locate_replace_target(
    resume: dict[str, Any], section: str, identifier: str | None, original: str
) -> tuple[str, int | None] | None:
    """Return where ``original`` lives: ('bio', None) or (section, index)."""
    if section == "summary":
        return (
            ("bio", None)
            if _find_once(str(resume.get("bio") or ""), original)
            else None
        )
    entries = list(resume.get(section) or [])
    if identifier:
        index = find_entry_index(entries, identifier)
        if index is not None and _find_once(_entry_text(entries[index]), original):
            return (section, index)
        return None
    found = [
        i for i, entry in enumerate(entries) if _find_once(_entry_text(entry), original)
    ]
    return (section, found[0]) if len(found) == 1 else None


def trusted_evidence_text(context: dict[str, Any], user_messages: Iterable[str]) -> str:
    """Text that may justify a new fact: server records plus the candidate's words."""
    resume_sources = context.get("resume") or {}
    trusted = {
        "candidate": context.get("candidate"),
        "canonical": resume_sources.get("canonical_candidate_profile"),
        "original": resume_sources.get("original_parsed_resume"),
        "latest": resume_sources.get("latest_edited_resume"),
        "candidate_messages": list(user_messages),
    }
    return json.dumps(trusted, ensure_ascii=False, default=str).casefold()


def _evidence_supported(evidence: str, trusted_text: str) -> bool:
    tokens = _tokens(evidence)
    if not tokens:
        return False
    found = sum(1 for token in tokens if token in trusted_text)
    return found / len(tokens) >= 0.6


def _in_document(document_text: str, original: str) -> bool:
    """``original`` appears exactly once in the uploaded resume's own text."""
    if not document_text or not original:
        return False
    haystack = _normalize_space(document_text).casefold()
    return haystack.count(_normalize_space(original).casefold()) == 1


def _validate_change(
    raw: Any,
    current_resume: dict[str, Any],
    trusted_text: str,
    document_text: str = "",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("change is not an object")
    section = raw.get("section")
    action = raw.get("action")
    if action == "update_entry":
        action = "add_detail"
    if section not in SECTION_ACTIONS or action not in SECTION_ACTIONS[section]:
        raise ValueError(f"unsupported {action} on {section}")
    content = _normalize_space(raw.get("content"))
    evidence = _normalize_space(raw.get("candidate_evidence"))
    identifier = _normalize_space(raw.get("target_entry_identifier")) or None
    original = _normalize_space(raw.get("original_text")) or None
    if not content or len(content) > MAX_CHANGE_CHARS:
        raise ValueError("content is empty or too long")
    if not evidence:
        raise ValueError("candidate_evidence is required")
    target_entry = None
    if action == "replace_text":
        if not original:
            raise ValueError("replace_text needs original_text")
        if _normalize_space(original).casefold() == content.casefold():
            raise ValueError("replacement does not change the text")
        location = _locate_replace_target(current_resume, section, identifier, original)
        if location is None and not _in_document(document_text, original):
            raise ValueError("original_text was not found in the resume")
        # A line found only in the uploaded document (e.g. a heading-less
        # line the parser skipped) is rewritten there; no structured target.
        target_entry = location[1] if location else None
        # A rewrite may rephrase, but must not introduce new numbers (dates,
        # metrics, team sizes) that appear nowhere in the candidate's record.
        allowed_numbers = _numbers(original) | _numbers(trusted_text)
        if _numbers(content) - allowed_numbers:
            raise ValueError("rewrite introduces unsupported numbers")
    else:
        if not _evidence_supported(evidence, trusted_text):
            raise ValueError("evidence is not supported by the candidate's record")
        if _numbers(content) - _numbers(trusted_text):
            raise ValueError("change introduces unsupported numbers")
        if action == "add_detail" and section in ENTRY_SECTIONS:
            target_entry = find_entry_index(
                list(current_resume.get(section) or []), identifier
            )
            if target_entry is None:
                raise ValueError("target entry is ambiguous or missing")
        if action == "add_skill":
            existing = {
                canonical_skill_key(skill)
                for skill in current_resume.get("skills") or []
            }
            if canonical_skill_key(content) in existing:
                raise ValueError("skill is already on the resume")
    return {
        "change_id": str(uuid.uuid4()),
        "section": section,
        "action": action,
        "target_entry": target_entry,
        "target_entry_identifier": identifier,
        "original_text": original if action == "replace_text" else None,
        "content": content,
        "candidate_evidence": evidence,
        "requires_approval": True,
    }


def finalize_changes(
    changes: Iterable[Any],
    current_resume: dict[str, Any],
    trusted_text: str,
    rejected_contents: set[str] | None = None,
    document_text: str = "",
) -> list[dict[str, Any]]:
    """Keep only safe, well-targeted changes and give each a server id."""
    accepted: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    rejected = {item.casefold() for item in (rejected_contents or set())}
    for raw in changes or []:
        try:
            change = _validate_change(raw, current_resume, trusted_text, document_text)
        except ValueError as exc:
            logger.info("resume_fix_change_dropped reason=%s", exc)
            continue
        key = (change["section"], change["action"], change["content"].casefold())
        if key in seen or change["content"].casefold() in rejected:
            continue
        seen.add(key)
        accepted.append(change)
        if len(accepted) >= MAX_CHANGES_PER_REPLY:
            break
    return accepted


# ---------------------------------------------------------------------------
# Applying approved changes to the structured resume
# ---------------------------------------------------------------------------


def _append_detail(entry: Any, content: str) -> Any:
    if isinstance(entry, str):
        return f"{entry.rstrip()}\n• {content}" if entry.strip() else f"• {content}"
    if not isinstance(entry, dict):
        return entry
    updated = dict(entry)
    field = next(
        (name for name in DETAIL_FIELDS if updated.get(name) not in (None, "")),
        "description",
    )
    current = updated.get(field)
    if isinstance(current, list):
        updated[field] = [*current, content]
    else:
        existing = str(current or "").rstrip()
        updated[field] = f"{existing}\n• {content}" if existing else f"• {content}"
    return updated


def _replace_in_entry(entry: Any, original: str, content: str) -> Any:
    if isinstance(entry, str):
        return _replace_once(entry, original, content) or entry
    if not isinstance(entry, dict):
        return entry
    updated = dict(entry)
    for field in (*DETAIL_FIELDS, *ENTRY_LABEL_FIELDS):
        value = updated.get(field)
        if isinstance(value, list):
            for index, item in enumerate(value):
                replaced = _replace_once(str(item), original, content)
                if replaced is not None:
                    updated[field] = [*value[:index], replaced, *value[index + 1 :]]
                    return updated
        elif isinstance(value, str):
            replaced = _replace_once(value, original, content)
            if replaced is not None:
                updated[field] = replaced
                return updated
    return updated


def _new_entry(section: str, content: str) -> dict[str, Any]:
    if section == "education":
        return {"degree": content}
    return {"title": content, "description": ""}


def _document_edit_section(
    resume: dict[str, Any], change: dict[str, Any]
) -> str | None:
    """Section holding a page edit's original text exactly once, if any."""
    original = str(change.get("original_text") or "")
    if not original:
        return None
    found = []
    if _find_once(str(resume.get("bio") or ""), original):
        found.append("summary")
    if _find_once(str(resume.get("headline") or ""), original):
        found.append("headline")
    for section in ENTRY_SECTIONS:
        if _locate_replace_target(resume, section, None, original):
            found.append(section)
    return found[0] if len(found) == 1 else None


def apply_changes_to_resume(
    resume: dict[str, Any], changes: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """Return the resume fields that change when ``changes`` are applied.

    The result only contains touched keys, each with its complete new value,
    so the editor can merge it into its draft without losing other edits.
    """
    updated = copy.deepcopy(resume or {})
    touched: set[str] = set()
    for change in changes:
        section = change.get("section")
        action = change.get("action")
        if section == "document" and action == "replace_text":
            # A line the candidate edited on the page: find the field.
            section = _document_edit_section(updated, change)
            if section is None:
                continue
            if section == "headline":
                replaced = _replace_once(
                    str(updated.get("headline") or ""),
                    str(change.get("original_text") or ""),
                    _normalize_space(change.get("content")),
                )
                if replaced is not None:
                    updated["headline"] = replaced
                    touched.add("headline")
                continue
            change = {**change, "section": section}
        content = _normalize_space(change.get("content"))
        if not content:
            continue
        if section == "skills":
            skills = list(updated.get("skills") or [])
            if canonical_skill_key(content) not in {
                canonical_skill_key(s) for s in skills
            }:
                skills.append(content)
            updated["skills"] = skills
            touched.add("skills")
        elif section == "summary":
            bio = str(updated.get("bio") or "")
            if action == "replace_text":
                replaced = _replace_once(
                    bio, str(change.get("original_text") or ""), content
                )
                if replaced is None:
                    continue
                bio = replaced
            else:
                bio = f"{bio.rstrip()} {content}".strip()
            updated["bio"] = bio
            touched.add("bio")
        elif section == "certifications":
            certifications = list(updated.get("certifications") or [])
            certifications.append(content)
            updated["certifications"] = certifications
            touched.add("certifications")
        elif section in ENTRY_SECTIONS:
            entries = list(updated.get(section) or [])
            if action == "add_entry":
                entries.append(_new_entry(section, content))
            elif action == "replace_text":
                original = str(change.get("original_text") or "")
                location = _locate_replace_target(
                    updated, section, change.get("target_entry_identifier"), original
                )
                if location is None:
                    continue
                index = location[1]
                entries[index] = _replace_in_entry(entries[index], original, content)
            else:
                index = find_entry_index(entries, change.get("target_entry_identifier"))
                if index is None:
                    continue
                entries[index] = _append_detail(entries[index], content)
            updated[section] = entries
            touched.add(section)
    return {key: updated[key] for key in touched}


def pending_suggestion(
    history: list[dict[str, Any]],
    resume: dict[str, Any],
    applied_ids: set[str],
    rejected_ids: set[str],
) -> dict[str, Any] | None:
    """Rebuild the unresolved proposal from Eve's latest message, if any."""
    last_assistant = next(
        (item for item in reversed(history) if item.get("role") == "assistant"), None
    )
    if not last_assistant:
        return None
    open_changes = [
        change
        for change in last_assistant.get("document_changes") or []
        if change.get("change_id") not in applied_ids
        and change.get("change_id") not in rejected_ids
    ]
    if not open_changes:
        return None
    return {
        "message": last_assistant.get("content"),
        "document_changes": open_changes,
        "resume_changes": apply_changes_to_resume(resume, open_changes) or None,
        "approval_required": True,
    }
