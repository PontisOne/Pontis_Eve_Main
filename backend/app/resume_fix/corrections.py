"""How a person reads a correction to a resume.

"It's not viralbug, it's viral bug": the candidate means the resume's
VIRALBUG, and a person would write VIRAL BUG, in the resume's own capitals,
without being told. These helpers read such corrections, keep the resume's
style, and say where a word sits on the resume when Eve has to ask which one
the candidate means.
"""

from __future__ import annotations

import re
from typing import Any

# The candidate talks about capitals: their own casing is then the point.
_CASE_WORDS = re.compile(
    r"\b(?:capital\w*|caps|upper\s*-?case|lower\s*-?case|small letters?|"
    r"case|uncapitali[sz]\w*)\b",
    re.IGNORECASE,
)
_LINK_LIKE = re.compile(r"[@/\\]|www\.|https?:|\.(?:com|in|io|org|net|app)\b", re.I)


def talks_about_case(message: str | None) -> bool:
    return bool(_CASE_WORDS.search(message or ""))


def match_style(original: str, content: str, message: str | None) -> str:
    """``content`` in the capitals ``original`` uses on the resume.

    Only for a replacement typed all in lowercase, as people type in chat:
    "viral bug" for VIRALBUG becomes VIRAL BUG, "senior backend" for
    "Backend" becomes "Senior Backend". A replacement with capitals of its
    own, a pure change of capitals, links and emails are left as they are.
    """
    if not content or content != content.lower() or not re.search(r"[a-z]", content):
        return content
    if talks_about_case(message) or _LINK_LIKE.search(content):
        return content
    if content.casefold() == original.casefold():
        return content  # changing only the capitals is what they asked for
    letters = [char for char in original if char.isalpha()]
    if not letters or original == original.lower():
        return content
    if len(letters) > 1 and all(char.isupper() for char in letters):
        return content.upper()
    words = [word for word in original.split() if word[:1].isalpha()]
    if len(words) > 1 and all(word[0].isupper() for word in words):
        return " ".join(word[:1].upper() + word[1:] for word in content.split())
    if original[:1].isupper():
        return content[:1].upper() + content[1:]
    return content


# "That is not viralbug, that is viral bug", "it's VIRAL BUG not VIRALBUG",
# "viralbug should be viral bug", "change viralbug to viral bug".
_IT = r"(?:it'?s|its|it\s+is|that'?s|that\s+is|this\s+is|the\s+word\s+is)"
_PIECE = r"[\"'“‘]?(?P<{name}>[^,;!?\"“”]+?)[\"'”’]?"
_OLD, _NEW = _PIECE.format(name="old"), _PIECE.format(name="new")
_END = r"\s*[.!]*\s*$"
_CORRECTION_PATTERNS = (
    re.compile(
        rf"^\s*(?:no,?\s*)?(?:{_IT}\s+)?not\s+{_OLD}\s*[,;.-]?\s*"
        rf"(?:but\s+(?:{_IT}\s+)?|(?:and\s+)?(?:{_IT}|it\s+should\s+be|should\s+be)\s+)"
        rf"{_NEW}{_END}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^\s*(?:no,?\s*)?{_IT}\s+{_NEW}\s*,?\s*(?:and\s+)?not\s+{_OLD}{_END}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^\s*{_OLD}\s+(?:should\s+be|must\s+be|is\s+supposed\s+to\s+be|"
        rf"is\s+actually|is\s+spelled)\s+{_NEW}{_END}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^\s*(?:please\s+)?(?:change|replace|rename|correct|fix|update)\s+{_OLD}"
        rf"\s+(?:to|with|as|into)\s+{_NEW}{_END}",
        re.IGNORECASE,
    ),
)
# "should be two words", "should be in capitals": a description, not wording.
_DESCRIBES = re.compile(
    r"\b(?:words?|letters?|capital\w*|caps|lower\s*case|upper\s*case|"
    r"spelled|spelling|separate|split|joined|hyphen\w*|space)\b",
    re.IGNORECASE,
)


def parse_correction(message: str | None) -> tuple[str, str] | None:
    """The (old, new) wording a correction message spells out, if it does."""
    text = re.sub(r"\s+", " ", str(message or "")).strip()
    if not text or len(text) > 200:
        return None
    for pattern in _CORRECTION_PATTERNS:
        found = pattern.match(text)
        if not found:
            continue
        old = found.group("old").strip(" \"'“”‘’")
        new = found.group("new").strip(" \"'“”‘’")
        if not old or not new or old.casefold() == new.casefold() and old == new:
            continue
        if _DESCRIBES.search(new) or re.match(r"^(?:my|the|your)\b", old, re.I):
            continue
        return old, new
    return None


# Words that name a part of the resume, by section.
SECTION_WORDS = {
    "header": {"header", "contact", "top", "name", "email", "phone", "location"},
    "summary": {"summary", "about", "bio", "profile", "intro", "objective"},
    "skills": {"skill", "skills", "stack", "tools", "technologies"},
    "work_experience": {
        "experience",
        "job",
        "jobs",
        "role",
        "roles",
        "work",
        "company",
        "position",
        "employment",
        "internship",
    },
    "projects": {"project", "projects"},
    "education": {"education", "degree", "college", "university", "school"},
    "certifications": {
        "certification",
        "certifications",
        "certificate",
        "certificates",
        "course",
        "courses",
        "license",
    },
}
SECTION_NAMES = {
    "header": "the top of your resume",
    "summary": "your summary",
    "skills": "your skills",
    "education": "your education",
    "certifications": "your certifications",
}
EVERY_PLACE = re.compile(
    r"\b(?:everywhere|all\s+of\s+them|all\s+(?:the\s+)?(?:places|of\s+it)|"
    r"every\s+(?:one|place|time)|all\s+\d+|both(?:\s+of\s+them)?|"
    r"wherever|in\s+all)\b",
    re.IGNORECASE,
)


def words_of(value: Any) -> set[str]:
    return set(re.findall(r"[a-z0-9+#]+", str(value or "").casefold()))


def place_name(section: str, entry: Any) -> str:
    """'your Acme Pay role', 'your VIRALBUG project', 'your skills'."""
    if section in SECTION_NAMES or not isinstance(entry, dict):
        return SECTION_NAMES.get(section, "your resume")
    if section == "work_experience":
        name = entry.get("company") or entry.get("employer") or entry.get("title")
        return f"your {name} role" if name else "one of your roles"
    if section == "projects":
        name = entry.get("name") or entry.get("title")
        return f"your {name} project" if name else "one of your projects"
    name = entry.get("institution") or entry.get("degree") or entry.get("name")
    return f"your {name} entry" if name else "your education"


def listed(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"
