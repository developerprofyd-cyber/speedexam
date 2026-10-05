# app/routes/payments.py
"""
Payment routes for QuestX.

Endpoints
─────────
GET  /payments/pricing            → Public pricing table (no auth)
POST /payments/checkout           → Create an Airwallex checkout (JWT required)
GET  /payments/status             → Payment/subscription status for current user (JWT)

Who can pay
───────────
Both solo students (role=student) and organizations (role=organization).
Country is read from the payer's database profile; the frontend may also
pass an explicit `country` field in the checkout request body.

What payment unlocks
─────────────────────
A one-time annual subscription. On successful payment the payer document
receives  subscription_status: "active".
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4
import asyncio
import io
import logging
import re

from bson import ObjectId
from fastapi import (
    APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile,
)
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.core.config import settings
from app.core.email import send_payment_reminder_email
from app.core.storage import upload_file_to_storage
from app.services.email_prefs import should_send, unsubscribe_url
from app.core.security import _decode_token, get_current_admin, get_current_user
from app.database.mongodb import db
from app.services.invoices import (
    backfill_invoices_for_payer, backfill_missing_invoices, invoice_public,
    issue_invoice_and_notify, render_invoice_pdf,
)
from app.models.payment import CreateCheckoutRequest
from app.services.promotions import (
    PromoError, attach_redemption, build_quote, on_payment_paid,
    release_payer_reservations, release_redemption, reserve_coupon,
)
from app.services.airwallex_service import (
    AirwallexError,
    SignatureVerificationError,
    all_pricing,
    create_checkout_session,
    create_seat_checkout_session,
    retrieve_payment_intent,
    seat_quote,
    verify_webhook,
)

router = APIRouter(prefix="/payments", tags=["Payments"])

logger = logging.getLogger(__name__)

bearer_scheme = HTTPBearer()


# ── Private helpers ───────────────────────────────────────────────────────────

async def _get_current_payer(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """
    Decode the JWT and return a unified payer dict regardless of role.
    Accepts role = student | organization.
    """
    payload = _decode_token(credentials)
    role = payload.get("role")

    if role == "student":
        user_id = payload.get("user_id")
        if not user_id or not ObjectId.is_valid(user_id):
            raise HTTPException(status_code=401, detail="Invalid token payload")
        doc = await db.users.find_one({"_id": ObjectId(user_id), "role": "student"})
        if not doc:
            raise HTTPException(status_code=404, detail="Student not found")
        return {
            "payer_type": "student",
            "payer_id": str(doc["_id"]),
            "email": doc.get("email"),
            "country": doc.get("country"),
        }

    if role == "organization":
        org_id = payload.get("organization_id")
        if not org_id or not ObjectId.is_valid(org_id):
            raise HTTPException(status_code=401, detail="Invalid token payload")
        doc = await db.organizations.find_one({"_id": ObjectId(org_id)})
        if not doc:
            raise HTTPException(status_code=404, detail="Organization not found")
        return {
            "payer_type": "organization",
            "payer_id": str(doc["_id"]),
            "email": doc.get("contact_email"),
            "country": doc.get("country"),
        }

    raise HTTPException(
        status_code=403,
        detail="Access denied: student or organization account required",
    )


# ── Helpers ───────────────────────────────────────────────────────────────

async def _mark_payment_paid(
    payment: dict,
    *,
    payer_type: str,
    payer_id: str,
    amount_total: int | None = None,
    currency: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Persist a successful payment and activate the payer subscription."""
    now = now or datetime.utcnow()
    amount_total = amount_total or payment.get("amount_cents")
    currency = (currency or payment.get("currency") or "usd").upper()

    await db.payments.update_one(
        {"_id": payment["_id"]},
        {"$set": {
            "status": "paid",
            "paid_at": now,
            "amount_total": amount_total / 100 if amount_total is not None else payment.get("amount"),
            "currency": currency,
        }},
    )

    subscription_update = {
        "subscription_status": "active",
        "subscription_activated_at": now,
        "subscription_country": payment.get("country"),
        "subscription_currency": currency,
        "subscription_amount": amount_total / 100 if amount_total is not None else payment.get("amount"),
    }

    if payer_type == "student":
        await db.users.update_one(
            {"_id": ObjectId(payer_id), "role": "student"},
            {"$set": subscription_update},
        )
    else:
        update: dict = {"$set": subscription_update}
        # Organization seat/licence purchase → add the seats to their balance.
        seats = int(payment.get("seats") or 0)
        if seats > 0:
            update["$inc"] = {"seats_total": seats}
        await db.organizations.update_one({"_id": ObjectId(payer_id)}, update)

    # Invoice + payment confirmation, with the PDF attached.
    fresh = await db.payments.find_one({"_id": payment["_id"]})
    await issue_invoice_and_notify(fresh or payment)

    # Coupon use, wallet and referral bookkeeping. The customer has paid, so
    # a failure here is logged and never undoes their access.
    try:
        await on_payment_paid(fresh or payment)
    except Exception:  # noqa: BLE001
        logger.exception("Promotion bookkeeping failed for payment %s", payment.get("_id"))

    return {
        "status": "paid",
        "subscription_status": "active",
        "seats_added": int(payment.get("seats") or 0),
    }


async def _confirm_airwallex_payment(payment: dict, intent: dict) -> dict:
    """Confirm a successful Airwallex intent against the server-side quote."""
    expected_amount = payment.get("amount_cents")
    amount = intent.get("amount")
    if amount is not None:
        try:
            amount_cents = int(
                (Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        except (InvalidOperation, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid Airwallex payment amount") from exc
        if expected_amount is not None and amount_cents != int(expected_amount):
            raise HTTPException(status_code=400, detail="Airwallex payment amount mismatch")
    else:
        amount_cents = expected_amount

    currency = (intent.get("currency") or payment.get("currency") or "USD").upper()
    expected_currency = (payment.get("currency") or currency).upper()
    if currency != expected_currency:
        raise HTTPException(status_code=400, detail="Airwallex payment currency mismatch")

    return await _mark_payment_paid(
        payment,
        payer_type=payment["payer_type"],
        payer_id=payment["payer_id"],
        amount_total=amount_cents,
        currency=currency,
    )


def _school_discount_percent(student_count: int) -> int:
    if student_count >= 100:
        return 20
    if student_count >= 60:
        return 15
    if student_count >= 30:
        return 10
    return 0


# ── Routes ────────────────────────────────────────────────────────────────────


# 1. Public pricing table
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/pricing", summary="Get pricing per country")
async def get_pricing():
    """
    Returns the full country-based pricing table.
    No authentication required — call this from the registration/pricing page.
    """
    return {
        "pricing": all_pricing(),
        "school_discounts": [
            {"min_students": 30, "discount_percent": 10},
            {"min_students": 60, "discount_percent": 15},
            {"min_students": 100, "discount_percent": 20},
        ],
        "seat_tiers": seat_quote(1)["tiers"],
        "seat_base_price": seat_quote(1)["base_unit_price"],
    }


@router.get("/seat-pricing", summary="Live price breakdown for a seat/licence purchase")
async def get_seat_pricing(quantity: int = Query(1, ge=1, le=100000)):
    """
    Public. Given a number of student licences, returns the per-seat price,
    volume discount, total, and a 'next tier' nudge for the billing page.
    """
    return seat_quote(quantity)


@router.get("/unpaid-students", summary="List unpaid students for admin")
async def get_unpaid_students(
    admin: dict = Depends(get_current_admin),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
):
    """
    Return students who do not have an active subscription.
    Paginated: { count (total matching), students, skip, limit }.
    """
    # Organization students are covered by their school's licences, never a
    # personal subscription — they don't belong here.
    unpaid_filter = {
        "role": "student",
        "organization_id": {"$in": [None, ""]},
        "subscription_status": {"$ne": "active"},
    }
    total = await db.users.count_documents(unpaid_filter)
    unpaid_students = (
        await db.users.find(unpaid_filter)
        .sort("_id", -1)
        .skip(skip)
        .limit(limit)
        .to_list(length=limit)
    )

    return {
        "count": total,
        "skip": skip,
        "limit": limit,
        "students": [
            {
                "id": str(student["_id"]),
                "name": student.get("name"),
                "email": student.get("email"),
                "country": student.get("country"),
                "organization_id": student.get("organization_id"),
                "subscription_status": student.get("subscription_status", "inactive"),
                "created_at": student.get("created_at"),
            }
            for student in unpaid_students
        ],
    }


@router.post("/unpaid-students/reminders", summary="Send reminder emails to unpaid students")
async def send_unpaid_student_reminders(admin: dict = Depends(get_current_admin)):
    """
    Send reminder emails to students whose subscription is not active.
    """
    # Organization students are covered by their school's licences, never a
    # personal subscription — they don't belong here.
    unpaid_filter = {
        "role": "student",
        "organization_id": {"$in": [None, ""]},
        "subscription_status": {"$ne": "active"},
    }
    unpaid_students = await db.users.find(unpaid_filter).to_list(length=None)

    results = []
    for student in unpaid_students:
        email = student.get("email")
        name = student.get("name") or "Student"
        if not email:
            results.append({"id": str(student["_id"]), "status": "missing_email"})
            continue

        # A reminder to buy is promotional mail: never send it to someone
        # who has opted out, and always carry the unsubscribe link.
        if not await should_send(email, "marketing"):
            results.append({"id": str(student["_id"]), "email": email,
                            "status": "unsubscribed", "sent": False})
            continue

        sent = await asyncio.to_thread(
            send_payment_reminder_email,
            email,
            name,
            10.0,
            "USD",
            None,
            unsubscribe_url(email),
        )
        results.append({
            "id": str(student["_id"]),
            "email": email,
            "sent": bool(sent),
        })

    return {
        "sent_count": sum(1 for result in results if result.get("sent")),
        "results": results,
    }


# 2. Create Airwallex checkout
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/checkout", summary="Create an Airwallex checkout")
async def create_checkout(
    body: CreateCheckoutRequest,
    payer: dict = Depends(_get_current_payer),
):
    """
    Creates an Airwallex checkout (PaymentIntent + hosted payment page) for
    the authenticated student or organization.

    - Country is taken from the payer's profile.
    - Optionally, the frontend can pass `country` in the request body to override.
    - `code` applies a coupon. Students who joined through a friend's link get
      the referral discount instead when no coupon is given — never both.
    - Returns `{ checkout_url }` — redirect the user to this URL. When
      discounts bring the price to zero there is nothing to charge: access is
      granted straight away and the URL is the success page.
    """
    payer_type = payer["payer_type"]
    payer_id = payer["payer_id"]
    quantity = None

    if payer_type == "organization":
        # Seats ARE the subscription. Orgs can top up any time.
        quantity = int(body.quantity or 0)
        if quantity < 1:
            raise HTTPException(
                status_code=400,
                detail="Specify how many student licences to buy (quantity >= 1).",
            )
    else:
        # Resolve country: body override → profile → error
        country = body.country or payer.get("country")
        if not country:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Country not found on your profile. "
                    "Please provide 'country' in the request body."
                ),
            )
        payer = {**payer, "country": country}

        # Prevent duplicate active subscriptions
        existing_paid = await db.payments.find_one({
            "payer_id": payer_id,
            "payer_type": payer_type,
            "status": "paid",
        })
        if existing_paid:
            raise HTTPException(
                status_code=409,
                detail="A paid subscription already exists for this account.",
            )

    # Price it server-side — the same quote the billing page showed.
    await release_payer_reservations(payer_type, payer_id)
    try:
        quote = await build_quote(payer, body.code, quantity)
        redemption = await reserve_coupon(quote, payer)
    except PromoError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    promo = quote["promotion"]
    promotion_record = None
    if promo:
        promotion_record = {
            k: promo.get(k) for k in (
                "kind", "code", "name", "label", "discount_type", "value",
                "discount_cents", "bonus_seats", "coupon_id",
            )
        }
        if redemption:
            promotion_record["redemption_id"] = str(redemption["_id"])
    bonus_seats = int((promo or {}).get("bonus_seats") or 0)
    total_cents = quote["total_cents"]
    currency = quote["currency"]

    record: dict = {
        "payer_type": payer_type,
        "payer_id": payer_id,
        "email": payer["email"],
        "currency": currency,
        "amount": total_cents / 100,
        "amount_cents": total_cents,
        "subtotal_cents": quote["subtotal_cents"],
        "promotion": promotion_record,
        "wallet_applied_cents": quote["wallet_applied_cents"],
        "referral_id": quote.get("referral_id"),
        "org_referral_id": quote.get("org_referral_id"),
        "status": "pending",
        "created_at": datetime.utcnow(),
    }
    if payer_type == "organization":
        unit_cents = quote["base_unit_cents"]
        record.update({
            "purchase_type": "seats",
            "seats": quantity + bonus_seats,
            "paid_seats": quantity,
            "bonus_seats": bonus_seats,
            "unit_amount": unit_cents / 100,
            "unit_amount_cents": unit_cents,
            "discount_percent": quote["volume_discount_percent"],
        })
    else:
        record.update({
            "country": payer["country"],
            "discount_percent": 0,
            "original_amount_cents": quote["subtotal_cents"],
            "student_count": None,
        })

    success_base = (
        f"{settings.FRONTEND_URL}/organization/billing"
        if payer_type == "organization"
        else f"{settings.FRONTEND_URL}/payment/success"
    )

    # ── Fully covered by discounts: nothing to charge ────────────────────────
    if total_cents == 0:
        session_id = f"free_{uuid4().hex}"
        record.update({"provider": "free", "free_checkout_id": session_id, "free_checkout": True})
        result = await db.payments.insert_one(record)
        record["_id"] = result.inserted_id
        if redemption:
            await attach_redemption(
                redemption["_id"], payment_id=str(result.inserted_id), checkout_id=session_id,
            )
        await _mark_payment_paid(
            record, payer_type=payer_type, payer_id=payer_id, amount_total=0, currency=currency,
        )
        return {
            "checkout_url": f"{success_base}?session_id={session_id}",
            "session_id": session_id,
            "free": True,
            "amount": 0,
            "currency": currency,
            "seats": record.get("seats"),
        }

    # ── Airwallex checkout ───────────────────────────────────────────────────
    promo_label = (promo or {}).get("label")
    extra_metadata = {"promo_code": promo["code"]} if promo and promo.get("code") else {}
    try:
        if payer_type == "organization":
            session = create_seat_checkout_session(
                organization_id=payer_id,
                quantity=quantity,
                payer_email=payer["email"],
                frontend_url=settings.FRONTEND_URL,
                total_cents=total_cents if promo else None,
                promo_label=promo_label,
                bonus_seats=bonus_seats,
                extra_metadata=extra_metadata,
            )
        else:
            session = create_checkout_session(
                payer_type=payer_type,
                payer_id=payer_id,
                country=payer["country"],
                payer_email=payer["email"],
                frontend_url=settings.FRONTEND_URL,
                amount_cents=total_cents,
                promo_label=promo_label,
                extra_metadata=extra_metadata,
            )
    except AirwallexError as exc:
        if redemption:
            await release_redemption(redemption["_id"])
        logger.error("Airwallex checkout failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="Payment provider unavailable. Please try again shortly.",
        )

    record.update({"provider": "airwallex", "airwallex_payment_intent_id": session.id})
    result = await db.payments.insert_one(record)
    if redemption:
        await attach_redemption(
            redemption["_id"], payment_id=str(result.inserted_id), checkout_id=session.id,
        )

    response = {
        "checkout_url": session.url,
        "session_id": session.id,
        "payment_intent_id": session.id,
        # The frontend opens the hosted payment page with Airwallex.js,
        # which needs the intent's client secret.
        "client_secret": session.client_secret,
        "payment_method": "airwallex",
        "amount": total_cents / 100,
        "currency": currency.upper(),
    }
    if payer_type == "organization":
        response.update({
            "seats": record["seats"],
            "unit_amount": record["unit_amount"],
            "discount_percent": record["discount_percent"],
        })
    else:
        response["country"] = payer["country"]
    if promo:
        response["promotion"] = promo_label
    return response


# 3. Verify a checkout (also reconciles missed webhooks)
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/verify/{session_id}", summary="Verify an Airwallex checkout")
async def verify_checkout(
    session_id: str,
    payer: dict = Depends(_get_current_payer),
):
    """
    Call this from your frontend's success-redirect page (e.g. after Airwallex
    sends the user back to /payment/success?session_id=<payment intent id>).

    Looks up the PaymentIntent directly with Airwallex, and if it SUCCEEDED,
    marks the payment record as paid and activates the payer's subscription.
    Safe to call multiple times — it's a no-op if already paid.
    """
    payer_type = payer["payer_type"]
    payer_id = payer["payer_id"]

    payment = await db.payments.find_one({
        "$or": [
            {"airwallex_payment_intent_id": session_id},
            {"free_checkout_id": session_id},
            # Payments taken before the move to Airwallex
            {"stripe_session_id": session_id},
        ]
    })
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")

    # Make sure the caller actually owns this payment
    if payment["payer_id"] != payer_id or payment["payer_type"] != payer_type:
        raise HTTPException(status_code=403, detail="This payment does not belong to you")

    if payment["status"] == "paid":
        return {"status": "paid", "subscription_status": "active", "already_confirmed": True}

    if not payment.get("airwallex_payment_intent_id"):
        return {"status": payment["status"], "subscription_status": "inactive"}

    try:
        intent = retrieve_payment_intent(payment["airwallex_payment_intent_id"])
    except AirwallexError as exc:
        logger.error("Airwallex lookup failed for %s: %s", session_id, exc)
        raise HTTPException(
            status_code=503, detail="Payment provider unavailable. Please try again shortly.",
        )

    if (intent.get("status") or "").upper() != "SUCCEEDED":
        return {"status": payment["status"], "subscription_status": "inactive"}

    return await _confirm_airwallex_payment(payment, intent)


# 4. Airwallex webhook endpoint
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/airwallex/webhook", summary="Handle Airwallex payment completion", include_in_schema=False)
async def airwallex_webhook(
    request: Request,
    timestamp: str = Header(..., alias="x-timestamp"),
    signature: str = Header(..., alias="x-signature"),
):
    """
    Receive Airwallex webhook events, verify the raw signed payload and mark
    payments as paid when a PaymentIntent succeeds.
    """
    if not settings.AIRWALLEX_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Airwallex webhook secret is not configured")

    payload = await request.body()
    try:
        event = verify_webhook(payload, signature, timestamp)
    except SignatureVerificationError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Airwallex webhook: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Airwallex webhook payload") from exc

    if event.get("name") != "payment_intent.succeeded":
        return {"received": True, "ignored": event.get("name")}

    event_id = event.get("id")
    intent_id = ((event.get("data") or {}).get("object") or {}).get("id")
    if not event_id or not intent_id:
        raise HTTPException(status_code=400, detail="Missing Airwallex event or payment intent id")

    payment = await db.payments.find_one({"airwallex_payment_intent_id": intent_id})
    if not payment:
        return {"received": True, "status": "ignored"}
    if payment.get("status") == "paid" or event_id in payment.get("airwallex_event_ids", []):
        return {"received": True, "status": "already_paid"}

    # The amount is taken from the server-created payment record, never the
    # event payload. This matches the amount approved at checkout.
    await _mark_payment_paid(
        payment,
        payer_type=payment["payer_type"],
        payer_id=payment["payer_id"],
        amount_total=payment.get("amount_cents"),
        currency=payment.get("currency"),
    )
    await db.payments.update_one(
        {"_id": payment["_id"]},
        {"$addToSet": {"airwallex_event_ids": event_id}},
    )
    return {"received": True, "status": "paid"}


# 5. Payment / Subscription Status
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/status", summary="Get payment status for the authenticated payer")
async def payment_status(payer: dict = Depends(_get_current_payer)):
    """
    Returns the subscription status and last successful payment details for
    the authenticated student or organization.
    """
    payer_type = payer["payer_type"]
    payer_id = payer["payer_id"]

    pending_payment = await db.payments.find_one(
        {"payer_id": payer_id, "payer_type": payer_type, "status": "pending"},
        sort=[("created_at", -1)],
    )

    if pending_payment and pending_payment.get("airwallex_payment_intent_id"):
        try:
            intent = retrieve_payment_intent(pending_payment["airwallex_payment_intent_id"])
        except AirwallexError:
            intent = None

        if intent and (intent.get("status") or "").upper() == "SUCCEEDED":
            try:
                await _confirm_airwallex_payment(pending_payment, intent)
            except HTTPException:
                logger.warning(
                    "Airwallex intent %s did not match its payment record",
                    pending_payment["airwallex_payment_intent_id"],
                )

    # Fetch the most recent paid record
    last_payment = await db.payments.find_one(
        {"payer_id": payer_id, "payer_type": payer_type, "status": "paid"},
        sort=[("paid_at", -1)],
    )

    # Read subscription_status from the source document
    if payer_type == "student":
        doc = await db.users.find_one({"_id": ObjectId(payer_id)})
    else:
        doc = await db.organizations.find_one({"_id": ObjectId(payer_id)})

    subscription_status = (doc or {}).get("subscription_status", "inactive")

    response: dict = {
        "payer_type": payer_type,
        "payer_id": payer_id,
        "subscription_status": subscription_status,
    }

    if last_payment:
        response.update({
            "last_payment_amount": last_payment.get("amount_total")
                or last_payment.get("amount"),
            "last_payment_currency": last_payment.get("currency"),
            "last_payment_date": (
                last_payment["paid_at"].isoformat()
                if last_payment.get("paid_at")
                else None
            ),
            "stripe_session_id": last_payment.get("stripe_session_id"),
            "airwallex_payment_intent_id": last_payment.get("airwallex_payment_intent_id"),
        })

    if payer_type == "organization":
        response["licence"] = await _licence_summary(payer_id)

    return response


# ── Organization licences (seats) ────────────────────────────────────────────

async def _licence_summary(org_id: str) -> dict:
    """
    Seat accounting for an organization.
      seats_total     — licences ever purchased (paid)
      seats_used      — students the coordinator has assigned a licence to
      seats_available — spare licences left to assign
      unlicensed      — roster students still waiting for a licence
      over_allocated  — assigned beyond what's paid for (should stay 0)
    """
    org = await db.organizations.find_one({"_id": ObjectId(org_id)})
    seats_total = int((org or {}).get("seats_total", 0) or 0)
    base = {"role": "student", "organization_id": org_id, "status": {"$ne": "deleted"}}
    # A student holds a licence unless `licensed` is explicitly False —
    # students predating assignable licences are grandfathered in.
    seats_used = await db.users.count_documents({**base, "licensed": {"$ne": False}})
    unlicensed = await db.users.count_documents({**base, "licensed": False})
    return {
        "seats_total": seats_total,
        "seats_used": seats_used,
        "seats_available": max(0, seats_total - seats_used),
        "unlicensed": unlicensed,
        "over_allocated": max(0, seats_used - seats_total),
        "subscription_status": (org or {}).get("subscription_status", "inactive"),
        "has_paid": seats_total > 0,
    }


@router.get("/licence", summary="Organization licence / seat balance")
async def get_licence(payer: dict = Depends(_get_current_payer)):
    if payer["payer_type"] != "organization":
        raise HTTPException(status_code=403, detail="Organizations only")
    return await _licence_summary(payer["payer_id"])


@router.get("/history", summary="Payment / purchase history for the current payer")
async def payment_history(payer: dict = Depends(_get_current_payer)):
    rows = (
        await db.payments.find({
            "payer_id": payer["payer_id"],
            "payer_type": payer["payer_type"],
        })
        .sort("created_at", -1)
        .to_list(length=500)
    )
    out = []
    for r in rows:
        out.append({
            "id": str(r["_id"]),
            "status": r.get("status"),
            "purchase_type": r.get("purchase_type", "subscription"),
            "seats": r.get("seats"),
            "unit_amount": r.get("unit_amount"),
            "amount": r.get("amount_total") or r.get("amount"),
            "currency": (r.get("currency") or "USD").upper(),
            "discount_percent": r.get("discount_percent", 0),
            "promotion": (r.get("promotion") or {}).get("label"),
            "discount": ((r.get("promotion") or {}).get("discount_cents") or 0) / 100,
            "bonus_seats": r.get("bonus_seats") or 0,
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
            "paid_at": r["paid_at"].isoformat() if r.get("paid_at") else None,
            "stripe_session_id": r.get("stripe_session_id"),
            "airwallex_payment_intent_id": r.get("airwallex_payment_intent_id"),
            "offline": bool(r.get("offline")),
        })
    return out


# ── Admin: offline organization payments ─────────────────────────────────────
# When a school can't pay through Airwallex (card declined, bank transfer,
# purchase order…) it pays offline and the admin records it here. The licences
# land in the school's pool exactly as a card purchase would, and the
# coordinator assigns them to students from their own portal as usual.

@router.post(
    "/admin/organizations/{org_id}/offline-payment",
    summary="Record an offline payment for an organization and add licences",
)
async def admin_record_org_offline_payment(
    org_id: str,
    seats: int = Form(..., ge=1, le=100000, description="Student licences to add"),
    amount: float = Form(..., gt=0, description="Amount the organization paid (USD)"),
    note: str | None = Form(None, description="e.g. bank reference, cheque number"),
    file: UploadFile | None = File(None, description="Optional receipt / transfer slip"),
    admin: dict = Depends(get_current_admin),
):
    if not ObjectId.is_valid(org_id):
        raise HTTPException(status_code=404, detail="Organization not found")
    org = await db.organizations.find_one({"_id": ObjectId(org_id)})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    receipt_url = None
    if file is not None and file.filename:
        content_type = file.content_type or ""
        if not (content_type.startswith("image/") or content_type == "application/pdf"):
            raise HTTPException(status_code=400, detail="Receipt must be an image or a PDF")
        file_bytes = await file.read()
        if file_bytes:
            try:
                receipt_url = upload_file_to_storage(
                    file_bytes, file.filename, content_type, folder="receipts",
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc

    amount_cents = int(
        (Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    unit_cents = int(
        (Decimal(amount_cents) / seats).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    now = datetime.utcnow()

    record = {
        "payer_type": "organization",
        "payer_id": org_id,
        "email": org.get("contact_email"),
        "currency": "USD",
        "amount": amount_cents / 100,
        "amount_cents": amount_cents,
        "purchase_type": "seats",
        "provider": "offline",
        "offline": True,
        "seats": seats,
        "paid_seats": seats,
        "bonus_seats": 0,
        "unit_amount": unit_cents / 100,
        "unit_amount_cents": unit_cents,
        "discount_percent": 0,
        "note": (note or "").strip() or None,
        "receipt_url": receipt_url,
        "recorded_by": admin.get("email") or admin.get("user_id"),
        "status": "pending",
        "created_at": now,
    }
    result = await db.payments.insert_one(record)
    record["_id"] = result.inserted_id

    # Same path as a card payment: marks it paid, adds the seats, activates the
    # organization and emails the invoice.
    await _mark_payment_paid(
        record, payer_type="organization", payer_id=org_id,
        amount_total=amount_cents, currency="USD", now=now,
    )

    invoice = await db.invoices.find_one({"payment_id": str(result.inserted_id)})
    return {
        "message": f"Payment recorded and {seats} licence(s) added to {org.get('name') or 'the organization'}.",
        "payment_id": str(result.inserted_id),
        "seats_added": seats,
        "invoice_number": (invoice or {}).get("invoice_number"),
        "licence": await _licence_summary(org_id),
    }


@router.get(
    "/admin/organizations/{org_id}/payments",
    summary="An organization's licence balance and purchases, for the admin",
)
async def admin_org_payments(org_id: str, admin: dict = Depends(get_current_admin)):
    if not ObjectId.is_valid(org_id):
        raise HTTPException(status_code=404, detail="Organization not found")
    if not await db.organizations.find_one({"_id": ObjectId(org_id)}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Organization not found")

    rows = (
        await db.payments.find({
            "payer_type": "organization", "payer_id": org_id, "status": "paid",
        })
        .sort("paid_at", -1)
        .to_list(length=200)
    )
    return {
        "licence": await _licence_summary(org_id),
        "payments": [
            {
                "id": str(r["_id"]),
                "seats": r.get("seats"),
                "amount": r.get("amount_total") or r.get("amount"),
                "currency": (r.get("currency") or "USD").upper(),
                "offline": bool(r.get("offline")),
                "note": r.get("note"),
                "receipt_url": r.get("receipt_url"),
                "recorded_by": r.get("recorded_by"),
                "paid_at": r["paid_at"].isoformat() if r.get("paid_at") else None,
            }
            for r in rows
        ],
    }

# ── Invoices ─────────────────────────────────────────────────────────────────
# One invoice per paid payment, issued automatically when the payment lands.
# Listed and downloaded from the payer's own billing page; admins can pull any
# of them for support.

@router.get("/invoices", summary="Invoices for the current payer")
async def list_invoices(payer: dict = Depends(_get_current_payer)):
    # Payments made before invoicing existed get their invoice the first time
    # the payer looks, so nothing from the past is missing here.
    await backfill_invoices_for_payer(payer["payer_type"], payer["payer_id"])

    rows = (
        await db.invoices.find({
            "payer_id": payer["payer_id"],
            "payer_type": payer["payer_type"],
        })
        .sort([("paid_at", -1), ("issued_at", -1)])
        .to_list(length=500)
    )
    return [invoice_public(r) for r in rows]


@router.get("/invoices/{invoice_id}/pdf", summary="Download one invoice as a PDF")
async def download_invoice(invoice_id: str, token: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(invoice_id):
        raise HTTPException(status_code=400, detail="Invalid invoice id")

    invoice = await db.invoices.find_one({"_id": ObjectId(invoice_id)})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    # An invoice is only for the party it was billed to — or an admin.
    role = token.get("role")
    if role != "admin":
        owner_id = (
            token.get("organization_id") if role == "organization" else token.get("user_id")
        )
        if not owner_id or str(invoice.get("payer_id")) != str(owner_id):
            raise HTTPException(status_code=403, detail="This invoice isn't yours")

    pdf = render_invoice_pdf(invoice)
    number = invoice.get("invoice_number") or invoice_id
    return StreamingResponse(
        io.BytesIO(pdf),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="invoice-{number}.pdf"'},
    )


@router.get("/admin/invoices", summary="Every invoice, for the admin portal")
async def admin_list_invoices(
    admin: dict = Depends(get_current_admin),
    search: str | None = Query(None, description="matches invoice number, name or email"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """Who paid, what for and when — each row downloadable as its PDF."""
    # Payments that predate invoicing get theirs here, so the admin sees every
    # payment ever taken rather than only the customers who happened to visit
    # their own billing page.
    await backfill_missing_invoices()

    query: dict = {}
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [
            {"invoice_number": rx},
            {"email": rx},
            {"bill_to.name": rx},
            {"bill_to.email": rx},
        ]

    total = await db.invoices.count_documents(query)
    # Newest payment first. Sorting by issued_at put a late-issued invoice
    # (one backfilled long after its payment) above payments that actually
    # came in after it.
    rows = (
        await db.invoices.find(query)
        .sort([("paid_at", -1), ("issued_at", -1)])
        .skip(skip)
        .limit(limit)
        .to_list(length=limit)
    )

    items = []
    for r in rows:
        bill = r.get("bill_to") or {}
        items.append({
            **invoice_public(r),
            "payer_type": r.get("payer_type"),
            "payer_name": bill.get("name"),
            "payer_email": bill.get("email") or r.get("email"),
            "payment_reference": r.get("payment_reference"),
            # Everything on the PDF, for the expandable row.
            "line_items": r.get("line_items") or [],
            "subtotal": r.get("subtotal"),
            "tax_label": r.get("tax_label"),
            "tax_percent": r.get("tax_percent"),
            "tax_amount": r.get("tax_amount"),
            "amount_paid": r.get("amount_paid"),
            "balance_due": r.get("balance_due"),
            "bill_to": {
                k: bill.get(k) for k in
                ("name", "attention", "email", "address_line1", "city", "state", "country")
            },
        })

    return {
        "items": items,
        "total": total,
        "skip": skip,
        "limit": limit,
        "summary": await _invoice_summary(query),
    }


async def _invoice_summary(query: dict) -> dict:
    """Totals across every invoice matching `query` (not just this page).

    Money is kept per currency — adding USD to GBP would be meaningless.
    """
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)

    def bucket() -> dict:
        return {"amount": 0.0, "count": 0}

    by_currency: dict[str, dict] = {}
    seats_sold = 0
    async for inv in db.invoices.find(
        query,
        {"total": 1, "currency": 1, "payer_type": 1, "paid_at": 1, "issued_at": 1,
         "payment_method": 1, "line_items": 1},
    ):
        cur = (inv.get("currency") or "USD").upper()
        amount = float(inv.get("total") or 0)
        when = inv.get("paid_at") or inv.get("issued_at")
        offline = (inv.get("payment_method") or "").lower().startswith("offline")

        c = by_currency.setdefault(cur, {
            "currency": cur, "all": bucket(), "this_month": bucket(),
            "solo": bucket(), "school": bucket(), "online": bucket(), "offline": bucket(),
        })
        keys = ["all", "school" if inv.get("payer_type") == "organization" else "solo",
                "offline" if offline else "online"]
        if isinstance(when, datetime) and when >= month_start:
            keys.append("this_month")
        for k in keys:
            c[k]["amount"] = round(c[k]["amount"] + amount, 2)
            c[k]["count"] += 1

        if inv.get("payer_type") == "organization":
            for item in inv.get("line_items") or []:
                if "licence" in (item.get("description") or "").lower():
                    seats_sold += int(item.get("quantity") or 0)

    currencies = sorted(by_currency.values(), key=lambda c: -c["all"]["amount"])
    return {"by_currency": currencies, "licences_sold": seats_sold}
