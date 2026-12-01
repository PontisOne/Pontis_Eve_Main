"""Razorpay-specific configuration, requests, and signature verification."""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from fastapi import HTTPException


@dataclass(frozen=True)
class RazorpayDependencies:
    key_id: str
    key_secret: str
    webhook_secret: str
    http_client: Callable[..., Any] = lambda **kwargs: httpx.AsyncClient(**kwargs)


def credentials() -> tuple[str, str]:
    key_id = os.getenv("RAZORPAY_KEY_ID")
    key_secret = os.getenv("RAZORPAY_KEY_SECRET")
    if not key_id or not key_secret:
        raise HTTPException(status_code=503, detail="Payments are not configured.")
    return key_id, key_secret


def verify_webhook_signature(raw_body: bytes, supplied: str, secret: str) -> None:
    if not secret or not hmac.compare_digest(
        hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest(), supplied
    ):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")


def verify_payment_signature(order_id: str, payment_id: str, supplied: str, secret: str) -> None:
    expected = hmac.new(
        secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=400, detail="Invalid payment signature.")


async def create_order(amount: int, receipt: str, candidate_id: str, coupon: str, deps: RazorpayDependencies) -> dict:
    async with deps.http_client(timeout=15) as client:
        response = await client.post(
            "https://api.razorpay.com/v1/orders",
            auth=(deps.key_id, deps.key_secret),
            json={
                "amount": amount,
                "currency": "INR",
                "receipt": receipt,
                "notes": {"candidate_id": candidate_id, "plan": "candidate_3_month", "coupon": coupon or ""},
            },
        )
    if response.is_error:
        raise HTTPException(status_code=502, detail="Unable to start payment. Please try again.")
    return response.json()


async def fetch_payment(payment_id: str, deps: RazorpayDependencies) -> dict:
    async with deps.http_client(timeout=15) as client:
        response = await client.get(
            f"https://api.razorpay.com/v1/payments/{payment_id}",
            auth=(deps.key_id, deps.key_secret),
        )
    if response.is_error:
        raise HTTPException(status_code=502, detail="Unable to confirm payment status.")
    return response.json()
