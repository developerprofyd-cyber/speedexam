# app/services/promotions.py
"""
Coupons, checkout pricing and promotion tracking.

Pricing a checkout
──────────────────
`build_quote` is the single place a price is worked out. The billing pages
call it for a live preview, and checkout calls it again server-side, so what
a customer sees is what Stripe charges.

    base price → volume discount (organizations) → ONE promotion → wallet → total

Only one promotion applies: the coupon the customer typed, or — for a student
who signed up through a friend's link — the referral discount. Never both.
The wallet (refunds from referrals) is students-only and applies last.

Coupon uses
───────────
A use is reserved when checkout starts (an atomic $inc that also checks the
limit, so two people can't take the last use together), confirmed when the
payment lands, and released if the customer abandons checkout.

    coupons.uses_count      — confirmed uses
    coupons.reserved_count  — checkouts in progress

A student can also bring a coupon to sign-up (typically by scanning its QR
code). That leaves a "pending" row — signed up, not paid — which turns into
the checkout's row when they pay, so each person has one row per coupon:

    pending → reserved (at checkout) → redeemed (paid)
                    ↘ back to pending if the checkout is abandoned
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo import ReturnDocument

from app.database.mongodb import db
from app.services import org_referrals, referrals
from app.services.stripe_service import get_price_for_country, seat_unit_price

logger = logging.getLogger(__name__)

# Stripe refuses card charges under $0.50.
STRIPE_MIN_CHARGE_CENTS = 50

# An abandoned checkout's reservation is released after this long — Stripe
# Checkout sessions expire after 24 hours, so nothing can complete later.
RESERVATION_TTL = timedelta(hours=24)


class PromoError(Exception):
    """A coupon that can't be used — the message is shown to the customer."""


# ── Helpers ──────────────────────────────────────────────────────────────────

def normalize_code(code: str | None) -> str:
    return (code or "").strip().upper()


def _oid(value) -> ObjectId | None:
    return ObjectId(value) if value and ObjectId.is_valid(str(value)) else None


async def payer_identity(payer_type: str, payer_id: str) -> dict:
    """Name and email for tracking pages — who used it, in plain words."""
    oid = _oid(payer_id)
    if payer_type == "organization":
        org = await db.organizations.find_one({"_id": oid}) if oid else None
        org = org or {}
        return {
            "name": org.get("name") or "Organization",
            "email": org.get("contact_email"),
        }
    user = await db.users.find_one({"_id": oid}) if oid else None
    user = user or {}
    return {
        "name": user.get("name") or f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or "Student",
        "email": user.get("email"),
    }


def coupon_state(coupon: dict, now: datetime | None = None) -> str:
    """What the admin sees: draft, paused, scheduled, active, expired, used_up, deleted."""
    now = now or datetime.utcnow()
    status = coupon.get("status", "draft")
    if status != "active":
        return status
    if coupon.get("ends_at") and coupon["ends_at"] < now:
        return "expired"
    if coupon.get("starts_at") and coupon["starts_at"] > now:
        return "scheduled"
    max_uses = coupon.get("max_uses")
    if max_uses and int(coupon.get("uses_count", 0)) >= int(max_uses):
        return "used_up"
    return "active"


def describe_coupon(coupon: dict) -> str:
    """'20% off', '$3.00 off', '5 free licences'."""
    kind = coupon.get("discount_type")
    value = float(coupon.get("value") or 0)
    if kind == "percent":
        return f"{value:g}% off"
    if kind == "fixed":
        return f"${value:,.2f} off"
    seats = int(value)
    return f"{seats} free licence{'s' if seats != 1 else ''}"


async def release_stale_reservations(coupon_id: ObjectId | None = None) -> None:
    """Give back uses held by checkouts that were abandoned."""
    query: dict = {
        "status": "reserved",
        "created_at": {"$lt": datetime.utcnow() - RESERVATION_TTL},
    }
    if coupon_id:
        query["coupon_id"] = coupon_id
    stale = await db.coupon_redemptions.find(query, {"_id": 1}).to_list(length=500)
    for row in stale:
        await release_redemption(row["_id"])


# ── Validation ───────────────────────────────────────────────────────────────

async def find_usable_coupon(
    code: str,
    *,
    payer_type: str,
    payer_id: str,
    quantity: int | None = None,
) -> dict:
    """The coupon for `code` if this payer may use it now, else PromoError."""
    code = normalize_code(code)
    if not code:
        raise PromoError("Enter a coupon code.")

    coupon = await db.coupons.find_one({"code": code})
    if not coupon or coupon.get("status") == "deleted":
        raise PromoError("This coupon code isn't valid.")

    now = datetime.utcnow()
    if coupon.get("status") != "active":
        raise PromoError("This coupon code isn't active.")
    if coupon.get("starts_at") and coupon["starts_at"] > now:
        raise PromoError("This coupon code isn't available yet.")
    if coupon.get("ends_at") and coupon["ends_at"] < now:
        raise PromoError("This coupon code has expired.")

    applies_to = coupon.get("applies_to", "both")
    if applies_to == "organization" and payer_type != "organization":
        raise PromoError("This coupon code is for schools and organizations only.")
    if applies_to == "student" and payer_type != "student":
        raise PromoError("This coupon code is for students only.")

    if coupon.get("organization_id") and str(coupon["organization_id"]) != str(payer_id):
        raise PromoError("This coupon code isn't valid for your organization.")

    min_seats = coupon.get("min_seats")
    if payer_type == "organization" and min_seats and int(quantity or 0) < int(min_seats):
        raise PromoError(f"Buy at least {int(min_seats)} licences to use this coupon code.")

    max_uses = coupon.get("max_uses")
    if max_uses:
        await release_stale_reservations(coupon["_id"])
        coupon = await db.coupons.find_one({"_id": coupon["_id"]}) or coupon
        if int(coupon.get("uses_count", 0)) >= int(max_uses):
            raise PromoError("This coupon code has been fully used.")

    used = await db.coupon_redemptions.count_documents({
        "coupon_id": coupon["_id"],
        "payer_type": payer_type,
        "payer_id": str(payer_id),
        "status": "redeemed",
    })
    if used >= int(coupon.get("max_uses_per_account") or 1):
        raise PromoError("You've already used this coupon code.")

    return coupon


def _coupon_discount(coupon: dict, subtotal_cents: int) -> tuple[int, int]:
    """(discount_cents, bonus_seats)."""
    kind = coupon.get("discount_type")
    value = float(coupon.get("value") or 0)
    if kind == "percent":
        return min(subtotal_cents, round(subtotal_cents * value / 100)), 0
    if kind == "fixed":
        return min(subtotal_cents, round(value * 100)), 0
    if kind == "bonus_seats":
        return 0, int(value)
    return 0, 0


# ── Quote ────────────────────────────────────────────────────────────────────

async def build_quote(payer: dict, code: str | None = None, quantity: int | None = None) -> dict:
    """
    The full price for this payer's checkout.

    Raises PromoError when a typed code can't be used. Everything is in cents;
    the route adds dollar figures for display.
    """
    payer_type = payer["payer_type"]
    payer_id = payer["payer_id"]
    code = normalize_code(code)

    quote: dict = {
        "payer_type": payer_type,
        "currency": "USD",
        "quantity": 1,
        "base_unit_cents": 0,
        "volume_discount_percent": 0,
        "subtotal_cents": 0,
        "promotion": None,
        "referral_discount_percent": 0,
        # Set when this student joined through a friend's link and hasn't paid
        # yet — their payment counts for the friend whichever discount is used.
        "referral_id": None,
        # Same, for a school that joined through another school's link.
        "org_referral_id": None,
        "wallet_balance_cents": 0,
        "wallet_applied_cents": 0,
        "total_cents": 0,
        "notes": [],
        # Coupon brought to sign-up (QR code) — the billing page applies it.
        "signup_coupon": None,
    }

    if payer_type == "organization":
        q = max(1, int(quantity or 0))
        unit, volume_pct = seat_unit_price(q)
        quote.update({
            "quantity": q,
            "base_unit_cents": unit,
            "volume_discount_percent": volume_pct,
            "subtotal_cents": unit * q,
        })
    else:
        base_cents, currency, _ = get_price_for_country(payer.get("country") or "")
        quote.update({
            "currency": currency.upper(),
            "base_unit_cents": base_cents,
            "subtotal_cents": base_cents,
        })

    subtotal = quote["subtotal_cents"]
    student = None
    referral_label = "Friend referral"
    referral_bonus_seats = 0
    if payer_type == "organization":
        referral = await org_referrals.pending_referral_for(payer_id)
        if referral:
            quote["org_referral_id"] = str(referral["_id"])
            quote["referral_discount_percent"] = int(referral.get("discount_percent") or 0)
            referral_bonus_seats = int(referral.get("bonus_seats") or 0)
            referral_label = "School referral"
    if payer_type == "student":
        student = await db.users.find_one({"_id": _oid(payer_id)}) or {}
        quote["signup_coupon"] = student.get("signup_coupon")
        referral = await referrals.pending_referral_for(student)
        if referral:
            quote["referral_id"] = str(referral["_id"])
            quote["referral_discount_percent"] = int(referral["discount_percent"])

    # ── One promotion: the typed coupon, otherwise the referral discount ──
    if code:
        coupon = await find_usable_coupon(
            code, payer_type=payer_type, payer_id=payer_id, quantity=quote["quantity"],
        )
        discount, bonus = _coupon_discount(coupon, subtotal)
        quote["promotion"] = {
            "kind": "coupon",
            "coupon_id": str(coupon["_id"]),
            "code": coupon["code"],
            "name": coupon.get("name"),
            "label": f"Coupon {coupon['code']} ({describe_coupon(coupon)})",
            "discount_type": coupon.get("discount_type"),
            "value": coupon.get("value"),
            "discount_cents": discount,
            "bonus_seats": bonus,
        }
        if quote["referral_discount_percent"] or referral_bonus_seats:
            quote["notes"].append(
                "Only one discount can be used per payment — your coupon replaces the referral discount."
            )
    elif quote["referral_discount_percent"] or referral_bonus_seats:
        pct = quote["referral_discount_percent"]
        perks = [p for p in [
            f"{pct}% off" if pct else None,
            f"{referral_bonus_seats} free licence{'s' if referral_bonus_seats != 1 else ''}" if referral_bonus_seats else None,
        ] if p]
        quote["promotion"] = {
            "kind": "referral",
            "code": referral.get("code"),
            "label": f"{referral_label} ({' + '.join(perks)})",
            "discount_type": "percent" if pct else "bonus_seats",
            "value": pct or referral_bonus_seats,
            "discount_cents": min(subtotal, round(subtotal * pct / 100)),
            "bonus_seats": referral_bonus_seats,
        }

    after_discount = subtotal - (quote["promotion"] or {}).get("discount_cents", 0)

    # ── Wallet (students) ──
    if student is not None:
        balance = max(0, int(student.get("wallet_balance_cents") or 0))
        quote["wallet_balance_cents"] = balance
        quote["wallet_applied_cents"] = min(balance, after_discount)

    total = after_discount - quote["wallet_applied_cents"]

    # Stripe can't charge less than $0.50: give back wallet first, then trim
    # the discount, so the customer pays the minimum rather than failing.
    if 0 < total < STRIPE_MIN_CHARGE_CENTS:
        short = STRIPE_MIN_CHARGE_CENTS - total
        from_wallet = min(short, quote["wallet_applied_cents"])
        quote["wallet_applied_cents"] -= from_wallet
        short -= from_wallet
        if short and quote["promotion"]:
            quote["promotion"]["discount_cents"] -= short
        total = STRIPE_MIN_CHARGE_CENTS

    quote["total_cents"] = max(0, total)
    return quote


def quote_public(quote: dict) -> dict:
    """Dollar figures alongside the cents, for the billing pages."""
    promo = quote.get("promotion")
    out = {
        **quote,
        "base_unit_price": quote["base_unit_cents"] / 100,
        "subtotal": quote["subtotal_cents"] / 100,
        "discount": (promo or {}).get("discount_cents", 0) / 100,
        "bonus_seats": (promo or {}).get("bonus_seats", 0),
        "wallet_balance": quote["wallet_balance_cents"] / 100,
        "wallet_applied": quote["wallet_applied_cents"] / 100,
        "total": quote["total_cents"] / 100,
        "free": quote["total_cents"] == 0,
    }
    if promo:
        out["promotion"] = {k: v for k, v in promo.items() if k != "coupon_id"}
    out.pop("referral_id", None)
    out.pop("org_referral_id", None)
    return out


# ── Reserve / confirm / release ──────────────────────────────────────────────

async def release_payer_reservations(payer_type: str, payer_id: str) -> None:
    """A new checkout replaces this payer's earlier unfinished ones."""
    rows = await db.coupon_redemptions.find(
        {"payer_type": payer_type, "payer_id": str(payer_id), "status": "reserved"},
        {"_id": 1},
    ).to_list(length=50)
    for row in rows:
        await release_redemption(row["_id"])


async def reserve_coupon(quote: dict, payer: dict) -> dict | None:
    """
    Hold one use of the quoted coupon for this checkout.

    Returns the redemption record (status "reserved"), or None when the quote
    carries no coupon. Raises PromoError if the last use went in the meantime.
    """
    promo = quote.get("promotion")
    if not promo or promo.get("kind") != "coupon":
        return None

    coupon_id = ObjectId(promo["coupon_id"])
    match: dict = {"_id": coupon_id, "status": "active"}
    coupon = await db.coupons.find_one({"_id": coupon_id})
    if coupon and coupon.get("max_uses"):
        match["$expr"] = {"$lt": [
            {"$add": [{"$ifNull": ["$uses_count", 0]}, {"$ifNull": ["$reserved_count", 0]}]},
            "$max_uses",
        ]}
    held = await db.coupons.find_one_and_update(
        match, {"$inc": {"reserved_count": 1}}, return_document=ReturnDocument.AFTER,
    )
    if not held:
        raise PromoError(
            "This coupon code has just been fully used. Try again in a little while or remove it."
        )

    figures = {
        "quantity": quote["quantity"],
        "currency": quote["currency"],
        "original_amount": quote["subtotal_cents"] / 100,
        "discount_amount": promo["discount_cents"] / 100,
        "bonus_seats": promo.get("bonus_seats", 0),
        "final_amount": quote["total_cents"] / 100,
    }

    # Signed up with this coupon? Move that row along rather than adding one.
    pending = await db.coupon_redemptions.find_one_and_update(
        {
            "coupon_id": coupon_id,
            "payer_type": payer["payer_type"],
            "payer_id": str(payer["payer_id"]),
            "status": "pending",
        },
        {"$set": {**figures, "status": "reserved", "reserved_at": datetime.utcnow()}},
        return_document=ReturnDocument.AFTER,
    )
    if pending:
        return pending

    who = await payer_identity(payer["payer_type"], payer["payer_id"])
    record = {
        "coupon_id": coupon_id,
        "code": promo["code"],
        "coupon_name": promo.get("name"),
        "payer_type": payer["payer_type"],
        "payer_id": str(payer["payer_id"]),
        "payer_name": who["name"],
        "payer_email": who["email"] or payer.get("email"),
        "quantity": quote["quantity"],
        "currency": quote["currency"],
        "original_amount": quote["subtotal_cents"] / 100,
        "discount_amount": promo["discount_cents"] / 100,
        "bonus_seats": promo.get("bonus_seats", 0),
        "final_amount": quote["total_cents"] / 100,
        "payment_id": None,
        "stripe_session_id": None,
        "status": "reserved",
        "created_at": datetime.utcnow(),
    }
    result = await db.coupon_redemptions.insert_one(record)
    record["_id"] = result.inserted_id
    return record


async def attach_redemption(redemption_id, *, payment_id: str, stripe_session_id: str) -> None:
    await db.coupon_redemptions.update_one(
        {"_id": redemption_id},
        {"$set": {"payment_id": payment_id, "stripe_session_id": stripe_session_id}},
    )


async def release_redemption(redemption_id) -> None:
    """Checkout abandoned. A sign-up coupon goes back to pending; others are released."""
    row = await db.coupon_redemptions.find_one({"_id": redemption_id, "status": "reserved"})
    if not row:
        return
    back_to = "pending" if row.get("source") == "signup" else "released"
    row = await db.coupon_redemptions.find_one_and_update(
        {"_id": redemption_id, "status": "reserved"},
        {"$set": {"status": back_to, "released_at": datetime.utcnow()}},
    )
    if row:
        await db.coupons.update_one({"_id": row["coupon_id"]}, {"$inc": {"reserved_count": -1}})


async def confirm_redemption(redemption_id) -> None:
    """The payment went through: count the use. Safe to call more than once."""
    now = datetime.utcnow()
    row = await db.coupon_redemptions.find_one_and_update(
        {"_id": redemption_id, "status": {"$in": ["reserved", "released", "pending"]}},
        {"$set": {"status": "redeemed", "redeemed_at": now}},
    )
    if not row:
        return
    inc = {"uses_count": 1}
    if row["status"] == "reserved":
        inc["reserved_count"] = -1
    await db.coupons.update_one({"_id": row["coupon_id"]}, {"$inc": inc})
    if row.get("payer_type") == "student" and _oid(row.get("payer_id")):
        # Used — stop suggesting it on the billing page.
        await db.users.update_one(
            {"_id": _oid(row["payer_id"]), "signup_coupon": row.get("code")},
            {"$unset": {"signup_coupon": ""}},
        )


# ── Sign-up coupons (QR code) ────────────────────────────────────────────────

async def check_public_coupon(code: str, *, count_scan: bool = False) -> dict:
    """
    For the sign-up page: is this a coupon a new student can use?

    `count_scan` adds one to the coupon's QR scan count, so the admin sees
    scans → sign-ups → payments.
    """
    code = normalize_code(code)
    coupon = await db.coupons.find_one({"code": code}) if code else None
    if coupon and count_scan:
        await db.coupons.update_one({"_id": coupon["_id"]}, {"$inc": {"qr_scans": 1}})
    try:
        coupon = await find_usable_coupon(code, payer_type="student", payer_id="")
    except PromoError as exc:
        return {"valid": False, "message": str(exc)}
    return {
        "valid": True,
        "code": coupon["code"],
        "name": coupon.get("name"),
        "summary": describe_coupon(coupon),
    }


async def attach_signup_coupon(user: dict, code: str | None) -> None:
    """
    A new student signed up with a coupon: remember it and record them as
    "pending" — signed up, not paid. It becomes a real use only at payment.

    An invalid code is ignored; it must never stop a sign-up.
    """
    code = normalize_code(code)
    if not code:
        return
    try:
        payer = {
            "payer_type": "student",
            "payer_id": str(user["_id"]),
            "email": user.get("email"),
            "country": user.get("country"),
        }
        try:
            coupon = await find_usable_coupon(code, payer_type="student", payer_id=payer["payer_id"])
            quote = await build_quote(payer, code)
        except PromoError:
            return
        promo = quote["promotion"] or {}
        await db.users.update_one({"_id": user["_id"]}, {"$set": {"signup_coupon": coupon["code"]}})
        await db.coupon_redemptions.insert_one({
            "coupon_id": coupon["_id"],
            "code": coupon["code"],
            "coupon_name": coupon.get("name"),
            "payer_type": "student",
            "payer_id": payer["payer_id"],
            "payer_name": user.get("name"),
            "payer_email": user.get("email"),
            "quantity": 1,
            "currency": quote["currency"],
            "original_amount": quote["subtotal_cents"] / 100,
            "discount_amount": promo.get("discount_cents", 0) / 100,
            "bonus_seats": 0,
            "final_amount": quote["total_cents"] / 100,
            "payment_id": None,
            "stripe_session_id": None,
            "source": "signup",
            "status": "pending",
            "created_at": datetime.utcnow(),
        })
    except Exception:  # noqa: BLE001 - never block a sign-up over a coupon
        logger.exception("Could not record sign-up coupon for %s", user.get("email"))


# ── Payment hook ─────────────────────────────────────────────────────────────

async def on_payment_paid(payment: dict) -> None:
    """
    Called once a payment is marked paid. Counts the coupon use, takes any
    wallet amount that was applied, and credits the referral.

    Payments with no promotion, wallet or referral return straight away.
    """
    promo = payment.get("promotion") or {}
    wallet_cents = int(payment.get("wallet_applied_cents") or 0)
    if not promo and not wallet_cents and not payment.get("referral_id") and not payment.get("org_referral_id"):
        return

    if promo.get("kind") == "coupon" and promo.get("redemption_id"):
        await confirm_redemption(_oid(promo["redemption_id"]))

    if wallet_cents and payment.get("payer_type") == "student":
        await referrals.wallet_debit_for_payment(payment, wallet_cents)

    if payment.get("referral_id"):
        await referrals.referral_paid(payment["referral_id"], payment)

    if payment.get("org_referral_id"):
        await org_referrals.referral_paid(payment["org_referral_id"], payment)


# ── Admin audit ──────────────────────────────────────────────────────────────

async def audit(admin: dict, action: str, *, coupon: dict | None = None, details: dict | None = None) -> None:
    """Every change an admin makes to a promotion, newest first on the admin page."""
    admin_name = "Admin"
    admin_oid = _oid(admin.get("user_id"))
    if admin_oid:
        doc = await db.users.find_one({"_id": admin_oid}, {"name": 1, "email": 1})
        if doc:
            admin_name = doc.get("name") or doc.get("email") or admin_name
    await db.promotion_audit.insert_one({
        "action": action,
        "admin_name": admin_name,
        "coupon_id": coupon.get("_id") if coupon else None,
        "code": coupon.get("code") if coupon else None,
        "details": details or {},
        "created_at": datetime.utcnow(),
    })
