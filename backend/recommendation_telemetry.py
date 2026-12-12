"""Privacy-safe primitives for recommendation diagnostic telemetry.

This module intentionally contains no pipeline instrumentation.  It provides
opaque identifiers and a small, versioned event envelope for later use by the
refresh and GET diagnostic stages.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

DIAGNOSTIC_SCHEMA_VERSION = 1
REFRESH_DIAGNOSTIC_EVENT = "recommendation_refresh_diagnostics"
GET_DIAGNOSTIC_EVENT = "recommendation_get_diagnostics"

_CANDIDATE_KEY_LABEL = b"eve-recommendation-candidate-v1\x00"
_SECRET_PROVIDER: Callable[[], str] | None = None


def configure_secret_provider(provider: Callable[[], str]) -> None:
    """Set the server-side secret provider used for candidate pseudonyms."""
    if not callable(provider):
        raise TypeError("secret provider must be callable")
    global _SECRET_PROVIDER
    _SECRET_PROVIDER = provider


def _candidate_pseudonym_secret() -> str:
    provider = _SECRET_PROVIDER
    if provider is None:
        from app.auth.service import _validated_candidate_session_secret

        provider = _validated_candidate_session_secret
    secret = provider()
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("candidate pseudonymization secret is unavailable")
    return secret


def new_correlation_id(prefix: str) -> str:
    """Return a non-sensitive correlation ID for one diagnostic flow."""
    if not isinstance(prefix, str) or not prefix.isidentifier():
        raise ValueError("correlation ID prefix must be an identifier")
    return f"{prefix}_{uuid.uuid4().hex}"


def new_refresh_correlation_id() -> str:
    return new_correlation_id("rfr")


def new_request_correlation_id() -> str:
    return new_correlation_id("req")


def pseudonymize_candidate_id(candidate_id: str) -> str:
    """Return a stable keyed HMAC pseudonym without logging the raw ID."""
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ValueError("candidate ID must be a non-empty string")
    digest = hmac.new(
        _candidate_pseudonym_secret().encode("utf-8"),
        _CANDIDATE_KEY_LABEL + candidate_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"hmac:v1:{digest}"


def diagnostic_event(
    event_name: str,
    *,
    correlation_id: str,
    candidate_key: str,
    fields: Mapping[str, Any] | None = None,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Build a versioned diagnostic envelope from aggregate-safe fields."""
    if event_name not in {REFRESH_DIAGNOSTIC_EVENT, GET_DIAGNOSTIC_EVENT}:
        raise ValueError("unsupported recommendation diagnostic event")
    if not correlation_id or not candidate_key.startswith("hmac:v1:"):
        raise ValueError("diagnostic identifiers are invalid")
    safe_fields = dict(fields or {})
    if any(not isinstance(key, str) or key.startswith("_") for key in safe_fields):
        raise ValueError("diagnostic field names must be public names")
    return {
        "event": event_name,
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "correlation_id": correlation_id,
        "candidate_key": candidate_key,
        "timestamp": (timestamp or datetime.now(timezone.utc)).isoformat(),  # noqa: UP017
        **safe_fields,
    }


def reset_secret_provider_for_tests() -> None:
    """Reset the injectable provider; intended for isolated tests only."""
    global _SECRET_PROVIDER
    _SECRET_PROVIDER = None

