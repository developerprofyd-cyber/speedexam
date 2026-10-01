import asyncio
import csv
import io
from datetime import datetime
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from pymongo.errors import DuplicateKeyError

from app.core.schooling import extract_level, normalize_country, normalize_school_level
from app.core.security import get_current_admin, hash_password
from app.database.mongodb import db
from app.models.group import GroupCreate, GroupUpdate
from app.models.user import validate_new_password, validate_person_name

router = APIRouter(
    prefix="/groups",
    tags=["Groups"],
    dependencies=[Depends(get_current_admin)],
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _oid(group_id: str) -> ObjectId:
    if not ObjectId.is_valid(group_id):
        raise HTTPException(status_code=400, detail="Invalid group ID format")
    return ObjectId(group_id)


async def _resolve_students(student_ids: list[str]) -> list[dict]:
    """Return minimal student records for the given student_ids, preserving order."""
    if not student_ids:
        return []

    found: dict[str, dict] = {}
    async for student in db.users.find(
        {"role": "student", "student_id": {"$in": student_ids}},
        {"student_id": 1, "name": 1, "email": 1, "year_group": 1},
    ):
        found[student["student_id"]] = {
            "student_id": student["student_id"],
            "name": student.get("name"),
            "email": student.get("email"),
            "year_group": student.get("year_group"),
        }

    return [found[sid] for sid in student_ids if sid in found]


async def _serialize_group(group: dict, with_students: bool = True) -> dict:
    student_ids = group.get("student_ids", [])
    students = await _resolve_students(student_ids) if with_students else []
    return {
        "id": str(group["_id"]),
        "name": group.get("name", ""),
        "student_ids": student_ids,
        "student_count": len(student_ids),
        "students": students,
        "created_at": group.get("created_at"),
        "updated_at": group.get("updated_at"),
    }


async def _valid_student_ids(candidate_ids: list[str]) -> list[str]:
    """Filter a list of student_ids down to the ones that exist, de-duplicated."""
    unique = list(dict.fromkeys(sid for sid in candidate_ids if sid))
    if not unique:
        return []

    existing = set()
    async for student in db.users.find(
        {"role": "student", "student_id": {"$in": unique}},
        {"student_id": 1},
    ):
        existing.add(student["student_id"])

    return [sid for sid in unique if sid in existing]


# ─── Routes ──────────────────────────────────────────────────────────────────

@router.post("/")
async def create_group(payload: GroupCreate):
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Group name is required")

    existing = await db.groups.find_one({"name": name})
    if existing:
        raise HTTPException(status_code=400, detail="A group with this name already exists")

    now = datetime.utcnow().isoformat()
    doc = {
        "name": name,
        "student_ids": await _valid_student_ids(payload.student_ids),
        "created_at": now,
        "updated_at": now,
    }
    result = await db.groups.insert_one(doc)
    doc["_id"] = result.inserted_id

    return {
        "message": "Group created",
        "group": await _serialize_group(doc),
    }


@router.get("/")
async def list_groups():
    groups = []
    async for group in db.groups.find().sort("_id", -1):
        groups.append(await _serialize_group(group))
    return groups


@router.get("/{group_id}")
async def get_group(group_id: str):
    group = await db.groups.find_one({"_id": _oid(group_id)})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    return await _serialize_group(group)


@router.put("/{group_id}")
async def update_group(group_id: str, payload: GroupUpdate):
    oid = _oid(group_id)
    group = await db.groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    updates: dict = {}

    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Group name cannot be empty")
        clash = await db.groups.find_one({"name": name, "_id": {"$ne": oid}})
        if clash:
            raise HTTPException(status_code=400, detail="A group with this name already exists")
        updates["name"] = name

    if payload.student_ids is not None:
        updates["student_ids"] = await _valid_student_ids(payload.student_ids)

    if updates:
        updates["updated_at"] = datetime.utcnow().isoformat()
        await db.groups.update_one({"_id": oid}, {"$set": updates})

    group = await db.groups.find_one({"_id": oid})
    return {
        "message": "Group updated",
        "group": await _serialize_group(group),
    }


@router.delete("/{group_id}")
async def delete_group(group_id: str):
    oid = _oid(group_id)
    result = await db.groups.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Group not found")

    # Drop any quiz assignments that targeted only this group
    await db.quiz_assignments.delete_many(
        {"target_type": "group", "target_ids": [group_id]}
    )
    # Remove the group id from assignments that targeted several groups
    await db.quiz_assignments.update_many(
        {"target_type": "group", "target_ids": group_id},
        {"$pull": {"target_ids": group_id}},
    )

    return {"message": "Group deleted"}


@router.post("/{group_id}/upload-csv")
async def upload_group_csv(group_id: str, file: UploadFile = File(...)):
    """
    Add students to a group from a CSV file.

    Required column: email
    A row whose email matches an existing student is added to the group.
    A row whose email is not found creates a new student account — this
    requires first_name, last_name, password and year_group columns
    (country is optional and falls back to the student's stored country).
    """
    oid = _oid(group_id)
    group = await db.groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files are supported")

    raw_bytes = await file.read()
    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File encoding must be UTF-8")

    reader = csv.DictReader(io.StringIO(decoded))
    fieldnames = {(name or "").strip().lower() for name in (reader.fieldnames or [])}
    if "email" not in fieldnames:
        raise HTTPException(status_code=400, detail="CSV must contain an 'email' column")

    rows = list(reader)
    if not rows:
        raise HTTPException(status_code=400, detail="CSV has no data rows")
    if len(rows) > 200:
        raise HTTPException(status_code=400, detail="CSV exceeds max of 200 rows per upload")

    def cell(row: dict, key: str) -> str:
        for k, v in row.items():
            if (k or "").strip().lower() == key:
                return (v or "").strip()
        return ""

    matched_ids: list[str] = []
    created_ids: list[str] = []
    row_errors: list[dict] = []

    for i, row in enumerate(rows, start=2):
        email = cell(row, "email").lower()
        if not email:
            row_errors.append({"row": i, "error": "Missing email"})
            continue

        student = await db.users.find_one({"email": email, "role": "student"})
        if student:
            matched_ids.append(student["student_id"])
            continue

        first_name = cell(row, "first_name")
        last_name = cell(row, "last_name")
        password = cell(row, "password")
        year_group = cell(row, "year_group")
        country_raw = cell(row, "country")

        if not (first_name and last_name and password and year_group):
            row_errors.append({
                "row": i,
                "error": (
                    "Email not found and cannot create student — "
                    "first_name, last_name, password and year_group are required"
                ),
            })
            continue

        country = normalize_country(country_raw) if country_raw else None
        if country_raw and not country:
            row_errors.append({"row": i, "error": f"Unknown country '{country_raw}'"})
            continue

        # Same rules as every other way an account is created.
        try:
            normalized_year = normalize_school_level(country, year_group)
            first_name = validate_person_name(first_name, "First name")
            last_name = validate_person_name(last_name, "Last name")
            validate_new_password(password)
        except ValueError as exc:
            row_errors.append({"row": i, "error": str(exc)})
            continue

        student_id = str(uuid4())
        full_name = f"{first_name} {last_name}".strip()
        try:
            await db.users.insert_one({
                "student_id": student_id,
                "first_name": first_name,
                "last_name": last_name,
                "name": full_name,
                "legal_name": full_name,
                "email": email,
                "password": await asyncio.to_thread(hash_password, password),
                "role": "student",
                "student_type": "solo",
                "year_group": normalized_year,
                "level": extract_level(normalized_year),
                "organization_id": None,
                "organization_name": None,
                "country": country,
                "status": "active",
                "is_verified": True,
                "created_at": datetime.utcnow(),
            })
        except DuplicateKeyError:
            row_errors.append({"row": i, "error": "A user with this email already exists"})
            continue
        created_ids.append(student_id)

    combined = list(dict.fromkeys(group.get("student_ids", []) + matched_ids + created_ids))
    await db.groups.update_one(
        {"_id": oid},
        {"$set": {"student_ids": combined, "updated_at": datetime.utcnow().isoformat()}},
    )

    group = await db.groups.find_one({"_id": oid})
    return {
        "message": (
            f"{len(matched_ids)} matched, {len(created_ids)} created, "
            f"{len(row_errors)} rows skipped"
        ),
        "matched_count": len(matched_ids),
        "created_count": len(created_ids),
        "row_errors": row_errors,
        "group": await _serialize_group(group),
    }
