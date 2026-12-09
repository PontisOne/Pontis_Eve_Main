"""Candidate profile persistence owned outside the FastAPI composition module.

The service deliberately receives runtime collaborators from the application
composition layer.  This preserves the existing session, cache, exception and
projection contracts without importing ``server.py`` or creating infrastructure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import text


@dataclass(frozen=True)
class ProfilePersistenceDependencies:
    session_local: Callable[..., Any]
    profile_cache: Any
    parse_raw_data: Callable[[Any], dict]
    normalize_frontend: Callable[[dict], dict]
    build_missing_questions: Callable[[dict, dict | None], Any]
    http_exception: Callable[..., Exception]
    get_candidate_row_callback: Callable[[str], Any] | None = None
    load_certificates_callback: Callable[[str], Any] | None = None
    # Adds prompt-first Eve state (run status, jobs gate, Vapi context and the
    # pending manual-edit overlay) to the payload: (candidate_id, payload, row).
    enrich_payload_callback: Callable[[str, dict, dict], Any] | None = None


async def get_candidate_row(
    candidate_id: str, dependencies: ProfilePersistenceDependencies
) -> dict:
    cached = await dependencies.profile_cache.get(candidate_id)
    if cached:
        return cached
    async with dependencies.session_local() as db:
        row = await db.execute(
            text("SELECT * FROM candidates WHERE id = :cid LIMIT 1"),
            {"cid": candidate_id},
        )
        result = row.mappings().fetchone()
    if not result:
        raise dependencies.http_exception(status_code=404, detail="Candidate not found.")
    candidate = dict(result)
    try:
        async with dependencies.session_local() as db:
            active = await db.execute(
                text(
                    """
                    SELECT expires_at FROM candidate_subscriptions
                    WHERE candidate_id = :cid AND status = 'active' AND expires_at > now()
                    ORDER BY expires_at DESC LIMIT 1
                    """
                ),
                {"cid": candidate_id},
            )
            expires_at = active.scalar()
        candidate["subscription_active"] = bool(expires_at)
        candidate["subscription_status"] = "active" if expires_at else "free"
    except Exception:
        candidate["subscription_active"] = False
    await dependencies.profile_cache.set(candidate_id, candidate)
    return candidate


async def get_candidate_row_for_update(
    db: Any, candidate_id: str, dependencies: ProfilePersistenceDependencies
) -> dict:
    statement = "SELECT * FROM candidates WHERE id = :cid LIMIT 1"
    bind = getattr(db, "bind", None)
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "postgresql":
        statement += " FOR UPDATE"
    result = await db.execute(text(statement), {"cid": candidate_id})
    row = result.mappings().fetchone()
    if not row:
        raise dependencies.http_exception(status_code=404, detail="Candidate not found.")
    return dict(row)


async def load_candidate_certificates(
    candidate_id: str, dependencies: ProfilePersistenceDependencies
) -> list[dict]:
    async with dependencies.session_local() as db:
        rows = await db.execute(
            text(
                "SELECT id, file_name, file_path "
                "FROM candidate_certificates "
                "WHERE candidate_id = :cid "
                "ORDER BY created_at ASC"
            ),
            {"cid": candidate_id},
        )
        result = rows.fetchall()
    return [{"id": str(row[0]), "file_name": row[1], "file_path": row[2]} for row in result]


async def get_candidate_profile_payload(
    candidate_id: str, dependencies: ProfilePersistenceDependencies
) -> dict:
    row = (
        await dependencies.get_candidate_row_callback(candidate_id)
        if dependencies.get_candidate_row_callback is not None
        else await get_candidate_row(candidate_id, dependencies)
    )
    enriched = dict(row)
    enriched["candidate_certificates"] = (
        await dependencies.load_certificates_callback(candidate_id)
        if dependencies.load_certificates_callback is not None
        else await load_candidate_certificates(candidate_id, dependencies)
    )
    async with dependencies.session_local() as db:
        result = await db.execute(
            text("SELECT * FROM candidate_preferences WHERE candidate_id = :cid LIMIT 1"),
            {"cid": candidate_id},
        )
        prefs = result.mappings().fetchone()
    enriched["_prefs_row"] = dict(prefs) if prefs else None
    payload = dependencies.normalize_frontend(enriched)
    payload["missing_questions"] = await dependencies.build_missing_questions(
        enriched, enriched["_prefs_row"]
    )
    if dependencies.enrich_payload_callback is not None:
        await dependencies.enrich_payload_callback(candidate_id, payload, enriched)
    return payload
