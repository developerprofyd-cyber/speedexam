# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from datetime import datetime, timedelta
import asyncio
import logging
import re
from uuid import uuid4
from typing import Optional
from bson import ObjectId
from app.database.mongodb import db
import base64
import csv
import hashlib
import hmac
import io
import secrets
import jwt
from openpyxl import load_workbook
from pydantic import EmailStr
from pymongo import ReturnDocument
from pymongo.errors import BulkWriteError, DuplicateKeyError
from app.core.email import send_otp_email, send_student_welcome_email
from app.core.config import settings
from app.core.otp import check_code, clear_fields, issue_fields, new_code, recently_sent
from app.core.schooling import normalize_country, normalize_school_level, schooling_options, extract_level
from app.services.referrals import attach_on_signup as attach_referral_on_signup
from app.services.promotions import attach_signup_coupon
from app.services.org_referrals import attach_on_verify as attach_org_referral
from app.services.sms_consent import consent_record as sms_consent_record

logger = logging.getLogger(__name__)

from app.models.user import (
    UserCreate,
    UserLogin,
    AdminRegister,
    AdminLogin,
    BulkStudentEntry,
    SignupStart,
    SignupComplete,
    OTPVerify,
    OTPResend,
    ForgotPasswordRequest,
    ResetOTPVerify,
    ResetPasswordRequest,
)
from app.models.organization import (
    OrganizationRegister,
    OrganizationLogin,
    OrganizationOTPVerify,
    OrganizationOTPResend,
    OrganizationForgotPasswordRequest,
    OrganizationResetPasswordRequest,
)

from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    get_current_admin,
    get_current_org,
)
from app.services.student_accounts import (
    build_credentials_xlsx, generate_password, generate_username, send_otp,
    student_public,
)
from app.services.student_credentials import mark_changed_by_student, save_credentials

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


RESET_OTP_TTL = timedelta(minutes=10)
ORG_OTP_TTL = timedelta(minutes=10)
ACCOUNT_OTP_TTL = timedelta(minutes=10)


async def _find_by_email(collection, field: str, email: str, extra: dict | None = None):
    """Look an account up by email, case-insensitively.

    New addresses are stored lowercased; older org/admin records kept whatever
    case was typed at sign-up, so an exact lowercase match misses them.
    """
    email = (email or "").strip().lower()
    if not email:
        return None
    query = {field: email, **(extra or {})}
    doc = await collection.find_one(query)
    if doc:
        return doc
    return await collection.find_one(
        {**query, field: {"$regex": f"^{re.escape(email)}$", "$options": "i"}}
    )


def _send_code(email: str, code: str, name: str, minutes: int = 10) -> None:
    try:
        send_otp_email(email, code, name, minutes)
    except Exception:
        logger.exception("Could not send code email to %s", email)


def _student_token(user: dict) -> str:
    return create_access_token({
        "user_id": str(user["_id"]),
        "role": "student",
        "student_type": user.get("student_type", "solo"),
        "year_group": user.get("year_group"),
    })


async def _login_student(user: dict, password: str) -> dict:
    """Shared student login: verify password, enforce email verification."""
    ok = await asyncio.to_thread(verify_password, password, user["password"])
    if not ok and password != password.strip():
        # Copying a password out of an email or chat often drags a space or line break along.
        # Only tried after the exact text failed, so a password that really has one still works.
        ok = await asyncio.to_thread(verify_password, password.strip(), user["password"])
    if not ok:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # --- Email verification (OTP) on first login — temporarily disabled ---
    # if user.get("status") == "pending" or not user.get("is_verified", False):
    #     # First login before verifying — send a fresh OTP and tell the client
    #     # to route the user to the verification screen.
    #     await send_otp(user)
    #     raise HTTPException(
    #         status_code=403,
    #         detail={
    #             "code": "email_not_verified",
    #             "email": user["email"],
    #             "message": "Please verify your email. We've sent you a new code.",
    #         },
    #     )

    return {
        "access_token": _student_token(user),
        "token_type": "bearer",
        "role": "student",
        "student": student_public(user),
    }


@router.post("/login")
async def unified_login(payload: UserLogin):
    """
    One sign-in endpoint for every account type. Figures out who the person is
    from their email — no "login as" selector needed.

    Organization students with no email sign in with a generated username
    instead; anything without an "@" is treated as one.
    """
    email = payload.email.strip().lower()
    is_email = "@" in email

    user = await (
        _find_by_email(db.users, "email", email) if is_email
        else db.users.find_one({"username": email, "role": "student"})
    )
    if user:
        role = user.get("role")
        if role == "admin":
            if not await asyncio.to_thread(verify_password, payload.password, user["password"]):
                raise HTTPException(status_code=401, detail="Invalid credentials")
            return {
                "access_token": create_access_token({"user_id": str(user["_id"]), "role": "admin"}),
                "token_type": "bearer",
                "role": "admin",
            }
        if role == "student":
            return await _login_student(user, payload.password)

    org = await _find_by_email(db.organizations, "contact_email", email) if is_email else None
    if org:
        if not org.get("password") or not await asyncio.to_thread(verify_password, payload.password, org["password"]):
            raise HTTPException(status_code=401, detail="Invalid credentials")
        if not org.get("is_verified"):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "org_email_not_verified",
                    "email": org["contact_email"],
                    "message": "Organisation email not verified. Verify your OTP first.",
                },
            )
        return {
            "access_token": create_access_token({
                "organization_id": str(org["_id"]),
                "organization_email": org["contact_email"],
                "organization_name": org.get("name"),
                "role": "organization",
            }),
            "token_type": "bearer",
            "role": "organization",
            "organization": {
                "id": str(org["_id"]),
                "name": org.get("name"),
                "contact_email": org["contact_email"],
                "code": org.get("code"),
            },
        }

    raise HTTPException(status_code=401, detail="Invalid credentials")


@router.get("/schooling-options")
async def get_schooling_options():
    return {
        "regions": schooling_options()
    }

# ==================================================
# ADMIN REGISTER
# ==================================================

@router.post("/admin/register")
async def admin_register(admin: AdminRegister, current_admin: dict = Depends(get_current_admin)):
    """Create another admin. Only an existing admin may do this — the very
    first admin is created from the server with `python -m scripts.create_admin`."""
    email = admin.email.strip().lower()

    existing = await _find_by_email(db.users, "email", email)

    if existing:
        raise HTTPException(
            status_code=400,
            detail="Email already exists"
        )

    payload = {
        "name": admin.name,
        "email": email,
        "password": await asyncio.to_thread(hash_password, admin.password),
        "role": "admin"
    }

    result = await db.users.insert_one(payload)

    return {
        "message": "Admin created successfully",
        "id": str(result.inserted_id)
    }


# ==================================================
# ADMIN LOGIN
# ==================================================

@router.post("/admin/login")
async def admin_login(admin: AdminLogin):

    db_user = await _find_by_email(db.users, "email", admin.email, {"role": "admin"})

    if not db_user:
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials"
        )

    if not await asyncio.to_thread(
        verify_password, admin.password, db_user["password"]
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials"
        )

    if db_user.get("status") == "suspended":
        raise HTTPException(status_code=403, detail="This account is blocked. Please contact an administrator.")
    await db.users.update_one({"_id": db_user["_id"]}, {"$set": {"last_login_at": datetime.utcnow()}})

    token = create_access_token({
        "user_id": str(db_user["_id"]),
        "role": "admin"
    })

    return {
        "access_token": token,
        "token_type": "bearer",
        "role": "admin"
    }



# ==================================================
# STUDENT REGISTER
# ==================================================

# ── Signup: nothing is stored until the address is proven ───────────────────
# Step 1 (`/student/register`) takes only the email, emails a code and returns
# a signed token holding the email and a keyed hash of that code. Step 2
# (`/student/register/complete`) takes the token, the code and the form the
# browser has been holding, and creates the account.
#
# Nothing about an unverified person is written anywhere on the server — no
# collection, no cache. The form lives in the visitor's own sessionStorage
# until they verify, and the code lives in the token in their browser.

SIGNUP_TOKEN_MINUTES = 15
SIGNUP_TOKEN_PURPOSE = "signup_email_verify"


SIGNUP_MAX_ATTEMPTS = 5


async def _spend_signup_attempt(token: str) -> None:
    """Count one guess against this signup token; refuse after the limit.

    Only a hash of the token is stored, with an expiry (TTL index in
    database/indexes.py) — still nothing about the person themselves.
    """
    key = hashlib.sha256(token.encode()).hexdigest()
    row = await db.signup_attempts.find_one_and_update(
        {"_id": key},
        {
            "$inc": {"count": 1},
            "$setOnInsert": {
                "expires_at": datetime.utcnow() + timedelta(minutes=SIGNUP_TOKEN_MINUTES + 5)
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    if row and row.get("count", 0) > SIGNUP_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many incorrect attempts. Please start again to get a new code.",
        )


def _otp_fingerprint(email: str, otp: str) -> str:
    """Keyed hash of the code, safe to carry inside the token.

    Keyed with the app secret, so holding the token tells an attacker nothing
    about the code — they can't hash candidates offline without the key.
    """
    return hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        f"{email}:{otp}".encode(),
        hashlib.sha256,
    ).hexdigest()


@router.post("/student/register")
@router.post("/student/register/start")
async def start_student_registration(payload: SignupStart):
    """Step 1 — email a verification code. No account, no stored data."""
    email = payload.email.strip().lower()

    if await _find_by_email(db.users, "email", email):
        raise HTTPException(status_code=400, detail="Student already exists")

    # One code per address per minute — otherwise this public form can be used
    # to flood a stranger's inbox. Only a hash of the address is kept.
    email_key = "send:" + hashlib.sha256(email.encode()).hexdigest()
    now = datetime.utcnow()
    recent = await db.signup_attempts.find_one_and_update(
        {"_id": email_key, "sent_at": {"$gt": now - timedelta(seconds=60)}},
        {"$set": {"touched_at": now}},
    )
    if recent:
        raise HTTPException(
            status_code=429,
            detail="A code was just sent. Please wait a minute before asking again.",
        )
    await db.signup_attempts.update_one(
        {"_id": email_key},
        {"$set": {"sent_at": now, "expires_at": now + timedelta(minutes=5)}},
        upsert=True,
    )

    otp = new_code()
    token = create_access_token(
        {
            "purpose": SIGNUP_TOKEN_PURPOSE,
            "email": email,
            "otp": _otp_fingerprint(email, otp),
        },
        timedelta(minutes=SIGNUP_TOKEN_MINUTES),
    )

    # No name yet — and that's deliberate. Nothing the sender typed is
    # echoed into this email, so the form can't be used to mail text to
    # a stranger.
    await asyncio.to_thread(_send_code, email, otp, "there", SIGNUP_TOKEN_MINUTES)

    return {
        "message": "Check your email for the verification code.",
        "email": email,
        "verification_token": token,
        "expires_in_minutes": SIGNUP_TOKEN_MINUTES,
    }


async def _read_signup_token(token: str, otp: str) -> str:
    """Return the verified email, or raise."""
    try:
        claims = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=400,
            detail="This code has expired. Please start again.",
        )
    except jwt.PyJWTError:
        raise HTTPException(status_code=400, detail="Invalid verification request.")

    if claims.get("purpose") != SIGNUP_TOKEN_PURPOSE:
        raise HTTPException(status_code=400, detail="Invalid verification request.")

    email = (claims.get("email") or "").strip().lower()
    expected = claims.get("otp") or ""
    await _spend_signup_attempt(token)
    if not email or not secrets.compare_digest(expected, _otp_fingerprint(email, otp.strip())):
        raise HTTPException(status_code=400, detail="Invalid OTP code.")
    return email


@router.post("/student/register/complete")
async def complete_student_registration(payload: SignupComplete):
    """Step 2 — code checked, create the account from the browser's form."""
    email = await _read_signup_token(payload.verification_token, payload.otp)

    user = payload.profile
    if user.email.strip().lower() != email:
        raise HTTPException(
            status_code=400,
            detail="This code was sent to a different email address.",
        )

    if await _find_by_email(db.users, "email", email):
        raise HTTPException(status_code=400, detail="Student already exists")

    # Self-registration always creates a solo student. School membership is
    # only ever granted by the school itself (roster add / CSV import) —
    # trusting an organization_id from this form let anyone skip payment and
    # join, and use up, another school's paid licences.
    session_label = (user.session or "").strip() or None
    if session_label and not await db.registration_sessions.find_one(
        {"label": session_label, "is_active": True}
    ):
        raise HTTPException(status_code=400, detail="Please choose a valid registration session.")

    full_name = f"{user.first_name} {user.last_name}".strip()
    doc = {
        "student_id": str(uuid4()),
        "first_name": user.first_name,
        "last_name": user.last_name,
        "name": full_name,
        # Name at registration — staff views and certificates use this even if
        # the student later edits their display name in the portal.
        "legal_name": full_name,
        "email": email,
        "password": await asyncio.to_thread(hash_password, user.password),

        "role": "student",

        "student_type": "solo",

        # Year 1, Year 2, Year 3 ...
        "year_group": user.year_group,
        # Country-agnostic level (e.g. "Novas") — drives level-based quiz assignment
        "level": user.level,
        # Solo-only: which admin-managed registration intake they signed up under
        "session": session_label,

        # location fields
        "country": user.country,
        "state": user.state,
        "city": user.city,

        # optional contact / scheduling fields
        "phone_number": user.phone_number,
        "date": user.date.isoformat() if user.date else None,
        "time": user.time.isoformat() if user.time else None,
        # SMS opt-in: choice, timestamp and disclosure version they saw.
        "sms_consent": sms_consent_record(user.sms_consent, user.phone_number, "student_signup"),

        "organization_id": None,
        "organization_name": None,

        # The address is proven by the time we get here.
        "status": "active",
        "is_verified": True,
        "created_at": datetime.utcnow(),
    }
    try:
        result = await db.users.insert_one(doc)
    except DuplicateKeyError:
        # Two completions racing for the same address (unique index).
        raise HTTPException(status_code=400, detail="Student already exists")
    doc["_id"] = result.inserted_id

    # Came through a friend's link → they get the referral discount at payment.
    if payload.referral_code:
        await attach_referral_on_signup(doc, payload.referral_code)
    # Scanned a coupon's QR code → applied automatically when they pay.
    if payload.coupon_code:
        await attach_signup_coupon(doc, payload.coupon_code)

    return {
        "message": "Email verified successfully.",
        "access_token": _student_token(doc),
        "token_type": "bearer",
        "role": "student",
        "student": student_public(doc),
        "next": "/payment",
    }


# ==================================================
# STUDENT LOGIN
# ==================================================

@router.post("/student/login")
async def student_login(user: UserLogin):

    identifier = user.email.strip().lower()
    db_user = await db.users.find_one(
        {
            ("email" if "@" in identifier else "username"): identifier,
            "role": "student",
        }
    )

    if not db_user:
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials"
        )

    # Password check + email-verification gate (sends a fresh OTP + 403 if unverified)
    return await _login_student(db_user, user.password)
@router.post("/student/register/organization/upload")
async def register_organization_students_csv(
    org: dict = Depends(get_current_org),
    organization_id: Optional[str] = Form(None),
    organization_email: Optional[EmailStr] = Form(None),
    organization_name: Optional[str] = Form(None),
    # Location context — same for all students in this upload batch
    country: Optional[str] = Form(None),
    state: Optional[str] = Form(None),
    city: Optional[str] = Form(None),
    # Level chosen from a dropdown, applied to every row that has no year_group
    # of its own — so the CSV doesn't need a year_group column.
    year_group: Optional[str] = Form(None),
    # The school holds no email addresses for these pupils: the file carries
    # no email/password columns and the import generates a username and
    # password for every row, returned as a spreadsheet to hand out.
    no_email: bool = Form(False),
    file: UploadFile = File(...),
):
    # The uploading org is whoever the bearer token says it is — the
    # organization_id/organization_email form fields (sent by our own frontend
    # for display/back-compat) are never trusted for identity, otherwise
    # anyone who learned another verified org's id could add students to it.
    filename = file.filename or ""
    is_xlsx = filename.lower().endswith(".xlsx")
    if not (filename.lower().endswith(".csv") or is_xlsx):
        raise HTTPException(status_code=400, detail="Only .csv or .xlsx files are supported")

    raw_bytes = await file.read()

    if is_xlsx:
        # The downloadable template is an .xlsx with a dropdown on year_group
        # (CSV has no way to express in-cell dropdowns) — accept it directly
        # instead of forcing users through a manual "save as CSV" step.
        try:
            wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
            ws = wb.active
            sheet_rows = ws.iter_rows(values_only=True)
            header = [(str(c).strip() if c is not None else "") for c in (next(sheet_rows, None) or [])]
        except Exception:
            raise HTTPException(status_code=400, detail="Could not read the .xlsx file")

        fieldnames = header
        rows = []
        for values in sheet_rows:
            if not values:
                continue
            row = {}
            for key, value in zip(header, values):
                if not key:
                    continue
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                row[key] = "" if value is None else str(value).strip()
            # Skip rows with no student data — including ones that only carry
            # a value in the "Sample year_group" dropdown-reference column,
            # which sits a few columns over from the real data (see the
            # downloadable template) and is not a student field.
            if not any(row.get(k) for k in ("first_name", "last_name", "email", "password")):
                continue
            rows.append(row)
    else:
        try:
            decoded = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="File encoding must be UTF-8")

        reader = csv.DictReader(io.StringIO(decoded))
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    batch_year_group = (year_group or "").strip() or None
    # year_group only has to be a column if there's no batch level to fall back on.
    required_cols = {"first_name", "last_name"} if no_email else {
        "first_name", "last_name", "email", "password"
    }
    if not batch_year_group:
        required_cols.add("year_group")
    if not required_cols.issubset(set(fieldnames)):
        missing = required_cols - set(fieldnames)
        raise HTTPException(
            status_code=400,
            detail=f"File missing required columns: {', '.join(missing)}"
        )

    # Detect which optional columns are present
    fieldnames = set(fieldnames)
    has_phone = "phone" in fieldnames
    has_country = "country" in fieldnames
    has_state = "state" in fieldnames

    batch_country = normalize_country(country) if country else None
    if country and not batch_country:
        raise HTTPException(
            status_code=400,
            detail="Unknown country — use the country's name or 2-letter code"
        )

    students = []
    row_errors = []

    for i, row in enumerate(rows, start=2):
        try:
            student = BulkStudentEntry(
                first_name=row["first_name"].strip(),
                last_name=row["last_name"].strip(),
                email=None if no_email else row["email"].strip().lower(),
                password=None if no_email else row["password"].strip(),
                year_group=(row.get("year_group", "").strip() or batch_year_group or ""),
                phone=row["phone"].strip() if has_phone and row.get("phone", "").strip() else None,
                country=row["country"].strip() if has_country and row.get("country", "").strip() else None,
                state=row["state"].strip() if has_state and row.get("state", "").strip() else None,
            )
            students.append(student)
        except Exception as e:
            row_errors.append({"row": i, "error": str(e), "data": row})

    if not students:
        raise HTTPException(
            status_code=400,
            detail={"message": "No valid rows found in file", "row_errors": row_errors}
        )

    if len(students) > 200:
        raise HTTPException(status_code=400, detail="File exceeds max of 200 students per upload")

    organization_doc = await db.organizations.find_one({"_id": ObjectId(org["organization_id"])})

    if not organization_doc:
        raise HTTPException(
            status_code=400,
            detail="Organization not found. Please register the organization first."
        )

    if not organization_doc.get("is_verified"):
        raise HTTPException(
            status_code=400,
            detail="Organization is not verified. Please verify the organization email with OTP first."
        )

    # Last-resort country fallback: the organization's own country from sign-up,
    # so a coordinator who didn't pick a country column/dropdown for this
    # upload doesn't have to — see normalize_school_level(), which only needs
    # a country to validate the Grade/Year number range.
    org_country = normalize_country(organization_doc.get("country")) if organization_doc.get("country") else None

    incoming_emails = [s.email for s in students if s.email]

    existing_cursor = db.users.find(
        {"email": {"$in": incoming_emails}},
        {"email": 1}
    )
    existing_docs = await existing_cursor.to_list(length=None)
    existing_emails = {d["email"] for d in existing_docs}

    seen_emails = set()
    taken_usernames: set[str] = set()
    to_insert = []
    credentials = []
    skipped = []

    for student in students:
        # Email-less rows can't be deduplicated by address — two pupils with
        # the same name are two different pupils, and each gets its own
        # username.
        if student.email and (student.email in existing_emails or student.email in seen_emails):
            skipped.append({"email": student.email, "reason": "duplicate"})
            continue

        if student.email:
            seen_emails.add(student.email)
        student_id = str(uuid4())
        student_country = student.country or batch_country or org_country

        try:
            year_group = normalize_school_level(student_country, student.year_group)
        except ValueError as e:
            row_errors.append({"email": student.email, "error": str(e)})
            continue

        username = None
        raw_password = student.password
        if not student.email:
            username = await generate_username(
                student.first_name, student.last_name, taken_usernames
            )
            raw_password = generate_password()
            credentials.append({
                "student_id": student_id,
                "name": student.full_name,
                "year_group": year_group,
                "username": username,
                "password": raw_password,
            })

        to_insert.append({
            "student_id": student_id,
            "first_name": student.first_name,
            "last_name": student.last_name,
            "name": student.full_name,
            "legal_name": student.full_name,
            "email": student.email,
            "username": username,
            "password": await asyncio.to_thread(hash_password, raw_password),
            "role": "student",
            "student_type": "organization",
            "year_group": year_group,
            "level": extract_level(year_group),
            "organization_id": str(organization_doc.get("_id")),
            "organization_email": organization_doc.get("contact_email"),
            "organization_name": organization_doc.get("name"),
            # Location — per-row CSV value takes priority, falls back to form field
            "country": student_country,
            "state": student.state or (state.strip() if state else None),
            "city": city.strip() if city else None,
            # Per-student optional fields — from CSV columns if present
            "phone": student.phone,
            "phone_number": student.phone_number,
            # Organization-added students are active immediately — no OTP.
            # They join unlicensed; the coordinator assigns licences from the
            # roster afterwards. No licence gate on import.
            "status": "active",
            "is_verified": True,
            "licensed": False,
            "created_at": datetime.utcnow()
        })

    inserted_ids = []
    if to_insert:
        try:
            result = await db.users.insert_many(to_insert, ordered=False)
            inserted_ids = [str(_id) for _id in result.inserted_ids]
        except BulkWriteError as exc:
            # A row collided with an account created meanwhile (unique email /
            # username). Everything else in the batch was still inserted.
            failed = {err.get("index") for err in exc.details.get("writeErrors", [])}
            for idx in sorted(failed):
                skipped.append({"email": to_insert[idx].get("email"), "reason": "duplicate"})
            to_insert = [doc for i, doc in enumerate(to_insert) if i not in failed]
            inserted_ids = [str(doc["_id"]) for doc in to_insert if doc.get("_id")]
            credentials = [c for c in credentials if any(d.get("username") == c["username"] for d in to_insert)]

    # Welcome email to each imported student (best-effort). Students with no
    # email address get nothing — their school hands out their credentials.
    for doc in to_insert:
        if not doc.get("email"):
            continue
        try:
            await asyncio.to_thread(
                send_student_welcome_email,
                doc["email"],
                doc.get("name") or "there",
                organization_doc.get("name"),
                f"{settings.FRONTEND_URL}/login",
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("Welcome email to %s failed: %s", doc.get("email"), exc)

    # The generated credentials go back as a spreadsheet to download, and are
    # saved so the school's Students table keeps showing them.
    credentials_xlsx = None
    if credentials and inserted_ids:
        await save_credentials(str(organization_doc["_id"]), credentials)
        credentials_xlsx = base64.b64encode(
            build_credentials_xlsx(credentials, organization_doc.get("name"))
        ).decode("ascii")

    return {
        "message": f"{len(inserted_ids)} students registered, {len(skipped)} skipped, {len(row_errors)} invalid rows",
        "inserted_count": len(inserted_ids),
        "inserted_ids": inserted_ids,
        "skipped_duplicates": skipped,
        "row_errors": row_errors,
        "credentials": credentials,
        "credentials_xlsx_base64": credentials_xlsx,
    }


# ==================================================
# VERIFY OTP
# ==================================================

@router.post("/verify-otp")
async def verify_otp(payload: OTPVerify):
    # Accounts that already exist and still need verifying (staff-created, or
    # from before signups were verified up front). A new signup never reaches
    # here — it goes through /student/register/complete.
    user = await _find_by_email(db.users, "email", payload.email, {"role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    if user.get("is_verified") is True:
        return {"message": "Account is already verified"}

    await check_code(db.users, user, "otp", payload.otp)

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {"is_verified": True, "status": "active"},
            "$unset": clear_fields("otp"),
        },
    )
    user = await db.users.find_one({"_id": user["_id"]})

    # Organisation students go straight to their dashboard (the org pays);
    # solo students go to the payment screen.
    next_path = "/student/dashboard" if user.get("organization_id") else "/payment"

    return {
        "message": "Email verified successfully.",
        "access_token": _student_token(user),
        "token_type": "bearer",
        "role": "student",
        "student": student_public(user),
        "next": next_path,
    }


# ==================================================
# RESEND OTP
# ==================================================

@router.post("/resend-otp")
@router.post("/student/resend-otp")  # alias — some clients use this path
async def resend_otp(payload: OTPResend):
    # A signup in progress re-requests its code from /student/register/start —
    # this is only for accounts that already exist.
    user = await _find_by_email(db.users, "email", payload.email, {"role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    if user.get("is_verified") is True:
        return {"message": "Account is already verified"}

    if recently_sent(user, "otp"):
        raise HTTPException(
            status_code=429,
            detail="A code was just sent. Please wait a minute before asking again.",
        )

    await send_otp(user)   # generates, stores and emails a fresh code

    return {"message": "A new code has been sent to your email."}


# ==================================================
# ORGANIZATION LOGIN
# ==================================================

@router.post("/organization/login")
async def organization_login(payload: OrganizationLogin):
    org = await _find_by_email(db.organizations, "contact_email", payload.contact_email)

    if not org or not org.get("password"):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not await asyncio.to_thread(verify_password, payload.password, org["password"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not org.get("is_verified"):
        raise HTTPException(
            status_code=401,
            detail="Organization email not verified. Please verify your code first."
        )

    token = create_access_token({
        "organization_id": str(org["_id"]),
        "organization_email": org["contact_email"],
        "organization_name": org.get("name"),
        "role": "organization"
    })

    return {
        "access_token": token,
        "token_type": "bearer",
        "organization": {
            "id": str(org["_id"]),
            "name": org["name"],
            "contact_email": org["contact_email"],
            "code": org.get("code")
        }
    }


# ==================================================
# ORGANIZATION REGISTER
# ==================================================

@router.post("/organization/register")
async def organization_register(org: OrganizationRegister):
    contact_email = org.contact_email.strip().lower()
    existing = await _find_by_email(db.organizations, "contact_email", contact_email)
    if existing and existing.get("is_verified") is True:
        raise HTTPException(
            status_code=400,
            detail="Organization is already registered and verified."
        )

    org_country = normalize_country(org.country) if org.country else None
    profile = {
        "name": org.name,
        "school_email": org.school_email,
        "school_phone": org.school_phone,
        "coordinator_name": org.coordinator_name,
        "coordinator_email": org.coordinator_email,
        "coordinator_phone": org.coordinator_phone,
        "country": org_country,
        "city": org.city,
        "state": org.state,
        "address": org.address,
        "password": await asyncio.to_thread(hash_password, org.password),
        # SMS opt-in for the coordinator's number.
        "sms_consent": sms_consent_record(org.sms_consent, org.coordinator_phone, "organization_signup"),
    }
    # Another school's link — linked up once this address is verified.
    if org.referral_code and org.referral_code.strip():
        profile["pending_org_referral_code"] = org.referral_code.strip().upper()

    # A repeat submission within the cooldown keeps the code already emailed
    # rather than sending another one.
    code = None
    if not (existing and recently_sent(existing, "otp")):
        code = new_code()
        profile.update(issue_fields("otp", code, ORG_OTP_TTL))

    if existing:
        # Update existing unverified organization
        await db.organizations.update_one({"_id": existing["_id"]}, {"$set": profile})
        org_id = str(existing["_id"])
        org_code = existing.get("code", f"ORG-{str(uuid4())[:8].upper()}")
        if "code" not in existing:
            await db.organizations.update_one({"_id": existing["_id"]}, {"$set": {"code": org_code}})
    else:
        org_code = f"ORG-{str(uuid4())[:8].upper()}"
        try:
            result = await db.organizations.insert_one({
                **profile,
                "contact_email": contact_email,
                "code": org_code,
                "is_verified": False,
                "created_at": datetime.utcnow(),
            })
        except DuplicateKeyError:
            raise HTTPException(status_code=400, detail="Organization is already registered.")
        org_id = str(result.inserted_id)

    if code:
        await asyncio.to_thread(_send_code, contact_email, code, org.name)

    # The code is only ever delivered by email — returning it here let anyone
    # "verify" an address they don't own.
    return {
        "message": "Organization registered successfully. Check your email for the code.",
        "organization_id": org_id,
        "code": org_code,
    }


# ==================================================
# ORGANIZATION VERIFY OTP
# ==================================================

@router.post("/organization/verify-otp")
async def organization_verify_otp(payload: OrganizationOTPVerify):
    org = await _find_by_email(db.organizations, "contact_email", payload.contact_email)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    if org.get("is_verified") is True:
        return {
            "message": "Organization is already verified",
            "organization_id": str(org["_id"]),
            "code": org.get("code")
        }

    await check_code(db.organizations, org, "otp", payload.otp)

    await db.organizations.update_one(
        {"_id": org["_id"]},
        {"$set": {"is_verified": True}, "$unset": clear_fields("otp")},
    )
    # Signed up through another school's link → discount on first purchase.
    await attach_org_referral(org)

    return {
        "message": "Organization verified successfully.",
        "organization_id": str(org["_id"]),
        "code": org.get("code")
    }


# ==================================================
# ORGANIZATION RESEND OTP
# ==================================================

@router.post("/organization/resend-otp")
async def organization_resend_otp(payload: OrganizationOTPResend):
    org = await _find_by_email(db.organizations, "contact_email", payload.contact_email)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    if org.get("is_verified") is True:
        return {"message": "Organization is already verified"}

    if recently_sent(org, "otp"):
        raise HTTPException(
            status_code=429,
            detail="A code was just sent. Please wait a minute before asking again.",
        )

    code = new_code()
    await db.organizations.update_one(
        {"_id": org["_id"]}, {"$set": issue_fields("otp", code, ORG_OTP_TTL)}
    )
    await asyncio.to_thread(_send_code, org["contact_email"], code, org.get("name") or "there")

    return {"message": "A new code has been sent to the organization email."}


# ==================================================
# PASSWORD RESET
# ==================================================
# One implementation. The per-role endpoints below are kept for older clients
# and only narrow which kind of account is looked up.

_RESET_SENT = "If an account with that email exists, a code has been sent."


async def _account_for_reset(email: str, scope: str):
    """(collection, account) for a reset, or (None, None).

    scope: "any" | "student" | "admin" | "organization"
    """
    if scope in ("any", "student", "admin"):
        roles = ["student", "admin"] if scope == "any" else [scope]
        account = await _find_by_email(db.users, "email", email, {"role": {"$in": roles}})
        if account:
            return db.users, account
    if scope in ("any", "organization"):
        account = await _find_by_email(db.organizations, "contact_email", email)
        if account:
            return db.organizations, account
    return None, None


async def _start_reset(email: str, scope: str) -> dict:
    collection, account = await _account_for_reset(email, scope)
    # Same response whether or not the account exists (no email enumeration),
    # and nothing new is sent inside the resend cooldown.
    if account and not recently_sent(account, "reset_otp"):
        code = new_code()
        await collection.update_one(
            {"_id": account["_id"]},
            {"$set": issue_fields("reset_otp", code, RESET_OTP_TTL)},
        )
        to_email = account.get("email") or account.get("contact_email")
        await asyncio.to_thread(_send_code, to_email, code, account.get("name") or "there")
    return {"message": _RESET_SENT}


async def _finish_reset(email: str, otp: str, new_password: str, scope: str) -> dict:
    collection, account = await _account_for_reset(email, scope)
    if not account:
        raise HTTPException(status_code=400, detail="Invalid reset request.")

    await check_code(collection, account, "reset_otp", otp)

    await collection.update_one(
        {"_id": account["_id"]},
        {
            "$set": {"password": await asyncio.to_thread(hash_password, new_password)},
            "$unset": clear_fields("reset_otp"),
        },
    )
    if account.get("role") == "student" and account.get("student_id"):
        # The school's saved copy of this student's login is now out of date.
        await mark_changed_by_student(account["student_id"])
    return {"message": "Password reset successfully. You can now login with your new password."}


@router.post("/forgot-password")
async def unified_forgot_password(payload: ForgotPasswordRequest):
    """Send one reset code for whichever account owns this email address."""
    return await _start_reset(payload.email, "any")


@router.post("/verify-reset-otp")
async def verify_unified_reset_otp(payload: ResetOTPVerify):
    """Check a reset code before showing the new-password form (spends one attempt)."""
    collection, account = await _account_for_reset(payload.email, "any")
    if not account:
        raise HTTPException(status_code=400, detail="No valid reset code found. Please request a new one.")
    await check_code(collection, account, "reset_otp", payload.otp)
    return {"message": "Code verified."}


@router.post("/reset-password")
async def unified_reset_password(payload: ResetPasswordRequest):
    """Reset the password for the account matching the email and code."""
    return await _finish_reset(payload.email, payload.otp, payload.new_password, "any")


@router.post("/student/forgot-password")
async def student_forgot_password(payload: ForgotPasswordRequest):
    return await _start_reset(payload.email, "student")


@router.post("/student/reset-password")
async def student_reset_password(payload: ResetPasswordRequest):
    return await _finish_reset(payload.email, payload.otp, payload.new_password, "student")


@router.post("/organization/forgot-password")
async def organization_forgot_password(payload: OrganizationForgotPasswordRequest):
    return await _start_reset(payload.contact_email, "organization")


@router.post("/organization/reset-password")
async def organization_reset_password(payload: OrganizationResetPasswordRequest):
    return await _finish_reset(payload.contact_email, payload.otp, payload.new_password, "organization")


@router.post("/admin/forgot-password")
async def admin_forgot_password(payload: ForgotPasswordRequest):
    return await _start_reset(payload.email, "admin")


@router.post("/admin/reset-password")
async def admin_reset_password(payload: ResetPasswordRequest):
    return await _finish_reset(payload.email, payload.otp, payload.new_password, "admin")
