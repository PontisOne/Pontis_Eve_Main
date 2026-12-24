"""Keeps private matters off the profile, whatever the profile writer returns.

The writer is told never to write why someone had a gap or will not move, but
it once saved "not willing to relocate because their mother is in Pune" in the
text recruiters' searches run on. The plain part of such a line stays, the
private reason goes. Words the resume itself uses are the person's work (a
maternity nurse, a teacher who meets parents) and are left alone.
"""

from __future__ import annotations

import re
from typing import Any

from app.profile.story_review import MEDICAL, PRIVATE_MATTER

_CARE = re.compile(r"\bcaregiv\w*|\bfamily (?:care|illness|member|matter)\w*", re.I)
# Where a sentence turns to the reason; what stands before it may stay.
_TURN = re.compile(
    r"[\s,;:(-]+(?:because|since|as|due to|owing to|so that|so (?:he|she|they)|"
    r"to (?:care|look|support|be)|for|after|while|when|where|who|stating|citing|"
    r"given|and|but|with|near|based on)\b",
    re.I,
)
MIN_WORDS_KEPT = 3


class PrivateWords:
    """Finds what is private in a text, given the resume and what was said."""

    def __init__(self, resume: str, spoken: list[str]) -> None:
        self.resume = resume.lower()
        # "Cancer" is private when they said it of their mother, not when it
        # is the ward they work on.
        self.medical = {
            match.group().lower()
            for line in spoken
            if PRIVATE_MATTER.search(line)
            for match in MEDICAL.finditer(line)
        }

    def first(self, value: str) -> int | None:
        """Where the first private word starts, or None."""
        starts = [
            match.start()
            for pattern in (PRIVATE_MATTER, _CARE)
            for match in pattern.finditer(value)
            if match.group().lower() not in self.resume
        ]
        starts += [
            match.start()
            for match in MEDICAL.finditer(value)
            if match.group().lower() in self.medical
            and match.group().lower() not in self.resume
        ]
        return min(starts, default=None)

    def without(self, value: str) -> str:
        """The text without its private parts; "" when nothing else is left."""
        if self.first(value) is None:
            return value
        kept = []
        for sentence in re.split(r"(?<=[.!?])\s+", value.strip()):
            start = self.first(sentence)
            if start is None:
                kept.append(sentence)
                continue
            turns = [turn.start() for turn in _TURN.finditer(sentence[:start])]
            plain = sentence[: turns[-1]].rstrip(" ,;:(-") if turns else ""
            if len(plain.split()) >= MIN_WORDS_KEPT:
                kept.append(f"{plain}.")
        return " ".join(kept)


def _clean_lines(lines: Any, words: PrivateWords, key: str | None = None) -> Any:
    if not isinstance(lines, list):
        return lines
    kept = []
    for line in lines:
        value = line.get(key) if key and isinstance(line, dict) else line
        if not isinstance(value, str):
            kept.append(line)
            continue
        plain = words.without(value)
        if plain:
            kept.append({**line, key: plain} if key else plain)
    return kept


def scrub_profile(writer: dict[str, Any], resume: str, spoken: list[str]) -> None:
    """Take private matters out of everything the writer wrote, in place."""
    words = PrivateWords(resume, spoken)
    writer["semantic_documents"] = _clean_lines(
        writer.get("semantic_documents"), words, "text"
    )
    writer["change_summary"] = _clean_lines(writer.get("change_summary"), words)
    writer["to_confirm"] = [
        item
        for item in writer.get("to_confirm") or []
        if words.first(f"{item.get('ask')} {item.get('why')}") is None
    ]
    display = writer.get("display") or {}
    display["highlights"] = _clean_lines(display.get("highlights"), words)
    if isinstance(display.get("summary"), str):
        display["summary"] = words.without(display["summary"])
    for role in display.get("experience") or []:
        role["bullets"] = _clean_lines(role.get("bullets"), words, "text")
        if isinstance(role.get("scope"), str):
            role["scope"] = words.without(role["scope"]) or None
    filters = writer.get("filters") or {}
    for key in ("search_context", "availability_text"):
        if isinstance(filters.get(key), str):
            filters[key] = words.without(filters[key]) or None
