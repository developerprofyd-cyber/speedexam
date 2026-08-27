from bson import ObjectId
from app.database.mongodb import db


def is_correct_answer(answer: dict, question: dict):
    selected = answer.get("selected_option", "")

    # mcq: correct_answer is an index ("0"-"3"); selected_option may be
    # either that same index OR the literal option text depending on frontend.
    # Accept both so we're resilient either way.
    correct_index = question.get("correct_answer", "")
    options = question.get("options") or []

    correct_value = None
    if correct_index.isdigit() and int(correct_index) < len(options):
        correct_value = options[int(correct_index)]

    return selected == correct_index or (correct_value is not None and selected == correct_value)
async def calculate_score(
    quiz_id: str,
    answers: list
):

    quiz = await db.quizzes.find_one(
        {"_id": ObjectId(quiz_id)}
    )

    score = 0

    for answer in answers:

        question = next(
            (
                q
                for q in quiz["questions"]
                if q["id"] == answer["question_id"]
            ),
            None
        )

        if question:

            if is_correct_answer(answer, question):
                score += question["marks"]

    total_marks = sum(
        q["marks"]
        for q in quiz["questions"]
    )

    percentage = (
        score / total_marks
    ) * 100

    return {
        "score": score,
        "percentage": round(
            percentage,
            2
        )
    }
