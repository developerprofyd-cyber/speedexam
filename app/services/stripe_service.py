# app/services/stripe_service.py
"""
Central Stripe service for QuestX.

Pricing (per country, one-time annual access fee):
  US          → $13  USD
  UK          → £10  GBP
  Ireland     → €10  EUR
  Canada      → $18  CAD
  Australia   → $18  AUD
  New Zealand → $18  NZD
"""

import stripe
from app.core.config import settings

# ── Configure Stripe ──────────────────────────────────────────────────────────
stripe.api_key = settings.STRIPE_SECRET_KEY


# ── Pricing table ─────────────────────────────────────────────────────────────
# Keys are canonical country names (same values stored in db.users.country /
# db.organizations.country after normalize_country() is applied).
#
# Format: "COUNTRY_KEY": (amount_in_cents, currency_code, display_symbol)

PRICING_TABLE: dict[str, tuple[int, str, str]] = {
    "USA":         (1300, "usd", "$"),
    "UK":          (1000, "gbp", "£"),
    "Ireland":     (1000, "eur", "€"),
    "Canada":      (1800, "cad", "$"),
    "Australia":   (1800, "aud", "$"),
    "New Zealand": (1800, "nzd", "$"),
}

# Friendly display name used in the Stripe product line item
PRODUCT_NAME = "QuestX Annual Subscription"


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_price_for_country(country: str) -> tuple[int, str, str]:
    """
    Return (amount_cents, currency, symbol) for the given country string.
    Raises ValueError when the country is not in the pricing table.
    """
    entry = PRICING_TABLE.get(country)
    if not entry:
        supported = ", ".join(PRICING_TABLE.keys())
        raise ValueError(
            f"No pricing available for country '{country}'. "
            f"Supported: {supported}"
        )
    return entry


def all_pricing() -> list[dict]:
    """Return the full pricing table as a list of dicts for the /pricing endpoint."""
    result = []
    for country, (cents, currency, symbol) in PRICING_TABLE.items():
        result.append({
            "country": country,
            "currency": currency.upper(),
            "amount": cents / 100,
            "amount_cents": cents,
            "symbol": symbol,
            "display": f"{symbol}{cents / 100:.0f}",
        })
    return result


# ── Core Stripe helpers ───────────────────────────────────────────────────────

def create_checkout_session(
    payer_type: str,     # "student" | "organization"
    payer_id: str,       # MongoDB _id string
    country: str,        # e.g. "USA", "UK"
    payer_email: str,
    frontend_url: str,
) -> stripe.checkout.Session:
    """
    Build and return a Stripe Checkout Session.

    Metadata stored on the session:
        payer_type  → used in the webhook to know which collection to update
        payer_id    → _id of the student/org document
        country     → for auditing
    """
    amount_cents, currency, _ = get_price_for_country(country)

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        customer_email=payer_email,
        line_items=[
            {
                "price_data": {
                    "currency": currency,
                    "product_data": {"name": PRODUCT_NAME},
                    "unit_amount": amount_cents,
                },
                "quantity": 1,
            }
        ],
        metadata={
            "payer_type": payer_type,
            "payer_id": payer_id,
            "country": country,
        },
        success_url=(
            f"{frontend_url}/payment/success?session_id={{CHECKOUT_SESSION_ID}}"
        ),
        cancel_url=f"{frontend_url}/payment/cancel",
    )
    return session


def verify_webhook(payload_bytes: bytes, stripe_signature: str) -> stripe.Event:
    """
    Verify the Stripe webhook signature and return the parsed Event.
    Raises stripe.error.SignatureVerificationError on failure.
    """
    event = stripe.Webhook.construct_event(
        payload_bytes,
        stripe_signature,
        settings.STRIPE_WEBHOOK_SECRET,
    )
    return event
