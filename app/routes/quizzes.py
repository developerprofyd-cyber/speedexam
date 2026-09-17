import asyncio
import base64
import mimetypes
import os
import re
from pathlib import Path
from uuid import uuid4

from bson import ObjectId
from datetime import datetime
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile

from app.core.schooling import extract_level
from app.core.security import get_current_admin, get_current_user
from app.core.storage import upload_file_to_storage
from app.database.mongodb import db
from app.models.quiz import (
    QuizCreate,
    CreateQuizResponse,
    ResultsVisibilityUpdate,
    ResultsVisibilityBulkUpdate,
)
from app.models.quiz_assignment import QuizAssignmentCreate
from app.services.results_visibility import results_meta
from app.services.quiz_schedule import (
    org_window,
    overlay_window,
    student_window,
    overlay_student_window,
    org_assignment_access,
)
from app.core.config import settings

router = APIRouter(
    prefix="/quizzes",
    tags=["Quizzes"]
)

def _process_question_images(quiz_data: dict) -> None:
    for question in quiz_data.get("questions", []):
        if not question.get("id"):
            question["id"] = str(uuid4())

        image_url = question.get("image_url")
        if not image_url or not isinstance(image_url, str):
            continue

        image_url = image_url.strip()
        if not image_url:
            continue

        if image_url.startswith(("http://", "https://", "blob:")):
            continue

        if image_url.startswith("data:"):
            try:
                header, data = image_url.split(",", 1)
                content_type = header.split(":", 1)[1].split(";", 1)[0]
                file_bytes = base64.b64decode(data)
                ext = content_type.split("/")[-1]
                question["image_url"] = upload_file_to_storage(
                    file_bytes,
                    f"question-{uuid4().hex}.{ext}",
                    content_type,
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid image payload: {exc}") from exc
            continue

        if image_url.startswith("base64,"):
            try:
                header, data = image_url.split(",", 1)
                content_type = "image/jpeg"
                if header.startswith("data:"):
                    content_type = header.split(":", 1)[1].split(";", 1)[0]
                file_bytes = base64.b64decode(data)
                ext = content_type.split("/")[-1]
                question["image_url"] = upload_file_to_storage(
                    file_bytes,
                    f"question-{uuid4().hex}.{ext}",
                    content_type,
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid image payload: {exc}") from exc
            continue

        candidate_paths = [image_url, str(Path(image_url).name)]
        for candidate_path in candidate_paths:
            if os.path.isfile(candidate_path):
                guessed_type, _ = mimetypes.guess_type(candidate_path)
                content_type = guessed_type or "application/octet-stream"
                if not content_type.startswith("image/"):
                    content_type = "application/octet-stream"

                with open(candidate_path, "rb") as image_file:
                    file_bytes = image_file.read()

                question["image_url"] = upload_file_to_storage(
                    file_bytes,
                    os.path.basename(candidate_path),
                    content_type,
                )
                break
        else:
            continue


@router.post("/upload-image")
async def upload_quiz_image(file: UploadFile = File(...), admin: dict = Depends(get_current_admin)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="Image filename is required")

    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are supported")

    try:
        image_bytes = await file.read()
        image_url = upload_file_to_storage(image_bytes, file.filename, file.content_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "message": "Image uploaded successfully",
        "image_url": image_url
    }


@router.post("/create")
async def create_quiz(quiz: QuizCreate, admin: dict = Depends(get_current_admin)):
    quiz_data = quiz.model_dump()
    _process_question_images(quiz_data)
    quiz_data["created_at"] = datetime.utcnow()
    # Results are hidden from students / orgs until an admin releases them.
    quiz_data["results_released"] = False
    quiz_data["results_release_at"] = None
    quiz_data["results_audience"] = "both"

    result = await db.quizzes.insert_one(quiz_data)
    quiz_id = str(result.inserted_id)

    # Auto-assign to the specified year_group immediately after creation.
    # Legacy path — superseded by level below, kept for any caller that still
    # sends year_group.
    year_group = quiz.year_group
    if year_group and year_group.strip():
        assignment = {
            "quiz_id": quiz_id,
            "target_type": "year_group",
            "target_ids": [year_group.strip()],
            "assigned_by": "system",
            "assigned_at": datetime.utcnow().isoformat(),
        }
        await db.quiz_assignments.insert_one(assignment)

    # Auto-assign to the specified level immediately after creation. If a
    # session is also given, narrow it to solo students who registered under
    # that session (org students, who have no session, never match a
    # session-narrowed assignment).
    level = quiz.level
    if level and level.strip():
        level_assignment = {
            "quiz_id": quiz_id,
            "target_type": "level",
            "target_ids": [level.strip()],
            "assigned_by": "system",
            "assigned_at": datetime.utcnow().isoformat(),
        }
        if quiz.session and quiz.session.strip():
            level_assignment["session_filter"] = quiz.session.strip()
        await db.quiz_assignments.insert_one(level_assignment)

    return {
        "message": "Quiz Created",
        "quiz_id": quiz_id,
        **({"auto_assigned_to_year_group": year_group.strip()} if year_group and year_group.strip() else {}),
        **({"auto_assigned_to_level": level.strip()} if level and level.strip() else {}),
    }
# get all quizzes (paginated) — admin quiz-management table; includes full
# question/answer data, so it's admin-only (students get their own filtered
# list from /students/available-quizzes/{student_id}).
@router.get("/")
async def get_quizzes(
    admin: dict = Depends(get_current_admin),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    search: str | None = Query(None, description="matches the quiz title"),
):
    """Paginated quiz list. Returns { items, total, skip, limit }."""
    query: dict = {}
    if search and search.strip():
        query["title"] = {"$regex": re.escape(search.strip()), "$options": "i"}

    total = await db.quizzes.count_documents(query)

    quizzes = []
    # Mongo ObjectIds are time-ordered, so this also orders legacy quizzes
    # that were created before the created_at field was added.
    cursor = db.quizzes.find(query).sort("_id", -1).skip(skip).limit(limit)
    async for quiz in cursor:
        quiz["_id"] = str(quiz["_id"])
        quizzes.append(quiz)

    return {"items": quizzes, "total": total, "skip": skip, "limit": limit}

# get past quizzes (already closed)
@router.get("/past")
async def get_past_quizzes():
    now_str = datetime.utcnow().isoformat()
    quizzes = []
    cursor = db.quizzes.find({"access_closes": {"$lt": now_str}})
    async for quiz in cursor:
        quiz["_id"] = str(quiz["_id"])
        quizzes.append(quiz)
    return quizzes

# get single quiz (with access control checks)
@router.get("/{quiz_id}")
async def get_quiz(
    quiz_id: str,
    token: dict = Depends(get_current_user),
):
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")

    quiz = await db.quizzes.find_one(
        {"_id": ObjectId(quiz_id)}
    )

    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    quiz["_id"] = str(quiz["_id"])

    # Expiry and access window checks
    now_str = datetime.utcnow().isoformat()

    is_admin = token.get("role") == "admin"

    # Every non-admin caller must be a real, verified student — the role and
    # identity come from the JWT, never from client-supplied query params
    # (those used to be trusted outright, which let anyone skip every check
    # below just by omitting them).
    if not is_admin:
        if token.get("role") != "student" or not ObjectId.is_valid(token.get("user_id", "")):
            raise HTTPException(status_code=403, detail="Access denied")

        student = await db.users.find_one({"_id": ObjectId(token["user_id"]), "role": "student"})
        if not student:
            raise HTTPException(status_code=404, detail="Student not found")
        student_id = student["student_id"]

        student_org_id = student.get("organization_id")
        if student_org_id:
            # Organization students must hold one of their school's licences.
            if student.get("licensed") is False:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "licence_required",
                        "message": (
                            "Your school hasn't activated your account for quizzes yet. "
                            "Please ask your coordinator to assign you a licence."
                        ),
                    },
                )
            # An admin-assigned quiz is released to the school's students
            # only after the organization schedules a start window for it.
            access = await org_assignment_access(quiz, student)
            if access == "org_unscheduled":
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "org_not_scheduled",
                        "message": (
                            "Your school hasn't scheduled this quiz yet. "
                            "You'll be able to take it once your coordinator picks a time."
                        ),
                    },
                )
            window = await org_window(quiz["_id"], student_org_id)
            quiz = overlay_window(quiz, window)
        else:
            # Solo students must hold their own paid annual access.
            if student.get("subscription_status") != "active":
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "payment_required",
                        "message": (
                            "Activate your Quest X access from the Billing page "
                            "to unlock quizzes."
                        ),
                    },
                )
            s_window = await student_window(quiz["_id"], student_id)
            if not s_window:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "not_scheduled",
                        "message": (
                            "You need to schedule this quiz before you can take it. "
                            "Pick a start time from your dashboard."
                        ),
                    },
                )
            quiz = overlay_student_window(quiz, s_window)

        opens_at = quiz.get("access_opens")
        closes_at = quiz.get("access_closes")

        # Check if quiz is open yet
        if opens_at and now_str < opens_at:
            raise HTTPException(
                status_code=403,
                detail=f"This quiz is scheduled to open at {opens_at}."
            )

        # Check if quiz has expired / deadline passed
        if closes_at and now_str > closes_at:
            raise HTTPException(
                status_code=403,
                detail="Access restricted: The deadline for this quiz has passed."
            )

        # Check assignment access
        year_group = student.get("year_group")
        org_id = student.get("organization_id")
        user_id = str(student.get("_id"))
        # Country-agnostic level ("Novas" etc). Derive on the fly for
        # students registered before the `level` field existed.
        level = student.get("level") or extract_level(year_group)
        session_name = student.get("session")

        # Groups this student belongs to (ids as strings, matching how
        # assignment target_ids are stored by the /assign endpoint).
        student_group_ids = {
            str(gid)
            for gid in await db.groups.distinct(
                "_id", {"student_ids": {"$in": [student_id, user_id]}}
            )
        }

        has_access = False
        async for assignment in db.quiz_assignments.find({"quiz_id": quiz_id}):
            t_type = assignment.get("target_type")
            t_ids = assignment.get("target_ids", [])

            if t_type == "everyone":
                has_access = True
                break
            elif t_type == "individual" and (student_id in t_ids or user_id in t_ids):
                has_access = True
                break
            elif t_type == "year_group" and year_group in t_ids:
                has_access = True
                break
            elif t_type == "level" and level and level in t_ids and not org_id:
                # Level-based auto-assignment is solo-only. Organization
                # students only gain access via the "organization" branch
                # below, once their org is explicitly assigned.
                session_filter = assignment.get("session_filter")
                if not session_filter or session_filter == session_name:
                    has_access = True
                    break
            elif t_type == "session" and session_name and session_name in t_ids:
                has_access = True
                break
            elif t_type == "organization" and org_id and org_id in t_ids:
                # An org-target assignment only reaches this student if
                # their own level matches the quiz's level — an org has
                # students at several levels, and assigning the org
                # doesn't broadcast to every level in it.
                quiz_level = quiz.get("level")
                if not quiz_level or level == quiz_level:
                    has_access = True
                    break
            elif t_type == "group" and student_group_ids.intersection(t_ids):
                has_access = True
                break

        if not has_access:
            raise HTTPException(status_code=403, detail="Access restricted: You are not assigned to this quiz.")

        # The quiz-taker is never sent the answer key — scoring happens
        # server-side in /submissions/submit. Reading it here (e.g. from the
        # network tab) would let a student see every answer before
        # submitting.
        for question in quiz.get("questions", []):
            question.pop("correct_answer", None)

    return quiz

@router.post("/{quiz_id}/assign")
async def assign_quiz(
    quiz_id: str,
    assignment: QuizAssignmentCreate,
    admin: dict = Depends(get_current_admin),
):
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")

    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    assignment_data = assignment.model_dump()
    assignment_data["quiz_id"] = quiz_id
    assignment_data["assigned_at"] = datetime.utcnow().isoformat()
    
    result = await db.quiz_assignments.insert_one(assignment_data)

    # New flow for organization targets: the org is notified first and must
    # schedule a start window for its students before those students see the
    # quiz on their dashboard.
    notified_orgs = 0
    if assignment.target_type == "organization":
        from app.core.email import send_org_quiz_assigned_email
        schedule_url = f"{settings.FRONTEND_URL}/organization/schedule"
        for oid in assignment.target_ids or []:
            org = (
                await db.organizations.find_one({"_id": ObjectId(oid)})
                if ObjectId.is_valid(oid)
                else await db.organizations.find_one({"code": oid})
            )
            if not org or not org.get("contact_email"):
                continue
            try:
                await asyncio.to_thread(
                    send_org_quiz_assigned_email,
                    org["contact_email"],
                    org.get("name") or "there",
                    quiz.get("title") or "a quiz",
                    schedule_url,
                )
                notified_orgs += 1
            except Exception as exc:  # pragma: no cover
                print(f"[EMAIL ERROR] org quiz assigned {oid}: {exc}")

    return {
        "message": "Quiz assigned successfully",
        "assignment_id": str(result.inserted_id),
        "organizations_notified": notified_orgs,
    }
@router.put("/{quiz_id}")
async def update_quiz(
    quiz_id: str,
    quiz: QuizCreate,
    admin: dict = Depends(get_current_admin),
):
    quiz_data = quiz.model_dump()
    _process_question_images(quiz_data)

    await db.quizzes.update_one(
        {"_id": ObjectId(quiz_id)},
        {
            "$set": quiz_data
        }
    )

    # Keep the system-managed level assignment in sync with the edited
    # level/session — replace it outright rather than patching in place.
    await db.quiz_assignments.delete_many(
        {"quiz_id": quiz_id, "target_type": "level", "assigned_by": "system"}
    )
    if quiz.level and quiz.level.strip():
        level_assignment = {
            "quiz_id": quiz_id,
            "target_type": "level",
            "target_ids": [quiz.level.strip()],
            "assigned_by": "system",
            "assigned_at": datetime.utcnow().isoformat(),
        }
        if quiz.session and quiz.session.strip():
            level_assignment["session_filter"] = quiz.session.strip()
        await db.quiz_assignments.insert_one(level_assignment)

    return {
        "message": "Quiz Updated"
    }
def _visibility_mode(meta: dict) -> str:
    if meta["results_released"]:
        return "released"
    if meta["results_release_at"]:
        return "scheduled"
    return "hidden"


def _visibility_update_doc(payload: ResultsVisibilityUpdate) -> dict:
    if payload.mode == "released":
        doc = {"results_released": True, "results_release_at": None}
    elif payload.mode == "scheduled":
        doc = {"results_released": False, "results_release_at": payload.release_at}
    else:  # hidden
        doc = {"results_released": False, "results_release_at": None}
    doc["results_audience"] = payload.audience
    return doc


@router.patch("/results-visibility/bulk")
async def set_results_visibility_bulk(
    payload: ResultsVisibilityBulkUpdate,
    admin=Depends(get_current_admin),
):
    """
    Admin: apply one results-visibility policy to many quizzes at once.
    Pass `quiz_ids` to target a subset, or omit it to apply to every quiz.
    """
    update = _visibility_update_doc(payload)

    query: dict = {}
    if payload.quiz_ids is not None:
        oids = [ObjectId(q) for q in payload.quiz_ids if ObjectId.is_valid(q)]
        query = {"_id": {"$in": oids}}

    result = await db.quizzes.update_many(query, {"$set": update})
    return {
        "message": f"Results visibility updated for {result.modified_count} quiz(zes)",
        "mode": payload.mode,
        "audience": payload.audience,
        "matched": result.matched_count,
        "modified": result.modified_count,
    }


@router.get("/{quiz_id}/results-visibility")
async def get_results_visibility(quiz_id: str, admin=Depends(get_current_admin)):
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")
    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    meta = results_meta(quiz)
    return {"mode": _visibility_mode(meta), **meta}


@router.patch("/{quiz_id}/results-visibility")
async def set_results_visibility(
    quiz_id: str,
    payload: ResultsVisibilityUpdate,
    admin=Depends(get_current_admin),
):
    """Admin: hide, release now, or schedule the release of a quiz's results."""
    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")
    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    update = _visibility_update_doc(payload)
    await db.quizzes.update_one({"_id": ObjectId(quiz_id)}, {"$set": update})
    return {
        "message": "Results visibility updated",
        "mode": payload.mode,
        **results_meta({**quiz, **update}),
    }


@router.delete("/{quiz_id}")
async def delete_quiz(
    quiz_id: str,
    admin: dict = Depends(get_current_admin),
):

    await db.quizzes.delete_one(
        {"_id": ObjectId(quiz_id)}
    )

    return {
        "message": "Quiz Deleted"
    }