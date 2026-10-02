# app/models/payment.py
from pydantic import BaseModel
from typing import Literal, Optional


class CreateCheckoutRequest(BaseModel):
    """
    Body for POST /payments/checkout.

    payer_type: "student" or "organization"
    country:    optional override; if omitted, country is read from the
                authenticated user's/org's profile in the database.
    quantity:   for organizations — number of student licences (seats) to buy.
                Ignored for solo students.
    """
    payer_type: Optional[Literal["student", "organization"]] = None
    # country can be sent by the frontend or auto-detected from the profile
    country: Optional[str] = None
    quantity: Optional[int] = None
    # Coupon code typed at checkout (optional).
    code: Optional[str] = None


class PricingEntry(BaseModel):
    country: str
    currency: str
    amount: float        # human-readable (e.g. 13.00)
    amount_cents: int    # what the payment provider actually receives
    symbol: str


class PaymentStatusResponse(BaseModel):
    payer_type: str
    payer_id: str
    subscription_status: str          # "active" | "inactive" | "pending"
    last_payment_amount: Optional[float] = None
    last_payment_currency: Optional[str] = None
    last_payment_date: Optional[str] = None
