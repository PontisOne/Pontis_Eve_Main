"""Eve checks she understood before saving an edit that may be a slip.

"Change my TCS end date to 2032" is probably a typo. The planner marks such
edits with a check question; nothing is saved. Eve says back what she would
change and the edit is kept on her message. The candidate's next message
decides: yes saves exactly that edit, no saves nothing, and anything else
(such as "no, 2023") goes to the edit planner as a fresh request.
"""

from __future__ import annotations

import re
from typing import Any

CHECK_KIND = "profile_edit_check"


def pending_check(session_messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The edit Eve asked about in her last message, if she asked about one."""
    last: Any = {}
    for item in reversed(session_messages or []):
        if isinstance(item, dict) and item.get("role") == "user":
            continue
        last = item
        break
    if not isinstance(last, dict) or last.get("kind") != CHECK_KIND:
        return None
    check = last.get("check")
    if not isinstance(check, dict) or not check.get("pending"):
        return None
    return check


_YES = (
    r"yes|yeah|yep|yup|ya|yes please|sure|ok(?:ay)?|correct|right|exactly"
    r"|that'?s right|that'?s correct|thats right|go ahead|do it|please do"
    r"|save it|confirmed?|absolutely|of course|true|perfect|right yes"
)
_NO = (
    r"no|nope|nah|not really|that'?s wrong|thats wrong|wrong|incorrect"
    r"|not that|leave it|don'?t|do not|cancel|never ?mind|skip it|no thanks"
)
_FILLER = r"(?:please|thanks|thank you|eve|that|it|is|its|it'?s|i mean)"
_ONLY_YES = re.compile(
    rf"^\s*(?:{_YES})(?:[\s,.!]+(?:{_YES}|{_FILLER}))*[\s.!]*$", re.I
)
_ONLY_NO = re.compile(rf"^\s*(?:{_NO})(?:[\s,.!]+(?:{_NO}|{_FILLER}))*[\s.!]*$", re.I)


def choice(message: str) -> bool | None:
    """True for a plain yes, False for a plain no, None for anything else.

    "No, I meant 2023" or "yes but make it Pune" carry a new detail, so they
    are None and go to the edit planner, which sees Eve's question.
    """
    text_value = " ".join((message or "").split())
    if _ONLY_YES.match(text_value):
        return True
    if _ONLY_NO.match(text_value):
        return False
    return None


def fields(question: str | None, pending: list[dict[str, Any]]) -> dict[str, Any]:
    """Stored on Eve's message so the next turn can find the held edit."""
    return {
        "kind": CHECK_KIND,
        "check": {"question": question or "", "pending": pending},
    }
