"""Search notes: what the candidate asked Eve to leave out of their matches.

When the candidate tells Eve what is wrong with their matches ("they're all
too junior", "no jobs at TCS", "I don't want Java roles"), she keeps it as a
search note in ``raw_data.search_notes``. A note lasts until the candidate
asks for it back; every matching refresh leaves out the jobs it blocks.

Kinds:

* ``avoid_company``: jobs at this company (by name).
* ``avoid_keyword``: jobs whose title or required skills name this word.
* ``avoid_industry``: jobs in this industry.
* ``level``: ``more_senior`` leaves out junior roles, ``more_junior`` senior
  ones. There is at most one.

This module is pure: no database, so the matcher can import it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

NOTES_KEY = "search_notes"
KINDS = ("avoid_company", "avoid_keyword", "avoid_industry", "level")
LEVELS = ("more_senior", "more_junior")
MAX_NOTES = 12
MAX_VALUE_CHARS = 60

# A job asked for "more senior" leaves out titles with these words, and jobs
# open to people with at least this many fewer years than the candidate.
_JUNIOR_TITLE = re.compile(
    r"\b(?:junior|jr|intern|internship|trainee|fresher|freshers|entry[- ]level"
    r"|graduate|apprentice)\b",
    re.I,
)
_SENIOR_TITLE = re.compile(
    r"\b(?:senior|sr|lead|principal|staff|head|director|architect|vp)\b", re.I
)
JUNIOR_GAP_YEARS = 2.0


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())[:MAX_VALUE_CHARS].strip(" .,;")


def normalize(value: Any) -> list[dict[str, str]]:
    """Valid notes only, without duplicates; the last level wins."""
    notes: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in KINDS:
            continue
        kind, text_value = item["kind"], _clean(item.get("value"))
        if not text_value or (kind == "level" and text_value not in LEVELS):
            continue
        if kind == "level":
            notes = [note for note in notes if note["kind"] != "level"]
            seen = {key for key in seen if key[0] != "level"}
        key = (kind, text_value.casefold())
        if key in seen:
            continue
        seen.add(key)
        note = {"kind": kind, "value": text_value}
        if item.get("added_at"):
            note["added_at"] = str(item["added_at"])
        notes.append(note)
    return notes[-MAX_NOTES:]


def from_raw(raw: Any) -> list[dict[str, str]]:
    return normalize(raw.get(NOTES_KEY) if isinstance(raw, dict) else None)


def label(note: dict[str, str]) -> str:
    """What the note leaves out, in words: 'jobs at TCS', 'junior roles'."""
    kind, value = note["kind"], note["value"]
    if kind == "avoid_company":
        return f"jobs at {value}"
    if kind == "avoid_keyword":
        return f"roles mentioning {value}"
    if kind == "avoid_industry":
        return f"the {value} industry"
    return "junior roles" if value == "more_senior" else "senior roles"


def merge(
    current: list[dict[str, str]], added: list[dict[str, str]]
) -> list[dict[str, str]]:
    return normalize([*current, *added])


def _word(value: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w+#.]){re.escape(value)}(?![\w+#])", re.I)


def _skill_names(value: Any) -> list[str]:
    names: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict):
            item = item.get("name") or item.get("skill") or ""
        if str(item or "").strip():
            names.append(str(item))
    return names


def blocked_by(
    notes: Any,
    job: dict[str, Any],
    candidate_years: float | None,
    experience_bounds: Callable[[dict[str, Any]], tuple[float | None, float | None]]
    | None = None,
) -> list[str]:
    """The kinds of notes that leave this job out; [] keeps it.

    ``experience_bounds(job)`` gives the job's (min, max) years when known.
    """
    reasons: list[str] = []
    title = str(job.get("title") or "")
    for note in normalize(notes):
        kind, value = note["kind"], note["value"]
        if kind == "avoid_company":
            hit = bool(_word(value).search(str(job.get("company_name") or "")))
        elif kind == "avoid_industry":
            hit = bool(_word(value).search(str(job.get("industry") or "")))
        elif kind == "avoid_keyword":
            pattern = _word(value)
            hit = bool(pattern.search(title)) or any(
                pattern.fullmatch(name.strip())
                for name in _skill_names(job.get("skills_required"))
            )
        else:
            low, high = experience_bounds(job) if experience_bounds else (None, None)
            if value == "more_senior":
                hit = bool(_JUNIOR_TITLE.search(title)) or (
                    candidate_years is not None
                    and low is not None
                    and low < candidate_years - JUNIOR_GAP_YEARS
                    and (high is None or high < candidate_years)
                )
            else:
                hit = bool(_SENIOR_TITLE.search(title)) or (
                    candidate_years is not None
                    and low is not None
                    and low > candidate_years
                )
        if hit:
            reasons.append(kind)
    return reasons


_RESTORE = re.compile(
    r"\b(?:again|back|stop (?:leaving|hiding|excluding|skipping|removing)"
    r"|don'?t (?:leave|hide|exclude|skip|remove)|no longer (?:leave|hide|exclude)"
    r"|include|allow|bring)\b",
    re.I,
)
# "I don't want Java roles again" asks to keep leaving them out.
_NEGATIVE = re.compile(
    r"\b(?:don'?t want|do not want|no more|never|avoid|hate|not interested"
    r"|leave out|exclude|hide|remove|skip)\b",
    re.I,
)
_STOP_LEAVING_OUT = re.compile(
    r"\b(?:stop (?:leaving|hiding|excluding|skipping|removing)"
    r"|don'?t (?:leave|hide|exclude|skip|remove)|no longer (?:leave|hide|exclude))\b",
    re.I,
)
_CLEAR_ALL = re.compile(
    r"\b(?:clear|remove|reset|undo|drop|delete)\b[^.?!]{0,30}"
    r"\b(?:search notes|exclusions|filters|restrictions|leave[- ]outs"
    r"|everything you(?:'?re| are) leaving out)\b",
    re.I,
)


def to_restore(message: str, notes: list[dict[str, str]]) -> list[dict[str, str]]:
    """The notes this message asks to take back ([] if none)."""
    text_value = message or ""
    if not notes:
        return []
    if _CLEAR_ALL.search(text_value):
        return list(notes)
    if not _RESTORE.search(text_value):
        return []
    if _NEGATIVE.search(text_value) and not _STOP_LEAVING_OUT.search(text_value):
        return []
    restored = []
    for note in notes:
        if note["kind"] == "level":
            word = "junior" if note["value"] == "more_senior" else "senior"
            hit = bool(re.search(rf"\b{word}\b", text_value, re.I))
        else:
            hit = bool(_word(note["value"]).search(text_value))
        if hit:
            restored.append(note)
    return restored
