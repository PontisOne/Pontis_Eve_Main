"""Job-scoped Eve chat for Fix My Resume.

A session belongs to exactly one (candidate, recommendation) pair and is
stored separately from Eve's main chat. Eve explains how the candidate's
resume compares with the selected job, proposes resume changes, and carries
out the candidate's own edit requests (rename, fix a typo, remove a line,
undo). Nothing is saved here: changes are validated and returned to the
editor. Eve's suggestions wait for approval; a change the candidate asked
for word for word is marked ``direct`` and the editor applies it at once,
with Undo.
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

from app.documents.text_diff import words_pattern
from skill_normalization import canonical_skill_key

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 40
MAX_CHANGES_PER_REPLY = 5
MAX_CHANGE_CHARS = 1200
# An added bullet must stay one short line. Eve is told to keep it to about 15
# words; this is a hard stop with some slack so a paragraph never lands.
MAX_ADDED_LINE_WORDS = 25

DOCUMENT_SECTIONS = (
    "header",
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
    "remove_text",
)
# Which actions make sense for each section of the editable resume. Any
# existing wording can be rewritten or removed when the candidate asks;
# additions only go where the section already holds that kind of item.
SECTION_ACTIONS = {
    "header": {"replace_text", "remove_text"},
    "summary": {"replace_text", "add_detail", "remove_text"},
    "skills": {"add_skill", "replace_text", "remove_text"},
    "work_experience": {
        "add_entry", "update_entry", "add_detail", "replace_text", "remove_text",
    },
    "projects": {
        "add_entry", "update_entry", "add_detail", "replace_text", "remove_text",
    },
    "education": {"add_entry", "replace_text", "remove_text"},
    "certifications": {"add_entry", "replace_text", "remove_text"},
}
# Edits of existing wording: they name the text they change (original_text).
TEXT_EDIT_ACTIONS = ("replace_text", "remove_text")
# Section view: a whole section, entry or bullet removed or moved (item_key).
ITEM_ACTIONS = ("remove_item", "move_item")
# Contact lines at the top of the resume, in the structured copy.
HEADER_FIELDS = ("name", "email", "phone", "location", "headline")
UNDO_SCOPES = ("none", "last", "all", "matching")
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
    "This is the start of the session. In under 80 words: greet the candidate "
    "(by first name if known) in a few words, give the current match score for "
    "this job if it is available, list the top two or three gaps as short "
    "bullets (a few words each, no explanations), note in one short line "
    "anything editing cannot fix, and end with one short question about the "
    "first gap. Do not propose document changes yet."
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
        "direct": {"type": "boolean"},
        "all_occurrences": {"type": "boolean"},
    },
    "required": [
        "section",
        "action",
        "target_entry_identifier",
        "original_text",
        "content",
        "candidate_evidence",
        "direct",
        "all_occurrences",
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
                "undo": {
                    "type": "object",
                    "properties": {
                        "scope": {"type": "string", "enum": list(UNDO_SCOPES)},
                        "text": {"type": ["string", "null"]},
                    },
                    "required": ["scope", "text"],
                    "additionalProperties": False,
                },
            },
            "required": ["message", "question", "document_changes", "undo"],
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


def _close_json(text: str) -> str:
    """A reply cut off mid-object, closed where it stopped.

    The model sometimes stops writing a change part-way and pads the rest of
    its tokens with whitespace. Everything it wrote before is kept: an open
    string is dropped (a cut word such as "Ka" for "Kafka" is never kept),
    so is a dangling comma, key or colon, and the
    open objects and lists are closed. Missing fields fall back to their
    defaults (a change without "direct" stays a suggestion that needs a yes).
    """
    stack: list[str] = []
    in_string = escaped = False
    string_start = 0
    for index, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string, string_start = True, index
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack:
            stack.pop()
    out = text[:string_start] if in_string else text
    while True:
        trimmed = out.rstrip()
        if trimmed.endswith(","):
            trimmed = trimmed[:-1]
        # A key with no value yet: drop it ("direct": / "direct").
        trimmed = (
            re.sub(r',?\s*"[^"]*"\s*:?\s*$', "", trimmed)
            if re.search(r'[{,]\s*"[^"]*"\s*:?\s*$', trimmed)
            else trimmed
        )
        if trimmed == out:
            break
        out = trimmed
    return out + "".join(reversed(stack))


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(raw or "").strip())
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        try:
            payload = json.loads(match.group()) if match else None
        except json.JSONDecodeError:
            payload = None
        if payload is None:
            start = cleaned.find("{")
            if start < 0:
                raise ValueError("Eve returned no JSON object") from None
            payload = json.loads(_close_json(cleaned[start:]))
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
        max_tokens=1000,
        response_format=RESPONSE_SCHEMA,
        _telemetry=telemetry or {},
    )
    payload = _parse_json_object(response.choices[0].message.content or "")
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Eve returned an empty message")
    changes = payload.get("document_changes")
    undo = payload.get("undo") if isinstance(payload.get("undo"), dict) else {}
    scope = undo.get("scope") if undo.get("scope") in UNDO_SCOPES else "none"
    return {
        "message": message.strip(),
        "question": payload.get("question")
        if isinstance(payload.get("question"), str)
        else None,
        "document_changes": changes if isinstance(changes, list) else [],
        "undo": {
            "scope": scope,
            "text": undo.get("text") if isinstance(undo.get("text"), str) else None,
        },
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
    lines = [f"Hi! I compared your resume with {role}. Top gaps:"]
    lines.extend(f"- {gap['label']}: {gap['detail']}" for gap in gap_report[:3])
    lines.append("Have you worked with any of these?")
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
    return re.search(words_pattern(words), str(haystack or ""), re.IGNORECASE)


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
    if len(matches) == 1:
        return matches[0]
    if matches:
        return None
    # "Acme Pay, Backend Engineer" or "Backend Engineer at Acme Pay": the
    # entry most of whose own fields the identifier names, if only one does.
    scores = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        named = sum(
            1
            for field in ENTRY_LABEL_FIELDS
            if (value := _normalize_space(entry.get(field)).casefold())
            and re.search(rf"(?<!\w){re.escape(value)}(?!\w)", target)
        )
        if named:
            scores.append((named, index))
    if not scores:
        return None
    best = max(score for score, _index in scores)
    top = [index for score, index in scores if score == best]
    return top[0] if len(top) == 1 else None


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


def _field_texts(resume: dict[str, Any], section: str) -> list[tuple[str, int | None]]:
    """(text, entry index) pairs of one section of the structured resume."""
    if section == "header":
        return [(str(resume.get(key) or ""), None) for key in HEADER_FIELDS]
    if section == "summary":
        return [(str(resume.get("bio") or ""), None)]
    if section == "skills":
        return [(str(skill or ""), None) for skill in resume.get("skills") or []]
    if section == "certifications":
        return [
            (_entry_text(item), index)
            for index, item in enumerate(resume.get("certifications") or [])
        ]
    return [
        (_entry_text(entry), index)
        for index, entry in enumerate(resume.get(section) or [])
    ]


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
    if section in {"header", "skills"}:
        found = [
            text
            for text, _ in _field_texts(resume, section)
            if _find_once(text, original)
        ]
        return (section, None) if len(found) == 1 else None
    entries = list(resume.get(section) or [])
    if identifier and section in ENTRY_SECTIONS:
        index = find_entry_index(entries, identifier)
        if index is not None and _find_once(_entry_text(entries[index]), original):
            return (section, index)
        return None
    found = [
        i for i, entry in enumerate(entries) if _find_once(_entry_text(entry), original)
    ]
    return (section, found[0]) if len(found) == 1 else None


def _count_in(text: str, needle: str) -> int:
    words = _normalize_space(needle).split(" ")
    if not words or not words[0]:
        return 0
    return len(re.findall(words_pattern(words), str(text or ""), re.IGNORECASE))


def _searchable_text(resume: dict[str, Any], document_text: str) -> str:
    """The candidate's own wording: the uploaded file, else the structured copy."""
    if document_text:
        return document_text
    parts = [str(resume.get(key) or "") for key in (*HEADER_FIELDS, "bio")]
    parts += [str(skill or "") for skill in resume.get("skills") or []]
    for section in (*ENTRY_SECTIONS, "certifications"):
        parts += [_entry_text(entry) for entry in resume.get(section) or []]
    return "\n".join(part for part in parts if part.strip())


def _occurrences(resume: dict[str, Any], document_text: str, original: str) -> int:
    return _count_in(_searchable_text(resume, document_text), original)


# A misspelled target ("pontisoen") is matched to the resume's own words only
# when one place is clearly the closest; short words are never guessed.
FUZZY_MIN_RATIO = 0.82
FUZZY_MIN_CHARS = 4
_EDGE_PUNCTUATION = ",;:.|•·()[]\"'"


def fuzzy_locate(needle: str, haystack: str) -> str | None:
    """The verbatim span of ``haystack`` that ``needle`` most likely means.

    Used when the candidate's words do not appear exactly (a typo, a missing
    space, different punctuation). Returns None unless one span is a clear,
    close match.
    """
    from difflib import SequenceMatcher

    target = _normalize_space(needle)
    if len(target.replace(" ", "")) < FUZZY_MIN_CHARS:
        return None
    size = len(target.split(" "))
    key = target.casefold()
    scored: dict[str, float] = {}
    for line in str(haystack or "").splitlines():
        tokens = list(re.finditer(r"\S+", line))
        for width in {max(1, size - 1), size, size + 1}:
            for start in range(0, max(0, len(tokens) - width + 1)):
                first, last = tokens[start], tokens[start + width - 1]
                span = line[first.start() : last.end()].strip(_EDGE_PUNCTUATION + " ")
                if not span:
                    continue
                ratio = SequenceMatcher(None, key, span.casefold()).ratio()
                if ratio > scored.get(span, 0.0):
                    scored[span] = ratio
    if not scored:
        return None
    ranked = sorted(scored.items(), key=lambda item: item[1], reverse=True)
    best, ratio = ranked[0]
    if ratio < FUZZY_MIN_RATIO:
        return None
    rivals = [
        span for span, value in ranked[1:]
        if value >= ratio - 0.04
        and span.casefold() not in best.casefold()
        and best.casefold() not in span.casefold()
    ]
    return None if rivals else best


def trim_to_changed_words(original: str, content: str) -> tuple[str, str]:
    """Drop the words a rewrite keeps at its start and end.

    "PontisOne Pvt Ltd" -> "Pontis One Pvt Ltd" becomes "PontisOne" ->
    "Pontis One", so the untouched words are never rewritten (or restyled)
    in the candidate's document.
    """
    old, new = original.split(), content.split()
    start = 0
    while start < min(len(old), len(new)) - 1 and old[start] == new[start]:
        start += 1
    end = 0
    while (
        end < min(len(old), len(new)) - start - 1
        and old[len(old) - 1 - end] == new[len(new) - 1 - end]
    ):
        end += 1
    trimmed_old = " ".join(old[start : len(old) - end])
    trimmed_new = " ".join(new[start : len(new) - end])
    if not trimmed_old or not trimmed_new:
        return original, content
    return trimmed_old, trimmed_new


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


def _new_words_supported(original: str, content: str, said: str) -> bool:
    """A direct edit only brings in words and numbers the candidate typed."""
    said_key = said.casefold()
    new_tokens = _tokens(content) - _tokens(original)
    if any(token not in said_key for token in new_tokens):
        return False
    return not (_numbers(content) - _numbers(original) - _numbers(said))


def _validate_text_edit(
    raw: dict[str, Any],
    section: str,
    action: str,
    content: str,
    current_resume: dict[str, Any],
    trusted_text: str,
    document_text: str,
    latest_message: str,
) -> dict[str, Any]:
    """Check a rewrite or removal of existing wording and pin down its text."""
    identifier = _normalize_space(raw.get("target_entry_identifier")) or None
    original = _normalize_space(raw.get("original_text"))
    every = raw.get("all_occurrences") is True
    direct = raw.get("direct") is True and bool(latest_message.strip())
    if not original:
        raise ValueError(f"{action} needs original_text")
    if action == "replace_text" and original == content:
        raise ValueError("replacement does not change the text")
    haystack = _searchable_text(current_resume, document_text)
    count = _occurrences(current_resume, document_text, original)
    if count == 0:
        # The candidate's words were slightly off: use the resume's own.
        guessed = fuzzy_locate(original, haystack)
        if guessed is None:
            raise ValueError("original_text was not found in the resume")
        if action == "replace_text":
            content = _respell(original, guessed, content)
        original = guessed
        count = _occurrences(current_resume, document_text, original)
    if action == "replace_text":
        trimmed_old, trimmed_new = trim_to_changed_words(original, content)
        trimmed_count = _occurrences(current_resume, document_text, trimmed_old)
        if trimmed_count == count or (every and trimmed_count >= 1):
            original, content, count = trimmed_old, trimmed_new, trimmed_count
    location = _locate_replace_target(current_resume, section, identifier, original)
    if not every and count != 1 and location is None:
        raise ValueError("original_text is not unique in the resume")
    if count == 0:
        raise ValueError("original_text was not found in the resume")
    if action == "replace_text":
        if direct:
            if not _new_words_supported(original, content, latest_message):
                raise ValueError("direct edit adds words the candidate did not say")
        else:
            # A rewrite may rephrase, but must not introduce new numbers
            # (dates, metrics, team sizes) the candidate's record lacks.
            allowed_numbers = _numbers(original) | _numbers(trusted_text)
            if _numbers(content) - allowed_numbers:
                raise ValueError("rewrite introduces unsupported numbers")
    evidence = _normalize_space(raw.get("candidate_evidence"))
    if direct or not evidence:
        evidence = _normalize_space(latest_message)[:300] or original
    return {
        "change_id": str(uuid.uuid4()),
        "section": section,
        "action": action,
        "target_entry": location[1] if location else None,
        "target_entry_identifier": identifier,
        "original_text": original,
        "content": content if action == "replace_text" else "",
        "candidate_evidence": evidence,
        "direct": direct,
        "all_occurrences": every and count > 1,
        "requires_approval": True,
    }


def _respell(typed: str, found: str, content: str) -> str:
    """Keep a rewrite consistent when its target was matched by spelling.

    "change pontisoen pvt to Pontis One pvt": the words kept from the typed
    target are the resume's own, not the typo.
    """
    typed_words, found_words = typed.split(), found.split()
    if len(typed_words) != len(found_words):
        return content
    mapping = {
        word.casefold(): real
        for word, real in zip(typed_words, found_words, strict=True)
    }
    return " ".join(mapping.get(word.casefold(), word) for word in content.split())


def _validate_change(
    raw: Any,
    current_resume: dict[str, Any],
    trusted_text: str,
    document_text: str = "",
    latest_message: str = "",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("change is not an object")
    section = raw.get("section")
    action = raw.get("action")
    if action == "update_entry":
        action = "add_detail"
    if action == "replace_text" and not _normalize_space(raw.get("content")):
        action = "remove_text"  # "replace my name with nothing" is a removal
    if section not in SECTION_ACTIONS or action not in SECTION_ACTIONS[section]:
        raise ValueError(f"unsupported {action} on {section}")
    content = _normalize_space(raw.get("content"))
    if action != "remove_text" and (not content or len(content) > MAX_CHANGE_CHARS):
        raise ValueError("content is empty or too long")
    if action in TEXT_EDIT_ACTIONS:
        return _validate_text_edit(
            raw, section, action, content, current_resume, trusted_text,
            document_text, latest_message,
        )
    evidence = _normalize_space(raw.get("candidate_evidence"))
    identifier = _normalize_space(raw.get("target_entry_identifier")) or None
    # "Add Kafka to my skills": a skill the candidate names in this message
    # is added at once, like any edit they spelled out.
    direct = (
        action == "add_skill"
        and raw.get("direct") is True
        and _mentions_skill(latest_message, content)
    )
    if direct:
        evidence = _normalize_space(latest_message)[:300]
    if not evidence:
        raise ValueError("candidate_evidence is required")
    if action == "add_detail" and len(content.split()) > MAX_ADDED_LINE_WORDS:
        raise ValueError("added line is too long")
    target_entry = None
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
        entry = list(current_resume.get(section) or [])[target_entry]
        if _find_once(_entry_text(entry), content):
            raise ValueError("line is already in that entry")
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
        "original_text": None,
        "content": content,
        "candidate_evidence": evidence,
        "direct": direct,
        "all_occurrences": False,
        "requires_approval": True,
    }


def change_key(change: Any) -> tuple[str, str] | None:
    """What a change adds, independent of its id: a skill or a line of text.

    Two changes with the same key add the same thing, so once one of them is
    applied (from any place in the editor) the other is no longer offered.
    """
    if not isinstance(change, dict):
        return None
    if change.get("action") in TEXT_EDIT_ACTIONS:
        original = _normalize_space(change.get("original_text")).casefold()
        content = _normalize_space(change.get("content")).casefold()
        if not original:
            return None
        return (str(change.get("action")), f"{original}->{content}")
    content = _normalize_space(change.get("content"))
    if not content:
        return None
    if change.get("action") == "add_skill":
        return ("skill", canonical_skill_key(content))
    words = re.findall(r"[a-z0-9+#]+", content.casefold())
    return ("text", " ".join(words)) if words else None


def finalize_changes(
    changes: Iterable[Any],
    current_resume: dict[str, Any],
    trusted_text: str,
    rejected_contents: set[str] | None = None,
    document_text: str = "",
    document_sections: Iterable[str] | None = None,
    existing_changes: Iterable[Any] | None = None,
    latest_message: str = "",
) -> list[dict[str, Any]]:
    """Keep only safe, well-targeted changes and give each a server id.

    ``document_sections`` are the sections the uploaded resume has. When it
    is known, a change that would need a section the resume does not have is
    dropped: Fix My Resume never creates a new section.

    ``existing_changes`` are changes already applied or approved for this
    job's resume; a change that adds the same skill or line again is dropped.
    """
    sections = set(document_sections or ())
    existing = {key for key in map(change_key, existing_changes or ()) if key}
    accepted: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    rejected = {item.casefold() for item in (rejected_contents or set())}
    for raw in changes or []:
        try:
            change = _validate_change(
                raw, current_resume, trusted_text, document_text, latest_message
            )
        except ValueError as exc:
            logger.info("resume_fix_change_dropped reason=%s", exc)
            continue
        if (
            sections
            and change["action"] not in TEXT_EDIT_ACTIONS
            and change["section"] not in sections
        ):
            logger.info(
                "resume_fix_change_dropped reason=section %s not in resume",
                change["section"],
            )
            continue
        key = change_key(change)
        if key in existing:
            logger.info("resume_fix_change_dropped reason=already added")
            continue
        content = change["content"]
        if key in seen or (content and content.casefold() in rejected):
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


_SEPARATOR = r"[ \t]*(?:,|;|\||•|·|/)[ \t]*"


def _text_pattern(text: str) -> re.Pattern[str] | None:
    words = _normalize_space(text).split(" ")
    if not words or not words[0]:
        return None
    return re.compile(words_pattern(words), re.IGNORECASE)


def _remove_from_string(value: str, pattern: re.Pattern[str], every: bool) -> str:
    """``value`` without the matched words, their bullet line or separator."""
    result = value
    for _ in range(50 if every else 1):
        match = pattern.search(result)
        if not match:
            break
        start, end = match.start(), match.end()
        line_start = result.rfind("\n", 0, start) + 1
        line_end = result.find("\n", end)
        line_end = len(result) if line_end == -1 else line_end
        before = result[line_start:start]
        after = result[end:line_end]
        if not re.sub(r"[\s•\-–*·]", "", before) and not after.strip(" .;,"):
            # The whole line (a bullet): drop it with its line break.
            start, end = line_start, line_end
            if end < len(result):
                end += 1
            elif start > 0:
                start -= 1
        else:
            following = re.match(_SEPARATOR, result[end:])
            preceding = re.search(_SEPARATOR + r"$", result[:start])
            if following:
                end += following.end()
            elif preceding:
                start = preceding.start()
        result = result[:start] + result[end:]
    return re.sub(r"[ \t]{2,}", " ", result).strip()


def _edit_value(
    value: Any, pattern: re.Pattern[str], content: str, remove: bool, every: bool
) -> tuple[Any, int]:
    """Rewrite or remove the matched words inside one field; count edits."""
    if isinstance(value, str):
        if not pattern.search(value):
            return value, 0
        if remove:
            return _remove_from_string(value, pattern, every), 1
        return pattern.sub(lambda _m: content, value, count=0 if every else 1), 1
    if isinstance(value, list):
        whole = [
            index
            for index, item in enumerate(value)
            if isinstance(item, str)
            and pattern.fullmatch(_normalize_space(item).strip(" •-"))
        ]
        if remove and whole and not every:
            # "SQL" removes the "SQL" item itself, not a word of "SQL Server".
            return [item for index, item in enumerate(value) if index != whole[0]], 1
        items, edits = [], 0
        for item in value:
            if edits and not every:
                items.append(item)
                continue
            if (
                remove
                and isinstance(item, str)
                and pattern.fullmatch(_normalize_space(item).strip(" •-"))
            ):
                edits += 1
                continue
            new, count = _edit_value(item, pattern, content, remove, every)
            items.append(new)
            edits += count
        return items, edits
    if isinstance(value, dict):
        updated, edits = dict(value), 0
        known = (*ENTRY_LABEL_FIELDS, *DETAIL_FIELDS)
        for field in (*known, *[key for key in value if key not in known]):
            if field not in updated or (edits and not every):
                continue
            new, count = _edit_value(updated[field], pattern, content, remove, every)
            if count:
                updated[field] = new
                edits += count
        return updated, edits
    return value, 0


_SECTION_KEYS = {
    "header": HEADER_FIELDS,
    "summary": ("bio",),
    "skills": ("skills",),
    "work_experience": ("work_experience",),
    "projects": ("projects",),
    "education": ("education",),
    "certifications": ("certifications",),
}
_ALL_TEXT_KEYS = (*HEADER_FIELDS, "bio", "skills", *ENTRY_SECTIONS, "certifications")


def _apply_text_edit(updated: dict[str, Any], change: dict[str, Any]) -> set[str]:
    """Apply a rewrite/removal of existing wording; return the touched keys.

    The change's own section is searched first, then the rest of the resume
    (a line on the page may sit in another parsed field).
    """
    pattern = _text_pattern(change.get("original_text") or "")
    if pattern is None:
        return set()
    remove = change.get("action") == "remove_text"
    every = change.get("all_occurrences") is True
    content = _normalize_space(change.get("content"))
    preferred = _SECTION_KEYS.get(str(change.get("section")), ())
    touched: set[str] = set()
    for key in dict.fromkeys([*preferred, *_ALL_TEXT_KEYS]):
        if key not in updated or updated.get(key) in (None, ""):
            continue
        value = updated[key]
        if key in ENTRY_SECTIONS and isinstance(change.get("target_entry"), int):
            index = change["target_entry"]
            entries = list(value or [])
            if key == change.get("section") and 0 <= index < len(entries) and not every:
                new, count = _edit_value(
                    entries[index], pattern, content, remove, False
                )
                if count:
                    entries[index] = new
                    updated[key] = entries
                    return {key}
        new, count = _edit_value(value, pattern, content, remove, every)
        if count:
            updated[key] = new
            touched.add(key)
            if not every:
                break
    return touched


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
        if action in TEXT_EDIT_ACTIONS and section != "document":
            touched |= _apply_text_edit(updated, change)
            continue
        if action == "move_item":
            continue  # order does not change what the resume shows for matching
        if action == "remove_item":
            touched |= _remove_item(updated, change)
            continue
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


def _remove_detail(value: Any, content: str) -> Any:
    """``value`` without the bullet/sentence ``content`` that was appended."""
    if isinstance(value, list):
        key = _normalize_space(content).casefold()
        return [item for item in value if _normalize_space(item).casefold() != key]
    if not isinstance(value, str):
        return value
    words = r"\s+".join(re.escape(word) for word in content.split())
    if not words:
        return value
    pattern = re.compile(r"(?:\n?[ \t]*•[ \t]*|[ \t]+)?" + words, re.IGNORECASE)
    return pattern.sub("", value, count=1).strip()


def _undo_replace(value: Any, original: str, content: str) -> Any:
    if isinstance(value, list):
        return [_undo_replace(item, original, content) for item in value]
    if isinstance(value, dict):
        return {k: _undo_replace(v, original, content) for k, v in value.items()}
    if isinstance(value, str):
        return _replace_once(value, content, original) or value
    return value


def revert_changes_from_resume(
    resume: dict[str, Any], changes: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """Undo ``changes`` in the structured resume; returns the touched fields.

    Used when an approved change could not be written into the candidate's
    own document: the copy used for matching must not claim what the
    document does not show.
    """
    updated = copy.deepcopy(resume or {})
    touched: set[str] = set()
    for change in changes:
        section = change.get("section")
        action = change.get("action")
        if action == "remove_text":
            touched |= _restore_removed(updated, change)
            continue
        if action == "move_item":
            continue
        if action == "remove_item":
            touched |= _restore_item(updated, change)
            continue
        content = _normalize_space(change.get("content"))
        if not content:
            continue
        if action == "replace_text":
            original = _normalize_space(change.get("original_text"))
            if not original:
                continue
            for key in _ALL_TEXT_KEYS:
                before = updated.get(key)
                after = _undo_replace(before, original, content)
                if after != before:
                    updated[key] = after
                    touched.add(key)
                    break
        elif section == "skills":
            key = canonical_skill_key(content)
            skills = list(updated.get("skills") or [])
            kept = [skill for skill in skills if canonical_skill_key(skill) != key]
            if len(kept) != len(skills):
                updated["skills"] = kept
                touched.add("skills")
        elif section == "summary":
            bio = str(updated.get("bio") or "")
            after = _remove_detail(bio, content)
            if after != bio:
                updated["bio"] = after
                touched.add("bio")
        elif section == "certifications":
            items = list(updated.get("certifications") or [])
            kept = _remove_detail(items, content)
            if kept != items:
                updated["certifications"] = kept
                touched.add("certifications")
        elif section in ENTRY_SECTIONS:
            entries = list(updated.get(section) or [])
            if action == "add_entry":
                new = _new_entry(section, content)
                for index in range(len(entries) - 1, -1, -1):
                    entry = entries[index]
                    if isinstance(entry, dict) and all(
                        _normalize_space(entry.get(k)).casefold()
                        == _normalize_space(v).casefold()
                        for k, v in new.items()
                        if v
                    ):
                        del entries[index]
                        break
            else:
                index = find_entry_index(entries, change.get("target_entry_identifier"))
                if index is None:
                    continue
                entry = entries[index]
                if isinstance(entry, str):
                    entries[index] = _remove_detail(entry, content)
                elif isinstance(entry, dict):
                    entry = dict(entry)
                    for name in DETAIL_FIELDS:
                        if entry.get(name) not in (None, ""):
                            entry[name] = _remove_detail(entry[name], content)
                    entries[index] = entry
            if entries != list(updated.get(section) or []):
                updated[section] = entries
                touched.add(section)
    return {key: updated[key] for key in touched}


def _best_entry(entries: list[Any], text_value: str) -> int | None:
    """The entry a section-view item's first line names (most shared words)."""
    wanted = _tokens(text_value.splitlines()[0] if text_value else "")
    best, score = None, 0.0
    for index, entry in enumerate(entries):
        label = _tokens(entry_label(entry))
        if not label:
            continue
        overlap = len(label & wanted) / len(label)
        if overlap > score:
            best, score = index, overlap
    return best if score >= 0.5 else None


def _remove_item(updated: dict[str, Any], change: dict[str, Any]) -> set[str]:
    """A removed section, entry or bullet leaves the copy used for matching.

    What is taken out is kept on the change (``_restore``), so undoing it
    puts back exactly that.
    """
    kind = change.get("item_kind")
    section = str(change.get("section") or "")
    text_value = str(change.get("original_text") or "")
    key = {"summary": "bio"}.get(section, section)
    if kind == "section" and key in updated:
        change["_restore"] = {"key": key, "index": None, "value": updated[key]}
        updated[key] = "" if key == "bio" else []
        return {key}
    if kind == "entry" and section in (*ENTRY_SECTIONS, "certifications"):
        entries = list(updated.get(section) or [])
        index = _best_entry(entries, text_value)
        if index is None:
            return set()
        change["_restore"] = {"key": section, "index": index, "value": entries[index]}
        del entries[index]
        updated[section] = entries
        return {section}
    if kind == "bullet" and text_value:
        before = copy.deepcopy(updated.get(section))
        touched = _apply_text_edit(
            updated,
            {"action": "remove_text", "section": section, "original_text": text_value},
        )
        if touched:
            change["_restore"] = {"key": section, "index": None, "value": before}
        return touched
    return set()


def _restore_item(updated: dict[str, Any], change: dict[str, Any]) -> set[str]:
    restore = change.get("_restore")
    if not isinstance(restore, dict) or not restore.get("key"):
        return set()
    key, index, value = restore["key"], restore.get("index"), restore.get("value")
    if index is None:
        updated[key] = value
        return {key}
    entries = list(updated.get(key) or [])
    entries.insert(min(int(index), len(entries)), value)
    updated[key] = entries
    return {key}


def _restore_removed(updated: dict[str, Any], change: dict[str, Any]) -> set[str]:
    """Put removed wording back into the structured copy used for matching.

    The document itself is always rebuilt from the original upload, so only
    the copy used for scoring needs the text again (its exact spot there
    does not matter for matching).
    """
    original = _normalize_space(change.get("original_text"))
    section = change.get("section")
    if not original:
        return set()
    if section == "skills":
        skills = list(updated.get("skills") or [])
        keys = {canonical_skill_key(skill) for skill in skills}
        if canonical_skill_key(original) not in keys:
            updated["skills"] = [*skills, original]
            return {"skills"}
        return set()
    if section == "summary":
        bio = str(updated.get("bio") or "")
        if not _find_once(bio, original):
            updated["bio"] = f"{bio.rstrip()} {original}".strip()
            return {"bio"}
        return set()
    if section == "certifications":
        certifications = list(updated.get("certifications") or [])
        updated["certifications"] = [*certifications, original]
        return {"certifications"}
    if section in ENTRY_SECTIONS:
        entries = list(updated.get(section) or [])
        index = change.get("target_entry")
        if not isinstance(index, int):
            index = find_entry_index(entries, change.get("target_entry_identifier"))
        if isinstance(index, int) and 0 <= index < len(entries):
            if not _find_once(_entry_text(entries[index]), original):
                entries[index] = _append_detail(entries[index], original)
                updated[section] = entries
                return {section}
    return set()


# Eve's recent replies whose unresolved proposals stay open: a follow-up
# question ("What did you use Docker for there?") must not drop the skill
# change still waiting for approval.
PENDING_LOOKBACK = 3


def pending_suggestion(
    history: list[dict[str, Any]],
    resume: dict[str, Any],
    applied_ids: set[str],
    rejected_ids: set[str],
) -> dict[str, Any] | None:
    """Rebuild the unresolved proposals from Eve's latest replies, if any.

    Newer proposals come first; an older one adding the same skill or line
    is left out.
    """
    replies = [item for item in reversed(history) if item.get("role") == "assistant"]
    open_changes: list[dict[str, Any]] = []
    keys: set[tuple[str, str]] = set()
    for reply in replies[:PENDING_LOOKBACK]:
        for change in reply.get("document_changes") or []:
            if change.get("direct"):
                # Applied the moment the candidate asked; never a suggestion.
                continue
            if (
                change.get("change_id") in applied_ids
                or change.get("change_id") in rejected_ids
            ):
                continue
            key = change_key(change)
            if key in keys:
                continue
            if key:
                keys.add(key)
            open_changes.append(change)
    if not open_changes:
        return None
    return {
        "message": replies[0].get("content"),
        "document_changes": open_changes,
        "resume_changes": apply_changes_to_resume(resume, open_changes) or None,
        "approval_required": True,
    }


def _mentions_skill(text: str, skill: str) -> bool:
    """The text names the skill as a whole word ("Go" is not in "Google")."""
    name = _normalize_space(skill).casefold()
    if not name:
        return False
    pattern = rf"(?<![a-z0-9+#]){re.escape(name)}(?![a-z0-9+#])"
    return re.search(pattern, str(text or "").casefold()) is not None


def skills_without_experience_line(
    added_changes: Iterable[Any], resume: dict[str, Any]
) -> list[str]:
    """Skills added for this job that no role or project line shows yet.

    Eve asks where the candidate used each of these, one at a time, so the
    skill appears in real experience and not only in the skills list.
    """
    changes = [item for item in added_changes or [] if isinstance(item, dict)]
    lines = [
        _entry_text(entry)
        for section in ("work_experience", "projects")
        for entry in resume.get(section) or []
    ]
    lines += [
        str(item.get("content") or "")
        for item in changes
        if item.get("action") != "add_skill"
    ]
    needed: list[str] = []
    for item in changes:
        skill = _normalize_space(item.get("content"))
        if item.get("action") != "add_skill" or not skill:
            continue
        if any(_mentions_skill(line, skill) for line in lines):
            continue
        if canonical_skill_key(skill) not in {canonical_skill_key(s) for s in needed}:
            needed.append(skill)
    return needed


def _text(entry: dict[str, Any], *fields: str) -> str:
    return next(
        (str(entry.get(f)).strip() for f in fields if str(entry.get(f) or "").strip()),
        "",
    )


def _experience_options(resume: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """The candidate's roles (or projects): (label to list, phrase for one)."""
    roles = []
    for entry in resume.get("work_experience") or []:
        if not isinstance(entry, dict):
            continue
        title = _text(entry, "title", "role")
        company = _text(entry, "company", "employer")
        label = f"{title} at {company}" if title and company else title or company
        if label:
            roles.append((label, f"at {company}" if company else f"as {title}"))
    if roles:
        return "role", roles
    projects = []
    for entry in resume.get("projects") or []:
        name = _text(entry, "name", "title") if isinstance(entry, dict) else ""
        if name:
            projects.append((name, f"in {name}"))
    return ("project", projects) if projects else ("", [])


def experience_line_question(
    skill: str, resume: dict[str, Any], *, lead: bool = True
) -> str | None:
    """Ask which role (or project, for freshers) the candidate used a skill in.

    ``lead`` opens with "X is in your skills."; without it the question
    names the skill itself (after a "Done: added X" line).
    """
    noun, options = _experience_options(resume)
    if not options:
        return None
    it = "it" if lead else skill
    opening = f"{skill} is in your skills. " if lead else ""
    if len(options) == 1:
        return f"{opening}Did you use {it} {options[0][1]}?"
    labels = [label for label, _ in options[:3]]
    listed = f"{', '.join(labels[:-1])} or {labels[-1]}"
    return f"{opening}Which {noun} did you use {it} in: {listed}?"


def describe_change(change: dict[str, Any]) -> str:
    """A few words naming a change, for Eve's confirmation messages."""
    action = change.get("action")
    content = _normalize_space(change.get("content"))
    original = _normalize_space(change.get("original_text"))
    if action == "remove_item":
        lines = str(change.get("original_text") or "").splitlines()
        return f'removed "{lines[0].strip()}"' if lines else "removed that part"
    if action == "move_item":
        return f"moved that part {change.get('direction') or ''}".strip()
    if action == "remove_text":
        return f'removed "{original}"'
    if action == "replace_text":
        return f'changed "{original}" to "{content}"'
    if action == "add_skill":
        return f"added {content} to your skills"
    return f'added "{content}"'


# Removing these leaves a recruiter with no way to know or reach the
# candidate: Eve asks once and removes them only after a yes.
RISKY_HEADER_PARTS = {
    "name": "your name",
    "email": "your email",
    "phone": "your phone number",
}
_YES = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|sure|ok|okay|confirm(?:ed)?|go ahead|do it|"
    r"please do|remove it|delete it|haan|ha)\b",
    re.IGNORECASE,
)


def hold_risky_removals(
    changes: list[dict[str, Any]],
    header: Iterable[dict[str, Any]],
    last_assistant_message: str,
    latest_message: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Keep a removal of the name, email or phone until the candidate said
    yes to Eve asking about it; return the changes to make and the question
    to ask instead, if any."""
    risky = [
        field
        for field in header
        if field.get("kind") in RISKY_HEADER_PARTS and str(field.get("text") or "")
    ]
    if not risky:
        return changes, None
    asked = _normalize_space(last_assistant_message).casefold()
    confirmed = bool(_YES.match(latest_message or ""))
    kept: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for change in changes:
        target = _normalize_space(change.get("original_text")).casefold()
        field = next(
            (
                f
                for f in risky
                if change.get("action") == "remove_text"
                and target
                and _normalize_space(f["text"]).casefold() in target
            ),
            None,
        )
        if field is not None:
            if not (confirmed and _normalize_space(field["text"]).casefold() in asked):
                held.append(field)
                continue
            # The candidate said yes to removing exactly this: do it now.
            change = {**change, "direct": True}
        kept.append(change)
    if not held:
        return kept, None
    field = held[0]
    question = (
        f"Just checking before I do that: remove {RISKY_HEADER_PARTS[field['kind']]}"
        f' ("{_normalize_space(field["text"])}") from this resume? Recruiters use it'
        " to know and reach you. Say yes and I'll remove it."
    )
    return kept, question


_FOLLOW_UPS = (
    "You can undo it anytime. What else should we change?",
    "What's next?",
    "Anything else you'd like to adjust?",
    "Want to work on another part?",
)


def direct_edit_message(done: str, follow_up: str | None, turn: int = 0) -> str:
    """What Eve says after making an edit the candidate asked for: what she
    did, in her own voice, then the next question if there is one. The
    closing words change from turn to turn, as a person's would."""
    message = f"Done, I {done}."
    if follow_up:
        return f"{message} {follow_up.strip()}"
    return f"{message} {_FOLLOW_UPS[turn % len(_FOLLOW_UPS)]}"


_CLAIMS_DONE = re.compile(
    r"^\W*(?:done|added|removed|changed|updated|renamed|replaced|deleted)\b"
    r"|\b(?:i've|i have|i)\s+(?:just\s+)?(?:added|removed|changed|updated|"
    r"renamed|replaced|rewrote|deleted)\b"
    r"|\bi(?:'ll| will)\s+(?:now\s+)?(?:add|remove|change|update|rename|put)\b",
    re.IGNORECASE,
)


_ASKS_WHAT_THEY_DID = re.compile(
    r"\b(?:what|which|how)\b[^?]{0,80}\b(?:did|do|have)\s+you\b[^?]*\?",
    re.IGNORECASE,
)


def drop_lines_still_asked(
    changes: list[dict[str, Any]], message: str
) -> list[dict[str, Any]]:
    """While Eve is still asking what the candidate did, she has no line to
    offer yet: a suggested experience line in the same reply would be built
    from the job's words, not the candidate's."""
    if not _ASKS_WHAT_THEY_DID.search(message or ""):
        return changes
    return [
        change
        for change in changes
        if change.get("direct")
        or change.get("action") not in {"add_detail", "add_entry"}
    ]


_REMOVE_VERB = re.compile(
    r"\b(?:remove|delete|drop|take\s+out|get\s+rid\s+of|erase)\b", re.IGNORECASE
)
_CHANGE_VERB = re.compile(
    r"\b(?:change|rename|replace|update|correct|fix|make|set|switch)\b", re.IGNORECASE
)


def promote_spelled_out(
    changes: list[dict[str, Any]], latest_message: str | None
) -> list[dict[str, Any]]:
    """An edit the candidate spelled out in this message is done at once,
    even when Eve marked it a suggestion: "remove AWS from my skills" needs
    no second approval. Only removals of words they quoted and rewrites to
    words they typed qualify; everything else still waits for a yes."""
    said = _normalize_space(latest_message).casefold()
    if not said:
        return changes
    promoted = []
    for change in changes:
        action = change.get("action")
        original = _normalize_space(change.get("original_text")).casefold()
        content = _normalize_space(change.get("content")).casefold()
        spelled = (
            action == "remove_text"
            and original
            and original in said
            and _REMOVE_VERB.search(said)
        ) or (
            action == "replace_text"
            and content
            and content in said
            and _CHANGE_VERB.search(said)
        )
        promoted.append({**change, "direct": True} if spelled else change)
    return promoted


def suggestion_message(changes: list[dict[str, Any]], message: str) -> str:
    """Eve's words for changes that still need the candidate's approval:
    never "done" for something that is not applied yet."""
    if not changes or not _CLAIMS_DONE.search(message or ""):
        return message
    if len(changes) > 1:
        return (
            f"Here are {len(changes)} changes I'd make for this job. Approve the"
            " ones you like below, or tell me what to change."
        )
    change = changes[0]
    content = _normalize_space(change.get("content")).lstrip("•-* ")
    original = _normalize_space(change.get("original_text"))
    action = change.get("action")
    if action == "remove_text":
        return f'Shall I remove "{original}"? Approve it below if you want it gone.'
    if action == "replace_text":
        return (
            f'I\'d change "{original}" to "{content}". Approve it below if it'
            " looks right."
        )
    where = _normalize_space(change.get("target_entry_identifier"))
    place = f" for your {where} role" if where else ""
    return (
        f'How about this line{place}: "{content}"? Approve it below if it looks'
        " right, or tell me how you'd put it."
    )


def undo_message(undone: list[dict[str, Any]]) -> str:
    """What came back after an undo, in a few words."""
    if len(undone) != 1:
        return f"Undone: I took back {len(undone)} changes. What would you like next?"
    change = undone[0]
    action = change.get("action")
    content = _normalize_space(change.get("content"))
    original = _normalize_space(change.get("original_text"))
    if action == "replace_text":
        return f'Undone: "{original}" is back as it was.'
    if action in {"remove_text", "remove_item"}:
        first = original.splitlines()[0] if original else "that part"
        return f'Undone: "{first}" is back on your resume.'
    if action == "add_skill":
        return f"Undone: {content} is off your skills again."
    if action == "move_item":
        return "Undone: that part is back in its place."
    return "Undone: that line is gone again."


def resolve_undo(undo: Any, changes: Iterable[Any]) -> list[str]:
    """The ids of the changes the candidate asked Eve to take back.

    ``changes`` are this job's changes, oldest first. "last" is the newest
    one, "all" is every one, "matching" those naming the given words.
    """
    if not isinstance(undo, dict):
        return []
    scope = undo.get("scope")
    items, seen = [], set()
    for change in changes or []:
        if isinstance(change, dict) and change.get("change_id"):
            if str(change["change_id"]) not in seen:
                seen.add(str(change["change_id"]))
                items.append(change)
    if not items or scope not in {"last", "all", "matching"}:
        return []
    if scope == "all":
        return [str(change["change_id"]) for change in items]
    if scope == "last":
        return [str(items[-1]["change_id"])]
    wanted = _tokens(undo.get("text"))
    if not wanted:
        return []
    matched = []
    for change in items:
        words = _tokens(
            f"{change.get('content') or ''} {change.get('original_text') or ''}"
        )
        overlap = len(wanted & words) / len(wanted)
        if wanted <= words or (len(wanted) > 1 and overlap >= 0.6):
            matched.append(str(change["change_id"]))
    return matched


def _literal(value: str) -> Callable[[re.Match[str]], str]:
    return lambda _match: value


def document_text_with_changes(document_text: str, changes: Iterable[Any]) -> str:
    """The uploaded resume's text as it reads with this job's changes.

    Eve quotes, and edits are checked against, the current wording: a second
    edit of a renamed company must find the new name, not the old one.
    """
    text_value = str(document_text or "")
    if not text_value:
        return text_value
    added: list[str] = []
    seen: set[str] = set()
    for change in changes or []:
        if not isinstance(change, dict):
            continue
        change_id = str(change.get("change_id") or "")
        if change_id and change_id in seen:
            continue
        seen.add(change_id)
        action = change.get("action")
        if action == "move_item":
            continue
        if action == "remove_item":
            for line in str(change.get("original_text") or "").splitlines():
                pattern = _text_pattern(line)
                if pattern is not None:
                    text_value = _remove_from_string(text_value, pattern, False)
            continue
        if action in TEXT_EDIT_ACTIONS:
            pattern = _text_pattern(change.get("original_text") or "")
            if pattern is None:
                continue
            every = change.get("all_occurrences") is True
            if action == "remove_text":
                text_value = _remove_from_string(text_value, pattern, every)
            else:
                # A function, so backslashes in the new wording stay literal.
                replacement = _literal(_normalize_space(change.get("content")))
                if pattern.search(text_value):
                    text_value = pattern.sub(
                        replacement, text_value, count=0 if every else 1
                    )
                else:
                    added = [pattern.sub(replacement, line, count=1) for line in added]
        else:
            content = _normalize_space(change.get("content"))
            if content:
                added.append(content)
    return "\n".join([text_value, *added]) if added else text_value
