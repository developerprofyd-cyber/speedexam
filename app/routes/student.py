from datetime import datetime
from typing import Optional
from uuid import uuid4
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from app.database.mongodb import db
from bson import ObjectId
from io import BytesIO, StringIO
import csv
import re
from app.models.user import UserCreate
from app.core.security import get_current_admin, hash_password, viewer_is_admin
from app.core.schooling import normalize_school_level, schooling_options, extract_level
from app.services.scoring import is_correct_answer
from app.services.results_visibility import results_visible, redact_result
from fastapi import Depends
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from openpyxl import Workbook

router = APIRouter(
    prefix="/students",
    tags=["Students"]
)


@router.get("/schooling-options")
async def get_schooling_options():
    return {
        "regions": schooling_options()
    }


def _count_correct_wrong(answers, questions):
    question_map = {
        q["id"]: q
        for q in questions
    }
    correct = 0
    wrong = 0

    for answer in answers:
        question = question_map.get(answer.get("question_id"))
        if not question:
            continue

        if is_correct_answer(answer, question):
            correct += 1
        else:
            wrong += 1

    return correct, wrong


async def _build_student_result_rows(student_id: str, is_admin: bool = True):
    results = []
    student = await db.users.find_one({"student_id": student_id})
    student_name = student.get("name") if student else None

    async for submission in db.submissions.find({"student_id": student_id}):
        quiz = await db.quizzes.find_one(
            {"_id": ObjectId(submission["quiz_id"])}
        )
        if not is_admin and not results_visible(quiz):
            continue  # results still hidden — omit from the student's export
        correct, wrong = _count_correct_wrong(
            submission.get("answers", []),
            quiz.get("questions", []) if quiz else []
        )
        results.append({
            "student_id": submission["student_id"],
            "student_name": student_name,
            # "quiz_id": submission["quiz_id"],
            "quiz_title": submission.get("quiz_title") or (quiz.get("title") if quiz else None),
            "score": submission.get("score", 0),
            "percentage": submission.get("percentage", 0),
            "time_taken": submission.get("time_taken", 0),
            "warnings": submission.get("warnings", 0),
            "rank": submission.get("rank"),
            # "correct_answers": correct,
            # "wrong_answers": wrong
        })

    return results


async def _build_quiz_result_rows(quiz_id: str):
    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    results = []
    async for submission in db.submissions.find({"quiz_id": quiz_id}):
        student = await db.users.find_one({"student_id": submission["student_id"]})
        correct, wrong = _count_correct_wrong(
            submission.get("answers", []),
            quiz.get("questions", [])
        )
        results.append({
            "student_id": submission["student_id"],
            "student_name": student.get("name") if student else None,
            # "quiz_id": submission["quiz_id"],
            "quiz_title": quiz.get("title"),
            "score": submission.get("score", 0),
            "percentage": submission.get("percentage", 0),
            "time_taken": submission.get("time_taken", 0),
            "warnings": submission.get("warnings", 0),
            "rank": submission.get("rank"),
            # "correct_answers": correct,
            # "wrong_answers": wrong
        })

    return results


def _create_csv(rows):
    output = StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Student ID",
        "Student Name",
        "Quiz Title",
        "Score",
        "Percentage",
        "Time Taken",
        "Warnings",
        "Rank"
    ])

    for row in rows:
        writer.writerow([
            row.get("student_id"),
            row.get("student_name"),
            row.get("quiz_title"),
            row.get("score"),
            row.get("percentage"),
            row.get("time_taken"),
            row.get("warnings"),
            row.get("rank")
        ])

    output.seek(0)
    return output.getvalue().encode("utf-8")


def _create_excel(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Results"

    sheet.append([
        "Student ID",
        "Student Name",
        # "Quiz ID",
        "Quiz Title",
        "Score",
        "Percentage",
        "Time Taken",
        "Warnings",
        "Rank",
        # "Correct Answers",
        # "Wrong Answers"
    ])

    for row in rows:
        sheet.append([
            row.get("student_id"),
            row.get("student_name"),
            # row.get("quiz_id"),
            row.get("quiz_title"),
            row.get("score"),
            row.get("percentage"),
            row.get("time_taken"),
            row.get("warnings"),
            row.get("rank"),
            # row.get("correct_answers"),
            # row.get("wrong_answers")
        ])

    sheet.column_dimensions['A'].width = 12
    sheet.column_dimensions['B'].width = 15
    sheet.column_dimensions['C'].width = 20
    sheet.column_dimensions['D'].width = 8
    sheet.column_dimensions['E'].width = 12
    sheet.column_dimensions['F'].width = 12
    sheet.column_dimensions['G'].width = 10
    sheet.column_dimensions['H'].width = 8

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def _create_pdf(rows, title="Student Results"):
    buffer = BytesIO()
    width, height = landscape(letter)
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        leftMargin=40,
        rightMargin=40,
        topMargin=40,
        bottomMargin=40
    )

    columns = [
        "Student ID",
        "Student Name",
        # "Quiz ID",
        "Quiz Title",
        "Score",
        "Percentage",
        "Time",
        "Warnings",
        "Rank",
        # "Correct Answers",
        # "Wrong Answers"
    ]

    data = [columns]
    for row in rows:
        data.append([
            row.get("student_id", ""),
            row.get("student_name", ""),
            # row.get("quiz_id", ""),
            row.get("quiz_title", ""),
            row.get("score", ""),
            row.get("percentage", ""),
            row.get("time_taken", ""),
            row.get("warnings", ""),
            row.get("rank", ""),
            # row.get("correct_answers", ""),
            # row.get("wrong_answers", "")
        ])

    table = Table(
        data,
        colWidths=[55, 90, 60, 35, 60, 30, 45, 45, 35, 50, 50],
        repeatRows=1
    )
    style = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.2, colors.grey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ])
    table.setStyle(style)

    story = [table]
    doc.build(story)

    buffer.seek(0)
    return buffer


def _create_certificate_pdf(student, quiz, submission):
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=50,
        rightMargin=50,
        topMargin=50,
        bottomMargin=50
    )

    style_title = ParagraphStyle(
        name="Title",
        fontSize=28,
        leading=32,
        alignment=1,
        spaceAfter=24,
        textColor=colors.darkblue
    )
    style_subtitle = ParagraphStyle(
        name="Subtitle",
        fontSize=14,
        leading=18,
        alignment=1,
        textColor=colors.black
    )
    style_body = ParagraphStyle(
        name="Body",
        fontSize=12,
        leading=16,
        alignment=1,
        textColor=colors.black
    )
    style_details = ParagraphStyle(
        name="Details",
        fontSize=11,
        leading=14,
        alignment=1,
        textColor=colors.black
    )

    percentage = submission.get("percentage", 0)
    score = submission.get("score", 0)
    time_taken = submission.get("time_taken", 0)
    issued_on = datetime.utcnow().strftime("%B %d, %Y")

    story = [
        Paragraph("Certificate of Achievement", style_title),
        Spacer(1, 12),
        Paragraph(
            "This is to certify that", style_subtitle
        ),
        Spacer(1, 12),
        Paragraph(
            f"<b>{student.get('name', 'Student')}</b>", style_title
        ),
        Spacer(1, 18),
        Paragraph(
            f"has successfully completed the quiz <b>{quiz.get('title', 'Quiz')}</b>.",
            style_body
        ),
        Spacer(1, 18),
        Paragraph(
            "Details:", style_subtitle
        ),
        Spacer(1, 12),
        Paragraph(
            f"Score: <b>{score}</b> | Percentage: <b>{percentage}%</b> | Time Taken: <b>{time_taken} seconds</b>",
            style_details
        ),
        Spacer(1, 24),
        Paragraph(
            f"Issued on {issued_on}", style_details
        ),
        Spacer(1, 40),
        Paragraph(
            "______________________________", style_body
        ),
        Paragraph(
            "Authorized Signature", style_details
        )
    ]

    doc.build(story)
    buffer.seek(0)
    return buffer


# ──────────────────────────────────────────────────────────────────────────────
# ROUTES
# ──────────────────────────────────────────────────────────────────────────────

@router.get("/")
async def get_students(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    search: Optional[str] = Query(None, description="matches name, email or student_id"),
    year_group: Optional[str] = Query(None),
    status: Optional[str] = Query(None, description="active | suspended"),
):
    """
    Paginated student directory.

    Returns { items, total, active_count, skip, limit }. `total` and
    `active_count` reflect the current filter, not just the page.
    """
    query: dict = {"role": "student"}
    if year_group:
        query["year_group"] = year_group
    if status:
        query["status"] = status
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"name": rx}, {"email": rx}, {"student_id": rx}]

    total = await db.users.count_documents(query)
    active_count = await db.users.count_documents({**query, "status": "active"})

    students = []
    student_ids = []
    cursor = db.users.find(query).sort("_id", -1).skip(skip).limit(limit)
    async for student in cursor:
        student["_id"] = str(student["_id"])
        students.append(student)
        student_ids.append(student["student_id"])

    # Score aggregation for just this page of students
    scores_by_student = {}
    if student_ids:
        pipeline = [
            {"$match": {"student_id": {"$in": student_ids}}},
            {
                "$group": {
                    "_id": "$student_id",
                    "total_score": {"$sum": "$score"},
                    "total_submissions": {"$sum": 1},
                }
            },
        ]
        async for result in db.submissions.aggregate(pipeline):
            scores_by_student[result["_id"]] = result

    for student in students:
        stats = scores_by_student.get(student["student_id"])

        if stats:
            total_score = stats["total_score"]
            total_submissions = stats["total_submissions"]
            average_score = total_score / total_submissions if total_submissions > 0 else 0
        else:
            total_score = 0
            total_submissions = 0
            average_score = 0

        student["total_score"] = total_score
        student["average_score"] = round(average_score, 2)
        student["total_submissions"] = total_submissions

    return {
        "items": students,
        "total": total,
        "active_count": active_count,
        "skip": skip,
        "limit": limit,
    }


@router.get("/{student_id}")
async def get_student(student_id: str):

    student = await db.users.find_one(
        {"student_id": student_id}
    )

    if not student:
        return {"message": "Student not found"}

    student["_id"] = str(student["_id"])

    submissions = []
    total_score = 0
    average_score = 0

    async for submission in db.submissions.find({"student_id": student_id}):
        total_score += submission.get("score", 0)
        submissions.append(submission)

    if len(submissions) > 0:
        average_score = total_score / len(submissions)

    student["total_score"] = total_score
    student["average_score"] = round(average_score, 2)
    student["total_submissions"] = len(submissions)

    return student


@router.delete("/{student_id}")
async def delete_student(student_id: str, admin: dict = Depends(get_current_admin)):
    student = await db.users.find_one({"student_id": student_id, "role": "student"})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    has_result = await db.submissions.find_one({"student_id": student_id})
    if has_result:
        raise HTTPException(
            status_code=409,
            detail=(
                "This student has quiz results and can no longer be deleted. "
                "You can suspend them instead."
            ),
        )

    await db.users.delete_one({"student_id": student_id, "role": "student"})
    await db.quiz_attempts.delete_many({"student_id": student_id})
    await db.groups.update_many({}, {"$pull": {"student_ids": student_id}})
    await db.quiz_assignments.update_many(
        {"target_type": "individual"},
        {"$pull": {"target_ids": student_id}},
    )

    return {"message": "Student deleted"}


@router.get("/organization/{org_id}")
async def get_org_students(org_id: str):

    students = []

    async for student in db.users.find(
        {
            "student_type": "organization",
            "organization_id": org_id
        }
    ):
        student["_id"] = str(student["_id"])
        students.append(student)

    return students


@router.get("/year-group/{year_group}")
async def get_students_by_year_group(
    year_group: str
):

    students = []

    async for student in db.users.find(
        {
            "role": "student",
            "year_group": year_group
        }
    ):
        student["_id"] = str(student["_id"])
        students.append(student)

    return students


@router.put("/suspend/{student_id}")
async def suspend_student(student_id: str, admin: dict = Depends(get_current_admin)):
    student = await db.users.find_one({"student_id": student_id, "role": "student"})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    await db.users.update_one(
        {"student_id": student_id, "role": "student"},
        {
            "$set": {
                "status": "suspended"
            }
        }
    )

    return {
        "message": "Student suspended"
    }


@router.put("/activate/{student_id}")
async def activate_student(student_id: str, admin: dict = Depends(get_current_admin)):
    student = await db.users.find_one({"student_id": student_id, "role": "student"})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    await db.users.update_one(
        {"student_id": student_id, "role": "student"},
        {
            "$set": {
                "status": "active"
            }
        }
    )

    return {
        "message": "Student activated"
    }


@router.get("/dashboard/{student_id}")
async def student_dashboard(student_id: str):

    student = await db.users.find_one(
        {"student_id": student_id}
    )

    quizzes = await db.quizzes.count_documents({})

    submissions = await db.submissions.count_documents(
        {"student_id": student_id}
    )

    return {
        "student_name": student["name"],
        "student_type": student["student_type"],
        "quizzes_attempted": submissions,
        "available_quizzes": quizzes,
        "status": student["status"]
    }


@router.get("/results/{student_id}")
async def student_results(student_id: str, is_admin: bool = Depends(viewer_is_admin)):

    results = []
    quiz_cache: dict = {}

    async for submission in db.submissions.find(
        {"student_id": student_id}
    ):
        submission["_id"] = str(submission["_id"])
        qid = submission["quiz_id"]
        if qid not in quiz_cache:
            quiz_cache[qid] = await db.quizzes.find_one({"_id": ObjectId(qid)})
        quiz = quiz_cache[qid]
        # Prefer the title captured at submission time — it survives the quiz
        # later being deleted. Only fall back to a live lookup for older
        # submissions recorded before that was captured.
        submission["quiz_title"] = submission.get("quiz_title") or (quiz.get("title") if quiz else None)
        if not is_admin:
            redact_result(submission, quiz)
        results.append(submission)

    return results


@router.get("/results/{student_id}/export")
async def export_student_results(
    student_id: str,
    format: str = "csv",
    is_admin: bool = Depends(viewer_is_admin),
):
    student = await db.users.find_one({"student_id": student_id})
    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found"
        )

    rows = await _build_student_result_rows(student_id, is_admin=is_admin)
    if not rows:
        raise HTTPException(
            status_code=404,
            detail="No results found for this student"
        )

    filename = f"{student_id}_results.{format}"

    if format == "csv":
        payload = _create_csv(rows)
        return StreamingResponse(
            BytesIO(payload),
            media_type="text/csv",
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    if format == "excel":
        payload = _create_excel(rows)
        return StreamingResponse(
            payload,
            media_type=(
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            ),
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    if format == "pdf":
        payload = _create_pdf(rows, title=f"Results for {student['name']}")
        return StreamingResponse(
            payload,
            media_type="application/pdf",
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    raise HTTPException(
        status_code=400,
        detail="Invalid export format. Use csv, excel, or pdf"
    )


@router.get("/{student_id}/certificate/{quiz_id}")
async def generate_certificate(
    student_id: str,
    quiz_id: str,
    is_admin: bool = Depends(viewer_is_admin),
):
    student = await db.users.find_one({"student_id": student_id})
    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found"
        )

    if not ObjectId.is_valid(quiz_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid Quiz ID format"
        )

    quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)})
    if not quiz:
        raise HTTPException(
            status_code=404,
            detail="Quiz not found"
        )

    if not is_admin and not results_visible(quiz):
        raise HTTPException(
            status_code=403,
            detail="Results for this quiz have not been released yet."
        )

    submission = await db.submissions.find_one(
        {
            "student_id": student_id,
            "quiz_id": quiz_id
        }
    )
    if not submission:
        raise HTTPException(
            status_code=404,
            detail="No submission found for this student and quiz"
        )

    payload = _create_certificate_pdf(student, quiz, submission)
    filename = f"{student_id}_{quiz.get('title', 'certificate').replace(' ', '_')}_certificate.pdf"

    return StreamingResponse(
        payload,
        media_type="application/pdf",
        headers={
            "Content-Disposition":
            f"attachment; filename={filename}"
        }
    )


@router.get("/quiz-results/{quiz_id}/export")
async def export_quiz_results(
    quiz_id: str,
    format: str = "csv",
    is_admin: bool = Depends(viewer_is_admin),
):
    if not is_admin:
        quiz = await db.quizzes.find_one({"_id": ObjectId(quiz_id)}) if ObjectId.is_valid(quiz_id) else None
        if not results_visible(quiz):
            raise HTTPException(
                status_code=403,
                detail="Results for this quiz have not been released yet."
            )

    rows = await _build_quiz_result_rows(quiz_id)
    if not rows:
        raise HTTPException(
            status_code=404,
            detail="No results found for this quiz"
        )

    filename = f"{quiz_id}_results.{format}"

    if format == "csv":
        payload = _create_csv(rows)
        return StreamingResponse(
            BytesIO(payload),
            media_type="text/csv",
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    if format == "excel":
        payload = _create_excel(rows)
        return StreamingResponse(
            payload,
            media_type=(
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            ),
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    if format == "pdf":
        payload = _create_pdf(rows, title=f"Quiz Results for {quiz_id}")
        return StreamingResponse(
            payload,
            media_type="application/pdf",
            headers={
                "Content-Disposition":
                f"attachment; filename={filename}"
            }
        )

    raise HTTPException(
        status_code=400,
        detail="Invalid export format. Use csv, excel, or pdf"
    )


@router.get("/notifications/{student_id}")
async def notifications(student_id: str):

    notifications = []

    async for item in db.notifications.find(
        {"student_id": student_id}
    ):
        item["_id"] = str(item["_id"])
        notifications.append(item)

    return notifications


@router.put("/{student_id}/year-group")
async def update_year_group(
    student_id: str,
    year_group: str
):
    student = await db.users.find_one({"student_id": student_id})
    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found"
        )

    try:
        year_group = normalize_school_level(student.get("country"), year_group)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    await db.users.update_one(
        {"student_id": student_id},
        {
            "$set": {
                "year_group": year_group
            }
        }
    )

    return {
        "message": "Year group updated"
    }


@router.get("/{student_id}/dashboard")
async def dashboard(student_id: str):

    student = await db.users.find_one(
        {"student_id": student_id}
    )

    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found"
        )

    year_group = student.get("year_group")
    org_id = student.get("organization_id")
    user_id = str(student.get("_id"))

    level = student.get("level") or extract_level(year_group)
    session_name = student.get("session")

    or_conds = [{"target_type": "everyone"}]
    if year_group:
        or_conds.append({"target_type": "year_group", "target_ids": {"$in": [year_group]}})
    if level and not org_id:
        # Level-based auto-assignment is solo-only. Organization students only
        # gain access once their org is explicitly assigned (below), and even
        # then only if their own level matches the quiz's level.
        or_conds.append({
            "target_type": "level",
            "target_ids": {"$in": [level]},
            # A level assignment created with a session_filter only reaches
            # solo students who registered under that exact session.
            "session_filter": {"$in": [None, session_name]},
        })
    if session_name:
        or_conds.append({"target_type": "session", "target_ids": {"$in": [session_name]}})
    if org_id:
        or_conds.append({"target_type": "organization", "target_ids": {"$in": [org_id]}})
    if student_id or user_id:
        or_conds.append({"target_type": "individual", "target_ids": {"$in": [student_id, user_id]}})

    group_ids = [
        str(gid)
        for gid in await db.groups.distinct(
            "_id", {"student_ids": {"$in": [student_id, user_id]}}
        )
    ]
    if group_ids:
        or_conds.append({"target_type": "group", "target_ids": {"$in": group_ids}})

    assignments = await db.quiz_assignments.find(
        {"$or": or_conds}, {"quiz_id": 1, "target_type": 1}
    ).to_list(length=None)
    org_gated_quiz_ids = {a["quiz_id"] for a in assignments if a.get("target_type") == "organization"}
    matching_quiz_ids = {a["quiz_id"] for a in assignments if a.get("target_type") != "organization"}

    if org_gated_quiz_ids:
        # An organization-target assignment reaches this student only if the
        # quiz's own level matches theirs — an org has students at several
        # levels, and assigning the org doesn't broadcast to every level.
        org_gated_oids = [ObjectId(qid) for qid in org_gated_quiz_ids if ObjectId.is_valid(qid)]
        async for q in db.quizzes.find({"_id": {"$in": org_gated_oids}}, {"level": 1}):
            if not q.get("level") or q.get("level") == level:
                matching_quiz_ids.add(str(q["_id"]))

    matching_quiz_ids = list(matching_quiz_ids)

    submitted_quiz_ids = set(await db.submissions.distinct(
        "quiz_id",
        {"student_id": student_id, "quiz_id": {"$in": matching_quiz_ids}},
    ))

    quiz_object_ids = []
    for q_id in matching_quiz_ids:
        try:
            quiz_object_ids.append(ObjectId(q_id))
        except:
            pass

    available_quizzes = await db.quizzes.count_documents(
        {"_id": {"$in": quiz_object_ids}}
    )

    attempted = await db.submissions.count_documents(
        {"student_id": student_id}
    )

    return {
        "student_name": student["name"],
        "student_type": student["student_type"],
        "year_group": year_group,
        "available_quizzes": available_quizzes,
        "quizzes_attempted": attempted,
        "status": student["status"]
    }


@router.get("/available-quizzes/{student_id}")
async def available_quizzes(student_id: str):
    student = await db.users.find_one(
        {"student_id": student_id}
    )
    if not student:
        return {"message": "Student not found"}

    year_group = student.get("year_group")
    org_id = student.get("organization_id")
    user_id = str(student.get("_id"))

    level = student.get("level") or extract_level(year_group)
    session_name = student.get("session")

    or_conds = [{"target_type": "everyone"}]
    if year_group:
        or_conds.append({"target_type": "year_group", "target_ids": {"$in": [year_group]}})
    if level and not org_id:
        # Level-based auto-assignment is solo-only. Organization students only
        # gain access once their org is explicitly assigned (below), and even
        # then only if their own level matches the quiz's level.
        or_conds.append({
            "target_type": "level",
            "target_ids": {"$in": [level]},
            # A level assignment created with a session_filter only reaches
            # solo students who registered under that exact session.
            "session_filter": {"$in": [None, session_name]},
        })
    if session_name:
        or_conds.append({"target_type": "session", "target_ids": {"$in": [session_name]}})
    if org_id:
        or_conds.append({"target_type": "organization", "target_ids": {"$in": [org_id]}})
    if student_id or user_id:
        or_conds.append({"target_type": "individual", "target_ids": {"$in": [student_id, user_id]}})

    group_ids = [
        str(gid)
        for gid in await db.groups.distinct(
            "_id", {"student_ids": {"$in": [student_id, user_id]}}
        )
    ]
    if group_ids:
        or_conds.append({"target_type": "group", "target_ids": {"$in": group_ids}})

    assignments = await db.quiz_assignments.find(
        {"$or": or_conds}, {"quiz_id": 1, "target_type": 1}
    ).to_list(length=None)
    org_gated_quiz_ids = {a["quiz_id"] for a in assignments if a.get("target_type") == "organization"}
    matching_quiz_ids = {a["quiz_id"] for a in assignments if a.get("target_type") != "organization"}

    if org_gated_quiz_ids:
        # An organization-target assignment reaches this student only if the
        # quiz's own level matches theirs — an org has students at several
        # levels, and assigning the org doesn't broadcast to every level.
        org_gated_oids = [ObjectId(qid) for qid in org_gated_quiz_ids if ObjectId.is_valid(qid)]
        async for q in db.quizzes.find({"_id": {"$in": org_gated_oids}}, {"level": 1}):
            if not q.get("level") or q.get("level") == level:
                matching_quiz_ids.add(str(q["_id"]))

    matching_quiz_ids = list(matching_quiz_ids)

    submitted_quiz_ids = set(await db.submissions.distinct(
        "quiz_id",
        {"student_id": student_id, "quiz_id": {"$in": matching_quiz_ids}},
    ))

    quiz_object_ids = []
    for q_id in matching_quiz_ids:
        try:
            quiz_object_ids.append(ObjectId(q_id))
        except:
            pass

    from app.services.quiz_schedule import org_windows_for_org, overlay_window
    org_windows = await org_windows_for_org(org_id) if org_id else {}

    quizzes = []
    async for quiz in db.quizzes.find(
        {"_id": {"$in": quiz_object_ids}}
    ).sort("_id", -1):
        quiz["_id"] = str(quiz["_id"])
        quiz["submitted"] = quiz["_id"] in submitted_quiz_ids
        quiz = overlay_window(quiz, org_windows.get(quiz["_id"]))
        quizzes.append(quiz)
    return quizzes


# ==================================================
# ADD STUDENT
# ==================================================

@router.post("/add")
async def add_student(user: UserCreate):
    """
    Add a new student to the system
    """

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
    payload = {
        "student_id": student_id,
        "name": f"{user.first_name} {user.last_name}".strip(),
        "email": user.email,
        "password": hash_password(user.password),
        "role": "student",
        "student_type": user.student_type,
        "year_group": user.year_group,
        "organization_id": user.organization_id,
        "organization_name": user.organization_name,
        "status": user.status,
        "country": user.country,
        "created_at": datetime.utcnow()
    }

    result = await db.users.insert_one(payload)

    return {
        "message": "Student added successfully",
        "id": str(result.inserted_id),
        "student_id": student_id,
        "email": user.email,
        "name": payload["name"]
    }