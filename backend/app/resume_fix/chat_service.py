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
from app.resume_fix.corrections import (
    EVERY_PLACE,
    SECTION_WORDS,
    listed,
    match_style,
    parse_correction,
    place_name,
    talks_about_case,
    words_of,
)
from skill_normalization import canonical_skill_key

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 40
# Eve's own suggestions per reply; edits the candidate asks for are made in
# full ("change PontisOne everywhere", "remove these 8 skills").
MAX_CHANGES_PER_REPLY = 5
MAX_DIRECT_CHANGES_PER_REPLY = 40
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
    # A whole role, project, entry or section, found in the resume's outline.
    "move_item",
    "remove_item",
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
    "this job as a percent (match_score_percent, e.g. 66%) if it is "
    "available, list the top two or three gaps as short bullets (a few words "
    "each, no explanations), note in one short line anything editing cannot "
    "fix, and end with one short question about ONE skill, the first gap, "
    "naming the candidate's roles (\"Where have you used Go: AI Engineer at "
    "Acme or Intern at Globex? Or not yet?\"). Do not propose document changes "
    "yet."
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
    payload = _parse_payload(row.get("payload"))
    message = {
        "id": str(row.get("id")),
        "role": row.get("role"),
        "content": row.get("content"),
        "document_changes": payload.get("document_changes") or [],
        "created_at": created_at.isoformat()
        if hasattr(created_at, "isoformat")
        else created_at,
    }
    if isinstance(payload.get("facts"), str) and payload["facts"].strip():
        message["facts"] = payload["facts"]
    return message


def asked_text(message: dict[str, Any] | None) -> str:
    """What Eve's message asked, in the app's fixed words when she reworded it.

    The checks that read the candidate's answer ("which role did you use X
    in?") look for those fixed words, so they read this, not her wording.
    """
    if not isinstance(message, dict):
        return ""
    return str(message.get("facts") or message.get("content") or "")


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
                        {
                            "document_changes": message.get("document_changes") or [],
                            **(
                                {"facts": message["facts"]}
                                if message.get("facts")
                                else {}
                            ),
                        },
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
        + json.dumps(
            {k: v for k, v in context.items() if not str(k).startswith("_")},
            ensure_ascii=False,
            default=str,
        )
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
        max_tokens=3000,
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


_PLACE_TAIL = re.compile(
    r"^(?P<head>.*\S)\s+(?:at|for|in|with|as|while\s+at)\s+(?P<place>[^,.;]+)$",
    re.IGNORECASE,
)


def _names_role_place(text_value: str, entry: Any, skill: str = "") -> bool:
    """The text names the company (any of its own words) or the whole role
    title or project name it sits under."""
    if not isinstance(entry, dict):
        return False
    company = " ".join(
        str(entry.get(field) or "") for field in ("company", "employer")
    )
    company_words = {
        word
        for word in words_of(company) - _COMMON_WORDS - words_of(skill)
        if len(word) >= 3
    }
    if words_of(text_value) & company_words:
        return True
    flat = " ".join(re.findall(r"[a-z0-9+#]+", text_value.casefold()))
    for field in ("title", "role", "name"):
        phrase = " ".join(
            re.findall(r"[a-z0-9+#]+", str(entry.get(field) or "").casefold())
        )
        if phrase and phrase != skill.casefold() and re.search(
            rf"(?<![a-z0-9+#]){re.escape(phrase)}(?![a-z0-9+#])", flat
        ):
            return True
    return False


def strip_place_names(line: str, entry: Any, skill: str = "") -> str | None:
    """The line without the role or company it is under ("Used Java at
    Infoz." -> None, "Built REST APIs in Java at Infoz." -> "Built REST APIs
    in Java."). None when the place cannot be cut out cleanly."""
    text_value = _normalize_space(line).rstrip(".")
    if not text_value:
        return None
    if not _names_role_place(text_value, entry, skill):
        return f"{text_value}."
    # "... as AI Engineer at Acme": cut the place off the end, from the right.
    while (tail := _PLACE_TAIL.match(text_value)) and _names_role_place(
        tail["place"], entry, skill
    ):
        text_value = tail["head"].rstrip(" ,")
    if _names_role_place(text_value, entry, skill) or len(text_value.split()) < 4:
        return None
    return f"{text_value}."


def skill_line_fallback(skill: str, *, basic: bool = False) -> str:
    """A plain, technical line when Eve's writing call gives nothing usable:
    the skill only, never the role or company it sits under. A basic line
    (a skill the candidate has not used yet) claims no expertise."""
    if basic:
        return f"Worked with {skill} on basic tasks while learning it hands-on."
    return f"Applied {skill} hands-on to build, test and maintain production features."


_EXPERIENCED_LINE = (
    "Write ONE technical resume bullet, 8-16 words, past tense,"
    " starting with a strong verb, saying what was built or done"
    " with the skill (e.g. 'Built containerized microservices with"
    " Docker for consistent deployments.'). Fit the tone of the"
    " role's existing lines."
)
_BASIC_LINE = (
    "Write ONE simple, beginner-level resume bullet, 8-14 words, past tense,"
    " showing basic hands-on use of the skill in this role (e.g. 'Worked with"
    " Go to build small internal scripts and utilities.'). The candidate is"
    " new to the skill: never claim expertise, leading, designing systems,"
    " scale, optimisation or production ownership."
)


async def write_skill_line(
    client: Any,
    model: str,
    skill: str,
    entry: dict[str, Any],
    telemetry: dict[str, Any] | None = None,
    *,
    basic: bool = False,
    said: str = "",
) -> str | None:
    """One short, technical resume line on how the skill was used in this
    role, in the voice of the role's own lines. It never names the role or
    the company: it is written under that role already. A small call.

    ``basic``: the candidate has not used the skill yet, so the line is a
    beginner's. ``said``: their own words, when they told Eve what they did.
    """
    lines = _normalize_space(_entry_text(entry))[:600]
    told = _normalize_space(said)[:300]
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": (
                    (_BASIC_LINE if basic else _EXPERIENCED_LINE)
                    + " If the candidate said what they did with it, build the"
                    " line around that. Never name the company, employer, job"
                    " title or project. No numbers, no metrics, no client names,"
                    " no quotes. Reply with the bullet only."
                ),
            },
            {
                "role": "user",
                "content": f"Role lines: {lines}\nSkill: {skill}"
                + (f"\nCandidate said: {told}" if told else ""),
            },
        ],
        temperature=0.3,
        max_tokens=300,
        _telemetry=telemetry or {},
    )
    text = str(response.choices[0].message.content or "")
    text = re.sub(r"(?s)<think>.*?</think>", "", text).strip()
    line = next((ln for ln in text.splitlines() if ln.strip()), "")
    line = line.strip().lstrip("•-*· ").strip().strip('"\'')
    words = line.split()
    if not 4 <= len(words) <= MAX_ADDED_LINE_WORDS:
        return None
    if not _mentions_skill(line, skill) or re.search(r"\d", line):
        return None
    return strip_place_names(line, entry, skill)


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
    """Text that may justify a new fact: this resume plus the candidate's words.

    Only this Fix My Resume session counts; the main profile does not.
    """
    resume_sources = context.get("resume") or {}
    trusted = {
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


class NeedsAnswer(ValueError):
    """A change Eve cannot make without asking the candidate first."""

    def __init__(self, question: str) -> None:
        super().__init__("needs the candidate's answer")
        self.question = question


_EDIT_REQUEST = re.compile(
    r"\b(?:change|rename|replace|update|correct|fix|make|set|switch|edit|"
    r"remove|delete|drop|erase|move|put|add|swap|turn)\b"
    r"|\b(?:not|isn'?t|wrong|typo|misspel\w*|spelt|spelled|spelling)\b"
    r"|\bshould\s+be\b|\bsupposed\s+to\s+be\b|\bactually\b|\binstead\s+of\b",
    re.IGNORECASE,
)


def asks_for_edit(message: str | None) -> bool:
    """The candidate's message asks for (or corrects) an edit."""
    return bool(_EDIT_REQUEST.search(message or ""))


def _cut_part(original: str, content: str) -> str:
    """What a "rewrite" drops when it keeps only the start or end of the text.

    "transactions. • Cut API latency by 40%." -> "transactions." removes
    "Cut API latency by 40%."; returns "" for any other rewrite.
    """
    if not content or len(content) >= len(original):
        return ""
    if original.startswith(content) and not original[len(content)].isalnum():
        rest = original[len(content) :]
    elif original.endswith(content) and not original[-len(content) - 1].isalnum():
        rest = original[: -len(content)]
    else:
        return ""
    return rest.strip(" •·-–|,;:")


def _places(resume: dict[str, Any], text_value: str) -> list[str]:
    """Where ``text_value`` sits on the resume, in words a person uses."""
    found: list[str] = []
    for section in ("header", "summary", "skills"):
        values = [value for value, _ in _field_texts(resume, section)]
        if any(_find_once(value, text_value) for value in values):
            found.append(place_name(section, None))
    for section in (*ENTRY_SECTIONS, "certifications"):
        for entry in resume.get(section) or []:
            if _find_once(_entry_text(entry), text_value):
                found.append(place_name(section, entry))
    return list(dict.fromkeys(found))


def _which_place_question(
    action: str, original: str, count: int, resume: dict[str, Any]
) -> str:
    places = _places(resume, original)
    verb = "remove" if action == "remove_text" else "change"
    where = (
        f"in {listed(places)}" if len(places) > 1 else f"{count} times on your resume"
    )
    return (
        f'"{original}" is {where}. Should I {verb} it everywhere, or just in one'
        " place? Tell me which."
    )


def _names_place(
    message: str,
    section: str,
    resume: dict[str, Any],
    location: tuple[str, int | None] | None,
    original: str,
    content: str,
) -> bool:
    """The candidate's message says where the edit goes ("in my skills",
    "at Acme Pay"), beyond the words being changed."""
    said = words_of(message)
    named = set(SECTION_WORDS.get(section, set()))
    if location and location[1] is not None:
        entries = list(resume.get(location[0]) or [])
        if 0 <= location[1] < len(entries):
            named |= words_of(entry_label(entries[location[1]]))
    named -= words_of(original) | words_of(content)
    return bool(named & said)


def _validate_text_edit(
    raw: dict[str, Any],
    section: str,
    action: str,
    content: str,
    current_resume: dict[str, Any],
    trusted_text: str,
    document_text: str,
    latest_message: str,
    said_before: str = "",
) -> dict[str, Any]:
    """Check a rewrite or removal of existing wording and pin down its text.

    When the candidate asked for the edit and something is unclear (the
    words are not on the resume, they are in several places, or only the
    capitals would change), Eve asks them instead of guessing: the question
    is raised as ``NeedsAnswer``.
    """
    identifier = _normalize_space(raw.get("target_entry_identifier")) or None
    original = _normalize_space(raw.get("original_text"))
    direct = raw.get("direct") is True and bool(latest_message.strip())
    # The candidate asked for this edit, now or in answer to Eve's question.
    asked = direct or asks_for_edit(latest_message)
    # "Everywhere" is the candidate's call: for their own edits only their
    # words ("everywhere", "all of them", "both") change every place.
    every = bool(EVERY_PLACE.search(latest_message)) or (
        raw.get("all_occurrences") is True and not asked
    )
    said = f"{latest_message}\n{said_before}"
    if not original:
        raise ValueError(f"{action} needs original_text")
    haystack = _searchable_text(current_resume, document_text)
    count = _occurrences(current_resume, document_text, original)
    if count:
        # The resume's own spelling of the words ("viralbug" is VIRALBUG).
        own = _find_once(haystack, original)
        if own is not None:
            original = _normalize_space(own.group(0))
    if action == "replace_text" and original == content:
        if asked:
            raise NeedsAnswer(
                f'It already says "{original}" on your resume, so nothing'
                " needed changing. Anything else?"
            )
        raise ValueError("replacement does not change the text")
    if count == 0:
        # The candidate's words were slightly off: use the resume's own.
        guessed = fuzzy_locate(original, haystack)
        if guessed is None:
            if asked:
                raise NeedsAnswer(
                    f'I couldn\'t find "{original}" on your resume, so nothing'
                    " changed. Which line do you mean? You can copy a few words"
                    " of it."
                )
            raise ValueError("original_text was not found in the resume")
        if action == "replace_text":
            content = _respell(original, guessed, content)
        original = guessed
        count = _occurrences(current_resume, document_text, original)
    if action == "replace_text":
        # "transactions. Cut API latency..." -> "transactions.": a removal.
        rest = _cut_part(original, content)
        if rest and _occurrences(current_resume, document_text, rest) >= 1:
            action, original, content = "remove_text", rest, ""
            count = _occurrences(current_resume, document_text, original)
    # The words as the candidate knows them ("Acme Pay" -> "Acme Payments"),
    # for Eve's reply; the edit itself touches only the changed words.
    shown = (original, content)
    if action == "replace_text":
        trimmed_old, trimmed_new = trim_to_changed_words(original, content)
        trimmed_count = _occurrences(current_resume, document_text, trimmed_old)
        if trimmed_count == count or (every and trimmed_count >= 1):
            original, content, count = trimmed_old, trimmed_new, trimmed_count
    if action == "replace_text":
        # "Python." -> "Python 3.": the full stop is not part of the change.
        while (
            len(original) > 1
            and len(content) > 1
            and original[-1] == content[-1]
            and original[-1] in ".,;:"
            and _occurrences(current_resume, document_text, original[:-1]) == count
        ):
            original, content = original[:-1], content[:-1]
    styled = False
    if action == "replace_text":
        # A person keeps the resume's capitals: VIRALBUG -> VIRAL BUG.
        restyled = match_style(original, content, latest_message)
        styled, content = restyled != content, restyled
        if content == original:
            if asked:
                raise NeedsAnswer(
                    f'It already says "{original}" on your resume, so nothing'
                    " needed changing. Anything else?"
                )
            raise ValueError("replacement does not change the text")
        if (
            content != original
            and content.casefold() == original.casefold()
            and content not in said
            and not talks_about_case(latest_message)
        ):
            # Only the capitals would change, and nobody asked for that.
            if asked:
                raise NeedsAnswer(
                    f'How should "{original}" be written? Type it exactly the way'
                    " you want it on your resume, with the spaces and capitals."
                )
            raise ValueError("rewrite only changes capitals")
    location = _locate_replace_target(current_resume, section, identifier, original)
    if count == 0:
        raise ValueError("original_text was not found in the resume")
    # A part picked on the resume ("remove this") already says where.
    pointed = raw.get("_pointed") is True and location is not None
    unclear = count > 1 and not every and not pointed and (
        location is None
        or (asked and not _names_place(latest_message, section, current_resume,
                                       location, original, content))
    )
    if unclear:
        if asked:
            raise NeedsAnswer(
                _which_place_question(action, original, count, current_resume)
            )
        raise ValueError("original_text is not unique in the resume")
    unsure = False
    if action == "replace_text" and direct and not _new_words_supported(
        original, content, said
    ):
        # Eve's wording goes beyond what the candidate typed. Words from
        # their own record may be offered for approval; anything else is
        # never offered: Eve asks for the exact words instead.
        new_tokens = _tokens(content) - _tokens(original)
        if any(token not in trusted_text for token in new_tokens):
            raise NeedsAnswer(
                f'What should "{original}" say instead? Type the exact words and'
                " I'll put them in."
            )
        direct, unsure = False, True
    if action == "replace_text" and not direct:
        # A rewrite may rephrase, but must not introduce new numbers
        # (dates, metrics, team sizes) the candidate's record lacks.
        allowed_numbers = _numbers(original) | _numbers(trusted_text)
        if _numbers(content) - allowed_numbers:
            raise ValueError("rewrite introduces unsupported numbers")
    evidence = _normalize_space(raw.get("candidate_evidence"))
    if direct or not evidence:
        evidence = _normalize_space(latest_message)[:300] or original
    extra: dict[str, Any] = {}
    if styled:
        extra["_styled"] = True
    if action == "replace_text" and shown[0] != original and len(shown[0]) <= 60:
        extra["_shown"] = (shown[0], match_style(shown[0], shown[1], latest_message))
    if unsure:
        extra["_unsure"] = True
    return {
        **extra,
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


_COMMON_WORDS = {
    "the", "and", "for", "with", "your", "my", "of", "at", "in", "to", "a", "an",
    "present", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
    "oct", "nov", "dec",
}
_LINE_FILLER = {
    "used", "use", "using", "with", "for", "the", "and", "into", "from", "via",
    "across", "built", "worked", "work", "helped", "make", "made",
}


def _stems(words: Iterable[str]) -> set[str]:
    return {word[:5] for word in words if len(word) >= 3}


def _line_supported(content: str, said: str, entry_text: str) -> bool:
    """An experience line Eve wrote says only what the candidate told her
    (or what that role's lines already say), in her own wording."""
    wanted = words_of(content.lstrip("•-* ")) - _COMMON_WORDS - _LINE_FILLER
    wanted = {word for word in wanted if len(word) >= 3}
    if not wanted:
        return True
    known = _stems(words_of(said) | words_of(entry_text))
    unknown = [word for word in wanted if word[:5] not in known]
    return len(unknown) <= max(1, len(wanted) // 4)


def _what_did_you_do(
    content: str,
    resume: dict[str, Any],
    section: str,
    entry: Any,
    said: str = "",
) -> str:
    asked = words_of(said) - _COMMON_WORDS - _LINE_FILLER - words_of(
        entry_label(entry)
    )
    skill = next(
        (
            str(name)
            for name in resume.get("skills") or []
            if str(name).strip() and _mentions_skill(content, str(name))
        ),
        # Not in the skills yet: the word of the line they named ("a line
        # about Kubernetes"), as the line writes it.
        next(
            (
                word.strip(".,;:()")
                for word in content.split()
                if len(word.strip(".,;:()")) >= 3
                and word.strip(".,;:()").casefold() in asked
            ),
            "it",
        ),
    )
    return (
        f"What did you do with {skill} in {place_name(section, entry)}? Tell me in"
        " a few words and I'll write the line from that."
    )


_ROLE_QUESTION = re.compile(
    r"\bwhich\s+(?P<noun>role|project|job)s?\s+did\s+you\s+use\s+(?P<skill>.+?)"
    r"\s+(?:in|at|for)\b",
    re.IGNORECASE,
)
_DID_YOU_USE = re.compile(
    r"\bdid\s+you\s+use\s+(?P<skill>.+?)\s+(?:at|in|for|as)\b", re.IGNORECASE
)
_NO_WORD = re.compile(r"^\W*(?:no|nope|nah|not\s+really|never)\b", re.IGNORECASE)
_ANSWER_FILLER = {
    "at", "in", "the", "my", "i", "it", "was", "used", "use", "there", "with",
    "role", "job", "company", "yes", "yeah", "one", "that", "this", "on", "as",
    "a", "an", "and", "of", "for", "did", "do", "work", "worked", "when", "while",
}


def role_answer(
    message: str | None,
    last_assistant: str | None,
    resume: dict[str, Any],
    skill_hint: str | None = None,
    *,
    within: bool = False,
) -> dict[str, Any] | None:
    """The role the candidate named in answer to "Which role did you use X
    in: …?", matched even when cut short or misspelt ("at free..." is the
    Freelance role). None when no single role clearly fits."""
    from difflib import SequenceMatcher

    asked = _ROLE_QUESTION.search(last_assistant or "")
    if not asked:
        return None
    section = "projects" if asked["noun"].casefold() == "project" else "work_experience"
    skill = asked["skill"].strip(" \"'")
    if skill.casefold() in {"it", "this", "that", "them"}:
        skill = skill_hint or skill
    entries = [e for e in resume.get(section) or [] if isinstance(e, dict)]
    said = words_of(message) - _ANSWER_FILLER - words_of(skill)
    said = {word for word in said if len(word) >= 3}
    if not entries or not said or (len(said) > 6 and not within):
        return None

    def fits(token: str, word: str) -> bool:
        return (
            word.startswith(token)
            or (len(word) >= 3 and token.startswith(word))
            or SequenceMatcher(None, token, word).ratio() >= 0.8
        )

    scores = []
    for index, entry in enumerate(entries):
        label = words_of(entry_label(entry)) - _ANSWER_FILLER
        scores.append((sum(1 for t in said if any(fits(t, w) for w in label)), index))
    scores.sort(reverse=True)
    if not scores[0][0] or (len(scores) > 1 and scores[1][0] == scores[0][0]):
        return None
    if not within and len(said) - scores[0][0] > 1:
        # They named the role and said what they did there: Eve writes the line.
        return None
    entry = entries[scores[0][1]]
    title = _normalize_space(
        entry.get("title") or entry.get("role") or entry.get("name")
    )
    company = _normalize_space(entry.get("company") or entry.get("employer"))
    label = f"{title} at {company}" if title and company else title or company
    return {
        "section": section,
        "entry": scores[0][1],
        "label": label,
        "skill": skill,
        "message": (
            f"Got it: {label}. What did you do with {skill} there? Tell me in a few"
            " words and I'll write the line."
        ),
    }


_LINE_REQUEST = re.compile(
    r"\b(?:add|write|put|create|make)\b.*\b(?:line|bullet|point)\b", re.IGNORECASE
)


_LINE_SKILL = re.compile(
    r"\b(?:line|bullet|point)\s+(?:regarding|about|on|for|with|using|of|mentioning)"
    r"\s+(?P<skill>[\w.+#/-]{1,30}(?:\s[\w.+#/-]{1,20})?)\s+(?:in|at|to|for|under)\s",
    re.IGNORECASE,
)


def line_request(message: str | None, resume: dict[str, Any]) -> dict[str, Any] | None:
    """ "Add a line about Kubernetes in freelance": a listed skill and the
    role it goes in, both named; None unless both are clear."""
    if not _LINE_REQUEST.search(message or ""):
        return None
    skill = next(
        (
            str(name)
            for name in resume.get("skills") or []
            if str(name).strip() and _mentions_skill(message or "", str(name))
        ),
        None,
    )
    if not skill:
        # Not listed yet: "a line about Kubernetes in freelance".
        named = _LINE_SKILL.search(message or "")
        word = named["skill"].strip() if named else ""
        if not word or words_of(word) & (_COMMON_WORDS | _ANSWER_FILLER):
            return None
        skill = word if word[:1].isupper() or not word.isalpha() else word.title()
    noun = "role" if resume.get("work_experience") else "project"
    return role_answer(
        message, f"Which {noun} did you use {skill} in", resume, within=True
    )


_ADD_VERB = re.compile(r"\b(?:add|put|include|insert|write|mention)\b", re.I)


def _spells_out_line(message: str, content: str) -> bool:
    """The candidate asked to add this line and typed its words themselves."""
    if not _ADD_VERB.search(message or ""):
        return False
    wanted = words_of(content.lstrip("•-* ")) - {"the", "and", "for", "with"}
    return len(wanted) >= 3 and wanted <= words_of(message)


_UP_WORDS = re.compile(r"\b(?:up|above|before|top|first|higher|earlier)\b", re.I)
_DOWN_WORDS = re.compile(r"\b(?:down|below|after|bottom|last|lower|later)\b", re.I)
_TO_END = re.compile(r"\b(?:top|first|bottom|last|end|start)\b", re.I)


def _best_node(nodes: list[dict[str, Any]], identifier: str) -> dict[str, Any] | None:
    """The one part whose label shares most words with ``identifier``."""
    wanted = words_of(identifier)
    if not wanted:
        return None
    scored = []
    for node in nodes:
        label = words_of(node.get("label"))
        if label:
            scored.append((len(label & wanted) / len(wanted), node))
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored or scored[0][0] < 0.5:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


_MOVE_RELATION = re.compile(
    r"\bmove\s+(?P<subject>.+?)\s+(?P<side>above|below|before|after|under|over)"
    r"\s+(?P<target>.+)$",
    re.IGNORECASE,
)


def _part_words(node: dict[str, Any]) -> set[str]:
    """Words that name a part: its first line, and for a section the usual
    names of that section ("experience", "projects")."""
    lines = str(node.get("label") or node.get("text") or "").splitlines()
    named = words_of(lines[0] if lines else "")
    if node.get("kind") == "section":
        named |= SECTION_WORDS.get(str(node.get("section") or ""), set())
    return named - _COMMON_WORDS


def _match_part(nodes: list[dict[str, Any]], phrase: str) -> dict[str, Any] | None:
    """The one part ``phrase`` names best, if one clearly does."""
    wanted = words_of(phrase) - _COMMON_WORDS
    scored = sorted(
        ((len(_part_words(n) & wanted), n) for n in nodes),
        key=lambda item: item[0],
        reverse=True,
    )
    if not scored or not scored[0][0]:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


def _first_line(node: dict[str, Any]) -> str:
    lines = str(node.get("label") or node.get("text") or "").splitlines()
    return _normalize_space(lines[0] if lines else "")[:80]


def _validate_item(
    raw: dict[str, Any],
    section: str,
    action: str,
    outline: list[dict[str, Any]] | None,
    latest_message: str,
    last_assistant: str,
) -> dict[str, Any]:
    """Move or remove a whole role, project, entry or section, as the
    section view does: the part is found in the resume's own outline."""
    if not outline:
        raise NeedsAnswer(
            "I can't move or remove whole parts of this resume from the chat. Use"
            " the part-by-part view, or tell me the exact words to change."
        )
    section_node = next((n for n in outline if n.get("section") == section), None)
    if section_node is None:
        raise NeedsAnswer(
            "I couldn't find that section on your resume. Which one do you mean?"
        )
    identifier = _normalize_space(raw.get("target_entry_identifier"))
    siblings = [
        child
        for child in section_node.get("children") or []
        if child.get("kind") not in {"added", "skill"}
    ]
    if identifier and not words_of(identifier) <= words_of(section_node.get("label")):
        node = _best_node(siblings, identifier)
        if node is None:
            names = [f'"{_first_line(child)}"' for child in siblings[:4]]
            raise NeedsAnswer(
                f"Which one do you mean: {listed(names) if names else 'which part'}?"
            )
        group = siblings
    else:
        node, group = section_node, outline
    label = _first_line(node)
    change: dict[str, Any] = {
        "change_id": str(uuid.uuid4()),
        "section": section,
        "action": action,
        "target_entry": None,
        "target_entry_identifier": identifier or None,
        "item_key": str(node.get("key") or ""),
        "item_kind": str(node.get("kind") or ""),
        "original_text": str(node.get("text") or label),
        "content": "",
        "candidate_evidence": _normalize_space(latest_message)[:300] or label,
        "direct": True,
        "all_occurrences": False,
        "requires_approval": True,
    }
    if not change["item_key"]:
        raise ValueError("that part has no key")
    if action == "remove_item":
        # A whole role or section goes only after a yes to Eve asking
        # about it ("Remove your Freelance role…?" names the Freelance one).
        asked_words = words_of(last_assistant)
        asked = bool(_REMOVE_VERB.search(last_assistant or "")) and bool(
            (words_of(label) - _COMMON_WORDS) & asked_words
        )
        change["direct"] = bool(asked and _YES.match(latest_message or ""))
        return change
    said = _normalize_space(latest_message)
    hint = str(raw.get("content") or "").strip().casefold()
    target = None
    # "Move the projects section above work experience": the candidate's own
    # words say which part moves and where, whatever Eve's change says.
    relation = _MOVE_RELATION.search(said)
    if relation:
        subject = _match_part(group, relation["subject"])
        if subject is not None and subject is not node:
            node, label = subject, _first_line(subject)
            change.update(
                section=str(subject.get("section") or section),
                item_key=str(subject.get("key") or ""),
                item_kind=str(subject.get("kind") or ""),
                original_text=str(subject.get("text") or label),
            )
        target = _match_part(
            [n for n in group if n is not node], relation["target"]
        )
        upward = relation["side"].casefold() in {"above", "before", "over"}
        hint = "up" if upward else "down"
    if hint in {"up", "down"}:
        direction = hint
    elif _UP_WORDS.search(said) and not _DOWN_WORDS.search(said):
        direction = "up"
    elif _DOWN_WORDS.search(said) and not _UP_WORDS.search(said):
        direction = "down"
    else:
        raise NeedsAnswer(f'Should I move "{label}" up or down?')
    keys = [str(n.get("key")) for n in group]
    at = keys.index(change["item_key"]) if change["item_key"] in keys else -1
    if not node.get(f"can_move_{direction}"):
        edge = (direction == "up" and at == 0) or (
            direction == "down" and at == len(keys) - 1
        )
        where = "top" if direction == "up" else "bottom"
        raise NeedsAnswer(
            f'"{label}" is already at the {where}.'
            if edge
            else f'I can\'t move "{label}" {direction} without breaking your'
            " resume's layout, so I left it where it is."
        )
    steps = 1
    # "Move Freelance above Acme Pay", "to the top": as many places as that takes.
    if target is None and at >= 0:
        rest = " ".join(
            words_of(said) - _part_words(node) - words_of(identifier)
        )
        target = _match_part(
            [n for n in group if str(n.get("key")) != change["item_key"]], rest
        )
    if target is not None and at >= 0:
        there = keys.index(str(target.get("key")))
        steps = at - there if direction == "up" else there - at
        if steps <= 0:
            side = "above" if direction == "up" else "below"
            raise NeedsAnswer(
                f'"{label}" is already {side} "{_first_line(target)}".'
            )
    elif _TO_END.search(said) and at >= 0:
        steps = at if direction == "up" else len(keys) - 1 - at
    change["direction"] = direction
    change["_steps"] = max(1, min(steps, 10))
    return change


def _validate_change(
    raw: Any,
    current_resume: dict[str, Any],
    trusted_text: str,
    document_text: str = "",
    latest_message: str = "",
    said_before: str = "",
    outline: list[dict[str, Any]] | None = None,
    last_assistant: str = "",
    candidate_said: str = "",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("change is not an object")
    section = raw.get("section")
    action = raw.get("action")
    if action in ITEM_ACTIONS and section in SECTION_ACTIONS and section != "header":
        return _validate_item(raw, section, action, outline, latest_message,
                              last_assistant)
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
            document_text, latest_message, said_before,
        )
    evidence = _normalize_space(raw.get("candidate_evidence"))
    identifier = _normalize_space(raw.get("target_entry_identifier")) or None
    # "Add Kafka to my skills": a skill the candidate names in this message
    # is added at once, like any edit they spelled out.
    # A line Eve wrote for the role the candidate picked for a skill.
    eve_wrote = raw.get("_eve_wrote") is True and action == "add_detail"
    # "Should I still add Kafka?" "Yes": the candidate's own yes adds it.
    confirmed_unused = raw.get("_confirmed_unused") is True and action == "add_skill"
    # "Which role did you use Docker in?" "Acme": the line Eve writes for that
    # role goes in at once; picking the role was the candidate's answer.
    asked_role = _ROLE_QUESTION.search(last_assistant or "") or _DID_YOU_USE.search(
        last_assistant or ""
    )
    if (
        not eve_wrote
        and action == "add_detail"
        and asked_role
        and not _NO_WORD.match(latest_message or "")
        and _mentions_skill(content, asked_role["skill"].strip(" \"'"))
    ):
        eve_wrote = True
    direct = eve_wrote or confirmed_unused or raw.get("direct") is True and (
        (action == "add_skill" and _mentions_skill(latest_message, content))
        # "Add a line to Acme Pay: Mentored two interns": their own line.
        or (action == "add_detail" and _spells_out_line(latest_message, content))
    )
    if direct:
        evidence = _normalize_space(latest_message)[:300]
    if not evidence:
        raise ValueError("candidate_evidence is required")
    if action == "add_detail" and len(content.split()) > MAX_ADDED_LINE_WORDS:
        raise ValueError("added line is too long")
    target_entry = None
    if not (eve_wrote or confirmed_unused) and not _evidence_supported(
        evidence, trusted_text
    ):
        raise ValueError("evidence is not supported by the candidate's record")
    known_numbers = _numbers(trusted_text)
    if eve_wrote:
        known_numbers |= _numbers(json.dumps(current_resume, ensure_ascii=False))
    if _numbers(content) - known_numbers:
        raise ValueError("change introduces unsupported numbers")
    if action == "add_detail" and section in ENTRY_SECTIONS:
        target_entry = find_entry_index(
            list(current_resume.get(section) or []), identifier
        )
        if target_entry is None:
            raise ValueError("target entry is ambiguous or missing")
        entry = list(current_resume.get(section) or [])[target_entry]
        if eve_wrote or (not direct and section == "work_experience"):
            # Eve's own line sits under the role: it never names the role or
            # the company again.
            skill = next(
                (
                    str(name)
                    for name in [
                        *(current_resume.get("skills") or []),
                        *([asked_role["skill"].strip(" \"'")] if asked_role else []),
                    ]
                    if str(name).strip() and _mentions_skill(content, str(name))
                ),
                "",
            )
            content = strip_place_names(content, entry, skill) or (
                skill_line_fallback(skill) if skill else content
            )
        if _find_once(_entry_text(entry), content):
            raise ValueError("line is already in that entry")
        about_skill = any(
            _mentions_skill(content, str(name))
            for name in [
                *(current_resume.get("skills") or []),
                *([asked_role["skill"].strip(" \"'")] if asked_role else []),
            ]
            if str(name).strip()
        ) or bool(_WHAT_DID.search(last_assistant or ""))
        if not direct and not about_skill and not _line_supported(
            content,
            # The route passes what the candidate said; without it, the
            # trusted record stands in.
            f"{candidate_said}\n{latest_message}"
            if candidate_said
            else f"{latest_message}\n{trusted_text}",
            _entry_text(entry),
        ):
            # Eve wrote what was done; the candidate never said it. Ask them.
            raise NeedsAnswer(
                _what_did_you_do(
                    content, current_resume, section, entry, latest_message or ""
                )
            )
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
    if change.get("action") == "move_item":
        return None  # a part may move again, one place at a time
    if change.get("action") == "remove_item":
        key = str(change.get("item_key") or "")
        return ("item", key) if key else None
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
    said_before: str = "",
    outline: list[dict[str, Any]] | None = None,
    last_assistant: str = "",
    questions: list[str] | None = None,
    candidate_said: str = "",
) -> list[dict[str, Any]]:
    """Keep only safe, well-targeted changes and give each a server id.

    A change Eve cannot make without asking first adds its question to
    ``questions``: what a person would ask instead of guessing.

    ``document_sections`` are the sections the uploaded resume has. When it
    is known, a change that would need a section the resume does not have is
    dropped: Fix My Resume never creates a new section.

    ``existing_changes`` are changes already applied or approved for this
    job's resume; a change that adds the same skill or line again is dropped.
    """
    sections = set(document_sections or ())
    existing = {key for key in map(change_key, existing_changes or ()) if key}
    accepted: list[dict[str, Any]] = []
    suggested_count = 0
    seen: set[tuple[str, str, str]] = set()
    rejected = {item.casefold() for item in (rejected_contents or set())}
    for raw in changes or []:
        try:
            change = _validate_change(
                raw, current_resume, trusted_text, document_text, latest_message,
                said_before, outline, last_assistant, candidate_said,
            )
        except NeedsAnswer as exc:
            logger.info("resume_fix_change_held reason=needs an answer")
            if questions is not None and exc.question not in questions:
                questions.append(exc.question)
            continue
        except ValueError as exc:
            logger.info("resume_fix_change_dropped reason=%s", exc)
            continue
        if (
            sections
            and change["action"] not in (*TEXT_EDIT_ACTIONS, *ITEM_ACTIONS)
            and change["section"] not in sections
        ):
            logger.info(
                "resume_fix_change_dropped reason=section %s not in resume",
                change["section"],
            )
            continue
        key = change_key(change)
        if key is not None and key in existing:
            logger.info("resume_fix_change_dropped reason=already added")
            continue
        content = change["content"]
        if (key is not None and key in seen) or (
            content and content.casefold() in rejected
        ):
            continue
        if key is not None:
            seen.add(key)
        steps = int(change.pop("_steps", 1) or 1)
        if not change.get("direct") and suggested_count >= MAX_CHANGES_PER_REPLY:
            continue
        if len(accepted) >= MAX_DIRECT_CHANGES_PER_REPLY:
            break
        suggested_count += 0 if change.get("direct") else 1
        accepted.append(change)
        # "Move it to the top": one move per place, each its own change.
        accepted.extend(
            {**change, "change_id": str(uuid.uuid4())} for _ in range(steps - 1)
        )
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
# Only Eve's latest suggestion is open (a newer one replaces it); a reply
# that only asks a question in between leaves it open.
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
        # A newer suggestion replaces the older ones, except a skill its
        # line is about ("Add Docker", then "this Docker line for Acme").
        newer = list(open_changes)
        for change in reply.get("document_changes") or []:
            if newer and not (
                change.get("action") == "add_skill"
                and any(
                    item.get("action") != "add_skill"
                    and _mentions_skill(
                        str(item.get("content") or ""), str(change.get("content") or "")
                    )
                    for item in newer
                )
            ):
                continue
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
    skill: str, resume: dict[str, Any], *, lead: bool = True, said: str | None = None
) -> str | None:
    """Ask which role (or project, for freshers) the candidate used a skill in.

    ``lead`` opens with "X is in your skills."; without it the question
    names the skill itself (after a "Done: added X" line).
    """
    noun, options = _experience_options(resume)
    if not options:
        return None
    if said:
        # "Add a line about Kubernetes in freelance": the role is named, so
        # ask only what they did there.
        named = role_answer(
            said, f"Which {noun} did you use {skill} in", resume, within=True
        )
        if named:
            return named["message"]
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
        lines = str(change.get("original_text") or "").splitlines()
        first = _normalize_space(lines[0])[:80] if lines else ""
        part = f'"{first}"' if first else "that part"
        return f"moved {part} {change.get('direction') or ''}".strip()
    if action == "remove_text":
        return f'removed "{original}"'
    if action == "replace_text":
        shown = change.get("_shown")
        if isinstance(shown, (list, tuple)) and len(shown) == 2:
            original, content = (_normalize_space(item) for item in shown)
        where = " everywhere on your resume" if change.get("all_occurrences") else ""
        return f'changed "{original}" to "{content}"{where}'
    if action == "add_skill":
        return f"added {content} to your skills"
    where = _normalize_space(change.get("target_entry_identifier"))
    if action == "add_detail" and where and change.get("section") in ENTRY_SECTIONS:
        return f'added "{content.lstrip("•·*- ")}" under {where}'
    return f'added "{content.lstrip("•·*- ")}"'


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


_NO_EXPERIENCE = re.compile(
    r"\b(?:no|zero|without|not\s+much|little|limited)\s+(?:real\s+|hands[- ]on\s+|"
    r"work\s+|prior\s+|professional\s+|any\s+)?(?:experience|exp|knowledge)\b"
    r"|\b(?:don'?t|do\s+not|haven'?t|have\s+not|didn'?t|did\s+not|never)\s+"
    r"(?:really\s+|actually\s+|ever\s+)?(?:have\s+(?:any\s+)?(?:experience|exp)|"
    r"(?:used|use|worked|work)\b)"
    r"|\b(?:not|never)\s+(?:used|worked)\b",
    re.IGNORECASE,
)
# "add Kafka", "add Spring Boot": a second word only when it is capitalised.
_ADD_NAMED_SKILL = re.compile(
    r"\b(?i:add|include|put)\s+(?P<skill>[A-Za-z][\w.+#/-]*(?:\s[A-Z][\w.+#/-]*)?)"
)
_ASKED_UNUSED = re.compile(
    r"haven't used (?P<skill>.+?) yet\b.*?\bstill add\b", re.IGNORECASE | re.DOTALL
)


def says_no_experience(message: str | None) -> bool:
    """ "Add Kafka, I have no experience in it", "I've never used Rust"."""
    return bool(_NO_EXPERIENCE.search(message or ""))


def unused_skill_question(
    skills: list[str], resume: dict[str, Any] | None = None
) -> str:
    """Eve checks once before adding a skill the candidate has not used, and
    offers a basic line for it in one of their roles (they pick which)."""
    named = listed(skills)
    it = "it" if len(skills) == 1 else "them"
    opening = f"You haven't used {named} yet, no problem."
    noun, options = _experience_options(resume or {})
    if not options:
        return f"{opening} Should I still add {it} to your skills?"
    a_line = "a basic line" if len(skills) == 1 else "a basic line each"
    if len(options) == 1:
        return (
            f"{opening} Should I still add {it} to your skills, with {a_line}"
            f" under {options[0][0]}?"
        )
    labels = " or ".join(label for label, _ in options[:3])
    return (
        f"{opening} Should I still add {it} to your skills, with {a_line} in one"
        f' of your {noun}s? Tell me which ({labels}), or say "skills only".'
    )


def asked_unused_skills(last_assistant: str | None) -> list[str]:
    """The skills Eve just asked "should I still add it?" about."""
    asked = _ASKED_UNUSED.search(last_assistant or "")
    if not asked:
        return []
    return [
        part.strip(" .\"'")
        for part in re.split(r",\s*|\s+and\s+", asked["skill"])
        if part.strip(" .\"'")
    ]


def unused_skills_from_history(history: Iterable[dict[str, Any]]) -> set[str]:
    """Skills the candidate wants in the skills list only ("skills only", or
    no to a line for them): no role line is asked for these again."""
    keys: set[str] = set()
    asked: list[str] = []
    line_asked: list[str] = []
    kept_out = False
    for item in history or []:
        if item.get("role") == "assistant":
            said = asked_text(item)
            line_asked = _line_question_skills(said)
            asked = asked_unused_skills(said) or line_asked
            # Older sessions: "I'll keep it out of your roles" and a yes.
            kept_out = "keep it out of your roles" in said
        elif item.get("role") == "user":
            answer = str(item.get("content") or "")
            if asked and (
                _SKILLS_ONLY.search(answer)
                or (kept_out and _YES.match(answer))
                # No to "which role should the line for Kafka go under?"
                or (line_asked and _NO_WORD.match(answer))
            ):
                keys |= {canonical_skill_key(skill) for skill in asked}
            asked, line_asked, kept_out = [], [], False
    return keys


def declined_skills_from_history(history: Iterable[dict[str, Any]]) -> set[str]:
    """Skills the candidate said no to adding at all: Eve does not bring
    them up again."""
    keys: set[str] = set()
    asked: list[str] = []
    for item in history or []:
        if item.get("role") == "assistant":
            asked = asked_unused_skills(asked_text(item))
        elif item.get("role") == "user":
            if asked and _NO_WORD.match(str(item.get("content") or "")):
                keys |= {canonical_skill_key(skill) for skill in asked}
            asked = []
    return keys


def basic_skills_from_history(history: Iterable[dict[str, Any]]) -> set[str]:
    """Skills the candidate said they have not used yet: any line Eve writes
    for one of these is a basic line, never an experienced user's."""
    keys: set[str] = set()
    for item in history or []:
        if item.get("role") == "assistant":
            keys |= {
                canonical_skill_key(skill)
                for skill in asked_unused_skills(asked_text(item))
            }
    return keys


# ---------------------------------------------------------------------------
# Skill coaching: where each missing skill goes, one at a time
# ---------------------------------------------------------------------------

# "Where have you used Go", "Have you used Docker in a project", "Did you
# work with Kafka": the skills sit between the verb and the place words.
_ASKED_USE = re.compile(
    r"\b(?:have|did|do)\s+you\s+(?:ever\s+|already\s+)?(?:used?|worked\s+with|"
    r"work\s+with|tried)\s+(?P<skill>[^?:.]{1,120}?)"
    r"(?=\s+(?:in|at|for|as|anywhere|before|on|while|during|so\s+far|yet)\b|"
    r"\s*[?:.]|$)",
    re.IGNORECASE,
)
# "Which role should the basic line for Kafka go under: ...?"
_LINE_ROLE_QUESTION = re.compile(
    r"\bwhich\s+(?P<noun>role|project)\s+should\s+the\s+(?P<basic>basic\s+)?"
    r"lines?\s+for\s+(?P<skill>.+?)\s+go\s+under\b",
    re.IGNORECASE,
)
_PLURAL_REF = re.compile(
    r"\b(?:both|all|them|each|these|those|every|they|rest)\b", re.IGNORECASE
)
_SKILLS_ONLY = re.compile(
    r"\b(?:(?:skills?|skills?\s+section)\s+only|only\s+(?:in\s+|to\s+)?(?:the\s+|my\s+)?"
    r"skills?|just\s+(?:in\s+|to\s+)?(?:the\s+|my\s+)?skills?|no\s+lines?|"
    r"without\s+(?:a\s+|any\s+)?lines?|don'?t\s+(?:add|write|need)\s+(?:a\s+|any\s+)?"
    r"lines?)\b",
    re.IGNORECASE,
)
_NOT_USED = re.compile(
    r"^\W*(?:no|nope|nah|not\s+(?:yet|really|at\s+all)|never|nowhere|none|"
    r"haven'?t|have\s+not|didn'?t|did\s+not|i\s+(?:haven'?t|didn'?t|have\s+not|"
    r"did\s+not|never))\b",
    re.IGNORECASE,
)
_USED_WORDS = re.compile(
    r"\b(?:used|use|worked|work|built|did|done|yes|yeah|yep|yup|sure|haan)\b",
    re.IGNORECASE,
)
_ADD_LINE = re.compile(
    r"\b(?:add|write|put|create|make|include|insert)\b.*\b(?:lines?|bullets?|"
    r"points?)\b",
    re.IGNORECASE,
)
# "Add it", "put Docker in my Pontis role", "add it for me".
_ADD_REQUEST = re.compile(r"\b(?:add|put|include|insert|mention|show)\b", re.IGNORECASE)
# Other parts of the resume: the model handles those.
_OTHER_PART = re.compile(
    r"\b(?:summary|headline|education|certifications?|header|title|name|email|"
    r"phone)\b",
    re.IGNORECASE,
)
_REFERS = re.compile(r"\b(?:it|this|that|them|these|those|both)\b", re.IGNORECASE)
# "I have not done anything but I know it": knows it, has not used it.
_ONLY_KNOWS = re.compile(
    r"\b(?:(?:not|never|haven'?t|didn'?t)\s+(?:done|built|worked|used|made)\s+"
    r"(?:anything|it|on\s+it|with\s+it)|(?:only|just)\s+know|i\s+know\s+(?:it|"
    r"about\s+it|the\s+basics)|(?:still\s+)?learning\s+it|learnt\s+it|"
    r"learned\s+it)\b",
    re.IGNORECASE,
)
_WHAT_DID = re.compile(
    r"\bwhat\s+did\s+you\s+do\s+with\s+(?P<skill>.+?)\s+(?:in|at|there|for)\b",
    re.IGNORECASE,
)
_EDIT_WORDS = re.compile(
    r"\b(?:change|rename|remove|delete|replace|rewrite|reword|fix|correct|move|"
    r"undo|drop|edit|update)\b",
    re.IGNORECASE,
)
_EVERY_SKILL = re.compile(
    r"\b(?:each|every|all|both)\s+(?:the\s+|of\s+the\s+|of\s+these\s+)?"
    r"(?:missing\s+|new\s+|added\s+)?skills?\b|\b(?:for|of)\s+(?:them|these|those|"
    r"both|all)\b",
    re.IGNORECASE,
)


def _line_question_skills(said: str | None) -> list[str]:
    """The skills a "which role should the line for X go under" names."""
    asked = _LINE_ROLE_QUESTION.search(said or "")
    return _split_skills(asked["skill"]) if asked else []


def _split_skills(span: str) -> list[str]:
    """ "Go and JavaScript", "Docker, Kafka or Redis" as separate names."""
    parts = re.split(r",\s*|\s+(?:and|or|&)\s+|\s*/\s*", str(span or ""))
    names = []
    for part in parts:
        name = part.strip(" \"'“”")
        if not name or len(name.split()) > 3:
            return []
        if words_of(name) <= (_COMMON_WORDS | _ANSWER_FILLER | {"them", "any"}):
            continue
        names.append(name)
    return names


def skills_named(text_value: str, candidates: Iterable[str]) -> list[str]:
    """The candidate skills ``text_value`` names, in the order it names them
    ("Spring Boot" wins over "Spring" when both are candidates)."""
    lowered = str(text_value or "").casefold()
    hits = []
    for skill in candidates:
        name = _normalize_space(skill)
        if not name:
            continue
        pattern = rf"(?<![a-z0-9+#]){re.escape(name.casefold())}(?![a-z0-9+#])"
        for found in re.finditer(pattern, lowered):
            hits.append((found.start(), -len(name), found.end(), name))
    hits.sort()
    names: list[str] = []
    keys: set[str] = set()
    covered_to = -1
    for start, _, end, name in hits:
        if start < covered_to:
            continue
        key = canonical_skill_key(name)
        if key not in keys:
            keys.add(key)
            names.append(name)
        covered_to = end
    return names


def _asked_about(last_assistant: str, candidates: list[str]) -> tuple[list[str], str]:
    """The skills Eve's last question asked about, and its kind: "unused"
    (still add it?), "line" (which role for its line), "use" (where did you
    use it) or "" when it asked nothing of the sort."""
    said = last_assistant or ""
    unused = asked_unused_skills(said)
    if unused:
        return skills_named(said, candidates) or unused, "unused"
    for kind, pattern in (
        ("line", _LINE_ROLE_QUESTION),
        ("use", _ROLE_QUESTION),
        ("use", _DID_YOU_USE),
        ("use", _ASKED_USE),
        ("use", _WHAT_DID),
    ):
        asked = pattern.search(said)
        if asked:
            span = asked["skill"]
            return skills_named(span, candidates) or _split_skills(span), kind
    return [], ""


def _entry_choices(resume: dict[str, Any]) -> list[dict[str, Any]]:
    """The roles a line can go under (projects when there are no roles)."""
    for section in ("work_experience", "projects"):
        found = []
        for index, entry in enumerate(resume.get(section) or []):
            if not isinstance(entry, dict):
                continue
            title = _text(entry, "title", "role", "name")
            company = _text(entry, "company", "employer")
            label = f"{title} at {company}" if title and company else title or company
            if label:
                found.append({"section": section, "entry": index, "label": label})
        if found:
            return found
    return []


def named_entry(
    text_value: str | None, resume: dict[str, Any]
) -> dict[str, Any] | None:
    """The one role (or project) ``text_value`` names, misspelt or cut short
    ("pontis" is "AI Engineer at PontisOne"); None when none or several fit."""
    for noun, section in (("role", "work_experience"), ("project", "projects")):
        if not resume.get(section):
            continue
        found = role_answer(
            text_value, f"Which {noun} did you use it in", resume, "it", within=True
        )
        if found:
            return {"section": found["section"], "entry": found["entry"],
                    "label": found["label"]}
    return None


def _role_list(choices: list[dict[str, Any]]) -> str:
    return " or ".join(choice["label"] for choice in choices[:3])


def plan_skill_turn(
    message: str | None,
    last_assistant: str | None,
    history: list[dict[str, Any]],
    resume: dict[str, Any],
    candidates: list[str],
    pending: list[str],
) -> dict[str, Any] | None:
    """What a resume editor does next with the candidate's answer about a
    skill, decided from the conversation itself (no model needed).

    Returns ``{"kind": "lines", "skills", "target", "basic"}`` to add each
    skill (if missing) with a line Eve writes under ``target``;
    ``{"kind": "skills", "skills", "question", "skills_only"}`` to add the
    skills only, then ask ``question``; ``{"kind": "ask", "message"}`` to
    ask before changing anything; None when the model should answer.
    """
    text_value = _normalize_space(message)
    if not text_value or is_plain_question(text_value):
        return None
    choices = _entry_choices(resume)
    basic_keys = basic_skills_from_history(history)
    asked, kind = _asked_about(last_assistant or "", candidates)
    target = named_entry(text_value, resume)
    single = choices[0] if len(choices) == 1 else None
    skills_only = bool(_SKILLS_ONLY.search(text_value))
    said_no = bool(_NOT_USED.match(text_value)) or says_no_experience(text_value)
    said_yes = bool(_YES.match(text_value))

    def narrowed(skills: list[str]) -> list[str]:
        # "Only Go": the skills they named, out of the ones Eve asked about.
        named = skills_named(text_value, skills)
        return named if named and not _PLURAL_REF.search(text_value) else skills

    def basic(skills: list[str]) -> set[str]:
        return {
            canonical_skill_key(skill)
            for skill in skills
            if kind == "unused" or canonical_skill_key(skill) in basic_keys
        }

    added = _explicit_add(
        text_value, last_assistant or "", history, resume, candidates, asked, choices
    )
    if added is not None:
        skills, place, defaulted = added
        if skills_only:
            return {"kind": "skills", "skills": skills, "question": None,
                    "skills_only": True}
        if place is None:
            return None
        keys = basic(skills)
        if said_no or _ONLY_KNOWS.search(text_value):
            keys |= {canonical_skill_key(skill) for skill in skills}
        return {
            "kind": "lines",
            "skills": skills,
            "target": place,
            "basic": keys,
            "note": (
                f"I put the line under {place['label']}; tell me if another role"
                " fits better."
                if defaulted and len(choices) > 1
                else None
            ),
        }

    if asked and kind == "unused":
        skills = narrowed(asked)
        if skills_only:
            return {"kind": "skills", "skills": skills, "question": None,
                    "skills_only": True}
        if _NO_WORD.match(text_value):
            return None  # left off the resume (confirmed_unused_skills)
        if not (said_yes or target):
            return None
        place = target or single
        if place:
            return {"kind": "lines", "skills": skills, "target": place,
                    "basic": basic(skills)}
        if not choices:
            return {"kind": "skills", "skills": skills, "question": None,
                    "skills_only": True}
        lines = "line" if len(skills) == 1 else "lines"
        return {
            "kind": "skills",
            "skills": skills,
            "skills_only": False,
            "question": (
                f"Which {'project' if choices[0]['section'] == 'projects' else 'role'}"
                f" should the basic {lines} for {listed(skills)} go under:"
                f" {_role_list(choices)}?"
            ),
        }
    if asked and kind == "line":
        skills = narrowed(asked)
        if skills_only or _NO_WORD.match(text_value):
            return {"kind": "skills", "skills": skills, "question": None,
                    "skills_only": True}
        place = target or (single if said_yes else None)
        if not place:
            return None
        keys = basic(skills)
        asked_line = _LINE_ROLE_QUESTION.search(last_assistant or "")
        if asked_line and asked_line["basic"]:
            keys |= {canonical_skill_key(skill) for skill in skills}
        return {"kind": "lines", "skills": skills, "target": place, "basic": keys}
    if asked and kind == "use":
        skills = narrowed(asked)
        if skills_only:
            return {"kind": "skills", "skills": skills, "question": None,
                    "skills_only": True}
        if said_no and not target:
            return {"kind": "ask", "message": unused_skill_question(skills, resume)}
        if target and not said_no:
            return {"kind": "lines", "skills": skills, "target": target,
                    "basic": basic(skills)}
        if said_yes or (_USED_WORDS.search(text_value) and not said_no):
            # "Did you use Docker at Acme?" "Yes": the role it named.
            did_you = _DID_YOU_USE.search(last_assistant or "")
            place = (
                named_entry((last_assistant or "")[did_you.end():], resume)
                if did_you
                else None
            ) or single
            if place:
                return {"kind": "lines", "skills": skills, "target": place,
                        "basic": basic(skills)}
            if choices:
                noun = "project" if choices[0]["section"] == "projects" else "role"
                return {
                    "kind": "ask",
                    "message": (
                        f"Nice! Which {noun} did you use {listed(skills)} in:"
                        f" {_role_list(choices)}?"
                    ),
                }
        return None
    # No question about a skill just now: "add a line for each skill",
    # "I used Go and JavaScript at Pontis".
    named = skills_named(text_value, candidates)
    wants_line = bool(_ADD_LINE.search(text_value))
    if wants_line:
        skills = list(named)
        if _EVERY_SKILL.search(text_value) or not skills:
            skills += [s for s in pending if canonical_skill_key(s) not in
                       {canonical_skill_key(n) for n in skills}]
        if not skills:
            return None
        place = target
        if place is None:
            # The role they named a moment ago ("used both at Pontis").
            for item in reversed(history[-8:]):
                if item.get("role") == "user":
                    place = named_entry(str(item.get("content") or ""), resume)
                    if place:
                        break
        place = place or single
        if place:
            return {"kind": "lines", "skills": skills, "target": place,
                    "basic": basic(skills)}
        if choices:
            noun = "project" if choices[0]["section"] == "projects" else "role"
            lines = "line" if len(skills) == 1 else "lines"
            return {
                "kind": "ask",
                "message": (
                    f"Which {noun} should the {lines} for {listed(skills)} go under:"
                    f" {_role_list(choices)}?"
                ),
            }
        return None
    if named and target and _USED_WORDS.search(text_value) and not said_no:
        if _EDIT_WORDS.search(text_value):
            return None  # "rename the Python line at Acme": an edit, not a skill
        entries = resume.get(target["section"]) or []
        shown = _entry_text(entries[target["entry"]]) if entries else ""
        fresh = [skill for skill in named if not _mentions_skill(shown, skill)]
        if fresh:
            return {"kind": "lines", "skills": fresh, "target": target,
                    "basic": basic(fresh)}
    return None


_SKILL_AFTER = re.compile(
    r"\b(?:add|put|include|insert|mention|know|knew|used|use|using|learn(?:ing|t|"
    r"ed)?|with|about)\s+(?P<skill>[A-Za-z][\w+#/-]*(?:\.[\w+#]+)*"
    r"(?:\s(?-i:[A-Z])[\w.+#/-]*)?)",
    re.IGNORECASE,
)
_NOT_A_SKILL = {
    "skill", "skills", "me", "anything", "something", "nothing", "them", "line",
    "lines", "experience", "role", "job", "work", "project", "resume", "here",
    "please", "pls", "also", "too", "now", "just", "only", "much", "basics",
}


def _skill_word(text_value: str, resume: dict[str, Any]) -> list[str]:
    """The skill a message names when it is not one Eve knows of yet."""
    for found in _SKILL_AFTER.finditer(text_value):
        word = found["skill"].strip(" ,.")
        if not word or words_of(word) & (
            _COMMON_WORDS | _ANSWER_FILLER | _NOT_A_SKILL
        ) or named_entry(word, resume):
            continue
        return [word if not word.isalpha() or not word.islower() else word.title()]
    return []


def _explicit_add(
    text_value: str,
    last_assistant: str,
    history: list[dict[str, Any]],
    resume: dict[str, Any],
    candidates: list[str],
    asked: list[str],
    choices: list[dict[str, Any]],
) -> tuple[list[str], dict[str, Any] | None, bool] | None:
    """ "Add it", "add Docker to my Pontis experience and skills", "add it for
    me": the candidate asked for the skill, so it goes in with its line, used
    or not. Returns (skills, role, whether Eve picked the role herself), or
    None when this is not a request to add a skill."""
    if (
        not _ADD_REQUEST.search(text_value)
        or _EDIT_WORDS.search(text_value)
        or _OTHER_PART.search(text_value)
        or _EVERY_SKILL.search(text_value)
        # "Add to Acme Pay: Mentored two interns": their own words.
        or re.search(r"[:\"“]", text_value)
    ):
        return None
    listed_keys = {canonical_skill_key(str(s)) for s in resume.get("skills") or []}
    skills = skills_named(text_value, candidates)
    if not skills and _REFERS.search(text_value):
        # "It": the skill Eve was just asking about, a turn or two back.
        said = [last_assistant] + [
            asked_text(item)
            for item in reversed(history[-6:])
            if item.get("role") == "assistant"
        ]
        for text_said in said:
            found, _ = _asked_about(text_said, candidates)
            skills = found or [
                skill
                for skill in skills_named(text_said, candidates)
                if canonical_skill_key(skill) not in listed_keys
            ][:1]
            if skills:
                break
        skills = list(asked) or skills
    if not skills:
        # A skill the job does not list: "add Terraform", "I know kafka".
        skills = _skill_word(text_value, resume)
        if not skills:
            return None
    place = named_entry(text_value, resume) or named_entry(last_assistant, resume)
    if place is None:
        # The role they named a moment ago.
        for item in reversed(history[-6:]):
            if item.get("role") == "user":
                place = named_entry(str(item.get("content") or ""), resume)
                if place:
                    break
    if place is not None or not choices:
        return skills, place, False
    # Not named: the latest role, as an editor would; Eve says where it went.
    return skills, choices[0], True


def next_skill_question(
    resume: dict[str, Any],
    gaps: list[str],
    pending: list[str],
    left_off: set[str],
) -> str | None:
    """Eve's next step, one skill at a time: the line for a skill already
    added, else where the candidate used the next missing job skill."""
    if pending:
        return experience_line_question(pending[0], resume, lead=False)
    listed_keys = {canonical_skill_key(str(s)) for s in resume.get("skills") or []}
    for skill in gaps:
        key = canonical_skill_key(skill)
        if key in listed_keys or key in left_off:
            continue
        choices = _entry_choices(resume)
        if not choices:
            return f"Next up: {skill}. Have you used it anywhere yet?"
        noun = "project" if choices[0]["section"] == "projects" else "role"
        if len(choices) == 1:
            return f"Next up: {skill}. Have you used it in {choices[0]['label']}?"
        return (
            f"Next up: {skill}. Have you used {skill} in a {noun}:"
            f" {_role_list(choices)}? Or not yet?"
        )
    return None


def confirmed_unused_skills(
    latest_message: str | None, last_assistant: str | None
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """The candidate's answer to "should I still add it?": the add_skill
    changes to make on a yes (none on a no), and the skills asked about.
    None when Eve did not just ask that, or the candidate moved on to
    something else instead of answering."""
    skills = asked_unused_skills(last_assistant)
    if not skills:
        return None
    if _NO_WORD.match(latest_message or ""):
        return [], skills
    if not _YES.match(latest_message or ""):
        return None
    return [
        {
            "section": "skills",
            "action": "add_skill",
            "target_entry_identifier": None,
            "original_text": None,
            "content": skill,
            "candidate_evidence": latest_message,
            "direct": True,
            "all_occurrences": False,
            "_confirmed_unused": True,
        }
        for skill in skills
    ], skills


def hold_unused_skills(
    changes: list[dict[str, Any]],
    latest_message: str | None,
    resume: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """ "Add Kafka, I have no experience in it": the skill waits until the
    candidate says yes to Eve checking once; no role line is written for it."""
    if not says_no_experience(latest_message):
        return changes, None
    held = [
        _normalize_space(change.get("content"))
        for change in changes
        if change.get("action") == "add_skill"
        and not change.get("_confirmed_unused")
        and _mentions_skill(latest_message or "", str(change.get("content") or ""))
    ]
    if not held:
        named = _ADD_NAMED_SKILL.search(latest_message or "")
        word = named["skill"].strip(" ,.") if named else ""
        if not word or words_of(word) & (_COMMON_WORDS | _ANSWER_FILLER | {"skill"}):
            return changes, None
        listed_keys = {
            canonical_skill_key(str(skill))
            for skill in (resume or {}).get("skills") or []
        }
        if canonical_skill_key(word) in listed_keys:
            return changes, None
        held = [word if not word.isalpha() or not word.islower() else word.title()]
    keys = {canonical_skill_key(skill) for skill in held}
    kept = [
        change
        for change in changes
        if not (
            change.get("action") == "add_skill"
            and canonical_skill_key(str(change.get("content") or "")) in keys
        )
        and not (
            change.get("action") == "add_detail"
            and any(_mentions_skill(str(change.get("content") or ""), s) for s in held)
        )
    ]
    return kept, unused_skill_question(held, resume)


_FOLLOW_UPS = (
    "You can undo it anytime. What else should we change?",
    "What's next?",
    "Anything else you'd like to adjust?",
    "Want to work on another part?",
)


_NOT_A_NEXT_QUESTION = re.compile(
    r"\b(?:approve|apply|shall\s+i|should\s+i|want\s+me\s+to|sound\s+good|"
    r"looks?\s+(?:good|right)|is\s+that\s+(?:ok|okay|right|correct)|happy\s+with|"
    # Asking what they meant, after the edit is already made, makes no sense.
    r"did\s+you\s+mean|which\s+(?:part|one|line|word|section)|"
    r"what\s+(?:do\s+you\s+want|would\s+you\s+like)\s+(?:me\s+)?to\s+(?:change|remove))\b",
    re.IGNORECASE,
)


def own_question(
    message: str | None,
    question: str | None,
    asked_before: Iterable[str] = (),
) -> str | None:
    """The question Eve asked in her own reply, to keep after an edit the
    server describes itself (a check, or the next useful step). A question
    she already asked recently is not asked again."""
    from difflib import SequenceMatcher

    earlier = [
        _normalize_space(sentence).casefold()
        for text_value in asked_before
        for sentence in re.split(r"(?<=[.!?])\s+", str(text_value or ""))
        if sentence.strip().endswith("?")
    ]
    candidates = [question or ""]
    sentences = re.split(r"(?<=[.!?])\s+", _normalize_space(message))
    if sentences:
        candidates.append(sentences[-1])
    for candidate in candidates:
        candidate = _normalize_space(candidate)
        if (
            candidate.endswith("?")
            and len(candidate) <= 160
            and not _NOT_A_NEXT_QUESTION.search(candidate)
            and not any(
                SequenceMatcher(None, candidate.casefold(), seen).ratio() > 0.6
                for seen in earlier
            )
        ):
            return candidate
    return None


_UNDO_WORDS = re.compile(
    r"^\W*(?:please\s+)?(?:undo|revert|go\s+back|take\s+(?:it|that|them)\s+back|"
    r"put\s+(?:it|that)\s+back)\b(?P<rest>.*)$",
    re.IGNORECASE,
)


def undo_from_words(message: str | None, undo: Any) -> dict[str, Any]:
    """Eve's undo, or the one the candidate's own words ask for."""
    current = undo if isinstance(undo, dict) else {}
    if current.get("scope") in {"last", "all", "matching"}:
        return {"scope": current["scope"], "text": current.get("text")}
    found = _UNDO_WORDS.match(_normalize_space(message))
    if not found:
        return {"scope": "none", "text": None}
    rest = found["rest"].strip(" .!?").casefold()
    if re.search(r"\b(?:all|everything|every\s+change)\b", rest):
        return {"scope": "all", "text": None}
    named = re.sub(r"^(?:the\s+)?(?:change\s+(?:to|of|on)\s+)?", "", rest)
    if not named or named in {"that", "it", "this", "the last one", "last change"}:
        return {"scope": "last", "text": None}
    return {"scope": "matching", "text": named.removesuffix(" change").strip()}


def is_plain_question(message: str | None) -> bool:
    """A question to Eve ("will this change my profile?"), not an edit."""
    text_value = _normalize_space(message)
    return text_value.endswith("?") and not re.match(
        r"^\W*(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:change|add|remove|"
        r"rename|fix|move|delete|update|replace)\b",
        text_value,
        re.IGNORECASE,
    )


def place_question(
    message: str | None, resume: dict[str, Any], document_text: str = ""
) -> str | None:
    """Eve's question when "change Python to Python 3" could mean several
    places and the candidate did not say which: a person asks first."""
    parsed = parse_correction(message)
    if parsed is None or EVERY_PLACE.search(message or ""):
        return None
    old, new = parsed
    count = _occurrences(resume, document_text, old)
    if count < 2:
        return None
    named = set().union(*SECTION_WORDS.values())
    for section in (*ENTRY_SECTIONS, "certifications"):
        for entry in resume.get(section) or []:
            named |= words_of(entry_label(entry))
    typed = words_of(old) | words_of(new) | _COMMON_WORDS
    if (words_of(message) - typed) & (named - typed):
        return None
    return _which_place_question("replace_text", old, count, resume)


def everywhere_change(
    latest_message: str | None,
    previous_message: str | None,
    last_assistant: str | None,
    resume: dict[str, Any],
    document_text: str = "",
) -> dict[str, Any] | None:
    """ "Everywhere", in answer to Eve asking which place: the edit the
    previous message spelled out, in every place."""
    if not EVERY_PLACE.search(latest_message or "") or "everywhere, or just in" not in (
        last_assistant or ""
    ):
        return None
    change = correction_change(previous_message, resume, document_text)
    if change is None:
        return None
    return {
        **change,
        "all_occurrences": True,
        "candidate_evidence": _normalize_space(
            f"{previous_message} {latest_message}"
        )[:300],
    }


def correction_change(
    message: str | None, resume: dict[str, Any], document_text: str = ""
) -> dict[str, Any] | None:
    """The edit a plain correction spells out ("it's not viralbug, it's viral
    bug"), for when Eve's own reply missed it. Checked like any other edit."""
    parsed = parse_correction(message)
    if parsed is None:
        return None
    old, new = parsed
    haystack = _searchable_text(resume, document_text)
    found = (
        old
        if _occurrences(resume, document_text, old)
        else fuzzy_locate(old, haystack)
    )
    if not found:
        return None
    section = next(
        (
            name
            for name in ("header", "summary", "skills")
            if any(_find_once(value, found) for value, _ in _field_texts(resume, name))
        ),
        None,
    ) or next(
        (
            name
            for name in (*ENTRY_SECTIONS, "certifications")
            if any(_find_once(_entry_text(e), found) for e in resume.get(name) or [])
        ),
        "work_experience",
    )
    return {
        "section": section,
        "action": "replace_text",
        "target_entry_identifier": None,
        "original_text": found,
        "content": new,
        "candidate_evidence": _normalize_space(message)[:300],
        "direct": True,
        "all_occurrences": False,
    }


def direct_edit_message(
    done: str, follow_up: str | None, turn: int = 0, *, closing: bool = True
) -> str:
    """What was done after an edit the candidate asked for, then the next
    question if there is one. Without ``closing`` no stock closing line is
    added: that version is the facts Eve then says in her own words."""
    message = re.sub(r'([.!?])"\.$', r'\1"', f"Done, I {done}.")
    if follow_up:
        return f"{message} {follow_up.strip()}"
    if not closing:
        return message
    return f"{message} {_FOLLOW_UPS[turn % len(_FOLLOW_UPS)]}"


# ---------------------------------------------------------------------------
# Eve's own words: kept when they are accurate, otherwise the server's facts
# said again in her voice
# ---------------------------------------------------------------------------


def _change_mark(change: dict[str, Any]) -> str | None:
    """The words a reply must name for this change to be described right."""
    action = change.get("action")
    if action == "move_item":
        return None
    if action in {"remove_text", "remove_item"}:
        lines = str(change.get("original_text") or "").splitlines()
        return _normalize_space(lines[0] if lines else "") or None
    return _normalize_space(str(change.get("content") or "").lstrip("•·*- ")) or None


def _sentences_of(text_value: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", _normalize_space(text_value))
    return [part for part in parts if part]


def own_edit_reply(
    message: str | None,
    direct: list[dict[str, Any]],
    proposed: Iterable[Any],
    required_question: str | None = None,
) -> str | None:
    """Eve's own reply to an edit she made, when it describes it accurately.

    Every edit must be one she proposed herself and her words must name each
    one (its new wording, or what was removed). A question the flow needs
    next (where a new skill was used) replaces any question of hers. None
    means the server's own description is used instead.
    """
    text_value = _normalize_space(message)
    if not text_value or not direct or re.search(r"\bapprov", text_value, re.I):
        return None
    proposed_keys = {change_key(item) for item in proposed} - {None}
    lower = text_value.casefold()
    for change in direct:
        if change_key(change) not in proposed_keys:
            return None
        mark = _change_mark(change)
        if mark is None:
            if not re.search(r"\bmov(?:e|ed)\b", lower):
                return None
        elif mark.casefold() not in lower:
            return None
    if required_question and required_question.casefold() not in lower:
        kept = [s for s in _sentences_of(text_value) if not s.endswith("?")]
        text_value = " ".join([*kept, required_question.strip()])
    if len(re.findall(r"\?", text_value)) > 1:
        return None
    return text_value


SAY_IT_PROMPT = (
    "You are Eve, working on the candidate's resume with them in Fix My "
    "Resume. The app has already decided exactly what to tell them this turn; "
    "it is given as FACTS. Say the same thing to the candidate the way a warm, "
    "sharp person sitting next to them would: plain everyday words, "
    "contractions, no lists, under 60 words. Respond to their latest message "
    "naturally. Keep every piece of text in quotes exactly as written, with "
    "its quotes. Keep the meaning exactly: never say something is done, added "
    "or changed unless FACTS say so, never add a change, a promise or a fact. "
    "If FACTS ask a question, ask that same question in your own words, once, "
    "at the end; if they do not, you may end with one natural next step or no "
    "question at all. If FACTS mention approving below, keep that. Reply with "
    "the message only."
)
MAX_SAID_WORDS = 70
_QUOTED = re.compile(r'"([^"]{1,200})"')


def _straight_quotes(value: str) -> str:
    return value.replace("\u201c", '"').replace("\u201d", '"').replace("\u2019", "'")


def keeps_the_facts(facts: str, said: str) -> bool:
    """True when ``said`` is a safe retelling of ``facts``."""
    said = _straight_quotes(_normalize_space(said))
    facts = _normalize_space(facts)
    if not said or len(said.split()) > MAX_SAID_WORDS or said.startswith("{"):
        return False
    lower = said.casefold()
    if any(f'"{quoted}"'.casefold() not in lower for quoted in _QUOTED.findall(facts)):
        return False
    asked, asks = "?" in facts, said.count("?")
    if (asked and asks != 1) or asks > 1:
        return False
    if _SAYS_DONE.search(said) and not _SAYS_DONE.search(facts):
        return False
    approves = re.compile(r"\bapprov", re.I)
    if approves.search(facts) and not approves.search(said):
        return False
    return True


async def say_like_eve(
    client: Any,
    model: str,
    facts: str,
    history: list[dict[str, Any]],
    latest_message: str | None,
    telemetry: dict[str, Any] | None = None,
) -> str | None:
    """``facts`` said in Eve's own voice, or None when the result is unsafe."""
    turns = [
        {"role": item["role"], "content": str(item.get("content") or "")}
        for item in history[-6:]
        if item.get("role") in {"user", "assistant"}
    ]
    if latest_message:
        turns.append({"role": "user", "content": latest_message})
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SAY_IT_PROMPT},
            *turns,
            {"role": "system", "content": "FACTS: " + facts},
        ],
        temperature=0.6,
        max_tokens=400,
        _telemetry=telemetry or {},
    )
    text_value = str(response.choices[0].message.content or "")
    text_value = re.sub(r"(?s)<think>.*?</think>", "", text_value).strip()
    text_value = _normalize_space(_straight_quotes(text_value))
    candidates = [text_value]
    if len(text_value) > 1 and text_value[0] == text_value[-1] == '"':
        candidates.append(text_value[1:-1].strip())  # maybe the reply was quoted
    # The unwrapped reading wins when both are safe: wrapping quotes are noise.
    for candidate in reversed(candidates):
        if keeps_the_facts(facts, candidate):
            return candidate
    return None


_CLAIMS_DONE = re.compile(
    r"^\W*(?:done|added|removed|changed|updated|renamed|replaced|deleted)\b"
    r"|\b(?:i've|i have|i)\s+(?:just\s+)?(?:added|removed|changed|updated|"
    r"renamed|replaced|rewrote|deleted)\b"
    r"|\bi(?:'ll| will)\s+(?:now\s+)?(?:add|remove|change|update|rename|put)\b",
    re.IGNORECASE,
)


_SAYS_DONE = re.compile(
    r"^\W*(?:done|added|removed|changed|updated|renamed|replaced|deleted)\b"
    r"|\b(?:i've|i\s+have|i)\s+(?:just\s+)?(?:added|removed|changed|updated|"
    r"renamed|replaced|rewrote|deleted)\b",
    re.IGNORECASE,
)


def claims_done(message: str | None) -> bool:
    """Eve's words say a change was already made ("Done, I've removed SQL").
    A plan ("I'll add it") or a reply that asks something is not a claim."""
    text_value = message or ""
    return "?" not in text_value and bool(_SAYS_DONE.search(text_value))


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
            # "change X to Y", and corrections: "it's not X, it's Y".
            and (_CHANGE_VERB.search(said) or asks_for_edit(said))
        )
        promoted.append({**change, "direct": True} if spelled else change)
    return promoted


_WROTE_LINE_QUESTION = re.compile(
    r"\bwhat\s+did\s+you\s+do\s+with\b.*\bwrite\s+the\s+line\b",
    re.IGNORECASE | re.DOTALL,
)


def promote_confirmed(
    changes: list[dict[str, Any]],
    latest_message: str | None,
    last_assistant: str | None,
    last_suggested: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """A yes to Eve's suggestion applies it, and a line Eve wrote from what
    the candidate just told her, when she asked what they did there, goes
    in at once: they gave the facts, so no second approval."""
    yes = bool(_YES.match(latest_message or ""))
    offered = {
        (change_key(item), _normalize_space(item.get("content")).casefold())
        for item in last_suggested
        if isinstance(item, dict) and not item.get("direct")
    }
    offered_keys = {key for key, _ in offered if key}
    offered_text = {text for _, text in offered if text}
    told = bool(_WROTE_LINE_QUESTION.search(last_assistant or ""))
    promoted = []
    for change in changes:
        if change.get("direct"):
            promoted.append(change)
            continue
        text = _normalize_space(change.get("content")).casefold()
        confirmed = yes and (
            change_key(change) in offered_keys or text.lstrip("•-* ") in {
                item.lstrip("•-* ") for item in offered_text
            }
        )
        from_their_words = (
            told
            and change.get("action") == "add_detail"
            and _line_supported(
                str(change.get("content") or ""), latest_message or "", ""
            )
        )
        promoted.append(
            {**change, "direct": True} if confirmed or from_their_words else change
        )
    return promoted


def suggestion_message(changes: list[dict[str, Any]], message: str) -> str:
    """Eve's words for changes that still need the candidate's approval:
    never "done" for something that is not applied yet."""
    if not changes:
        return message
    # Eve was not sure enough to make it, or it removes a whole part: the
    # candidate decides, and the words say so.
    deciding = any(
        change.get("_unsure") or change.get("action") == "remove_item"
        for change in changes
    )
    if not deciding and not _CLAIMS_DONE.search(message or ""):
        return message
    if len(changes) > 1:
        items = "\n".join(f"• {_suggestion_item(change)}" for change in changes)
        return (
            f"Here's what I'd change for this job:\n{items}\nApprove the ones you"
            " like below, or tell me what to change."
        )
    change = changes[0]
    content = _normalize_space(change.get("content")).lstrip("•-* ")
    original = _normalize_space(change.get("original_text"))
    action = change.get("action")
    if action == "remove_item":
        lines = str(change.get("original_text") or "").splitlines()
        first = _normalize_space(lines[0])[:80] if lines else "that part"
        return (
            f'Shall I remove "{first}" from this resume? Approve it below if you'
            " want it gone."
        )
    if action == "remove_text":
        return f'Shall I remove "{original}"? Approve it below if you want it gone.'
    if action == "replace_text":
        return (
            f'Just to be sure: change "{original}" to "{content}"? Approve it below'
            " if that's right, or tell me the exact words."
            if change.get("_unsure")
            else f'I\'d change "{original}" to "{content}". Approve it below if it'
            " looks right."
        )
    if action == "add_skill":
        return f"Add {content} to your skills? Approve it below if that's right."
    where = _normalize_space(change.get("target_entry_identifier"))
    place = f" for your {where} role" if where else ""
    return (
        f'How about this line{place}: "{content}"? Approve it below if it looks'
        " right, or tell me how you'd put it."
    )


def _suggestion_item(change: dict[str, Any]) -> str:
    """One proposed change in a few words, the way Eve lists it."""
    content = _normalize_space(change.get("content")).lstrip("•-* ")
    original = _normalize_space(change.get("original_text"))
    action = change.get("action")
    if action == "add_skill":
        return f"Add {content} to your skills"
    if action == "add_detail":
        where = _normalize_space(change.get("target_entry_identifier"))
        return f'Add under {where}: "{content}"' if where else f'Add "{content}"'
    if action == "replace_text":
        return f'Change "{original}" to "{content}"'
    if action == "remove_text":
        return f'Remove "{original}"'
    described = describe_change(change)
    return described[:1].upper() + described[1:]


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
        lines = str(change.get("original_text") or "").splitlines()
        first = _normalize_space(lines[0])[:80] if lines else "that part"
        return f'Undone: "{first}" is back on your resume.'
    if action == "add_skill":
        return f"Undone: {content} is off your skills again."
    if action == "move_item":
        return "Undone: that part is back in its place."
    return "Undone: that line is gone again."


MAX_UNDO_OPTIONS = 15
UNDO_QUESTION = (
    "Which changes should I undo? Tick them below and press Undo selected."
)


def undo_options(
    changes: Iterable[Any], checked: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """This job's changes, newest first, for the candidate to tick: what to
    undo is their choice. ``checked`` are the ones their words named."""
    ticked = {str(item) for item in checked}
    seen: set[str] = set()
    options: list[dict[str, Any]] = []
    for change in reversed(list(changes or [])):
        if not isinstance(change, dict) or not change.get("change_id"):
            continue
        change_id = str(change["change_id"])
        if change_id in seen:
            continue
        seen.add(change_id)
        # 'added "• Mentored…"' reads 'Added "Mentored…"'.
        label = _normalize_space(describe_change(change))
        label = re.sub(r'(?<!\S)"[\s•·*-]+', '"', label)
        options.append(
            {
                "change_id": change_id,
                "label": label[:1].upper() + label[1:],
                "checked": change_id in ticked,
            }
        )
        if len(options) >= MAX_UNDO_OPTIONS:
            break
    return options


def picked_for_undo(
    picked: Iterable[str], changes: Iterable[Any]
) -> list[dict[str, Any]]:
    """The changes the candidate ticked, if they are this job's changes."""
    known = {
        str(change["change_id"]): change
        for change in changes or []
        if isinstance(change, dict) and change.get("change_id")
    }
    wanted = list(dict.fromkeys(str(item) for item in picked or []))
    return [known[item] for item in wanted if item in known]


_FOCUS_KINDS = {
    "name": ("your name", "change it or remove it"),
    "headline": ("your headline", "reword it or remove it"),
    "email": ("your email", "change it or remove it"),
    "phone": ("your phone number", "change it or remove it"),
    "location": ("your location", "change it or remove it"),
    "link": ("a link", "change it or remove it"),
    "skill": (
        "a skill in your skills",
        "rename it, remove it, or add a line about it to one of your roles",
    ),
    "section": ("a section heading", "rename it, or move the whole section up or down"),
    "entry": ("a role or entry", "change its title, company or dates, add a line"
              " under it, move it, or remove it"),
}
_SECTION_PLACES = {
    "summary": "your summary",
    "skills": "your skills",
    "work_experience": "your work experience",
    "projects": "your projects",
    "education": "your education",
    "certifications": "your certifications",
}


_THIS = (
    r"(?:this|it|that)"
    r"(?:\s+(?:line|part|skill|one|word|bit|entry|role|section|heading))?"
)
_REMOVE_THIS = re.compile(
    rf"^\W*(?:please\s+)?(?:remove|delete|drop|erase|take\s+out|get\s+rid\s+of)\s+"
    rf"{_THIS}(?:\s+(?:from|off)\b.*)?\W*$",
    re.IGNORECASE,
)
_CHANGE_THIS = re.compile(
    rf"^\W*(?:please\s+)?(?:change|replace|rename|make|turn|update)\s+{_THIS}\s+"
    r"(?:to|with|into|as)\s+[\"'“]?(?P<new>.+?)[\"'”]?\W*$",
    re.IGNORECASE,
)
_HEADER_KINDS = {"name", "headline", "email", "phone", "location", "link"}


def focus_change(
    message: str | None, focus: dict[str, Any] | None
) -> dict[str, Any] | None:
    """ "Remove this", "change it to …" about the part picked with Ask Eve:
    the edit it names, checked like any other."""
    if not focus or not focus.get("text"):
        return None
    said = _normalize_space(message)
    kind = str(focus.get("kind") or "")
    section = str(focus.get("section") or "")
    if kind in _HEADER_KINDS or section not in DOCUMENT_SECTIONS:
        section = "header" if kind in _HEADER_KINDS else section
    if section not in DOCUMENT_SECTIONS:
        return None
    text_value = _normalize_space(focus["text"])
    base = {
        "section": section,
        "target_entry_identifier": None,
        "original_text": text_value,
        "content": "",
        "candidate_evidence": said[:300],
        "direct": True,
        "all_occurrences": False,
        "_pointed": True,
    }
    if _REMOVE_THIS.match(said):
        if kind in {"entry", "section"}:
            return {
                **base,
                "action": "remove_item",
                "target_entry_identifier": text_value if kind == "entry" else None,
            }
        return {**base, "action": "remove_text"}
    found = _CHANGE_THIS.match(said)
    if found and kind not in {"entry", "section"}:
        return {**base, "action": "replace_text", "content": found["new"].strip()}
    return None


def focus_message(focus: dict[str, Any]) -> str:
    """Eve on a part the candidate pointed at on the resume ("Ask Eve"):
    what it is, as it reads there, and what she can do with it."""
    kind = str(focus.get("kind") or "")
    text_value = _normalize_space(focus.get("text"))[:160] or "this part"
    if kind in _FOCUS_KINDS:
        what, can = _FOCUS_KINDS[kind]
    else:
        place = _SECTION_PLACES.get(str(focus.get("section") or ""))
        what = f"a line in {place}" if place else "a part of your resume"
        can = "reword it, fix a word in it, or remove it"
    return (
        f'That\'s {what}: "{text_value}". What would you like to do with it? I can'
        f" {can}."
    )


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
