import asyncio
from datetime import datetime
from io import BytesIO, StringIO
import csv

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.core.config import settings
from app.core.downloads import content_disposition, pdf_text, strip_sensitive
from app.core.email import send_student_welcome_email, send_quiz_schedule_email
from app.core.security import get_current_org, hash_password
from app.database.mongodb import db
from app.models.organization import OrgStudentCreate, OrgStudentUpdate, OrgQuizSchedule, LicenceChange
from app.services.scoring import is_correct_answer
from app.services.student_accounts import (
    create_pending_student, generate_password, generate_username, official_name,
)
from app.services.results_visibility import results_visible
from app.services.email_prefs import should_send, unsubscribe_url
from app.services.quiz_schedule import (
    org_students_by_quiz, org_students_for_quiz, parse_utc, utc_iso,
)

# PDF / Excel imports (already used in student.py)
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from openpyxl import Workbook

router = APIRouter(
    prefix="/organization",
    tags=["Organization Dashboard"]
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _org_id_from_token(org: dict) -> str:
    """Extract and return the organization_id string from the JWT payload."""
    return org["organization_id"]


async def _assert_student_belongs_to_org(student_id: str, org_id: str):
    """Raise 403 if the student does not belong to this organization."""
    student = await db.users.find_one(
        {"student_id": student_id, "organization_id": org_id}
    )
    if not student:
        raise HTTPException(
            status_code=403,
            detail="Access denied: student does not belong to your organization"
        )
    return student


def _serialize(doc: dict) -> dict:
    doc["_id"] = str(doc["_id"])
    return doc


# A student "holds a licence" unless licensed is explicitly False. Students
# created before licences were assignable have no `licensed` field and are
# grandfathered in as licensed.
_LICENSED_FILTER = {"licensed": {"$ne": False}}


async def _seat_status(org_id: str) -> dict:
    org = await db.organizations.find_one({"_id": ObjectId(org_id)})
    seats_total = int((org or {}).get("seats_total", 0) or 0)
    base = {"role": "student", "organization_id": org_id, "status": {"$ne": "deleted"}}
    seats_used = await db.users.count_documents({**base, **_LICENSED_FILTER})
    unlicensed = await db.users.count_documents({**base, "licensed": False})
    return {
        "seats_total": seats_total,
        "seats_used": seats_used,
        "seats_available": max(0, seats_total - seats_used),
        "over_allocated": max(0, seats_used - seats_total),
        "unlicensed": unlicensed,
    }


async def _quiz_visibility_map(quiz_ids) -> dict:
    """
    Maps each quiz_id → {"visible": bool, "release_at": str|None}.
    Organizations never see results for a quiz an admin has not released.
    """
    out: dict = {}
    for qid in set(quiz_ids):
        quiz = (
            await db.quizzes.find_one(
                {"_id": ObjectId(qid)},
                {"results_released": 1, "results_release_at": 1,
                 "results_audience": 1, "title": 1},
            )
            if ObjectId.is_valid(str(qid))
            else None
        )
        out[qid] = {
            "visible": results_visible(quiz, "organization"),
            "release_at": quiz.get("results_release_at") if quiz else None,
            "title": quiz.get("title") if quiz else None,
        }
    return out


def _count_correct_wrong(answers: list, questions: list):
    question_map = {q["id"]: q for q in questions}
    correct = wrong = 0
    for ans in answers:
        q = question_map.get(ans.get("question_id"))
        if not q:
            continue
        if is_correct_answer(ans, q):
            correct += 1
        else:
            wrong += 1
    return correct, wrong


# ─── Dashboard Summary ────────────────────────────────────────────────────────

@router.get("/dashboard")
async def org_dashboard(org: dict = Depends(get_current_org)):
    """
    Returns high-level stats for the organization:
    total students, total attempts, average score, top 3 performers.
    """
    org_id = _org_id_from_token(org)

    # All students in this org
    students = await db.users.find(
        {"role": "student", "organization_id": org_id}
    ).to_list(length=None)

    student_ids = [s["student_id"] for s in students]
    total_students = len(students)

    # All submissions from org students
    submissions = await db.submissions.find(
        {"student_id": {"$in": student_ids}}
    ).to_list(length=None)

    total_attempts = len(submissions)

    # Score-bearing stats only count quizzes whose results the admin has released.
    vis_map = await _quiz_visibility_map(s.get("quiz_id") for s in submissions)
    visible_subs = [s for s in submissions if vis_map.get(s.get("quiz_id"), {}).get("visible")]

    avg_score = (
        round(sum(s.get("score", 0) for s in visible_subs) / len(visible_subs), 2)
        if visible_subs else 0
    )

    # Top 3 performers — aggregate score per student (released quizzes only)
    score_map: dict[str, float] = {}
    for sub in visible_subs:
        sid = sub["student_id"]
        score_map[sid] = score_map.get(sid, 0) + sub.get("score", 0)

    top_ids = sorted(score_map, key=lambda k: score_map[k], reverse=True)[:3]
    top_students = []
    for sid in top_ids:
        student = next((s for s in students if s["student_id"] == sid), None)
        if student:
            top_students.append({
                "student_id": sid,
                "name": official_name(student),
                "email": student.get("email"),
                "year_group": student.get("year_group"),
                "total_score": score_map[sid]
            })

    pending_results = sorted(
        {
            (v["title"] or qid, v["release_at"])
            for qid, v in vis_map.items()
            if not v["visible"]
        }
    )

    # Quizzes the admin assigned to this whole organization that still need a
    # start window before the org's students can see them.
    from app.services.quiz_schedule import org_scheduled_quiz_ids
    org_assigned_quiz_ids = await db.quiz_assignments.distinct(
        "quiz_id", {"target_type": "organization", "target_ids": org_id}
    )
    released = await org_scheduled_quiz_ids(org_id)
    pending_schedules = []
    for qid in org_assigned_quiz_ids:
        if qid in released or not ObjectId.is_valid(qid):
            continue
        q = await db.quizzes.find_one({"_id": ObjectId(qid)}, {"title": 1})
        if q:
            pending_schedules.append({"quiz_id": qid, "quiz_title": q.get("title")})

    org_doc = await db.organizations.find_one({"_id": ObjectId(org_id)}, {"code": 1, "name": 1}) if ObjectId.is_valid(org_id) else None

    return {
        "organization_id": org_id,
        "organization_code": (org_doc or {}).get("code"),
        "organization_name": org.get("organization_name") or (org_doc or {}).get("name"),
        "total_students": total_students,
        "total_attempts": total_attempts,
        "average_score": avg_score,
        "top_performers": top_students,
        "pending_results": [
            {"quiz_title": t, "release_at": r} for (t, r) in pending_results
        ],
        "pending_schedules": pending_schedules,
    }


# ─── Students ─────────────────────────────────────────────────────────────────

@router.get("/students")
async def org_students(
    year_group: str = Query(None, description="Filter by year group"),
    status: str = Query(None, description="Filter by status: active | suspended"),
    org: dict = Depends(get_current_org)
):
    """List all students belonging to this organization."""
    org_id = _org_id_from_token(org)

    query: dict = {"role": "student", "organization_id": org_id}
    if year_group:
        query["year_group"] = year_group
    if status:
        query["status"] = status

    students = []
    async for student in db.users.find(query):
        student = strip_sensitive(_serialize(student))
        # Show the name captured at registration, not a portal display-name edit.
        student["name"] = official_name(student)
        # Normalise the licence flag so the client always gets a boolean
        # (grandfathered students have no field and count as licensed).
        student["licensed"] = student.get("licensed", True) is not False
        students.append(student)

    return students


@router.post("/students", status_code=201)
async def org_add_student(payload: OrgStudentCreate, org: dict = Depends(get_current_org)):
    """
    Add one student manually. There is no licence gate on adding — the student
    joins the roster *unlicensed* and the coordinator assigns a licence to
    them separately. The student is active immediately (no OTP) and gets a
    welcome email.

    With no email address, the student gets a generated username and password
    instead, returned once in the response for the school to pass on. Nothing
    is emailed to them.
    """
    org_id = _org_id_from_token(org)
    first_name = payload.first_name.strip()
    last_name = payload.last_name.strip()
    email = payload.email.strip().lower() if payload.email else None

    username = None
    password = payload.password
    if email:
        if await db.users.find_one({"email": email}):
            raise HTTPException(status_code=400, detail="A user with this email already exists")
        if not password:
            raise HTTPException(status_code=400, detail="Password is required")
    else:
        username = await generate_username(first_name, last_name)
        password = generate_password()

    doc = await create_pending_student(
        first_name=first_name,
        last_name=last_name,
        email=email,
        username=username,
        password=password,
        year_group=payload.year_group,
        country=payload.country,
        state=payload.state,
        city=payload.city,
        phone=payload.phone,
        phone_number=payload.phone_number,
        organization_id=org_id,
        organization_name=org.get("organization_name"),
        send_email=False,
        require_verification=False,
        licensed=False,
    )

    # Welcome email (in addition to the OTP verification email)
    if email:
        try:
            await asyncio.to_thread(
                send_student_welcome_email,
                email,
                doc["name"],
                org.get("organization_name"),
                f"{settings.FRONTEND_URL}/login",
            )
        except Exception as exc:  # pragma: no cover
            print(f"[EMAIL ERROR] welcome {email}: {exc}")

    seats = await _seat_status(org_id)
    return {
        "message": (
            "Student added. Assign them a licence from the roster to activate quiz access."
            if email else
            "Student added. Give them the username and password below — they can't be shown again."
        ),
        "student_id": doc["student_id"],
        "email": doc["email"],
        "username": doc.get("username"),
        # Only for a student with no email: shown once, never stored in clear.
        "password": None if email else password,
        "name": doc["name"],
        "year_group": doc["year_group"],
        "licensed": False,
        "seats": seats,
    }


# ─── Licences ────────────────────────────────────────────────────────────────
# The coordinator holds a pool of paid licences (seats_total) and hands them
# out to students on the roster. Only a licensed student can open a quiz.

@router.get("/licences")
async def org_licence_status(org: dict = Depends(get_current_org)):
    """Current seat accounting for this organization."""
    return await _seat_status(_org_id_from_token(org))


@router.post("/licences/grant")
async def org_grant_licences(payload: LicenceChange, org: dict = Depends(get_current_org)):
    """Assign a licence to each of the given students, capped at seats_total."""
    org_id = _org_id_from_token(org)
    ids = list(dict.fromkeys(payload.student_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="No students selected")

    # Only students of this org that aren't already licensed count as "new".
    to_grant = [
        s["student_id"]
        async for s in db.users.find(
            {"student_id": {"$in": ids}, "organization_id": org_id,
             "role": "student", "status": {"$ne": "deleted"}, "licensed": False},
            {"student_id": 1},
        )
    ]

    seats = await _seat_status(org_id)
    if seats["seats_used"] + len(to_grant) > seats["seats_total"]:
        short = seats["seats_used"] + len(to_grant) - seats["seats_total"]
        raise HTTPException(
            status_code=402,
            detail={
                "code": "insufficient_licences",
                "message": (
                    f"You have {seats['seats_available']} licence(s) to assign but "
                    f"selected {len(to_grant)}. Buy {short} more, or select fewer students."
                ),
                **seats,
                "needed": short,
            },
        )

    if to_grant:
        await db.users.update_many(
            {"student_id": {"$in": to_grant}, "organization_id": org_id},
            {"$set": {"licensed": True, "updated_at": datetime.utcnow()}},
        )

    return {
        "message": f"{len(to_grant)} licence(s) assigned.",
        "granted": len(to_grant),
        "seats": await _seat_status(org_id),
    }


@router.post("/licences/revoke")
async def org_revoke_licences(payload: LicenceChange, org: dict = Depends(get_current_org)):
    """Take a licence back from each of the given students, freeing the seat."""
    org_id = _org_id_from_token(org)
    ids = list(dict.fromkeys(payload.student_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="No students selected")

    result = await db.users.update_many(
        {"student_id": {"$in": ids}, "organization_id": org_id, "role": "student",
         "licensed": {"$ne": False}},
        {"$set": {"licensed": False, "updated_at": datetime.utcnow()}},
    )

    return {
        "message": f"{result.modified_count} licence(s) freed.",
        "revoked": result.modified_count,
        "seats": await _seat_status(org_id),
    }


@router.put("/students/{student_id}")
async def org_update_student(
    student_id: str,
    payload: OrgStudentUpdate,
    org: dict = Depends(get_current_org),
):
    """Edit any field of a student that belongs to this organization."""
    org_id = _org_id_from_token(org)
    student = await _assert_student_belongs_to_org(student_id, org_id)

    update: dict = {}
    data = payload.model_dump(exclude_unset=True)

    if "email" in data and data["email"]:
        new_email = data["email"].strip().lower()
        if new_email != student.get("email"):
            clash = await db.users.find_one({"email": new_email, "student_id": {"$ne": student_id}})
            if clash:
                raise HTTPException(status_code=400, detail="Another user already uses that email")
            update["email"] = new_email
            # The school vouches for its own pupils' addresses (they're active
            # from the moment they're added, with no code). This used to set
            # status "pending" to force a re-verify at login — but sign-in
            # verification is off, so the pupil was locked out of every quiz
            # for good, licence or not. A username-only pupil who gets an email
            # added is the common case.

    for field in ("year_group", "level", "country", "state", "city", "phone", "phone_number"):
        if field in data:
            update[field] = data[field]

    if data.get("first_name") or data.get("last_name"):
        first = (data.get("first_name") or student.get("first_name") or "").strip()
        last = (data.get("last_name") or student.get("last_name") or "").strip()
        update["first_name"] = first
        update["last_name"] = last
        update["name"] = f"{first} {last}".strip()

    if data.get("password"):
        update["password"] = await asyncio.to_thread(hash_password, data["password"])

    if data.get("status") in ("active", "suspended") and "status" not in update:
        update["status"] = data["status"]

    if not update:
        raise HTTPException(status_code=400, detail="No changes supplied")

    update["updated_at"] = datetime.utcnow()
    await db.users.update_one({"student_id": student_id, "organization_id": org_id}, {"$set": update})

    fresh = await db.users.find_one({"student_id": student_id})
    fresh = strip_sensitive(_serialize(fresh))
    return {"message": "Student updated", "student": fresh}


@router.delete("/students/{student_id}")
async def org_delete_student(student_id: str, org: dict = Depends(get_current_org)):
    """
    Permanently remove a student — but only while they have no quiz results.
    Once a student has submitted a quiz, their record is locked for reporting.
    Frees the licence seat for reuse.
    """
    org_id = _org_id_from_token(org)
    await _assert_student_belongs_to_org(student_id, org_id)

    has_result = await db.submissions.find_one({"student_id": student_id})
    if has_result:
        raise HTTPException(
            status_code=409,
            detail=(
                "This student has quiz results and can no longer be deleted. "
                "You can suspend them instead."
            ),
        )

    await db.users.delete_one({"student_id": student_id, "organization_id": org_id})
    # Clean up traces that only make sense while the student exists
    await db.quiz_attempts.delete_many({"student_id": student_id})
    await db.groups.update_many({}, {"$pull": {"student_ids": student_id}})
    await db.quiz_assignments.update_many(
        {"target_type": "individual"},
        {"$pull": {"target_ids": student_id}},
    )

    seats = await _seat_status(org_id)
    return {"message": "Student deleted", "seats": seats}


# ─── Quiz scheduling ─────────────────────────────────────────────────────────
# An organization can set the date/time window during which its own students
# may take a quiz the admin has assigned to them. Stored in org_quiz_schedules
# and overlaid on the quiz's own access window for that org's students only.

async def _org_student_or_conds(org_id: str) -> list[dict]:
    students = await db.users.find(
        {"role": "student", "organization_id": org_id}
    ).to_list(length=None)
    year_groups = sorted({s.get("year_group") for s in students if s.get("year_group")})
    student_ids = [s["student_id"] for s in students]
    user_ids = [str(s["_id"]) for s in students]

    or_conds: list[dict] = [
        {"target_type": "everyone"},
        {"target_type": "organization", "target_ids": org_id},
    ]
    if year_groups:
        or_conds.append({"target_type": "year_group", "target_ids": {"$in": year_groups}})
    if student_ids or user_ids:
        or_conds.append({"target_type": "individual", "target_ids": {"$in": student_ids + user_ids}})
    group_ids = [
        str(gid) for gid in await db.groups.distinct(
            "_id", {"student_ids": {"$in": student_ids + user_ids}}
        )
    ]
    if group_ids:
        or_conds.append({"target_type": "group", "target_ids": {"$in": group_ids}})
    return or_conds


@router.get("/quiz-schedules")
async def org_list_quiz_schedules(org: dict = Depends(get_current_org)):
    """Quizzes assigned to this org's students, with any org-set schedule."""
    org_id = _org_id_from_token(org)
    or_conds = await _org_student_or_conds(org_id)
    quiz_ids = await db.quiz_assignments.distinct("quiz_id", {"$or": or_conds})

    # Quizzes assigned specifically to this whole org — those are gated: the
    # org's students don't see them until a schedule is saved here.
    org_targeted = set(await db.quiz_assignments.distinct(
        "quiz_id", {"target_type": "organization", "target_ids": org_id}
    ))

    schedules = {
        s["quiz_id"]: s
        async for s in db.org_quiz_schedules.find({"organization_id": org_id})
    }

    quizzes = []
    for qid in quiz_ids:
        if not ObjectId.is_valid(qid):
            continue
        quiz = await db.quizzes.find_one(
            {"_id": ObjectId(qid)},
            {"title": 1, "level": 1, "access_opens": 1, "access_closes": 1,
             "timer_mode": 1, "timer_value": 1},
        )
        if quiz:
            quizzes.append(quiz)

    # A level-specific quiz released to the whole school only reaches that
    # level's students — show the org that before it hits "release".
    reach = await org_students_by_quiz(org_id, quizzes)

    out = []
    for quiz in quizzes:
        qid = str(quiz["_id"])
        sch = schedules.get(qid)
        out.append({
            "quiz_id": qid,
            "quiz_title": quiz.get("title"),
            "quiz_level": quiz.get("level"),
            "eligible_students": len(reach.get(qid, [])),
            "default_opens_at": quiz.get("access_opens"),
            "default_closes_at": quiz.get("access_closes"),
            "scheduled_opens_at": utc_iso(sch.get("opens_at")) if sch else None,
            "is_scheduled": bool(sch),
            # True → students can't see this quiz until the org schedules it.
            "needs_release": qid in org_targeted and not sch,
        })
    out.sort(key=lambda q: (not q.get("needs_release"), not q["is_scheduled"], q["quiz_title"] or ""))
    return out


@router.post("/quiz-schedules")
async def org_set_quiz_schedule(payload: OrgQuizSchedule, org: dict = Depends(get_current_org)):
    """Create/replace this org's access window for a quiz + optionally email students."""
    org_id = _org_id_from_token(org)

    if not ObjectId.is_valid(payload.quiz_id):
        raise HTTPException(status_code=400, detail="Invalid quiz id")
    quiz = await db.quizzes.find_one({"_id": ObjectId(payload.quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    # The quiz must actually be assigned to this org's students
    or_conds = await _org_student_or_conds(org_id)
    assigned = await db.quiz_assignments.find_one({"$or": or_conds, "quiz_id": payload.quiz_id})
    if not assigned:
        raise HTTPException(
            status_code=403,
            detail="This quiz is not assigned to your students.",
        )

    opens = parse_utc(payload.opens_at)
    if not opens:
        raise HTTPException(status_code=400, detail="Invalid start time")

    # The start time must fall inside the admin's window for the quiz.
    q_open = parse_utc(quiz.get("access_opens"))
    q_close = parse_utc(quiz.get("access_closes"))
    if q_open and opens < q_open:
        raise HTTPException(status_code=400, detail="Your start time can't be before the quiz opens.")
    if q_close and opens >= q_close:
        raise HTTPException(status_code=400, detail="Your start time must be before the quiz closes.")

    doc = {
        "organization_id": org_id,
        "quiz_id": payload.quiz_id,
        "opens_at": utc_iso(opens),
        "closes_at": None,
        "updated_at": datetime.utcnow(),
    }
    await db.org_quiz_schedules.update_one(
        {"organization_id": org_id, "quiz_id": payload.quiz_id},
        {"$set": doc, "$setOnInsert": {"created_at": datetime.utcnow()}},
        upsert=True,
    )

    # Only the students this quiz is for — mailing the whole roster told
    # students about quizzes they can't even open.
    recipients = await org_students_for_quiz(quiz, org_id)

    notified = 0
    if payload.notify:
        for s in recipients:
            if not s.get("email"):
                continue
            # A quiz notification is optional mail — honour an opt-out.
            if not await should_send(s["email"], "notifications"):
                continue
            try:
                await asyncio.to_thread(
                    send_quiz_schedule_email,
                    s["email"],
                    s.get("name") or s.get("first_name") or "there",
                    quiz.get("title") or "Quiz",
                    opens,
                    q_close,
                    org.get("organization_name"),
                    payload.timezone,
                    unsubscribe_url(s["email"]),
                )
                notified += 1
            except Exception as exc:  # pragma: no cover
                print(f"[EMAIL ERROR] schedule {s.get('email')}: {exc}")

    return {
        "message": "Quiz schedule saved",
        "quiz_id": payload.quiz_id,
        "opens_at": doc["opens_at"],
        "students_notified": notified,
        "students_matched": len(recipients),
        "quiz_level": quiz.get("level"),
    }


@router.delete("/quiz-schedules/{quiz_id}")
async def org_clear_quiz_schedule(quiz_id: str, org: dict = Depends(get_current_org)):
    org_id = _org_id_from_token(org)
    res = await db.org_quiz_schedules.delete_one(
        {"organization_id": org_id, "quiz_id": quiz_id}
    )
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="No schedule set for this quiz")
    return {"message": "Schedule cleared — the quiz reverts to its default window."}


@router.get("/students/{student_id}")
async def org_student_detail(
    student_id: str,
    org: dict = Depends(get_current_org)
):
    """Get a single student profile — only if they belong to this org."""
    org_id = _org_id_from_token(org)
    student = await _assert_student_belongs_to_org(student_id, org_id)
    student = strip_sensitive(_serialize(student))

    # Attach submission summary
    submissions = await db.submissions.find(
        {"student_id": student_id}
    ).to_list(length=None)

    vis_map = await _quiz_visibility_map(s.get("quiz_id") for s in submissions)
    visible_subs = [s for s in submissions if vis_map.get(s.get("quiz_id"), {}).get("visible")]

    total_score = sum(s.get("score", 0) for s in visible_subs)
    avg_score = round(total_score / len(visible_subs), 2) if visible_subs else 0

    student["total_submissions"] = len(submissions)
    student["total_score"] = total_score
    student["average_score"] = avg_score
    student["pending_results"] = len(submissions) - len(visible_subs)

    return student


# ─── Results ──────────────────────────────────────────────────────────────────

@router.get("/results")
async def org_results(
    quiz_id: str = Query(None, description="Filter by quiz ID"),
    year_group: str = Query(None, description="Filter by year group"),
    org: dict = Depends(get_current_org)
):
    """
    All submission results from this organization's students.
    Optionally filter by quiz or year group.
    """
    org_id = _org_id_from_token(org)

    # Get all matching students
    student_query: dict = {"role": "student", "organization_id": org_id}
    if year_group:
        student_query["year_group"] = year_group

    students = await db.users.find(student_query).to_list(length=None)
    student_map = {s["student_id"]: s for s in students}
    student_ids = list(student_map.keys())

    if not student_ids:
        return []

    # Get submissions
    sub_query: dict = {"student_id": {"$in": student_ids}}
    if quiz_id:
        sub_query["quiz_id"] = quiz_id

    raw_subs = await db.submissions.find(sub_query).to_list(length=None)
    vis_map = await _quiz_visibility_map(s.get("quiz_id") for s in raw_subs)

    results = []
    for sub in raw_subs:
        sub = _serialize(sub)
        student = student_map.get(sub["student_id"], {})
        vis = vis_map.get(sub.get("quiz_id"), {"visible": True, "release_at": None, "title": None})
        visible = vis["visible"]

        results.append({
            "submission_id": sub["_id"],
            "student_id": sub["student_id"],
            "student_name": official_name(student),
            "year_group": student.get("year_group"),
            "quiz_id": sub["quiz_id"],
            "quiz_title": vis.get("title"),
            "score": sub.get("score", 0) if visible else None,
            "percentage": sub.get("percentage", 0) if visible else None,
            "time_taken": sub.get("time_taken", 0),
            "warnings": sub.get("warnings", 0),
            "rank": sub.get("rank") if visible else None,
            "results_pending": not visible,
            "results_release_at": None if visible else vis.get("release_at"),
            "submitted_at": sub.get("submitted_at")
        })

    return results


@router.get("/results/pending")
async def org_pending_results(org: dict = Depends(get_current_org)):
    """
    Quizzes this org's students have submitted to but whose results the admin
    has not released yet. Powers the 'results pending' countdown cards.
    """
    org_id = _org_id_from_token(org)
    students = await db.users.find(
        {"role": "student", "organization_id": org_id}
    ).to_list(length=None)
    student_ids = [s["student_id"] for s in students]
    if not student_ids:
        return []

    attempted = await db.submissions.distinct(
        "quiz_id", {"student_id": {"$in": student_ids}}
    )
    vis_map = await _quiz_visibility_map(attempted)

    pending = []
    for qid, v in vis_map.items():
        if v["visible"]:
            continue
        submitted = await db.submissions.count_documents({
            "student_id": {"$in": student_ids},
            "quiz_id": qid,
        })
        pending.append({
            "quiz_id": qid,
            "quiz_title": v["title"],
            "release_at": v["release_at"],            # None → awaiting manual release
            "scheduled": v["release_at"] is not None,
            "submissions": submitted,
        })

    pending.sort(key=lambda p: (p["release_at"] is None, p["release_at"] or ""))
    return pending


# ─── Rankings ─────────────────────────────────────────────────────────────────

@router.get("/rankings")
async def org_rankings(
    quiz_id: str = Query(None, description="Filter by quiz ID"),
    org: dict = Depends(get_current_org)
):
    """
    Rankings scoped to this organization's students only.
    Sorted by: score DESC → time_taken ASC → submitted_at ASC (tie-breaking).
    """
    org_id = _org_id_from_token(org)

    students = await db.users.find(
        {"role": "student", "organization_id": org_id}
    ).to_list(length=None)

    student_map = {s["student_id"]: s for s in students}
    student_ids = list(student_map.keys())

    if not student_ids:
        return []

    sub_query: dict = {"student_id": {"$in": student_ids}}
    if quiz_id:
        sub_query["quiz_id"] = quiz_id

    submissions = await db.submissions.find(sub_query).to_list(length=None)

    # Drop submissions whose quiz results the admin has not released yet.
    vis_map = await _quiz_visibility_map(s.get("quiz_id") for s in submissions)
    submissions = [
        s for s in submissions
        if vis_map.get(s.get("quiz_id"), {}).get("visible")
    ]

    # Sort: score DESC, time_taken ASC, submitted_at ASC
    submissions.sort(key=lambda s: (
        -s.get("score", 0),
        s.get("time_taken", 0),
        s.get("submitted_at", datetime.max)
    ))

    ranked = []
    for position, sub in enumerate(submissions, start=1):
        student = student_map.get(sub["student_id"], {})
        quiz = await db.quizzes.find_one({"_id": ObjectId(sub["quiz_id"])}) if ObjectId.is_valid(sub.get("quiz_id", "")) else None
        ranked.append({
            "position": position,
            "student_id": sub["student_id"],
            "student_name": official_name(student),
            "year_group": student.get("year_group"),
            "quiz_title": quiz.get("title") if quiz else None,
            "score": sub.get("score", 0),
            "percentage": sub.get("percentage", 0),
            "time_taken": sub.get("time_taken", 0),
            "submitted_at": sub.get("submitted_at")
        })

    return ranked


# ─── Top Performers ───────────────────────────────────────────────────────────

@router.get("/top-performers")
async def org_top_performers(
    limit: int = Query(10, ge=1, le=100, description="Number of top performers to return"),
    quiz_id: str = Query(None, description="Scope to a specific quiz"),
    org: dict = Depends(get_current_org)
):
    """Top N students by total score within this organization."""
    org_id = _org_id_from_token(org)

    students = await db.users.find(
        {"role": "student", "organization_id": org_id}
    ).to_list(length=None)

    student_map = {s["student_id"]: s for s in students}
    student_ids = list(student_map.keys())

    if not student_ids:
        return []

    sub_query: dict = {"student_id": {"$in": student_ids}}
    if quiz_id:
        sub_query["quiz_id"] = quiz_id

    # Restrict to quizzes whose results have been released.
    attempted_quiz_ids = await db.submissions.distinct("quiz_id", sub_query)
    vis_map = await _quiz_visibility_map(attempted_quiz_ids)
    visible_quiz_ids = [q for q in attempted_quiz_ids if vis_map.get(q, {}).get("visible")]
    sub_query["quiz_id"] = {"$in": visible_quiz_ids}

    # Aggregate scores per student
    pipeline = [
        {"$match": sub_query},
        {
            "$group": {
                "_id": "$student_id",
                "total_score": {"$sum": "$score"},
                "avg_percentage": {"$avg": "$percentage"},
                "total_attempts": {"$sum": 1},
                "best_score": {"$max": "$score"},
            }
        },
        {"$sort": {"total_score": -1}},
        {"$limit": limit}
    ]

    performers = []
    async for row in db.submissions.aggregate(pipeline):
        student = student_map.get(row["_id"], {})
        performers.append({
            "student_id": row["_id"],
            "name": official_name(student),
            "email": student.get("email"),
            "year_group": student.get("year_group"),
            "total_score": row["total_score"],
            "avg_percentage": round(row["avg_percentage"], 2),
            "total_attempts": row["total_attempts"],
            "best_score": row["best_score"]
        })

    return performers


# ─── Certificates ─────────────────────────────────────────────────────────────

@router.get("/certificates/{student_id}/{quiz_id}")
async def org_student_certificate(
    student_id: str,
    quiz_id: str,
    org: dict = Depends(get_current_org)
):
    """
    Generate and return a PDF certificate for a student.
    Only allowed if the student belongs to this organization.
    """
    org_id = _org_id_from_token(org)
    student = await _assert_student_belongs_to_org(student_id, org_id)

    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")

    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    if not results_visible(quiz, "organization"):
        raise HTTPException(
            status_code=403,
            detail="Results for this quiz have not been released to organizations yet."
        )

    submission = await db.submissions.find_one(
        {"student_id": student_id, "quiz_id": quiz_id}
    )
    if not submission:
        raise HTTPException(
            status_code=404,
            detail="No submission found for this student and quiz"
        )

    pdf_buffer = _generate_certificate_pdf(student, quiz, submission, org.get("organization_name"))
    filename = f"{student_id}_{quiz.get('title', 'certificate').replace(' ', '_')}_certificate.pdf"

    return StreamingResponse(
        pdf_buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": content_disposition(filename)}
    )


# ─── Export Reports ───────────────────────────────────────────────────────────

@router.get("/reports/export")
async def org_export_report(
    format: str = Query("csv", description="Export format: csv | excel | pdf"),
    quiz_id: str = Query(None, description="Filter by quiz"),
    year_group: str = Query(None, description="Filter by year group"),
    org: dict = Depends(get_current_org)
):
    """Export org-scoped results as CSV, Excel, or PDF."""
    org_id = _org_id_from_token(org)

    student_query: dict = {"role": "student", "organization_id": org_id}
    if year_group:
        student_query["year_group"] = year_group

    students = await db.users.find(student_query).to_list(length=None)
    student_map = {s["student_id"]: s for s in students}
    student_ids = list(student_map.keys())

    if not student_ids:
        raise HTTPException(status_code=404, detail="No students found for this organization")

    sub_query: dict = {"student_id": {"$in": student_ids}}
    if quiz_id:
        sub_query["quiz_id"] = quiz_id

    raw_subs = await db.submissions.find(sub_query).to_list(length=None)
    vis_map = await _quiz_visibility_map(s.get("quiz_id") for s in raw_subs)

    rows = []
    for sub in raw_subs:
        # Skip quizzes whose results the admin has not released yet.
        if not vis_map.get(sub.get("quiz_id"), {}).get("visible"):
            continue
        student = student_map.get(sub["student_id"], {})
        rows.append({
            "student_id": sub["student_id"],
            "student_name": official_name(student),
            "year_group": student.get("year_group"),
            "quiz_title": vis_map.get(sub.get("quiz_id"), {}).get("title"),
            "score": sub.get("score", 0),
            "percentage": sub.get("percentage", 0),
            "time_taken": sub.get("time_taken", 0),
            "warnings": sub.get("warnings", 0),
            "rank": sub.get("rank"),
        })

    if not rows:
        raise HTTPException(status_code=404, detail="No released results found to export")

    org_name = (org.get("organization_name") or "org").replace(" ", "_")
    filename = f"{org_name}_results.{'xlsx' if format == 'excel' else format}"

    if format == "csv":
        data = _build_csv(rows)
        return StreamingResponse(
            BytesIO(data),
            media_type="text/csv",
            headers={"Content-Disposition": content_disposition(filename)}
        )

    if format == "excel":
        buffer = _build_excel(rows)
        return StreamingResponse(
            buffer,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": content_disposition(filename)}
        )

    if format == "pdf":
        buffer = _build_pdf(rows, title=f"Results — {org.get('organization_name', 'Organization')}")
        return StreamingResponse(
            buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": content_disposition(filename)}
        )

    raise HTTPException(status_code=400, detail="Invalid format. Use csv, excel, or pdf")


# ─── Profile (who am I) ───────────────────────────────────────────────────────

@router.get("/profile")
async def org_profile(org: dict = Depends(get_current_org)):
    """Return the organization's own profile from the database."""
    org_id = _org_id_from_token(org)

    if not ObjectId.is_valid(org_id):
        raise HTTPException(status_code=400, detail="Invalid organization ID in token")

    doc = await db.organizations.find_one({"_id": ObjectId(org_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Organization not found")

    return strip_sensitive(_serialize(doc))


# ─── Internal PDF / CSV / Excel builders ─────────────────────────────────────

_COLUMNS = ["Student ID", "Student Name", "Year Group", "Quiz Title",
            "Score", "Percentage", "Time Taken", "Warnings", "Rank"]


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _spreadsheet_safe(value):
    """Keep text that starts like a formula from running when the file opens."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _row_values(row: dict) -> list:
    return [
        _spreadsheet_safe(row.get("student_id")),
        _spreadsheet_safe(row.get("student_name")),
        _spreadsheet_safe(row.get("year_group")),
        _spreadsheet_safe(row.get("quiz_title")),
        row.get("score"),
        row.get("percentage"),
        row.get("time_taken"),
        row.get("warnings"),
        row.get("rank"),
    ]


def _build_csv(rows: list) -> bytes:
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(_COLUMNS)
    for row in rows:
        writer.writerow(_row_values(row))
    output.seek(0)
    return output.getvalue().encode("utf-8")


def _build_excel(rows: list) -> BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = "Results"
    ws.append(_COLUMNS)
    for row in rows:
        ws.append(_row_values(row))
    for i, width in enumerate([12, 20, 12, 25, 8, 12, 12, 10, 8], start=1):
        ws.column_dimensions[chr(64 + i)].width = width
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _build_pdf(rows: list, title: str = "Results") -> BytesIO:
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter),
                            leftMargin=40, rightMargin=40,
                            topMargin=40, bottomMargin=40)
    data = [_COLUMNS] + [_row_values(r) for r in rows]
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.2, colors.grey),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
    ]))
    doc.build([table])
    buf.seek(0)
    return buf


def _generate_certificate_pdf(student: dict, quiz: dict, submission: dict, org_name: str = None) -> BytesIO:
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter,
                            leftMargin=50, rightMargin=50,
                            topMargin=50, bottomMargin=50)

    title_style = ParagraphStyle("T", fontSize=26, leading=30,
                                 alignment=1, textColor=colors.darkblue)
    sub_style = ParagraphStyle("S", fontSize=13, leading=18, alignment=1)
    body_style = ParagraphStyle("B", fontSize=11, leading=16, alignment=1)

    story = [
        Paragraph("Certificate of Achievement", title_style),
        Spacer(1, 16),
        Paragraph("This certifies that", sub_style),
        Spacer(1, 10),
        Paragraph(f"<b>{pdf_text(official_name(student))}</b>", title_style),
        Spacer(1, 16),
        Paragraph(
            f"has successfully completed <b>{pdf_text(quiz.get('title', 'the quiz'))}</b>",
            sub_style
        ),
    ]

    if org_name:
        story.append(Paragraph(f"from <b>{pdf_text(org_name)}</b>", body_style))

    story += [
        Spacer(1, 20),
        Paragraph(
            f"Score: <b>{submission.get('score', 0)}</b> | "
            f"Percentage: <b>{submission.get('percentage', 0)}%</b> | "
            f"Time: <b>{submission.get('time_taken', 0)}s</b>",
            body_style
        ),
        Spacer(1, 24),
        Paragraph(f"Issued on {datetime.utcnow().strftime('%B %d, %Y')}", body_style),
        Spacer(1, 40),
        Paragraph("______________________________", body_style),
        Paragraph("Authorized Signature", body_style),
    ]

    doc.build(story)
    buf.seek(0)
    return buf
