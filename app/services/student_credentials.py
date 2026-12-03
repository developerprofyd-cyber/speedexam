"""
Saved login details for students with no email address.

A school that holds no email for a pupil gets a generated username and
password to hand out. The account itself only keeps the password hash, so the
generated password is also kept here, where the school's Students table can
show it again later.

Rows live in `student_credentials`, one per student:
    organization_id, student_id, username, password, created_at, updated_at,
    password_changed — the student has since set their own password, so the
    saved one no longer works and is cleared.

Kept out of the users collection on purpose: student documents are returned
by many endpoints, this is read only by the organization's roster.
"""

from datetime import datetime

from app.database.mongodb import db

# Shown in place of a password the student has since changed themselves.
CHANGED_BY_STUDENT = "Changed by student"


async def save_credentials(organization_id: str, rows: list[dict]) -> None:
    """Keep the logins just generated. Each row has student_id, username and
    password."""
    if not rows:
        return
    now = datetime.utcnow()
    await db.student_credentials.insert_many([
        {
            "organization_id": organization_id,
            "student_id": r["student_id"],
            "username": r["username"],
            "password": r["password"],
            "password_changed": False,
            "created_at": now,
            "updated_at": now,
        }
        for r in rows
    ])


async def logins_by_student(organization_id: str) -> dict[str, str]:
    """student_id → the password to show in the roster."""
    return {
        r["student_id"]: (CHANGED_BY_STUDENT if r.get("password_changed") else r.get("password") or "")
        async for r in db.student_credentials.find(
            {"organization_id": organization_id},
            {"student_id": 1, "password": 1, "password_changed": 1},
        )
    }


async def set_password(organization_id: str, student: dict, password: str) -> None:
    """The school set a new password for a username sign-in student: keep it
    so the roster shows it. Creates the row for students added before logins
    were saved."""
    if not student.get("username"):
        return
    now = datetime.utcnow()
    await db.student_credentials.update_one(
        {"student_id": student["student_id"], "organization_id": organization_id},
        {
            "$set": {
                "username": student["username"],
                "password": password,
                "password_changed": False,
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )


async def remember_password(student_id: str, username: str | None, password: str) -> None:
    """Keep the password an admin set for a candidate, so "Send sign in details" can send the
    real one. Same store and same rule as the generated school logins above: only the admin
    candidates screens read it, and it is cleared the moment the candidate changes it themselves.
    Rows made here have no organization_id, so a school's roster never lists them."""
    now = datetime.utcnow()
    await db.student_credentials.update_one(
        {"student_id": student_id},
        {
            "$set": {"username": username, "password": password, "password_changed": False, "updated_at": now},
            "$setOnInsert": {"organization_id": None, "created_at": now},
        },
        upsert=True,
    )


async def saved_password(student_id: str) -> str | None:
    row = await db.student_credentials.find_one({"student_id": student_id}, {"password": 1, "password_changed": 1})
    if not row or row.get("password_changed"):
        return None
    return row.get("password") or None


async def mark_changed_by_student(student_id: str) -> None:
    """The student reset their own password — the saved one no longer works."""
    await db.student_credentials.update_one(
        {"student_id": student_id},
        {
            "$set": {"password_changed": True, "updated_at": datetime.utcnow()},
            "$unset": {"password": ""},
        },
    )


async def delete_credentials(student_ids: list[str]) -> None:
    if student_ids:
        await db.student_credentials.delete_many({"student_id": {"$in": student_ids}})
