"""What counts as a candidate's availability.

Availability is start timing: a notice period, "Immediately", or a start date.
Job-search status ("open to full-time and contract, no offers currently") is
not availability, and extractors sometimes put it there. This module has no
application imports so both the voice service and the profile projection can
share the rule.
"""

from __future__ import annotations

import re
from typing import Any

_START_TIMING = re.compile(
    r"\b(?:immediate(?:ly)?|asap|notice|serving|join(?:ing)?|start(?:ing)?"
    r"|days?|weeks?|months?|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?"
    r"|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?"
    r"|dec(?:ember)?|\d{1,4})\b",
    re.IGNORECASE,
)


def is_start_timing(value: Any) -> bool:
    """True when the text states when the candidate can start work."""
    text = " ".join(str(value or "").split())
    return bool(text) and bool(_START_TIMING.search(text))
