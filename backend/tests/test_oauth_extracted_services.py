import jwt
import pytest
from fastapi import HTTPException
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.authentication import (
    AuthenticationDependencies,
    issue_candidate_session_token,
    verify_candidate_session_token,
)
from app.integrations.oauth_provider import google_profile_from_userinfo


@pytest.fixture
def authentication_dependencies():
    return AuthenticationDependencies(
        candidate_session_secret=lambda: "0123456789abcdef0123456789abcdef",
        runtime_environment=lambda: "test",
        production_environments=frozenset({"production", "prod"}),
        insecure_secrets=frozenset({"secret", "test"}),
        minimum_secret_length=32,
        internal_token=lambda: "different-internal-token",
        candidate_session_ttl_seconds=3600,
        google_registration_ttl_seconds=600,
        uuid_factory=lambda: "registration-id",
    )


def test_extracted_authentication_service_issues_candidate_scope_token(
    authentication_dependencies,
):
    token = issue_candidate_session_token("candidate-1", authentication_dependencies)
    claims = jwt.decode(
        token,
        "0123456789abcdef0123456789abcdef",
        algorithms=["HS256"],
    )
    assert claims["sub"] == "candidate-1"
    assert claims["scope"] == "candidate"
    verify_candidate_session_token(token, "candidate-1", authentication_dependencies)


def test_extracted_authentication_service_rejects_wrong_candidate(
    authentication_dependencies,
):
    token = issue_candidate_session_token("candidate-1", authentication_dependencies)
    with pytest.raises(HTTPException) as exc:
        verify_candidate_session_token(token, "candidate-2", authentication_dependencies)
    assert getattr(exc.value, "status_code", None) == 403


def test_extracted_provider_normalizes_only_verified_google_email():
    profile = google_profile_from_userinfo(
        {
            "sub": "google-subject",
            "name": "Candidate",
            "email": "candidate@example.test",
            "email_verified": False,
        }
    )
    assert profile["google_id"] == "google-subject"
    assert profile["email"] is None
