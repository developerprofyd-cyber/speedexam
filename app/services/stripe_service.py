# app/services/stripe_service.py
"""
Central Stripe service for QuestX.

Pricing is now a fixed one-time annual access fee:
  All countries → $10 USD

School discounts are applied for organizations based on student count.
"""

import stripe
from app.core.config import settings

# ── Configure Stripe ──────────────────────────────────────────────────────────
stripe.api_key = settings.STRIPE_SECRET_KEY


# ── Pricing constants ──────────────────────────────────────────────────────────
DEFAULT_PRICE_CENTS = 1000
DEFAULT_CURRENCY = "usd"
DEFAULT_SYMBOL = "$"

# Keys are canonical country names (same values stored in db.users.country /
# db.organizations.country after normalize_country() is applied).
#
# Format: "COUNTRY_KEY": (amount_in_cents, currency_code, display_symbol)

PRICING_TABLE: dict[str, tuple[int, str, str]] = {
    "USA":         (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
    "UK":          (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
    "Ireland":     (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
    "Canada":      (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
    "Australia":   (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
    "New Zealand": (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL),
}

# Friendly display name used in the Stripe product line item
PRODUCT_NAME = "QuestX Annual Subscription"


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_price_for_country(country: str) -> tuple[int, str, str]:
    """
    Return (amount_cents, currency, symbol) for the given country string.
    If the country is not in the pricing table, fall back to the default fixed price.
    """
    return PRICING_TABLE.get(country, (DEFAULT_PRICE_CENTS, DEFAULT_CURRENCY, DEFAULT_SYMBOL))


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
    amount_cents: int | None = None,
    discount_percent: int = 0,
) -> stripe.checkout.Session:
    """
    Build and return a Stripe Checkout Session.

    Metadata stored on the session:
        payer_type      → used in the webhook to know which collection to update
        payer_id        → _id of the student/org document
        country         → for auditing
        discount_percent→ school discount applied to this checkout
    """
    if amount_cents is None:
        amount_cents, currency, _ = get_price_for_country(country)
    else:
        _, currency, _ = get_price_for_country(country)

    product_name = PRODUCT_NAME
    if discount_percent > 0:
        product_name = f"{PRODUCT_NAME} ({discount_percent}% school discount)"

    session = stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        customer_email=payer_email,
        line_items=[
            {
                "price_data": {
                    "currency": currency,
                    "product_data": {"name": product_name},
                    "unit_amount": amount_cents,
                },
                "quantity": 1,
            }
        ],
        metadata={
            "payer_type": payer_type,
            "payer_id": payer_id,
            "country": country,
            "discount_percent": str(discount_percent),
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
