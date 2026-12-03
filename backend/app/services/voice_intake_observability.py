"""Safe, metadata-only observability for Voice Intake."""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any


_TIMING_EVENTS = frozenset(
    {
        "request_started",
        "analysis_finished",
        "extraction_finished",
        "profile_persisted",
        "request_finished",
    }
)
_TIMING_ENDPOINTS = frozenset(
    {
        "/api/voice/candidate-intake",
        "/api/voice/candidate-intake/progress",
    }
)
_TIMING_OUTCOMES = frozenset({"duplicate", "stale"})
_TIMING_SOURCES = frozenset({"browser", "provider_webhook"})
_TIMING_STATUSES = frozenset({"in_progress", "completed"})
_VAPI_CALL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_TRANSCRIPT_REVISION_RE = re.compile(r"[0-9]{1,9}")


def safe_request_id(value: Any) -> str:
    if isinstance(value, str) and len(value) <= 36:
        try:
            return str(uuid.UUID(value))
        except (AttributeError, TypeError, ValueError):
            pass
    return str(uuid.uuid4())


def safe_vapi_call_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _VAPI_CALL_ID_RE.fullmatch(value) else None


def safe_transcript_revision(value: Any) -> str | None:
    if isinstance(value, str) and _TRANSCRIPT_REVISION_RE.fullmatch(value):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 999_999_999:
        return str(value)
    return None


def record_timing(
    event: str,
    *,
    request_id: str,
    vapi_call_id: str | None,
    transcript_revision: str | None,
    endpoint: str,
    duration_ms: float | None = None,
    source: str | None = None,
    outcome: str | None = None,
    intake_status: str | None = None,
    logger: Any = logging.getLogger(__name__),
) -> None:
    if event not in _TIMING_EVENTS or endpoint not in _TIMING_ENDPOINTS:
        return
    fields: dict[str, Any] = {
        "event": event,
        "request_id": safe_request_id(request_id),
        "endpoint": endpoint,
    }
    call_id = safe_vapi_call_id(vapi_call_id)
    revision = safe_transcript_revision(transcript_revision)
    if call_id is not None:
        fields["vapi_call_id"] = call_id
    if revision is not None:
        fields["transcript_revision"] = revision
    if source in _TIMING_SOURCES:
        fields["source"] = source
    if outcome in _TIMING_OUTCOMES:
        fields["outcome"] = outcome
    if intake_status in _TIMING_STATUSES:
        fields["intake_status"] = intake_status
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        fields["duration_ms"] = round(duration_ms, 1)
    logger.info("[voice-intake-timing] %s", json.dumps(fields, sort_keys=True))
