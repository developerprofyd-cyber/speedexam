# app/services/airwallex_service.py
"""
Central Airwallex service for QuestX.

Pricing is now a fixed one-time annual access fee:
  All countries → $10 USD

School discounts are applied for organizations based on student count.

Airwallex notes:
  * Auth is a short-lived bearer token obtained with client_id + api_key.
  * Amounts are sent in MAJOR units (10.00), not cents. We keep cents
    internally and convert at the API boundary.
  * A checkout is a PaymentIntent + Airwallex Hosted Payment Page (HPP).
    The object returned by create_*_checkout_session exposes `.id` (the
    PaymentIntent id) and `.url` (the page to redirect the customer to).
  * Webhook signature = HMAC-SHA256(secret, x-timestamp + raw_body), sent in
    the `x-signature` header (timestamp in `x-timestamp`).

Required settings (app/core/config.py):
    AIRWALLEX_CLIENT_ID
    AIRWALLEX_API_KEY
    AIRWALLEX_WEBHOOK_SECRET
    AIRWALLEX_ENV            -> "prod" (also "production"/"live") | "demo"   (optional, default "demo")
"""

import hashlib
import hmac
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.config import settings


# ── Configure Airwallex ───────────────────────────────────────────────────────
_ENV = str(getattr(settings, "AIRWALLEX_ENV", "demo")).strip().lower()
IS_LIVE = _ENV in ("prod", "production", "live")

if IS_LIVE:
    AIRWALLEX_API_BASE = "https://api.airwallex.com/api/v1"
    AIRWALLEX_CHECKOUT_BASE = "https://checkout.airwallex.com"
else:
    AIRWALLEX_API_BASE = "https://api-demo.airwallex.com/api/v1"
    AIRWALLEX_CHECKOUT_BASE = "https://checkout-demo.airwallex.com"

_HTTP_TIMEOUT = 30.0
_WEBHOOK_TOLERANCE_MS = 5 * 60 * 1000  # reject webhooks older than 5 minutes

# Bearer-token cache (Airwallex tokens live ~30 min)
_token_lock = threading.Lock()
_token_value: str | None = None
_token_expiry: float = 0.0


# ── Errors ────────────────────────────────────────────────────────────────────

class AirwallexError(Exception):
    """Raised when the Airwallex API returns a non-2xx response."""


class SignatureVerificationError(Exception):
    """Raised when a webhook signature is missing/invalid."""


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

# Friendly display name used in the Airwallex order line item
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


# ── Airwallex HTTP plumbing (private) ─────────────────────────────────────────

@dataclass
class CheckoutSession:
    """
    A created checkout: PaymentIntent + Hosted Payment Page.

    id          → Airwallex PaymentIntent id  (use this in success-page verification)
    url            → Hosted Payment Page URL to redirect the customer to
    client_secret  → PaymentIntent client secret (only needed for embedded checkout)
    payment_intent → raw PaymentIntent response
    """
    id: str
    url: str
    client_secret: str = ""
    payment_intent: dict = field(default_factory=dict)

    # allow session["id"] / session.get("url")
    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


def _get_access_token() -> str:
    """Return a cached bearer token, refreshing it when close to expiry."""
    global _token_value, _token_expiry

    if not settings.AIRWALLEX_CLIENT_ID or not settings.AIRWALLEX_API_KEY:
        raise AirwallexError("Airwallex client ID and API key are not configured")

    with _token_lock:
        if _token_value and time.time() < _token_expiry:
            return _token_value

        try:
            resp = httpx.post(
                f"{AIRWALLEX_API_BASE}/authentication/login",
                headers={
                    "x-client-id": settings.AIRWALLEX_CLIENT_ID,
                    "x-api-key": settings.AIRWALLEX_API_KEY,
                },
                timeout=_HTTP_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise AirwallexError(f"Airwallex login request failed: {exc}") from exc
        if resp.status_code >= 300:
            raise AirwallexError(f"Airwallex login failed: {resp.status_code} {resp.text}")

        _token_value = resp.json()["token"]
        _token_expiry = time.time() + 25 * 60   # token lasts 30 min; refresh at 25
        return _token_value


def _post(path: str, payload: dict) -> dict:
    """Authenticated POST to the Airwallex API."""
    try:
        resp = httpx.post(
            f"{AIRWALLEX_API_BASE}{path}",
            json=payload,
            headers={"Authorization": f"Bearer {_get_access_token()}"},
            timeout=_HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise AirwallexError(f"Airwallex request failed: {exc}") from exc
    if resp.status_code >= 300:
        raise AirwallexError(f"Airwallex API error {resp.status_code}: {resp.text}")
    return resp.json()


def _get(path: str) -> dict:
    """Authenticated GET to the Airwallex API."""
    try:
        resp = httpx.get(
            f"{AIRWALLEX_API_BASE}{path}",
            headers={"Authorization": f"Bearer {_get_access_token()}"},
            timeout=_HTTP_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise AirwallexError(f"Airwallex request failed: {exc}") from exc
    if resp.status_code >= 300:
        raise AirwallexError(f"Airwallex API error {resp.status_code}: {resp.text}")
    return resp.json()


def retrieve_payment_intent(intent_id: str) -> dict:
    """Fetch a PaymentIntent. `status == "SUCCEEDED"` means paid."""
    return _get(f"/pa/payment_intents/{intent_id}")


def _hosted_checkout_url(
    *,
    intent_id: str,
    client_secret: str,
    currency: str,
    success_url: str,
    fail_url: str,
) -> str:
    """Build the Airwallex Hosted Payment Page redirect URL."""
    params = {
        "intent_id": intent_id,
        "client_secret": client_secret,
        "currency": currency.upper(),
        "successUrl": success_url,
        "failUrl": fail_url,
    }
    return f"{AIRWALLEX_CHECKOUT_BASE}/#/standalone/checkout?{urlencode(params)}"


def _create_payment_session(
    *,
    amount_cents: int,
    currency: str,
    payer_email: str,
    product_name: str,
    quantity: int,
    unit_cents: int,
    metadata: dict[str, str],
    success_url_base: str,
    cancel_url: str,
) -> CheckoutSession:
    """Create a PaymentIntent and wrap it with a hosted-checkout URL."""
    order_id = f"qx_{uuid.uuid4().hex}"

    intent = _post("/pa/payment_intents/create", {
        "request_id": uuid.uuid4().hex,            # idempotency key
        "merchant_order_id": order_id,
        "amount": round(amount_cents / 100, 2),    # major units
        "currency": currency.upper(),
        **({"customer": {"email": payer_email}} if payer_email else {}),
        "order": {
            "products": [{
                "name": product_name,
                "quantity": int(quantity),
                "unit_price": round(unit_cents / 100, 2),
            }],
        },
        "metadata": {k: str(v) for k, v in metadata.items()},
        "return_url": success_url_base,
    })

    intent_id = intent["id"]

    # Airwallex has no {CHECKOUT_SESSION_ID} placeholder → append intent id ourselves.
    sep = "&" if "?" in success_url_base else "?"
    success_url = f"{success_url_base}{sep}session_id={intent_id}"

    url = _hosted_checkout_url(
        intent_id=intent_id,
        client_secret=intent["client_secret"],
        currency=currency,
        success_url=success_url,
        fail_url=cancel_url,
    )

    return CheckoutSession(
        id=intent_id,
        url=url,
        client_secret=intent["client_secret"],
        payment_intent=intent,
    )


# ── Seat checkout ─────────────────────────────────────────────────────────────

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
) -> CheckoutSession:
    """
    Airwallex Checkout for buying `quantity` student licences.

    With a promotion, the order is charged as one line at `total_cents`, since
    a discount on the whole order doesn't divide evenly into a per-seat price.
    """
    unit_cents, discount_percent = seat_unit_price(quantity)
    name = "QuestX Student Licence"
    if discount_percent:
        name = f"{name} ({discount_percent}% volume discount)"

    qty = int(quantity)

    if total_cents is None and not promo_label:
        line_qty, line_unit_cents = qty, unit_cents
    else:
        seats = qty + int(bonus_seats or 0)
        name = f"QuestX Student Licences × {seats}"
        extras = [p for p in [
            f"{discount_percent}% volume discount" if discount_percent else None,
            promo_label,
        ] if p]
        if extras:
            name += f" ({'; '.join(extras)})"
        line_qty = 1
        line_unit_cents = int(total_cents if total_cents is not None else unit_cents * qty)

    return _create_payment_session(
        amount_cents=line_unit_cents * line_qty,
        currency=DEFAULT_CURRENCY,
        payer_email=payer_email,
        product_name=name,
        quantity=line_qty,
        unit_cents=line_unit_cents,
        metadata={
            "payer_type": "organization",
            "payer_id": organization_id,
            "purchase_type": "seats",
            "seats": str(qty),
            "discount_percent": str(discount_percent),
            **(extra_metadata or {}),
        },
        success_url_base=f"{frontend_url}/organization/billing",
        cancel_url=f"{frontend_url}/organization/billing?cancelled=1",
    )


# ── Core Airwallex helpers ────────────────────────────────────────────────────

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
) -> CheckoutSession:
    """
    Build and return a checkout session (PaymentIntent + hosted page URL).

    Metadata stored on the PaymentIntent (returned in the webhook under
    event["data"]["object"]["metadata"]):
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

    return _create_payment_session(
        amount_cents=amount_cents,
        currency=currency,
        payer_email=payer_email,
        product_name=product_name,
        quantity=1,
        unit_cents=amount_cents,
        metadata={
            "payer_type": payer_type,
            "payer_id": payer_id,
            "country": country,
            "discount_percent": str(discount_percent),
            **(extra_metadata or {}),
        },
        success_url_base=f"{frontend_url}/payment/success",
        cancel_url=f"{frontend_url}/payment?status=cancelled",
    )


def verify_webhook(payload_bytes: bytes, airwallex_signature: str, timestamp: str) -> dict:
    """
    Verify the Airwallex webhook signature and return the parsed event dict.
    Raises SignatureVerificationError on failure.

    In your route:
        payload   = await request.body()
        signature = request.headers.get("x-signature", "")
        timestamp = request.headers.get("x-timestamp", "")
        event = verify_webhook(payload, signature, timestamp)

        if event["name"] == "payment_intent.succeeded":
            intent   = event["data"]["object"]
            metadata = intent["metadata"]      # payer_type, payer_id, ...
            intent_id = intent["id"]
    """
    if not airwallex_signature or not timestamp:
        raise SignatureVerificationError("Missing x-signature or x-timestamp header")

    try:
        ts_ms = int(timestamp)
    except ValueError:
        raise SignatureVerificationError("Invalid x-timestamp header")

    if abs(int(time.time() * 1000) - ts_ms) > _WEBHOOK_TOLERANCE_MS:
        raise SignatureVerificationError("Webhook timestamp outside tolerance window")

    signed_payload = timestamp.encode() + payload_bytes
    expected = hmac.new(
        settings.AIRWALLEX_WEBHOOK_SECRET.encode(),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, airwallex_signature):
        raise SignatureVerificationError("Webhook signature mismatch")

    return json.loads(payload_bytes)