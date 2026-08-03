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

        normalized_selected = _normalize_fill_blank_answer(selected, case_sensitive)

        return normalized_selected in {
            _normalize_fill_blank_answer(item, case_sensitive)
            for item in accepted_answers
        }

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
