# pyrefly: ignore [missing-import]
from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from datetime import datetime, timedelta
import asyncio
import random
from uuid import uuid4
from typing import Optional
from bson import ObjectId
from app.database.mongodb import db
import csv
import io
from pydantic import EmailStr
from app.core.email import send_otp_email 
from app.models.user import (
    UserCreate,
    UserLogin,
    AdminRegister,
    AdminLogin,
    BulkStudentEntry,
    OTPVerify,
    OTPResend
)
from app.models.organization import (
    OrganizationRegister,
    OrganizationLogin,
    OrganizationOTPVerify,
    OrganizationOTPResend
)

from app.core.security import (
    hash_password,
    verify_password,
    create_access_token
)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)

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
        "password": hash_password(admin.password),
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

    if not verify_password(
        admin.password,
        db_user["password"]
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

@router.post("/student/register")
async def register_student(user: UserCreate):

    existing = await db.users.find_one(
        {
            "email": user.email
        }
    )

    if existing:
        raise HTTPException(
            status_code=400,
            detail="Student already exists"
        )

    student_id = str(uuid4())
    otp = f"{random.randint(1000, 9999)}"
    otp_expiry = datetime.utcnow() + timedelta(minutes=5)

    payload = {
        "student_id": student_id,
        "name": user.name,
        "email": user.email,
        "password": hash_password(user.password),

        "role": "student",

        # solo | organization
        "student_type": user.student_type,

        # Year 1, Year 2, Year 3 ...
        "year_group": user.year_group,

        # organization fields
        "organization_id": user.organization_id,
        "organization_name": user.organization_name,

        "status": "pending",
        "is_verified": False,
        "otp": otp,
        "otp_expiry": otp_expiry,
        "created_at": datetime.utcnow()
    }

    result = await db.users.insert_one(payload)

    try:
        await asyncio.to_thread(send_otp_email, user.email, otp, user.name)
    except Exception as e:
        # Registration still succeeds — student can hit resend-otp
        print(f"[EMAIL ERROR] {user.email}: {e}")

    return {
        "message": "Registered successfully. Check your email for the OTP.",
        "id": str(result.inserted_id),
        "student_id": student_id,
        # "otp": otp  ← remove in production
    }

# ==================================================
# STUDENT LOGIN
# ==================================================

@router.post("/student/login")
async def student_login(user: UserLogin):

    db_user = await db.users.find_one(
        {
            "email": user.email,
            "role": "student"
        }
    )

    if not db_user:
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials"
        )

    if not verify_password(
        user.password,
        db_user["password"]
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid credentials"
        )

    if db_user.get("status") == "pending" or not db_user.get("is_verified", False):
        raise HTTPException(
            status_code=401,
            detail="Account not verified. Please verify your email with OTP."
        )

    token = create_access_token({
        "user_id": str(db_user["_id"]),
        "role": "student",
        "student_type": db_user.get(
            "student_type",
            "solo"
        ),
        "year_group": db_user.get(
            "year_group"
        )
    })

    return {
        "access_token": token,
        "token_type": "bearer",

        "student": {
            "id": str(db_user["_id"]),
            "student_id": db_user["student_id"],
            "name": db_user["name"],
            "email": db_user["email"],
            "student_type": db_user["student_type"],
            "year_group": db_user["year_group"],
            "organization_id": db_user.get(
                "organization_id"
            ),
            "organization_name": db_user.get(
                "organization_name"
            ),
            "status": db_user.get(
                "status",
                "active"
            )
        }
    }
@router.post("/student/register/organization/upload")
async def register_organization_students_csv(
    organization_id: Optional[str] = Form(None),
    organization_email: Optional[EmailStr] = Form(None),
    organization_name: Optional[str] = Form(None),
    file: UploadFile = File(...),
):
    if not file.filename.endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files are supported")

    raw_bytes = await file.read()

    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File encoding must be UTF-8")

    reader = csv.DictReader(io.StringIO(decoded))

    required_cols = {"name", "email", "password", "year_group"}
    if not required_cols.issubset(set(reader.fieldnames or [])):
        missing = required_cols - set(reader.fieldnames or [])
        raise HTTPException(
            status_code=400,
            detail=f"CSV missing required columns: {', '.join(missing)}"
        )

    students = []
    row_errors = []

    for i, row in enumerate(reader, start=2):
        try:
            student = BulkStudentEntry(
                name=row["name"].strip(),
                email=row["email"].strip(),
                password=row["password"].strip(),
                year_group=row["year_group"].strip(),
            )
            students.append(student)
        except Exception as e:
            row_errors.append({"row": i, "error": str(e), "data": row})

    if not students:
        raise HTTPException(
            status_code=400,
            detail={"message": "No valid rows found in CSV", "row_errors": row_errors}
        )

    if len(students) > 200:
        raise HTTPException(status_code=400, detail="CSV exceeds max of 200 students per upload")

    organization_doc = None
    if organization_id:
        try:
            organization_doc = await db.organizations.find_one({"_id": ObjectId(organization_id)})
        except Exception:
            organization_doc = await db.organizations.find_one({"code": organization_id})
    elif organization_email:
        organization_doc = await db.organizations.find_one({"contact_email": organization_email})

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

    incoming_emails = [s.email for s in students]

    existing_cursor = db.users.find(
        {"email": {"$in": incoming_emails}},
        {"email": 1}
    )
    existing_docs = await existing_cursor.to_list(length=None)
    existing_emails = {d["email"] for d in existing_docs}

    seen_emails = set()
    to_insert = []
    skipped = []

    for student in students:
        if student.email in existing_emails or student.email in seen_emails:
            skipped.append({"email": student.email, "reason": "duplicate"})
            continue

        seen_emails.add(student.email)
        student_id = str(uuid4())

        to_insert.append({
            "student_id": student_id,
            "name": student.name,
            "email": student.email,
            "password": hash_password(student.password),
            "role": "student",
            "student_type": "organization",
            "year_group": student.year_group,
            "organization_id": str(organization_doc.get("_id")),
            "organization_email": organization_doc.get("contact_email"),
            "organization_name": organization_doc.get("name"),
            "status": "active",
            "is_verified": True,
            "created_at": datetime.utcnow()
        })

    inserted_ids = []
    if to_insert:
        result = await db.users.insert_many(to_insert, ordered=False)
        inserted_ids = [str(_id) for _id in result.inserted_ids]

    return {
        "message": f"{len(inserted_ids)} students registered, {len(skipped)} skipped, {len(row_errors)} invalid rows",
        "inserted_count": len(inserted_ids),
        "inserted_ids": inserted_ids,
        "skipped_duplicates": skipped,
        "row_errors": row_errors
    }


# ==================================================
# VERIFY OTP
# ==================================================

@router.post("/verify-otp")
async def verify_otp(payload: OTPVerify):
    user = await db.users.find_one({"email": payload.email, "role": "student"})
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
            "$set": {
                "is_verified": True,
                "status": "active"
            },
            "$unset": {
                "otp": "",
                "otp_expiry": ""
            }
        }
    )

    return {"message": "Email verified successfully. You can now login."}


# ==================================================
# RESEND OTP
# ==================================================

@router.post("/resend-otp")
async def resend_otp(payload: OTPResend):
    user = await db.users.find_one({"email": payload.email, "role": "student"})
    if not user:
        raise HTTPException(status_code=404, detail="Student not found")

    if user.get("is_verified") is True:
        return {"message": "Account is already verified"}

    new_otp = f"{random.randint(1000, 9999)}"
    new_expiry = datetime.utcnow() + timedelta(minutes=5)

    await db.users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "otp": new_otp,
                "otp_expiry": new_expiry
            }
        }
    )

    print(f"--- Resent OTP Generated for {payload.email}: {new_otp} (expires at {new_expiry}) ---")

    return {
        "message": "A new OTP code has been sent to your email.",
        "otp": new_otp  # Returned for testing/development ease
    }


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

    if not verify_password(payload.password, org["password"]):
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
    
    if existing:
        # Update existing unverified organization
        await db.organizations.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "name": org.name,
                    "password": hash_password(org.password),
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
            "password": hash_password(org.password),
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


# ==================================================
# ORGANIZATION LOGIN
# ==================================================

@router.post("/organization/login")
async def organization_login(credentials: OrganizationLogin):
    org = await db.organizations.find_one({"contact_email": credentials.contact_email})

    if not org:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    stored_password = org.get("password")
    if not stored_password or not verify_password(credentials.password, stored_password):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not org.get("is_verified"):
        raise HTTPException(
            status_code=401,
            detail="Organization email not verified. Please verify with OTP first."
        )

    token = create_access_token({
        "organization_id": str(org["_id"]),
        "role": "organization",
        "organization_name": org.get("name"),
        "organization_email": org.get("contact_email"),
        "code": org.get("code")
    })

    return {
        "access_token": token,
        "token_type": "bearer",
        "organization": {
            "id": str(org["_id"]),
            "name": org["name"],
            "contact_email": org["contact_email"],
            "code": org.get("code"),
            "is_verified": org.get("is_verified")
        }
    }