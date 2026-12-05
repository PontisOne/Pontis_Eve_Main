"""FastAPI billing and entitlement routes."""

import hashlib
import hmac
import httpx
import json
import logging
import os
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from starlette.requests import Request as StarletteRequest

from . import service as _service

logger = logging.getLogger(__name__)
router = APIRouter()

def configure_dependencies(dependencies: dict[str, Any]) -> None:
    _service.configure_dependencies(dependencies)
    for name, value in dependencies.items():
        if name.startswith("_") or name.isupper() or name in {"SessionLocal", "logger"}:
            globals()[name] = value

for _name in dir(_service):
    if _name.startswith("_") or _name.isupper():
        globals().setdefault(_name, getattr(_service, _name))

class RazorpayVerificationRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str

class CouponApplyRequest(BaseModel):
    coupon_code: str = ""
    plan_id: str = "candidate_3_month"

@router.post("/candidate/{candidate_id}/billing/coupons/apply")
async def apply_candidate_coupon(
    candidate_id: str,
    body: CouponApplyRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    await _ensure_candidate_billing_tables()
    async with SessionLocal() as db:
        coupon = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT * FROM subscription_coupons WHERE code=:code AND "
                            "plan_id=:plan AND active AND (starts_at IS NULL OR s"
                            "tarts_at<=now()) "
                            "AND (ends_at IS NULL OR ends_at>=now())"
                        )
                    ),
                    {"code": body.coupon_code.strip().upper(), "plan": body.plan_id},
                )
            )
            .mappings()
            .first()
        )
        used = (
            coupon
            and (
                await db.execute(
                    text(
                        "SELECT 1 FROM subscription_coupon_redemptions WHERE "
                        "coupon_id=:coupon AND candidate_id=:cid"
                    ),
                    {"coupon": coupon["id"], "cid": candidate_id},
                )
            ).first()
        )
    if not coupon:
        raise HTTPException(status_code=400, detail="Invalid coupon code.")
    if used:
        raise HTTPException(
            status_code=400, detail="This coupon has already been used."
        )
    return {
        "valid": True,
        "coupon_code": coupon["code"],
        "original_price": 3000,
        "discounted_price": coupon["price_paise"] / 100,
        "original_duration_months": 3,
        "discounted_duration_months": coupon["duration_months"],
    }

@router.post("/candidate/{candidate_id}/billing/orders")
async def create_candidate_billing_order(
    candidate_id: str,
    body: CouponApplyRequest = CouponApplyRequest(),  # noqa: B008
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    candidate = await _get_candidate_row(candidate_id)
    if _has_active_subscription(candidate):
        raise HTTPException(
            status_code=409, detail="An active subscription already exists."
        )
    await _ensure_candidate_billing_tables()
    key_id, key_secret = _razorpay_credentials()
    amount = RAZORPAY_PLAN_AMOUNT_PAISE
    duration = 3
    if body.coupon_code:
        async with SessionLocal() as db:
            coupon = (
                (
                    await db.execute(
                        text(
                            (
                                "SELECT * FROM subscription_coupons WHERE code=:code "
                                "AND "
                                "plan_id=:plan AND active"
                            )
                        ),
                        {
                            "code": body.coupon_code.strip().upper(),
                            "plan": body.plan_id,
                        },
                    )
                )
                .mappings()
                .first()
            )
            used = (
                coupon
                and (
                    await db.execute(
                        text(
                            "SELECT 1 FROM subscription_coupon_redemptions WHERE "
                            "coupon_id=:coupon AND candidate_id=:cid"
                        ),
                        {"coupon": coupon["id"], "cid": candidate_id},
                    )
                ).first()
            )
        if not coupon or used:
            raise HTTPException(
                status_code=400, detail="Coupon is not available for this account."
            )
        amount, duration = coupon["price_paise"], coupon["duration_months"]
    receipt = f"eve_{candidate_id.replace('-', '')[:18]}_{uuid.uuid4().hex[:10]}"
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            "https://api.razorpay.com/v1/orders",
            auth=(key_id, key_secret),
            json={
                "amount": amount,
                "currency": "INR",
                "receipt": receipt,
                "notes": {
                    "candidate_id": candidate_id,
                    "plan": RAZORPAY_PLAN_ID,
                    "coupon": body.coupon_code or "",
                },
            },
        )
    if response.is_error:
        logger.error(
            "Razorpay order creation failed with status %s", response.status_code
        )
        raise HTTPException(
            status_code=502, detail="Unable to start payment. Please try again."
        )
    order = response.json()
    subscription_id = str(uuid.uuid4())
    async with SessionLocal() as db:
        await db.execute(
            text("""INSERT INTO candidate_subscriptions
            (id, candidate_id, plan_name, amount_paise, status, razorpay_order_id)
            VALUES (:id, :cid, :plan, :amount, 'pending', :order_id)"""),
            {
                "id": subscription_id,
                "cid": candidate_id,
                "plan": RAZORPAY_PLAN_NAME,
                "amount": amount,
                "order_id": order["id"],
            },
        )
        await db.execute(
            text(
                "INSERT INTO candidate_payment_attempts\n            (id, candid"
                "ate_id, subscription_id, amount_paise, status, razorpay_order_"
                "id, receipt, provider_payload)\n            VALUES (:id, :cid, "
                ":subscription_id, :amount, 'created', :order_id, :receipt, CAS"
                "T(:payload AS jsonb))"
            ),
            {
                "id": str(uuid.uuid4()),
                "cid": candidate_id,
                "subscription_id": subscription_id,
                "amount": amount,
                "order_id": order["id"],
                "receipt": receipt,
                "payload": json.dumps(order),
            },
        )
        await db.commit()
    return {
        "key_id": key_id,
        "order_id": order["id"],
        "amount": amount,
        "currency": "INR",
        "name": "Eve",
        "description": f"₹{amount / 100:,.0f} / {duration} months",
        "prefill": {
            "name": candidate.get("name") or "",
            "email": candidate.get("email") or "",
        },
    }

@router.post("/candidate/{candidate_id}/billing/verify")
async def verify_candidate_billing_payment(
    candidate_id: str,
    body: RazorpayVerificationRequest,
    authorization: str | None = Header(default=None),
):
    _authorize_candidate(candidate_id, authorization)
    await _ensure_candidate_billing_tables()
    key_id, secret = _razorpay_credentials()
    expected = hmac.new(
        secret.encode(),
        f"{body.razorpay_order_id}|{body.razorpay_payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, body.razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature.")
    async with httpx.AsyncClient(timeout=15) as client:
        payment_response = await client.get(
            f"https://api.razorpay.com/v1/payments/{body.razorpay_payment_id}",
            auth=(key_id, secret),
        )
    if payment_response.is_error:
        raise HTTPException(status_code=502, detail="Unable to confirm payment status.")
    payment = payment_response.json()
    async with SessionLocal() as db:
        expected_amount = (
            await db.execute(
                text(
                    "SELECT amount_paise FROM candidate_payment_attempts WHERE "
                    "candidate_id=:cid AND razorpay_order_id=:order"
                ),
                {"cid": candidate_id, "order": body.razorpay_order_id},
            )
        ).scalar()
    if (
        payment.get("order_id") != body.razorpay_order_id
        or payment.get("status") != "captured"
        or payment.get("amount") != expected_amount
        or payment.get("currency") != "INR"
    ):
        raise HTTPException(
            status_code=400, detail="Payment is not captured for this subscription."
        )
    return await _activate_candidate_subscription(
        candidate_id,
        body.razorpay_order_id,
        body.razorpay_payment_id,
        body.razorpay_signature,
        payment,
    )

@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: StarletteRequest):
    raw_body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET")
    if not webhook_secret or not hmac.compare_digest(
        hmac.new(webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest(),
        signature,
    ):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    event = json.loads(raw_body)
    payment = event.get("payload", {}).get("payment", {}).get("entity", {})
    await _ensure_candidate_billing_tables()
    if event.get("event") == "payment.failed" and payment.get("order_id"):
        async with SessionLocal() as db:
            await db.execute(
                text(
                    "UPDATE candidate_payment_attempts SET status = 'failed', "
                    "provider_payload = CAST(:payload AS jsonb), updated_"
                    "at = now() WHERE "
                    "razorpay_order_id = :order_id"
                ),
                {"order_id": payment["order_id"], "payload": json.dumps(event)},
            )
            await db.commit()
    elif (
        event.get("event") == "payment.captured"
        and payment.get("order_id")
        and payment.get("id")
    ):
        async with SessionLocal() as db:
            owner = await db.execute(
                text(
                    "SELECT candidate_id FROM candidate_payment_attempts WHERE "
                    "razorpay_order_id = :order_id"
                ),
                {"order_id": payment["order_id"]},
            )
            candidate_id = owner.scalar()
        if candidate_id:
            await _activate_candidate_subscription(
                str(candidate_id), payment["order_id"], payment["id"], "webhook", event
            )
    return {"ok": True}

@router.get("/candidate/{candidate_id}/billing")
async def get_candidate_billing(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    await _get_candidate_row(candidate_id)
    await _ensure_candidate_billing_tables()
    async with SessionLocal() as db:
        sub = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT plan_name, status, starts_at, expires_at, raz"
                            "orpay_paym"
                            "ent_id\n            FROM candidate_subscriptions WHER"
                            "E candidat"
                            "e_id = :cid ORDER BY created_at DESC LIMIT 1"
                        )
                    ),
                    {"cid": candidate_id},
                )
            )
            .mappings()
            .fetchone()
        )
        history = (
            (
                await db.execute(
                    text(
                        (
                            "SELECT status, amount_paise, razorpay_order_id, razo"
                            "rpay_payme"
                            "nt_id, receipt, created_at\n            FROM candidat"
                            "e_payment_"
                            "attempts WHERE candidate_id = :cid ORDER BY created_"
                            "at DESC"
                        )
                    ),
                    {"cid": candidate_id},
                )
            )
            .mappings()
            .fetchall()
        )
    active = bool(
        sub
        and sub["status"] == "active"
        and sub["expires_at"]
        and sub["expires_at"] > datetime.now(UTC)
    )
    return {
        "status": "Active" if active else "Free",
        "plan": "₹3,000 / 3 months" if active else "Free",
        "subscription_start": sub["starts_at"].isoformat()
        if active and sub["starts_at"]
        else None,
        "subscription_expiry": sub["expires_at"].isoformat()
        if active and sub["expires_at"]
        else None,
        "payment_status": "paid"
        if active
        else (sub["status"] if sub else "not_started"),
        "payment_id": sub["razorpay_payment_id"] if sub else None,
        "history": [dict(row) for row in history],
    }

@router.post("/candidate/{candidate_id}/jobs/{rec_id}/resume-fix-credit-claim")
async def claim_resume_fix_credits(
    candidate_id: str, rec_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Charge a free candidate before opening a job-scoped resume editor."""
    candidate = await _get_candidate_row(candidate_id)
    return await _claim_resume_fix_entitlement(candidate_id, candidate, rec_id)

@router.get("/candidate/{candidate_id}/resume-fix-credits")
async def get_resume_fix_credit_balance(
    candidate_id: str, authorization: str | None = Header(default=None)
):
    _authorize_candidate(candidate_id, authorization)
    """Expose the backend-authoritative daily Fix My Resume balance."""
    candidate = await _get_candidate_row(candidate_id)
    return await _get_resume_fix_credit_balance(candidate_id, candidate)
