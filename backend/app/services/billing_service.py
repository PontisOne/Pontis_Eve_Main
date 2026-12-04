"""Candidate subscription, coupon, and payment-ledger workflows."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy import text

from app.integrations import billing_provider

RAZORPAY_PLAN_AMOUNT_PAISE = 300000
RAZORPAY_PLAN_NAME = "Eve Candidate — 3 months"
RAZORPAY_PLAN_ID = "candidate_3_month"


@dataclass(frozen=True)
class BillingDependencies:
    session_local: Callable[..., Any]
    provider: billing_provider.RazorpayDependencies
    logger: Any
    has_active_subscription: Callable[[dict], bool] | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


def has_active_subscription(candidate: dict) -> bool:
    raw = candidate.get("raw_data")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    raw = raw if isinstance(raw, dict) else {}
    subscription = raw.get("subscription")
    if isinstance(subscription, str):
        try:
            subscription = json.loads(subscription)
        except (TypeError, ValueError):
            subscription = {}
    subscription = subscription if isinstance(subscription, dict) else {}
    sources = (candidate, raw, subscription)
    if any(source.get(key) is True for source in sources for key in ("subscription_active", "is_subscribed", "is_active")):
        return True
    statuses = [candidate.get("subscription_status"), raw.get("subscription_status"), subscription.get("status")]
    return any(str(status).lower() in {"active", "trialing", "trial"} for status in statuses if status is not None)


async def ensure_tables(deps: BillingDependencies) -> None:
    async with deps.session_local() as db:
        await db.execute(text("""CREATE TABLE IF NOT EXISTS candidate_subscriptions (
            id uuid PRIMARY KEY, candidate_id uuid NOT NULL, plan_name text NOT NULL,
            amount_paise integer NOT NULL, status text NOT NULL, starts_at timestamptz,
            expires_at timestamptz, razorpay_order_id text UNIQUE,
            razorpay_payment_id text UNIQUE, created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now())"""))
        await db.execute(text("""CREATE TABLE IF NOT EXISTS candidate_payment_attempts (
            id uuid PRIMARY KEY, candidate_id uuid NOT NULL, subscription_id uuid NOT NULL,
            amount_paise integer NOT NULL, currency text NOT NULL DEFAULT 'INR', status text NOT NULL,
            razorpay_order_id text UNIQUE NOT NULL, razorpay_payment_id text UNIQUE,
            razorpay_signature text, receipt text, provider_payload jsonb,
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
        await db.execute(text("""CREATE TABLE IF NOT EXISTS subscription_coupons (
            id uuid PRIMARY KEY, code text UNIQUE NOT NULL, active boolean NOT NULL DEFAULT true,
            price_paise integer NOT NULL, duration_months integer NOT NULL, plan_id text NOT NULL,
            per_candidate_usage integer NOT NULL DEFAULT 1, starts_at timestamptz, ends_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())"""))
        await db.execute(text("""CREATE TABLE IF NOT EXISTS subscription_coupon_redemptions (
            id uuid PRIMARY KEY, coupon_id uuid NOT NULL REFERENCES subscription_coupons(id),
            candidate_id uuid NOT NULL, payment_attempt_id uuid UNIQUE, created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(coupon_id, candidate_id))"""))
        await db.execute(text("""INSERT INTO subscription_coupons (id, code, price_paise, duration_months, plan_id)
            VALUES (:id, 'NEWUSER', 59900, 2, :plan) ON CONFLICT (code) DO NOTHING"""), {"id": str(uuid.uuid4()), "plan": RAZORPAY_PLAN_ID})
        await db.commit()


async def apply_coupon(candidate_id: str, coupon_code: str, plan_id: str, deps: BillingDependencies) -> dict:
    await ensure_tables(deps)
    async with deps.session_local() as db:
        coupon = (await db.execute(text("SELECT * FROM subscription_coupons WHERE code=:code AND plan_id=:plan AND active AND (starts_at IS NULL OR starts_at<=now()) AND (ends_at IS NULL OR ends_at>=now())"), {"code": coupon_code.strip().upper(), "plan": plan_id})).mappings().first()
        used = coupon and (await db.execute(text("SELECT 1 FROM subscription_coupon_redemptions WHERE coupon_id=:coupon AND candidate_id=:cid"), {"coupon": coupon["id"], "cid": candidate_id})).first()
    if not coupon:
        raise HTTPException(status_code=400, detail="Invalid coupon code.")
    if used:
        raise HTTPException(status_code=400, detail="This coupon has already been used.")
    return {"valid": True, "coupon_code": coupon["code"], "original_price": 3000, "discounted_price": coupon["price_paise"] / 100, "original_duration_months": 3, "discounted_duration_months": coupon["duration_months"]}


async def create_order(candidate_id: str, candidate: dict, coupon_code: str, plan_id: str, deps: BillingDependencies) -> dict:
    if has_active_subscription(candidate):
        raise HTTPException(status_code=409, detail="An active subscription already exists.")
    await ensure_tables(deps)
    amount, duration = RAZORPAY_PLAN_AMOUNT_PAISE, 3
    if coupon_code:
        async with deps.session_local() as db:
            coupon = (await db.execute(text("SELECT * FROM subscription_coupons WHERE code=:code AND plan_id=:plan AND active"), {"code": coupon_code.strip().upper(), "plan": plan_id})).mappings().first()
            used = coupon and (await db.execute(text("SELECT 1 FROM subscription_coupon_redemptions WHERE coupon_id=:coupon AND candidate_id=:cid"), {"coupon": coupon["id"], "cid": candidate_id})).first()
        if not coupon or used:
            raise HTTPException(status_code=400, detail="Coupon is not available for this account.")
        amount, duration = coupon["price_paise"], coupon["duration_months"]
    receipt = f"eve_{candidate_id.replace('-', '')[:18]}_{uuid.uuid4().hex[:10]}"
    order = await billing_provider.create_order(amount, receipt, candidate_id, coupon_code, deps.provider)
    subscription_id = str(uuid.uuid4())
    async with deps.session_local() as db:
        await db.execute(text("INSERT INTO candidate_subscriptions (id, candidate_id, plan_name, amount_paise, status, razorpay_order_id) VALUES (:id, :cid, :plan, :amount, 'pending', :order_id)"), {"id": subscription_id, "cid": candidate_id, "plan": RAZORPAY_PLAN_NAME, "amount": amount, "order_id": order["id"]})
        await db.execute(text("INSERT INTO candidate_payment_attempts (id, candidate_id, subscription_id, amount_paise, status, razorpay_order_id, receipt, provider_payload) VALUES (:id, :cid, :subscription_id, :amount, 'created', :order_id, :receipt, CAST(:payload AS jsonb))"), {"id": str(uuid.uuid4()), "cid": candidate_id, "subscription_id": subscription_id, "amount": amount, "order_id": order["id"], "receipt": receipt, "payload": json.dumps(order)})
        await db.commit()
    return {"key_id": deps.provider.key_id, "order_id": order["id"], "amount": amount, "currency": "INR", "name": "Eve", "description": f"₹{amount / 100:,.0f} / {duration} months", "prefill": {"name": candidate.get("name") or "", "email": candidate.get("email") or ""}}


async def activate_subscription(candidate_id: str, order_id: str, payment_id: str, signature: str, payload: dict, deps: BillingDependencies) -> dict:
    now = deps.now()
    expires = now + timedelta(days=90)
    async with deps.session_local() as db:
        result = await db.execute(text("""
            SELECT subscription_id, amount_paise, status
            FROM candidate_payment_attempts
            WHERE candidate_id=:cid AND razorpay_order_id=:order_id
            FOR UPDATE
        """), {"cid": candidate_id, "order_id": order_id})
        attempt = result.mappings().first()
        if not attempt or not attempt["subscription_id"]:
            raise HTTPException(status_code=400, detail="Unknown payment order.")
        if attempt["status"] == "paid":
            existing = await db.execute(
                text("SELECT starts_at, expires_at FROM candidate_subscriptions WHERE id=:subscription_id"),
                {"subscription_id": attempt["subscription_id"]},
            )
            subscription = existing.mappings().first()
            if not subscription:
                raise HTTPException(status_code=400, detail="Unknown payment order.")
            await db.commit()
            return {
                "status": "active",
                "starts_at": subscription["starts_at"].isoformat(),
                "expires_at": subscription["expires_at"].isoformat(),
            }
        await db.execute(text("""
            UPDATE candidate_payment_attempts
            SET status='paid', razorpay_payment_id=:payment_id,
                razorpay_signature=:signature,
                provider_payload=CAST(:payload AS jsonb), updated_at=now()
            WHERE candidate_id=:cid AND razorpay_order_id=:order_id
        """), {"cid": candidate_id, "order_id": order_id, "payment_id": payment_id, "signature": signature, "payload": json.dumps(payload, default=str)})
        if attempt["amount_paise"] == 59900:
            expires = now + timedelta(days=60)
        await db.execute(text("UPDATE candidate_subscriptions SET status='active', starts_at=COALESCE(starts_at,:starts_at), expires_at=GREATEST(COALESCE(expires_at,:starts_at),:expires_at), razorpay_payment_id=:payment_id, updated_at=now() WHERE id=:subscription_id"), {"subscription_id": attempt["subscription_id"], "starts_at": now, "expires_at": expires, "payment_id": payment_id})
        if attempt["amount_paise"] == 59900:
            await db.execute(text("INSERT INTO subscription_coupon_redemptions (id, coupon_id, candidate_id, payment_attempt_id) SELECT :id, c.id, :cid, a.id FROM subscription_coupons c JOIN candidate_payment_attempts a ON a.razorpay_order_id=:order WHERE c.code='NEWUSER' ON CONFLICT (coupon_id, candidate_id) DO NOTHING"), {"id": str(uuid.uuid4()), "cid": candidate_id, "order": order_id})
        await db.commit()
    return {"status": "active", "starts_at": now.isoformat(), "expires_at": expires.isoformat()}


async def verify_payment(
    candidate_id: str,
    order_id: str,
    payment_id: str,
    signature: str,
    deps: BillingDependencies,
) -> dict:
    billing_provider.verify_payment_signature(
        order_id, payment_id, signature, deps.provider.key_secret
    )
    payment = await billing_provider.fetch_payment(payment_id, deps.provider)
    async with deps.session_local() as db:
        expected_amount = (
            await db.execute(
                text("SELECT amount_paise FROM candidate_payment_attempts WHERE candidate_id=:cid AND razorpay_order_id=:order"),
                {"cid": candidate_id, "order": order_id},
            )
        ).scalar()
    if (
        payment.get("order_id") != order_id
        or payment.get("status") != "captured"
        or payment.get("amount") != expected_amount
        or payment.get("currency") != "INR"
    ):
        raise HTTPException(status_code=400, detail="Payment is not captured for this subscription.")
    return await activate_subscription(
        candidate_id, order_id, payment_id, signature, payment, deps
    )


async def handle_webhook(raw_body: bytes, signature: str, deps: BillingDependencies) -> dict:
    billing_provider.verify_webhook_signature(
        raw_body, signature, deps.provider.webhook_secret
    )
    try:
        event = json.loads(raw_body)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.") from exc
    payment = event.get("payload", {}).get("payment", {}).get("entity", {})
    await ensure_tables(deps)
    if event.get("event") == "payment.failed" and payment.get("order_id"):
        async with deps.session_local() as db:
            await db.execute(
                text("UPDATE candidate_payment_attempts SET status='failed', provider_payload=CAST(:payload AS jsonb), updated_at=now() WHERE razorpay_order_id=:order_id"),
                {"order_id": payment["order_id"], "payload": json.dumps(event)},
            )
            await db.commit()
    elif event.get("event") == "payment.captured" and payment.get("order_id") and payment.get("id"):
        async with deps.session_local() as db:
            owner = await db.execute(
                text("SELECT candidate_id FROM candidate_payment_attempts WHERE razorpay_order_id=:order_id"),
                {"order_id": payment["order_id"]},
            )
            candidate_id = owner.scalar()
        if candidate_id:
            await activate_subscription(
                str(candidate_id), payment["order_id"], payment["id"], "webhook", event, deps
            )
    return {"ok": True}


async def get_billing_status(candidate_id: str, deps: BillingDependencies) -> dict:
    await ensure_tables(deps)
    async with deps.session_local() as db:
        sub = (await db.execute(text("SELECT plan_name, status, starts_at, expires_at, razorpay_payment_id FROM candidate_subscriptions WHERE candidate_id=:cid ORDER BY created_at DESC LIMIT 1"), {"cid": candidate_id})).mappings().fetchone()
        history = (await db.execute(text("SELECT status, amount_paise, razorpay_order_id, razorpay_payment_id, receipt, created_at FROM candidate_payment_attempts WHERE candidate_id=:cid ORDER BY created_at DESC"), {"cid": candidate_id})).mappings().fetchall()
    active = bool(sub and sub["status"] == "active" and sub["expires_at"] and sub["expires_at"] > deps.now())
    return {"status": "Active" if active else "Free", "plan": "₹3,000 / 3 months" if active else "Free", "subscription_start": sub["starts_at"].isoformat() if active and sub["starts_at"] else None, "subscription_expiry": sub["expires_at"].isoformat() if active and sub["expires_at"] else None, "payment_status": "paid" if active else (sub["status"] if sub else "not_started"), "payment_id": sub["razorpay_payment_id"] if sub else None, "history": [dict(row) for row in history]}
