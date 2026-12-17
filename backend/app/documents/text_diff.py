"""Narrow a rewrite to the words that actually change.

A rewrite is located by its whole original text (so it is unambiguous), but
only the differing words are replaced in the candidate's document: in
"PontisOne Pvt Ltd" -> "Pontis One Pvt Ltd" the words "Pvt Ltd" are never
rewritten, so their font, weight and position stay exactly as they were.
"""

from __future__ import annotations

import re


def words_pattern(words: list[str]) -> str:
    """A regex for ``words`` (any spacing between them) as whole words.

    "SQL" never matches inside "PostgreSQL" or "MySQL", and "Java" never
    inside "JavaScript". An edge that is punctuation ("C++", ".NET") needs
    no boundary, so it still matches.
    """
    body = r"\s+".join(re.escape(word) for word in words)
    first, last = words[0][:1], words[-1][-1:]
    head = r"(?<!\w)" if re.match(r"\w", first) else ""
    tail = r"(?!\w)" if re.match(r"\w", last) else ""
    return head + body + tail


# What separates the items of a skills list ("Databases: PostgreSQL, SQL").
_LIST_EDGE = ",;|•·/:"


def token_pattern(words: list[str]) -> str:
    """A regex for ``words`` as one whole item of a list line.

    "SQL" matches the item in "PostgreSQL, SQL" but neither word of
    "SQL Server" nor of "Microsoft SQL": an item runs from a separator (or
    the start of the line) to the next separator (or its end).
    """
    edge = re.escape(_LIST_EDGE)
    before = (
        rf"(?:^|(?<=[{edge}])|(?<=[{edge}]\s)|(?<=[{edge}]\s\s)"
        r"|(?<=^\s)|(?<=^\s\s))"
    )
    after = rf"(?=\s*(?:$|[{edge}]))"
    return before + r"\s+".join(re.escape(word) for word in words) + after


def narrow_edit(text: str, start: int, end: int, content: str) -> tuple[int, int, str]:
    """Shrink ``text[start:end]`` -> ``content`` to the changed words.

    Words are compared exactly (case included). At least one word is always
    kept on each side, so a pure insertion still has an anchor to replace.
    """
    matched = text[start:end]
    old = list(re.finditer(r"\S+", matched))
    new = content.split()
    if not old or not new:
        return start, end, content
    lead = 0
    while lead < min(len(old), len(new)) - 1 and old[lead].group() == new[lead]:
        lead += 1
    trail = 0
    while (
        trail < min(len(old), len(new)) - lead - 1
        and old[len(old) - 1 - trail].group() == new[len(new) - 1 - trail]
    ):
        trail += 1
    if not lead and not trail:
        return start, end, content
    first, last = old[lead], old[len(old) - 1 - trail]
    return (
        start + first.start(),
        start + last.end(),
        " ".join(new[lead : len(new) - trail]),
    )
