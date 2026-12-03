import hashlib
import hmac
import json
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from app.api import billing_routes
from app.integrations import billing_provider
from app.services import billing_service
from app.services.billing_service import has_active_subscription
from app.services.resume_fix_credit_service import (
    ResumeFixCreditDependencies,
    claim_resume_fix_entitlement,
)


def test_active_subscription_reads_candidate_and_raw_statuses():
    assert has_active_subscription({"subscription_status": "active"})
    assert has_active_subscription({"raw_data": {"subscription": {"status": "trial"}}})
    assert has_active_subscription({"raw_data": {"subscription": json.dumps({"status": "active"})}})
    assert not has_active_subscription({})
    assert not has_active_subscription({"raw_data": {"subscription": "not-json"}})
    assert not has_active_subscription({"raw_data": {"subscription": {"status": "inactive"}}})
    assert not has_active_subscription({"subscription_status": "expired"})


def test_invalid_razorpay_webhook_signature_is_rejected():
    with pytest.raises(HTTPException) as exc_info:
        billing_provider.verify_webhook_signature(b"payload", "wrong", "secret")
    assert exc_info.value.status_code == 400


def test_razorpay_webhook_signature_accepts_exact_digest():
    payload = b"payload"
    signature = hmac.new(b"secret", payload, hashlib.sha256).hexdigest()
    billing_provider.verify_webhook_signature(payload, signature, "secret")


def test_billing_router_registers_each_route_once():
    router = billing_routes.create_billing_router(
        billing_routes.BillingRouteDependencies(
            billing=None,
            authorize_candidate=lambda candidate_id, authorization: None,
            get_candidate_row=lambda candidate_id: None,
        )
    )

    paths = [route.path for route in router.routes]
    assert paths == [
        "/candidate/{candidate_id}/billing/coupons/apply",
        "/candidate/{candidate_id}/billing/orders",
        "/candidate/{candidate_id}/billing/verify",
        "/webhooks/razorpay",
        "/candidate/{candidate_id}/billing",
    ]
    assert len(paths) == len(set(paths))


@pytest.mark.asyncio
async def test_billing_verification_route_delegates_to_billing_service(monkeypatch):
    calls = []

    async def fake_verify(candidate_id, order_id, payment_id, signature, dependencies):
        calls.append((candidate_id, order_id, payment_id, signature, dependencies))
        return {"status": "active"}

    async def get_candidate(_candidate_id):
        return {"id": "candidate-1"}

    monkeypatch.setattr(billing_service, "verify_payment", fake_verify)
    dependencies = billing_routes.BillingRouteDependencies(
        billing=object(),
        authorize_candidate=lambda *_args: None,
        get_candidate_row=get_candidate,
    )
    router = billing_routes.create_billing_router(dependencies)
    body = billing_routes.RazorpayVerificationRequest(
        razorpay_order_id="order-1",
        razorpay_payment_id="payment-1",
        razorpay_signature="signature-1",
    )

    result = await router.routes[2].endpoint("candidate-1", body, "Bearer token")

    assert result == {"status": "active"}
    assert calls == [
        (
            "candidate-1",
            "order-1",
            "payment-1",
            "signature-1",
            dependencies.billing,
        )
    ]


class _Result:
    def __init__(self, row=None, scalar=None):
        self._row = row
        self._scalar = scalar

    def mappings(self):
        return self

    def first(self):
        return self._row

    def scalar(self):
        return self._scalar


class _Session:
    def __init__(self, responses):
        self.responses = responses
        self.statements = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement, _params=None):
        self.statements.append(str(statement))
        for marker, response in self.responses:
            if marker in str(statement):
                return response
        return _Result()

    async def commit(self):
        self.commits += 1


def test_duplicate_paid_activation_preserves_original_payment():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    expires = datetime(2026, 4, 1, tzinfo=UTC)
    db = _Session([
        ("SELECT subscription_id", _Result({"subscription_id": "sub-1", "amount_paise": 300000, "status": "paid"})),
        ("SELECT starts_at", _Result({"starts_at": started, "expires_at": expires})),
    ])
    deps = billing_service.BillingDependencies(
        session_local=lambda: db,
        provider=billing_provider.RazorpayDependencies("key", "secret", "webhook"),
        logger=None,
        now=lambda: started,
    )

    result = __import__("asyncio").run(
        billing_service.activate_subscription("candidate", "order", "new-payment", "sig", {}, deps)
    )

    assert result["starts_at"] == started.isoformat()
    assert result["expires_at"] == expires.isoformat()
    assert not any("UPDATE candidate_payment_attempts" in statement for statement in db.statements)


@pytest.mark.asyncio
async def test_signed_malformed_webhook_returns_controlled_error(monkeypatch):
    deps = billing_service.BillingDependencies(
        session_local=lambda: None,
        provider=billing_provider.RazorpayDependencies("key", "secret", "webhook"),
        logger=None,
    )
    monkeypatch.setattr(billing_service, "ensure_tables", _async_noop)
    signature = hmac.new(b"webhook", b"not-json", hashlib.sha256).hexdigest()

    with pytest.raises(HTTPException) as exc_info:
        await billing_service.handle_webhook(b"not-json", signature, deps)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Invalid webhook payload."


async def _async_noop(_deps):
    return None


@pytest.mark.asyncio
async def test_subscribed_candidate_must_own_recommendation():
    db = _Session([
        ("FROM candidate_job_recommendations", _Result({"job_id": "job-1", "recommendation_id": "rec-1"})),
    ])
    dependencies = ResumeFixCreditDependencies(
        session_local=lambda: db,
        product_current_date=lambda: datetime(2026, 1, 1, tzinfo=UTC).date(),
        has_active_subscription=lambda _candidate: True,
        free_daily_credits=10,
        initial_credits=100,
        credit_cost=3,
    )

    result = await claim_resume_fix_entitlement("candidate-1", {}, "rec-1", None, dependencies)

    assert result["is_subscribed"] is True
    assert not db.statements


@pytest.mark.asyncio
async def test_subscribed_candidate_cannot_claim_foreign_recommendation():
    db = _Session([])
    dependencies = ResumeFixCreditDependencies(
        session_local=lambda: db,
        product_current_date=lambda: datetime(2026, 1, 1, tzinfo=UTC).date(),
        has_active_subscription=lambda _candidate: True,
        free_daily_credits=10,
        initial_credits=100,
        credit_cost=3,
    )

    result = await claim_resume_fix_entitlement("candidate-1", {}, "foreign-rec", None, dependencies)

    assert result == {"claim_id": None, "remaining_credits": None, "is_subscribed": True}


@pytest.mark.asyncio
async def test_non_subscribed_candidate_can_claim_owned_recommendation():
    db = _Session([
        ("FROM candidate_job_recommendations", _Result({"job_id": "job-1", "recommendation_id": "rec-1"})),
        ("FROM candidate_resume_fix_entitlements", _Result(scalar=None)),
        ("SELECT starter_credits_remaining", _Result(scalar=100)),
        ("UPDATE candidate_resume_fix_credit_balances", _Result(scalar=97)),
        ("INSERT INTO candidate_resume_fix_entitlements", _Result(scalar="ent-1")),
        ("INSERT INTO candidate_resume_fix_credit_claims", _Result(scalar="claim-1")),
    ])
    dependencies = ResumeFixCreditDependencies(
        session_local=lambda: db,
        product_current_date=lambda: datetime(2026, 1, 1, tzinfo=UTC).date(),
        has_active_subscription=lambda _candidate: False,
        free_daily_credits=10,
        initial_credits=100,
        credit_cost=3,
    )

    result = await claim_resume_fix_entitlement("candidate-1", {}, "rec-1", None, dependencies)

    assert result["claim_id"] == "claim-1"
    assert result["is_subscribed"] is False


@pytest.mark.asyncio
async def test_non_subscribed_candidate_cannot_claim_missing_recommendation():
    db = _Session([
        ("FROM candidate_job_recommendations", _Result()),
    ])
    dependencies = ResumeFixCreditDependencies(
        session_local=lambda: db,
        product_current_date=lambda: datetime(2026, 1, 1, tzinfo=UTC).date(),
        has_active_subscription=lambda _candidate: False,
        free_daily_credits=10,
        initial_credits=100,
        credit_cost=3,
    )

    with pytest.raises(HTTPException) as exc_info:
        await claim_resume_fix_entitlement("candidate-1", {}, "missing-rec", None, dependencies)

    assert exc_info.value.status_code == 404


def test_billing_user_facing_strings_are_utf8():
    assert billing_service.RAZORPAY_PLAN_NAME == "Eve Candidate — 3 months"
