"""
Everything behind the admin Settings tabs, Send Emails, Help & Support and the account pages.

  Settings forms        GET/PUT  /admin/settings/forms/{slug}        saved values (secrets masked)
  Settings lists        CRUD     /admin/settings/lists/{slug}        packages, trusted IPs, watermarks, series, webhooks, certificates
  Feedback              GET      /admin/settings/feedback            ratings + comments candidates send after an exam
  Imports               POST     /admin/import/{candidates|sections|groups}
  Email                 GET      /admin/messages/email/quota
                        POST     /admin/messages/email               send to a group of people (or a test to the admin)
                        POST     /admin/messages/sms                 not available: no SMS provider is wired up
  Admin accounts        CRUD     /admin/instructors                  (admin accounts; access rights are stored, not enforced)
  My account            GET/PUT  /admin/account, POST /admin/account/password, GET /admin/account/usage
  My sales              GET      /admin/sales                        payments recorded on the platform
  Support               GET/POST /admin/support                      requests are stored for the team
  Branding              GET      /public/branding                    name / colours shown on the candidate site (no sign-in)

What a saved setting does: values are stored and shown back. The ones the platform already reads (trusted
IPs excepted) are noted in the response of each list; settings that no code reads yet are stored only.
"""

import asyncio
import csv
import io
import ipaddress
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile
from openpyxl import load_workbook
from pydantic import BaseModel, EmailStr, Field, field_validator

from app.core.config import settings as app_settings
from app.core.email import _shell, send_email
from app.core.html_sanitize import sanitize_html
from app.core.security import get_current_admin, hash_password, verify_password
from app.database.mongodb import db
from app.models.user import validate_new_password, validate_person_name
from app.services.student_accounts import create_pending_student, generate_password
from app.services.student_credentials import remember_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["Admin Settings"], dependencies=[Depends(get_current_admin)])
public_router = APIRouter(prefix="/public", tags=["Branding"])

MASK = "••••••••"
DAILY_EMAIL_QUOTA = 1000
MAX_IMPORT_ROWS = 2000
MAX_IMPORT_BYTES = 5 * 1024 * 1024

FORM_SLUGS = {
    "email-settings", "sms-settings", "preferences", "exam-security",
    "certificate-authentication", "payment-gateway", "registration-link",
}
LIST_SLUGS = {"exam-packages", "trusted-ip", "watermark", "exam-series", "webhook", "certificates"}


def _bad(msg: str, code: int = 400):
    return HTTPException(status_code=code, detail=msg)


def _now() -> datetime:
    return datetime.utcnow()


def _iso(v) -> Optional[str]:
    return v.isoformat() + "Z" if isinstance(v, datetime) else v


def _oid(value: str, what: str = "ID") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise _bad(f"Invalid {what}")
    return ObjectId(value)


# ── Values with secrets ───────────────────────────────────────────────────────

class Values(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)

    @field_validator("values")
    @classmethod
    def _limit(cls, v: dict) -> dict:
        if len(v) > 100:
            raise ValueError("Too many fields")
        clean: dict[str, Any] = {}
        for k, val in v.items():
            if not isinstance(k, str) or len(k) > 120:
                raise ValueError("Bad field name")
            if isinstance(val, (bool, int, float)) or val is None:
                clean[k] = val
            elif isinstance(val, str):
                if len(val) > 10000:
                    raise ValueError(f"“{k}” is too long")
                clean[k] = val
            else:
                raise ValueError(f"“{k}” must be text, a number or on/off")
        return clean


def _is_secret(key: str) -> bool:
    k = key.lower()
    return any(w in k for w in ("secret", "password", "api key", "sid", "token"))


def _mask(values: dict) -> dict:
    return {k: (MASK if _is_secret(k) and v else v) for k, v in values.items()}


def _merge(old: dict, new: dict) -> dict:
    """Secrets left as the mask (or blank) keep their saved value."""
    out = dict(new)
    for k, v in new.items():
        if _is_secret(k) and (v == MASK or v in ("", None)) and old.get(k):
            out[k] = old[k]
    return out


# ── Settings forms ────────────────────────────────────────────────────────────

@router.get("/settings/forms/{slug}")
async def get_form(slug: str):
    if slug not in FORM_SLUGS:
        raise _bad("Unknown settings page", 404)
    doc = await db.admin_settings.find_one({"_id": slug}) or {}
    return {"slug": slug, "values": _mask(doc.get("values") or {}), "updated_at": _iso(doc.get("updated_at"))}


@router.put("/settings/forms/{slug}")
async def save_form(slug: str, payload: Values):
    if slug not in FORM_SLUGS:
        raise _bad("Unknown settings page", 404)
    old = (await db.admin_settings.find_one({"_id": slug}) or {}).get("values") or {}
    merged = _merge(old, payload.values)
    if slug == "exam-security":
        for key, value in merged.items():
            if "tab switches" in key.lower() or "interval" in key.lower():
                try:
                    n = int(float(value))
                except (TypeError, ValueError):
                    raise _bad(f"“{key}” must be a number")
                if not 0 <= n <= 3600:
                    raise _bad(f"“{key}” must be between 0 and 3600")
                merged[key] = n
    if slug == "email-settings":
        reply = str(merged.get("Reply-to email") or "").strip()
        if reply and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", reply):
            raise _bad("Reply-to email is not a valid address")
    await db.admin_settings.update_one({"_id": slug}, {"$set": {"values": merged, "updated_at": _now()}}, upsert=True)
    return {"slug": slug, "values": _mask(merged), "message": "Settings saved"}


@public_router.get("/branding")
async def branding():
    """What the candidate site may show without signing in."""
    prefs = (await db.admin_settings.find_one({"_id": "preferences"}) or {}).get("values") or {}
    return {
        "name": prefs.get("Organization name") or None,
        "logo_url": prefs.get("Logo URL") or None,
        "color": prefs.get("Candidate site primary colour") or None,
    }


# ── Settings lists ────────────────────────────────────────────────────────────

def _validate_item(slug: str, values: dict) -> None:
    if slug == "trusted-ip":
        raw = str(values.get("IP address or CIDR range") or "").strip()
        try:
            ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise _bad(f"“{raw}” is not a valid IP address or range")
    if slug == "webhook":
        url = str(values.get("Endpoint URL") or "").strip()
        if not re.match(r"^https?://[^\s/]+\.[^\s]+$", url):
            raise _bad("Enter a full endpoint URL starting with http:// or https://")
    # Every list needs a first value to be shown in the table.
    if not any(isinstance(v, str) and v.strip() for v in values.values()):
        raise _bad("Fill in at least the first field")


async def _ser_item(slug: str, d: dict) -> dict:
    out = {"id": str(d["_id"]), "values": _mask(d.get("values") or {}), "created_at": _iso(d.get("created_at"))}
    if slug == "exam-series":
        out["exam_count"] = await db.quizzes.count_documents({"series_id": str(d["_id"])})
    return out


@router.get("/settings/lists/{slug}")
async def list_items(slug: str):
    if slug not in LIST_SLUGS:
        raise _bad("Unknown list", 404)
    return [await _ser_item(slug, d) async for d in db.admin_lists.find({"list": slug}).sort("_id", -1).limit(500)]


@router.post("/settings/lists/{slug}", status_code=201)
async def add_item(slug: str, payload: Values):
    if slug not in LIST_SLUGS:
        raise _bad("Unknown list", 404)
    _validate_item(slug, payload.values)
    doc = {"list": slug, "values": payload.values, "created_at": _now(), "updated_at": _now()}
    doc["_id"] = (await db.admin_lists.insert_one(doc)).inserted_id
    return await _ser_item(slug, doc)


@router.put("/settings/lists/{slug}/{item_id}")
async def update_item(slug: str, item_id: str, payload: Values):
    if slug not in LIST_SLUGS:
        raise _bad("Unknown list", 404)
    old = await db.admin_lists.find_one({"_id": _oid(item_id), "list": slug})
    if not old:
        raise _bad("Not found", 404)
    merged = _merge(old.get("values") or {}, payload.values)
    _validate_item(slug, merged)
    await db.admin_lists.update_one({"_id": old["_id"]}, {"$set": {"values": merged, "updated_at": _now()}})
    old.update(values=merged)
    return await _ser_item(slug, old)


@router.delete("/settings/lists/{slug}/{item_id}")
async def delete_item(slug: str, item_id: str):
    if slug not in LIST_SLUGS:
        raise _bad("Unknown list", 404)
    res = await db.admin_lists.delete_one({"_id": _oid(item_id), "list": slug})
    if not res.deleted_count:
        raise _bad("Not found", 404)
    if slug == "exam-series":
        # Exams that pointed at it simply stop belonging to a series.
        await db.quizzes.update_many({"series_id": item_id}, {"$set": {"series_id": None}})
    return {"message": "Deleted"}


# ── Feedback (ratings + comments sent after an exam) ───────────────────────────

@router.get("/settings/feedback")
async def feedback(limit: int = Query(200, ge=1, le=500)):
    titles = {str(q["_id"]): q.get("title") async for q in db.quizzes.find({}, {"title": 1})}
    rows = []
    async for m in db.exam_feedback.find({}).sort("_id", -1).limit(limit):
        rows.append({
            "id": str(m["_id"]), "candidate": m.get("student_name") or "", "exam": titles.get(m.get("quiz_id"), ""),
            "rating": m.get("rating"), "message": m.get("comment") or "", "at": _iso(m.get("at")),
        })
    return rows


# ── Imports ───────────────────────────────────────────────────────────────────

def _norm(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").lower()).strip()


async def _read_rows(file: UploadFile) -> list[dict[str, str]]:
    name = (file.filename or "").lower()
    if not (name.endswith(".csv") or name.endswith(".xlsx")):
        raise _bad("Only .csv or .xlsx files are supported")
    raw = await file.read()
    if len(raw) > MAX_IMPORT_BYTES:
        raise _bad("The file is larger than 5 MB")
    if name.endswith(".xlsx"):
        try:
            ws = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
            matrix = [list(r) for r in ws.iter_rows(values_only=True)]
        except Exception:
            raise _bad("That file could not be read as an Excel workbook")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        matrix = list(csv.reader(io.StringIO(text)))
    matrix = [r for r in matrix if any(str(c).strip() for c in r if c is not None)]
    if len(matrix) < 2:
        raise _bad("The file has no data rows")
    if len(matrix) - 1 > MAX_IMPORT_ROWS:
        raise _bad(f"Import at most {MAX_IMPORT_ROWS} rows at a time")
    headers = [_norm(h) for h in matrix[0]]
    return [
        {headers[i]: ("" if c is None else str(c).strip()) for i, c in enumerate(r) if i < len(headers)}
        for r in matrix[1:]
    ]


def _get(row: dict, *names: str) -> str:
    for n in names:
        if row.get(n):
            return row[n]
    return ""


@router.post("/import/{kind}")
async def import_file(kind: str, file: UploadFile = File(...)):
    if kind not in ("candidates", "sections", "groups"):
        raise _bad("Unknown import", 404)
    rows = await _read_rows(file)
    result = {"imported": 0, "updated": 0, "failed": 0, "errors": []}

    def fail(n: int, msg: str) -> None:
        result["failed"] += 1
        result["errors"].append({"row": n, "error": msg})

    for n, row in enumerate(rows, start=2):
        try:
            if kind == "sections":
                name = _get(row, "section name", "name", "section")
                if not name:
                    fail(n, "Section Name is required")
                    continue
                if await db.bank_sections.find_one({"name_key": name.lower()}, {"_id": 1}):
                    fail(n, f"“{name}” already exists")
                    continue
                await db.bank_sections.insert_one({
                    "name": name, "name_key": name.lower(), "description": _get(row, "description") or None,
                    "timer_minutes": None, "created_at": _now().isoformat(), "updated_at": _now().isoformat(),
                })
                result["imported"] += 1
            elif kind == "groups":
                name = _get(row, "group name", "name", "group")
                if not name:
                    fail(n, "Group Name is required")
                    continue
                if await db.groups.find_one({"name": name}, {"_id": 1}):
                    fail(n, f"“{name}” already exists")
                    continue
                await db.groups.insert_one({
                    "name": name, "student_ids": [], "instructor": _get(row, "instructor") or None,
                    "session": _get(row, "session") or None, "created_at": _now().isoformat(), "updated_at": _now().isoformat(),
                })
                result["imported"] += 1
            else:
                outcome = await _import_candidate(row)
                result[outcome] += 1
        except HTTPException as e:
            fail(n, str(e.detail))
        except ValueError as e:
            fail(n, str(e))
    return result


async def _import_candidate(row: dict) -> str:
    from app.routes.admin_candidates import _schooling   # the same schooling rules as the candidate form

    first, last = _get(row, "first name", "firstname"), _get(row, "last name", "lastname")
    email = _get(row, "email", "email address").lower() or None
    username = _get(row, "username") or None
    password = _get(row, "password") or None
    if not email and not username:
        raise ValueError("Email or Username is required")
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ValueError(f"“{email}” is not a valid email address")
    if password:
        validate_new_password(password)   # raises ValueError with the reason

    groups = [g.strip() for g in re.split(r"[|;,]", _get(row, "group", "groups")) if g.strip()]
    phone = _get(row, "mobile", "phone") or None
    existing = None
    if email:
        existing = await db.users.find_one({"email": email, "role": "student"})
    if not existing and username:
        existing = await db.users.find_one({"username": username, "role": "student"})

    if existing:
        updates: dict = {}
        if phone:
            updates["phone"] = phone
        if password:
            updates["password"] = await asyncio.to_thread(hash_password, password)
            await remember_password(existing["student_id"], existing.get("username"), password)
        yg, country = _get(row, "year group"), _get(row, "country")
        if yg or country:
            updates.update(_schooling(country or existing.get("country"), yg or None))
        if updates:
            await db.users.update_one({"_id": existing["_id"]}, {"$set": {**updates, "updated_at": _now()}})
        await _add_to_groups(existing["student_id"], groups)
        return "updated"

    if not first:
        raise ValueError("First Name is required for a new candidate")
    schooling = _schooling(_get(row, "country") or None, _get(row, "year group") or None)
    pw = password or generate_password()
    doc = await create_pending_student(
        first_name=validate_person_name(first, "First name"), last_name=validate_person_name(last, "Last name") if last else "",
        email=email, password=pw, username=username, year_group=schooling.get("year_group"), country=schooling.get("country"),
        phone=phone, send_email=False, require_verification=False, licensed=True,
    )
    extras: dict = {"admin_managed": True}
    if schooling.get("level") and not doc.get("level"):
        extras["level"] = schooling["level"]
    await db.users.update_one({"_id": doc["_id"]}, {"$set": extras})
    await remember_password(doc["student_id"], username, pw)
    await _add_to_groups(doc["student_id"], groups)
    return "imported"


async def _add_to_groups(student_id: str, names: list[str]) -> None:
    for name in names:
        await db.groups.update_one(
            {"name": name},
            {"$addToSet": {"student_ids": student_id},
             "$setOnInsert": {"created_at": _now().isoformat(), "updated_at": _now().isoformat()}},
            upsert=True,
        )


# ── Email ─────────────────────────────────────────────────────────────────────

class EmailIn(BaseModel):
    audience: str = Field(pattern="^(all|groups|candidates|unpaid|schools)$")
    group_ids: list[str] = Field(default_factory=list, max_length=100)
    candidates: list[str] = Field(default_factory=list, max_length=2000)   # emails, usernames or student ids
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=50000)
    test: bool = False


async def _sent_today() -> int:
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    agg = await db.sent_messages.aggregate([
        {"$match": {"channel": "email", "at": {"$gte": start}}}, {"$group": {"_id": None, "n": {"$sum": "$sent"}}},
    ]).to_list(1)
    return agg[0]["n"] if agg else 0


@router.get("/messages/email/quota")
async def email_quota():
    used = await _sent_today()
    return {"used": used, "limit": DAILY_EMAIL_QUOTA}


async def _recipients(p: EmailIn) -> list[dict]:
    """[{email, name, first_name, username}] with duplicates removed."""
    people: list[dict] = []
    if p.audience == "schools":
        async for o in db.organizations.find({}, {"email": 1, "name": 1, "organization_name": 1}):
            if o.get("email"):
                nm = o.get("name") or o.get("organization_name") or "there"
                people.append({"email": o["email"], "name": nm, "first_name": nm, "username": ""})
    else:
        q: dict = {"role": "student", "status": {"$nin": ["suspended", "deleted"]}, "email": {"$nin": [None, ""]}}
        if p.audience == "unpaid":
            q.update(student_type="solo", subscription_status={"$ne": "active"}, admin_managed={"$ne": True})
        elif p.audience == "groups":
            ids: list[str] = []
            for gid in p.group_ids:
                g = await db.groups.find_one({"_id": _oid(gid, "group")}, {"student_ids": 1})
                ids.extend((g or {}).get("student_ids", []))
            q["student_id"] = {"$in": ids}
        elif p.audience == "candidates":
            wanted = [c.strip() for c in p.candidates if c.strip()]
            q["$or"] = [{"email": {"$in": [w.lower() for w in wanted]}}, {"username": {"$in": wanted}}, {"student_id": {"$in": wanted}}]
        async for u in db.users.find(q, {"email": 1, "name": 1, "first_name": 1, "username": 1}).limit(5000):
            people.append({"email": u["email"], "name": u.get("name") or "", "first_name": u.get("first_name") or u.get("name") or "", "username": u.get("username") or ""})
    seen, out = set(), []
    for x in people:
        if x["email"].lower() not in seen:
            seen.add(x["email"].lower())
            out.append(x)
    return out


def _personalise(text: str, person: dict) -> str:
    from html import escape

    for k in ("first_name", "name", "username", "email"):
        text = text.replace("{" + k + "}", escape(person.get(k) or ""))
    return text


async def _deliver(log_id: ObjectId, people: list[dict], subject: str, body_html: str) -> None:
    sent = failed = 0
    for person in people:
        try:
            html = _shell(subject, _personalise(body_html, person), why="You are receiving this message from your exam administrator.")
            await asyncio.to_thread(send_email, person["email"], _personalise(subject, {k: v for k, v in person.items()}), html)
            sent += 1
        except Exception:  # noqa: BLE001 - one bad address must not stop the rest
            failed += 1
            logger.exception("Could not email %s", person.get("email"))
        if (sent + failed) % 10 == 0:
            await db.sent_messages.update_one({"_id": log_id}, {"$set": {"sent": sent, "failed": failed}})
    await db.sent_messages.update_one({"_id": log_id}, {"$set": {"sent": sent, "failed": failed, "done": True}})


@router.post("/messages/email")
async def send_bulk_email(payload: EmailIn, background: BackgroundTasks, admin: dict = Depends(get_current_admin)):
    body = sanitize_html(payload.body)
    if not re.sub(r"<[^>]*>|&nbsp;|\s", "", body):
        raise _bad("Write a message first")
    if payload.test:
        me = await db.users.find_one({"_id": _oid(admin.get("user_id", ""))}, {"email": 1, "name": 1, "first_name": 1})
        if not me or not me.get("email"):
            raise _bad("Your admin account has no email address")
        people = [{"email": me["email"], "name": me.get("name") or "", "first_name": me.get("first_name") or me.get("name") or "", "username": ""}]
    else:
        people = await _recipients(payload)
    if not people:
        raise _bad("No recipients with an email address match this selection")
    remaining = DAILY_EMAIL_QUOTA - await _sent_today()
    if len(people) > remaining:
        raise _bad(f"This would send {len(people)} emails but only {max(remaining, 0)} are left in today's quota of {DAILY_EMAIL_QUOTA}.")
    log = await db.sent_messages.insert_one({
        "channel": "email", "subject": payload.subject, "audience": "test" if payload.test else payload.audience, "recipients": len(people),
        "sent": 0, "failed": 0, "done": False, "at": _now(), "by": admin.get("user_id"),
    })
    background.add_task(_deliver, log.inserted_id, people, payload.subject, body)
    return {"message": f"Sending {len(people)} email{'s' if len(people) != 1 else ''} now.", "recipients": len(people)}


@router.post("/messages/sms")
async def send_sms():
    raise HTTPException(status_code=501, detail="SMS is not available yet: no SMS provider is connected to the platform.")


# ── Admin accounts (Instructors) ──────────────────────────────────────────────

class InstructorIn(BaseModel):
    first_name: str
    last_name: str = ""
    email: EmailStr
    password: Optional[str] = None
    staff_role: str = Field(default="instructor", pattern="^(admin|instructor)$")
    send_details: bool = True

    @field_validator("password")
    @classmethod
    def _pw(cls, v: Optional[str]) -> Optional[str]:
        return validate_new_password(v) if v else None


class InstructorUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    staff_role: Optional[str] = Field(default=None, pattern="^(admin|instructor)$")
    rights: Optional[dict[str, str]] = None


def _ser_admin(u: dict) -> dict:
    return {
        "id": str(u["_id"]), "name": u.get("name") or "", "email": u.get("email") or "",
        "role": "Admin" if u.get("staff_role", "admin") == "admin" else "Instructor",
        "blocked": u.get("status") == "suspended", "last_login": _iso(u.get("last_login_at")),
        "rights": u.get("rights") or {}, "created_at": _iso(u.get("created_at")),
    }


@router.get("/instructors")
async def list_instructors():
    return [_ser_admin(u) async for u in db.users.find({"role": "admin"}).sort("_id", -1).limit(500)]


@router.post("/instructors", status_code=201)
async def add_instructor(payload: InstructorIn, admin: dict = Depends(get_current_admin)):
    email = str(payload.email).lower()
    if await db.users.find_one({"email": email}, {"_id": 1}):
        raise _bad("A user with this email already exists")
    password = payload.password or generate_password()
    first = validate_person_name(payload.first_name, "First name")
    last = validate_person_name(payload.last_name, "Last name") if payload.last_name else ""
    doc = {
        "role": "admin", "name": f"{first} {last}".strip(), "first_name": first, "last_name": last, "email": email,
        "password": await asyncio.to_thread(hash_password, password), "staff_role": payload.staff_role,
        "status": "active", "created_at": _now(), "created_by": admin.get("user_id"),
    }
    doc["_id"] = (await db.users.insert_one(doc)).inserted_id
    if payload.send_details:
        await _mail_admin_login(doc, password)
    return _ser_admin(doc)


async def _mail_admin_login(u: dict, password: str) -> None:
    from html import escape

    inner = (
        f"<p>Hi <strong>{escape(u.get('name') or 'there')}</strong>,</p><p>An administrator account was created for you. Sign in with:</p>"
        f"<p style=\"background:#fff; border:1px solid #e2e2ea; border-radius:8px; padding:12px 16px;\">"
        f"<strong>Login:</strong> {escape(u['email'])}<br><strong>Password:</strong> {escape(password)}</p>"
        f"<p><a href=\"{app_settings.CANDIDATE_URL.rstrip('/')}/admin/login\">Sign in</a> and change your password from My Profile.</p>"
    )
    try:
        await asyncio.to_thread(send_email, u["email"], "Your administrator sign-in details", _shell("Your sign-in details", inner))
    except Exception:  # noqa: BLE001 - the account exists either way
        logger.exception("Could not email admin sign-in details to %s", u["email"])


async def _admin_or_404(admin_id: str) -> dict:
    u = await db.users.find_one({"_id": _oid(admin_id, "account ID"), "role": "admin"})
    if not u:
        raise _bad("Account not found", 404)
    return u


async def _guard_last_admin(u: dict, me: dict) -> None:
    if str(u["_id"]) == me.get("user_id"):
        raise _bad("You can't do this to your own account")
    others = await db.users.count_documents({"role": "admin", "_id": {"$ne": u["_id"]}, "status": {"$ne": "suspended"}, "staff_role": {"$ne": "instructor"}})
    if others == 0:
        raise _bad("There must be at least one active administrator")


@router.put("/instructors/{admin_id}")
async def update_instructor(admin_id: str, payload: InstructorUpdate, me: dict = Depends(get_current_admin)):
    u = await _admin_or_404(admin_id)
    sent = payload.model_dump(exclude_unset=True)
    updates: dict = {}
    if "first_name" in sent or "last_name" in sent:
        first = validate_person_name(sent.get("first_name") or u.get("first_name") or "", "First name")
        last = sent.get("last_name") if "last_name" in sent else u.get("last_name") or ""
        updates.update(first_name=first, last_name=last, name=f"{first} {last}".strip())
    if sent.get("email"):
        email = str(sent["email"]).lower()
        if email != u.get("email") and await db.users.find_one({"email": email}, {"_id": 1}):
            raise _bad("Another user already has this email")
        updates["email"] = email
    if "staff_role" in sent and sent["staff_role"] != u.get("staff_role", "admin"):
        if sent["staff_role"] == "instructor":
            await _guard_last_admin(u, me)
        updates["staff_role"] = sent["staff_role"]
    if "rights" in sent:
        updates["rights"] = {str(k)[:80]: str(v)[:10] for k, v in (sent["rights"] or {}).items()}
    if updates:
        await db.users.update_one({"_id": u["_id"]}, {"$set": {**updates, "updated_at": _now()}})
        u.update(updates)
    return _ser_admin(u)


@router.post("/instructors/{admin_id}/block")
async def block_instructor(admin_id: str, me: dict = Depends(get_current_admin)):
    u = await _admin_or_404(admin_id)
    await _guard_last_admin(u, me)
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"status": "suspended"}})
    return {"message": f"{u.get('name')} is blocked and can no longer sign in."}


@router.post("/instructors/{admin_id}/unblock")
async def unblock_instructor(admin_id: str):
    u = await _admin_or_404(admin_id)
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"status": "active"}})
    return {"message": f"{u.get('name')} can sign in again."}


@router.post("/instructors/{admin_id}/reset-password")
async def reset_instructor_password(admin_id: str):
    u = await _admin_or_404(admin_id)
    password = generate_password()
    new_hash = await asyncio.to_thread(hash_password, password)
    old = u.get("password")
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"password": new_hash}})
    try:
        await asyncio.to_thread(
            send_email, u["email"], "Your new administrator password",
            _shell("New password", f"<p>Your new password is <strong>{password}</strong>. Please change it after signing in.</p>"),
        )
    except Exception:
        await db.users.update_one({"_id": u["_id"]}, {"$set": {"password": old}})
        raise HTTPException(status_code=502, detail="The email could not be sent, so the password was NOT changed.")
    return {"message": f"A new password was emailed to {u['email']}."}


@router.delete("/instructors/{admin_id}")
async def delete_instructor(admin_id: str, me: dict = Depends(get_current_admin)):
    u = await _admin_or_404(admin_id)
    await _guard_last_admin(u, me)
    await db.users.delete_one({"_id": u["_id"]})
    return {"message": "Account deleted"}


# ── My account ────────────────────────────────────────────────────────────────

class AccountIn(BaseModel):
    first_name: str
    last_name: str = ""
    email: EmailStr
    phone: Optional[str] = Field(default=None, max_length=40)


class PasswordIn(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _pw(cls, v: str) -> str:
        return validate_new_password(v)


async def _me(token: dict) -> dict:
    u = await db.users.find_one({"_id": _oid(token.get("user_id", ""), "account")})
    if not u:
        raise _bad("Account not found", 404)
    return u


@router.get("/account")
async def get_account(token: dict = Depends(get_current_admin)):
    u = await _me(token)
    first = u.get("first_name") or (u.get("name") or "").split(" ")[0]
    last = u.get("last_name") if u.get("last_name") is not None else " ".join((u.get("name") or "").split(" ")[1:])
    return {"first_name": first, "last_name": last, "email": u.get("email"), "phone": u.get("phone"), "created_at": _iso(u.get("created_at"))}


@router.put("/account")
async def update_account(payload: AccountIn, token: dict = Depends(get_current_admin)):
    u = await _me(token)
    email = str(payload.email).lower()
    if email != u.get("email") and await db.users.find_one({"email": email}, {"_id": 1}):
        raise _bad("Another user already has this email")
    first = validate_person_name(payload.first_name, "First name")
    last = validate_person_name(payload.last_name, "Last name") if payload.last_name else ""
    await db.users.update_one({"_id": u["_id"]}, {"$set": {
        "first_name": first, "last_name": last, "name": f"{first} {last}".strip(), "email": email, "phone": (payload.phone or "").strip() or None,
        "updated_at": _now(),
    }})
    return {"message": "Profile saved"}


@router.post("/account/password")
async def change_password(payload: PasswordIn, token: dict = Depends(get_current_admin)):
    u = await _me(token)
    if not await asyncio.to_thread(verify_password, payload.current_password, u["password"]):
        raise _bad("Your current password is not correct")
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"password": await asyncio.to_thread(hash_password, payload.new_password), "updated_at": _now()}})
    return {"message": "Password changed"}


@router.get("/account/usage")
async def usage():
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "exams": await db.quizzes.count_documents({}),
        "candidates": await db.users.count_documents({"role": "student"}),
        "questions": await db.bank_questions.count_documents({}),
        "attempts": await db.submissions.count_documents({}),
        "attempts_today": await db.submissions.count_documents({"submitted_at": {"$gte": start}}),
        "emails_today": await _sent_today(),
        "email_limit": DAILY_EMAIL_QUOTA,
    }


# ── My sales ──────────────────────────────────────────────────────────────────

@router.get("/sales")
async def sales(limit: int = Query(100, ge=1, le=500)):
    rows, revenue, paid = [], 0.0, 0
    async for p in db.payments.find({}).sort("_id", -1).limit(limit):
        amount = float(p.get("amount") or p.get("amount_total") or 0)
        status = p.get("status") or ""
        if status == "paid":
            revenue += amount
            paid += 1
        rows.append({
            "id": str(p["_id"])[-8:].upper(), "customer": p.get("student_name") or p.get("organization_name") or p.get("email") or "",
            "item": p.get("description") or p.get("plan") or "Quest X access", "amount": amount, "currency": (p.get("currency") or "USD").upper(),
            "date": _iso(p.get("created_at") or p.get("paid_at")), "status": status,
        })
    return {"paid_count": paid, "revenue": round(revenue, 2), "items": rows}


# ── Support ───────────────────────────────────────────────────────────────────

class SupportIn(BaseModel):
    category: str = Field(max_length=60)
    priority: str = Field(max_length=60)
    subject: str = Field(min_length=3, max_length=150)
    message: str = Field(min_length=10, max_length=5000)


@router.get("/support")
async def list_support(token: dict = Depends(get_current_admin)):
    return [
        {"id": str(r["_id"]), "number": r.get("number"), "subject": r.get("subject"), "category": r.get("category"), "status": r.get("status", "open"), "created_at": _iso(r.get("created_at"))}
        async for r in db.support_requests.find({"by": token.get("user_id")}).sort("_id", -1).limit(100)
    ]


@router.post("/support", status_code=201)
async def create_support(payload: SupportIn, background: BackgroundTasks, token: dict = Depends(get_current_admin)):
    number = 1000 + await db.support_requests.count_documents({}) + 1
    me = await db.users.find_one({"_id": _oid(token.get("user_id", ""))}, {"email": 1, "name": 1}) or {}
    doc = {**payload.model_dump(), "number": number, "status": "open", "by": token.get("user_id"), "by_email": me.get("email"), "by_name": me.get("name"), "created_at": _now()}
    await db.support_requests.insert_one(doc)
    if app_settings.SUPPORT_REPLY_TO:
        from html import escape

        inner = (
            f"<p><b>#{number}</b> · {escape(payload.category)} · {escape(payload.priority)}</p><p><b>{escape(payload.subject)}</b></p>"
            f"<p>{escape(payload.message).replace(chr(10), '<br>')}</p><p>From {escape(me.get('name') or '')} &lt;{escape(me.get('email') or '')}&gt;</p>"
        )
        background.add_task(lambda: send_email(app_settings.SUPPORT_REPLY_TO, f"[Support #{number}] {payload.subject}", _shell("Support request", inner)))
    return {"number": number, "message": f"Request #{number} was sent."}
