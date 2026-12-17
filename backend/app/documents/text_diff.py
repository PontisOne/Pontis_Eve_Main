"""Narrow a rewrite to the words that actually change.

A rewrite is located by its whole original text (so it is unambiguous), but
only the differing words are replaced in the candidate's document: in
"PontisOne Pvt Ltd" -> "Pontis One Pvt Ltd" the words "Pvt Ltd" are never
rewritten, so their font, weight and position stay exactly as they were.
"""

from __future__ import annotations

import re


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
