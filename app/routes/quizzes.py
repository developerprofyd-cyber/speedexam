from bson import ObjectId
from datetime import datetime
from fastapi import APIRouter, HTTPException, Query
from app.database.mongodb import db
from app.models.quiz import QuizCreate,CreateQuizResponse

router = APIRouter(
    prefix="/quizzes",
    tags=["Quizzes"]
)

from uuid import uuid4

@router.post("/create")
async def create_quiz(quiz: QuizCreate):

    quiz_data = quiz.model_dump()

    for question in quiz_data["questions"]:
        question["id"] = str(uuid4())

    result = await db.quizzes.insert_one(
        quiz_data
    )

    return {
        "message": "Quiz Created",
        "quiz_id": str(result.inserted_id)
    }
# get all quizzes
@router.get("/")
async def get_quizzes():
    quizzes = []
    cursor = db.quizzes.find()
    async for quiz in cursor:
        quiz["_id"] = str(quiz["_id"])
        quizzes.append(quiz)
    return quizzes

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

# get single quiz (with optional access control checks)
@router.get("/{quiz_id}")
async def get_quiz(
    quiz_id: str,
    user_role: str = Query(None), # "student" or "admin"
    student_id: str = Query(None)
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
    
    # Parse dates if they exist
    opens_at = quiz.get("access_opens")
    closes_at = quiz.get("access_closes")
    
    # If the user is a student, we enforce access restrictions
    if user_role == "student":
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

        # Check access type restrictions
        access_type = quiz.get("access_type", "Student Login Portal")
        if access_type == "Student Login Portal" and not student_id:
            raise HTTPException(
                status_code=403,
                detail="Access restricted: This quiz requires logging in through the Student Login Portal."
            )

    return quiz
@router.put("/{quiz_id}")
async def update_quiz(
    quiz_id: str,
    quiz: QuizCreate
):

    await db.quizzes.update_one(
        {"_id": ObjectId(quiz_id)},
        {
            "$set": quiz.dict()
        }
    )

    return {
        "message": "Quiz Updated"
    }
@router.delete("/{quiz_id}")
async def delete_quiz(
    quiz_id: str
):

    await db.quizzes.delete_one(
        {"_id": ObjectId(quiz_id)}
    )

    return {
        "message": "Quiz Deleted"
    }