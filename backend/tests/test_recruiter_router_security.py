import os
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import HTTPException

from app.recruiter import router


def _token(**claims):
    return jwt.encode({"role": "recruiter", "email": "info@pontis.one", "exp": datetime.now(UTC) + timedelta(minutes=5), **claims}, "x" * 32, algorithm="HS256")


def test_missing_secret_fails_closed(monkeypatch):
    monkeypatch.delenv("CANDIDATE_SESSION_SECRET", raising=False)
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    with pytest.raises(HTTPException) as error:
        router._secret()
    assert error.value.status_code == 500


def test_recruiter_claims_reject_candidate_role(monkeypatch):
    monkeypatch.setenv("CANDIDATE_SESSION_SECRET", "x" * 32)
    with pytest.raises(HTTPException) as error:
        router._claims(_token(role="candidate"))
    assert error.value.status_code == 403


def test_expired_recruiter_claims_are_rejected(monkeypatch):
    monkeypatch.setenv("CANDIDATE_SESSION_SECRET", "x" * 32)
    token = jwt.encode({"role": "recruiter", "email": "info@pontis.one", "exp": datetime.now(UTC) - timedelta(minutes=1)}, "x" * 32, algorithm="HS256")
    with pytest.raises(HTTPException) as error:
        router._claims(token)
    assert error.value.status_code == 401
