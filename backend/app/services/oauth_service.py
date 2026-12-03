"""OAuth transaction storage and one-time exchange lifecycle."""

from dataclasses import dataclass
import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import uuid
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy import text


@dataclass(frozen=True)
class OAuthTransactionDependencies:
    session_local: Callable[[], Any]
    state_ttl_seconds: Callable[[], int]
    exchange_ttl_seconds: Callable[[], int]
    logger: logging.Logger
    storage_error: Callable[[str, Exception], HTTPException]
    schedule_cleanup: Callable[[], None]
    uuid_factory: Callable[[], str] = lambda: str(uuid.uuid4())
    token_urlsafe: Callable[[int], str] = secrets.token_urlsafe


def oauth_lookup_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def create_oauth_transaction(
    provider: str,
    state: str,
    pkce_verifier: str,
    dependencies: OAuthTransactionDependencies,
) -> str:
    transaction_id = dependencies.uuid_factory()
    try:
        async with dependencies.session_local() as db:
            await db.execute(
                text("""
                INSERT INTO oauth_transactions
                    (id, provider, state_hash, pkce_verifier, state_expires_at)
                VALUES
                    (:id, :provider, :state_hash, :pkce_verifier,
                     now() + (:ttl_seconds * interval '1 second'))
            """),
                {
                    "id": transaction_id,
                    "provider": provider,
                    "state_hash": oauth_lookup_hash(state),
                    "pkce_verifier": pkce_verifier,
                    "ttl_seconds": dependencies.state_ttl_seconds(),
                },
            )
            await db.commit()
    except Exception as exc:
        raise dependencies.storage_error("create_state", exc) from exc
    dependencies.logger.info(
        "OAuth state transaction created provider=%s transaction_id=%s ttl_seconds=%s",
        provider,
        transaction_id,
        dependencies.state_ttl_seconds(),
    )
    dependencies.schedule_cleanup()
    return transaction_id


async def consume_oauth_transaction(
    provider: str,
    returned_state: str | None,
    stored_state: str | None,
    dependencies: OAuthTransactionDependencies,
    request_id: str | None = None,
) -> tuple[str, str]:
    request_id = request_id or dependencies.uuid_factory()
    if not returned_state:
        dependencies.logger.warning(
            "OAuth state rejected provider=%s request_id=%s category=missing_query_state",
            provider, request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    if not stored_state:
        dependencies.logger.warning(
            "OAuth state rejected provider=%s request_id=%s category=missing_state_cookie",
            provider, request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    if not hmac.compare_digest(returned_state, stored_state):
        dependencies.logger.warning(
            "OAuth state rejected provider=%s request_id=%s category=state_cookie_mismatch",
            provider, request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    try:
        async with dependencies.session_local() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET state_consumed_at = now(), updated_at = now()
                WHERE provider = :provider
                  AND state_hash = :state_hash
                  AND state_consumed_at IS NULL
                  AND state_expires_at > now()
                RETURNING id, pkce_verifier
            """),
                {"provider": provider, "state_hash": oauth_lookup_hash(returned_state)},
            )
            row = result.mappings().fetchone()
            failure_reason = None
            if not row:
                diagnostic = await db.execute(
                    text("""
                    SELECT
                        state_expires_at <= now() AS expired,
                        state_consumed_at IS NOT NULL AS already_used
                    FROM oauth_transactions
                    WHERE provider = :provider AND state_hash = :state_hash
                    LIMIT 1
                """),
                    {"provider": provider, "state_hash": oauth_lookup_hash(returned_state)},
                )
                diagnostic_row = diagnostic.mappings().fetchone()
                if not diagnostic_row:
                    failure_reason = "state_missing"
                elif diagnostic_row.get("already_used"):
                    failure_reason = "state_already_used"
                elif diagnostic_row.get("expired"):
                    failure_reason = "state_expired"
                else:
                    failure_reason = "state_rejected"
            await db.commit()
    except Exception as exc:
        raise dependencies.storage_error("consume_state", exc) from exc
    if not row:
        dependencies.logger.warning(
            "OAuth state rejected provider=%s request_id=%s transaction_id=%s category=%s",
            provider, request_id, "unknown", failure_reason,
        )
        raise HTTPException(status_code=400, detail="Invalid or replayed OAuth state.")
    verifier = row.get("pkce_verifier")
    if not isinstance(verifier, str) or not verifier:
        dependencies.logger.warning(
            "OAuth state rejected provider=%s request_id=%s category=missing_pkce_verifier",
            provider, request_id,
        )
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.")
    transaction_id = str(row["id"])
    dependencies.logger.info(
        "OAuth state consumed provider=%s request_id=%s transaction_id=%s",
        provider, request_id, transaction_id,
    )
    return transaction_id, verifier


async def create_oauth_exchange(
    transaction_id: str,
    payload: dict[str, Any],
    dependencies: OAuthTransactionDependencies,
) -> str:
    code = dependencies.token_urlsafe(32)
    try:
        async with dependencies.session_local() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET exchange_code_hash = :code_hash,
                    exchange_payload = CAST(:payload AS jsonb),
                    exchange_expires_at = now() + (:ttl_seconds * interval '1 second'),
                    updated_at = now()
                WHERE id = :transaction_id
                  AND state_consumed_at IS NOT NULL
                  AND exchange_code_hash IS NULL
                RETURNING id
            """),
                {
                    "transaction_id": transaction_id,
                    "code_hash": oauth_lookup_hash(code),
                    "payload": json.dumps(payload),
                    "ttl_seconds": dependencies.exchange_ttl_seconds(),
                },
            )
            row = result.fetchone()
            await db.commit()
    except Exception as exc:
        raise dependencies.storage_error("create_exchange", exc) from exc
    if not row:
        dependencies.logger.error("OAuth exchange creation rejected category=invalid_transaction")
        raise HTTPException(status_code=400, detail="Invalid OAuth exchange.")
    dependencies.schedule_cleanup()
    return code


async def consume_oauth_exchange(
    exchange_code: str,
    dependencies: OAuthTransactionDependencies,
) -> dict[str, Any]:
    try:
        async with dependencies.session_local() as db:
            result = await db.execute(
                text("""
                UPDATE oauth_transactions
                SET exchange_consumed_at = now(), updated_at = now()
                WHERE exchange_code_hash = :code_hash
                  AND exchange_consumed_at IS NULL
                  AND exchange_expires_at > now()
                RETURNING exchange_payload
            """),
                {"code_hash": oauth_lookup_hash(exchange_code)},
            )
            row = result.mappings().fetchone()
            await db.commit()
    except Exception as exc:
        raise dependencies.storage_error("consume_exchange", exc) from exc
    if not row:
        raise HTTPException(status_code=400, detail="Invalid or expired sign-in exchange.")
    payload = row.get("exchange_payload")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid or expired sign-in exchange.")
    return payload


async def cleanup_expired_oauth_transactions(
    dependencies: OAuthTransactionDependencies,
) -> None:
    try:
        async with dependencies.session_local() as db:
            await db.execute(text(
                """\n                DELETE FROM oauth_transactions\n                WHERE state_expires_at < now() - interval '1 hour'\n                  AND (exchange_expires_at IS NULL OR exchange_expires_at < now() - interval '1 hour')\n            """
            ))
            await db.commit()
    except Exception as exc:
        dependencies.logger.warning(
            "OAuth transaction cleanup failed exception_type=%s", type(exc).__name__
        )


def schedule_oauth_cleanup(cleanup: Callable[[], Any]) -> None:
    try:
        asyncio.get_running_loop().create_task(cleanup())
    except RuntimeError:
        pass
