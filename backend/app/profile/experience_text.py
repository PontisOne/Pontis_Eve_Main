"""Sentence-level cleanup for work-experience descriptions.

Descriptions are merged from several sources (resume, voice intake, chat).
The same fact often arrives reworded ("Worked on n8n and later moved to
Python" / "Worked on n8n automation, later moved to Python"), so exact-match
deduplication lets every paraphrase accumulate. Here a sentence counts as a
repeat when its content words mostly match a sentence already kept, and when
one sentence covers another, the fuller one is kept in the earlier position.

No application imports: the voice service and the profile projection share it.
"""

from __future__ import annotations

import re
from typing import Any

_STOPWORDS = frozenset(
    "a an and as at by for from in into is it of on or the to was were with "
    "i my we our also later then using used use who which that this where "
    "when while".split()
)
_SPLIT = re.compile(r"(?<=[.!?;])\s*|\n+|(?:^|\s)[•*-]\s+")
_SIMILAR = 0.7  # Jaccard overlap of content words
_COVERED = 0.8  # share of the shorter sentence's words found in the longer


def _content_words(sentence: str) -> frozenset[str]:
    return frozenset(
        word
        for word in re.findall(r"[a-z0-9]+", sentence.lower())
        if word not in _STOPWORDS and (len(word) > 1 or word.isdigit())
    )


def _same_fact(left: frozenset[str], right: frozenset[str]) -> bool:
    if not left or not right:
        return False
    shared = len(left & right)
    if shared / len(left | right) >= _SIMILAR:
        return True
    smaller = min(len(left), len(right))
    return smaller >= 3 and shared / smaller >= _COVERED


def dedupe_description(value: Any) -> str:
    """Return the description with each fact stated once, in original order."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ""
    kept: list[tuple[str, frozenset[str]]] = []
    seen_exact: set[str] = set()
    for fragment in _SPLIT.split(text):
        sentence = re.sub(
            r"\s+([.!?])", r"\1", re.sub(r"\s+", " ", fragment or "").strip()
        )
        exact = re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", sentence.lower())).strip()
        if not exact or exact in seen_exact:
            continue
        seen_exact.add(exact)
        words = _content_words(sentence)
        matches = [
            index for index, (_, other) in enumerate(kept) if _same_fact(words, other)
        ]
        if not matches:
            kept.append((sentence, words))
            continue
        if any(len(kept[index][1]) >= len(words) for index in matches):
            continue  # an equal or fuller statement of this fact is already kept
        # The new sentence is the fullest statement of every fact it matched:
        # it takes the first matched position and absorbs the rest.
        first = matches[0]
        kept[first] = (sentence, words)
        for index in reversed(matches[1:]):
            del kept[index]
    return " ".join(sentence for sentence, _ in kept)
