"""
Admin candidate (student) management — the admin portal's Candidates tab.

  GET    /admin/candidates                    list (search, group, status, paging)
  POST   /admin/candidates                    add one candidate
  GET    /admin/candidates/{id}               full record + exam stats
  PUT    /admin/candidates/{id}               edit (every field optional)
  GET    /admin/candidates/{id}/history       every exam they have taken
  GET    /admin/candidates/{id}/performance   averages, best / latest, trend vs the cohort
  POST   /admin/candidates/{id}/status        active | inactive
  POST   /admin/candidates/{id}/send-credentials   new password, emailed
  POST   /admin/candidates/{id}/clear-history      remove their exam results
  DELETE /admin/candidates/{id}               delete (refused once they have results)

`{id}` is the candidate's `student_id`. A candidate is a `users` document with
role "student"; "inactive" is stored as status "suspended", which is what the
rest of the platform already treats as unable to sign in. Group membership is
kept where it already lives: `groups.student_ids`.

A candidate needs an email, a username, or both. Without an email there is no
verification step and nobody to email, which is how schools add young children.
"""

import asyncio
import logging
import re
from datetime import date, datetime
from typing import Literal, Optional

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.core.email import _shell, send_email
from app.core.schooling import LEVEL_NAMES, extract_level, normalize_country, normalize_school_level, schooling_options
from app.core.security import get_current_admin, hash_password, verify_password
from app.database.mongodb import db
from app.models.user import validate_new_password, validate_person_name
from app.services.student_credentials import remember_password, saved_password
from app.services.student_accounts import create_pending_student, generate_password, official_name
from app.services.student_credentials import delete_credentials, set_password

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/candidates",
    tags=["Admin Candidates"],
    dependencies=[Depends(get_current_admin)],
)

_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{2,39}$")
MAX_GROUPS = 20


# ── Schemas ───────────────────────────────────────────────────────────────────

class CandidateFields(BaseModel):
    """Optional details shared by create and edit."""
    phone: Optional[str] = Field(default=None, max_length=30)
    year_group: Optional[str] = Field(default=None, max_length=60)
    # Decides which quizzes the candidate is given (Novas, Cadets, …).
    level: Optional[str] = Field(default=None, max_length=30)
    country: Optional[str] = Field(default=None, max_length=80)
    state: Optional[str] = Field(default=None, max_length=80)
    city: Optional[str] = Field(default=None, max_length=80)
    school: Optional[str] = Field(default=None, max_length=120)
    parent_name: Optional[str] = Field(default=None, max_length=80)
    date_of_birth: Optional[date] = None
    reference_id: Optional[str] = Field(default=None, max_length=60)
    unique_id_type: Optional[str] = Field(default=None, max_length=40)
    unique_id: Optional[str] = Field(default=None, max_length=60)
    result_recipient_email: Optional[EmailStr] = None
    special_needs: Optional[bool] = None
    group_ids: Optional[list[str]] = Field(default=None, max_length=MAX_GROUPS)


class CandidateCreate(CandidateFields):
    first_name: str
    last_name: str
    email: Optional[EmailStr] = None
    username: Optional[str] = None
    password: str
    active: bool = True
    send_credentials: bool = False

    _first = field_validator("first_name")(lambda cls, v: validate_person_name(v, "First name"))
    _last = field_validator("last_name")(lambda cls, v: validate_person_name(v, "Last name"))
    _pw = field_validator("password")(validate_new_password)

    @field_validator("username")
    @classmethod
    def _username(cls, v):
        return _clean_username(v)

    @model_validator(mode="after")
    def _needs_a_login(self):
        if not self.email and not self.username:
            raise ValueError("Enter an email or a username so the candidate can sign in.")
        return self


class CandidateUpdate(CandidateFields):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    username: Optional[str] = None
    password: Optional[str] = None
    # Distinguishes "leave the email alone" (omitted) from "remove it" (clear_email).
    clear_email: bool = False
    clear_username: bool = False

    @field_validator("first_name")
    @classmethod
    def _first(cls, v):
        return validate_person_name(v, "First name") if v is not None else v

    @field_validator("last_name")
    @classmethod
    def _last(cls, v):
        return validate_person_name(v, "Last name") if v is not None else v

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return validate_new_password(v) if v else None

    @field_validator("username")
    @classmethod
    def _username(cls, v):
        return _clean_username(v)


class StatusIn(BaseModel):
    status: Literal["active", "inactive"]


def _clean_username(v: Optional[str]) -> Optional[str]:
    v = (v or "").strip().lower()
    if not v:
        return None
    if not _USERNAME.match(v):
        raise ValueError("Username must be 3–40 characters: letters, numbers, dots, dashes or underscores.")
    return v


# ── Helpers ───────────────────────────────────────────────────────────────────

_EXTRAS = (
    "school", "parent_name", "reference_id", "unique_id_type", "unique_id",
    "result_recipient_email", "special_needs",
)


def _iso(value) -> Optional[str]:
    return value.isoformat() + "Z" if isinstance(value, datetime) else value


async def _student_or_404(student_id: str) -> dict:
    student = await db.users.find_one({"student_id": student_id, "role": "student"})
    if not student:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return student


async def _group_map(student_ids: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if not student_ids:
        return out
    async for g in db.groups.find({"student_ids": {"$in": student_ids}}, {"name": 1, "student_ids": 1}):
        for sid in g.get("student_ids", []):
            if sid in student_ids:
                out.setdefault(sid, []).append({"id": str(g["_id"]), "name": g["name"]})
    return out


def _serialize(u: dict, groups: list[dict]) -> dict:
    return {
        "id": u["student_id"],
        "first_name": u.get("first_name"),
        "last_name": u.get("last_name"),
        "name": official_name(u),
        "email": u.get("email"),
        "username": u.get("username"),
        "phone": u.get("phone") or u.get("phone_number"),
        "groups": groups,
        "status": "inactive" if u.get("status") == "suspended" else "active",
        "year_group": u.get("year_group"),
        "level": u.get("level"),
        "country": u.get("country"),
        "state": u.get("state"),
        "city": u.get("city"),
        "school": u.get("school"),
        "parent_name": u.get("parent_name"),
        "date_of_birth": u.get("date_of_birth"),
        "reference_id": u.get("reference_id"),
        "unique_id_type": u.get("unique_id_type"),
        "unique_id": u.get("unique_id"),
        "result_recipient_email": u.get("result_recipient_email"),
        "special_needs": bool(u.get("special_needs")),
        "student_type": u.get("student_type", "solo"),
        "organization_name": u.get("organization_name"),
        "created_at": _iso(u.get("created_at")),
    }


async def _valid_group_oids(group_ids: list[str]) -> list[ObjectId]:
    oids = []
    for gid in dict.fromkeys(group_ids):
        if not ObjectId.is_valid(gid):
            raise HTTPException(status_code=400, detail="Invalid group")
        oids.append(ObjectId(gid))
    if oids and await db.groups.count_documents({"_id": {"$in": oids}}) != len(oids):
        raise HTTPException(status_code=400, detail="One of the selected groups no longer exists")
    return oids


async def _set_groups(student_id: str, group_ids: list[str]) -> None:
    """Make the candidate a member of exactly these groups."""
    oids = await _valid_group_oids(group_ids)
    await db.groups.update_many(
        {"student_ids": student_id, "_id": {"$nin": oids}}, {"$pull": {"student_ids": student_id}}
    )
    if oids:
        await db.groups.update_many({"_id": {"$in": oids}}, {"$addToSet": {"student_ids": student_id}})


def _schooling(country: Optional[str], year_group: Optional[str], level: Optional[str] = None) -> dict:
    """country / year_group / level fields, validated like the student profile is.

    The level name is what decides a candidate's quizzes. It is stored on its
    own and also appended to the year group ("Year 5 (Voyagers)") the way the
    registration page does, so both ways of reading it agree.
    """
    out: dict = {}
    norm_country = None
    if country:
        norm_country = normalize_country(country)
        if not norm_country:
            raise HTTPException(status_code=400, detail="Unknown country.")
        out["country"] = norm_country
    if level:
        match = next((n for n in LEVEL_NAMES if n.lower() == level.strip().lower()), None)
        if not match:
            raise HTTPException(status_code=400, detail="Unknown level.")
        level = match
    if year_group:
        yg_in = re.sub(r"\s*\(.*\)\s*$", "", year_group) if level else year_group
        try:
            yg = normalize_school_level(norm_country, yg_in)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if level:
            yg = f"{yg} ({level})"
        out["year_group"] = yg
        out["level"] = level or extract_level(yg)
    elif level:
        out["level"] = level
    return out


def _extras(payload: CandidateFields) -> dict:
    data = payload.model_dump(exclude_unset=True)
    out = {k: (v.strip() or None if isinstance(v, str) else v) for k, v in data.items() if k in _EXTRAS}
    if "date_of_birth" in data:
        out["date_of_birth"] = data["date_of_birth"].isoformat() if data["date_of_birth"] else None
    if "phone" in data:
        out["phone"] = (data["phone"] or "").strip() or None
    for k in ("state", "city"):
        if k in data:
            out[k] = (data[k] or "").strip() or None
    if "result_recipient_email" in out and out["result_recipient_email"]:
        out["result_recipient_email"] = str(out["result_recipient_email"]).lower()
    return out


def _credentials_email(name: str, login: str, password: str) -> tuple[str, str]:
    inner = f"""
        <p>Hi <strong>{name}</strong>,</p>
        <p>Your candidate account is ready. Sign in with:</p>
        <p style="background:#fff; border:1px solid #e2e2ea; border-radius:8px; padding:12px 16px;">
          <strong>Login:</strong> {login}<br><strong>Password:</strong> {password}
        </p>
        <p><a href="{settings.CANDIDATE_URL.rstrip("/")}/candidate/login" style="color:#7B2FBE;">Sign in</a> and change your password from My Account.</p>
    """
    return "Your sign-in details", _shell(
        "Your sign-in details", inner,
        why="You are receiving this because an administrator created an account for this address.",
    )


async def _email_credentials(student: dict, password: str, *, raise_errors: bool = False) -> None:
    email = student.get("email")
    if not email:
        return
    from html import escape

    subject, html = _credentials_email(escape(student.get("name") or "there"), escape(email), escape(password))
    try:
        await asyncio.to_thread(send_email, email, subject, html)
    except Exception:  # noqa: BLE001 - when creating, the account exists either way
        logger.exception("Could not email sign-in details to %s", email)
        if raise_errors:
            raise


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/meta")
async def meta():
    """Choices for the add / edit form."""
    return {"countries": schooling_options(), "levels": LEVEL_NAMES}


@router.get("")
async def list_candidates(
    search: Optional[str] = Query(None, max_length=100),
    group_id: Optional[str] = None,
    status: Optional[Literal["active", "inactive"]] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=200),
):
    query: dict = {"role": "student"}
    if status == "inactive":
        query["status"] = "suspended"
    elif status == "active":
        query["status"] = {"$ne": "suspended"}
    if group_id:
        if not ObjectId.is_valid(group_id):
            raise HTTPException(status_code=400, detail="Invalid group")
        group = await db.groups.find_one({"_id": ObjectId(group_id)}, {"student_ids": 1})
        query["student_id"] = {"$in": (group or {}).get("student_ids", [])}
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"name": rx}, {"legal_name": rx}, {"email": rx}, {"username": rx},
                        {"student_id": rx}, {"reference_id": rx}]

    total = await db.users.count_documents(query)
    users = await db.users.find(query).sort("_id", -1).skip(skip).limit(limit).to_list(limit)
    ids = [u["student_id"] for u in users]
    groups = await _group_map(ids)
    counts: dict[str, int] = {}
    if ids:
        async for row in db.submissions.aggregate([
            {"$match": {"student_id": {"$in": ids}}},
            {"$group": {"_id": "$student_id", "n": {"$sum": 1}}},
        ]):
            counts[row["_id"]] = row["n"]
    items = []
    for u in users:
        item = _serialize(u, groups.get(u["student_id"], []))
        item["exams_taken"] = counts.get(u["student_id"], 0)
        items.append(item)
    return {
        "items": items,
        "total": total,
        "skip": skip,
        "limit": limit,
    }


@router.post("", status_code=201)
async def create_candidate(payload: CandidateCreate, background: BackgroundTasks):
    email = str(payload.email).strip().lower() if payload.email else None
    if email and await db.users.find_one({"email": email}, {"_id": 1}):
        raise HTTPException(status_code=400, detail="A user with this email already exists")
    if payload.username and await db.users.find_one({"username": payload.username}, {"_id": 1}):
        raise HTTPException(status_code=400, detail="That username is already taken")

    schooling = _schooling(payload.country, payload.year_group, payload.level)
    group_oids = await _valid_group_oids(payload.group_ids or [])

    doc = await create_pending_student(
        first_name=payload.first_name,
        last_name=payload.last_name,
        email=email,
        password=payload.password,
        username=payload.username,
        year_group=schooling.get("year_group"),
        country=schooling.get("country"),
        state=(payload.state or "").strip() or None,
        city=(payload.city or "").strip() or None,
        phone=(payload.phone or "").strip() or None,
        send_email=False,
        require_verification=False,   # added by an admin: active and verified at once
        licensed=True,
    )

    if payload.password:
        await remember_password(doc["student_id"], payload.username, payload.password)
    extras = _extras(payload)
    # Candidates an admin adds sit the exams the admin assigns: no payment, no self-booking.
    extras["admin_managed"] = True
    if schooling.get("level") and not doc.get("level"):
        extras["level"] = schooling["level"]
    if not payload.active:
        extras["status"] = "suspended"
    if extras:
        await db.users.update_one({"_id": doc["_id"]}, {"$set": extras})
        doc.update(extras)
    if group_oids:
        await _set_groups(doc["student_id"], [str(o) for o in group_oids])

    if payload.send_credentials and email:
        background.add_task(_email_credentials, doc, payload.password)

    groups = (await _group_map([doc["student_id"]])).get(doc["student_id"], [])
    return _serialize(doc, groups)


@router.get("/{student_id}")
async def get_candidate(student_id: str):
    u = await _student_or_404(student_id)
    stats = await db.submissions.aggregate([
        {"$match": {"student_id": student_id}},
        {"$group": {"_id": None, "n": {"$sum": 1}, "avg": {"$avg": "$percentage"}}},
    ]).to_list(1)
    out = _serialize(u, (await _group_map([student_id])).get(student_id, []))
    out["exams_taken"] = stats[0]["n"] if stats else 0
    out["average_percentage"] = round(stats[0]["avg"], 1) if stats and stats[0]["avg"] is not None else None
    return out


@router.put("/{student_id}")
async def update_candidate(student_id: str, payload: CandidateUpdate):
    u = await _student_or_404(student_id)
    sent = payload.model_dump(exclude_unset=True)
    updates: dict = {}

    first = payload.first_name if payload.first_name is not None else u.get("first_name") or ""
    last = payload.last_name if payload.last_name is not None else u.get("last_name") or ""
    if payload.first_name is not None or payload.last_name is not None:
        full = f"{first} {last}".strip()
        updates.update(first_name=first, last_name=last, name=full)
        # Staff edits change the official name too (a student's own edit never does).
        updates["legal_name"] = full

    email = u.get("email")
    if payload.clear_email:
        email = None
    elif payload.email is not None:
        email = str(payload.email).strip().lower()
    username = u.get("username")
    if payload.clear_username:
        username = None
    elif payload.username:
        username = payload.username
    if not email and not username:
        raise HTTPException(status_code=400, detail="A candidate needs an email or a username to sign in.")
    if email != u.get("email"):
        if email and await db.users.find_one({"email": email, "student_id": {"$ne": student_id}}, {"_id": 1}):
            raise HTTPException(status_code=400, detail="Another user already has this email")
        updates["email"] = email
    if username != u.get("username"):
        if username and await db.users.find_one({"username": username, "student_id": {"$ne": student_id}}, {"_id": 1}):
            raise HTTPException(status_code=400, detail="That username is already taken")
        updates["username"] = username

    if payload.password:
        updates["password"] = await asyncio.to_thread(hash_password, payload.password)
        await remember_password(student_id, username, payload.password)
    if {"country", "year_group", "level"} & sent.keys():
        updates.update(_schooling(
            payload.country or u.get("country"),
            # A level change alone also rewrites the level shown in the existing year group.
            payload.year_group if "year_group" in sent else (u.get("year_group") if "level" in sent else None),
            payload.level if "level" in sent else None,
        ))
    updates.update(_extras(payload))

    if updates:
        updates["updated_at"] = datetime.utcnow()
        try:
            await db.users.update_one({"student_id": student_id}, {"$set": updates})
        except DuplicateKeyError:
            raise HTTPException(status_code=400, detail="That email or username is already in use")
        if payload.password and u.get("organization_id") and u.get("username"):
            await set_password(u["organization_id"], {**u, **updates}, payload.password)
    if payload.group_ids is not None:
        await _set_groups(student_id, payload.group_ids)

    return await get_candidate(student_id)


# ── Exam history & performance ────────────────────────────────────────────────

def _seconds(value) -> Optional[int]:
    return int(value) if isinstance(value, (int, float)) else None


async def _results_for(student_id: str) -> list[dict]:
    """The candidate's submissions, oldest first, with quiz size, rank and cohort average attached."""
    subs = await db.submissions.find({"student_id": student_id}).sort("submitted_at", 1).to_list(1000)
    quiz_ids = list({s["quiz_id"] for s in subs if s.get("quiz_id")})
    quizzes: dict[str, dict] = {}
    oids = [ObjectId(q) for q in quiz_ids if ObjectId.is_valid(q)]
    if oids:
        async for q in db.quizzes.find({"_id": {"$in": oids}}, {"title": 1, "questions": 1}):
            qs = q.get("questions") or []
            quizzes[str(q["_id"])] = {
                "title": q.get("title"),
                "questions": len(qs),
                "total_marks": sum((x.get("marks", 1) or 0) for x in qs),
            }
    ranks: dict[str, int] = {}
    cohort: dict[str, float] = {}
    if quiz_ids:
        async for r in db.rankings.find(
            {"quiz_id": {"$in": quiz_ids}, "student_id": student_id, "scope_type": "global"},
            {"quiz_id": 1, "position": 1},
        ):
            ranks[r["quiz_id"]] = r.get("position")
        async for row in db.submissions.aggregate([
            {"$match": {"quiz_id": {"$in": quiz_ids}}},
            {"$group": {"_id": "$quiz_id", "avg": {"$avg": "$percentage"}}},
        ]):
            cohort[row["_id"]] = round(row["avg"], 1) if row["avg"] is not None else None

    out = []
    for s in subs:
        qid = s.get("quiz_id")
        info = quizzes.get(qid, {})
        out.append({
            "id": str(s["_id"]),
            "quiz_id": qid,
            "quiz_title": s.get("quiz_title") or info.get("title") or "Deleted exam",
            "submitted_at": _iso(s.get("submitted_at")),
            "score": s.get("score"),
            "percentage": s.get("percentage"),
            "total_marks": info.get("total_marks"),
            "questions": info.get("questions"),
            "time_taken": _seconds(s.get("time_taken")),
            "warnings": s.get("warnings", 0) or 0,
            "rank": ranks.get(qid),
            "cohort_average": cohort.get(qid),
        })
    return out


@router.get("/{student_id}/history")
async def candidate_history(student_id: str):
    """Every exam this candidate has taken, newest first (admins see all scores)."""
    u = await _student_or_404(student_id)
    rows = await _results_for(student_id)
    rows.reverse()
    return {"candidate": {"id": student_id, "name": official_name(u)}, "items": rows}


@router.get("/{student_id}/performance")
async def candidate_performance(student_id: str):
    u = await _student_or_404(student_id)
    rows = await _results_for(student_id)
    scored = [r for r in rows if isinstance(r["percentage"], (int, float))]
    times = [r["time_taken"] for r in rows if r["time_taken"]]

    def brief(r):
        if not r:
            return None
        return {"quiz_title": r["quiz_title"], "percentage": r["percentage"], "submitted_at": r["submitted_at"]}

    return {
        "candidate": {"id": student_id, "name": official_name(u), "level": u.get("level"), "year_group": u.get("year_group")},
        "exams_taken": len(rows),
        "average_percentage": round(sum(r["percentage"] for r in scored) / len(scored), 1) if scored else None,
        "best": brief(max(scored, key=lambda r: r["percentage"])) if scored else None,
        "lowest": brief(min(scored, key=lambda r: r["percentage"])) if scored else None,
        "latest": brief(rows[-1]) if rows else None,
        "average_time_seconds": round(sum(times) / len(times)) if times else None,
        "total_warnings": sum(r["warnings"] for r in rows),
        # Oldest first, ready to plot: their score next to everyone's average for that exam.
        "results": rows,
    }


@router.post("/{student_id}/status")
async def set_status(student_id: str, payload: StatusIn):
    await _student_or_404(student_id)
    await db.users.update_one(
        {"student_id": student_id},
        {"$set": {"status": "suspended" if payload.status == "inactive" else "active"}},
    )
    return {"id": student_id, "status": payload.status}


class SendCredentials(BaseModel):
    # The password to set and email. Left empty, a random one is generated. (Passwords are stored
    # hashed, so the candidate's current one can't be looked up and re-sent.)
    password: Optional[str] = None

    @field_validator("password")
    @classmethod
    def _check(cls, v: Optional[str]) -> Optional[str]:
        v = (v or "").strip()
        return validate_new_password(v) if v else None


@router.post("/{student_id}/send-credentials")
async def send_credentials(student_id: str, payload: Optional[SendCredentials] = None):
    """Emails the candidate's sign-in details.

    * A password typed by the admin is set on the account and sent.
    * Otherwise the candidate's real password is sent, if the system kept it (passwords an admin
      set are kept, see student_credentials.remember_password) and it still matches the account.
    * Only when neither exists (e.g. a candidate made before passwords were kept) is a new random
      password created, and the response says so.
    """
    u = await _student_or_404(student_id)
    if not u.get("email"):
        raise HTTPException(status_code=400, detail="This candidate has no email address to send to")
    typed = payload.password if payload else None
    old_hash = u.get("password")

    password, changed, how = typed, bool(typed), "set"
    if not password:
        kept = await saved_password(student_id)
        # The kept copy is only trusted while it still opens the account.
        if kept and old_hash and await asyncio.to_thread(verify_password, kept, old_hash):
            password, changed, how = kept, False, "current"
    if not password:
        password, changed, how = generate_password(), True, "new"

    new_hash = old_hash
    if changed:
        new_hash = await asyncio.to_thread(hash_password, password)
        # The emailed password must be the one that works.
        if not await asyncio.to_thread(verify_password, password, new_hash):
            raise HTTPException(status_code=500, detail="Could not create the password. Please try again.")
        await db.users.update_one({"student_id": student_id}, {"$set": {"password": new_hash, "updated_at": datetime.utcnow()}})
    try:
        await _email_credentials(u, password, raise_errors=True)
    except Exception:
        if changed:   # don't leave a changed password behind an email that never arrived
            await db.users.update_one({"student_id": student_id}, {"$set": {"password": old_hash}})
        raise HTTPException(
            status_code=502,
            detail="The email could not be sent" + (", so the password was NOT changed" if changed else "") + ". Check the email settings and try again.",
        )
    await remember_password(student_id, u.get("username"), password)
    message = {
        "current": f"Sign-in details with the candidate's current password sent to {u['email']}.",
        "set": f"Sign-in details sent to {u['email']} with the password you entered.",
        "new": (
            f"This candidate's password was not saved before, so a NEW password was created and sent to {u['email']}. "
            "Use the newest email."
        ),
    }[how]
    return {"message": message, "password_changed": changed}


@router.post("/{student_id}/clear-history")
async def clear_history(student_id: str):
    await _student_or_404(student_id)
    subs = await db.submissions.delete_many({"student_id": student_id})
    attempts = await db.quiz_attempts.delete_many({"student_id": student_id})
    await db.rankings.delete_many({"student_id": student_id})
    return {"message": "Exam history cleared", "results_removed": subs.deleted_count, "attempts_removed": attempts.deleted_count}


@router.delete("/{student_id}")
async def delete_candidate(student_id: str):
    await _student_or_404(student_id)
    if await db.submissions.find_one({"student_id": student_id}, {"_id": 1}):
        raise HTTPException(
            status_code=409,
            detail="This candidate has exam results and can't be deleted. Make them inactive, or clear their exam history first.",
        )
    await db.users.delete_one({"student_id": student_id, "role": "student"})
    await db.quiz_attempts.delete_many({"student_id": student_id})
    await delete_credentials([student_id])
    await db.groups.update_many({}, {"$pull": {"student_ids": student_id}})
    await db.quiz_assignments.update_many({"target_type": "individual"}, {"$pull": {"target_ids": student_id}})
    return {"message": "Candidate deleted"}
