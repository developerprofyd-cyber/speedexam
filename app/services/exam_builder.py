"""
Turns the admin exam form (`models/exam.ExamCreate`) into a stored quiz and back.

The student side reads `quizzes` documents with an embedded `questions` list, so
questions picked from the question bank are *copied* into the exam when it is
saved. Later edits to a bank question do not silently change a live exam.

Every auto-gradable type can be used: single/multiple choice, true/false, yes/no,
fill in the blank, type the answer, matching, drag and match, and click to mark.
Essay and audio answers need a human marker, so they are refused with a message
that names them rather than being scored wrongly.

Single-answer choice questions keep their original shape (`question_type: "mcq"`,
`correct_answer` = option index). The other types are embedded with their bank
type and answer key, graded by `services/question_bank.grade_answer`, and are
cleaned for the candidate by `public_question` (the answer key never leaves the
server).
"""

import random
import secrets
from datetime import datetime
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException

from app.database.mongodb import db
from app.models.exam import ExamCreate

# Bank question types an exam can use today.
SINGLE_TYPES = ("mcq_radio", "mcq_dropdown", "true_false", "yes_no")
RICH_TYPES = ("multiple_correct", "all_correct", "fill_blank", "short_answer", "matching", "drag_match", "click_mark", "tf_table")
EXAM_TYPES = SINGLE_TYPES + RICH_TYPES
FORM_ASSIGNED_BY = "exam-form"     # marks the assignments this form manages


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


# ── Duration ──────────────────────────────────────────────────────────────────

def timer_fields(exam: ExamCreate, section_minutes: int) -> tuple[str, Optional[str]]:
    """(timer_mode, timer_value) as the attempt code expects them.

    overall      timer_value = total minutes
    per-question timer_value = seconds per question
    section      timer_value = total minutes (the sum of the sections' own timers)
    none         untimed
    """
    d = exam.duration
    if d == "untimed":
        return "none", None
    if d == "question":
        return "per-question", str(exam.question_seconds or 60)
    if d == "section":
        if section_minutes <= 0:
            raise _bad("Section wise timer needs a timer set on every section you pick questions from "
                       "(Settings > Sections).")
        return "section", str(section_minutes)
    hours, minutes = d.split(":")
    return "overall", str(int(hours) * 60 + int(minutes))


# ── Questions from the bank ───────────────────────────────────────────────────

_RICH_FIELDS = ("correct_options", "blanks", "case_sensitive", "pairs", "mark_mode", "line_min", "line_max",
                "line_step", "correct_value", "tolerance", "hotspots", "statements")


def embed_bank_question(doc: dict) -> dict:
    """A bank question in the shape the exam stores (and the player/scoring read)."""
    options = list(doc.get("options") or [])
    correct = (doc.get("correct_options") or [0])[0]
    out = {
        "id": str(doc["_id"]),
        "question_type": "mcq",
        "text": doc.get("text"),
        "options": options,
        "correct_answer": str(correct),
        "image_url": doc.get("image_url"),
        "marks": doc.get("marks", 1),
        "negative_marks": doc.get("negative_marks", 0),
        "bank_section_id": doc.get("section_id"),
        "direction_id": doc.get("direction_id"),
        "difficulty": doc.get("difficulty"),
        # Presentation: "Listen to the question" and "Picture with answers beside it".
        "read_aloud": bool(doc.get("read_aloud")),
        "audio_url": doc.get("audio_url"),
        "layout": doc.get("layout") or "stack",
    }
    if doc.get("type") in RICH_TYPES:
        out["question_type"] = doc["type"]
        out.pop("correct_answer")
        out.update({k: doc[k] for k in _RICH_FIELDS if k in doc})
    return out


# ── What a candidate may see ──────────────────────────────────────────────────

_SECRET_KEYS = ("correct_answer", "correct_options", "blanks", "correct_value", "tolerance", "hotspots", "pairs", "statements")


def public_question(q: dict) -> dict:
    """The question without its answer key. Matching types send the two columns
    (right-hand items shuffled the same way every time); fill-in sends the blank count."""
    out = {k: v for k, v in q.items() if k not in _SECRET_KEYS}
    qtype = q.get("question_type")
    if qtype in ("matching", "drag_match"):
        pairs = q.get("pairs") or []
        rights = [p["right"] for p in pairs]
        random.Random(f"{q.get('id')}:pairs").shuffle(rights)
        out["left_items"] = [p["left"] for p in pairs]
        out["right_items"] = rights
    elif qtype == "fill_blank":
        out["blank_count"] = len(q.get("blanks") or [])
    elif qtype == "tf_table":
        out["statement_items"] = [s["text"] for s in q.get("statements") or []]
    return out


def answer_summary(q: dict) -> Optional[str]:
    """The correct answer in words, for the admin's preview (None for single-answer MCQ)."""
    qtype = q.get("question_type")
    options = q.get("options") or []
    if qtype in ("multiple_correct", "all_correct"):
        return ", ".join(str(options[i]) for i in q.get("correct_options") or [] if i < len(options))
    if qtype == "fill_blank":
        return " | ".join(" / ".join(b) for b in q.get("blanks") or [])
    if qtype == "short_answer":
        return " / ".join((q.get("blanks") or [[]])[0])
    if qtype in ("matching", "drag_match"):
        return "; ".join(f"{p['left']} → {p['right']}" for p in q.get("pairs") or [])
    if qtype == "tf_table":
        return "; ".join(f"{s['text']} → {'True' if s['correct'] else 'False'}" for s in q.get("statements") or [])
    if qtype == "click_mark":
        if q.get("mark_mode") == "number_line":
            tol = q.get("tolerance") or 0
            return f"{q.get('correct_value')}" + (f" (±{tol})" if tol else "")
        return "A click inside the marked area of the picture"
    return None


def _check_usable(doc: dict) -> None:
    label = (doc.get("text") or "")[:50]
    if doc.get("status") != "published":
        raise _bad(f"Question “{label}” is a draft. Publish it first.")
    if doc.get("type") not in EXAM_TYPES:
        raise _bad(
            f"Question “{label}” is a {doc.get('type')} question, which exams can't use yet. "
            "Essay and audio answers need a human marker."
        )


async def with_directions(questions: list[dict]) -> list[dict]:
    """Copies each question's attached direction (the shared story / passage) into it, so the
    player can keep the passage beside every question that uses it."""
    oids = [ObjectId(d) for d in {q.get("direction_id") for q in questions} if d and ObjectId.is_valid(d)]
    found = {str(d["_id"]): d async for d in db.bank_directions.find({"_id": {"$in": oids}})} if oids else {}
    for q in questions:
        d = found.get(q.get("direction_id"))
        q["direction"] = {"id": str(d["_id"]), "title": d.get("title"), "text": d.get("text"), "image_url": d.get("image_url")} if d else None
    return questions


async def _with_section_names(questions: list[dict]) -> list[dict]:
    """Adds `section` (the bank section's name) to each embedded question, for the player's header."""
    oids = [ObjectId(s) for s in {q.get("bank_section_id") for q in questions} if s and ObjectId.is_valid(s)]
    names = {str(s["_id"]): s.get("name") async for s in db.bank_sections.find({"_id": {"$in": oids}}, {"name": 1})} if oids else {}
    for q in questions:
        q["section"] = names.get(q.get("bank_section_id"))
    return questions


async def resolve_questions(exam: ExamCreate) -> tuple[list[dict], int, int]:
    """(embedded questions, questions per candidate, total timer minutes of the sections used)."""
    questions, per_candidate, minutes = await _resolve_questions(exam)
    return await with_directions(await _with_section_names(questions)), per_candidate, minutes


async def _resolve_questions(exam: ExamCreate) -> tuple[list[dict], int, int]:
    section_minutes = 0

    async def _section_total(section_ids: list[str]) -> int:
        oids = [ObjectId(s) for s in section_ids if ObjectId.is_valid(s)]
        total = 0
        async for s in db.bank_sections.find({"_id": {"$in": oids}}, {"timer_minutes": 1}):
            total += s.get("timer_minutes") or 0
        return total

    if exam.question_picking == "manual":
        oids = []
        for qid in exam.question_ids:
            if not ObjectId.is_valid(qid):
                raise _bad("One of the picked questions is invalid")
            oids.append(ObjectId(qid))
        found = {str(d["_id"]): d async for d in db.bank_questions.find({"_id": {"$in": oids}})}
        out = []
        for qid in dict.fromkeys(exam.question_ids):          # keep the picked order, drop repeats
            doc = found.get(qid)
            if not doc:
                raise _bad("One of the picked questions no longer exists")
            _check_usable(doc)
            out.append(embed_bank_question(doc))
        sections = list({q["bank_section_id"] for q in out if q["bank_section_id"]})
        section_minutes = await _section_total(sections)
        return out, len(out), section_minutes

    # Auto pick: N questions from each chosen section.
    embedded: list[dict] = []
    per_candidate = 0
    section_ids: list[str] = []
    for rule in exam.pick_rules:
        if not ObjectId.is_valid(rule.section_id):
            raise _bad("Invalid section")
        section = await db.bank_sections.find_one({"_id": ObjectId(rule.section_id)}, {"name": 1})
        if not section:
            raise _bad("A chosen section no longer exists")
        pool = [d async for d in db.bank_questions.find(
            {"section_id": rule.section_id, "status": "published", "type": {"$in": list(EXAM_TYPES)}}
        )]
        if len(pool) < rule.count:
            raise _bad(
                f"Section “{section['name']}” has only {len(pool)} usable published question(s); "
                f"you asked for {rule.count}."
            )
        if exam.question_picking == "auto_same":
            pool = random.sample(pool, rule.count)           # decided once, same paper for everyone
        embedded.extend(embed_bank_question(d) for d in pool)   # auto_random keeps the whole pool
        per_candidate += rule.count
        section_ids.append(rule.section_id)
    return embedded, per_candidate, await _section_total(section_ids)


def candidate_questions(quiz: dict, student_id: Optional[str]) -> list[dict]:
    """The questions this candidate sits.

    "Auto pick, different questions for all candidates" stores the whole pool and
    each candidate gets their own fixed draw from it: the same candidate always
    gets the same paper (resume, refresh, scoring) and two candidates differ.
    Every other exam returns all its questions.
    """
    questions = quiz.get("questions") or []
    if quiz.get("question_picking") != "auto_random" or not student_id:
        return questions
    rng = random.Random(f"{quiz.get('_id')}:{student_id}")
    chosen: list[dict] = []
    for rule in quiz.get("pick_rules") or []:
        pool = [q for q in questions if q.get("bank_section_id") == rule["section_id"]]
        chosen.extend(rng.sample(pool, min(rule["count"], len(pool))))
    return chosen


# ── Building the document ─────────────────────────────────────────────────────

async def build_quiz_fields(exam: ExamCreate) -> dict:
    questions, per_candidate, section_minutes = await resolve_questions(exam)
    timer_mode, timer_value = timer_fields(exam, section_minutes)
    specific = exam.availability == "specific"
    return {
        "title": exam.name,
        "description": exam.description,
        "level": (exam.level or "").strip() or None,
        "session": (exam.session or "").strip() or None,
        "access_type": "Student Login Portal",
        "access_opens": exam.access_opens if specific else None,
        "access_closes": exam.access_closes if specific else None,
        "availability": exam.availability,
        "daily_slot": exam.daily_slot.model_dump(),
        "timer_mode": timer_mode,
        "timer_value": timer_value,
        "negative_marking": exam.negative_marks.model_dump(),
        "question_picking": exam.question_picking,
        "pick_rules": [r.model_dump() for r in exam.pick_rules] if exam.question_picking != "manual" else [],
        "section_attempt_limit": exam.section_attempt_limit,
        "questions": questions,
        "question_count": per_candidate,
        "assign_to": exam.assign_to,
        "series_id": exam.series_id if exam.assign_to == "series" else None,
        "price": exam.price.model_dump(),
        "settings": exam.to_quiz_settings(),
    }


async def _valid_groups(group_ids: list[str]) -> list[str]:
    oids = []
    for g in dict.fromkeys(group_ids):
        if not ObjectId.is_valid(g):
            raise _bad("Invalid group")
        oids.append(ObjectId(g))
    if oids and await db.groups.count_documents({"_id": {"$in": oids}}) != len(oids):
        raise _bad("One of the selected groups no longer exists")
    return [str(o) for o in oids]


async def _valid_candidates(student_ids: list[str]) -> list[str]:
    ids = list(dict.fromkeys(student_ids))
    if ids and await db.users.count_documents({"role": "student", "student_id": {"$in": ids}}) != len(ids):
        raise _bad("One of the selected candidates no longer exists")
    return ids


async def validate_audience(exam: ExamCreate) -> tuple[list[str], list[str]]:
    return await _valid_groups(exam.group_ids), await _valid_candidates(exam.candidate_ids)


async def sync_assignments(
    quiz_id: str,
    groups: list[str],
    candidates: list[str],
    level: Optional[str],
    session: Optional[str],
    assign_to: str,
) -> None:
    """Make the quiz's assignments match the form. Assignments added by hand through
    /quizzes/{id}/assign (assigned_by is not ours) are left alone. Link exams use
    their public token instead of audience assignments."""
    now = datetime.utcnow().isoformat()
    await db.quiz_assignments.delete_many({"quiz_id": quiz_id, "assigned_by": {"$in": [FORM_ASSIGNED_BY, "system"]}, "target_type": {"$in": ["group", "individual", "level"]}})
    docs = []
    if assign_to != "links":
        if groups:
            docs.append({"quiz_id": quiz_id, "target_type": "group", "target_ids": groups})
        if candidates:
            docs.append({"quiz_id": quiz_id, "target_type": "individual", "target_ids": candidates})
        if level:
            lvl = {"quiz_id": quiz_id, "target_type": "level", "target_ids": [level]}
            if session:
                lvl["session_filter"] = session
            docs.append(lvl)
    for d in docs:
        d.update(assigned_by=FORM_ASSIGNED_BY if d["target_type"] != "level" else "system", assigned_at=now)
    if docs:
        await db.quiz_assignments.insert_many(docs)


def new_public_token() -> str:
    return secrets.token_urlsafe(9)


# ── Reading back ──────────────────────────────────────────────────────────────

def duration_label(quiz: dict) -> str:
    mode, value = quiz.get("timer_mode") or "none", quiz.get("timer_value")
    if mode in ("overall", "section") and str(value).isdigit():
        minutes = int(value)
        label = f"{minutes // 60:02d}:{minutes % 60:02d}"
        return label if mode == "overall" else f"{label} (sections)"
    if mode == "per-question":
        return f"{value}s per question"
    return "Untimed"


def summarize(quiz: dict, attempts: int = 0, created_by: Optional[str] = None) -> dict:
    """One row of the Exams table."""
    price = quiz.get("price") or {"type": "free"}
    assign_to = quiz.get("assign_to") or "groups"
    return {
        "id": str(quiz["_id"]),
        "name": quiz.get("title"),
        "duration": duration_label(quiz),
        "questions": quiz.get("question_count") if quiz.get("question_count") is not None else len(quiz.get("questions") or []),
        "assign": {"groups": "group", "links": "link", "series": "series"}.get(assign_to, "group"),
        "price": price.get("type", "free"),
        "availability": "Specific Time" if quiz.get("availability") == "specific" or quiz.get("access_opens") else "Always Available",
        "created_by": created_by,
        "attempts": attempts,
        "created_at": quiz["created_at"].isoformat() + "Z" if isinstance(quiz.get("created_at"), datetime) else quiz.get("created_at"),
    }
