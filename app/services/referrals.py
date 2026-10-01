# app/services/referrals.py
"""
Friend referrals and the student wallet.

    1. A solo student who has paid gets a personal link: /register?ref=CODE.
    2. A friend who signs up through it gets the referral discount (admin
       setting, 30% by default) on their payment.
    3. When enough of those friends have paid (admin setting, 5 by default)
       the student's own fee is refunded into their wallet.

Students see the wallet only as "refunded"; the balance is taken off their
next payment automatically.

Wallet money is a ledger: every credit and debit is a row in
`wallet_transactions`, and `users.wallet_balance_cents` is kept in step with
$inc so the balance can be read without summing the ledger.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import datetime
from uuid import uuid4

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.database.mongodb import db

logger = logging.getLogger(__name__)

SETTINGS_ID = "referral_program"

DEFAULT_SETTINGS = {
    "enabled": True,
    "discount_percent": 30,
    "referrals_required": 5,
    "max_refunds_per_student": 1,
}

# No 0/O or 1/I, so a code read aloud or off paper is typed right.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _oid(value) -> ObjectId | None:
    return ObjectId(value) if value and ObjectId.is_valid(str(value)) else None


# ── Settings ─────────────────────────────────────────────────────────────────

async def get_settings() -> dict:
    doc = await db.app_settings.find_one({"_id": SETTINGS_ID}) or {}
    return {k: doc.get(k, v) for k, v in DEFAULT_SETTINGS.items()}


async def save_settings(values: dict) -> dict:
    await db.app_settings.update_one(
        {"_id": SETTINGS_ID},
        {"$set": {**values, "updated_at": datetime.utcnow()}},
        upsert=True,
    )
    return await get_settings()


# ── Who can refer ────────────────────────────────────────────────────────────

def is_solo(user: dict) -> bool:
    return (
        user.get("role") == "student"
        and not user.get("organization_id")
        and user.get("student_type", "solo") != "organization"
    )


def can_refer(user: dict) -> bool:
    """Solo students who have paid. Organization students never pay themselves."""
    return bool(user) and is_solo(user) and user.get("subscription_status") == "active"


def referral_link(code: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/register?ref={code}"


async def ensure_referral_code(user: dict) -> str:
    """The student's code, created the first time it's needed."""
    if user.get("referral_code"):
        return user["referral_code"]

    stem = re.sub(r"[^A-Z]", "", (user.get("first_name") or user.get("name") or "").upper())[:6] or "QX"
    for _ in range(8):
        code = stem + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
        try:
            result = await db.users.update_one(
                {"_id": user["_id"], "referral_code": {"$exists": False}},
                {"$set": {"referral_code": code}},
            )
        except DuplicateKeyError:
            continue
        if result.modified_count:
            user["referral_code"] = code
            return code
        # Another request set it first — use theirs.
        fresh = await db.users.find_one({"_id": user["_id"]}, {"referral_code": 1})
        if fresh and fresh.get("referral_code"):
            user["referral_code"] = fresh["referral_code"]
            return fresh["referral_code"]
    raise RuntimeError("Could not generate a referral code")


async def find_referrer(code: str | None) -> dict | None:
    code = (code or "").strip().upper()
    if not code:
        return None
    user = await db.users.find_one({"referral_code": code, "role": "student"})
    return user if user and can_refer(user) else None


# ── Sign-up and payment ──────────────────────────────────────────────────────

async def attach_on_signup(new_user: dict, code: str | None) -> None:
    """
    Link a brand-new solo student to the friend whose link they used.

    Silently does nothing for an unknown or ineligible code — a bad link
    must never stop someone signing up.
    """
    try:
        program = await get_settings()
        if not program["enabled"]:
            return
        referrer = await find_referrer(code)
        if not referrer or referrer["_id"] == new_user.get("_id"):
            return
        if (referrer.get("email") or "").lower() == (new_user.get("email") or "").lower():
            return

        now = datetime.utcnow()
        await db.referrals.insert_one({
            "code": referrer["referral_code"],
            "referrer_id": str(referrer["_id"]),
            "referrer_name": referrer.get("name"),
            "referrer_email": referrer.get("email"),
            "referred_id": str(new_user["_id"]),
            "referred_name": new_user.get("name"),
            "referred_email": new_user.get("email"),
            "discount_percent": int(program["discount_percent"]),
            "status": "signed_up",
            "signed_up_at": now,
            "paid_at": None,
            "payment_id": None,
            "amount_paid": None,
            "refund_id": None,
        })
        await db.users.update_one(
            {"_id": new_user["_id"]},
            {"$set": {"referred_by": str(referrer["_id"]), "referred_by_code": referrer["referral_code"]}},
        )
    except DuplicateKeyError:
        pass  # already linked
    except Exception:  # noqa: BLE001 - never block a signup over a referral
        logger.exception("Could not record referral for %s", new_user.get("email"))


async def pending_referral_for(student: dict) -> dict | None:
    """The unpaid referral behind this student's signup, if the program is on."""
    if not student or not is_solo(student) or not student.get("referred_by"):
        return None
    program = await get_settings()
    if not program["enabled"]:
        return None
    return await db.referrals.find_one({"referred_id": str(student["_id"]), "status": "signed_up"})


async def referral_paid(referral_id: str, payment: dict) -> None:
    """The referred friend has paid — count it, and refund the referrer if due."""
    oid = _oid(referral_id)
    if not oid:
        return
    row = await db.referrals.find_one_and_update(
        {"_id": oid, "status": "signed_up"},
        {"$set": {
            "status": "paid",
            "paid_at": payment.get("paid_at") or datetime.utcnow(),
            "payment_id": str(payment.get("_id")),
            "amount_paid": payment.get("amount_total", payment.get("amount")),
            "promotion_used": (payment.get("promotion") or {}).get("kind"),
        }},
    )
    if row:
        await maybe_refund_referrer(row["referrer_id"])


async def _referrer_paid_cents(referrer_id: str) -> int:
    """What the referrer paid for their own access — that's what's refunded."""
    payment = await db.payments.find_one(
        {"payer_type": "student", "payer_id": referrer_id, "status": "paid"},
        sort=[("paid_at", 1)],
    )
    if not payment:
        return 0
    amount = payment.get("amount_total")
    if amount is None:
        amount = payment.get("amount") or 0
    cents = round(float(amount) * 100) + int(payment.get("wallet_applied_cents") or 0)
    return max(0, cents)


async def maybe_refund_referrer(referrer_id: str) -> None:
    """Every `referrals_required` paid friends refunds the referrer's fee, up to the cap."""
    program = await get_settings()
    needed = int(program["referrals_required"])
    cap = int(program["max_refunds_per_student"])

    while True:
        given = await db.wallet_transactions.count_documents(
            {"user_id": referrer_id, "type": "referral_refund"}
        )
        if given >= cap:
            return

        ready = await db.referrals.find(
            {"referrer_id": referrer_id, "status": "paid", "refund_id": None},
            {"_id": 1},
        ).sort("paid_at", 1).to_list(length=needed)
        if len(ready) < needed:
            return

        amount = await _referrer_paid_cents(referrer_id)
        if amount <= 0:
            return

        # Claim each friend for this refund. If another request got there
        # first, hand back what we claimed and stop — they're refunding.
        refund_id = str(uuid4())
        claimed = []
        for row in ready:
            res = await db.referrals.update_one(
                {"_id": row["_id"], "refund_id": None},
                {"$set": {"refund_id": refund_id}},
            )
            if res.modified_count:
                claimed.append(row["_id"])
        if len(claimed) < needed:
            await db.referrals.update_many(
                {"_id": {"$in": claimed}}, {"$set": {"refund_id": None}}
            )
            return

        await wallet_credit(
            referrer_id,
            amount,
            type_="referral_refund",
            note=f"Fee refunded — {needed} friends joined with your link",
            refund_id=refund_id,
        )
        await _notify_refund(referrer_id, amount, needed)


# ── Wallet ───────────────────────────────────────────────────────────────────

async def wallet_credit(user_id: str, cents: int, *, type_: str, note: str, **extra) -> None:
    oid = _oid(user_id)
    if not oid or cents == 0:
        return
    await db.users.update_one({"_id": oid}, {"$inc": {"wallet_balance_cents": int(cents)}})
    fresh = await db.users.find_one({"_id": oid}, {"wallet_balance_cents": 1}) or {}
    await db.wallet_transactions.insert_one({
        "user_id": str(user_id),
        "type": type_,
        "amount_cents": int(cents),
        "balance_after_cents": int(fresh.get("wallet_balance_cents") or 0),
        "note": note,
        "created_at": datetime.utcnow(),
        **extra,
    })


async def wallet_debit_for_payment(payment: dict, cents: int) -> None:
    """Take the wallet amount a checkout used. Once per payment."""
    user_id = str(payment.get("payer_id"))
    payment_id = str(payment.get("_id"))
    if await db.wallet_transactions.find_one({"payment_id": payment_id, "type": "payment"}):
        return
    oid = _oid(user_id)
    user = await db.users.find_one({"_id": oid}, {"wallet_balance_cents": 1}) if oid else None
    available = max(0, int((user or {}).get("wallet_balance_cents") or 0))
    take = min(int(cents), available)
    if take <= 0:
        return
    await wallet_credit(
        user_id, -take, type_="payment",
        note="Used toward Quest X access", payment_id=payment_id,
    )


async def _notify_refund(user_id: str, cents: int, friends: int) -> None:
    try:
        from app.core.email import send_referral_refund_email

        user = await db.users.find_one({"_id": _oid(user_id)})
        if not user or not user.get("email"):
            return
        await asyncio.to_thread(
            send_referral_refund_email,
            user["email"],
            user.get("first_name") or user.get("name") or "there",
            cents / 100,
            friends,
            f"{settings.FRONTEND_URL.rstrip('/')}/student/referrals",
        )
    except Exception:  # noqa: BLE001 - the refund stands even if the email fails
        logger.exception("Could not send referral refund email to %s", user_id)
