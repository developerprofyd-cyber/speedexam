from bson import ObjectId
from app.database.mongodb import db
import json

from app.services.exam_builder import candidate_questions
from app.services.question_bank import grade_answer


def _rich_value(raw: str, qtype: str):
    """The stored answer string as the shape `grade_answer` expects.

    The player stores every answer in `selected_option` as a string: option
    indexes as JSON ("[0,2]"), fill-in as a JSON list, matching as a JSON object,
    a picture click as {"x":..,"y":..} and a number-line mark or typed answer as plain text.
    """
    if qtype in ("short_answer",) or (qtype == "click_mark" and not raw.startswith("{")):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return None


def is_correct_answer(answer: dict, question: dict) -> bool:
    """True when `answer` picks the question's correct option.

    Types other than single-answer choice are graded by `grade_answer`.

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

    qtype = question.get("question_type")
    if qtype and qtype != "mcq":
        return bool(grade_answer({**question, "type": qtype}, _rich_value(selected, qtype)))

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


def _was_answered(answer) -> bool:
    if not answer:
        return False
    selected = answer.get("selected_option")
    return selected is not None and str(selected).strip() not in ("", "[]", "{}", "null")


def negative_for(question: dict, negative: dict | None) -> float:
    """Marks taken off for a wrong answer to `question` under the exam's rule."""
    mode = (negative or {}).get("mode", "none")
    if mode == "percent":
        return (question.get("marks", 1) or 0) * ((negative or {}).get("percent") or 0) / 100
    if mode == "question_bank":
        return question.get("negative_marks", 0) or 0
    return 0


async def calculate_score(
    quiz_id: str,
    answers: list,
    student_id: str | None = None,
):
    """Score an attempt.

    A right answer earns the question's marks. A wrong answer loses the exam's
    negative marks (none unless the exam sets them); an unanswered question
    neither earns nor loses. The total never goes below zero.

    `student_id` selects that candidate's own question set for exams that draw a
    different random paper per candidate; without it every question counts.
    """
    quiz = await db.quizzes.find_one(
        {"_id": ObjectId(quiz_id)}
    )
    questions = candidate_questions(quiz, student_id) if quiz else []
    negative = (quiz or {}).get("negative_marking")
    by_question = _one_answer_per_question(answers)

    score = 0
    total_marks = 0
    for question in questions:
        marks = question.get("marks", 1) or 0
        total_marks += marks
        answer = by_question.get(question.get("id"))
        if not _was_answered(answer):
            continue
        if is_correct_answer(answer, question):
            score += marks
        else:
            score -= negative_for(question, negative)

    score = max(0, round(score, 2))
    if score == int(score):
        score = int(score)
    percentage = (score / total_marks) * 100 if total_marks else 0

    return {
        "score": score,
        "percentage": round(
            percentage,
            2
        )
    }
