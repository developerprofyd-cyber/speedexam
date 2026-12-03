"""
First-admin setup.

`POST /auth/admin/register` needs an existing admin's token, so a brand-new
deployment has no way in except the `scripts.create_admin` command. These two
public endpoints let the admin portal's sign-up page do the same job, but only
while the database has no admin at all: once one exists, setup is closed for
good and further admins are added by an existing admin (`/auth/admin/register`).

Closing is race-safe: the account is only created by whoever first inserts the
`admin_setup` claim document (a fixed `_id`, so Mongo refuses a second insert).
"""

import asyncio
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr, Field, field_validator
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import db
from app.core.security import create_access_token, hash_password
from app.models.user import validate_new_password

router = APIRouter(prefix="/auth/admin", tags=["Admin setup"])

_CLAIM_ID = "admin_setup"


class AdminSetup(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str

    _validate_password = field_validator("password")(validate_new_password)


async def _setup_open() -> bool:
    return await db.users.count_documents({"role": "admin"}, limit=1) == 0


@router.get("/setup-status")
async def setup_status():
    """Whether the sign-up page may create the first admin."""
    return {"open": await _setup_open()}


async def _claim() -> bool:
    """True for exactly one caller while no admin exists."""
    for _ in range(2):
        try:
            await db.app_settings.insert_one({"_id": _CLAIM_ID, "claimed_at": datetime.utcnow()})
            return True
        except DuplicateKeyError:
            # A claim with no admin behind it is left over from an admin that was
            # later deleted (or a failed attempt) — clear it and try once more.
            if not await _setup_open():
                return False
            await db.app_settings.delete_one({"_id": _CLAIM_ID})
    return False


@router.post("/setup", status_code=201)
async def admin_setup(payload: AdminSetup):
    if not await _setup_open() or not await _claim():
        raise HTTPException(
            status_code=403,
            detail="Admin setup is already complete. Ask an existing admin to add you.",
        )

    email = payload.email.strip().lower()
    try:
        if await db.users.find_one({"email": email}, {"_id": 1}):
            raise HTTPException(status_code=400, detail="That email is already registered")
        result = await db.users.insert_one({
            "name": payload.name.strip(),
            "email": email,
            "password": await asyncio.to_thread(hash_password, payload.password),
            "role": "admin",
            "created_at": datetime.utcnow(),
        })
    except Exception:
        # Don't leave setup locked if the account wasn't created.
        await db.app_settings.delete_one({"_id": _CLAIM_ID})
        raise

    token = create_access_token({"user_id": str(result.inserted_id), "role": "admin"})
    return {"message": "Admin created", "access_token": token, "token_type": "bearer", "role": "admin"}
