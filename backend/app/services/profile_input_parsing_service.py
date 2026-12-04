"""Shared natural-language parsing for candidate profile input."""

from __future__ import annotations

import re
from typing import Any

from app.services.profile_normalization_service import _normalize_profile_text


def split_update_list(text: str) -> list[str]:
    """Split a natural-language list into normalized items."""
    if not isinstance(text, str):
        return []
    cleaned = text.strip().strip(".,;: ")
    if not cleaned:
        return []
    cleaned = re.sub(r"\s+(?:and|or|&)\s+", ", ", cleaned, flags=re.IGNORECASE)
    parts = [part.strip(" .;:") for part in re.split(r"[,/|]", cleaned)]
    return [part for part in parts if part]


def extract_employment_statement(text: str) -> dict[str, str] | None:
    """Extract an explicitly stated employment title and company."""
    if not isinstance(text, str):
        return None
    patterns = (
        (
            "\\b(?:i\\s+am\\s+currently|i(?:'m| am)\\s+currently|curr"
            "ently\\s+i(?:'m| am)?|i\\s+am|i(?:'m| am)|i)\\s+"
            "(?:currently\\s+)?(?:working|work)\\s+as\\s+(?:an?\\s+)?"
            "(?P<title>.+?)\\s+(?:at|for)\\s+(?P<company>[^,.!?;]+)",
            True,
        ),
        (
            "\\b(?:i\\s+was\\s+working|i\\s+worked|i\\s+used\\s+to\\s+wo"
            "rk|used\\s+to\\s+work|worked)\\s+"
            r"(?:as\s+(?:an?\s+)?(?P<title>.+?)\s+(?:at|for)\s+(?P<company>[^,.!?;]+)|"
            "(?:at|for)\\s+(?P<company2>[^,.!?;]+)\\s+as\\s+(?:an?\\s"
            "+)?(?P<title2>[^,.!?;]+))",
            False,
        ),
    )
    for pattern, current in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            groups = match.groupdict()
            title = _normalize_profile_text(groups.get("title") or groups.get("title2"))
            company = _normalize_profile_text(groups.get("company") or groups.get("company2"))
            if title and company:
                return {
                    "title": title,
                    "company": company,
                    "current": "true" if current else "false",
                }
    return None
