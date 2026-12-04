"""Provider-specific OAuth HTTP and claim-validation operations."""

from dataclasses import dataclass
import hmac
import logging
import urllib.parse
import uuid
from typing import Any, Callable

import httpx
import jwt as pyjwt
from fastapi import HTTPException


@dataclass(frozen=True)
class LinkedInConfiguration:
    client_id: str
    client_secret: str
    redirect_uri: str
    discovery_url: str
    expected_issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


@dataclass(frozen=True)
class OAuthProviderDependencies:
    linkedin_configuration: Callable[[], LinkedInConfiguration]
    http_client: Callable[..., Any]
    runtime_environment: Callable[[], str]
    production_environments: frozenset[str]
    logger: logging.Logger


_LINKEDIN_TOKEN_ERROR_CATEGORIES = {
    "invalid_client", "invalid_client_id", "invalid_grant",
    "invalid_redirect_uri", "invalid_request", "unauthorized_client",
}


def linkedin_token_error_category(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return "unexpected_response"
    category = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(category, str) and category in _LINKEDIN_TOKEN_ERROR_CATEGORIES:
        return category
    return "unexpected_response"


def linkedin_configuration_status(
    configuration: LinkedInConfiguration,
) -> dict[str, bool]:
    return {
        "client_id_configured": bool(configuration.client_id),
        "client_secret_configured": bool(configuration.client_secret),
        "redirect_uri_configured": bool(configuration.redirect_uri),
    }


def validate_linkedin_configuration(
    dependencies: OAuthProviderDependencies,
) -> None:
    configuration = dependencies.linkedin_configuration()
    if not (configuration.client_id and configuration.client_secret and configuration.redirect_uri):
        status = linkedin_configuration_status(configuration)
        dependencies.logger.error(
            "LinkedIn OAuth configuration incomplete client_id_configured=%s "
            "client_secret_configured=%s redirect_uri_configured=%s",
            status["client_id_configured"], status["client_secret_configured"],
            status["redirect_uri_configured"],
        )
        raise HTTPException(status_code=503, detail="LinkedIn OAuth is not configured.")
    parsed = urllib.parse.urlparse(configuration.redirect_uri)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        raise HTTPException(status_code=503, detail="LinkedIn OAuth is not configured.")
    if (
        dependencies.runtime_environment() in dependencies.production_environments
        and parsed.scheme != "https"
    ):
        raise HTTPException(status_code=503, detail="LinkedIn OAuth is not configured securely.")


async def exchange_linkedin_authorization_code(
    code: str,
    code_verifier: str | None,
    dependencies: OAuthProviderDependencies,
) -> dict[str, Any]:
    configuration = dependencies.linkedin_configuration()
    request_id = str(uuid.uuid4())
    try:
        async with dependencies.http_client(timeout=15.0) as client:
            token_data = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": configuration.redirect_uri,
                "client_id": configuration.client_id,
                "client_secret": configuration.client_secret,
            }
            if code_verifier:
                token_data["code_verifier"] = code_verifier
            response = await client.post(
                configuration.token_endpoint,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.RequestError as exc:
        dependencies.logger.warning(
            "LinkedIn OAuth token exchange transport failure request_id=%s exception_type=%s",
            request_id, type(exc).__name__,
        )
        raise HTTPException(status_code=502, detail="LinkedIn token exchange failed.") from exc
    if response.status_code < 200 or response.status_code >= 300:
        category = linkedin_token_error_category(response)
        dependencies.logger.warning(
            "LinkedIn OAuth token exchange rejected request_id=%s upstream_status=%s category=%s",
            request_id, response.status_code, category,
        )
        if category in {"invalid_client", "invalid_client_id"}:
            status = linkedin_configuration_status(configuration)
            dependencies.logger.warning(
                "LinkedIn OAuth provider rejected client credentials client_id_configured=%s "
                "client_secret_configured=%s redirect_uri_configured=%s",
                status["client_id_configured"], status["client_secret_configured"],
                status["redirect_uri_configured"],
            )
        raise HTTPException(status_code=400, detail="LinkedIn token exchange failed.")
    try:
        payload = response.json()
    except (ValueError, TypeError) as exc:
        dependencies.logger.warning(
            "LinkedIn OAuth token exchange invalid response request_id=%s upstream_status=%s category=unexpected_response",
            request_id, response.status_code,
        )
        raise HTTPException(status_code=502, detail="LinkedIn token exchange failed.") from exc
    id_token = payload.get("id_token") if isinstance(payload, dict) else None
    if not isinstance(id_token, str) or not id_token:
        dependencies.logger.warning(
            "LinkedIn OAuth token exchange invalid response request_id=%s upstream_status=%s category=missing_id_token",
            request_id, response.status_code,
        )
        raise HTTPException(status_code=502, detail="LinkedIn token exchange failed.")
    return payload


async def validate_linkedin_id_token(
    id_token: str,
    nonce: str,
    dependencies: OAuthProviderDependencies,
) -> dict[str, Any]:
    configuration = dependencies.linkedin_configuration()
    try:
        async with dependencies.http_client(timeout=10.0) as client:
            discovery_response = await client.get(configuration.discovery_url)
            discovery_response.raise_for_status()
            discovery = discovery_response.json()
            if (
                discovery.get("issuer") != configuration.expected_issuer
                or discovery.get("jwks_uri") != configuration.jwks_uri
                or "RS256" not in discovery.get("id_token_signing_alg_values_supported", [])
            ):
                raise ValueError("untrusted_discovery_metadata")
            jwks_response = await client.get(configuration.jwks_uri)
            jwks_response.raise_for_status()
            jwks = jwks_response.json()
        header = pyjwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("invalid_token_header")
        matching_key = next(key for key in jwks.get("keys", []) if key.get("kid") == header["kid"])
        claims = pyjwt.decode(
            id_token,
            pyjwt.PyJWK.from_dict(matching_key).key,
            algorithms=["RS256"],
            audience=configuration.client_id,
            issuer=configuration.expected_issuer,
            options={"require": ["iss", "sub", "aud", "iat", "exp"]},
        )
        nonce_claim_present = "nonce" in claims
        dependencies.logger.info(
            "LinkedIn ID token claims validated nonce_claim_present=%s", nonce_claim_present
        )
        if nonce_claim_present and not hmac.compare_digest(str(claims["nonce"]), nonce):
            raise ValueError("invalid_nonce")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ValueError("missing_subject")
        return claims
    except (httpx.HTTPError, ValueError, KeyError, StopIteration, pyjwt.PyJWTError) as exc:
        missing_claim = getattr(exc, "claim", None)
        dependencies.logger.warning(
            "LinkedIn ID token validation failed exception_type=%s missing_claim=%s",
            type(exc).__name__, missing_claim if isinstance(missing_claim, str) else "none",
        )
        raise HTTPException(status_code=400, detail="LinkedIn identity validation failed.") from exc


def google_profile_from_userinfo(userinfo: Any) -> dict[str, Any]:
    if not isinstance(userinfo, dict):
        raise HTTPException(status_code=400, detail="Google identity response is invalid.")
    subject = userinfo.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise HTTPException(status_code=400, detail="Google identity response is invalid.")
    email_verified = userinfo.get("email_verified") is True
    raw_email = userinfo.get("email")
    verified_email = raw_email.strip() if email_verified and isinstance(raw_email, str) and raw_email.strip() else None
    return {
        "name": userinfo.get("name") if isinstance(userinfo.get("name"), str) else "",
        "email": verified_email,
        "email_verified": email_verified,
        "picture": userinfo.get("picture") if isinstance(userinfo.get("picture"), str) else "",
        "google_id": subject.strip(),
    }


def linkedin_profile_from_claims(claims: dict[str, Any]) -> dict[str, Any]:
    verified_email = claims.get("email") if claims.get("email_verified") is True else None
    return {
        "name": claims.get("name") if isinstance(claims.get("name"), str) else "",
        "email": verified_email if isinstance(verified_email, str) else None,
        "email_verified": claims.get("email_verified") is True,
        "picture": claims.get("picture") if isinstance(claims.get("picture"), str) else "",
        "linkedin_id": claims["sub"],
    }
