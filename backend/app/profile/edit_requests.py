"""Spot profile edit requests that do not say what the profile should say.

"Add something to my hobbies" asks for an edit but gives no value. Saving it
would store a placeholder, and treating it as chat makes Eve promise an edit
that never happens. Both checks here are pure and deterministic, so a vague
request always becomes one specific question, whatever the planner returned.
"""

from __future__ import annotations

import re
from typing import Any

# Words that stand in for a value the candidate has not given yet.
PLACEHOLDER_VALUES = frozenset(
    {
        "something",
        "something else",
        "some thing",
        "anything",
        "stuff",
        "some stuff",
        "things",
        "some things",
        "few things",
        "a few things",
        "it",
        "that",
        "this",
        "them",
        "those",
        "these",
        "more",
        "some more",
        "some",
        "a few",
        "few",
        "one",
        "new",
        "new one",
        "new ones",
        "xyz",
        "abc",
        "etc",
        "...",
    }
)

_ADD_VERBS = r"add|put|include|insert|append"
_REMOVE_VERBS = r"remove|delete|drop|take\s+out|take\s+off|erase"
_CHANGE_VERBS = r"update|change|edit|modify|replace|set"
_VERB = re.compile(
    rf"\b(?P<verb>{_ADD_VERBS}|{_REMOVE_VERBS}|{_CHANGE_VERBS})\b", re.IGNORECASE
)

_REMOVES = re.compile(rf"\b(?:{_REMOVE_VERBS})\b", re.IGNORECASE)


def asks_for_edit(message: str) -> bool:
    return bool(_VERB.search(message))


def asks_removal(message: str) -> bool:
    return bool(_REMOVES.search(message))


# (field key, pattern, plural noun, singular noun). Order matters: the first
# field mentioned in the message is the one asked about.
_FIELDS: tuple[tuple[str, str, str, str], ...] = (
    ("hobbies", r"hobb(?:y|ies)|interests?|pastimes?", "hobbies", "hobby"),
    (
        "certifications",
        r"certifications?|certificates?|certs?",
        "certifications",
        "certification",
    ),
    ("skills", r"skills?|skill\s*set|technologies|tech\s+stack", "skills", "skill"),
    (
        "preferred_locations",
        r"preferred\s+locations?|preferred\s+cities",
        "preferred locations",
        "preferred location",
    ),
    (
        "preferred_roles",
        r"preferred\s+roles?|target\s+roles?|desired\s+roles?",
        "preferred roles",
        "preferred role",
    ),
    (
        "employment_types",
        r"employment\s+types?|job\s+types?",
        "employment types",
        "employment type",
    ),
    (
        "experience",
        r"work\s+experience|experience|work\s+history|employment\s+history",
        "roles",
        "role",
    ),
    (
        "education",
        r"education|degrees?|qualifications?",
        "education",
        "education entry",
    ),
    ("summary", r"summary|bio|about\s+me|about\s+section", "summary", "summary"),
    ("headline", r"headline", "headline", "headline"),
    ("location", r"location|city", "location", "location"),
    (
        "salary_expectation",
        r"salary(?:\s+expectations?)?|expected\s+(?:pay|ctc)|ctc",
        "salary expectation",
        "salary expectation",
    ),
    (
        "availability",
        r"availability|notice\s+period|joining\s+date|start\s+date",
        "availability",
        "availability",
    ),
    ("name", r"name", "name", "name"),
    ("profile", r"profile|resume|cv", "profile", "profile"),
)
_LIST_FIELDS = {
    "hobbies",
    "certifications",
    "skills",
    "preferred_locations",
    "preferred_roles",
    "employment_types",
}
_FIELD_PATTERN = re.compile(
    "|".join(f"(?P<{name}>\\b(?:{pattern})\\b)" for name, pattern, _, _ in _FIELDS),
    re.IGNORECASE,
)
# The field must be named as a part of the profile ("to hobbies", "my
# experience"), so "I want to change jobs" or "add value" is not an edit.
_FIELD_REFERENCE = re.compile(
    r"\b(?:my|the|to|in|into|on|onto|from|under|your)\s+"
    r"(?:(?:profile|resume|cv)(?:'s)?\s+)?(?:" + _FIELD_PATTERN.pattern + ")",
    re.IGNORECASE,
)
_NOUNS = {name: (plural, singular) for name, _, plural, singular in _FIELDS}

# Words that carry no value: requests, pronouns, articles, prepositions and
# the field/verb words themselves.
_FILLER = frozenset(
    """
    i i'd id i'm im i'll ill me my mine we us our you your u can could would will
    please pls plz kindly want wanna need like to just also now too again
    a an the some few any of in on into onto at for from with under inside as
    section sections list field part page area there here new more another
    one ones my own let lets let's go do get make help eve hey hi hello ok
    okay so and or but then
    """.split()
)
# Questions about how something works are not edit requests.
_QUESTION_START = re.compile(
    r"^\s*(?:how|why|what|when|where|which|who|whom|whose|is|are|was|were|does|did"
    r"|should\s+i|can\s+i|could\s+i|do\s+i|will\s+it|would\s+it)\b",
    re.IGNORECASE,
)


def _normalise(value: Any) -> str:
    return " ".join(str(value or "").casefold().strip(" \t\n\"'.,!?;:()[]").split())


def is_placeholder(value: Any) -> bool:
    """True when a value is empty or only stands in for a real one."""
    if isinstance(value, bool) or (value is not None and not isinstance(value, str)):
        return False
    normalised = _normalise(value)
    if not normalised:
        return True
    words = [
        word
        for word in normalised.split()
        if word not in {"a", "an", "the", "my", "some"}
    ]
    return (
        not words
        or " ".join(words) in PLACEHOLDER_VALUES
        or normalised in PLACEHOLDER_VALUES
    )


def _verb_kind(verb: str) -> str:
    verb = " ".join(verb.casefold().split())
    if re.fullmatch(_ADD_VERBS, verb):
        return "add"
    if re.fullmatch(_REMOVE_VERBS, verb):
        return "remove"
    return "change"


def clarification_for(field_name: str, kind: str) -> str:
    """The one question that gets the missing value for ``field_name``."""
    if field_name == "experience":
        return {
            "add": "Which role should I add? Share the job title, company and dates.",
            "remove": "Which role should I remove from your profile?",
        }.get(kind, "Which role should I change, and what should it say?")
    if field_name == "education":
        return {
            "add": "Which degree should I add? Share the degree, institution and year.",
            "remove": "Which education entry should I remove?",
        }.get(kind, "Which education entry should I change, and what should it say?")
    if field_name == "profile":
        return (
            "What would you like me to change on your profile, and what should it say?"
        )
    plural, singular = _NOUNS.get(field_name, (field_name, field_name))
    if field_name in _LIST_FIELDS:
        if kind == "add":
            return f"Sure, which {plural} should I add to your profile?"
        if kind == "remove":
            return f"Which {singular} should I remove?"
        return f"Which {singular} should I change, and what should it say instead?"
    if kind == "remove":
        return f"Should I clear your {singular}, or change it to something else?"
    return f"What should your {singular} say?"


def vague_edit_request(message: str) -> str | None:
    """Return a clarifying question when ``message`` asks for an edit without a value.

    "add something to hobbies" and "update my experience" ask for one;
    "add cricket to my hobbies" and plain questions do not.
    """
    text = " ".join((message or "").split())
    if not text or len(text) > 240 or _QUESTION_START.match(text):
        return None
    verb = _VERB.search(text)
    reference = _FIELD_REFERENCE.search(text)
    if verb is None or reference is None:
        return None
    # The specific field wins over "profile": "add a hobby to my profile".
    named = [match.lastgroup for match in _FIELD_PATTERN.finditer(text)]
    field_name = next((name for name in named if name and name != "profile"), "profile")
    remainder = (text[: verb.start()] + " " + text[verb.end() :]).casefold()
    remainder = _FIELD_PATTERN.sub(" ", remainder)
    remainder = _VERB.sub(" ", remainder)
    words = [
        word
        for word in re.findall(r"[\w'+#.-]+", remainder)
        if word.strip(".'") and word.strip(".'") not in _FILLER
    ]
    leftover = " ".join(words)
    if words and not is_placeholder(leftover):
        return None
    return clarification_for(field_name, _verb_kind(verb.group("verb")))


_OP_VALUE_KEYS = {
    "add_item": "value",
    "remove_item": "value",
    "set_field": "value",
    "set_line": "text",
    "add_line": "text",
    "replace_text": "replace",
}


# A start time is usable only when it says how long: "15 days", "1 month",
# "immediately". "within some days" or "soon" does not.
_CONCRETE_START = re.compile(
    r"\d|\b(?:immediate\w*|right\s+away|asap|today|tomorrow|now"
    r"|next\s+(?:week|month)|a\s+(?:week|month|fortnight)|fortnight"
    r"|(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen"
    r"|twenty|thirty|forty[\s-]?five|sixty|ninety)\s+(?:days?|weeks?|months?))\b",
    re.IGNORECASE,
)
AVAILABILITY_QUESTION = (
    "How many days' notice do you need before you can start? "
    "For example: immediately, 15 days or 30 days."
)


def vague_availability(value: Any) -> bool:
    """True when a start time does not say how soon ("within some days")."""
    return isinstance(value, str) and not _CONCRETE_START.search(value)


_ASKS_START = re.compile(
    r"\b(?:how\s+soon|when\s+(?:can|could)\s+you\s+(?:start|join)|notice\s+period"
    r"|start\s+(?:date|a\s+new\s+role)|joining)\b",
    re.IGNORECASE,
)
_TALKS_START = re.compile(
    r"\b(?:start|join|joining|notice|available|availability|days?|weeks?|months?"
    r"|soon|shortly)\b",
    re.IGNORECASE,
)


def vague_start_answer(message: str, recent: list[dict[str, str]]) -> bool:
    """True when the candidate answers Eve's start-date question without a time.

    "i can start within some days" after "How soon could you start?" needs a
    follow-up; "15 days" or "immediately" does not.
    """
    last_question = next(
        (
            str(item.get("content") or "")
            for item in reversed(recent)
            if item.get("role") == "assistant"
        ),
        "",
    )
    text = " ".join((message or "").split())
    return bool(
        text
        and len(text) <= 160
        and _ASKS_START.search(last_question)
        and _TALKS_START.search(text)
        and vague_availability(text)
    )


def placeholder_operation(operation: dict[str, Any]) -> bool:
    """True when a planned operation would save a placeholder as real content."""
    op = str(operation.get("op") or "")
    value_key = _OP_VALUE_KEYS.get(op)
    if value_key is None:
        return False
    value = operation.get(value_key)
    if op == "set_field" and operation.get("field") == "availability":
        return is_placeholder(value) or vague_availability(value)
    if op == "replace_text":
        # An empty replacement deletes text on purpose; only stand-ins count.
        return bool(_normalise(value)) and is_placeholder(value)
    return is_placeholder(value)


def operation_clarification(operation: dict[str, Any]) -> str:
    """The question to ask instead of applying a placeholder operation."""
    op = str(operation.get("op") or "")
    if op == "add_line":
        return "What should the new line on that role say?"
    if op == "set_line":
        return "What should that line say instead?"
    if op == "replace_text":
        return "What should it say instead?"
    if op == "set_field" and operation.get("field") == "availability":
        return AVAILABILITY_QUESTION
    kind = {"add_item": "add", "remove_item": "remove"}.get(op, "change")
    return clarification_for(str(operation.get("field") or "profile"), kind)
