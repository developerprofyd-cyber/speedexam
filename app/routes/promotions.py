# app/routes/promotions.py
"""
Promotions — coupons, friend referrals and the student wallet.

Customer endpoints
──────────────────
POST /promotions/quote            → live price for the billing page (coupon optional)
GET  /promotions/referral/{code}  → public: is this referral link valid? (sign-up banner)
GET  /promotions/coupon/{code}    → public: is this coupon valid for a new student? (QR sign-up)
GET  /promotions/org-referral/{code} → public: is this school's referral link valid?
GET  /promotions/org-referrals/me → organization: my link, schools referred, licences earned
GET  /promotions/referrals/me     → student: my link, my friends, my refunds

Admin endpoints (/admin/promotions/…)
─────────────────────────────────────
overview · coupons (create / edit / release / pause / delete) · redemptions
(who used which code, when, for how much) · referrals · referrers & wallets ·
referral settings · audit log
"""

from datetime import datetime, timezone
import re

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pymongo.errors import DuplicateKeyError

from app.core.security import get_current_admin, get_current_org, get_current_student
from app.database.mongodb import db
from app.models.promotion import (
    CouponCreate, CouponStatusUpdate, CouponUpdate, OrgReferralSettingsUpdate, QuoteRequest,
    ReferralSettingsUpdate, WalletAdjust,
)
from app.routes.payments import _get_current_payer
from app.services import org_referrals, referrals
from app.services.quiz_schedule import utc_iso
from app.services.promotions import (
    PromoError, audit, build_quote, check_public_coupon, coupon_state, describe_coupon,
    quote_public,
)

router = APIRouter(prefix="/promotions", tags=["Promotions"])
admin_router = APIRouter(
    prefix="/admin/promotions",
    tags=["Admin · Promotions"],
    dependencies=[Depends(get_current_admin)],
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _iso(v):
    """Stored naive-UTC date → '...Z', so browsers read it as UTC."""
    return utc_iso(v) if isinstance(v, datetime) else v


def _oid_or_404(value: str, what: str = "Item") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=404, detail=f"{what} not found")
    return ObjectId(value)


def _short_name(name: str | None) -> str:
    """'Ali Khan' → 'Ali K.' — a student sees which friends joined, not their full names."""
    parts = (name or "").split()
    if not parts:
        return "A friend"
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0]}."


def coupon_public(c: dict) -> dict:
    return {
        "id": str(c["_id"]),
        "code": c.get("code"),
        "name": c.get("name"),
        "description": c.get("description"),
        "discount_type": c.get("discount_type"),
        "value": c.get("value"),
        "summary": describe_coupon(c),
        "applies_to": c.get("applies_to", "both"),
        "max_uses": c.get("max_uses"),
        "max_uses_per_account": c.get("max_uses_per_account", 1),
        "min_seats": c.get("min_seats"),
        "organization_id": c.get("organization_id"),
        "organization_name": c.get("organization_name"),
        "starts_at": _iso(c.get("starts_at")),
        "ends_at": _iso(c.get("ends_at")),
        "status": c.get("status", "draft"),
        "state": coupon_state(c),
        "uses_count": int(c.get("uses_count", 0)),
        "reserved_count": int(c.get("reserved_count", 0)),
        "qr_scans": int(c.get("qr_scans", 0)),
        "pending_count": int(c.get("pending_count", 0)),
        "created_by": c.get("created_by"),
        "created_at": _iso(c.get("created_at")),
        "updated_at": _iso(c.get("updated_at")),
    }


def redemption_public(r: dict) -> dict:
    return {
        "id": str(r["_id"]),
        "coupon_id": str(r.get("coupon_id")),
        "code": r.get("code"),
        "coupon_name": r.get("coupon_name"),
        "payer_type": r.get("payer_type"),
        "payer_name": r.get("payer_name"),
        "payer_email": r.get("payer_email"),
        "quantity": r.get("quantity"),
        "original_amount": r.get("original_amount"),
        "discount_amount": r.get("discount_amount"),
        "bonus_seats": r.get("bonus_seats", 0),
        "final_amount": r.get("final_amount"),
        "currency": r.get("currency", "USD"),
        "status": r.get("status"),
        "source": r.get("source", "checkout"),
        "created_at": _iso(r.get("created_at")),
        "redeemed_at": _iso(r.get("redeemed_at")),
    }


async def _coupon_fields(body: CouponUpdate) -> dict:
    data = body.model_dump()
    data["organization_name"] = None
    if data.get("organization_id"):
        oid = ObjectId(data["organization_id"]) if ObjectId.is_valid(data["organization_id"]) else None
        org = await db.organizations.find_one({"_id": oid}) if oid else None
        if not org:
            raise HTTPException(status_code=400, detail="That organization doesn't exist.")
        data["organization_name"] = org.get("name")
    if data["discount_type"] == "bonus_seats":
        data["value"] = int(data["value"])
    # Stored as naive UTC, like every other date in the database.
    for key in ("starts_at", "ends_at"):
        v = data.get(key)
        if isinstance(v, datetime) and v.tzinfo:
            data[key] = v.astimezone(timezone.utc).replace(tzinfo=None)
    return data


# ═════════════════════════════════════════════════════════════════════════════
# Customer endpoints
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/quote", summary="Price this payer's checkout, with an optional coupon")
async def quote(body: QuoteRequest, payer: dict = Depends(_get_current_payer)):
    if payer["payer_type"] == "organization" and not body.quantity:
        raise HTTPException(status_code=400, detail="Specify how many licences (quantity).")
    try:
        q = await build_quote(payer, body.code, body.quantity)
    except PromoError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return quote_public(q)


@router.get("/referral/{code}", summary="Public: check a referral link")
async def check_referral(code: str):
    program = await referrals.get_settings()
    referrer = await referrals.find_referrer(code) if program["enabled"] else None
    if not referrer:
        return {"valid": False}
    return {
        "valid": True,
        "code": referrer["referral_code"],
        "referrer_first_name": referrer.get("first_name") or _short_name(referrer.get("name")),
        "discount_percent": int(program["discount_percent"]),
    }


@router.get("/coupon/{code}", summary="Public: check a coupon from a QR code or link")
async def check_coupon(code: str, scan: bool = Query(False, description="count a QR scan")):
    return await check_public_coupon(code, count_scan=scan)


@router.get("/org-referral/{code}", summary="Public: check a school's referral link")
async def check_org_referral(code: str):
    program = await org_referrals.get_settings()
    referrer = await org_referrals.find_referrer(code) if program["enabled"] else None
    if not referrer:
        return {"valid": False}
    return {
        "valid": True,
        "code": referrer["org_referral_code"],
        "referrer_name": referrer.get("name"),
        "discount_percent": int(program["discount_percent"]),
        "bonus_seats": int(program["referred_bonus_seats"]),
    }


@router.get("/org-referrals/me", summary="Organization: my referral link, schools and free licences")
async def my_org_referrals(token: dict = Depends(get_current_org)):
    org_id = token.get("organization_id")
    if not org_id or not ObjectId.is_valid(org_id):
        raise HTTPException(status_code=401, detail="Invalid token payload")
    org = await db.organizations.find_one({"_id": ObjectId(org_id)})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    program = await org_referrals.get_settings()
    needed = int(program["referrals_required"])
    out: dict = {
        "enabled": bool(program["enabled"]),
        "eligible": org_referrals.can_refer(org),
        "discount_percent": int(program["discount_percent"]),
        "referred_bonus_seats": int(program["referred_bonus_seats"]),
        "referrals_required": needed,
        "reward_seats": int(program["reward_seats"]),
        "code": None,
        "link": None,
        "schools": [],
        "schools_joined": 0,
        "schools_paid": 0,
        "progress": 0,
        "seats_earned": 0,
        "rewards": [],
    }
    if out["eligible"] and out["enabled"]:
        code = await org_referrals.ensure_code(org)
        out["code"] = code
        out["link"] = org_referrals.referral_link(code)

    rows = await db.org_referrals.find({"referrer_org_id": org_id}).sort("signed_up_at", -1).to_list(length=500)
    out["schools"] = [{
        "name": r.get("referred_name") or "A school",
        "status": "paid" if r.get("status") == "paid" else "joined",
        "joined_at": _iso(r.get("signed_up_at")),
        "paid_at": _iso(r.get("paid_at")),
    } for r in rows]
    out["schools_joined"] = len(rows)
    out["schools_paid"] = sum(1 for r in rows if r.get("status") == "paid")
    out["progress"] = min(needed, sum(1 for r in rows if r.get("status") == "paid" and not r.get("reward_id")))

    rewards = await db.org_referral_rewards.find({"org_id": org_id}).sort("created_at", -1).to_list(length=200)
    out["seats_earned"] = sum(int(r.get("seats") or 0) for r in rewards)
    out["rewards"] = [{
        "seats": int(r.get("seats") or 0),
        "schools": r.get("schools"),
        "created_at": _iso(r.get("created_at")),
    } for r in rewards]
    return out


_TXN_LABELS = {
    "referral_refund": "Fee refunded",
    "payment": "Used toward Quest X access",
    "admin_adjust": "Adjustment",
}


@router.get("/referrals/me", summary="Student: my referral link, friends and refunds")
async def my_referrals(token: dict = Depends(get_current_student)):
    user_id = token.get("user_id")
    if not user_id or not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=401, detail="Invalid token payload")
    user = await db.users.find_one({"_id": ObjectId(user_id), "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    program = await referrals.get_settings()
    needed = int(program["referrals_required"])
    out: dict = {
        "enabled": bool(program["enabled"]),
        "solo": referrals.is_solo(user),
        "eligible": referrals.can_refer(user),
        "discount_percent": int(program["discount_percent"]),
        "referrals_required": needed,
        "max_refunds": int(program["max_refunds_per_student"]),
        "code": None,
        "link": None,
        "friends": [],
        "friends_joined": 0,
        "friends_paid": 0,
        "progress": 0,
        "refunds_given": 0,
        "refunded_total": 0.0,
        "wallet_balance": (int(user.get("wallet_balance_cents") or 0)) / 100,
        "wallet": [],
    }

    if out["eligible"] and out["enabled"]:
        code = await referrals.ensure_referral_code(user)
        out["code"] = code
        out["link"] = referrals.referral_link(code)

    rows = await db.referrals.find({"referrer_id": user_id}).sort("signed_up_at", -1).to_list(length=500)
    out["friends"] = [{
        "name": _short_name(r.get("referred_name")),
        "status": "paid" if r.get("status") == "paid" else "joined",
        "joined_at": _iso(r.get("signed_up_at")),
        "paid_at": _iso(r.get("paid_at")),
    } for r in rows]
    out["friends_joined"] = len(rows)
    out["friends_paid"] = sum(1 for r in rows if r.get("status") == "paid")
    unrefunded = sum(1 for r in rows if r.get("status") == "paid" and not r.get("refund_id"))
    out["progress"] = min(needed, unrefunded)

    txns = await db.wallet_transactions.find({"user_id": user_id}).sort("created_at", -1).to_list(length=200)
    refunds = [t for t in txns if t.get("type") == "referral_refund"]
    out["refunds_given"] = len(refunds)
    out["refunded_total"] = sum(int(t.get("amount_cents") or 0) for t in refunds) / 100
    out["wallet"] = [{
        "label": _TXN_LABELS.get(t.get("type"), "Adjustment"),
        "note": t.get("note"),
        "amount": int(t.get("amount_cents") or 0) / 100,
        "created_at": _iso(t.get("created_at")),
    } for t in txns]
    return out


# ═════════════════════════════════════════════════════════════════════════════
# Admin endpoints
# ═════════════════════════════════════════════════════════════════════════════

@admin_router.get("/overview", summary="Headline numbers for the promotions page")
async def overview():
    now = datetime.utcnow()
    live = await db.coupons.count_documents({
        "status": "active",
        "$and": [
            {"$or": [{"starts_at": None}, {"starts_at": {"$lte": now}}]},
            {"$or": [{"ends_at": None}, {"ends_at": {"$gte": now}}]},
        ],
    })
    agg = await db.coupon_redemptions.aggregate([
        {"$match": {"status": "redeemed"}},
        {"$group": {
            "_id": None,
            "uses": {"$sum": 1},
            "discount": {"$sum": "$discount_amount"},
            "revenue": {"$sum": "$final_amount"},
            "bonus_seats": {"$sum": "$bonus_seats"},
        }},
    ]).to_list(length=1)
    red = agg[0] if agg else {}

    refunds = await db.wallet_transactions.aggregate([
        {"$match": {"type": "referral_refund"}},
        {"$group": {"_id": None, "count": {"$sum": 1}, "cents": {"$sum": "$amount_cents"}}},
    ]).to_list(length=1)
    ref = refunds[0] if refunds else {}

    org_seats = await db.org_referral_rewards.aggregate([
        {"$group": {"_id": None, "seats": {"$sum": "$seats"}}},
    ]).to_list(length=1)

    wallets = await db.users.aggregate([
        {"$match": {"wallet_balance_cents": {"$gt": 0}}},
        {"$group": {"_id": None, "cents": {"$sum": "$wallet_balance_cents"}}},
    ]).to_list(length=1)

    return {
        "coupons_total": await db.coupons.count_documents({"status": {"$ne": "deleted"}}),
        "coupons_live": live,
        "coupon_uses": int(red.get("uses", 0)),
        "coupon_discount_given": round(float(red.get("discount", 0) or 0), 2),
        "coupon_revenue": round(float(red.get("revenue", 0) or 0), 2),
        "coupon_bonus_seats": int(red.get("bonus_seats", 0) or 0),
        "referral_signups": await db.referrals.count_documents({}),
        "referral_paid": await db.referrals.count_documents({"status": "paid"}),
        "referral_refunds": int(ref.get("count", 0)),
        "referral_refunded_total": int(ref.get("cents", 0) or 0) / 100,
        "wallet_outstanding": int((wallets[0] if wallets else {}).get("cents", 0) or 0) / 100,
        "settings": await referrals.get_settings(),
        "org_referral_signups": await db.org_referrals.count_documents({}),
        "org_referral_paid": await db.org_referrals.count_documents({"status": "paid"}),
        "org_seats_awarded": int((org_seats[0] if org_seats else {}).get("seats", 0) or 0),
        "org_settings": await org_referrals.get_settings(),
    }


# ── Coupons ──────────────────────────────────────────────────────────────────

@admin_router.get("/coupons", summary="Every coupon")
async def list_coupons(
    search: str | None = Query(None),
    state: str | None = Query(None, description="draft|active|paused|scheduled|expired|used_up"),
):
    query: dict = {"status": {"$ne": "deleted"}}
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"code": rx}, {"name": rx}]
    rows = await db.coupons.find(query).sort("created_at", -1).to_list(length=1000)
    pending = {r["_id"]: r["n"] for r in await db.coupon_redemptions.aggregate([
        {"$match": {"status": {"$in": ["pending", "reserved"]}, "source": "signup"}},
        {"$group": {"_id": "$coupon_id", "n": {"$sum": 1}}},
    ]).to_list(length=1000)}
    items = [coupon_public({**c, "pending_count": pending.get(c["_id"], 0)}) for c in rows]
    if state:
        items = [c for c in items if c["state"] == state]
    return {"items": items, "total": len(items)}


@admin_router.post("/coupons", summary="Create a coupon")
async def create_coupon(body: CouponCreate, admin: dict = Depends(get_current_admin)):
    existing = await db.coupons.find_one({"code": body.code})
    if existing:
        # A deleted coupon keeps its code so its usage history stays unambiguous.
        detail = (
            f"{body.code} belonged to a deleted coupon. Please choose a different code."
            if existing.get("status") == "deleted"
            else f"A coupon with code {body.code} already exists."
        )
        raise HTTPException(status_code=400, detail=detail)
    data = await _coupon_fields(body)
    now = datetime.utcnow()
    doc = {
        **data,
        "code": body.code,
        "status": body.status,
        "uses_count": 0,
        "reserved_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    try:
        result = await db.coupons.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail=f"A coupon with code {body.code} already exists.")
    doc["_id"] = result.inserted_id
    await audit(admin, "created", coupon=doc, details={"status": body.status, "summary": describe_coupon(doc)})
    return coupon_public(doc)


@admin_router.get("/coupons/{coupon_id}", summary="One coupon with its usage numbers")
async def get_coupon(coupon_id: str):
    coupon = await db.coupons.find_one({"_id": _oid_or_404(coupon_id, "Coupon")})
    if not coupon:
        raise HTTPException(status_code=404, detail="Coupon not found")
    agg = await db.coupon_redemptions.aggregate([
        {"$match": {"coupon_id": coupon["_id"], "status": "redeemed"}},
        {"$group": {
            "_id": "$payer_type",
            "uses": {"$sum": 1},
            "discount": {"$sum": "$discount_amount"},
            "revenue": {"$sum": "$final_amount"},
            "bonus_seats": {"$sum": "$bonus_seats"},
        }},
    ]).to_list(length=5)
    stats = {"uses": 0, "discount": 0.0, "revenue": 0.0, "bonus_seats": 0, "students": 0, "organizations": 0}
    for row in agg:
        stats["uses"] += row["uses"]
        stats["discount"] += float(row["discount"] or 0)
        stats["revenue"] += float(row["revenue"] or 0)
        stats["bonus_seats"] += int(row["bonus_seats"] or 0)
        stats["students" if row["_id"] == "student" else "organizations"] += row["uses"]
    stats["discount"] = round(stats["discount"], 2)
    stats["revenue"] = round(stats["revenue"], 2)
    # QR funnel: scans → signed up with the coupon → paid.
    stats["qr_scans"] = int(coupon.get("qr_scans", 0))
    stats["signups"] = await db.coupon_redemptions.count_documents(
        {"coupon_id": coupon["_id"], "source": "signup"}
    )
    stats["pending"] = await db.coupon_redemptions.count_documents(
        {"coupon_id": coupon["_id"], "source": "signup", "status": {"$in": ["pending", "reserved"]}}
    )

    history = await db.promotion_audit.find({"coupon_id": coupon["_id"]}).sort("created_at", -1).to_list(length=100)
    return {
        **coupon_public(coupon),
        "stats": stats,
        "history": [{
            "action": h.get("action"),
            "admin_name": h.get("admin_name"),
            "details": h.get("details") or {},
            "created_at": _iso(h.get("created_at")),
        } for h in history],
    }


@admin_router.put("/coupons/{coupon_id}", summary="Edit a coupon (the code stays the same)")
async def update_coupon(coupon_id: str, body: CouponUpdate, admin: dict = Depends(get_current_admin)):
    oid = _oid_or_404(coupon_id, "Coupon")
    coupon = await db.coupons.find_one({"_id": oid})
    if not coupon:
        raise HTTPException(status_code=404, detail="Coupon not found")
    if coupon.get("status") == "deleted":
        raise HTTPException(status_code=400, detail="This coupon was deleted.")
    data = await _coupon_fields(body)
    changed = {k: _iso(v) for k, v in data.items() if coupon.get(k) != v}
    await db.coupons.update_one({"_id": oid}, {"$set": {**data, "updated_at": datetime.utcnow()}})
    fresh = await db.coupons.find_one({"_id": oid})
    if changed:
        await audit(admin, "edited", coupon=fresh, details=changed)
    return coupon_public(fresh)


@admin_router.patch("/coupons/{coupon_id}/status", summary="Release, pause or return a coupon to draft")
async def set_coupon_status(coupon_id: str, body: CouponStatusUpdate, admin: dict = Depends(get_current_admin)):
    oid = _oid_or_404(coupon_id, "Coupon")
    coupon = await db.coupons.find_one({"_id": oid})
    if not coupon:
        raise HTTPException(status_code=404, detail="Coupon not found")
    if coupon.get("status") == "deleted":
        raise HTTPException(status_code=400, detail="This coupon was deleted.")
    if coupon.get("status") == body.status:
        return coupon_public(coupon)
    now = datetime.utcnow()
    update = {"status": body.status, "updated_at": now}
    if body.status == "active" and not coupon.get("released_at"):
        update["released_at"] = now
    await db.coupons.update_one({"_id": oid}, {"$set": update})
    fresh = await db.coupons.find_one({"_id": oid})
    action = {"active": "released", "paused": "paused", "draft": "moved to draft"}[body.status]
    await audit(admin, action, coupon=fresh)
    return coupon_public(fresh)


@admin_router.delete("/coupons/{coupon_id}", summary="Delete a coupon")
async def delete_coupon(coupon_id: str, admin: dict = Depends(get_current_admin)):
    """
    A coupon nobody has used is removed completely.

    One that has been used stops working and leaves the coupon list, but its
    record stays, so "Who used them" and the revenue figures keep the history.
    """
    oid = _oid_or_404(coupon_id, "Coupon")
    coupon = await db.coupons.find_one({"_id": oid})
    if not coupon or coupon.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Coupon not found")

    await db.users.update_many({"signup_coupon": coupon["code"]}, {"$unset": {"signup_coupon": ""}})
    used = await db.coupon_redemptions.count_documents(
        {"coupon_id": oid, "status": {"$in": ["redeemed", "reserved"]}}
    )
    if used:
        now = datetime.utcnow()
        await db.coupons.update_one(
            {"_id": oid},
            {"$set": {"status": "deleted", "deleted_at": now, "updated_at": now}},
        )
        await audit(admin, "deleted", coupon=coupon, details={"usage history": "kept"})
        return {"deleted": True, "history_kept": True}

    await db.coupons.delete_one({"_id": oid})
    await db.coupon_redemptions.delete_many({"coupon_id": oid})
    await audit(admin, "deleted", coupon=coupon)
    return {"deleted": True, "history_kept": False}


# ── Usage tracking ───────────────────────────────────────────────────────────

@admin_router.get("/redemptions", summary="Who used which coupon, when and for how much")
async def list_redemptions(
    coupon_id: str | None = Query(None),
    search: str | None = Query(None, description="name, email or code"),
    payer_type: str | None = Query(None),
    status: str | None = Query(
        "redeemed,pending", description="comma list of redeemed|pending|reserved|released, or all"
    ),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=1000),
):
    query: dict = {}
    if coupon_id:
        query["coupon_id"] = _oid_or_404(coupon_id, "Coupon")
    if status and status != "all":
        wanted = [s.strip() for s in status.split(",") if s.strip()]
        query["status"] = wanted[0] if len(wanted) == 1 else {"$in": wanted}
    if payer_type in ("student", "organization"):
        query["payer_type"] = payer_type
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"payer_name": rx}, {"payer_email": rx}, {"code": rx}]
    total = await db.coupon_redemptions.count_documents(query)
    rows = (
        await db.coupon_redemptions.find(query)
        .sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
    )
    return {"items": [redemption_public(r) for r in rows], "total": total}


# ── Referrals ────────────────────────────────────────────────────────────────

@admin_router.get("/referrals", summary="Every friend who joined through a link")
async def list_referrals(
    search: str | None = Query(None),
    status: str | None = Query(None, description="signed_up|paid"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=1000),
):
    query: dict = {}
    if status in ("signed_up", "paid"):
        query["status"] = status
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [
            {"referrer_name": rx}, {"referrer_email": rx},
            {"referred_name": rx}, {"referred_email": rx}, {"code": rx},
        ]
    total = await db.referrals.count_documents(query)
    rows = await db.referrals.find(query).sort("signed_up_at", -1).skip(skip).limit(limit).to_list(length=limit)
    return {
        "items": [{
            "id": str(r["_id"]),
            "code": r.get("code"),
            "referrer_name": r.get("referrer_name"),
            "referrer_email": r.get("referrer_email"),
            "referred_name": r.get("referred_name"),
            "referred_email": r.get("referred_email"),
            "discount_percent": r.get("discount_percent"),
            "status": r.get("status"),
            "amount_paid": r.get("amount_paid"),
            "promotion_used": r.get("promotion_used"),
            "counted_for_refund": bool(r.get("refund_id")),
            "signed_up_at": _iso(r.get("signed_up_at")),
            "paid_at": _iso(r.get("paid_at")),
        } for r in rows],
        "total": total,
    }


@admin_router.get("/referrers", summary="Students who refer friends, with progress and wallet")
async def list_referrers(search: str | None = Query(None)):
    program = await referrals.get_settings()
    needed = int(program["referrals_required"])
    groups = await db.referrals.aggregate([
        {"$group": {
            "_id": "$referrer_id",
            "joined": {"$sum": 1},
            "paid": {"$sum": {"$cond": [{"$eq": ["$status", "paid"]}, 1, 0]}},
            "unrefunded": {"$sum": {"$cond": [
                {"$and": [{"$eq": ["$status", "paid"]}, {"$not": ["$refund_id"]}]}, 1, 0,
            ]}},
            "last": {"$max": "$signed_up_at"},
        }},
        {"$sort": {"last": -1}},
    ]).to_list(length=2000)

    ids = [ObjectId(g["_id"]) for g in groups if ObjectId.is_valid(str(g["_id"]))]
    users = {str(u["_id"]): u for u in await db.users.find(
        {"_id": {"$in": ids}},
        {"name": 1, "email": 1, "referral_code": 1, "wallet_balance_cents": 1},
    ).to_list(length=len(ids) or 1)}
    refunds = {r["_id"]: r for r in await db.wallet_transactions.aggregate([
        {"$match": {"type": "referral_refund"}},
        {"$group": {"_id": "$user_id", "count": {"$sum": 1}, "cents": {"$sum": "$amount_cents"}}},
    ]).to_list(length=5000)}

    items = []
    for g in groups:
        u = users.get(str(g["_id"]), {})
        rf = refunds.get(str(g["_id"]), {})
        items.append({
            "user_id": str(g["_id"]),
            "name": u.get("name"),
            "email": u.get("email"),
            "code": u.get("referral_code"),
            "friends_joined": g["joined"],
            "friends_paid": g["paid"],
            "progress": min(needed, g["unrefunded"]),
            "referrals_required": needed,
            "refunds_given": int(rf.get("count", 0)),
            "refunded_total": int(rf.get("cents", 0) or 0) / 100,
            "wallet_balance": int(u.get("wallet_balance_cents") or 0) / 100,
            "last_signup_at": _iso(g.get("last")),
        })
    if search and search.strip():
        term = search.strip().lower()
        items = [i for i in items if term in f"{i['name']} {i['email']} {i['code']}".lower()]
    return {"items": items, "total": len(items)}


@admin_router.get("/org-referrals", summary="Every school that joined through another school's link")
async def list_org_referrals(
    search: str | None = Query(None),
    status: str | None = Query(None, description="signed_up|paid"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=1000),
):
    query: dict = {}
    if status in ("signed_up", "paid"):
        query["status"] = status
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [
            {"referrer_name": rx}, {"referrer_email": rx},
            {"referred_name": rx}, {"referred_email": rx}, {"code": rx},
        ]
    total = await db.org_referrals.count_documents(query)
    rows = await db.org_referrals.find(query).sort("signed_up_at", -1).skip(skip).limit(limit).to_list(length=limit)
    return {
        "items": [{
            "id": str(r["_id"]),
            "code": r.get("code"),
            "referrer_name": r.get("referrer_name"),
            "referrer_email": r.get("referrer_email"),
            "referred_name": r.get("referred_name"),
            "referred_email": r.get("referred_email"),
            "discount_percent": r.get("discount_percent"),
            "status": r.get("status"),
            "amount_paid": r.get("amount_paid"),
            "seats_bought": r.get("seats_bought"),
            "bonus_seats_received": r.get("bonus_seats_received"),
            "promotion_used": r.get("promotion_used"),
            "rewarded": bool(r.get("reward_id")),
            "signed_up_at": _iso(r.get("signed_up_at")),
            "paid_at": _iso(r.get("paid_at")),
        } for r in rows],
        "total": total,
    }


@admin_router.get("/org-referrers", summary="Organizations that refer other schools")
async def list_org_referrers(search: str | None = Query(None)):
    program = await org_referrals.get_settings()
    needed = int(program["referrals_required"])
    groups = await db.org_referrals.aggregate([
        {"$group": {
            "_id": "$referrer_org_id",
            "joined": {"$sum": 1},
            "paid": {"$sum": {"$cond": [{"$eq": ["$status", "paid"]}, 1, 0]}},
            "unrewarded": {"$sum": {"$cond": [
                {"$and": [{"$eq": ["$status", "paid"]}, {"$not": ["$reward_id"]}]}, 1, 0,
            ]}},
            "last": {"$max": "$signed_up_at"},
        }},
        {"$sort": {"last": -1}},
    ]).to_list(length=2000)

    ids = [ObjectId(g["_id"]) for g in groups if ObjectId.is_valid(str(g["_id"]))]
    orgs = {str(o["_id"]): o for o in await db.organizations.find(
        {"_id": {"$in": ids}}, {"name": 1, "contact_email": 1, "org_referral_code": 1},
    ).to_list(length=len(ids) or 1)}
    rewards = {r["_id"]: r for r in await db.org_referral_rewards.aggregate([
        {"$group": {"_id": "$org_id", "count": {"$sum": 1}, "seats": {"$sum": "$seats"}}},
    ]).to_list(length=5000)}

    items = []
    for g in groups:
        o = orgs.get(str(g["_id"]), {})
        rw = rewards.get(str(g["_id"]), {})
        items.append({
            "org_id": str(g["_id"]),
            "name": o.get("name"),
            "email": o.get("contact_email"),
            "code": o.get("org_referral_code"),
            "schools_joined": g["joined"],
            "schools_paid": g["paid"],
            "progress": min(needed, g["unrewarded"]),
            "referrals_required": needed,
            "rewards_given": int(rw.get("count", 0)),
            "seats_earned": int(rw.get("seats", 0) or 0),
            "last_signup_at": _iso(g.get("last")),
        })
    if search and search.strip():
        term = search.strip().lower()
        items = [i for i in items if term in f"{i['name']} {i['email']} {i['code']}".lower()]
    return {"items": items, "total": len(items)}


@admin_router.get("/org-settings", summary="School referral program settings")
async def get_org_referral_settings():
    return await org_referrals.get_settings()


@admin_router.put("/org-settings", summary="Change the school referral program settings")
async def update_org_referral_settings(body: OrgReferralSettingsUpdate, admin: dict = Depends(get_current_admin)):
    before = await org_referrals.get_settings()
    after = await org_referrals.save_settings(body.model_dump())
    changed = {k: {"from": before[k], "to": after[k]} for k in after if before.get(k) != after[k]}
    if changed:
        await audit(admin, "school referral settings changed", details=changed)
    return after


@admin_router.post("/wallets/{user_id}/adjust", summary="Add to or take from a student's wallet")
async def adjust_wallet(user_id: str, body: WalletAdjust, admin: dict = Depends(get_current_admin)):
    oid = _oid_or_404(user_id, "Student")
    user = await db.users.find_one({"_id": oid, "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")
    cents = round(body.amount * 100)
    balance = int(user.get("wallet_balance_cents") or 0)
    if balance + cents < 0:
        raise HTTPException(status_code=400, detail=f"The wallet only holds ${balance / 100:,.2f}.")
    await referrals.wallet_credit(user_id, cents, type_="admin_adjust", note=body.note)
    await audit(admin, "wallet adjusted", details={
        "student": user.get("name"), "email": user.get("email"), "amount": cents / 100, "note": body.note,
    })
    fresh = await db.users.find_one({"_id": oid}, {"wallet_balance_cents": 1}) or {}
    return {"wallet_balance": int(fresh.get("wallet_balance_cents") or 0) / 100}


# ── Settings & audit ─────────────────────────────────────────────────────────

@admin_router.get("/settings", summary="Referral program settings")
async def get_referral_settings():
    return await referrals.get_settings()


@admin_router.put("/settings", summary="Change the referral program settings")
async def update_referral_settings(body: ReferralSettingsUpdate, admin: dict = Depends(get_current_admin)):
    before = await referrals.get_settings()
    after = await referrals.save_settings(body.model_dump())
    changed = {k: {"from": before[k], "to": after[k]} for k in after if before.get(k) != after[k]}
    if changed:
        await audit(admin, "referral settings changed", details=changed)
    return after


@admin_router.get("/audit", summary="Every admin change to promotions")
async def audit_log(skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    rows = await db.promotion_audit.find().sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
    return {"items": [{
        "action": r.get("action"),
        "code": r.get("code"),
        "admin_name": r.get("admin_name"),
        "details": r.get("details") or {},
        "created_at": _iso(r.get("created_at")),
    } for r in rows]}
