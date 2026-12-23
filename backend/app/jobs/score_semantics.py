"""Shared semantics for persisted recommendation scores."""

import json


def is_explicit_application_reason(reason) -> bool:
    if isinstance(reason, str):
        try:
            reason = json.loads(reason)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
    return isinstance(reason, dict) and reason.get("type") == "explicit_application_context"


def public_match_score(score, reason):
    return None if is_explicit_application_reason(reason) else score
