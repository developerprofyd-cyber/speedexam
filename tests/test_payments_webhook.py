import asyncio
import os

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "testdb")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret")
os.environ.setdefault("RESEND_API_KEY", "test-resend")
os.environ.setdefault("STRIPE_SECRET_KEY", "test-stripe")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test")
os.environ.setdefault("SES_FROM_EMAIL", "test@example.com")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import payments


class FakeCollection:
    def __init__(self):
        self.updates = []
        self.payment = {
            "_id": "payment-1",
            "payer_type": "student",
            "payer_id": "student-1",
            "country": "UK",
            "currency": "gbp",
            "amount_cents": 1000,
            "status": "pending",
            "stripe_session_id": "cs_test_123",
        }

    async def find_one(self, *args, **kwargs):
        query = args[0] if args else {}
        if query.get("status") == "paid":
            return {**self.payment, "status": "paid"}
        return self.payment

    async def update_one(self, *args, **kwargs):
        self.updates.append((args, kwargs))
        return None


class FakeUsersCollection(FakeCollection):
    async def update_one(self, *args, **kwargs):
        self.updates.append((args, kwargs))
        return None


class FakeOrganizationsCollection(FakeCollection):
    async def update_one(self, *args, **kwargs):
        self.updates.append((args, kwargs))
        return None


def test_checkout_completed_webhook_marks_payment_paid(monkeypatch):
    payments_collection = FakeCollection()
    users_collection = FakeUsersCollection()
    organizations_collection = FakeOrganizationsCollection()

    class FakeDB:
        payments = payments_collection
        users = users_collection
        organizations = organizations_collection

    monkeypatch.setattr(payments, "db", FakeDB())

    class FakeEvent:
        type = "checkout.session.completed"

        class Data:
            class Object:
                id = "cs_test_123"
                amount_total = 1000
                currency = "gbp"

            object = Object()

        data = Data()

    def fake_verify_webhook(payload_bytes, stripe_signature):
        return FakeEvent()

    monkeypatch.setattr(payments, "verify_webhook", fake_verify_webhook)

    app = FastAPI()
    app.include_router(payments.router)
    client = TestClient(app)

    response = client.post(
        "/payments/webhook",
        data=b"{}",
        headers={"stripe-signature": "sig_123"},
    )

    assert response.status_code == 200
    assert payments_collection.updates[0][1]["$set"]["status"] == "paid"
    assert users_collection.updates[0][1]["$set"]["subscription_status"] == "active"


def test_payment_status_reconciles_pending_checkout(monkeypatch):
    payments_collection = FakeCollection()
    users_collection = FakeUsersCollection()
    organizations_collection = FakeOrganizationsCollection()

    class FakeDB:
        payments = payments_collection
        users = users_collection
        organizations = organizations_collection

    monkeypatch.setattr(payments, "db", FakeDB())

    class FakeSession:
        payment_status = "paid"
        amount_total = 1000
        currency = "gbp"

    monkeypatch.setattr(
        payments.stripe_lib.checkout.Session,
        "retrieve",
        lambda session_id: FakeSession(),
    )

    app = FastAPI()
    app.include_router(payments.router)
    app.dependency_overrides[payments._get_current_payer] = lambda: {
        "payer_type": "student",
        "payer_id": "student-1",
        "email": "student@example.com",
        "country": "UK",
    }
    client = TestClient(app)

    response = client.get("/payments/status")

    assert response.status_code == 200
    assert response.json()["subscription_status"] == "active"
    assert payments_collection.updates[0][1]["$set"]["status"] == "paid"
