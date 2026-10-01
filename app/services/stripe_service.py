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


# ── Per-seat licence pricing (organizations) ─────────────────────────────────
# One student licence = one annual seat. Buying seats IS the subscription.
# Volume tiers give a lower per-seat price; the total is qty * per-seat price.

SEAT_BASE_CENTS = 1000  # $10.00 / student under 30

# (minimum quantity, discount %) — checked high → low
SEAT_TIERS: list[tuple[int, int]] = [
    (100, 20),   # $8.00
    (60, 15),    # $8.50
    (30, 10),    # $9.00
    (1, 0),      # $10.00
]


def seat_unit_price(quantity: int) -> tuple[int, int]:
    """(unit_price_cents_after_discount, discount_percent) for buying `quantity` seats."""
    q = max(1, int(quantity or 0))
    for min_qty, pct in SEAT_TIERS:
        if q >= min_qty:
            return round(SEAT_BASE_CENTS * (100 - pct) / 100), pct
    return SEAT_BASE_CENTS, 0


def seat_tiers_public() -> list[dict]:
    out = []
    for min_qty, pct in sorted(SEAT_TIERS):
        out.append({
            "min_quantity": min_qty,
            "discount_percent": pct,
            "unit_price": round(SEAT_BASE_CENTS * (100 - pct) / 100) / 100,
        })
    return out


def seat_quote(quantity: int) -> dict:
    """
    Full price breakdown for a seat purchase, plus a 'next tier' hint so the
    UI can nudge: 'add 5 more students to unlock 10% off'.
    """
    q = max(1, int(quantity or 0))
    unit, pct = seat_unit_price(q)

    next_tier = None
    for min_qty, npct in sorted(SEAT_TIERS):          # ascending
        if q < min_qty and npct > pct:
            n_unit, _ = seat_unit_price(min_qty)
            next_tier = {
                "at_quantity": min_qty,
                "add_more": min_qty - q,
                "discount_percent": npct,
                "unit_price": n_unit / 100,
                "saving_per_seat": (unit - n_unit) / 100,
            }
            break

    return {
        "quantity": q,
        "base_unit_price": SEAT_BASE_CENTS / 100,
        "unit_price": unit / 100,
        "unit_price_cents": unit,
        "discount_percent": pct,
        "total": (unit * q) / 100,
        "total_cents": unit * q,
        "currency": "USD",
        "symbol": "$",
        "next_tier": next_tier,
        "tiers": seat_tiers_public(),
    }


def create_seat_checkout_session(
    *,
    organization_id: str,
    quantity: int,
    payer_email: str,
    frontend_url: str,
    total_cents: int | None = None,
    promo_label: str | None = None,
    bonus_seats: int = 0,
    extra_metadata: dict | None = None,
) -> stripe.checkout.Session:
    """
    Stripe Checkout for buying `quantity` student licences.

    With a promotion, the order is charged as one line at `total_cents`, since
    a discount on the whole order doesn't divide evenly into a per-seat price.
    """
    unit_cents, discount_percent = seat_unit_price(quantity)
    name = "QuestX Student Licence"
    if discount_percent:
        name = f"{name} ({discount_percent}% volume discount)"

    if total_cents is None and not promo_label:
        line_item = {
            "price_data": {
                "currency": DEFAULT_CURRENCY,
                "product_data": {"name": name},
                "unit_amount": unit_cents,
            },
            "quantity": int(quantity),
            "adjustable_quantity": {"enabled": False},
        }
    else:
        seats = int(quantity) + int(bonus_seats or 0)
        title = f"QuestX Student Licences × {seats}"
        extras = [p for p in [
            f"{discount_percent}% volume discount" if discount_percent else None,
            promo_label,
        ] if p]
        if extras:
            title += f" ({'; '.join(extras)})"
        line_item = {
            "price_data": {
                "currency": DEFAULT_CURRENCY,
                "product_data": {"name": title},
                "unit_amount": int(total_cents if total_cents is not None else unit_cents * quantity),
            },
            "quantity": 1,
        }

    return stripe.checkout.Session.create(
        mode="payment",
        payment_method_types=["card"],
        customer_email=payer_email,
        line_items=[line_item],
        metadata={
            "payer_type": "organization",
            "payer_id": organization_id,
            "purchase_type": "seats",
            "seats": str(int(quantity)),
            "discount_percent": str(discount_percent),
            **(extra_metadata or {}),
        },
        success_url=f"{frontend_url}/organization/billing?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{frontend_url}/organization/billing?cancelled=1",
    )


# ── Core Stripe helpers ───────────────────────────────────────────────────────

def create_checkout_session(
    payer_type: str,     # "student" | "organization"
    payer_id: str,       # MongoDB _id string
    country: str,        # e.g. "USA", "UK"
    payer_email: str,
    frontend_url: str,
    amount_cents: int | None = None,
    discount_percent: int = 0,
    promo_label: str | None = None,
    extra_metadata: dict | None = None,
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
    if promo_label:
        product_name = f"{PRODUCT_NAME} ({promo_label})"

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
            **(extra_metadata or {}),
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
