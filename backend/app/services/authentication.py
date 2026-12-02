"""Candidate-session and onboarding-token security operations."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable

import jwt
from fastapi import HTTPException


@dataclass(frozen=True)
class AuthenticationDependencies:
    candidate_session_secret: Callable[[], str]
    runtime_environment: Callable[[], str]
    production_environments: frozenset[str]
    insecure_secrets: frozenset[str]
    minimum_secret_length: int
    internal_token: Callable[[], str]
    candidate_session_ttl_seconds: int
    google_registration_ttl_seconds: int
    uuid_factory: Callable[[], str]


def validated_candidate_session_secret(
    dependencies: AuthenticationDependencies,
    secret: str | None = None,
    *,
    environment: str | None = None,
) -> str:
    value = dependencies.candidate_session_secret() if secret is None else secret
    value = (value or "").strip()
    runtime_environment = (environment or dependencies.runtime_environment()).strip().lower()
    normalized = value.lower()
    if not value:
        if runtime_environment in dependencies.production_environments:
            raise RuntimeError("CANDIDATE_SESSION_SECRET is required in production.")
        raise RuntimeError("CANDIDATE_SESSION_SECRET must be configured for candidate sessions.")
    if normalized in dependencies.insecure_secrets:
        raise RuntimeError("CANDIDATE_SESSION_SECRET is an insecure placeholder.")
    if len(value) < dependencies.minimum_secret_length:
        raise RuntimeError("CANDIDATE_SESSION_SECRET does not meet the minimum strength requirement.")
    if value == dependencies.internal_token().strip():
        raise RuntimeError("CANDIDATE_SESSION_SECRET must be separate from EVE_INTERNAL_TOKEN.")
    return value


def issue_candidate_session_token(candidate_id: str, dependencies: AuthenticationDependencies) -> str:
    now = int(datetime.now(UTC).timestamp())
    return jwt.encode(
        {"sub": candidate_id, "iat": now, "exp": now + dependencies.candidate_session_ttl_seconds, "scope": "candidate"},
        validated_candidate_session_secret(dependencies), algorithm="HS256",
    )


def issue_google_registration_token(subject: str, email: str, dependencies: AuthenticationDependencies) -> str:
    now = int(datetime.now(UTC).timestamp())
    return jwt.encode(
        {"sub": subject, "email": email, "scope": "google_registration", "iat": now,
         "exp": now + dependencies.google_registration_ttl_seconds, "jti": dependencies.uuid_factory()},
        validated_candidate_session_secret(dependencies), algorithm="HS256",
    )


def verify_google_registration_token(token: str, dependencies: AuthenticationDependencies) -> tuple[str, str]:
    if not token:
        raise HTTPException(status_code=401, detail="Google registration is required.")
    try:
        payload = jwt.decode(
            token, validated_candidate_session_secret(dependencies), algorithms=["HS256"],
            options={"require": ["sub", "email", "scope", "iat", "exp", "jti"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired Google registration.") from exc
    subject, email = payload.get("sub"), payload.get("email")
    if (payload.get("scope") != "google_registration" or not isinstance(subject, str)
            or not subject.strip() or not isinstance(email, str) or not email.strip()):
        raise HTTPException(status_code=401, detail="Invalid or expired Google registration.")
    return subject.strip(), email.strip()


def get_bearer_token(authorization: str | None) -> str:
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        return ""
    return authorization[7:].strip()


def verify_candidate_session_token(token: str, candidate_id: str, dependencies: AuthenticationDependencies) -> None:
    if not token:
        raise HTTPException(status_code=401, detail="Missing candidate session.")
    try:
        payload = jwt.decode(token, validated_candidate_session_secret(dependencies), algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid candidate session.") from None
    if payload.get("scope") != "candidate" or payload.get("sub") != candidate_id:
        raise HTTPException(status_code=403, detail="Forbidden.")


def authorize_candidate(candidate_id: str, authorization: str | None, dependencies: AuthenticationDependencies) -> None:
    verify_candidate_session_token(get_bearer_token(authorization), candidate_id, dependencies)


def verify_document_view_session(candidate_id: str, authorization: str | None, candidate_token: str | None, dependencies: AuthenticationDependencies) -> None:
    verify_candidate_session_token(get_bearer_token(authorization) or (candidate_token or ""), candidate_id, dependencies)
