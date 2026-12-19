"""Candidate billing, entitlement and quota ownership."""

import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from sqlalchemy import text

from app.job_ingestion.lifecycle import candidate_visible_where

logger = logging.getLogger(__name__)
SessionLocal = None
_parse_raw_data = None
_get_candidate_row = None
_authorize_candidate = None

def configure_dependencies(dependencies: dict[str, Any]) -> None:
    """Bind shared infrastructure and compatibility callbacks."""
    names = {
        "SessionLocal", "logger", "_parse_raw_data", "_get_candidate_row",
        "_authorize_candidate", "_product_current_date",
        "_has_active_subscription", "_daily_job_limit_reached",
        "_claim_resume_fix_credits", "_ensure_candidate_billing_tables",
        "_razorpay_credentials", "_activate_candidate_subscription",
        "_get_resume_fix_credit_balance", "_validate_resume_fix_credit_claim",
        "_claim_resume_fix_entitlement", "_claim_daily_job_access",
    }
    names.update(name for name in dependencies if name.isupper())
    for name in names:
        if name in dependencies:
            globals()[name] = dependencies[name]

CREATE_DAILY_JOB_ACCESS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_daily_job_access (\n    c"
    "andidate_id       UUID NOT NULL REFERENCES candidates(id) ON D"
    "ELETE CASCADE,\n    recommendation_id  UUID NOT NULL REFERENCES"
    " candidate_job_recommendations(id) ON DELETE CASCADE,\n    acce"
    "ss_date        DATE NOT NULL,\n    accessed_at        TIMESTAMP"
    "TZ NOT NULL DEFAULT now(),\n    PRIMARY KEY (candidate_id, reco"
    "mmendation_id, access_date)\n)\n"
)

CREATE_DAILY_JOB_ACCESS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_cdja_candidate_date
ON candidate_daily_job_access (candidate_id, access_date)
"""

FREE_DAILY_RESUME_FIX_CREDITS = 10

INITIAL_RESUME_FIX_CREDITS = 100

RESUME_FIX_CREDIT_COST = 3

CREATE_RESUME_FIX_CREDITS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_resume_fix_credit_claims"
    " (\n    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    cand"
    "idate_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CAS"
    "CADE,\n    usage_date DATE NOT NULL,\n    credit_source TEXT NOT"
    " NULL DEFAULT 'daily',\n    created_at TIMESTAMPTZ NOT NULL DEF"
    "AULT now(),\n    consumed_at TIMESTAMPTZ\n)\n"
)

CREATE_RESUME_FIX_CREDIT_BALANCES_TABLE = """
CREATE TABLE IF NOT EXISTS candidate_resume_fix_credit_balances (
    candidate_id UUID PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,
    starter_credits_remaining INTEGER NOT NULL DEFAULT 100,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (starter_credits_remaining >= 0)
)
"""

ALTER_RESUME_FIX_CREDITS_ADD_CONSUMED_AT = (
    "\nALTER TABLE candidate_resume_fix_credit_claims\nADD COLUMN IF "
    "NOT EXISTS consumed_at TIMESTAMPTZ\n"
)

ALTER_RESUME_FIX_CREDITS_ADD_SOURCE = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS credit_source TEXT NOT NULL DEFAULT 'daily'
"""

CREATE_RESUME_FIX_ENTITLEMENTS_TABLE = (
    "\nCREATE TABLE IF NOT EXISTS candidate_resume_fix_entitlements "
    "(\n    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),\n    candi"
    "date_id UUID NOT NULL REFERENCES candidates(id) ON DELETE CASC"
    "ADE,\n    job_id UUID NOT NULL REFERENCES job_descriptions(id) "
    "ON DELETE CASCADE,\n    recommendation_id UUID REFERENCES candi"
    "date_job_recommendations(id) ON DELETE SET NULL,\n    first_cla"
    "im_id UUID REFERENCES candidate_resume_fix_credit_claims(id) O"
    "N DELETE SET NULL,\n    created_at TIMESTAMPTZ NOT NULL DEFAULT"
    " now(),\n    UNIQUE (candidate_id, job_id)\n)\n"
)

ALTER_RESUME_FIX_CLAIMS_ADD_ENTITLEMENT = (
    "\nALTER TABLE candidate_resume_fix_credit_claims\nADD COLUMN"
    " IF NOT EXISTS entitlement_id UUID REFERENCES candidate_re"
    "sume_fix_entitlements(id) ON DELETE SET NULL\n"
)

ALTER_RESUME_FIX_CLAIMS_ADD_KIND = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS claim_kind TEXT NOT NULL DEFAULT 'charged'
"""

ALTER_RESUME_FIX_CLAIMS_ADD_COST = """
ALTER TABLE candidate_resume_fix_credit_claims
ADD COLUMN IF NOT EXISTS credit_cost INTEGER NOT NULL DEFAULT 3
"""

CREATE_RESUME_FIX_CREDITS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_crfcc_candidate_date
ON candidate_resume_fix_credit_claims (candidate_id, usage_date)
"""

FREE_DAILY_JOB_LIMIT = 3

PRODUCT_TIMEZONE = os.environ.get("PRODUCT_TIMEZONE", "Asia/Kolkata")

def _product_current_date():
    """Return the product calendar date stored in daily job-access records."""
    return datetime.now(ZoneInfo(PRODUCT_TIMEZONE)).date()

def _has_active_subscription(candidate: dict) -> bool:
    """Read subscription state from the existing candidate record/profile payload."""
    raw_data = _parse_raw_data(candidate.get("raw_data"))
    subscription = _parse_raw_data(raw_data.get("subscription"))
    sources = (candidate, raw_data, subscription)
    if any(
        source.get(key) is True
        for source in sources
        for key in ("subscription_active", "is_subscribed", "is_active")
    ):
        return True
    statuses = [
        candidate.get("subscription_status"),
        raw_data.get("subscription_status"),
        subscription.get("status"),
    ]
    return any(
        str(status).lower() in {"active", "trialing", "trial"}
        for status in statuses
        if status is not None
    )

def _daily_job_limit_reached(used: int, request_more: bool) -> bool:
    return request_more and used >= FREE_DAILY_JOB_LIMIT

async def _claim_resume_fix_credits(
    candidate_id: str, candidate: dict, usage_date=None
) -> dict:
    """Atomically reserve three credits for one free-plan resume-fix click."""
    if _has_active_subscription(candidate):
        return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}

    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        # A candidate can have several browser tabs open, so all balance reads
        # and deductions happen under one lock rather than trusting the UI.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-credits:{candidate_id}"},
        )
        # The row is created lazily so candidates created before this feature
        # receive the same starter grant exactly once.
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balances "
                "(candidate_id, starter_credits_remaining)\n            VALUES ("
                ":cid, :starter_credits)\n            ON CONFLICT (candidate_id)"
                " DO NOTHING\n        "
            ),
            {"cid": candidate_id, "starter_credits": INITIAL_RESUME_FIX_CREDITS},
        )
        starter_result = await db.execute(
            text(
                "\n            SELECT starter_credits_remaining\n            FROM"
                " candidate_resume_fix_credit_balances\n            WHERE candid"
                "ate_id = :cid\n        "
            ),
            {"cid": candidate_id},
        )
        starter_remaining = starter_result.scalar() or 0

        if starter_remaining >= RESUME_FIX_CREDIT_COST:
            updated = await db.execute(
                text(f"""
                UPDATE candidate_resume_fix_credit_balances
                SET starter_credits_remaining = starter_credits_remaining - :cost
                WHERE candidate_id = :cid
                  AND starter_credits_remaining >= :cost
                RETURNING starter_credits_remaining
            """),
                {"cid": candidate_id, "cost": RESUME_FIX_CREDIT_COST},
            )
            remaining = updated.scalar()
            if remaining is None:
                # Defensive recheck for a non-standard database isolation mode.
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "resume_fix_credits_insufficient",
                        "message": "Upgrade your plan to keep using Fix My Resume.",
                        "remaining_credits": 0,
                    },
                )
            inserted = await db.execute(
                text(
                    "\n                INSERT INTO candidate_resume_fix_credit_claim"
                    "s (candidate_id, usage_date, credit_source)\n                VA"
                    "LUES (:cid, :usage_date, 'starter') RETURNING id\n            "
                ),
                {"cid": candidate_id, "usage_date": usage_date},
            )
            claim_id = str(inserted.scalar())
            # Surface the newly active daily balance immediately after the
            # last usable starter action, rather than showing an unusable 1–2.
            if remaining < RESUME_FIX_CREDIT_COST:
                daily_result = await db.execute(
                    text(
                        "\n                    SELECT COUNT(*) FROM candidate_resume"
                        "_fix_credit_claims\n                    WHERE candidate_id "
                        "= :cid AND usage_date = :usage_date AND credit_source = 'd"
                        "aily'\n                "
                    ),
                    {"cid": candidate_id, "usage_date": usage_date},
                )
                daily_used = (daily_result.scalar() or 0) * RESUME_FIX_CREDIT_COST
                await db.commit()
                return {
                    "claim_id": claim_id,
                    "remaining_credits": max(
                        0, FREE_DAILY_RESUME_FIX_CREDITS - daily_used
                    ),
                    "credit_phase": "daily",
                    "is_subscribed": False,
                }
            await db.commit()
            return {
                "claim_id": claim_id,
                "remaining_credits": remaining,
                "credit_phase": "starter",
                "is_subscribed": False,
            }

        # A leftover one or two starter credits cannot fund a 3-credit action.
        # At that point the non-carrying daily allowance becomes the usable pool.
        result = await db.execute(
            text(
                "\n            SELECT COUNT(*) FROM candidate_resume_fix_cre"
                "dit_claims\n            WHERE candidate_id = :cid AND usage"
                "_date = :usage_date AND credit_source = 'daily'\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        used_credits = (result.scalar() or 0) * RESUME_FIX_CREDIT_COST
        remaining = max(0, FREE_DAILY_RESUME_FIX_CREDITS - used_credits)
        if remaining < RESUME_FIX_CREDIT_COST:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                    "remaining_credits": remaining,
                },
            )
        inserted = await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_claims (c"
                "andidate_id, usage_date, credit_source)\n            VALUES (:c"
                "id, :usage_date, 'daily') RETURNING id\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        claim_id = inserted.scalar()
        await db.commit()
    return {
        "claim_id": str(claim_id),
        "remaining_credits": remaining - RESUME_FIX_CREDIT_COST,
        "credit_phase": "daily",
        "is_subscribed": False,
    }

RAZORPAY_PLAN_AMOUNT_PAISE = 300000

RAZORPAY_PLAN_NAME = "Eve Candidate — 3 months"

RAZORPAY_PLAN_ID = "candidate_3_month"

async def _ensure_candidate_billing_tables() -> None:
    """Keep the candidate payment ledger separate from recruiter subscriptions."""
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            CREATE TABLE IF NOT EXISTS candidate_subscription"
                "s (\n              id uuid PRIMARY KEY, candidate_id uuid NOT N"
                "ULL, plan_name text NOT NULL,\n              amount_paise integ"
                "er NOT NULL, status text NOT NULL, starts_at timestamptz,\n    "
                "          expires_at timestamptz, razorpay_order_id text UNIQU"
                "E, razorpay_payment_id text UNIQUE,\n              created_at t"
                "imestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT "
                "NULL DEFAULT now()\n            )\n        "
            )
        )
        await db.execute(
            text(
                "\n            CREATE TABLE IF NOT EXISTS candidate_payment_atte"
                "mpts (\n              id uuid PRIMARY KEY, candidate_id uuid NO"
                "T NULL, subscription_id uuid NOT NULL,\n              amount_pa"
                "ise integer NOT NULL, currency text NOT NULL DEFAULT 'INR', st"
                "atus text NOT NULL,\n              razorpay_order_id text UNIQU"
                "E NOT NULL, razorpay_payment_id text UNIQUE,\n              raz"
                "orpay_signature text, receipt text, provider_payload jsonb,\n  "
                "            created_at timestamptz NOT NULL DEFAULT now(), upd"
                "ated_at timestamptz NOT NULL DEFAULT now()\n            )\n     "
                "   "
            )
        )
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS subscription_coupons (\n          id"
                " uuid PRIMARY KEY, code text UNIQUE NOT NULL, active boolean N"
                "OT NULL DEFAULT true,\n          price_paise integer NOT NULL, "
                "duration_months integer NOT NULL, plan_id text NOT NULL,\n     "
                "     per_candidate_usage integer NOT NULL DEFAULT 1, starts_at"
                " timestamptz, ends_at timestamptz,\n          created_at timest"
                "amptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL "
                "DEFAULT now())"
            )
        )
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS subscription_coupon_redemptions (\n "
                "         id uuid PRIMARY KEY, coupon_id uuid NOT NULL REFERENC"
                "ES subscription_coupons(id), candidate_id uuid NOT NULL,\n     "
                "     payment_attempt_id uuid UNIQUE, created_at timestamptz NO"
                "T NULL DEFAULT now(), UNIQUE(coupon_id, candidate_id))"
            )
        )
        await db.execute(
            text(
                "INSERT INTO subscription_coupons (id, code, price_paise, durat"
                "ion_months, plan_id)\n          VALUES (:id, 'NEWUSER', 59900, "
                "2, :plan) ON CONFLICT (code) DO NOTHING"
            ),
            {"id": str(uuid.uuid4()), "plan": RAZORPAY_PLAN_ID},
        )
        await db.commit()

def _razorpay_credentials() -> tuple[str, str]:
    key_id, key_secret = os.getenv("RAZORPAY_KEY_ID"), os.getenv("RAZORPAY_KEY_SECRET")
    if not key_id or not key_secret:
        raise HTTPException(status_code=503, detail="Payments are not configured.")
    return key_id, key_secret

async def _activate_candidate_subscription(
    candidate_id: str, order_id: str, payment_id: str, signature: str, payload: dict
) -> dict:
    """Idempotently activate only after a server-side signature check."""
    now = datetime.now(UTC)
    expires = now + timedelta(days=90)
    async with SessionLocal() as db:
        attempt = await db.execute(
            text(
                "\n            UPDATE candidate_payment_attempts SET status "
                "= 'paid', razorpay_payment_id = :payment_id,\n             "
                " razorpay_signature = :signature, provider_payload = CAST("
                ":payload AS jsonb), updated_at = now()\n            WHERE c"
                "andidate_id = :cid AND razorpay_order_id = :order_id\n     "
                "       RETURNING subscription_id, amount_paise\n        "
            ),
            {
                "cid": candidate_id,
                "order_id": order_id,
                "payment_id": payment_id,
                "signature": signature,
                "payload": json.dumps(payload, default=str),
            },
        )
        attempt_row = attempt.mappings().first()
        subscription_id = attempt_row["subscription_id"] if attempt_row else None
        if not subscription_id:
            raise HTTPException(status_code=400, detail="Unknown payment order.")
        if attempt_row and attempt_row["amount_paise"] == 59900:
            expires = now + timedelta(days=60)
        await db.execute(
            text(
                "\n            UPDATE candidate_subscriptions SET status = 'acti"
                "ve', starts_at = COALESCE(starts_at, :starts_at),\n            "
                "  expires_at = GREATEST(COALESCE(expires_at, :starts_at), :exp"
                "ires_at),\n              razorpay_payment_id = :payment_id, upd"
                "ated_at = now()\n            WHERE id = :subscription_id\n      "
                "  "
            ),
            {
                "subscription_id": subscription_id,
                "starts_at": now,
                "expires_at": expires,
                "payment_id": payment_id,
            },
        )
        if attempt_row and attempt_row["amount_paise"] == 59900:
            await db.execute(
                text(
                    "INSERT INTO subscription_coupon_redemptions (id, coupon_id, ca"
                    "ndidate_id, payment_attempt_id)\n              SELECT :id, c.id"
                    ", :cid, a.id FROM subscription_coupons c JOIN candidate_paymen"
                    "t_attempts a ON a.razorpay_order_id=:order\n              WHERE"
                    " c.code='NEWUSER' ON CONFLICT (coupon_id, candidate_id) DO NOT"
                    "HING"
                ),
                {"id": str(uuid.uuid4()), "cid": candidate_id, "order": order_id},
            )
        await db.commit()
    return {
        "status": "active",
        "starts_at": now.isoformat(),
        "expires_at": expires.isoformat(),
    }

async def _get_resume_fix_credit_balance(
    candidate_id: str, candidate: dict, usage_date=None
) -> dict:
    """Return the backend-authoritative starter or current daily balance."""
    if _has_active_subscription(candidate):
        return {"remaining_credits": None, "is_subscribed": True}

    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balances "
                "(candidate_id, starter_credits_remaining)\n            VALUES ("
                ":cid, :starter_credits)\n            ON CONFLICT (candidate_id)"
                " DO NOTHING\n        "
            ),
            {"cid": candidate_id, "starter_credits": INITIAL_RESUME_FIX_CREDITS},
        )
        starter_result = await db.execute(
            text("""
            SELECT starter_credits_remaining
            FROM candidate_resume_fix_credit_balances
            WHERE candidate_id = :cid
        """),
            {"cid": candidate_id},
        )
        starter_remaining = starter_result.scalar() or 0
        if starter_remaining >= RESUME_FIX_CREDIT_COST:
            await db.commit()
            return {
                "remaining_credits": starter_remaining,
                "credit_phase": "starter",
                "is_subscribed": False,
            }
        result = await db.execute(
            text(
                "\n            SELECT COUNT(*) FROM candidate_resume_fix_cre"
                "dit_claims\n            WHERE candidate_id = :cid AND usage"
                "_date = :usage_date AND credit_source = 'daily'\n        "
            ),
            {"cid": candidate_id, "usage_date": usage_date},
        )
        used_credits = (result.scalar() or 0) * RESUME_FIX_CREDIT_COST
        await db.commit()
    return {
        "remaining_credits": max(0, FREE_DAILY_RESUME_FIX_CREDITS - used_credits),
        "credit_phase": "daily",
        "is_subscribed": False,
    }

async def _validate_resume_fix_credit_claim(
    candidate_id: str, candidate: dict, claim_id: str | None, rec_id: str | None = None
) -> None:
    """Ensure free-plan saves came from a charged Fix My Resume click."""
    if _has_active_subscription(candidate):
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
        async with SessionLocal() as db:
            if rec_id:
                inspected = await db.execute(
                    text("""
                    SELECT c.id, c.candidate_id, c.consumed_at,
                           c.entitlement_id, e.candidate_id AS entitlement_candidate_id,
                           e.job_id, cjr.job_id AS canonical_job_id
                    FROM candidate_resume_fix_credit_claims c
                    JOIN candidate_resume_fix_entitlements e ON e.id = c.entitlement_id
                    JOIN candidate_job_recommendations cjr ON cjr.id = :rid
                    WHERE c.id = :claim_id
                """),
                    {"claim_id": claim_id, "rid": rec_id},
                )
            else:
                inspected = await db.execute(
                    text("""
                    SELECT candidate_id, consumed_at
                    FROM candidate_resume_fix_credit_claims
                    WHERE id = :claim_id
                """),
                    {"claim_id": claim_id},
                )
            row = inspected.first()
            if row is not None:
                row_candidate_id = row[0] if not rec_id else row[1]
                consumed_at = row[1] if not rec_id else row[2]
                candidate_match = str(row_candidate_id) == str(candidate_id)
                already_consumed = consumed_at is not None

    def log_diagnostic(result: str) -> None:
        logger.info(
            "resume_fix_claim_diagnostic candidate_id=%s claim_present=%s "
            "claim_format_valid=%s "
            "candidate_match=%s already_consumed=%s validation_result=%s",
            candidate_id,
            str(claim_present).lower(),
            str(claim_format_valid).lower(),
            str(candidate_match).lower(),
            str(already_consumed).lower(),
            result,
        )

    if not claim_format_valid:
        log_diagnostic("failure")
        raise HTTPException(
            status_code=403,
            detail={
                "code": "resume_fix_credits_insufficient",
                "message": "Upgrade your plan to keep using Fix My Resume.",
            },
        )
    recommendation_validation = ""
    if rec_id:
        recommendation_validation = """
              AND EXISTS (
                SELECT 1
                FROM candidate_resume_fix_entitlements AS e
                INNER JOIN candidate_job_recommendations AS cjr
                    ON cjr.id = :rec_id
                WHERE e.id = c.entitlement_id
                  AND e.candidate_id = :cid
                  AND e.job_id = cjr.job_id
                  AND cjr.candidate_id = :cid
              )
        """
    async with SessionLocal() as db:
        result = await db.execute(
            text(f"""
            UPDATE candidate_resume_fix_credit_claims c SET consumed_at = now()
            WHERE c.id = :claim_id AND c.candidate_id = :cid AND c.consumed_at IS NULL
              {recommendation_validation}
            RETURNING id
        """),
            {"claim_id": claim_id, "cid": candidate_id, "rec_id": rec_id},
        )
        if result.scalar() is None:
            log_diagnostic("failure")
            if candidate_match and already_consumed:
                # This candidate's claim was already used by an earlier save
                # (a reopened or refreshed editor). Not a lack of credits:
                # the editor asks for a fresh claim and saves again.
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "resume_fix_claim_used",
                        "message": "This save link was already used. Saving again.",
                    },
                )
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                },
            )
        await db.commit()
    log_diagnostic("success")

async def _claim_resume_fix_entitlement(
    candidate_id: str, candidate: dict, rec_id: str, usage_date=None
) -> dict:
    """Authorize one editor for the canonical job, charging only its first use."""
    if _has_active_subscription(candidate):
        return {"claim_id": None, "remaining_credits": None, "is_subscribed": True}
    usage_date = usage_date or _product_current_date()
    async with SessionLocal() as db:
        canonical = await db.execute(
            text("""
            SELECT cjr.id AS recommendation_id, cjr.job_id
            FROM candidate_job_recommendations cjr
            JOIN job_descriptions jd ON jd.id = cjr.job_id
            WHERE cjr.id = :rid AND cjr.candidate_id = :cid
            LIMIT 1
        """),
            {"rid": rec_id, "cid": candidate_id},
        )
        job = canonical.mappings().first()
        if not job:
            raise HTTPException(status_code=404, detail="Recommendation not found.")
        job_id, recommendation_id = job["job_id"], job["recommendation_id"]
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"resume-fix-entitlement:{candidate_id}:{job_id}"},
        )
        entitlement = (
            await db.execute(
                text("""
            SELECT id FROM candidate_resume_fix_entitlements
            WHERE candidate_id = :cid AND job_id = :jid
            FOR UPDATE
        """),
                {"cid": candidate_id, "jid": job_id},
            )
        ).scalar()
        if entitlement:
            unused = (
                await db.execute(
                    text(
                        "\n                SELECT id FROM candidate_resume_fix_credi"
                        "t_claims\n                WHERE entitlement_id = :eid AND c"
                        "andidate_id = :cid AND consumed_at IS NULL\n               "
                        " ORDER BY created_at LIMIT 1\n            "
                    ),
                    {"eid": entitlement, "cid": candidate_id},
                )
            ).scalar()
            if unused:
                await db.commit()
                return {
                    "claim_id": str(unused),
                    "remaining_credits": None,
                    "is_subscribed": False,
                }
            inserted = await db.execute(
                text(
                    "\n                INSERT INTO candidate_resume_fix_credit_claim"
                    "s\n                    (candidate_id, usage_date, credit_source"
                    ", entitlement_id, claim_kind, credit_cost)\n                VAL"
                    "UES (:cid, :usage_date, 'entitlement_repeat', :eid, 'editor_re"
                    "peat', 0)\n                RETURNING id\n            "
                ),
                {"cid": candidate_id, "usage_date": usage_date, "eid": entitlement},
            )
            claim_id = inserted.scalar()
            await db.commit()
            return {
                "claim_id": str(claim_id),
                "remaining_credits": None,
                "is_subscribed": False,
            }

        # Keep the existing candidate-level balance semantics, inside this same transaction.
        await db.execute(
            text(
                "\n            INSERT INTO candidate_resume_fix_credit_balan"
                "ces (candidate_id, starter_credits_remaining)\n            "
                "VALUES (:cid, :starter) ON CONFLICT (candidate_id) DO NOTH"
                "ING\n        "
            ),
            {"cid": candidate_id, "starter": INITIAL_RESUME_FIX_CREDITS},
        )
        starter = (
            await db.execute(
                text(
                    "SELECT starter_credits_remaining\n            FROM candidat"
                    "e_resume_fix_credit_balances WHERE candidate_id = :cid FOR"
                    " UPDATE"
                ),
                {"cid": candidate_id},
            )
        ).scalar() or 0
        source = "starter"
        remaining = starter
        if starter >= RESUME_FIX_CREDIT_COST:
            remaining = (
                await db.execute(
                    text("""UPDATE candidate_resume_fix_credit_balances
                SET starter_credits_remaining = starter_credits_remaining - :cost
                WHERE candidate_id = :cid AND starter_credits_remaining >= :cost
                RETURNING starter_credits_remaining"""),
                    {"cid": candidate_id, "cost": RESUME_FIX_CREDIT_COST},
                )
            ).scalar()
        else:
            used = (
                await db.execute(
                    text(
                        "SELECT COUNT(*) FROM candidate_resume_fix_credit_claims\n  "
                        "              WHERE candidate_id = :cid AND usage_date = :"
                        "usage_date AND credit_source = 'daily'"
                    ),
                    {"cid": candidate_id, "usage_date": usage_date},
                )
            ).scalar() or 0
            remaining = FREE_DAILY_RESUME_FIX_CREDITS - used * RESUME_FIX_CREDIT_COST
            if remaining < RESUME_FIX_CREDIT_COST:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "resume_fix_credits_insufficient",
                        "message": "Upgrade your plan to keep using Fix My Resume.",
                        "remaining_credits": max(0, remaining),
                    },
                )
            source = "daily"
        if remaining is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "resume_fix_credits_insufficient",
                    "message": "Upgrade your plan to keep using Fix My Resume.",
                    "remaining_credits": 0,
                },
            )
        entitlement = (
            await db.execute(
                text(
                    "INSERT INTO candidate_resume_fix_entitlements\n            (can"
                    "didate_id, job_id, recommendation_id) VALUES (:cid, :jid, :rid"
                    ") RETURNING id"
                ),
                {"cid": candidate_id, "jid": job_id, "rid": recommendation_id},
            )
        ).scalar()
        claim_id = (
            await db.execute(
                text(
                    "INSERT INTO candidate_resume_fix_credit_claims\n       "
                    "     (candidate_id, usage_date, credit_source, entitle"
                    "ment_id, claim_kind, credit_cost)\n            VALUES ("
                    ":cid, :usage_date, :source, :eid, 'charged', 3) RETURN"
                    "ING id"
                ),
                {
                    "cid": candidate_id,
                    "usage_date": usage_date,
                    "source": source,
                    "eid": entitlement,
                },
            )
        ).scalar()
        await db.execute(
            text(
                "UPDATE candidate_resume_fix_entitlements SET first_claim_id = :claim "
                "WHERE id = :eid"
            ),
            {"claim": claim_id, "eid": entitlement},
        )
        await db.commit()
    return {
        "claim_id": str(claim_id),
        "remaining_credits": remaining - RESUME_FIX_CREDIT_COST
        if source == "daily"
        else remaining,
        "credit_phase": source,
        "is_subscribed": False,
    }

async def _claim_daily_job_access(
    candidate_id: str,
    candidate: dict,
    request_more: bool = False,
    access_date=None,
    *,
    eligible_ids: list[str] | None = None,
    opportunity_type: str = "jobs",
) -> bool:
    """Persist and enforce the free daily job allowance. Returns whether it applies."""
    if _has_active_subscription(candidate):
        return False

    access_date = access_date or _product_current_date()
    async with SessionLocal() as db:
        # Serialise claims for one candidate/day so separate devices cannot each
        # receive a different free batch.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"daily-job-access:{candidate_id}"},
        )
        used_row = await db.execute(
            text("""
            SELECT COUNT(*) FROM candidate_daily_job_access
            WHERE candidate_id = :cid AND access_date = :access_date
        """),
            {"cid": candidate_id, "access_date": access_date},
        )
        used = used_row.scalar() or 0
        if _daily_job_limit_reached(used, request_more):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "daily_job_limit_reached",
                    "message": "Unlock more jobs by subscribing.",
                },
            )

        slots = max(0, FREE_DAILY_JOB_LIMIT - used)
        if slots and eligible_ids:
            candidates = await db.execute(
                text(f"""
                SELECT cjr.id
                FROM candidate_job_recommendations cjr
                JOIN job_descriptions jd ON jd.id = cjr.job_id
                WHERE cjr.candidate_id = :cid
                  AND cjr.id = ANY(CAST(:eligible_ids AS uuid[]))
                  AND cjr.hidden_at IS NULL
                  AND COALESCE(jd.opportunity_type, 'jobs') = :opportunity_type
                  AND {candidate_visible_where("jd")}
                   AND NOT EXISTS (
                     SELECT 1 FROM candidate_daily_job_access access
                     WHERE access.candidate_id = cjr.candidate_id
                       AND access.recommendation_id = cjr.id
                       AND access.access_date = :access_date
                   )
                ORDER BY CASE WHEN EXISTS (
                              SELECT 1 FROM candidate_daily_job_access history
                              WHERE history.candidate_id = cjr.candidate_id
                                AND history.recommendation_id = cjr.id
                          ) THEN 1 ELSE 0 END,
                          cjr.recommendation_rank ASC NULLS LAST,
                          cjr.match_score DESC NULLS LAST
                LIMIT :slots
            """),
                {
                    "cid": candidate_id,
                    "slots": slots,
                    "eligible_ids": eligible_ids,
                     "access_date": access_date,
                    "opportunity_type": opportunity_type,
                },
            )
            for row in candidates.fetchall():
                await db.execute(
                    text(
                        "\n                    INSERT INTO candidate_daily_job_a"
                        "ccess\n                        (candidate_id, recommend"
                        "ation_id, access_date)\n                    VALUES (:ci"
                        "d, :rid, :access_date)\n                    ON CONFLICT"
                        " (candidate_id, recommendation_id, access_date) DO NOT"
                        "HING\n                "
                    ),
                    {
                        "cid": candidate_id,
                        "rid": str(row[0]),
                        "access_date": access_date,
                    },
                )
        await db.commit()
    return True
