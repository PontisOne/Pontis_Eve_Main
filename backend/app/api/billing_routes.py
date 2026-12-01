from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Awaitable, Callable

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text

from app.integrations import billing_provider
from app.services import billing_service


class CouponApplyRequest(BaseModel):
    coupon_code: str = ""
    plan_id: str = "candidate_3_month"


class RazorpayVerificationRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@dataclass(frozen=True)
class BillingRouteDependencies:
    billing: billing_service.BillingDependencies
    authorize_candidate: Callable[[str, str | None], None]
    get_candidate_row: Callable[[str], Awaitable[dict]]


def create_billing_router(deps: BillingRouteDependencies) -> APIRouter:
    router = APIRouter()

    @router.post("/candidate/{candidate_id}/billing/coupons/apply")
    async def apply_candidate_coupon(candidate_id: str, body: CouponApplyRequest, authorization: str | None = Header(default=None)):
        deps.authorize_candidate(candidate_id, authorization)
        await deps.get_candidate_row(candidate_id)
        return await billing_service.apply_coupon(candidate_id, body.coupon_code, body.plan_id, deps.billing)

    @router.post("/candidate/{candidate_id}/billing/orders")
    async def create_candidate_billing_order(candidate_id: str, body: CouponApplyRequest = CouponApplyRequest(), authorization: str | None = Header(default=None)):
        deps.authorize_candidate(candidate_id, authorization)
        candidate = await deps.get_candidate_row(candidate_id)
        return await billing_service.create_order(candidate_id, candidate, body.coupon_code, body.plan_id, deps.billing)

    @router.post("/candidate/{candidate_id}/billing/verify")
    async def verify_candidate_billing_payment(candidate_id: str, body: RazorpayVerificationRequest, authorization: str | None = Header(default=None)):
        deps.authorize_candidate(candidate_id, authorization)
        await deps.get_candidate_row(candidate_id)
        billing_provider.verify_payment_signature(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature, deps.billing.provider.key_secret)
        payment = await billing_provider.fetch_payment(body.razorpay_payment_id, deps.billing.provider)
        if payment.get("order_id") != body.razorpay_order_id or payment.get("status") != "captured" or payment.get("currency") != "INR":
            raise HTTPException(status_code=400, detail="Payment is not captured for this subscription.")
        async with deps.billing.session_local() as db:
            expected_amount = (await db.execute(text("SELECT amount_paise FROM candidate_payment_attempts WHERE candidate_id=:cid AND razorpay_order_id=:order"), {"cid": candidate_id, "order": body.razorpay_order_id})).scalar()
        if payment.get("amount") != expected_amount:
            raise HTTPException(status_code=400, detail="Payment is not captured for this subscription.")
        return await billing_service.activate_subscription(candidate_id, body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature, payment, deps.billing)

    @router.post("/webhooks/razorpay")
    async def razorpay_webhook(request: Request):
        return await billing_service.handle_webhook(
            await request.body(),
            request.headers.get("X-Razorpay-Signature", ""),
            deps.billing,
        )

    @router.get("/candidate/{candidate_id}/billing")
    async def get_candidate_billing(candidate_id: str, authorization: str | None = Header(default=None)):
        deps.authorize_candidate(candidate_id, authorization)
        await deps.get_candidate_row(candidate_id)
        return await billing_service.get_billing_status(candidate_id, deps.billing)

    return router
