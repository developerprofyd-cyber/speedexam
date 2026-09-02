from datetime import datetime
from io import BytesIO, StringIO
import csv

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.core.security import get_current_org
from app.database.mongodb import db
from app.models.organization import OrgStudentCreate
from app.services.scoring import is_correct_answer
from app.services.student_accounts import create_pending_student
from app.services.results_visibility import results_visible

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
                {"results_released": 1, "results_release_at": 1, "title": 1},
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
                "name": student.get("name"),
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

    return {
        "organization_id": org_id,
        "organization_name": org.get("organization_name"),
        "total_students": total_students,
        "total_attempts": total_attempts,
        "average_score": avg_score,
        "top_performers": top_students,
        "pending_results": [
            {"quiz_title": t, "release_at": r} for (t, r) in pending_results
        ],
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
        student = _serialize(student)
        # Remove sensitive field
        student.pop("password", None)
        student.pop("otp", None)
        students.append(student)

    return students


@router.post("/students", status_code=201)
async def org_add_student(payload: OrgStudentCreate, org: dict = Depends(get_current_org)):
    """
    Add one student manually (all fields). The student verifies their email
    (OTP) on first login. An OTP email is sent now.
    """
    email = payload.email.strip().lower()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="A user with this email already exists")

    doc = await create_pending_student(
        first_name=payload.first_name.strip(),
        last_name=payload.last_name.strip(),
        email=email,
        password=payload.password,
        year_group=payload.year_group,
        country=payload.country,
        state=payload.state,
        phone=payload.phone,
        organization_id=_org_id_from_token(org),
        organization_name=org.get("organization_name"),
        send_email=True,
    )
    return {
        "message": "Student added — they'll verify their email on first login.",
        "student_id": doc["student_id"],
        "email": doc["email"],
        "name": doc["name"],
        "year_group": doc["year_group"],
    }


@router.get("/students/{student_id}")
async def org_student_detail(
    student_id: str,
    org: dict = Depends(get_current_org)
):
    """Get a single student profile — only if they belong to this org."""
    org_id = _org_id_from_token(org)
    student = await _assert_student_belongs_to_org(student_id, org_id)
    student = _serialize(student)
    student.pop("password", None)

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
            "student_name": student.get("name"),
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
            "student_name": student.get("name"),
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
            "name": student.get("name"),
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
        headers={"Content-Disposition": f"attachment; filename={filename}"}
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
            "student_name": student.get("name"),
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
    filename = f"{org_name}_results.{format}"

    if format == "csv":
        data = _build_csv(rows)
        return StreamingResponse(
            BytesIO(data),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    if format == "excel":
        buffer = _build_excel(rows)
        return StreamingResponse(
            buffer,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    if format == "pdf":
        buffer = _build_pdf(rows, title=f"Results — {org.get('organization_name', 'Organization')}")
        return StreamingResponse(
            buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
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

    doc = _serialize(doc)
    doc.pop("password", None)
    doc.pop("otp", None)
    doc.pop("otp_expiry", None)
    return doc


# ─── Internal PDF / CSV / Excel builders ─────────────────────────────────────

_COLUMNS = ["Student ID", "Student Name", "Year Group", "Quiz Title",
            "Score", "Percentage", "Time Taken", "Warnings", "Rank"]


def _row_values(row: dict) -> list:
    return [
        row.get("student_id"),
        row.get("student_name"),
        row.get("year_group"),
        row.get("quiz_title"),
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
        Paragraph(f"<b>{student.get('name', 'Student')}</b>", title_style),
        Spacer(1, 16),
        Paragraph(
            f"has successfully completed <b>{quiz.get('title', 'the quiz')}</b>",
            sub_style
        ),
    ]

    if org_name:
        story.append(Paragraph(f"from <b>{org_name}</b>", body_style))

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
