"""
Question bank rules: per-type validation, answer checking, and CSV import rows.

The bank is standalone — questions live in `bank_questions` and are not yet
read by the live quiz flow, which still scores 4-option MCQs embedded in a
quiz (`services/scoring.py`). `grade_answer` here is the grader for every
type so attaching bank questions to quizzes later doesn't need new rules.
"""

import re
from typing import Any, Optional

from app.core.html_sanitize import sanitize_html
from app.models.question_bank import QuestionIn

TYPE_LABELS: dict[str, str] = {
    "mcq_radio": "Multiple Choice (Radiobutton)",
    "mcq_dropdown": "Multiple Choice (Dropdown)",
    "multiple_correct": "Multiple Correct",
    "fill_blank": "Fill in the Blank",
    "matching": "Matching",
    "drag_match": "Drag and Match",
    "true_false": "True / False",
    "yes_no": "Yes / No",
    "all_correct": "All Correct",
    "essay": "Essay (Evaluated by Admin)",
    "audio": "Audio Answer (Evaluated by Admin)",
    "short_answer": "Type the Answer",
    "click_mark": "Click to Mark (number line / picture)",
    "tf_table": "True / False Table (several statements)",
}
_LABEL_TO_TYPE = {label.lower(): slug for slug, label in TYPE_LABELS.items()}
_LABEL_TO_TYPE.update({slug: slug for slug in TYPE_LABELS})

MANUAL_TYPES = {"essay", "audio"}
CHOICE_TYPES = {"mcq_radio", "mcq_dropdown", "multiple_correct", "all_correct"}

DEFAULT_DIFFICULTIES = [
    ("Easy", 1),
    ("Average", 2),
    ("Hard", 3),
    ("Smart Quest", 4),
    ("Master Quest", 5),
]


class QuestionError(ValueError):
    """A question that doesn't fit its type's shape (becomes a 400/422)."""


def resolve_type(raw: str) -> str:
    slug = _LABEL_TO_TYPE.get((raw or "").strip().lower())
    if not slug:
        raise QuestionError(f"Unknown question type: {raw!r}")
    return slug


_IMG_WITH_SRC = re.compile(r"<img\s[^>]*src\s*=\s*[\"'][^\"']+[\"']", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]*>")


def has_content(html: str) -> bool:
    """Text, or an image that still has a source after sanitising."""
    return bool(_TAGS.sub("", html or "").replace("&nbsp;", " ").strip()) or bool(_IMG_WITH_SRC.search(html or ""))


_BLANK_RE = re.compile(r"_{3,}|\[blank\]", re.IGNORECASE)


def count_blanks(text: str) -> int:
    """Blanks in a fill-in question are written ___ (3+ underscores) or [blank]."""
    return len(_BLANK_RE.findall(text or ""))


def _clean_options(options: list[str]) -> list[str]:
    cleaned = [sanitize_html(o).strip() for o in options]
    if any(not o for o in cleaned):
        raise QuestionError("Options cannot be empty")
    if len({o.lower() for o in cleaned}) != len(cleaned):
        raise QuestionError("Options must be different from each other")
    return cleaned


def normalize_question(q: QuestionIn) -> dict:
    """Validate `q` against its type and return the fields to store.

    Only the fields that belong to the type are kept, so switching a question's
    type never leaves a stale answer key behind.
    """
    doc: dict[str, Any] = {
        "type": q.type,
        "text": sanitize_html(q.text).strip(),
        "marks": q.marks,
        "negative_marks": q.negative_marks,
        "image_url": q.image_url or None,
        "explanation": sanitize_html(q.explanation).strip() if q.explanation else None,
        "tags": list(dict.fromkeys(t.strip().lower() for t in q.tags if t.strip())),
        "status": q.status,
        "manual_grading": q.type in MANUAL_TYPES,
        "read_aloud": q.read_aloud,
        "audio_url": q.audio_url or None,
        "layout": q.layout,
    }
    if not has_content(doc["text"]):
        raise QuestionError(
            "Question text is required. Images must be added with the image button "
            "(pasted base64 images are removed for safety)."
        )

    if q.type in ("mcq_radio", "mcq_dropdown", "multiple_correct", "all_correct"):
        options = _clean_options(q.options)
        if not 2 <= len(options) <= 12:
            raise QuestionError("Choice questions need between 2 and 12 options")
        if q.type == "all_correct":
            correct = list(range(len(options)))
        else:
            correct = sorted(set(q.correct_options))
            if not correct:
                raise QuestionError("Pick the correct option")
            if any(i < 0 or i >= len(options) for i in correct):
                raise QuestionError("A correct option index is out of range")
            if q.type != "multiple_correct" and len(correct) != 1:
                raise QuestionError("This type takes exactly one correct option")
            if q.type == "multiple_correct" and len(correct) == len(options):
                raise QuestionError("Not every option can be correct; use the All Correct type")
        doc.update(options=options, correct_options=correct)

    elif q.type in ("true_false", "yes_no"):
        if q.correct_bool is None:
            raise QuestionError("Say which answer is correct")
        options = ["True", "False"] if q.type == "true_false" else ["Yes", "No"]
        doc.update(options=options, correct_options=[0 if q.correct_bool else 1])

    elif q.type == "fill_blank":
        needed = count_blanks(q.text)
        if needed == 0:
            raise QuestionError("Mark each blank in the text with ___ (three underscores)")
        blanks = [[a.strip() for a in alts if a.strip()] for alts in q.blanks]
        if len(blanks) != needed:
            raise QuestionError(f"The text has {needed} blank(s) but {len(blanks)} answer set(s) were given")
        if any(not alts for alts in blanks):
            raise QuestionError("Every blank needs at least one accepted answer")
        doc.update(blanks=blanks, case_sensitive=q.case_sensitive)

    elif q.type in ("matching", "drag_match"):
        if len(q.pairs) < 2:
            raise QuestionError("Matching questions need at least 2 pairs")
        pairs = [
            {"left": sanitize_html(p.left).strip(), "right": sanitize_html(p.right).strip()}
            for p in q.pairs
        ]
        if len({p["left"].lower() for p in pairs}) != len(pairs):
            raise QuestionError("The left-hand items must be different from each other")
        doc.update(pairs=pairs)

    elif q.type == "tf_table":
        statements = [{"text": sanitize_html(s.text).strip(), "correct": s.correct} for s in q.statements]
        if len(statements) < 2:
            raise QuestionError("A True / False table needs at least 2 statements")
        if any(not s["text"] for s in statements):
            raise QuestionError("Statements cannot be empty")
        doc.update(statements=statements)

    elif q.type == "short_answer":
        accepted = [a.strip() for a in (q.blanks[0] if q.blanks else []) if a.strip()]
        if not accepted:
            raise QuestionError("Give at least one accepted answer")
        doc.update(blanks=[accepted], case_sensitive=q.case_sensitive)

    elif q.type == "click_mark":
        if q.mark_mode == "number_line":
            if q.line_max <= q.line_min:
                raise QuestionError("The number line's end must be greater than its start")
            if q.correct_value is None or not q.line_min <= q.correct_value <= q.line_max:
                raise QuestionError("The correct value must sit on the number line")
            doc.update(mark_mode="number_line", line_min=q.line_min, line_max=q.line_max,
                       line_step=q.line_step, correct_value=q.correct_value, tolerance=q.tolerance)
        elif q.mark_mode == "image":
            if not q.image_url:
                raise QuestionError("Upload the picture candidates will click on")
            if not q.hotspots:
                raise QuestionError("Mark the correct spot on the picture")
            doc.update(mark_mode="image", hotspots=[h.model_dump() for h in q.hotspots])
        else:
            raise QuestionError("Choose a number line or a picture")

    elif q.type == "essay":
        doc.update(max_words=q.max_words)

    elif q.type == "audio":
        doc.update(max_seconds=q.max_seconds)

    return doc


# ── Grading ───────────────────────────────────────────────────────────────────

def _norm(value: Any, case_sensitive: bool) -> str:
    text = " ".join(str(value or "").split())
    return text if case_sensitive else text.lower()


def grade_answer(question: dict, answer: Any) -> Optional[bool]:
    """Is `answer` fully correct? None for essay/audio, which an admin marks.

    Answer shapes by type:
      choice / true_false / yes_no  → list of selected option indexes
                                      (an int is accepted for single choice)
      fill_blank                    → list of strings, one per blank
      tf_table                      → [true, false, ...], one per statement
      short_answer                  → a string
      click_mark                    → number (number line) or {"x": %, "y": %} (picture)
      matching / drag_match         → {left: right}
    Scoring is all-or-nothing; a partly right answer is incorrect.
    """
    qtype = question.get("type")
    if qtype in MANUAL_TYPES:
        return None
    if answer is None:
        return False

    if qtype in CHOICE_TYPES or qtype in ("true_false", "yes_no"):
        selected = answer if isinstance(answer, (list, tuple, set)) else [answer]
        try:
            picked = sorted({int(i) for i in selected})
        except (TypeError, ValueError):
            return False
        return picked == sorted(question.get("correct_options") or [])

    if qtype == "fill_blank":
        given = answer if isinstance(answer, (list, tuple)) else [answer]
        expected = question.get("blanks") or []
        if len(given) != len(expected):
            return False
        cs = bool(question.get("case_sensitive"))
        return all(
            _norm(g, cs) in {_norm(a, cs) for a in alts}
            for g, alts in zip(given, expected)
        )

    if qtype == "tf_table":
        # all-or-nothing: every statement must be ticked, and ticked correctly
        expected = [bool(s["correct"]) for s in question.get("statements") or []]
        return isinstance(answer, list) and len(answer) == len(expected) and all(
            isinstance(a, bool) and a == e for a, e in zip(answer, expected)
        )

    if qtype == "short_answer":
        given = str(answer if not isinstance(answer, (list, tuple)) else (answer[0] if answer else "")).strip()
        cs = bool(question.get("case_sensitive"))
        for accepted in (question.get("blanks") or [[]])[0]:
            if _norm(given, cs) == _norm(accepted, cs):
                return True
            try:    # "4" and "4.0" are the same number
                if abs(float(given) - float(accepted)) < 1e-9:
                    return True
            except ValueError:
                pass
        return False

    if qtype == "click_mark":
        if question.get("mark_mode") == "number_line":
            try:
                value = float(answer)
            except (TypeError, ValueError):
                return False
            return abs(value - float(question.get("correct_value", 0))) <= float(question.get("tolerance") or 0) + 1e-9
        if not isinstance(answer, dict):
            return False
        try:
            x, y = float(answer["x"]), float(answer["y"])
        except (KeyError, TypeError, ValueError):
            return False
        # radius is a percentage of the picture's width and height (an ellipse on non-square pictures)
        return any(((x - h["x"]) / h["radius"]) ** 2 + ((y - h["y"]) / h["radius"]) ** 2 <= 1
                   for h in question.get("hotspots") or [])

    if qtype in ("matching", "drag_match"):
        if not isinstance(answer, dict):
            return False
        pairs = question.get("pairs") or []
        given = {_norm(k, False): _norm(v, False) for k, v in answer.items()}
        return len(given) == len(pairs) and all(
            given.get(_norm(p["left"], False)) == _norm(p["right"], False) for p in pairs
        )

    return False


# ── CSV import rows ───────────────────────────────────────────────────────────

IMPORT_COLUMNS = [
    "Section", "Question Type", "Question", "Option A", "Option B", "Option C",
    "Option D", "Correct Answer", "Marks", "Difficulty", "Explanation", "Tags",
]


def _letters_to_indexes(raw: str) -> list[int]:
    """'A' → [0]; 'A,C' or 'AC' → [0, 2]; '1,3' → [0, 2] (1-based numbers)."""
    raw = (raw or "").strip()
    if not raw:
        return []
    if re.fullmatch(r"[A-Za-z]+(\s*[,;|]\s*[A-Za-z]+)*", raw):
        return sorted({ord(c.upper()) - 65 for c in re.findall(r"[A-Za-z]", raw)})
    return sorted({int(n) - 1 for n in re.findall(r"\d+", raw)})


def row_to_question(row: dict[str, str]) -> QuestionIn:
    """Build a QuestionIn from one import row (header names as in IMPORT_COLUMNS).

    Answer column by type: choice → letters ("B", "A,C"); true/false and
    yes/no → True/False/Yes/No; fill in the blank → `;` between accepted
    alternatives and `|` between blanks ("4;four|7"); matching and drag-and-
    match → "left=right|left=right". Essay and audio need no answer.
    """
    qtype = resolve_type(row.get("Question Type", ""))
    text = (row.get("Question") or "").strip()
    answer = (row.get("Correct Answer") or "").strip()
    options = [
        (row.get(f"Option {c}") or "").strip() for c in "ABCDEFGH"
    ]
    options = [o for o in options if o]

    fields: dict[str, Any] = {"type": qtype, "text": text}
    marks = (row.get("Marks") or "").strip()
    if marks:
        fields["marks"] = float(marks)
    if (row.get("Explanation") or "").strip():
        fields["explanation"] = row["Explanation"].strip()
    if (row.get("Tags") or "").strip():
        fields["tags"] = [t for t in re.split(r"[,;|]", row["Tags"]) if t.strip()]

    if qtype in CHOICE_TYPES:
        fields["options"] = options
        fields["correct_options"] = _letters_to_indexes(answer) if qtype != "all_correct" else []
    elif qtype in ("true_false", "yes_no"):
        fields["correct_bool"] = answer.lower() in ("true", "yes", "t", "y", "1")
        if answer.lower() not in ("true", "false", "yes", "no", "t", "f", "y", "n", "1", "0"):
            raise QuestionError("Correct Answer must be True/False or Yes/No")
    elif qtype == "fill_blank":
        fields["blanks"] = [
            [a for a in blank.split(";")] for blank in answer.split("|")
        ] if answer else []
    elif qtype == "short_answer":
        fields["blanks"] = [[a for a in answer.split(";")]] if answer else []
    elif qtype in ("matching", "drag_match"):
        pairs = []
        for chunk in answer.split("|"):
            if "=" not in chunk:
                raise QuestionError("Matching answers look like left=right|left=right")
            left, right = chunk.split("=", 1)
            pairs.append({"left": left, "right": right})
        fields["pairs"] = pairs
    return QuestionIn(**fields)
