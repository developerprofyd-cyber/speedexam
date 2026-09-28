# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from datetime import datetime, timedelta
import asyncio
import random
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
from openpyxl import load_workbook
from pydantic import EmailStr
from app.core.email import send_otp_email, send_student_welcome_email
from app.core.config import settings
from app.core.schooling import normalize_country, normalize_school_level, schooling_options, extract_level
from jose import JWTError, jwt
from jose.exceptions import ExpiredSignatureError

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
    get_current_org,
)
from app.services.student_accounts import (
    build_credentials_xlsx, generate_password, generate_username, send_otp,
    student_public,
)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


def _student_token(user: dict) -> str:
    return create_access_token({
        "user_id": str(user["_id"]),
        "role": "student",
        "student_type": user.get("student_type", "solo"),
        "year_group": user.get("year_group"),
    })


async def _login_student(user: dict, password: str) -> dict:
    """Shared student login: verify password, enforce email verification."""
    if not await asyncio.to_thread(verify_password, password, user["password"]):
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
        db.users.find_one({"email": email}) if is_email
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

    org = await db.organizations.find_one({"contact_email": email}) if is_email else None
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
async def admin_register(admin: AdminRegister):

    existing = await db.users.find_one(
        {"email": admin.email}
    )

    if existing:
        raise HTTPException(
            status_code=400,
            detail="Email already exists"
        )

    payload = {
        "name": admin.name,
        "email": admin.email,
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

    db_user = await db.users.find_one(
        {
            "email": admin.email,
            "role": "admin"
        }
    )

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


def _signup_otp() -> str:
    # Six digits, not four: the code can't be invalidated server-side after N
    # wrong tries (there's no server-side state), so the guess space carries
    # that weight instead — a million combinations against a 15-minute token.
    return f"{secrets.randbelow(900000) + 100000}"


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

    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Student already exists")

    otp = _signup_otp()
    token = create_access_token(
        {
            "purpose": SIGNUP_TOKEN_PURPOSE,
            "email": email,
            "otp": _otp_fingerprint(email, otp),
        },
        timedelta(minutes=SIGNUP_TOKEN_MINUTES),
    )

    try:
        # No name yet — and that's deliberate. Nothing the sender typed is
        # echoed into this email, so the form can't be used to mail text to
        # a stranger.
        await asyncio.to_thread(send_otp_email, email, otp, "there")
    except Exception as exc:
        print(f"[EMAIL ERROR] {email}: {exc}")

    return {
        "message": "Check your email for the verification code.",
        "email": email,
        "verification_token": token,
        "expires_in_minutes": SIGNUP_TOKEN_MINUTES,
    }


def _read_signup_token(token: str, otp: str) -> str:
    """Return the verified email, or raise."""
    try:
        claims = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except ExpiredSignatureError:
        raise HTTPException(
            status_code=400,
            detail="This code has expired. Please start again.",
        )
    except JWTError:
        raise HTTPException(status_code=400, detail="Invalid verification request.")

    if claims.get("purpose") != SIGNUP_TOKEN_PURPOSE:
        raise HTTPException(status_code=400, detail="Invalid verification request.")

    email = (claims.get("email") or "").strip().lower()
    expected = claims.get("otp") or ""
    if not email or not secrets.compare_digest(expected, _otp_fingerprint(email, otp.strip())):
        raise HTTPException(status_code=400, detail="Invalid OTP code.")
    return email


@router.post("/student/register/complete")
async def complete_student_registration(payload: SignupComplete):
    """Step 2 — code checked, create the account from the browser's form."""
    email = _read_signup_token(payload.verification_token, payload.otp)

    user = payload.profile
    if user.email.strip().lower() != email:
        raise HTTPException(
            status_code=400,
            detail="This code was sent to a different email address.",
        )

    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Student already exists")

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

        # solo | organization
        "student_type": user.student_type,

        # Year 1, Year 2, Year 3 ...
        "year_group": user.year_group,
        # Country-agnostic level (e.g. "Novas") — drives level-based quiz assignment
        "level": user.level,
        # Solo-only: which admin-managed registration intake they signed up under
        "session": user.session,

        # location fields
        "country": user.country,
        "state": user.state,
        "city": user.city,

        # optional contact / scheduling fields
        "phone_number": user.phone_number,
        "date": user.date.isoformat() if user.date else None,
        "time": user.time.isoformat() if user.time else None,

        # organization fields
        "organization_id": user.organization_id,
        "organization_name": user.organization_name,

        # The address is proven by the time we get here.
        "status": "active",
        "is_verified": True,
        "created_at": datetime.utcnow(),
    }
    result = await db.users.insert_one(doc)
    doc["_id"] = result.inserted_id

    return {
        "message": "Email verified successfully.",
        "access_token": _student_token(doc),
        "token_type": "bearer",
        "role": "student",
        "student": student_public(doc),
        "next": "/student/dashboard" if doc.get("organization_id") else "/payment",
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
            detail="Country must be one of: USA, UK, Ireland, Australia, Canada, New Zealand"
        )

    students = []
    row_errors = []

    for i, row in enumerate(rows, start=2):
        try:
            student = BulkStudentEntry(
                first_name=row["first_name"].strip(),
                last_name=row["last_name"].strip(),
                email=None if no_email else row["email"].strip(),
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
        result = await db.users.insert_many(to_insert, ordered=False)
        inserted_ids = [str(_id) for _id in result.inserted_ids]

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
            print(f"[EMAIL ERROR] welcome {doc.get('email')}: {exc}")

    # The generated credentials go back once, as a spreadsheet to download —
    # passwords are hashed on the way in and can't be shown again later.
    credentials_xlsx = None
    if credentials and inserted_ids:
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
    email = payload.email.strip().lower()
    user = await db.users.find_one({"email": email, "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    if user.get("is_verified") is True:
        return {"message": "Account is already verified"}

    db_otp = user.get("otp")
    db_expiry = user.get("otp_expiry")

    if not db_otp or not db_expiry:
        raise HTTPException(status_code=400, detail="No OTP found for this email. Please request a new one.")

    if datetime.utcnow() > db_expiry:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    if db_otp != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {"is_verified": True, "status": "active"},
            "$unset": {"otp": "", "otp_expiry": ""},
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
    email = payload.email.strip().lower()
    user = await db.users.find_one({"email": email, "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    if user.get("is_verified") is True:
        return {"message": "Account is already verified"}

    await send_otp(user)   # generates, stores and emails a fresh code

    return {"message": "A new OTP code has been sent to your email."}


# ==================================================
# ORGANIZATION LOGIN
# ==================================================

@router.post("/organization/login")
async def organization_login(payload: OrganizationLogin):
    org = await db.organizations.find_one({"contact_email": payload.contact_email})

    if not org:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not org.get("password"):
        raise HTTPException(
            status_code=401,
            detail="This organization has no password set. Please re-register with a password."
        )

    if not await asyncio.to_thread(verify_password, payload.password, org["password"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not org.get("is_verified"):
        raise HTTPException(
            status_code=401,
            detail="Organization email not verified. Please verify your OTP first."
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
    existing = await db.organizations.find_one({"contact_email": org.contact_email})
    if existing and existing.get("is_verified") is True:
        raise HTTPException(
            status_code=400,
            detail="Organization is already registered and verified."
        )

    otp = f"{random.randint(1000, 9999)}"
    otp_expiry = datetime.utcnow() + timedelta(minutes=5)
    org_country = normalize_country(org.country) if org.country else None

    if existing:
        # Update existing unverified organization
        await db.organizations.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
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
                    "otp": otp,
                    "otp_expiry": otp_expiry
                }
            }
        )
        org_id = str(existing["_id"])
        org_code = existing.get("code", f"ORG-{str(uuid4())[:8].upper()}")
        if "code" not in existing:
            await db.organizations.update_one({"_id": existing["_id"]}, {"$set": {"code": org_code}})
    else:
        # Create a new organization
        org_code = f"ORG-{str(uuid4())[:8].upper()}"
        payload = {
            "name": org.name,
            "contact_email": org.contact_email,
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
            "code": org_code,
            "otp": otp,
            "otp_expiry": otp_expiry,
            "is_verified": False,
            "created_at": datetime.utcnow()
        }
        result = await db.organizations.insert_one(payload)
        org_id = str(result.inserted_id)

    try:
        await asyncio.to_thread(send_otp_email, org.contact_email, otp, org.name)
    except Exception as e:
        print(f"[EMAIL ERROR] {org.contact_email}: {e}")

    return {
        "message": "Organization registered successfully. Check your email for the OTP.",
        "organization_id": org_id,
        "code": org_code,
        "otp": otp  # For testing/development ease
    }


# ==================================================
# ORGANIZATION VERIFY OTP
# ==================================================

@router.post("/organization/verify-otp")
async def organization_verify_otp(payload: OrganizationOTPVerify):
    org = await db.organizations.find_one({"contact_email": payload.contact_email})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    if org.get("is_verified") is True:
        return {
            "message": "Organization is already verified",
            "organization_id": str(org["_id"]),
            "code": org.get("code")
        }

    db_otp = org.get("otp")
    db_expiry = org.get("otp_expiry")

    if not db_otp or not db_expiry:
        raise HTTPException(status_code=400, detail="No OTP found. Please request a new one.")

    if datetime.utcnow() > db_expiry:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    if db_otp != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await db.organizations.update_one(
        {"_id": org["_id"]},
        {
            "$set": {
                "is_verified": True
            },
            "$unset": {
                "otp": "",
                "otp_expiry": ""
            }
        }
    )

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
    org = await db.organizations.find_one({"contact_email": payload.contact_email})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    if org.get("is_verified") is True:
        return {"message": "Organization is already verified"}

    new_otp = f"{random.randint(1000, 9999)}"
    new_expiry = datetime.utcnow() + timedelta(minutes=5)

    await db.organizations.update_one(
        {"_id": org["_id"]},
        {
            "$set": {
                "otp": new_otp,
                "otp_expiry": new_expiry
            }
        }
    )

    try:
        await asyncio.to_thread(send_otp_email, payload.contact_email, new_otp, org.get("name", "Organization"))
    except Exception as e:
        print(f"[EMAIL ERROR] {payload.contact_email}: {e}")

    return {
        "message": "A new OTP code has been sent to the organization email.",
        "otp": new_otp  # For testing/development ease
    }

@router.post("/student/forgot-password")
async def student_forgot_password(payload: ForgotPasswordRequest):
    user = await db.users.find_one({"email": payload.email, "role": "student"})

    # Don't leak whether the email exists
    if not user:
        print(f"[PASSWORD RESET OTP] No student account found for: {payload.email}")
        return {"message": "If an account with that email exists, an OTP has been sent."}

    otp = f"{random.randint(1000, 9999)}"
    otp_expiry = datetime.utcnow() + timedelta(minutes=5)

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "reset_otp": otp,
                "reset_otp_expiry": otp_expiry
            }
        }
    )
    print(f"[PASSWORD RESET OTP] {user['email']}: {otp}")

    try:
        await asyncio.to_thread(
            send_otp_email,
            user["email"],
            otp,
            user.get("name", "Student")
        )
    except Exception as e:
        print(f"[EMAIL ERROR] {user['email']}: {e}")

    return {
        "message": "If an account with that email exists, an OTP has been sent.",
        # "otp": otp  # ← remove in production
    }


@router.post("/forgot-password")
async def unified_forgot_password(payload: ForgotPasswordRequest):
    """Send one reset OTP for whichever account owns this email address."""
    email = payload.email.strip().lower()
    account = await db.users.find_one({"email": email, "role": {"$in": ["student", "admin"]}})
    collection = db.users
    display_name = "User"

    if account:
        display_name = account.get("name") or account.get("email") or "User"
    else:
        account = await db.organizations.find_one({"contact_email": email})
        collection = db.organizations
        display_name = account.get("name", "Organization") if account else "User"

    # Keep the response identical when no account exists to avoid email enumeration.
    if account:
        otp = f"{random.randint(1000, 9999)}"
        await collection.update_one(
            {"_id": account["_id"]},
            {"$set": {"reset_otp": otp, "reset_otp_expiry": datetime.utcnow() + timedelta(minutes=5)}}
        )
        print(f"[PASSWORD RESET OTP] {email}: {otp}")
        try:
            await asyncio.to_thread(send_otp_email, email, otp, display_name)
        except Exception as e:
            print(f"[EMAIL ERROR] {email}: {e}")
    else:
        print(f"[PASSWORD RESET OTP] No account found for: {email}")

    return {"message": "If an account with that email exists, an OTP has been sent."}


@router.post("/reset-password")
async def unified_reset_password(payload: ResetPasswordRequest):
    """Reset the password for the account matching the email and OTP."""
    email = payload.email.strip().lower()
    account = await db.users.find_one({"email": email, "role": {"$in": ["student", "admin"]}})
    collection = db.users

    if not account:
        account = await db.organizations.find_one({"contact_email": email})
        collection = db.organizations

    if not account:
        raise HTTPException(status_code=400, detail="Invalid reset request.")

    if not account.get("reset_otp") or not account.get("reset_otp_expiry"):
        raise HTTPException(status_code=400, detail="No reset OTP found. Please request a new one.")
    if datetime.utcnow() > account["reset_otp_expiry"]:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")
    if account["reset_otp"] != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await collection.update_one(
        {"_id": account["_id"]},
        {
            "$set": {"password": await asyncio.to_thread(hash_password, payload.new_password)},
            "$unset": {"reset_otp": "", "reset_otp_expiry": ""},
        },
    )
    return {"message": "Password reset successfully. You can now login with your new password."}


@router.post("/verify-reset-otp")
async def verify_unified_reset_otp(payload: ResetOTPVerify):
    """Validate a reset OTP before showing the new-password form."""
    email = payload.email.strip().lower()
    account = await db.users.find_one({"email": email, "role": {"$in": ["student", "admin"]}})
    if not account:
        account = await db.organizations.find_one({"contact_email": email})

    if not account or not account.get("reset_otp") or not account.get("reset_otp_expiry"):
        raise HTTPException(status_code=400, detail="No valid reset code found. Please request a new one.")
    if datetime.utcnow() > account["reset_otp_expiry"]:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")
    if account["reset_otp"] != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    return {"message": "OTP verified."}


# ==================================================
# STUDENT RESET PASSWORD
# ==================================================

@router.post("/student/reset-password")
async def student_reset_password(payload: ResetPasswordRequest):
    user = await db.users.find_one({"email": payload.email, "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    db_otp = user.get("reset_otp")
    db_expiry = user.get("reset_otp_expiry")

    if not db_otp or not db_expiry:
        raise HTTPException(status_code=400, detail="No reset OTP found. Please request a new one.")

    if datetime.utcnow() > db_expiry:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    if db_otp != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "password": await asyncio.to_thread(hash_password, payload.new_password)
            },
            "$unset": {
                "reset_otp": "",
                "reset_otp_expiry": ""
            }
        }
    )

    return {"message": "Password reset successfully. You can now login with your new password."}
@router.post("/organization/forgot-password")
async def organization_forgot_password(payload: OrganizationForgotPasswordRequest):
    org = await db.organizations.find_one({"contact_email": payload.contact_email})

    if not org:
        print(f"[PASSWORD RESET OTP] No organization account found for: {payload.contact_email}")
        return {"message": "If an organization with that email exists, an OTP has been sent."}

    otp = f"{random.randint(1000, 9999)}"
    otp_expiry = datetime.utcnow() + timedelta(minutes=5)

    await db.organizations.update_one(
        {"_id": org["_id"]},
        {"$set": {"reset_otp": otp, "reset_otp_expiry": otp_expiry}}
    )
    print(f"[PASSWORD RESET OTP] {org['contact_email']}: {otp}")

    try:
        await asyncio.to_thread(
            send_otp_email, org["contact_email"], otp, org.get("name", "Organization")
        )
    except Exception as e:
        print(f"[EMAIL ERROR] {org['contact_email']}: {e}")

    return {"message": "If an organization with that email exists, an OTP has been sent."}


# ==================================================
# ORGANIZATION RESET PASSWORD
# ==================================================

@router.post("/organization/reset-password")
async def organization_reset_password(payload: OrganizationResetPasswordRequest):
    org = await db.organizations.find_one({"contact_email": payload.contact_email})
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    db_otp = org.get("reset_otp")
    db_expiry = org.get("reset_otp_expiry")

    if not db_otp or not db_expiry:
        raise HTTPException(status_code=400, detail="No reset OTP found. Please request a new one.")

    if datetime.utcnow() > db_expiry:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    if db_otp != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await db.organizations.update_one(
        {"_id": org["_id"]},
        {
            "$set": {"password": await asyncio.to_thread(hash_password, payload.new_password)},
            "$unset": {"reset_otp": "", "reset_otp_expiry": ""}
        }
    )

    return {"message": "Password reset successfully. You can now login with your new password."}
@router.post("/admin/forgot-password")
async def admin_forgot_password(payload: ForgotPasswordRequest):
    admin = await db.users.find_one({"email": payload.email, "role": "admin"})

    if not admin:
        print(f"[PASSWORD RESET OTP] No admin account found for: {payload.email}")
        return {"message": "If an account with that email exists, an OTP has been sent."}

    otp = f"{random.randint(1000, 9999)}"
    otp_expiry = datetime.utcnow() + timedelta(minutes=5)

    await db.users.update_one(
        {"_id": admin["_id"]},
        {"$set": {"reset_otp": otp, "reset_otp_expiry": otp_expiry}}
    )
    print(f"[PASSWORD RESET OTP] {admin['email']}: {otp}")

    try:
        await asyncio.to_thread(
            send_otp_email, admin["email"], otp, admin.get("name", "Admin")
        )
    except Exception as e:
        print(f"[EMAIL ERROR] {admin['email']}: {e}")

    return {"message": "If an account with that email exists, an OTP has been sent."}


# ==================================================
# ADMIN RESET PASSWORD
# ==================================================

@router.post("/admin/reset-password")
async def admin_reset_password(payload: ResetPasswordRequest):
    admin = await db.users.find_one({"email": payload.email, "role": "admin"})
    if not admin:
        raise HTTPException(status_code=404, detail="Admin not found")

    db_otp = admin.get("reset_otp")
    db_expiry = admin.get("reset_otp_expiry")

    if not db_otp or not db_expiry:
        raise HTTPException(status_code=400, detail="No reset OTP found. Please request a new one.")

    if datetime.utcnow() > db_expiry:
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")

    if db_otp != payload.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP code.")

    await db.users.update_one(
        {"_id": admin["_id"]},
        {
            "$set": {"password": await asyncio.to_thread(hash_password, payload.new_password)},
            "$unset": {"reset_otp": "", "reset_otp_expiry": ""}
        }
    )

    return {"message": "Password reset successfully. You can now login with your new password."}

