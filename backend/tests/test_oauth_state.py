import json
import os
import sys
import urllib.parse

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402


@pytest.mark.parametrize("provider", ["google", "linkedin"])
@pytest.mark.asyncio
async def test_oauth_state_rejects_missing_and_mismatched_values(provider):
    with pytest.raises(HTTPException) as missing:
        await server._consume_oauth_transaction(provider, None, "stored")
    assert missing.value.status_code == 400

    with pytest.raises(HTTPException) as mismatch:
        await server._consume_oauth_transaction(provider, "returned", "stored")
    assert mismatch.value.status_code == 400


@pytest.mark.asyncio
async def test_google_init_binds_state_to_http_only_cookie(monkeypatch):
    monkeypatch.setattr(server, "GOOGLE_CLIENT_ID", "configured-google-client")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "configured-linkedin-client")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "configured-linkedin-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )

    async def create_transaction(provider, state, verifier):
        return "transaction-id"

    monkeypatch.setattr(server, "_create_oauth_transaction", create_transaction)

    google_response = await server.google_init(redirect=False)
    assert json.loads(google_response.body)["state"]
    assert "google_oauth_state=" in google_response.headers["set-cookie"]
    assert "HttpOnly" in google_response.headers["set-cookie"]


def test_google_redirect_uri_defaults_to_backend_callback(monkeypatch):
    monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
    assert server.GOOGLE_REDIRECT_URI == "http://localhost:8000/api/auth/google/callback"


def test_oauth_routes_are_registered_once():
    expected = {
        ("POST", "/api/auth/session/exchange"),
        ("POST", "/api/auth/local-development"),
        ("GET", "/api/auth/linkedin/login"),
        ("GET", "/api/auth/linkedin/callback"),
        ("GET", "/api/auth/google/init"),
        ("GET", "/api/auth/google/callback"),
    }
    registered = [
        (method, route.path)
        for route in server.app.routes
        for method in route.methods or ()
        if route.path.startswith("/api/auth/")
    ]
    assert set(registered) == expected
    assert len(registered) == len(expected)


@pytest.mark.asyncio
async def test_google_init_uses_configured_redirect_uri(monkeypatch):
    monkeypatch.setattr(server, "GOOGLE_CLIENT_ID", "configured-google-client")
    monkeypatch.setattr(
        server, "GOOGLE_REDIRECT_URI", "https://api.example.test/api/auth/google/callback"
    )

    async def create_transaction(provider, state, verifier):
        return "transaction-id"

    monkeypatch.setattr(server, "_create_oauth_transaction", create_transaction)
    response = await server.google_init(redirect=False)
    query = urllib.parse.parse_qs(
        urllib.parse.urlparse(json.loads(response.body)["auth_url"]).query
    )
    assert query["redirect_uri"] == [
        "https://api.example.test/api/auth/google/callback"
    ]


@pytest.mark.asyncio
async def test_google_denial_without_code_consumes_state_and_redirects_safely(monkeypatch):
    monkeypatch.setattr(server, "GOOGLE_CLIENT_ID", "configured-google-client")
    monkeypatch.setattr(server, "FRONTEND_URL", "https://app.example.test")
    consumed = False
    exchange_created = False

    async def consume_transaction(provider, returned_state, stored_state):
        nonlocal consumed
        consumed = True
        assert provider == "google"
        return "transaction-id", "verifier"

    async def create_exchange(transaction_id, payload):
        nonlocal exchange_created
        exchange_created = True
        return "exchange-code"

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    monkeypatch.setattr(server, "_create_oauth_exchange", create_exchange)
    response = await server.google_callback(
        code=None,
        state="state",
        error="access_denied",
        error_description="sensitive provider detail",
        google_oauth_state="state",
    )

    assert consumed is True
    assert exchange_created is False
    assert response.status_code == 302
    assert response.headers["location"] == (
        "https://app.example.test/?auth_error=google_cancelled"
    )
    assert "sensitive provider detail" not in response.headers["location"]
    assert "google_oauth_state=" in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_google_callback_without_code_or_error_is_rejected(monkeypatch):
    monkeypatch.setattr(server, "GOOGLE_CLIENT_ID", "configured-google-client")

    async def consume_transaction(provider, returned_state, stored_state):
        return "transaction-id", "verifier"

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    with pytest.raises(HTTPException) as exc:
        await server.google_callback(
            code=None,
            state="state",
            google_oauth_state="state",
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Google authorization code is missing."


@pytest.mark.asyncio
async def test_linkedin_top_level_init_redirect_sets_state_cookie(monkeypatch):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "configured-linkedin-client")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "configured-linkedin-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )

    async def create_transaction(provider, state, verifier):
        return "transaction-id"

    monkeypatch.setattr(server, "_create_oauth_transaction", create_transaction)

    response = await server.linkedin_init()

    assert response.status_code == 302
    assert response.headers["location"].startswith(
        "https://www.linkedin.com/oauth/v2/authorization?"
    )
    query = urllib.parse.parse_qs(
        urllib.parse.urlparse(response.headers["location"]).query
    )
    assert query["client_id"] == ["configured-linkedin-client"]
    assert query["redirect_uri"] == [
        "https://api.example.test/api/auth/linkedin/callback"
    ]
    assert query["scope"] == ["openid profile email"]
    assert query["nonce"][0]
    assert query["state"][0]
    assert "code_challenge" not in query
    assert "code_challenge_method" not in query
    assert "linkedin_oauth_state=" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "Path=/api/auth/linkedin" in response.headers["set-cookie"]
    assert "Secure" in response.headers["set-cookie"]
    assert "SameSite=lax" in response.headers["set-cookie"]


class _MockLinkedInClient:
    response = None
    get_response = None
    error = None
    posted = None

    def __init__(self, *args, **kwargs):
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **kwargs):
        type(self).posted = (url, kwargs)
        if type(self).error:
            raise type(self).error
        return type(self).response

    async def get(self, url, **kwargs):
        return type(self).get_response


def _response(status, payload):
    return server.httpx.Response(status, json=payload)


@pytest.fixture(autouse=True)
def _reset_linkedin_client():
    _MockLinkedInClient.response = None
    _MockLinkedInClient.get_response = None
    _MockLinkedInClient.error = None
    _MockLinkedInClient.posted = None


@pytest.mark.asyncio
async def test_linkedin_token_exchange_success_uses_confidential_web_request(
    monkeypatch, caplog
):
    caplog.set_level("INFO", logger=server.logger.name)
    monkeypatch.setattr(server.httpx, "AsyncClient", _MockLinkedInClient)
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client+/==")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )
    _MockLinkedInClient.response = _response(
        200, {"access_token": "access-token", "id_token": "id-token"}
    )

    result = await server._exchange_linkedin_authorization_code("authorization-code")

    assert result == {"access_token": "access-token", "id_token": "id-token"}
    url, request = _MockLinkedInClient.posted
    assert url == "https://www.linkedin.com/oauth/v2/accessToken"
    assert request["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert request["data"] == {
        "grant_type": "authorization_code",
        "code": "authorization-code",
        "redirect_uri": "https://api.example.test/api/auth/linkedin/callback",
        "client_id": "client-id",
        "client_secret": "client+/==",
    }
    assert "client-secret" not in caplog.text
    assert "authorization-code" not in caplog.text
    assert "pkce-verifier" not in caplog.text


@pytest.mark.parametrize(
    "category,status",
    [
        ("invalid_client", 401),
        ("invalid_redirect_uri", 400),
        ("invalid_grant", 400),
        ("invalid_request", 400),
    ],
)
@pytest.mark.asyncio
async def test_linkedin_token_exchange_rejects_sanitized_oauth_errors(
    monkeypatch, caplog, category, status
):
    monkeypatch.setattr(server.httpx, "AsyncClient", _MockLinkedInClient)
    _MockLinkedInClient.response = _response(
        status, {"error": category, "error_description": "sensitive upstream detail"}
    )

    with pytest.raises(HTTPException) as exc:
        await server._exchange_linkedin_authorization_code(
            "authorization-code", "pkce-verifier"
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "LinkedIn token exchange failed."
    assert f"category={category}" in caplog.text
    assert "sensitive upstream detail" not in caplog.text
    assert "client-secret" not in caplog.text


@pytest.mark.asyncio
async def test_invalid_client_logs_presence_only_configuration_diagnostics(
    monkeypatch, caplog
):
    monkeypatch.setattr(server.httpx, "AsyncClient", _MockLinkedInClient)
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "sensitive-client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "sensitive-client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.pontis.one/api/auth/linkedin/callback",
    )
    _MockLinkedInClient.response = _response(401, {"error": "invalid_client"})

    with pytest.raises(HTTPException):
        await server._exchange_linkedin_authorization_code(
            "sensitive-code", "sensitive-verifier"
        )

    assert "client_id_configured=True" in caplog.text
    assert "client_secret_configured=True" in caplog.text
    assert "redirect_uri_configured=True" in caplog.text
    assert "sensitive-client-id" not in caplog.text
    assert "sensitive-client-secret" not in caplog.text
    assert "sensitive-code" not in caplog.text
    assert "sensitive-verifier" not in caplog.text


def test_linkedin_configuration_status_never_contains_values(monkeypatch):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "sensitive-client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "sensitive-client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.pontis.one/api/auth/linkedin/callback",
    )

    assert server._linkedin_configuration_status() == {
        "client_id_configured": True,
        "client_secret_configured": True,
        "redirect_uri_configured": True,
    }


@pytest.mark.asyncio
async def test_linkedin_token_exchange_rejects_unexpected_non_json_response(
    monkeypatch, caplog
):
    monkeypatch.setattr(server.httpx, "AsyncClient", _MockLinkedInClient)
    _MockLinkedInClient.response = server.httpx.Response(
        500, text="upstream internal detail"
    )

    with pytest.raises(HTTPException) as exc:
        await server._exchange_linkedin_authorization_code(
            "authorization-code", "pkce-verifier"
        )

    assert exc.value.status_code == 400
    assert "category=unexpected_response" in caplog.text
    assert "upstream internal detail" not in caplog.text


@pytest.mark.asyncio
async def test_linkedin_token_exchange_handles_network_timeout(monkeypatch, caplog):
    monkeypatch.setattr(server.httpx, "AsyncClient", _MockLinkedInClient)
    request = server.httpx.Request(
        "POST", "https://www.linkedin.com/oauth/v2/accessToken"
    )
    _MockLinkedInClient.error = server.httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(HTTPException) as exc:
        await server._exchange_linkedin_authorization_code(
            "authorization-code", "pkce-verifier"
        )

    assert exc.value.status_code == 502
    assert exc.value.detail == "LinkedIn token exchange failed."
    assert "exception_type=ReadTimeout" in caplog.text


@pytest.mark.asyncio
async def test_linkedin_callback_missing_pkce_cannot_create_exchange(monkeypatch):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )

    async def missing_pkce(provider, returned_state, stored_state):
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.")

    monkeypatch.setattr(server, "_consume_oauth_transaction", missing_pkce)

    with pytest.raises(HTTPException) as exc:
        await server.linkedin_callback(
            code="authorization-code",
            state="state-without-pkce",
            linkedin_oauth_state="state-without-pkce",
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_failed_linkedin_exchange_cannot_create_candidate_session_exchange(
    monkeypatch,
):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )

    async def rejected_exchange(code, verifier=None):
        raise HTTPException(status_code=400, detail="LinkedIn token exchange failed.")

    monkeypatch.setattr(
        server, "_exchange_linkedin_authorization_code", rejected_exchange
    )

    async def consume_transaction(provider, returned_state, stored_state):
        return "transaction-id", json.dumps(
            {"code_verifier": "verifier", "nonce": "nonce"}
        )

    exchange_created = False

    async def create_exchange(transaction_id, payload):
        nonlocal exchange_created
        exchange_created = True
        return "exchange-code"

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    monkeypatch.setattr(server, "_create_oauth_exchange", create_exchange)

    with pytest.raises(HTTPException):
        await server.linkedin_callback(
            code="authorization-code",
            state="failed-state",
            linkedin_oauth_state="failed-state",
        )

    assert exchange_created is False


@pytest.mark.asyncio
async def test_successful_linkedin_callback_creates_short_lived_exchange_code(
    monkeypatch,
):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )
    monkeypatch.setattr(server, "FRONTEND_URL", "https://app.example.test")

    async def successful_exchange(code, verifier=None):
        return {"access_token": "access-token", "id_token": "id-token"}

    async def validate_id_token(id_token, nonce):
        assert id_token == "id-token"
        assert nonce == "nonce"
        return {
            "sub": "member-id",
            "name": "Member",
            "email": "member@example.test",
            "email_verified": True,
        }

    async def find_or_create(claims):
        return "candidate-id", True

    monkeypatch.setattr(
        server, "_exchange_linkedin_authorization_code", successful_exchange
    )
    monkeypatch.setattr(server, "_validate_linkedin_id_token", validate_id_token)
    monkeypatch.setattr(server, "_find_or_create_linkedin_candidate", find_or_create)
    monkeypatch.setattr(
        server, "_issue_candidate_session_token", lambda candidate_id: "candidate-token"
    )

    async def consume_transaction(provider, returned_state, stored_state):
        return "transaction-id", json.dumps({"nonce": "nonce"})

    captured = {}

    async def create_exchange(transaction_id, payload):
        captured["transaction_id"] = transaction_id
        captured["payload"] = payload
        return "exchange-code"

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    monkeypatch.setattr(server, "_create_oauth_exchange", create_exchange)

    response = await server.linkedin_callback(
        code="authorization-code",
        state="successful-state",
        linkedin_oauth_state="successful-state",
    )

    assert response.status_code == 302
    assert response.headers["location"].endswith("exchange_code=exchange-code")
    assert captured["transaction_id"] == "transaction-id"
    assert captured["payload"]["candidate_id"] == "candidate-id"
    assert captured["payload"]["candidate_token"] == "candidate-token"
    assert captured["payload"]["profile"]["linkedin_id"] == "member-id"


@pytest.mark.asyncio
async def test_linkedin_id_token_validation_failure_cannot_issue_candidate_session(
    monkeypatch,
):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )

    async def consume_transaction(provider, returned_state, stored_state):
        return "transaction-id", json.dumps({"nonce": "nonce"})

    async def exchange(code, verifier=None):
        return {"id_token": "id-token"}

    async def invalid_validation(id_token, nonce):
        raise HTTPException(
            status_code=400, detail="LinkedIn identity validation failed."
        )

    async def unexpected_identity(claims):
        raise AssertionError("identity mapping must not run")

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    monkeypatch.setattr(server, "_exchange_linkedin_authorization_code", exchange)
    monkeypatch.setattr(server, "_validate_linkedin_id_token", invalid_validation)
    monkeypatch.setattr(
        server, "_find_or_create_linkedin_candidate", unexpected_identity
    )
    with pytest.raises(HTTPException) as exc:
        await server.linkedin_callback(
            code="code", state="state", linkedin_oauth_state="state"
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_linkedin_init_requires_complete_confidential_client_configuration(
    monkeypatch,
):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "")

    with pytest.raises(HTTPException) as exc:
        await server.linkedin_init()

    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_linkedin_authorization_error_consumes_state_and_redirects_safely(
    monkeypatch,
):
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_ID", "client-id")
    monkeypatch.setattr(server, "LINKEDIN_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(
        server,
        "LINKEDIN_REDIRECT_URI",
        "https://api.example.test/api/auth/linkedin/callback",
    )
    monkeypatch.setattr(server, "FRONTEND_URL", "https://app.example.test")

    async def consume_transaction(provider, returned_state, stored_state):
        return "transaction-id", "unused"

    monkeypatch.setattr(server, "_consume_oauth_transaction", consume_transaction)
    response = await server.linkedin_callback(
        state="state",
        error="access_denied",
        error_description="private detail",
        linkedin_oauth_state="state",
    )
    assert response.status_code == 302
    assert (
        response.headers["location"]
        == "https://app.example.test/?auth_error=linkedin_cancelled"
    )
    assert "private detail" not in response.headers["location"]


def test_linkedin_profile_uses_only_verified_email():
    claims = {
        "sub": "subject",
        "name": "Name",
        "email": "user@example.test",
        "email_verified": False,
    }
    assert server._linkedin_profile_from_claims(claims)["email"] is None
    claims["email_verified"] = True
    assert server._linkedin_profile_from_claims(claims)["email"] == "user@example.test"
