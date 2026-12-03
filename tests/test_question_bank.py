"""Question bank rules: per-type validation, grading and import rows (no database)."""

import pytest

from app.models.question_bank import QuestionIn
from app.services.question_bank import (
    QuestionError,
    grade_answer,
    normalize_question,
    row_to_question,
)


def q(**kw):
    return QuestionIn(**kw)


def test_mcq_needs_exactly_one_correct():
    with pytest.raises(QuestionError):
        normalize_question(q(type="mcq_radio", text="2+2?", options=["3", "4"], correct_options=[0, 1]))
    doc = normalize_question(q(type="mcq_radio", text="2+2?", options=["3", "4"], correct_options=[1]))
    assert doc["correct_options"] == [1]
    assert grade_answer(doc, 1) is True
    assert grade_answer(doc, [0]) is False


def test_multiple_correct_is_all_or_nothing_and_rejects_all_options():
    doc = normalize_question(
        q(type="multiple_correct", text="Primes?", options=["2", "3", "4"], correct_options=[0, 1])
    )
    assert grade_answer(doc, [1, 0]) is True
    assert grade_answer(doc, [0]) is False
    with pytest.raises(QuestionError):
        normalize_question(
            q(type="multiple_correct", text="x", options=["a", "b"], correct_options=[0, 1])
        )


def test_all_correct_marks_every_option():
    doc = normalize_question(q(type="all_correct", text="Even?", options=["2", "4", "6"]))
    assert doc["correct_options"] == [0, 1, 2]
    assert grade_answer(doc, [0, 1, 2]) is True


def test_true_false_and_yes_no():
    doc = normalize_question(q(type="true_false", text="Sky is blue", correct_bool=True))
    assert doc["options"] == ["True", "False"] and grade_answer(doc, 0) is True
    doc = normalize_question(q(type="yes_no", text="Is 2 odd?", correct_bool=False))
    assert doc["options"] == ["Yes", "No"] and grade_answer(doc, [1]) is True
    with pytest.raises(QuestionError):
        normalize_question(q(type="true_false", text="x"))


def test_fill_blank_counts_blanks_and_ignores_case():
    with pytest.raises(QuestionError):
        normalize_question(q(type="fill_blank", text="no blank here", blanks=[["x"]]))
    with pytest.raises(QuestionError):
        normalize_question(q(type="fill_blank", text="A ___ B ___", blanks=[["x"]]))
    doc = normalize_question(q(type="fill_blank", text="2+2=___", blanks=[["4", "four"]]))
    assert grade_answer(doc, ["Four"]) is True
    assert grade_answer(doc, ["5"]) is False


def test_matching():
    doc = normalize_question(
        q(type="matching", text="Match", pairs=[{"left": "Cat", "right": "Meow"}, {"left": "Dog", "right": "Woof"}])
    )
    assert grade_answer(doc, {"cat": "meow", "Dog": "Woof"}) is True
    assert grade_answer(doc, {"Cat": "Woof", "Dog": "Meow"}) is False
    with pytest.raises(QuestionError):
        normalize_question(q(type="drag_match", text="x", pairs=[{"left": "a", "right": "b"}]))


def test_essay_and_audio_are_manual():
    for t in ("essay", "audio"):
        doc = normalize_question(q(type=t, text="Explain"))
        assert doc["manual_grading"] is True
        assert grade_answer(doc, "anything") is None


def test_type_change_keeps_no_stale_answer_key():
    doc = normalize_question(q(type="essay", text="Explain", options=["a", "b"], correct_options=[0]))
    assert "options" not in doc and "correct_options" not in doc


def test_import_rows():
    mcq = row_to_question({"Question Type": "Multiple Correct", "Question": "Primes?",
                           "Option A": "2", "Option B": "3", "Option C": "4",
                           "Correct Answer": "A,B", "Marks": "2", "Tags": "numbers; primes"})
    assert mcq.correct_options == [0, 1] and mcq.marks == 2 and mcq.tags == ["numbers", " primes"]
    fb = row_to_question({"Question Type": "fill_blank", "Question": "1+1=___",
                          "Correct Answer": "2;two"})
    assert fb.blanks == [["2", "two"]]
    m = row_to_question({"Question Type": "Matching", "Question": "Match",
                         "Correct Answer": "a=1|b=2"})
    assert [p.left for p in m.pairs] == ["a", "b"]
    with pytest.raises(QuestionError):
        row_to_question({"Question Type": "Quiz Show", "Question": "x"})
