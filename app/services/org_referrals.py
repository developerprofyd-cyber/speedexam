# app/services/org_referrals.py
"""
School-to-school referrals.

    1. An organization that has bought licences gets a link:
       /register?oref=CODE (opens the organization sign-up form).
    2. A school that signs up through it gets free licences with its first
       licence purchase (admin setting, 5 by default), plus an optional
       percentage off that purchase (admin setting, 0% by default).
    3. When it pays, the referring school is rewarded with free licences
       (admin setting: 5 for every 1 school by default), added straight to its
       licence balance.

The new school's free licences come with its first paid purchase rather than
at sign-up, so registering throwaway schools earns nothing.

Organizations have no wallet — free licences are their reward.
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

SETTINGS_ID = "org_referral_program"

DEFAULT_SETTINGS = {
    "enabled": True,
    "referred_bonus_seats": 5,   # free licences for the new school, with its first purchase
    "discount_percent": 0,       # optional % off the new school's first purchase
    "referrals_required": 1,     # paid schools per reward for the referrer
    "reward_seats": 5,           # free licences per reward for the referrer
}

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

def can_refer(org: dict) -> bool:
    """Verified organizations that have bought licences."""
    return bool(org) and org.get("is_verified") is True and int(org.get("seats_total") or 0) > 0


def referral_link(code: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/register?oref={code}"


async def ensure_code(org: dict) -> str:
    """The organization's code, created the first time it's needed."""
    if org.get("org_referral_code"):
        return org["org_referral_code"]

    stem = re.sub(r"[^A-Z]", "", (org.get("name") or "").upper())[:6] or "SCHOOL"
    for _ in range(8):
        code = stem + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
        try:
            result = await db.organizations.update_one(
                {"_id": org["_id"], "org_referral_code": {"$exists": False}},
                {"$set": {"org_referral_code": code}},
            )
        except DuplicateKeyError:
            continue
        if result.modified_count:
            org["org_referral_code"] = code
            return code
        fresh = await db.organizations.find_one({"_id": org["_id"]}, {"org_referral_code": 1})
        if fresh and fresh.get("org_referral_code"):
            org["org_referral_code"] = fresh["org_referral_code"]
            return fresh["org_referral_code"]
    raise RuntimeError("Could not generate an organization referral code")


async def find_referrer(code: str | None) -> dict | None:
    code = (code or "").strip().upper()
    if not code:
        return None
    org = await db.organizations.find_one({"org_referral_code": code})
    return org if can_refer(org) else None


# ── Sign-up and payment ──────────────────────────────────────────────────────

async def attach_on_verify(org: dict) -> None:
    """
    Called once a new organization verifies its email. If it registered
    through another school's link, record the referral.

    The code was saved on the organization at registration
    (`pending_org_referral_code`); an unknown or ineligible one is dropped
    silently — a bad link never stops a school signing up.
    """
    code = org.get("pending_org_referral_code")
    if not code:
        return
    try:
        await db.organizations.update_one({"_id": org["_id"]}, {"$unset": {"pending_org_referral_code": ""}})
        program = await get_settings()
        if not program["enabled"]:
            return
        referrer = await find_referrer(code)
        if not referrer or referrer["_id"] == org["_id"]:
            return
        if (referrer.get("contact_email") or "").lower() == (org.get("contact_email") or "").lower():
            return

        await db.org_referrals.insert_one({
            "code": referrer["org_referral_code"],
            "referrer_org_id": str(referrer["_id"]),
            "referrer_name": referrer.get("name"),
            "referrer_email": referrer.get("contact_email"),
            "referred_org_id": str(org["_id"]),
            "referred_name": org.get("name"),
            "referred_email": org.get("contact_email"),
            # What the new school was promised when it signed up.
            "discount_percent": int(program["discount_percent"]),
            "bonus_seats": int(program["referred_bonus_seats"]),
            "status": "signed_up",
            "signed_up_at": datetime.utcnow(),
            "paid_at": None,
            "payment_id": None,
            "amount_paid": None,
            "reward_id": None,
        })
        await db.organizations.update_one(
            {"_id": org["_id"]},
            {"$set": {"referred_by_org": str(referrer["_id"]), "referred_by_org_code": referrer["org_referral_code"]}},
        )
    except DuplicateKeyError:
        pass
    except Exception:  # noqa: BLE001 - never block a sign-up over a referral
        logger.exception("Could not record organization referral for %s", org.get("contact_email"))


async def pending_referral_for(org_id: str) -> dict | None:
    """The unpaid referral behind this organization's sign-up, if the program is on."""
    program = await get_settings()
    if not program["enabled"]:
        return None
    return await db.org_referrals.find_one({"referred_org_id": str(org_id), "status": "signed_up"})


async def referral_paid(referral_id: str, payment: dict) -> None:
    """The referred school bought its licences — count it and reward the referrer."""
    oid = _oid(referral_id)
    if not oid:
        return
    row = await db.org_referrals.find_one_and_update(
        {"_id": oid, "status": "signed_up"},
        {"$set": {
            "status": "paid",
            "paid_at": payment.get("paid_at") or datetime.utcnow(),
            "payment_id": str(payment.get("_id")),
            "amount_paid": payment.get("amount_total", payment.get("amount")),
            "seats_bought": payment.get("paid_seats") or payment.get("seats"),
            "bonus_seats_received": int(payment.get("bonus_seats") or 0),
            "promotion_used": (payment.get("promotion") or {}).get("kind"),
        }},
    )
    if row:
        await maybe_reward_referrer(row["referrer_org_id"])


async def maybe_reward_referrer(referrer_org_id: str) -> None:
    """Every `referrals_required` paid schools adds `reward_seats` free licences."""
    program = await get_settings()
    needed = int(program["referrals_required"])
    seats = int(program["reward_seats"])
    if seats <= 0:
        return

    while True:
        ready = await db.org_referrals.find(
            {"referrer_org_id": referrer_org_id, "status": "paid", "reward_id": None},
            {"_id": 1, "referred_name": 1},
        ).sort("paid_at", 1).to_list(length=needed)
        if len(ready) < needed:
            return

        # Claim each school for this reward; back off if another request won.
        reward_id = str(uuid4())
        claimed = []
        for row in ready:
            res = await db.org_referrals.update_one(
                {"_id": row["_id"], "reward_id": None},
                {"$set": {"reward_id": reward_id}},
            )
            if res.modified_count:
                claimed.append(row["_id"])
        if len(claimed) < needed:
            await db.org_referrals.update_many({"_id": {"$in": claimed}}, {"$set": {"reward_id": None}})
            return

        oid = _oid(referrer_org_id)
        await db.organizations.update_one({"_id": oid}, {"$inc": {"seats_total": seats}})
        schools = ", ".join(r.get("referred_name") or "a school" for r in ready)
        await db.org_referral_rewards.insert_one({
            "org_id": referrer_org_id,
            "reward_id": reward_id,
            "seats": seats,
            "schools": schools,
            "created_at": datetime.utcnow(),
        })
        await _notify_reward(referrer_org_id, seats, schools)


async def _notify_reward(org_id: str, seats: int, schools: str) -> None:
    try:
        from app.core.email import send_org_referral_reward_email

        org = await db.organizations.find_one({"_id": _oid(org_id)})
        if not org or not org.get("contact_email"):
            return
        await asyncio.to_thread(
            send_org_referral_reward_email,
            org["contact_email"],
            org.get("name") or "there",
            seats,
            schools,
            f"{settings.FRONTEND_URL.rstrip('/')}/organization/referrals",
        )
    except Exception:  # noqa: BLE001 - the licences stand even if the email fails
        logger.exception("Could not send organization referral reward email to %s", org_id)
