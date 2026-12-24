"""Deterministic profile commands: explicit candidate edits applied by code.

A candidate's chat request ("change line 2 of my Pontis role to ...",
"rename Viral Bug to Pontis everywhere") is interpreted by a model into a
small set of operations, but the operations are applied here, by code, to
every store that feeds the profile:

* the frontend payload (what the candidate sees),
* the profile writer's output (``raw_data.profile_writer``),
* the legacy candidate columns, ``raw_data`` and ``parsed_resume_json``,
* the ``candidate_preferences`` values.

Each applied operation is also kept in ``raw_data.candidate_overrides``. The
overrides are replayed after every profile-writer run and on every profile
read, so no model run, voice call or resume upload can undo an explicit edit.
Operations use "ensure" semantics: replaying an operation that already holds
changes nothing, which keeps replays and request retries idempotent.

This module is pure: no database, no network. ``app.profile.command_service``
owns persistence.
"""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

SCALAR_FIELDS = (
    "name",
    "headline",
    "summary",
    "location",
    "availability",
    "salary_expectation",
    "additional_information",
    "remote_preference",
    "willing_to_relocate",
)
LIST_FIELDS = (
    "skills",
    "certifications",
    "preferred_roles",
    "preferred_locations",
    "employment_types",
    "hobbies",
)
ROLE_FIELDS = ("title", "company", "start", "end", "location")
EDUCATION_FIELDS = ("degree", "institution", "year")
MAX_OVERRIDES = 300
MAX_TEXT = 1000

FIELD_LABELS = {
    "name": "Name",
    "headline": "Headline",
    "summary": "Summary",
    "location": "Location",
    "availability": "Availability",
    "salary_expectation": "Salary expectation",
    "additional_information": "Additional information",
    "remote_preference": "Work mode",
    "willing_to_relocate": "Willing to relocate",
    "skills": "Skills",
    "certifications": "Certifications",
    "preferred_roles": "Preferred roles",
    "preferred_locations": "Preferred locations",
    "employment_types": "Employment types",
    "hobbies": "Hobbies",
}

# Section ids of the dashboard profile (frontend ``profileSectionId``).
FIELD_SECTIONS = {
    "name": "profile-summary",
    "headline": "profile-summary",
    "summary": "profile-summary",
    "location": "profile-summary",
    "availability": "profile-summary",
    "salary_expectation": "profile-summary",
    "additional_information": "profile-additional-information",
    "remote_preference": "profile-preferred-roles",
    "willing_to_relocate": "profile-relocation",
    "skills": "profile-skills",
    "certifications": "profile-certifications",
    "preferred_roles": "profile-preferred-roles",
    "preferred_locations": "profile-preferred-roles",
    "employment_types": "profile-employment-types",
    "hobbies": "profile-additional-information",
}
EXPERIENCE_SECTION = "profile-work-experience"
EDUCATION_SECTION = "profile-education"

_EMPLOYMENT_ENUMS = {
    "full-time": "full_time",
    "full time": "full_time",
    "fulltime": "full_time",
    "part-time": "part_time",
    "part time": "part_time",
    "contract": "contract",
    "freelance": "freelance",
    "internship": "internship",
}
_EMPLOYMENT_LABELS = {
    "full_time": "Full-time",
    "part_time": "Part-time",
    "contract": "Contract",
    "freelance": "Freelance",
    "internship": "Internship",
}
_WORK_MODES = {
    "remote": ["remote"],
    "remote only": ["remote"],
    "hybrid": ["hybrid"],
    "on-site": ["on_site"],
    "on site": ["on_site"],
    "onsite": ["on_site"],
    "office": ["on_site"],
    "flexible": ["remote", "hybrid", "on_site"],
}
_WORK_MODE_LABELS = {
    "remote": "Remote",
    "hybrid": "Hybrid",
    "on_site": "On-site",
    "flexible": "Flexible",
}

# Personal data the profile never stores (writer prompt rule 16).
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{8,}\d(?!\w)")
_SENSITIVE = re.compile(
    r"\b(?:date of birth|d\.?o\.?b|born on|my age|years old|religion|religious|"
    r"caste|marital|married|divorced|widowed|pregnan\w*|disabilit\w*|"
    r"ethnicity|health condition|medical condition)\b",
    re.I,
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_BULLET_PREFIX = re.compile(r"^\s*(?:[-–—•*·]+|\d+[.)])\s*")
_REPLACE_SKIP_KEYS = frozenset(
    {"kind", "source", "number_status", "counts_toward_experience", "type", "id", "seq"}
)


class CommandError(ValueError):
    """An operation that cannot be resolved or applied; ``str`` is candidate-safe."""


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def text_value(value: Any, limit: int = MAX_TEXT) -> str:
    return re.sub(r"[ \t]+", " ", str(value if value is not None else "")).strip()[
        :limit
    ]


def key(value: Any) -> str:
    """Loose identity for comparisons: case, spacing and end punctuation ignored."""
    cleaned = _BULLET_PREFIX.sub("", str(value or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    return cleaned.rstrip(".!?;:, ")


def split_lines(value: Any) -> list[str]:
    """The visible lines of a description: one per sentence or line break."""
    lines = []
    for piece in _SENTENCE_SPLIT.split(str(value or "")):
        piece = _BULLET_PREFIX.sub("", piece).strip()
        if piece:
            lines.append(piece)
    return lines


def _parts_lines(parts: list[str]) -> list[tuple[int, str]]:
    """Map each visible line to the stored part (bullet/line) holding it."""
    return [
        (index, line) for index, part in enumerate(parts) for line in split_lines(part)
    ]


def _rebuild_part(parts: list[str], part_index: int, sentences: list[str]) -> list[str]:
    updated = list(parts)
    if sentences:
        updated[part_index] = " ".join(sentences)
    else:
        updated.pop(part_index)
    return updated


def _sentences_of_part(parts: list[str], part_index: int) -> list[str]:
    return split_lines(parts[part_index])


def parts_set_line(parts: list[str], index: int, new_text: str) -> list[str]:
    lines = _parts_lines(parts)
    part_index, _ = lines[index]
    position = [i for i, (p, _) in enumerate(lines) if p == part_index].index(index)
    sentences = _sentences_of_part(parts, part_index)
    sentences[position] = new_text
    return _rebuild_part(parts, part_index, sentences)


def parts_remove_line(parts: list[str], index: int) -> list[str]:
    lines = _parts_lines(parts)
    part_index, _ = lines[index]
    position = [i for i, (p, _) in enumerate(lines) if p == part_index].index(index)
    sentences = _sentences_of_part(parts, part_index)
    sentences.pop(position)
    return _rebuild_part(parts, part_index, sentences)


def parts_insert_line(
    parts: list[str], position: int | None, new_text: str
) -> list[str]:
    """Insert ``new_text`` as its own part so it shows as the line at ``position``."""
    lines = _parts_lines(parts)
    updated = list(parts)
    if position is None or position >= len(lines):
        updated.append(new_text)
        return updated
    if position <= 0:
        updated.insert(0, new_text)
        return updated
    previous_part = lines[position - 1][0]
    updated.insert(previous_part + 1, new_text)
    return updated


def _find_line(parts: list[str], wanted: str) -> int | None:
    target = key(wanted)
    for index, (_, line) in enumerate(_parts_lines(parts)):
        if key(line) == target:
            return index
    return None


def contains_sensitive_data(value: Any) -> bool:
    text = " ".join(str(item) for item in _walk_strings(value))
    return bool(_EMAIL.search(text) or _PHONE.search(text) or _SENSITIVE.search(text))


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_strings(item)


def _replace_pattern(find: str) -> re.Pattern[str]:
    escaped = re.escape(find.strip())
    return re.compile(rf"(?<![\w]){escaped}(?![\w])", re.I)


def replace_with_spans(
    value: str, pattern: re.Pattern[str], replacement: str
) -> tuple[str, list[list[Any]]]:
    """Replace whole-word matches in one string and say where each landed.

    Returns ``(new_text, spans)``; each span is ``[offset, original]``: the
    offset of an inserted ``replacement`` in ``new_text`` and the exact text
    it replaced. A revert uses the spans to put back only what this
    replacement changed.
    """
    # When the new text contains the old ("Bug" -> "Bug Labs"), leave text
    # that already reads as the replacement alone, so replays are idempotent
    # instead of growing "Bug Labs Labs".
    pieces = (
        re.split(f"({re.escape(replacement)})", value, flags=re.I)
        if replacement and pattern.search(replacement)
        else [value]
    )
    out: list[str] = []
    spans: list[list[Any]] = []
    position = 0
    for index, piece in enumerate(pieces):
        if index % 2:
            out.append(piece)
            position += len(piece)
            continue
        last = 0
        for match in pattern.finditer(piece):
            segment = piece[last : match.start()]
            out.append(segment)
            position += len(segment)
            spans.append([position, match.group(0)])
            out.append(replacement)
            position += len(replacement)
            last = match.end()
        out.append(piece[last:])
        position += len(piece) - last
    return "".join(out), spans


def replace_in(
    value: Any, pattern: re.Pattern[str], replacement: str
) -> tuple[Any, int]:
    """Replace whole-word matches in every string of ``value``.

    Returns ``(new_value, replacement_count)``.
    """
    if isinstance(value, str):
        updated, spans = replace_with_spans(value, pattern, replacement)
        return updated, len(spans)
    if isinstance(value, list):
        total = 0
        items = []
        for item in value:
            new_item, count = replace_in(item, pattern, replacement)
            items.append(new_item)
            total += count
        return items, total
    if isinstance(value, dict):
        total = 0
        result = {}
        for item_key, item in value.items():
            if item_key in _REPLACE_SKIP_KEYS:
                result[item_key] = item
                continue
            new_item, count = replace_in(item, pattern, replacement)
            result[item_key] = new_item
            total += count
        return result, total
    return value, 0


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Exact reverts of a rename
# ---------------------------------------------------------------------------

MAX_RECORDED_TEXTS = 400


def text_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def string_changes(
    before: Any, after: Any, path: tuple[Any, ...] = ()
) -> list[tuple[list[Any], str, str]]:
    """Every string that differs between two same-shaped structures.

    Returns ``(path, before_text, after_text)`` triples. A rename changes
    strings only, never the shape, so the walk follows both in step.
    """
    if isinstance(before, str) and isinstance(after, str):
        return [(list(path), before, after)] if before != after else []
    changes: list[tuple[list[Any], str, str]] = []
    if isinstance(before, dict) and isinstance(after, dict):
        for item_key in before:
            if item_key in after:
                changes.extend(
                    string_changes(before[item_key], after[item_key], (*path, item_key))
                )
    elif isinstance(before, list) and isinstance(after, list):
        for index, (old, new) in enumerate(zip(before, after, strict=False)):
            changes.extend(string_changes(old, new, (*path, index)))
    return changes


def set_at_path(root: Any, path: list[Any], value: Any) -> None:
    target = root
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value


def record_replacement(
    changed: list[tuple[list[Any], str, str]],
    containing_new: list[tuple[list[Any], str, str]],
    op: dict[str, Any],
) -> list[list[Any]]:
    """What a rename did, compactly, so an exact revert can undo only that.

    ``changed`` are the strings the rename changed; ``containing_new`` are
    the strings that already held the new text before it ran. Each entry is
    ``[path, fingerprint_after, spans]``; empty spans mark text that already
    said the new value and must be left alone by a revert.
    """
    pattern = _replace_pattern(op["find"])
    entries: list[list[Any]] = []
    changed_paths = []
    for path, old, new in changed:
        rebuilt, spans = replace_with_spans(old, pattern, op["replace"])
        if rebuilt == new and spans:
            entries.append([path, text_fingerprint(new), spans])
            changed_paths.append(path)
    for path, old, _ in containing_new:
        if path not in changed_paths:
            entries.append([path, text_fingerprint(old), []])
    return entries[:MAX_RECORDED_TEXTS]


def recorded_spans(
    recorded: Any, path: list[Any], current: str
) -> list[list[Any]] | None:
    """The spans a rename recorded for ``current`` at ``path``, if known.

    The text must still be exactly what the rename left there. A record that
    moved (another edit reordered the list) is still found by its text when
    every record with that text agrees on the spans.
    """
    entries = [
        entry
        for entry in (recorded or [])
        if isinstance(entry, list) and len(entry) == 3
    ]
    fingerprint = text_fingerprint(current)
    for entry_path, entry_print, spans in entries:
        if list(entry_path) == list(path) and entry_print == fingerprint:
            return spans
    same_text = [
        spans
        for entry_path, entry_print, spans in entries
        if entry_print == fingerprint and list(entry_path)[:1] == list(path)[:1]
    ]
    if same_text and all(spans == same_text[0] for spans in same_text):
        return same_text[0]
    return None


def undo_spans(current: str, spans: list[list[Any]], inserted: str) -> str | None:
    """Put back the original text at each span; None if a span no longer fits."""
    result = current
    try:
        ordered = sorted(spans, key=lambda span: int(span[0]), reverse=True)
    except (TypeError, ValueError, IndexError):
        return None
    for offset, original in ordered:
        end = int(offset) + len(inserted)
        if result[int(offset) : end].casefold() != inserted.casefold():
            return None
        result = result[: int(offset)] + str(original) + result[end:]
    return result


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _item_name(item: Any) -> str:
    if isinstance(item, dict):
        return text_value(item.get("name") or item.get("title") or "")
    return text_value(item)


def _certification_key(value: Any) -> str:
    from app.profile.service import certification_key

    return certification_key(value)


def _list_key(field_name: str, value: Any) -> str:
    if field_name == "certifications":
        return _certification_key(value)
    if field_name == "employment_types":
        return employment_enum(value) or key(value)
    return key(value)


def employment_enum(value: Any) -> str | None:
    normalized = key(value).replace("_", " ")
    if normalized in _EMPLOYMENT_ENUMS:
        return _EMPLOYMENT_ENUMS[normalized]
    compact = normalized.replace(" ", "_")
    return compact if compact in _EMPLOYMENT_LABELS else None


def employment_label(value: Any) -> str:
    enum = employment_enum(value)
    return _EMPLOYMENT_LABELS[enum] if enum else text_value(value)


def work_mode_label(value: Any) -> str:
    normalized = key(value).replace("_", " ")
    modes = _WORK_MODES.get(normalized)
    if not modes:
        return text_value(value)
    if len(modes) > 1:
        return "Flexible"
    return _WORK_MODE_LABELS[modes[0]]


def _list_add(
    values: list[Any], field_name: str, value: str, make: Callable[[str], Any]
) -> list[Any]:
    wanted = _list_key(field_name, value)
    if any(_list_key(field_name, _item_name(item)) == wanted for item in values):
        return values
    return [*values, make(value)]


def _list_remove(values: list[Any], field_name: str, value: str) -> list[Any]:
    wanted = _list_key(field_name, value)
    return [
        item for item in values if _list_key(field_name, _item_name(item)) != wanted
    ]


# ---------------------------------------------------------------------------
# Role and education shapes per store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Shape:
    """How one store spells an experience or education record."""

    fields: dict[str, tuple[str, ...]]
    get_parts: Callable[[dict], list[str]] | None = None
    set_parts: Callable[[dict, list[str]], None] | None = None
    make: Callable[[dict], dict] | None = None
    after_change: Callable[[dict], None] = field(default=lambda _record: None)

    def get(self, record: dict, name: str) -> str:
        for store_key in self.fields.get(name, ()):
            if record.get(store_key) not in (None, ""):
                return text_value(record.get(store_key))
        return ""

    def put(self, record: dict, name: str, value: Any) -> None:
        keys = self.fields.get(name, ())
        for index, store_key in enumerate(keys):
            if index == 0 or store_key in record:
                record[store_key] = value


def _description_parts(record: dict) -> list[str]:
    description = str(record.get("description") or record.get("summary") or "")
    return [part.strip() for part in description.split("\n") if part.strip()]


def _set_description_parts(record: dict, parts: list[str]) -> None:
    record["description"] = "\n".join(parts)
    if "summary" in record and isinstance(record.get("summary"), str):
        record["summary"] = record["description"]


def _dates_label(start: str, end: str) -> str:
    end_label = (
        end if end and key(end) not in {"present", "current", "now"} else "Present"
    )
    return " — ".join(
        part for part in (start, end_label if start or end else "") if part
    )


def _refresh_payload_dates(record: dict) -> None:
    record["dates"] = _dates_label(
        text_value(record.get("start_date")), text_value(record.get("end_date"))
    )


def _refresh_legacy_dates(record: dict) -> None:
    start = text_value(record.get("start_date") or record.get("startDate"))
    end = text_value(record.get("end_date") or record.get("endDate"))
    if start or end:
        record["dates"] = _dates_label(start, end).replace(" — ", " - ")


def _writer_parts(record: dict) -> list[str]:
    parts = [text_value(record.get("scope"))] if text_value(record.get("scope")) else []
    for bullet in record.get("bullets") or []:
        bullet_text = bullet.get("text") if isinstance(bullet, dict) else bullet
        if text_value(bullet_text):
            parts.append(text_value(bullet_text))
    return parts


def _set_writer_parts(record: dict, parts: list[str]) -> None:
    previous = {
        key(bullet.get("text")): bullet
        for bullet in record.get("bullets") or []
        if isinstance(bullet, dict)
    }
    had_scope = bool(text_value(record.get("scope")))
    scope, bullets = (parts[0], parts[1:]) if had_scope and parts else (None, parts)
    record["scope"] = scope
    record["bullets"] = [
        {
            "text": part,
            "number_status": _as_dict(previous.get(key(part))).get("number_status")
            or ("stated" if re.search(r"\d", part) else "none"),
        }
        for part in bullets
    ]


def _payload_role(value: dict) -> dict:
    record = {
        "id": f"exp-{uuid.uuid4().hex[:8]}",
        "title": value.get("title", ""),
        "company": value.get("company", ""),
        "start_date": value.get("start", ""),
        "end_date": value.get("end", ""),
        "location": value.get("location", ""),
        "description": "\n".join(value.get("lines") or []),
    }
    _refresh_payload_dates(record)
    return record


def _writer_role(value: dict) -> dict:
    lines = list(value.get("lines") or [])
    record = {
        "kind": "job",
        "title": value.get("title", ""),
        "equivalent_titles": [],
        "company": value.get("company", ""),
        "start": value.get("start") or None,
        "end": value.get("end") or None,
        "location": value.get("location") or None,
        "industry": None,
        "scope": None,
        "bullets": [],
        "skills_used": [],
        "counts_toward_experience": "yes",
    }
    _set_writer_parts(record, lines)
    return record


def _legacy_role(value: dict) -> dict:
    record = {
        "title": value.get("title", ""),
        "company": value.get("company", ""),
        "start_date": value.get("start", ""),
        "end_date": value.get("end", ""),
        "location": value.get("location", ""),
        "description": "\n".join(value.get("lines") or []),
    }
    _refresh_legacy_dates(record)
    return record


PAYLOAD_ROLE = _Shape(
    fields={
        "title": ("title",),
        "company": ("company",),
        "start": ("start_date",),
        "end": ("end_date",),
        "location": ("location",),
    },
    get_parts=_description_parts,
    set_parts=_set_description_parts,
    make=_payload_role,
    after_change=_refresh_payload_dates,
)
WRITER_ROLE = _Shape(
    fields={
        "title": ("title",),
        "company": ("company",),
        "start": ("start",),
        "end": ("end",),
        "location": ("location",),
    },
    get_parts=_writer_parts,
    set_parts=_set_writer_parts,
    make=_writer_role,
)
LEGACY_ROLE = _Shape(
    fields={
        "title": ("title", "role"),
        "company": ("company",),
        "start": ("start_date", "startDate"),
        "end": ("end_date", "endDate"),
        "location": ("location",),
    },
    get_parts=_description_parts,
    set_parts=_set_description_parts,
    make=_legacy_role,
    after_change=_refresh_legacy_dates,
)
PAYLOAD_EDUCATION = _Shape(
    fields={
        "degree": ("degree",),
        "institution": ("institution",),
        "year": ("end_date", "dates"),
    },
    make=lambda value: {
        "id": f"edu-{uuid.uuid4().hex[:8]}",
        "degree": value.get("degree", ""),
        "institution": value.get("institution", ""),
        "end_date": value.get("year", ""),
        "dates": value.get("year", ""),
    },
)
WRITER_EDUCATION = _Shape(
    fields={
        "degree": ("credential",),
        "institution": ("institution",),
        "year": ("year",),
    },
    make=lambda value: {
        "credential": value.get("degree", ""),
        "institution": value.get("institution") or None,
        "year": value.get("year") or None,
    },
)
LEGACY_EDUCATION = _Shape(
    fields={
        "degree": ("degree",),
        "institution": ("institution",),
        "year": ("end_date", "dates"),
    },
    make=lambda value: {
        "degree": value.get("degree", ""),
        "institution": value.get("institution", ""),
        "dates": value.get("year", ""),
    },
)


def find_record(records: list[Any], ref: dict, shape: _Shape, kind: str) -> int | None:
    """Locate a role or education entry by identity, not by position."""
    first, second = (
        ("company", "title") if kind == "role" else ("institution", "degree")
    )
    first_key, second_key = key(ref.get(first)), key(ref.get(second))
    candidates = [
        index
        for index, record in enumerate(records)
        if isinstance(record, dict) and key(shape.get(record, first)) == first_key
    ]
    exact = [i for i in candidates if key(shape.get(records[i], second)) == second_key]
    if len(exact) > 1 and kind == "role" and ref.get("start"):
        dated = [
            i for i in exact if key(shape.get(records[i], "start")) == key(ref["start"])
        ]
        if dated:
            return dated[0]
    if exact:
        return exact[0]
    if first_key and len(candidates) == 1:
        return candidates[0]
    if not first_key and second_key:
        titled = [
            index
            for index, record in enumerate(records)
            if isinstance(record, dict) and key(shape.get(record, second)) == second_key
        ]
        if len(titled) == 1:
            return titled[0]
    return None


def _apply_record_op(
    records: list[Any], op: dict, shape: _Shape, kind: str
) -> tuple[list[Any], bool]:
    """Apply one experience/education op; return (records, op_holds)."""
    records = [copy.deepcopy(item) for item in records]
    kind_key = "role" if kind == "role" else "entry"
    op_type = op["type"]
    if op_type in {"add_role", "add_education"}:
        value = op["value"]
        ref = (
            {"company": value.get("company"), "title": value.get("title")}
            if kind == "role"
            else {
                "institution": value.get("institution"),
                "degree": value.get("degree"),
            }
        )
        if find_record(records, ref, shape, kind) is not None:
            return records, True
        record = shape.make(value) if shape.make else dict(value)
        current = kind == "role" and key(value.get("end")) in {
            "",
            "present",
            "current",
            "now",
        }
        if current:
            records.insert(0, record)
        else:
            records.append(record)
        return records, True

    ref = op[kind_key]
    index = find_record(records, ref, shape, kind)
    if op_type in {"remove_role", "remove_education"}:
        if index is not None:
            records.pop(index)
        return records, True
    if index is None and op_type in {"set_role_field", "set_education_field"}:
        # Replaying after the change already landed: the record now carries
        # the new value, so look it up by that.
        moved = {**ref, op["field"]: op["value"]}
        index = find_record(records, moved, shape, kind)
    if index is None:
        return records, False
    record = records[index]

    if op_type in {"set_role_field", "set_education_field"}:
        shape.put(record, op["field"], op["value"])
        shape.after_change(record)
        return records, True

    parts = shape.get_parts(record) if shape.get_parts else []
    new_text = op.get("text", "")
    if op_type == "set_line":
        if _find_line(parts, new_text) is not None:
            return records, True
        old_index = _find_line(parts, op.get("old", ""))
        if old_index is None:
            wanted = int(op.get("index", -1))
            old_index = wanted if 0 <= wanted < len(_parts_lines(parts)) else None
        parts = (
            parts_set_line(parts, old_index, new_text)
            if old_index is not None
            else parts_insert_line(parts, None, new_text)
        )
    elif op_type == "add_line":
        if _find_line(parts, new_text) is not None:
            return records, True
        parts = parts_insert_line(parts, op.get("position"), new_text)
    elif op_type == "remove_line":
        found = _find_line(parts, new_text)
        while found is not None:
            parts = parts_remove_line(parts, found)
            found = _find_line(parts, new_text)
    else:
        return records, False
    if shape.set_parts:
        shape.set_parts(record, parts)
    shape.after_change(record)
    return records, True


def _record_kind(op_type: str) -> str | None:
    if op_type in {
        "set_role_field",
        "set_line",
        "add_line",
        "remove_line",
        "add_role",
        "remove_role",
    }:
        return "role"
    if op_type in {"set_education_field", "add_education", "remove_education"}:
        return "education"
    return None


# ---------------------------------------------------------------------------
# Store adapters
# ---------------------------------------------------------------------------

PAYLOAD_SCALARS: dict[str, tuple[str, ...]] = {
    "name": ("name",),
    "headline": ("headline",),
    "summary": ("bio",),
    "location": ("location",),
    "availability": ("availability", "notice_period"),
    "salary_expectation": ("salary_expectation",),
    "additional_information": ("additional_information",),
    "remote_preference": ("remote_preference",),
    "willing_to_relocate": ("willing_to_relocate",),
}
PAYLOAD_LISTS: dict[str, tuple[str, ...]] = {
    "skills": ("keySkills", "skills"),
    "certifications": ("certifications",),
    "preferred_roles": ("preferred_roles",),
    "preferred_locations": ("preferred_locations",),
    "employment_types": ("employment_types",),
    "hobbies": ("hobbies",),
}
PAYLOAD_REPLACE_KEYS = (
    "name",
    "headline",
    "bio",
    "location",
    "current_company",
    "experience",
    "education",
    "keySkills",
    "certifications",
    "preferred_roles",
    "additional_information",
    "hobbies",
)


def yes_no(value: Any) -> bool:
    """A yes or no from the model, which may send it as the word "false"."""
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "y", "1"}
    return bool(value)


def scalar_display(field_name: str, value: Any) -> Any:
    if field_name == "remote_preference":
        return work_mode_label(value)
    if field_name == "willing_to_relocate":
        return yes_no(value)
    return value


def list_display(field_name: str, value: str) -> str:
    return employment_label(value) if field_name == "employment_types" else value


def apply_to_payload(payload: dict[str, Any], op: dict[str, Any]) -> bool:
    """Apply one operation to the frontend profile payload in place."""
    op_type = op["type"]
    if op_type == "set_field":
        for store_key in PAYLOAD_SCALARS.get(op["field"], ()):
            payload[store_key] = scalar_display(op["field"], op["value"])
        return True
    if op_type in {"add_item", "remove_item"}:
        for index, store_key in enumerate(PAYLOAD_LISTS.get(op["field"], ())):
            if index > 0 and store_key not in payload:
                continue
            values = _as_list(payload.get(store_key))
            value = list_display(op["field"], op["value"])
            payload[store_key] = (
                _list_add(values, op["field"], value, lambda item: item)
                if op_type == "add_item"
                else _list_remove(values, op["field"], value)
            )
        return True
    if op_type == "restore_text":
        # Applied to the stores only, and never kept as an override: the
        # payload is rebuilt from the restored stores.
        return True
    if op_type == "replace_text":
        pattern = _replace_pattern(op["find"])
        for store_key in PAYLOAD_REPLACE_KEYS:
            if store_key in payload:
                payload[store_key], _ = replace_in(
                    payload[store_key], pattern, op["replace"]
                )
        return True
    kind = _record_kind(op_type)
    if kind == "role":
        payload["experience"], holds = _apply_record_op(
            _as_list(payload.get("experience")), op, PAYLOAD_ROLE, "role"
        )
        return holds
    if kind == "education":
        payload["education"], holds = _apply_record_op(
            _as_list(payload.get("education")), op, PAYLOAD_EDUCATION, "education"
        )
        return holds
    return False


def apply_to_writer(writer: dict[str, Any], op: dict[str, Any]) -> None:
    """Apply one operation to the profile writer's saved output in place."""
    if not writer:
        return
    display = writer.setdefault("display", {})
    filters = writer.setdefault("filters", {})
    op_type = op["type"]
    if op_type == "set_field":
        name, value = op["field"], op["value"]
        if name == "headline":
            display["headline"] = value or None
        elif name == "summary":
            display["summary"] = value
        elif name == "availability":
            filters["availability_text"] = value
        elif name == "salary_expectation":
            salary = _as_dict(filters.get("salary"))
            filters["salary"] = {**salary, "stated_as": value, "min": None, "max": None}
        elif name == "remote_preference":
            filters["work_modes"] = _WORK_MODES.get(key(value).replace("_", " "), [])
        elif name == "willing_to_relocate":
            filters["willing_to_relocate"] = yes_no(value)
        return
    if op_type in {"add_item", "remove_item"}:
        name, value = op["field"], op["value"]
        if name == "skills":
            target, makes = (
                display,
                lambda item: {
                    "evidence": "Stated by the candidate.",
                    "name": item,
                    "also_known_as": [],
                    "source": "candidate",
                },
            )
            list_key = "skills"
        elif name == "certifications":
            target, makes = (
                display,
                lambda item: {
                    "name": item,
                    "issuer": None,
                    "year": None,
                    "source": "candidate",
                },
            )
            list_key = "certifications"
        elif name == "preferred_roles":
            target, makes, list_key = filters, (lambda item: item), "target_titles"
        elif name == "employment_types":
            enum = employment_enum(value)
            if not enum:
                return
            current = [item for item in _as_list(filters.get("employment_types"))]
            if op_type == "add_item":
                filters["employment_types"] = (
                    current if enum in current else [*current, enum]
                )
            else:
                filters["employment_types"] = [item for item in current if item != enum]
            return
        else:
            return
        values = _as_list(target.get(list_key))
        target[list_key] = (
            _list_add(values, name, value, makes)
            if op_type == "add_item"
            else _list_remove(values, name, value)
        )
        return
    if op_type == "replace_text":
        pattern = _replace_pattern(op["find"])
        writer["display"], _ = replace_in(display, pattern, op["replace"])
        if "target_titles" in filters:
            filters["target_titles"], _ = replace_in(
                filters["target_titles"], pattern, op["replace"]
            )
        if "semantic_documents" in writer:
            writer["semantic_documents"], _ = replace_in(
                writer["semantic_documents"], pattern, op["replace"]
            )
        return
    kind = _record_kind(op_type)
    if kind == "role":
        display["experience"], _ = _apply_record_op(
            _as_list(display.get("experience")), op, WRITER_ROLE, "role"
        )
    elif kind == "education":
        display["education"], _ = _apply_record_op(
            _as_list(display.get("education")), op, WRITER_EDUCATION, "education"
        )


@dataclass
class LegacyState:
    """The candidate row's editable columns plus raw_data and parsed resume."""

    columns: dict[str, Any]
    raw: dict[str, Any]
    parsed: dict[str, Any]


_RAW_SCALARS: dict[str, tuple[str, ...]] = {
    "availability": ("availability", "notice_period"),
    "salary_expectation": ("expected_salary", "salary_expectation"),
    "additional_information": ("additional_information",),
    "remote_preference": ("remote_preference",),
    "willing_to_relocate": ("willing_to_relocate",),
}
_RAW_LISTS: dict[str, tuple[str, ...]] = {
    "certifications": ("certifications",),
    "preferred_roles": ("preferred_roles",),
    "preferred_locations": ("preferred_locations",),
    "employment_types": ("employment_types",),
    "hobbies": ("hobbies", "interests"),
}
_COLUMN_SCALARS = {
    "name": "name",
    "headline": "current_role",
    "summary": "summary",
    "location": "location",
}


def apply_to_legacy(state: LegacyState, op: dict[str, Any]) -> None:
    """Apply one operation to the legacy columns, raw_data and parsed resume."""
    op_type = op["type"]
    columns, raw, parsed = state.columns, state.raw, state.parsed
    if op_type == "set_field":
        name, value = op["field"], op["value"]
        if name in _COLUMN_SCALARS:
            columns[_COLUMN_SCALARS[name]] = value
            if name == "location" and "location" in raw:
                raw["location"] = value
        for raw_key in _RAW_SCALARS.get(name, ()):
            stored = scalar_display(name, value)
            raw[raw_key] = stored
        return
    if op_type in {"add_item", "remove_item"}:
        name, value = op["field"], list_display(op["field"], op["value"])
        targets: list[tuple[dict, str]] = []
        if name == "skills":
            targets = [(columns, "skills")]
            if "skills" in parsed:
                targets.append((parsed, "skills"))
        else:
            targets = [(raw, raw_key) for raw_key in _RAW_LISTS.get(name, ())]
            if name == "certifications" and "certifications" in parsed:
                targets.append((parsed, "certifications"))
        for container, container_key in targets:
            values = _as_list(container.get(container_key))
            container[container_key] = (
                _list_add(values, name, value, lambda item: item)
                if op_type == "add_item"
                else _list_remove(values, name, value)
            )
        if name == "certifications":
            removed = _as_list(raw.get("certifications_removed"))
            removed = [
                item
                for item in removed
                if _certification_key(item) != _certification_key(value)
            ]
            if op_type == "remove_item":
                removed.append(value)
            raw["certifications_removed"] = removed
        return
    if op_type == "replace_text":
        pattern = _replace_pattern(op["find"])
        for column in (
            "name",
            "current_role",
            "summary",
            "location",
            "work_experience",
            "education",
            "skills",
        ):
            if column in columns:
                columns[column], _ = replace_in(columns[column], pattern, op["replace"])
        for raw_key in (
            "certifications",
            "preferred_roles",
            "additional_information",
            "hobbies",
        ):
            if raw_key in raw:
                raw[raw_key], _ = replace_in(raw[raw_key], pattern, op["replace"])
        for parsed_key in ("work_experience", "education", "skills", "certifications"):
            if parsed_key in parsed:
                parsed[parsed_key], _ = replace_in(
                    parsed[parsed_key], pattern, op["replace"]
                )
        return
    kind = _record_kind(op_type)
    if kind is None:
        return
    shape, column = (
        (LEGACY_ROLE, "work_experience")
        if kind == "role"
        else (LEGACY_EDUCATION, "education")
    )
    columns[column], _ = _apply_record_op(
        _as_list(columns.get(column)), op, shape, kind
    )
    if isinstance(parsed.get(column), list):
        parsed[column], _ = _apply_record_op(parsed[column], op, shape, kind)


PREFERENCE_COLUMNS = (
    "preferred_roles",
    "preferred_locations",
    "employment_types",
    "remote_preference",
    "expected_salary",
    "notice_period",
    "willing_to_relocate",
)


def apply_to_preferences(values: dict[str, Any], op: dict[str, Any]) -> None:
    """Apply one operation to candidate_preferences column values in place."""
    op_type = op["type"]
    if op_type == "set_field":
        name, value = op["field"], op["value"]
        column = {
            "availability": "notice_period",
            "salary_expectation": "expected_salary",
            "remote_preference": "remote_preference",
            "willing_to_relocate": "willing_to_relocate",
        }.get(name)
        if column:
            values[column] = scalar_display(name, value)
        return
    if op_type in {"add_item", "remove_item"} and op["field"] in {
        "preferred_roles",
        "preferred_locations",
        "employment_types",
    }:
        name = op["field"]
        value = list_display(name, op["value"])
        current = _as_list(values.get(name))
        values[name] = (
            _list_add(current, name, value, lambda item: item)
            if op_type == "add_item"
            else _list_remove(current, name, value)
        )
        return
    if op_type == "replace_text" and "preferred_roles" in values:
        values["preferred_roles"], _ = replace_in(
            _as_list(values["preferred_roles"]),
            _replace_pattern(op["find"]),
            op["replace"],
        )


def replay(target: Any, overrides: list[Any], apply: Callable[[Any, dict], Any]) -> Any:
    """Re-apply every saved override, oldest first."""
    for op in overrides or []:
        if isinstance(op, dict) and op.get("type"):
            try:
                apply(target, op)
            except (KeyError, IndexError, TypeError, ValueError):
                continue
    return target


# ---------------------------------------------------------------------------
# The candidate-visible view and resolution of planned operations
# ---------------------------------------------------------------------------


def build_view(payload: dict[str, Any]) -> dict[str, Any]:
    """The profile as the candidate sees it, with ids and numbered lines."""
    experience = []
    for index, role in enumerate(_as_list(payload.get("experience"))):
        if not isinstance(role, dict):
            continue
        experience.append(
            {
                "id": f"exp-{index}",
                "title": PAYLOAD_ROLE.get(role, "title"),
                "company": PAYLOAD_ROLE.get(role, "company"),
                "start": PAYLOAD_ROLE.get(role, "start"),
                "end": PAYLOAD_ROLE.get(role, "end") or "present",
                "location": PAYLOAD_ROLE.get(role, "location"),
                "lines": [
                    {"line": number, "text": line}
                    for number, (_, line) in enumerate(
                        _parts_lines(_description_parts(role)), 1
                    )
                ],
            }
        )
    education = [
        {
            "id": f"edu-{index}",
            "degree": PAYLOAD_EDUCATION.get(item, "degree"),
            "institution": PAYLOAD_EDUCATION.get(item, "institution"),
            "year": PAYLOAD_EDUCATION.get(item, "year"),
        }
        for index, item in enumerate(_as_list(payload.get("education")))
        if isinstance(item, dict)
    ]
    view: dict[str, Any] = {
        "name": payload.get("name") or "",
        "headline": payload.get("headline") or "",
        "summary": payload.get("bio") or "",
        "location": payload.get("location") or "",
        "availability": payload.get("availability") or "",
        "salary_expectation": payload.get("salary_expectation") or "",
        "additional_information": payload.get("additional_information") or "",
        "remote_preference": payload.get("remote_preference") or "",
        "willing_to_relocate": payload.get("willing_to_relocate"),
        "skills": [_item_name(item) for item in _as_list(payload.get("keySkills"))],
        "certifications": [
            _item_name(item) for item in _as_list(payload.get("certifications"))
        ],
        "preferred_roles": [
            _item_name(item) for item in _as_list(payload.get("preferred_roles"))
        ],
        "preferred_locations": [
            _item_name(item) for item in _as_list(payload.get("preferred_locations"))
        ],
        "employment_types": [
            _item_name(item) for item in _as_list(payload.get("employment_types"))
        ],
        "hobbies": [_item_name(item) for item in _as_list(payload.get("hobbies"))],
        "experience": experience,
        "education": education,
    }
    return view


def role_target(role: dict, field: str, value: str = "") -> dict[str, str]:
    """Which role and which part of it a chat edit changed, for the highlight.

    A title or company edit names the role by its new value, since that is
    what the profile shows once the edit is saved.
    """
    return {
        "company": value if field == "company" else str(role.get("company") or ""),
        "title": value if field == "title" else str(role.get("title") or ""),
        "field": field,
    }


_VIEW_SECTIONS = {
    "experience": EXPERIENCE_SECTION,
    "education": EDUCATION_SECTION,
}


def replaced_sections(
    view: dict[str, Any], pattern: re.Pattern[str], replacement: str
) -> list[str]:
    """The sections a rename really changes, in profile order."""
    sections: list[str] = []
    for name, value in view.items():
        section = _VIEW_SECTIONS.get(name) or FIELD_SECTIONS.get(name)
        if not section or section in sections:
            continue
        _, count = replace_in(copy.deepcopy(value), pattern, replacement)
        if count:
            sections.append(section)
    return sections


@dataclass
class ResolvedCommand:
    op: dict[str, Any]
    change: dict[str, Any]


def _role_from_view(view: dict, role_id: Any) -> tuple[dict, dict]:
    for role in view["experience"]:
        if role["id"] == str(role_id):
            return role, {
                "company": role["company"],
                "title": role["title"],
                "start": role["start"],
            }
    raise CommandError("I couldn't find that role on your profile.")


def _education_from_view(view: dict, entry_id: Any) -> tuple[dict, dict]:
    for entry in view["education"]:
        if entry["id"] == str(entry_id):
            return entry, {
                "institution": entry["institution"],
                "degree": entry["degree"],
            }
    raise CommandError("I couldn't find that education entry on your profile.")


def _role_label(role: dict) -> str:
    title, company = role.get("title"), role.get("company")
    return " at ".join(part for part in (title, company) if part) or "that role"


def _line_number(role: dict, value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise CommandError(
            "Which line should I change? Please give the line number or its text."
        ) from error
    if not 1 <= number <= len(role["lines"]):
        count = len(role["lines"])
        raise CommandError(
            f"{_role_label(role)} has {count} line{'s' if count != 1 else ''}, "
            f"so there is no line {number}."
        )
    return number


def _required_text(value: Any, what: str) -> str:
    cleaned = text_value(value)
    if not cleaned:
        raise CommandError(f"What should the new {what} say?")
    return cleaned


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def resolve(planned: dict[str, Any], view: dict[str, Any]) -> ResolvedCommand:
    """Turn one planned operation (view ids, line numbers) into a stored op.

    Stored ops name records by identity (company/title, institution/degree)
    and lines by text, so they still apply after the writer reorders things.
    Raises ``CommandError`` with a candidate-facing reason.
    """
    op_type = str(planned.get("op") or planned.get("type") or "")
    base = {"id": uuid.uuid4().hex, "at": _now()}

    if op_type == "set_field":
        name = str(planned.get("field") or "")
        if name not in SCALAR_FIELDS:
            raise CommandError("That part of the profile can't be edited from chat.")
        raw_value = planned.get("value")
        value: Any = (
            yes_no(raw_value)
            if name == "willing_to_relocate"
            else text_value(raw_value, 5000)
        )
        if name == "remote_preference":
            value = work_mode_label(value)
        before = view.get(name)
        return ResolvedCommand(
            {
                **base,
                "type": "set_field",
                "field": name,
                "value": value,
                "before": before,
            },
            {
                "section": FIELD_SECTIONS[name],
                "label": FIELD_LABELS[name],
                "before": before,
                "after": value,
                "highlight": value if isinstance(value, str) else None,
            },
        )

    if op_type in {"add_item", "remove_item"}:
        name = str(planned.get("field") or "")
        if name not in LIST_FIELDS:
            raise CommandError("That list can't be edited from chat.")
        value = _required_text(
            planned.get("value"), FIELD_LABELS.get(name, "item").lower()
        )
        if name == "employment_types":
            if not employment_enum(value):
                raise CommandError(
                    "Employment type must be full-time, part-time, contract, "
                    "freelance or internship."
                )
            value = employment_label(value)
        existing = view.get(name) or []
        present = any(
            _list_key(name, item) == _list_key(name, value) for item in existing
        )
        if op_type == "remove_item":
            matches = [
                item
                for item in existing
                if _list_key(name, item) == _list_key(name, value)
            ]
            if not matches:
                listed = ", ".join(existing) or "nothing yet"
                raise CommandError(
                    f'I don\'t see "{value}" in your '
                    f"{FIELD_LABELS[name].lower()}. You have: {listed}."
                )
            value = matches[0]
        return ResolvedCommand(
            {**base, "type": op_type, "field": name, "value": value},
            {
                "section": FIELD_SECTIONS[name],
                "label": FIELD_LABELS[name],
                "before": value if op_type == "remove_item" else None,
                "after": value if op_type == "add_item" else None,
                "highlight": value if op_type == "add_item" else None,
                "unchanged": op_type == "add_item" and present,
            },
        )

    if op_type == "replace_text":
        find = _required_text(planned.get("find"), "text to find")
        replacement = text_value(planned.get("replace"))
        if key(find) == key(replacement):
            raise CommandError("The old and new text are the same.")
        pattern = _replace_pattern(find)
        _, count = replace_in(view, pattern, replacement)
        if count == 0:
            raise CommandError(f'I couldn\'t find "{find}" anywhere on your profile.')
        return ResolvedCommand(
            {**base, "type": "replace_text", "find": find, "replace": replacement},
            {
                "section": None,
                "sections": replaced_sections(view, pattern, replacement),
                "label": "Everywhere on your profile",
                "before": find,
                "after": replacement,
                "count": count,
                "highlight": replacement or None,
                "match": "substring",
            },
        )

    if op_type == "set_role_field":
        role, ref = _role_from_view(view, planned.get("role_id"))
        name = str(planned.get("field") or "")
        if name not in ROLE_FIELDS:
            raise CommandError(
                "A role has a title, company, start date, end date and location."
            )
        value = text_value(planned.get("value"), 300)
        if name in {"title", "company"} and not value:
            raise CommandError(f"A role needs a {name}.")
        return ResolvedCommand(
            {
                **base,
                "type": "set_role_field",
                "role": ref,
                "field": name,
                "value": value,
                "before": role.get(name) or "",
            },
            {
                "section": EXPERIENCE_SECTION,
                "label": f"{_role_label(role)} · {name.replace('_', ' ')}",
                "before": role.get(name),
                "after": value,
                # Dates are shown formatted ("Jun 2021"), so the raw value
                # would match nothing; the target points at the field itself.
                "highlight": None if name in {"start", "end"} else value,
                "match": "substring",
                "target": role_target(role, name, value),
            },
        )

    if op_type == "set_line":
        role, ref = _role_from_view(view, planned.get("role_id"))
        number = _line_number(role, planned.get("line"))
        new_text = _required_text(planned.get("text"), "line")
        old = role["lines"][number - 1]["text"]
        return ResolvedCommand(
            {
                **base,
                "type": "set_line",
                "role": ref,
                "index": number - 1,
                "old": old,
                "text": new_text,
            },
            {
                "section": EXPERIENCE_SECTION,
                "label": f"{_role_label(role)} · line {number}",
                "before": old,
                "after": new_text,
                "highlight": new_text,
                "target": role_target(role, "line"),
            },
        )

    if op_type == "add_line":
        role, ref = _role_from_view(view, planned.get("role_id"))
        new_text = _required_text(planned.get("text"), "line")
        after = planned.get("after_line")
        position = None
        if after not in (None, "") and str(after).strip() != "0":
            position = _line_number(role, after)
        elif after is not None and str(after).strip() == "0":
            position = 0
        return ResolvedCommand(
            {
                **base,
                "type": "add_line",
                "role": ref,
                "position": position,
                "text": new_text,
            },
            {
                "section": EXPERIENCE_SECTION,
                "label": f"{_role_label(role)} · new line",
                "before": None,
                "after": new_text,
                "highlight": new_text,
                "target": role_target(role, "line"),
            },
        )

    if op_type == "remove_line":
        role, ref = _role_from_view(view, planned.get("role_id"))
        number = _line_number(role, planned.get("line"))
        old = role["lines"][number - 1]["text"]
        return ResolvedCommand(
            {
                **base,
                "type": "remove_line",
                "role": ref,
                "text": old,
                "index": number - 1,
            },
            {
                "section": EXPERIENCE_SECTION,
                "label": f"{_role_label(role)} · line {number} removed",
                "before": old,
                "after": None,
            },
        )

    if op_type == "add_role":
        value = _as_dict(planned.get("value"))
        role = {
            "title": text_value(value.get("title"), 300),
            "company": text_value(value.get("company"), 300),
            "start": text_value(value.get("start"), 40),
            "end": text_value(value.get("end"), 40),
            "location": text_value(value.get("location"), 300),
            "lines": [
                text_value(line)
                for line in _as_list(value.get("lines"))
                if text_value(line)
            ],
        }
        if not role["title"] or not role["company"]:
            raise CommandError(
                "To add a role I need at least the job title and the company."
            )
        return ResolvedCommand(
            {**base, "type": "add_role", "value": role},
            {
                "section": EXPERIENCE_SECTION,
                "label": "New role",
                "before": None,
                "after": _role_label(role),
                "highlight": role["company"],
                "match": "substring",
            },
        )

    if op_type == "remove_role":
        role, ref = _role_from_view(view, planned.get("role_id"))
        return ResolvedCommand(
            {
                **base,
                "type": "remove_role",
                "role": ref,
                "snapshot": {
                    "title": role.get("title") or "",
                    "company": role.get("company") or "",
                    "start": role.get("start") or "",
                    "end": role.get("end") or "",
                    "location": role.get("location") or "",
                    "lines": [line["text"] for line in role.get("lines") or []],
                },
            },
            {
                "section": EXPERIENCE_SECTION,
                "label": "Role removed",
                "before": _role_label(role),
                "after": None,
            },
        )

    if op_type == "set_education_field":
        entry, ref = _education_from_view(view, planned.get("education_id"))
        name = str(planned.get("field") or "")
        if name not in EDUCATION_FIELDS:
            raise CommandError("An education entry has a degree, institution and year.")
        value = text_value(planned.get("value"), 300)
        return ResolvedCommand(
            {
                **base,
                "type": "set_education_field",
                "entry": ref,
                "field": name,
                "value": value,
                "before": entry.get(name) or "",
            },
            {
                "section": EDUCATION_SECTION,
                "label": f"{entry.get('degree') or entry.get('institution')} · {name}",
                "before": entry.get(name),
                "after": value,
                "highlight": value,
                "match": "substring",
            },
        )

    if op_type == "add_education":
        value = _as_dict(planned.get("value"))
        entry = {
            "degree": text_value(value.get("degree"), 300),
            "institution": text_value(value.get("institution"), 300),
            "year": text_value(value.get("year"), 40),
        }
        if not entry["degree"] and not entry["institution"]:
            raise CommandError("To add education I need the degree or the institution.")
        return ResolvedCommand(
            {**base, "type": "add_education", "value": entry},
            {
                "section": EDUCATION_SECTION,
                "label": "New education",
                "before": None,
                "after": " · ".join(
                    part for part in (entry["degree"], entry["institution"]) if part
                ),
                "highlight": entry["degree"] or entry["institution"],
                "match": "substring",
            },
        )

    if op_type == "remove_education":
        entry, ref = _education_from_view(view, planned.get("education_id"))
        return ResolvedCommand(
            {
                **base,
                "type": "remove_education",
                "entry": ref,
                "snapshot": {
                    "degree": entry.get("degree") or "",
                    "institution": entry.get("institution") or "",
                    "year": entry.get("year") or "",
                },
            },
            {
                "section": EDUCATION_SECTION,
                "label": "Education removed",
                "before": " · ".join(
                    part
                    for part in (entry.get("degree"), entry.get("institution"))
                    if part
                ),
                "after": None,
            },
        )

    raise CommandError("I couldn't work out which change to make.")


def check_allowed(op: dict[str, Any]) -> None:
    """Refuse personal data the profile never stores, even on request."""
    if op["type"] in {"remove_item", "remove_line", "remove_role", "remove_education"}:
        return
    values = {
        item_key: item
        for item_key, item in op.items()
        if item_key
        not in {"id", "at", "role", "entry", "old", "find", "before", "snapshot"}
    }
    if contains_sensitive_data(values):
        raise CommandError(
            "I can't add that to your profile. Pontis profiles never include contact "
            "details or personal information such as age, date of birth, marital "
            "status, religion, caste or health. Employers don't need it to match you."
        )


def merge_overrides(
    existing: list[Any], new_ops: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Append ``new_ops``, dropping older overrides they supersede.

    Older overrides are rebased onto renames, so an edit of a line in
    "Viral Bug" still finds its role once the company is called "Pontis".
    """
    kept = [op for op in existing or [] if isinstance(op, dict) and op.get("type")]
    for op in new_ops:
        unchanged: list[dict[str, Any]] = []
        rebased: list[dict[str, Any]] = []
        for old in kept:
            if _supersedes(op, old):
                continue
            moved = _rebase(old, op)
            # A rebased op describes the state after ``op``, so it must
            # replay after it (e.g. onto a store a resume upload reverted).
            (rebased if moved != old else unchanged).append(moved)
        kept = [*unchanged, op, *rebased]
    return kept[-MAX_OVERRIDES:]


def _rebase(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Rewrite ``old`` as if it had been issued after ``new``."""
    if new["type"] == "replace_text":
        pattern = _replace_pattern(new["find"])
        rebased: dict[str, Any] = {}
        for item_key, item in old.items():
            if item_key in {"type", "id", "at", "field", "find", "changed"}:
                rebased[item_key] = item
            else:
                rebased[item_key], _ = replace_in(item, pattern, new["replace"])
        return rebased
    for ref_key, op_type in (
        ("role", "set_role_field"),
        ("entry", "set_education_field"),
    ):
        if (
            new["type"] == op_type
            and isinstance(old.get(ref_key), dict)
            and new["field"] in old[ref_key]
            and _same_ref(old[ref_key], new[ref_key])
        ):
            return {**old, ref_key: {**old[ref_key], new["field"]: new["value"]}}
    return old


def _same_ref(left: Any, right: Any) -> bool:
    left, right = _as_dict(left), _as_dict(right)
    names = (
        ("company", "title")
        if "company" in left or "company" in right
        else ("institution", "degree")
    )
    return all(key(left.get(name)) == key(right.get(name)) for name in names)


def _supersedes(new: dict[str, Any], old: dict[str, Any]) -> bool:
    new_type, old_type = new["type"], old.get("type")
    if new_type == "set_field":
        return old_type == "set_field" and old.get("field") == new["field"]
    if new_type in {"add_item", "remove_item"}:
        return (
            old_type in {"add_item", "remove_item"}
            and old.get("field") == new["field"]
            and _list_key(new["field"], old.get("value"))
            == _list_key(new["field"], new["value"])
        )
    if new_type == "replace_text":
        return old_type == "replace_text" and key(old.get("find")) == key(new["find"])
    if new_type in {"set_line", "remove_line"}:
        removed_text = key(
            new.get("old") if new_type == "set_line" else new.get("text")
        )
        return (
            old_type in {"set_line", "add_line"}
            and _same_ref(old.get("role"), new["role"])
            and key(old.get("text")) == removed_text
        )
    if new_type == "set_role_field":
        return (
            old_type == "set_role_field"
            and old.get("field") == new["field"]
            and _same_ref(old.get("role"), new["role"])
        )
    if new_type in {"add_role", "remove_role"}:
        ref = new.get("role") or {
            "company": new["value"].get("company"),
            "title": new["value"].get("title"),
        }
        old_ref = old.get("role") or {
            "company": _as_dict(old.get("value")).get("company"),
            "title": _as_dict(old.get("value")).get("title"),
        }
        return old_type in {"add_role", "remove_role"} and _same_ref(old_ref, ref)
    if new_type == "set_education_field":
        return (
            old_type == "set_education_field"
            and old.get("field") == new["field"]
            and _same_ref(old.get("entry"), new["entry"])
        )
    if new_type in {"add_education", "remove_education"}:
        ref = new.get("entry") or {
            "institution": new["value"].get("institution"),
            "degree": new["value"].get("degree"),
        }
        old_ref = old.get("entry") or {
            "institution": _as_dict(old.get("value")).get("institution"),
            "degree": _as_dict(old.get("value")).get("degree"),
        }
        return old_type in {"add_education", "remove_education"} and _same_ref(
            old_ref, ref
        )
    return False


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------

_ROLE_OPS = {
    "set_role_field",
    "set_line",
    "add_line",
    "remove_line",
    "add_role",
    "remove_role",
}
_EDUCATION_OPS = {"set_education_field", "add_education", "remove_education"}


def _education_label(entry: dict) -> str:
    return (
        " · ".join(
            part for part in (entry.get("degree"), entry.get("institution")) if part
        )
        or "that education entry"
    )


def edit_section(op: dict[str, Any]) -> str | None:
    """The dashboard section an override changes (None: anywhere)."""
    op_type = op.get("type")
    if op_type in _ROLE_OPS:
        return EXPERIENCE_SECTION
    if op_type in _EDUCATION_OPS:
        return EDUCATION_SECTION
    if op_type in {"set_field", "add_item", "remove_item"}:
        return FIELD_SECTIONS.get(str(op.get("field")))
    return None


def describe_op(op: dict[str, Any]) -> dict[str, Any]:
    """A saved override as the candidate would recognise it: label, before, after."""
    op_type = op.get("type")
    field_name = str(op.get("field") or "")
    if op_type == "set_field":
        return {
            "label": FIELD_LABELS.get(field_name, field_name),
            "before": op.get("before"),
            "after": op.get("value"),
        }
    if op_type in {"add_item", "remove_item"}:
        label = FIELD_LABELS.get(field_name, field_name)
        added = op_type == "add_item"
        return {
            "label": f"{label} · {'added' if added else 'removed'}",
            "before": None if added else op.get("value"),
            "after": op.get("value") if added else None,
        }
    if op_type in {"replace_text", "restore_text"}:
        return {
            "label": "Everywhere on your profile",
            "before": op.get("find"),
            "after": op.get("replace"),
        }
    if op_type in _ROLE_OPS:
        ref = _as_dict(op.get("role"))
        if op_type == "set_role_field":
            current = {**ref, field_name: op.get("value")}
            return {
                "label": f"{_role_label(current)} · {field_name}",
                "before": op.get("before"),
                "after": op.get("value"),
            }
        if op_type == "add_role":
            return {
                "label": "Role added",
                "before": None,
                "after": _role_label(_as_dict(op.get("value"))),
            }
        if op_type == "remove_role":
            return {"label": "Role removed", "before": _role_label(ref), "after": None}
        before = {
            "set_line": op.get("old"),
            "remove_line": op.get("text"),
        }.get(str(op_type))
        after = op.get("text") if op_type in {"set_line", "add_line"} else None
        verb = {"set_line": "line", "add_line": "line added"}.get(
            str(op_type), "line removed"
        )
        return {
            "label": f"{_role_label(ref)} · {verb}",
            "before": before,
            "after": after,
        }
    if op_type in _EDUCATION_OPS:
        ref = _as_dict(op.get("entry"))
        if op_type == "set_education_field":
            current = {**ref, field_name: op.get("value")}
            return {
                "label": f"{_education_label(current)} · {field_name}",
                "before": op.get("before"),
                "after": op.get("value"),
            }
        if op_type == "add_education":
            return {
                "label": "Education added",
                "before": None,
                "after": _education_label(_as_dict(op.get("value"))),
            }
        return {
            "label": "Education removed",
            "before": _education_label(ref),
            "after": None,
        }
    return {"label": "Profile edit", "before": None, "after": None}


def inverse_ops(op: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Operations that put back what ``op`` replaced, or None if unknown.

    Edits saved before undo existed did not record what they replaced; for
    those (and for a text deletion) this returns None and the caller rebuilds
    the part from the candidate's resume, voice call and chat instead.
    """
    op_type = op.get("type")
    field_name = op.get("field")
    if op_type == "set_field":
        if "before" not in op:
            return None
        before = op.get("before")
        if field_name == "willing_to_relocate":
            if before is None:
                return None
            return [{"type": "set_field", "field": field_name, "value": bool(before)}]
        return [
            {
                "type": "set_field",
                "field": field_name,
                "value": text_value(before, 5000),
            }
        ]
    if op_type == "add_item":
        return [{"type": "remove_item", "field": field_name, "value": op.get("value")}]
    if op_type == "remove_item":
        return [{"type": "add_item", "field": field_name, "value": op.get("value")}]
    if op_type == "replace_text":
        if not text_value(op.get("replace")):
            return None
        return [restore_op(op)]
    if op_type in {"set_role_field", "set_education_field"}:
        ref_key = "role" if op_type == "set_role_field" else "entry"
        before = text_value(op.get("before"), 300)
        if "before" not in op or (field_name in {"title", "company"} and not before):
            return None
        ref = {**_as_dict(op.get(ref_key)), field_name: op.get("value")}
        return [{"type": op_type, ref_key: ref, "field": field_name, "value": before}]
    if op_type == "set_line":
        return [
            {
                "type": "set_line",
                "role": op.get("role"),
                "index": op.get("index", -1),
                "old": op.get("text"),
                "text": op.get("old"),
            }
        ]
    if op_type == "add_line":
        return [{"type": "remove_line", "role": op.get("role"), "text": op.get("text")}]
    if op_type == "remove_line":
        return [
            {
                "type": "add_line",
                "role": op.get("role"),
                "position": op.get("index"),
                "text": op.get("text"),
            }
        ]
    if op_type == "add_role":
        value = _as_dict(op.get("value"))
        return [
            {
                "type": "remove_role",
                "role": {
                    "company": value.get("company"),
                    "title": value.get("title"),
                    "start": value.get("start"),
                },
            }
        ]
    if op_type == "remove_role":
        snapshot = _as_dict(op.get("snapshot"))
        return [{"type": "add_role", "value": snapshot}] if snapshot else None
    if op_type == "add_education":
        value = _as_dict(op.get("value"))
        return [
            {
                "type": "remove_education",
                "entry": {
                    "institution": value.get("institution"),
                    "degree": value.get("degree"),
                },
            }
        ]
    if op_type == "remove_education":
        snapshot = _as_dict(op.get("snapshot"))
        return [{"type": "add_education", "value": snapshot}] if snapshot else None
    return None


def restore_op(rename: dict[str, Any]) -> dict[str, Any]:
    """The operation that reverts ``rename`` exactly, where it recorded how.

    It puts back only the text the rename changed. Text that already said the
    new value before the rename stays as it is; text the rename did not
    record (a later writer run) falls back to a plain replacement.
    """
    return {
        "type": "restore_text",
        "find": rename["replace"],
        "replace": rename.get("find"),
        "changed": rename.get("changed") or [],
        "reverts": rename.get("id"),
    }


def reverted_rename(overrides: list[Any], op: dict[str, Any]) -> dict[str, Any] | None:
    """The saved rename that ``op`` exactly reverses ("X -> Y", then "Y -> X")."""
    if op.get("type") != "replace_text":
        return None
    for saved in reversed(overrides or []):
        if (
            isinstance(saved, dict)
            and saved.get("type") == "replace_text"
            and saved.get("id")
            and not saved.get("undo_of")
            and key(saved.get("replace")) == key(op.get("find"))
            and key(saved.get("find")) == key(op.get("replace"))
        ):
            return saved
    return None


def drop_reverted(overrides: list[Any], rename: dict[str, Any]) -> list[Any]:
    """Remove a reverted rename and move the edits saved after it back.

    Edits saved after the rename name records by the renamed text (or were
    rebased onto it), so they are rebased onto the original text.
    """
    index = next(
        (
            position
            for position, saved in enumerate(overrides)
            if isinstance(saved, dict) and saved.get("id") == rename.get("id")
        ),
        None,
    )
    if index is None:
        return list(overrides)
    back = {
        "type": "replace_text",
        "find": rename["replace"],
        "replace": rename["find"],
    }
    later = [
        _rebase(saved, back) if isinstance(saved, dict) and saved.get("type") else saved
        for saved in overrides[index + 1 :]
    ]
    return [*overrides[:index], *later]


def undo_options(overrides: list[Any], limit: int = 12) -> list[dict[str, Any]]:
    """The candidate's chat edits that can be undone, newest first."""
    options = []
    for op in reversed(overrides or []):
        if not isinstance(op, dict) or not op.get("type") or op.get("undo_of"):
            continue
        if not op.get("id"):
            continue
        described = describe_op(op)
        options.append(
            {
                "id": op["id"],
                "at": op.get("at"),
                "section": edit_section(op),
                **described,
                "exact": inverse_ops(op) is not None,
            }
        )
        if len(options) >= limit:
            break
    return options
