"""Database-backed OAuth identity and local-development candidate workflows."""

from dataclasses import dataclass
import logging
import uuid
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


@dataclass(frozen=True)
class OAuthIdentityDependencies:
    session_local: Callable[[], Any]
    uuid_factory: Callable[[], str]
    logger: logging.Logger
    http_exception: Callable[..., Exception] = HTTPException


async def create_or_resolve_google_identity(
    db: Any,
    *,
    candidate_id: str,
    subject: str,
    verified_email: str,
    dependencies: OAuthIdentityDependencies,
) -> tuple[str, bool]:
    """Create a Google identity mapping or resolve its verified winner.

    The caller owns the surrounding transaction.  This function deliberately
    performs no commit, preserving the onboarding transaction boundary.
    """
    try:
        identity_result = await db.execute(
            text("""
            INSERT INTO oauth_identities
                (id, provider, provider_subject, candidate_id)
            VALUES
                (:id, 'google', :subject, :candidate_id)
            ON CONFLICT (provider, provider_subject) DO NOTHING
            RETURNING candidate_id
        """),
            {
                "id": dependencies.uuid_factory(),
                "subject": subject,
                "candidate_id": candidate_id,
            },
        )
    except IntegrityError as exc:
        await db.rollback()
        dependencies.logger.error(
            "Google identity creation failed category=schema_or_identity_conflict"
        )
        raise dependencies.http_exception(
            status_code=503,
            detail="Google registration is temporarily unavailable.",
        ) from exc

    if identity_result.fetchone():
        return candidate_id, True

    await db.rollback()
    winner_result = await db.execute(
        text("""
        SELECT oi.candidate_id, c.email
        FROM oauth_identities oi
        JOIN candidates c ON c.id = oi.candidate_id
        WHERE oi.provider = 'google'
          AND oi.provider_subject = :subject
        LIMIT 1
    """),
        {"subject": subject},
    )
    winner = winner_result.fetchone()
    if (
        not winner
        or not isinstance(winner[1], str)
        or winner[1].strip().casefold() != verified_email.strip().casefold()
    ):
        raise dependencies.http_exception(
            status_code=409,
            detail="This Google identity cannot be linked automatically.",
        )
    return str(winner[0]), False


async def find_or_create_local_candidate(
    email: str,
    dependencies: OAuthIdentityDependencies,
) -> tuple[str, bool]:
    async with dependencies.session_local() as db:
        result = await db.execute(
            text("""
                SELECT id, name, phone, summary, parsing_status
                FROM candidates
                WHERE lower(email) = :email
                LIMIT 1
            """),
            {"email": email},
        )
        existing = result.fetchone()
        if existing:
            if len(existing) == 1:
                return str(existing[0]), False
            complete = bool(
                existing[1]
                and existing[2]
                and existing[3]
                and existing[4] == "completed"
            )
            return str(existing[0]), not complete

        candidate_id = dependencies.uuid_factory()
        await db.execute(
            text("""
                INSERT INTO candidates
                    (id, email, source, created_by_source, updated_by_source,
                     parsing_status, created_at, updated_at)
                VALUES
                    (:id, :email, 'eve', 'local_development',
                     'local_development', 'pending', now(), now())
            """),
            {"id": candidate_id, "email": email},
        )
        await db.commit()
        return candidate_id, True


async def resolve_google_identity(
    profile: dict[str, Any],
    dependencies: OAuthIdentityDependencies,
) -> tuple[str | None, bool]:
    async with dependencies.session_local() as db:
        identity_result = await db.execute(
            text("""
            SELECT c.id, c.name, c.phone, c.summary, c.parsing_status
            FROM oauth_identities oi
            JOIN candidates c ON c.id = oi.candidate_id
            WHERE oi.provider = 'google' AND oi.provider_subject = :subject
            LIMIT 1
        """),
            {"subject": profile["google_id"]},
        )
        existing = identity_result.mappings().fetchone()
        if existing:
            complete = bool(
                existing["name"]
                and existing["phone"]
                and existing["summary"]
                and existing["parsing_status"] == "completed"
            )
            return str(existing["id"]), not complete
        return None, False


async def find_or_create_linkedin_candidate(
    claims: dict[str, Any],
    profile_from_claims: Callable[[dict[str, Any]], dict[str, Any]],
    dependencies: OAuthIdentityDependencies,
) -> tuple[str, bool]:
    subject = claims["sub"]
    profile = profile_from_claims(claims)
    async with dependencies.session_local() as db:
        existing_result = await db.execute(
            text("""
            SELECT c.id, c.name, c.phone, c.summary, c.parsing_status
            FROM oauth_identities oi
            JOIN candidates c ON c.id = oi.candidate_id
            WHERE oi.provider = 'linkedin' AND oi.provider_subject = :subject
            LIMIT 1
        """),
            {"subject": subject},
        )
        existing = existing_result.mappings().fetchone()
        if existing:
            complete = bool(
                existing["name"]
                and existing["phone"]
                and existing["summary"]
                and existing["parsing_status"] == "completed"
            )
            return str(existing["id"]), not complete

        candidate_id = dependencies.uuid_factory()
        await db.execute(
            text("""
            INSERT INTO candidates
                (id, name, email, source, created_by_source, updated_by_source,
                 parsing_status, created_at, updated_at)
            VALUES
                (:id, :name, :email, 'eve', 'linkedin_oidc', 'linkedin_oidc',
                 'pending', now(), now())
        """),
            {
                "id": candidate_id,
                "name": profile["name"] or None,
                "email": profile["email"],
            },
        )
        identity_result = await db.execute(
            text("""
            INSERT INTO oauth_identities (id, provider, provider_subject, candidate_id)
            VALUES (:id, 'linkedin', :subject, :candidate_id)
            ON CONFLICT (provider, provider_subject) DO NOTHING
            RETURNING candidate_id
        """),
            {
                "id": dependencies.uuid_factory(),
                "subject": subject,
                "candidate_id": candidate_id,
            },
        )
        created = identity_result.fetchone()
        if not created:
            await db.rollback()
            winner_result = await db.execute(
                text("""
                SELECT candidate_id FROM oauth_identities
                WHERE provider = 'linkedin' AND provider_subject = :subject
            """),
                {"subject": subject},
            )
            winner = winner_result.fetchone()
            if not winner:
                raise HTTPException(status_code=503, detail="Unable to establish LinkedIn identity.")
            return str(winner[0]), True
        await db.commit()
        return candidate_id, True
