from datetime import datetime
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import DuplicateKeyError
from app.core.security import get_current_student
from app.database.mongodb import db
from app.services.results_visibility import results_visible
from app.services.quiz_schedule import SUBMIT_GRACE, enforce_quiz_access

from app.models.submission import (
    SubmissionCreate
)

from app.services.scoring import (
    calculate_score
)
from app.services.ranking_scheduler import schedule_ranking_regen

router = APIRouter(
    prefix="/submissions",
    tags=["Submissions"]
)



@router.post("/submit")
async def submit_quiz(
    submission: SubmissionCreate,
    token: dict = Depends(get_current_student),
):
    if not ObjectId.is_valid(submission.quiz_id):
        raise HTTPException(status_code=400, detail="Invalid Quiz ID format")

    quiz = await db.quizzes.find_one({"_id": ObjectId(submission.quiz_id)})
    if not quiz:
        raise HTTPException(status_code=404, detail="Quiz not found")

    existing_submission = await db.submissions.find_one({
        "quiz_id": submission.quiz_id,
        "student_id": submission.student_id
    })
    if existing_submission:
        raise HTTPException(
            status_code=400,
            detail="Quiz already submitted by this student"
        )

    # Fetch student to denormalize ranking scope fields onto submission, and to
    # enforce the same payment/licence/schedule gate as starting the attempt —
    # submission must never be reachable by a route that skips the start gate.
    user_id = token.get("user_id")
    if not ObjectId.is_valid(user_id or ""):
        raise HTTPException(status_code=401, detail="Invalid student identity")

    student = await db.users.find_one({
        "_id": ObjectId(user_id),
        "student_id": submission.student_id,
        "role": "student",
    })
    if not student:
        raise HTTPException(status_code=403, detail="You can only submit for your own student account")
    # Auto-submit fires right at the deadline, so allow a short grace — but no
    # more: once /quizzes/past publishes the answers nothing may be submitted.
    await enforce_quiz_access(quiz, student, close_grace=SUBMIT_GRACE)

    answers = [
        answer.normalized()
        for answer in submission.answers
    ]

    result = await calculate_score(
        submission.quiz_id,
        answers,
        submission.student_id,
    )

    payload = {
        "quiz_id": submission.quiz_id,
        "student_id": submission.student_id,
        "student_name": student.get("name") if student else None,
        # Denormalized so results still show a real title even if the quiz is
        # later deleted — the same reasoning as the other denormalized fields
        # below (student_name, country, state, ...).
        "quiz_title": quiz.get("title"),
        "answers": answers,
        "time_taken": submission.time_taken,
        "warnings": submission.warnings,
        "score": result["score"],
        "percentage": result["percentage"],
        "submitted_at": datetime.utcnow(),
        # Ranking scope fields — denormalized from student document
        "country": student.get("country") if student else None,
        "state": student.get("state") if student else None,
        "year_group": student.get("year_group") if student else None,
        "organization_id": student.get("organization_id") if student else None,
    }

    try:
        insert_result = await db.submissions.insert_one(payload)
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail="Quiz already submitted by this student")
    # Regenerate rankings off the request path — bursts of submissions for the
    # same quiz collapse into a single regen (see ranking_scheduler).
    schedule_ranking_regen(submission.quiz_id)

    response = {
        "message": "Quiz submitted successfully",
        "submission_id": str(insert_result.inserted_id),
    }

    if results_visible(quiz):
        response["score"] = result["score"]
        response["percentage"] = result["percentage"]
    else:
        response["results_pending"] = True
        response["results_release_at"] = quiz.get("results_release_at")
        response["message"] = (
            "Quiz submitted successfully. Your results will be available once "
            "your administrator releases them."
        )

    return response
