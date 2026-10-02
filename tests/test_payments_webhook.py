import hashlib
import hmac
import json
import os
import time

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("AIRWALLEX_WEBHOOK_SECRET", "airwallex_webhook_test")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import payments

PAYER = {
    "payer_type": "student",
    "payer_id": "64b000000000000000000001",
    "email": "student@example.com",
    "country": "UK",
}


class FakeCollection:
    def __init__(self):
        self.updates = []
        self.payment = {
            "_id": "payment-1",
            "payer_type": "student",
            "payer_id": "64b000000000000000000001",
            "country": "UK",
            "currency": "usd",
            "amount_cents": 1000,
            "status": "pending",
            "provider": "airwallex",
            "airwallex_payment_intent_id": "int_test_123",
        }

    async def find_one(self, *args, **kwargs):
        query = args[0] if args else {}
        if query.get("status") == "paid":
            return {**self.payment, "status": "paid"}
        return self.payment

    async def update_one(self, *args, **kwargs):
        self.updates.append((args, kwargs))
        update = args[1] if len(args) > 1 else {}
        self.payment.update(update.get("$set", {}))
        return None


@pytest.fixture
def fake_db(monkeypatch):
    class FakeDB:
        payments = FakeCollection()
        users = FakeCollection()
        organizations = FakeCollection()

    db = FakeDB()
    monkeypatch.setattr(payments, "db", db)

    # Invoicing and promotion bookkeeping have their own tests.
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(payments, "issue_invoice_and_notify", noop)
    monkeypatch.setattr(payments, "on_payment_paid", noop)
    return db


def _client(with_payer: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(payments.router)
    if with_payer:
        app.dependency_overrides[payments._get_current_payer] = lambda: PAYER
    return TestClient(app)


def _succeeded_intent(intent_id, amount=10.0, currency="USD"):
    return {"id": intent_id, "status": "SUCCEEDED", "amount": amount, "currency": currency}


def test_verify_confirms_successful_intent(fake_db, monkeypatch):
    monkeypatch.setattr(payments, "retrieve_payment_intent", _succeeded_intent)

    response = _client().post("/payments/verify/int_test_123")

    assert response.status_code == 200
    assert response.json()["subscription_status"] == "active"
    assert fake_db.payments.updates[0][0][1]["$set"]["status"] == "paid"
    assert fake_db.users.updates[0][0][1]["$set"]["subscription_status"] == "active"


def test_verify_rejects_amount_mismatch(fake_db, monkeypatch):
    monkeypatch.setattr(
        payments, "retrieve_payment_intent", lambda i: _succeeded_intent(i, amount=1.0),
    )

    response = _client().post("/payments/verify/int_test_123")

    assert response.status_code == 400
    assert fake_db.payments.updates == []


def test_verify_leaves_unpaid_intent_pending(fake_db, monkeypatch):
    monkeypatch.setattr(
        payments, "retrieve_payment_intent",
        lambda i: {"id": i, "status": "REQUIRES_PAYMENT_METHOD"},
    )

    response = _client().post("/payments/verify/int_test_123")

    assert response.status_code == 200
    assert response.json()["subscription_status"] == "inactive"
    assert fake_db.payments.updates == []


def test_payment_status_reconciles_pending_intent(fake_db, monkeypatch):
    monkeypatch.setattr(payments, "retrieve_payment_intent", _succeeded_intent)

    response = _client().get("/payments/status")

    assert response.status_code == 200
    assert response.json()["subscription_status"] == "active"
    assert fake_db.payments.updates[0][0][1]["$set"]["status"] == "paid"


def test_succeeded_webhook_marks_payment_paid(fake_db, monkeypatch):
    monkeypatch.setattr(payments.settings, "AIRWALLEX_WEBHOOK_SECRET", "webhook-secret")

    event = {
        "id": "evt_test_123",
        "name": "payment_intent.succeeded",
        "data": {"object": {"id": "int_test_123"}},
    }
    payload = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(time.time() * 1000))
    signature = hmac.new(
        b"webhook-secret", timestamp.encode() + payload, hashlib.sha256
    ).hexdigest()

    response = _client(with_payer=False).post(
        "/payments/airwallex/webhook",
        content=payload,
        headers={"x-timestamp": timestamp, "x-signature": signature},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "paid"
    assert fake_db.payments.updates[0][0][1]["$set"]["status"] == "paid"
    assert fake_db.users.updates[0][0][1]["$set"]["subscription_status"] == "active"


def test_webhook_rejects_invalid_signature(fake_db, monkeypatch):
    monkeypatch.setattr(payments.settings, "AIRWALLEX_WEBHOOK_SECRET", "webhook-secret")

    response = _client(with_payer=False).post(
        "/payments/airwallex/webhook",
        content=b"{}",
        headers={"x-timestamp": str(int(time.time() * 1000)), "x-signature": "invalid"},
    )

    assert response.status_code == 400
    assert fake_db.payments.updates == []
