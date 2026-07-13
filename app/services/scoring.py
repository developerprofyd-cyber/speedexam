from bson import ObjectId
from app.database.mongodb import db


def _normalize_fill_blank_answer(value: str, case_sensitive: bool = False):
    normalized = " ".join(str(value).strip().split())
    if case_sensitive:
        return normalized
    return normalized.lower()


def is_correct_answer(answer: dict, question: dict):
    selected = answer.get("selected_option", "")

    if question.get("question_type", "mcq") == "fill_blank":
        case_sensitive = question.get("case_sensitive", False)
        accepted_answers = question.get("acceptable_answers") or [
            question.get("correct_answer", "")
        ]

        normalized_selected = _normalize_fill_blank_answer(
            selected,
            case_sensitive
        )

        return normalized_selected in {
            _normalize_fill_blank_answer(item, case_sensitive)
            for item in accepted_answers
        }

    return selected == question.get("correct_answer")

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
