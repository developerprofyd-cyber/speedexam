from bson import ObjectId
from app.database.mongodb import db


def is_correct_answer(answer: dict, question: dict) -> bool:
    """True when `answer` picks the question's correct option.

    `correct_answer` is stored as the option's index ("0"-"3"). The quiz page
    submits the option's *text*; older clients submitted the index. The two
    used to be accepted side by side, which misgraded numeric options: with
    options ["3", "1", "0", "2"] and the answer at index "2", picking the text
    "2" (index 3, wrong) matched the index and scored. Now a value that is the
    text of an option is always judged as that option; only a value matching
    no option text is read as an index.
    """
    selected = answer.get("selected_option")
    if selected is None:
        return False
    selected = str(selected).strip()

    options = [str(o).strip() for o in (question.get("options") or [])]
    correct_index = str(question.get("correct_answer", "")).strip()
    if not correct_index.isdigit() or int(correct_index) >= len(options):
        return False
    correct_index_int = int(correct_index)

    if selected in options:
        # Duplicate option texts can't be told apart — any copy of the correct
        # text counts, which is the only fair reading.
        return selected == options[correct_index_int]
    return selected.isdigit() and int(selected) == correct_index_int


def _one_answer_per_question(answers: list) -> dict:
    """{question_id: answer}. The last answer given for a question wins.

    Scoring every entry let a client send all four options (or the right one
    ten times) for each question and collect the marks for each.
    """
    by_question: dict = {}
    for answer in answers or []:
        qid = answer.get("question_id") if isinstance(answer, dict) else None
        if qid:
            by_question[qid] = answer
    return by_question


async def calculate_score(
    quiz_id: str,
    answers: list
):
    quiz = await db.quizzes.find_one(
        {"_id": ObjectId(quiz_id)}
    )
    questions = (quiz or {}).get("questions") or []
    by_question = _one_answer_per_question(answers)

    score = 0
    total_marks = 0
    for question in questions:
        marks = question.get("marks", 1) or 0
        total_marks += marks
        answer = by_question.get(question.get("id"))
        if answer and is_correct_answer(answer, question):
            score += marks

    percentage = (score / total_marks) * 100 if total_marks else 0

    return {
        "score": score,
        "percentage": round(
            percentage,
            2
        )
    }
