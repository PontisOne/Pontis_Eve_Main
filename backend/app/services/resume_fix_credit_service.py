from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy import text


@dataclass(frozen=True)
class ResumeFixCreditDependencies:
    session_local: Callable[[], Any]
    product_current_date: Callable[[], date]
    has_active_subscription: Callable[[dict], bool]
    free_daily_credits: int
    initial_credits: int
    credit_cost: int
    http_exception: Callable[..., Exception] = HTTPException
    logger: logging.Logger | None = None


def _insufficient(dependencies: ResumeFixCreditDependencies, remaining: int | None = None) -> Exception:
    detail: dict[str, Any] = {
        "code": "resume_fix_credits_insufficient",
        "message": "Upgrade your plan to keep using Fix My Resume.",
    }
    if remaining is not None:
        detail["remaining_credits"] = remaining
    return dependencies.http_exception(status_code=403, detail=detail)


async def claim_resume_fix_credits(
    candidate_id: str,
    candidate: dict,
    usage_date: date | None,
    dependencies: ResumeFixCreditDependencies,
) -> dict:
    if dependencies.has_active_subscription(candidate):
        return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}
    usage_date = usage_date or dependencies.product_current_date()
    async with dependencies.session_local() as db:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-credits:{candidate_id}"},
        )
        await db.execute(
            text("""
                INSERT INTO candidate_resume_fix_credit_balances
                    (candidate_id, starter_credits_remaining)
                VALUES (:cid, :starter_credits)
                ON CONFLICT (candidate_id) DO NOTHING
            """),
            {"cid": candidate_id, "starter_credits": dependencies.initial_credits},
        )
        starter_remaining = (await db.execute(
            text("""
                SELECT starter_credits_remaining
                FROM candidate_resume_fix_credit_balances
                WHERE candidate_id = :cid
            """),
            {"cid": candidate_id},
        )).scalar() or 0

        if starter_remaining >= dependencies.credit_cost:
            remaining = (await db.execute(
                text("""
                    UPDATE candidate_resume_fix_credit_balances
                    SET starter_credits_remaining = starter_credits_remaining - :cost
                    WHERE candidate_id = :cid
                      AND starter_credits_remaining >= :cost
                    RETURNING starter_credits_remaining
                """),
                {"cid": candidate_id, "cost": dependencies.credit_cost},
            )).scalar()
            if remaining is None:
                raise _insufficient(dependencies, 0)
            claim_id = str((await db.execute(
                text("""
                    INSERT INTO candidate_resume_fix_credit_claims
                        (candidate_id, usage_date, credit_source)
                    VALUES (:cid, :usage_date, 'starter') RETURNING id
                """),
                {"cid": candidate_id, "usage_date": usage_date},
            )).scalar())
            if remaining < dependencies.credit_cost:
                daily_used = ((await db.execute(
                    text("""
                        SELECT COUNT(*) FROM candidate_resume_fix_credit_claims
                        WHERE candidate_id = :cid AND usage_date = :usage_date
                          AND credit_source = 'daily'
                    """),
                    {"cid": candidate_id, "usage_date": usage_date},
                )).scalar() or 0) * dependencies.credit_cost
                await db.commit()
                return {"claim_id": claim_id, "remaining_credits": max(0, dependencies.free_daily_credits - daily_used), "credit_phase": "daily", "is_subscribed": False}
            await db.commit()
            return {"claim_id": claim_id, "remaining_credits": remaining, "credit_phase": "starter", "is_subscribed": False}

        used_credits = ((await db.execute(
            text("""
                SELECT COUNT(*) FROM candidate_resume_fix_credit_claims
                WHERE candidate_id = :cid AND usage_date = :usage_date
                  AND credit_source = 'daily'
            """),
            {"cid": candidate_id, "usage_date": usage_date},
        )).scalar() or 0) * dependencies.credit_cost
        remaining = max(0, dependencies.free_daily_credits - used_credits)
        if remaining < dependencies.credit_cost:
            raise _insufficient(dependencies, remaining)
        claim_id = (await db.execute(
            text("""
                INSERT INTO candidate_resume_fix_credit_claims
                    (candidate_id, usage_date, credit_source)
                VALUES (:cid, :usage_date, 'daily') RETURNING id
            """),
            {"cid": candidate_id, "usage_date": usage_date},
        )).scalar()
        await db.commit()
    return {"claim_id": str(claim_id), "remaining_credits": remaining - dependencies.credit_cost, "credit_phase": "daily", "is_subscribed": False}


async def get_resume_fix_credit_balance(
    candidate_id: str,
    candidate: dict,
    usage_date: date | None,
    dependencies: ResumeFixCreditDependencies,
) -> dict:
    if dependencies.has_active_subscription(candidate):
        return {"remaining_credits": None, "is_subscribed": True}
    usage_date = usage_date or dependencies.product_current_date()
    async with dependencies.session_local() as db:
        await db.execute(
            text("""
                INSERT INTO candidate_resume_fix_credit_balances
                    (candidate_id, starter_credits_remaining)
                VALUES (:cid, :starter_credits)
                ON CONFLICT (candidate_id) DO NOTHING
            """),
            {"cid": candidate_id, "starter_credits": dependencies.initial_credits},
        )
        starter_remaining = (await db.execute(
            text("""
                SELECT starter_credits_remaining
                FROM candidate_resume_fix_credit_balances
                WHERE candidate_id = :cid
            """),
            {"cid": candidate_id},
        )).scalar() or 0
        if starter_remaining >= dependencies.credit_cost:
            await db.commit()
            return {"remaining_credits": starter_remaining, "credit_phase": "starter", "is_subscribed": False}
        used_credits = ((await db.execute(
            text("""
                SELECT COUNT(*) FROM candidate_resume_fix_credit_claims
                WHERE candidate_id = :cid AND usage_date = :usage_date
                  AND credit_source = 'daily'
            """),
            {"cid": candidate_id, "usage_date": usage_date},
        )).scalar() or 0) * dependencies.credit_cost
        await db.commit()
    return {"remaining_credits": max(0, dependencies.free_daily_credits - used_credits), "credit_phase": "daily", "is_subscribed": False}


async def validate_resume_fix_credit_claim(
    candidate_id: str,
    candidate: dict,
    claim_id: str | None,
    rec_id: str | None,
    dependencies: ResumeFixCreditDependencies,
) -> None:
    if dependencies.has_active_subscription(candidate):
        return
    claim_present = bool(claim_id)
    claim_format_valid = False
    candidate_match = False
    already_consumed = False
    if claim_present:
        try:
            uuid.UUID(str(claim_id))
            claim_format_valid = True
        except (ValueError, TypeError, AttributeError):
            pass
    if claim_format_valid:
        async with dependencies.session_local() as db:
            if rec_id:
                inspected = await db.execute(text("""
                    SELECT c.id, c.candidate_id, c.consumed_at,
                           c.entitlement_id, e.candidate_id AS entitlement_candidate_id,
                           e.job_id, cjr.job_id AS canonical_job_id
                    FROM candidate_resume_fix_credit_claims c
                    JOIN candidate_resume_fix_entitlements e ON e.id = c.entitlement_id
                    JOIN candidate_job_recommendations cjr ON cjr.id = :rid
                    WHERE c.id = :claim_id
                """), {"claim_id": claim_id, "rid": rec_id})
            else:
                inspected = await db.execute(text("""
                    SELECT candidate_id, consumed_at
                    FROM candidate_resume_fix_credit_claims
                    WHERE id = :claim_id
                """), {"claim_id": claim_id})
            row = inspected.first()
            if row is not None:
                row_candidate_id = row[0] if not rec_id else row[1]
                consumed_at = row[1] if not rec_id else row[2]
                candidate_match = str(row_candidate_id) == str(candidate_id)
                already_consumed = consumed_at is not None

    def log_diagnostic(result: str) -> None:
        if dependencies.logger:
            dependencies.logger.info(
                "resume_fix_claim_diagnostic candidate_id=%s claim_present=%s claim_format_valid=%s candidate_match=%s already_consumed=%s validation_result=%s",
                candidate_id, str(claim_present).lower(), str(claim_format_valid).lower(),
                str(candidate_match).lower(), str(already_consumed).lower(), result,
            )

    if not claim_format_valid:
        log_diagnostic("failure")
        raise _insufficient(dependencies)
    recommendation_validation = ""
    if rec_id:
        recommendation_validation = """
              AND EXISTS (
                SELECT 1
                FROM candidate_resume_fix_entitlements AS e
                INNER JOIN candidate_job_recommendations AS cjr ON cjr.id = :rec_id
                WHERE e.id = c.entitlement_id
                  AND e.candidate_id = :cid
                  AND e.job_id = cjr.job_id
                  AND cjr.candidate_id = :cid
              )
        """
    async with dependencies.session_local() as db:
        result = await db.execute(text(f"""
            UPDATE candidate_resume_fix_credit_claims c SET consumed_at = now()
            WHERE c.id = :claim_id AND c.candidate_id = :cid AND c.consumed_at IS NULL
              {recommendation_validation}
            RETURNING id
        """), {"claim_id": claim_id, "cid": candidate_id, "rec_id": rec_id})
        if result.scalar() is None:
            log_diagnostic("failure")
            raise _insufficient(dependencies)
        await db.commit()
    log_diagnostic("success")


async def claim_resume_fix_entitlement(
    candidate_id: str,
    candidate: dict,
    rec_id: str,
    usage_date: date | None,
    dependencies: ResumeFixCreditDependencies,
) -> dict:
    usage_date = usage_date or dependencies.product_current_date()
    async with dependencies.session_local() as db:
        canonical = await db.execute(text("""
            SELECT cjr.id AS recommendation_id, cjr.job_id
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid LIMIT 1
        """), {"rid": rec_id, "cid": candidate_id})
        job = canonical.mappings().first()
        if not job:
            raise dependencies.http_exception(status_code=404, detail="Recommendation not found.")
        job_id, recommendation_id = job["job_id"], job["recommendation_id"]
        if dependencies.has_active_subscription(candidate):
            return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"), {"lock_key": f"resume-fix-entitlement:{candidate_id}:{job_id}"})
        entitlement = (await db.execute(text("""
            SELECT id FROM candidate_resume_fix_entitlements
            WHERE candidate_id = :cid AND job_id = :jid FOR UPDATE
        """), {"cid": candidate_id, "jid": job_id})).scalar()
        if entitlement:
            unused = (await db.execute(text("""
                SELECT id FROM candidate_resume_fix_credit_claims
                WHERE entitlement_id = :eid AND candidate_id = :cid
                  AND consumed_at IS NULL ORDER BY created_at LIMIT 1
            """), {"eid": entitlement, "cid": candidate_id})).scalar()
            if unused:
                await db.commit()
                return {"claim_id": str(unused), "remaining_credits": None, "is_subscribed": False}
            claim_id = (await db.execute(text("""
                INSERT INTO candidate_resume_fix_credit_claims
                    (candidate_id, usage_date, credit_source, entitlement_id, claim_kind, credit_cost)
                VALUES (:cid, :usage_date, 'entitlement_repeat', :eid, 'editor_repeat', 0)
                RETURNING id
            """), {"cid": candidate_id, "usage_date": usage_date, "eid": entitlement})).scalar()
            await db.commit()
            return {"claim_id": str(claim_id), "remaining_credits": None, "is_subscribed": False}
        await db.execute(text("""
            INSERT INTO candidate_resume_fix_credit_balances (candidate_id, starter_credits_remaining)
            VALUES (:cid, :starter) ON CONFLICT (candidate_id) DO NOTHING
        """), {"cid": candidate_id, "starter": dependencies.initial_credits})
        starter = (await db.execute(text("""
            SELECT starter_credits_remaining FROM candidate_resume_fix_credit_balances
            WHERE candidate_id = :cid FOR UPDATE
        """), {"cid": candidate_id})).scalar() or 0
        source, remaining = "starter", starter
        if starter >= dependencies.credit_cost:
            remaining = (await db.execute(text("""
                UPDATE candidate_resume_fix_credit_balances
                SET starter_credits_remaining = starter_credits_remaining - :cost
                WHERE candidate_id = :cid AND starter_credits_remaining >= :cost
                RETURNING starter_credits_remaining
            """), {"cid": candidate_id, "cost": dependencies.credit_cost})).scalar()
        else:
            used = (await db.execute(text("""
                SELECT COUNT(*) FROM candidate_resume_fix_credit_claims
                WHERE candidate_id = :cid AND usage_date = :usage_date AND credit_source = 'daily'
            """), {"cid": candidate_id, "usage_date": usage_date})).scalar() or 0
            remaining = dependencies.free_daily_credits - used * dependencies.credit_cost
            if remaining < dependencies.credit_cost:
                raise _insufficient(dependencies, max(0, remaining))
            source = "daily"
        if remaining is None:
            raise _insufficient(dependencies, 0)
        entitlement = (await db.execute(text("""
            INSERT INTO candidate_resume_fix_entitlements (candidate_id, job_id, recommendation_id)
            VALUES (:cid, :jid, :rid) RETURNING id
        """), {"cid": candidate_id, "jid": job_id, "rid": recommendation_id})).scalar()
        claim_id = (await db.execute(text("""
            INSERT INTO candidate_resume_fix_credit_claims
                (candidate_id, usage_date, credit_source, entitlement_id, claim_kind, credit_cost)
            VALUES (:cid, :usage_date, :source, :eid, 'charged', :cost) RETURNING id
        """), {"cid": candidate_id, "usage_date": usage_date, "source": source, "eid": entitlement, "cost": dependencies.credit_cost})).scalar()
        await db.execute(text("UPDATE candidate_resume_fix_entitlements SET first_claim_id = :claim WHERE id = :eid"), {"claim": claim_id, "eid": entitlement})
        await db.commit()
    return {"claim_id": str(claim_id), "remaining_credits": remaining - dependencies.credit_cost if source == "daily" else remaining, "credit_phase": source, "is_subscribed": False}
