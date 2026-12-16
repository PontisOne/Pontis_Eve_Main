"""Eve asks before adding something the candidate said about a job.

"I also led a team of 5 at TCS" is not an instruction, so nothing is saved.
Eve asks whether to add it as a line on that role; the offer is kept on her
message, and the candidate's next message decides: yes adds exactly that
line, no adds nothing, anything else lets the offer lapse.
"""

from __future__ import annotations

import re
from typing import Any

OFFER_KIND = "experience_line_offer"
# A short answer only: "yes, and add Docker to my skills" goes to the normal
# edit planner, which sees the offer in the conversation and handles both.
_MAX_ANSWER_WORDS = 6
_ACCEPT = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|ya|yes please|sure|ok(?:ay)?|please|please do"
    r"|do it|go ahead|add it|add that|fine|sounds good|why not|absolutely"
    r"|definitely|of course|correct|right)\b",
    re.IGNORECASE,
)
_DECLINE = re.compile(
    r"^\s*(?:no|nope|nah|not really|no thanks|no thank you|not now|maybe later"
    r"|don'?t|do not|leave it|skip(?: it)?|never ?mind|not needed)\b",
    re.IGNORECASE,
)


def pending_offer(session_messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The line Eve offered in her last message, if she offered one.

    The candidate's answer may already be saved after it, so trailing
    candidate messages are skipped.
    """
    last: Any = {}
    for item in reversed(session_messages or []):
        if isinstance(item, dict) and item.get("role") == "user":
            continue
        last = item
        break
    if not isinstance(last, dict) or last.get("kind") != OFFER_KIND:
        return None
    offer = last.get("offer")
    if not isinstance(offer, dict) or not str(offer.get("text") or "").strip():
        return None
    return offer


def choice(message: str) -> bool | None:
    """True for yes, False for no, None when the message is about something else."""
    text_value = " ".join((message or "").split())
    if not text_value or len(text_value.split()) > _MAX_ANSWER_WORDS:
        return None
    if _DECLINE.match(text_value):
        return False
    if _ACCEPT.match(text_value):
        return True
    return None


def question(offer: dict[str, Any]) -> str:
    label = str(offer.get("label") or "").strip()
    where = f"your {label} experience" if label else "that role"
    return f'Should I add "{offer["text"]}" to {where}?'


def fields(offer: dict[str, Any]) -> dict[str, Any]:
    """Stored on Eve's message so the next turn can find the offer."""
    return {"kind": OFFER_KIND, "offer": offer}
