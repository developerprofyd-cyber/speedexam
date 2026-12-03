"""
Admin question bank.

Standalone store for questions and the things they hang off:

  /question-bank/meta          question types, import columns, defaults
  /question-bank/sections      topic / level groupings (optional section timer)
  /question-bank/directions    shared passages shown above several questions
  /question-bank/difficulties  difficulty levels and their weights
  /question-bank/questions     the questions, all eleven types; search,
                               bulk actions, duplicate, CSV/XLSX import, CSV export

Everything here is admin-only. The live quiz flow does not read this bank yet
(see `services/question_bank.py`).
"""

import csv
import io
import re
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from app.core.html_sanitize import sanitize_html
from app.core.security import get_current_admin
from app.database.mongodb import db
from app.models.question_bank import (
    BulkQuestionAction,
    DifficultyIn,
    DifficultyUpdate,
    DirectionIn,
    DirectionUpdate,
    QuestionIn,
    QuestionUpdate,
    SectionIn,
    SectionUpdate,
)
from app.services.question_bank import (
    DEFAULT_DIFFICULTIES,
    IMPORT_COLUMNS,
    TYPE_LABELS,
    QuestionError,
    normalize_question,
    row_to_question,
)

router = APIRouter(
    prefix="/question-bank",
    tags=["Question bank"],
    dependencies=[Depends(get_current_admin)],
)

MAX_IMPORT_ROWS = 2000
MAX_IMPORT_BYTES = 5 * 1024 * 1024


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _oid(value: str, what: str = "ID") -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail=f"Invalid {what}")
    return ObjectId(value)


def _escape_regex(text: str) -> str:
    return re.escape(text.strip())


async def _unique_name(coll, name: str, exclude: Optional[ObjectId] = None) -> None:
    """Case-insensitive duplicate-name guard shared by sections and difficulties."""
    query: dict = {"name_key": name.strip().lower()}
    if exclude:
        query["_id"] = {"$ne": exclude}
    if await coll.find_one(query, {"_id": 1}):
        raise HTTPException(status_code=400, detail=f"“{name.strip()}” already exists")


async def _ensure_default_difficulties() -> None:
    """First use seeds Easy…Master Quest so the question form has levels."""
    if await db.bank_difficulties.estimated_document_count():
        return
    for name, weight in DEFAULT_DIFFICULTIES:
        try:
            await db.bank_difficulties.insert_one(
                {"name": name, "name_key": name.lower(), "weight": weight,
                 "created_at": _now(), "updated_at": _now()}
            )
        except DuplicateKeyError:
            pass  # another request seeded it first


async def _counts(field: str) -> dict:
    """{id_or_name: question count} for a question field."""
    out: dict = {}
    async for row in db.bank_questions.aggregate(
        [{"$group": {"_id": f"${field}", "n": {"$sum": 1}}}]
    ):
        out[row["_id"]] = row["n"]
    return out


def _ser_section(doc: dict, count: int = 0) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "description": doc.get("description"),
        "timer_minutes": doc.get("timer_minutes"),
        "question_count": count,
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def _ser_direction(doc: dict, count: int = 0) -> dict:
    return {
        "id": str(doc["_id"]),
        "title": doc["title"],
        "text": doc.get("text"),
        "image_url": doc.get("image_url"),
        "question_count": count,
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def _ser_difficulty(doc: dict, count: int = 0) -> dict:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "weight": doc.get("weight", 1),
        "question_count": count,
    }


def _ser_question(doc: dict, sections: dict, directions: dict) -> dict:
    out = {k: v for k, v in doc.items() if k not in ("_id", "section_id", "direction_id", "text_plain")}
    out["id"] = str(doc["_id"])
    out["type_label"] = TYPE_LABELS.get(doc.get("type"), doc.get("type"))
    sid, did = doc.get("section_id"), doc.get("direction_id")
    out["section_id"] = sid
    out["section"] = sections.get(sid)
    out["direction_id"] = did
    out["direction"] = directions.get(did)
    return out


async def _name_maps() -> tuple[dict, dict]:
    sections = {str(d["_id"]): d["name"] async for d in db.bank_sections.find({}, {"name": 1})}
    directions = {str(d["_id"]): d["title"] async for d in db.bank_directions.find({}, {"title": 1})}
    return sections, directions


async def _build_question_doc(payload: QuestionIn) -> dict:
    """Validate a payload, check its references, and return the document body."""
    try:
        doc = normalize_question(payload)
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if payload.section_id:
        if not await db.bank_sections.find_one({"_id": _oid(payload.section_id, "section ID")}, {"_id": 1}):
            raise HTTPException(status_code=400, detail="Section not found")
    if payload.direction_id:
        if not await db.bank_directions.find_one({"_id": _oid(payload.direction_id, "direction ID")}, {"_id": 1}):
            raise HTTPException(status_code=400, detail="Direction not found")
    if payload.difficulty:
        await _ensure_default_difficulties()
        match = await db.bank_difficulties.find_one(
            {"name_key": payload.difficulty.strip().lower()}, {"name": 1}
        )
        if not match:
            raise HTTPException(status_code=400, detail=f"Unknown difficulty “{payload.difficulty}”")
        doc["difficulty"] = match["name"]
    else:
        doc["difficulty"] = None

    doc["section_id"] = payload.section_id or None
    doc["direction_id"] = payload.direction_id or None
    return doc


# ── Meta ──────────────────────────────────────────────────────────────────────

@router.get("/meta")
async def bank_meta():
    await _ensure_default_difficulties()
    return {
        "question_types": [{"value": k, "label": v} for k, v in TYPE_LABELS.items()],
        "import_columns": IMPORT_COLUMNS,
        "statuses": ["published", "draft"],
    }


# ── Sections ──────────────────────────────────────────────────────────────────

@router.get("/sections")
async def list_sections():
    counts = await _counts("section_id")
    return [
        _ser_section(d, counts.get(str(d["_id"]), 0))
        async for d in db.bank_sections.find().sort("_id", -1)
    ]


@router.post("/sections", status_code=201)
async def create_section(payload: SectionIn):
    await _unique_name(db.bank_sections, payload.name)
    doc = {
        "name": payload.name.strip(),
        "name_key": payload.name.strip().lower(),
        "description": payload.description,
        "timer_minutes": payload.timer_minutes,
        "created_at": _now(),
        "updated_at": _now(),
    }
    try:
        doc["_id"] = (await db.bank_sections.insert_one(doc)).inserted_id
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail=f"“{doc['name']}” already exists")
    return _ser_section(doc)


@router.put("/sections/{section_id}")
async def update_section(section_id: str, payload: SectionUpdate):
    oid = _oid(section_id, "section ID")
    if not await db.bank_sections.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Section not found")
    updates = payload.model_dump(exclude_unset=True)
    if "name" in updates and updates["name"] is not None:
        await _unique_name(db.bank_sections, updates["name"], oid)
        updates["name"] = updates["name"].strip()
        updates["name_key"] = updates["name"].lower()
    if updates:
        updates["updated_at"] = _now()
        try:
            await db.bank_sections.update_one({"_id": oid}, {"$set": updates})
        except DuplicateKeyError:
            raise HTTPException(status_code=400, detail="That section name already exists")
    doc = await db.bank_sections.find_one({"_id": oid})
    return _ser_section(doc, await db.bank_questions.count_documents({"section_id": section_id}))


@router.delete("/sections/{section_id}")
async def delete_section(section_id: str, move_questions_to_none: bool = Query(False)):
    """Refuses while questions use the section, unless the caller opts in to
    leaving those questions without a section."""
    oid = _oid(section_id, "section ID")
    in_use = await db.bank_questions.count_documents({"section_id": section_id})
    if in_use and not move_questions_to_none:
        raise HTTPException(
            status_code=409,
            detail=f"{in_use} question(s) use this section. Move them first, or pass move_questions_to_none=true.",
        )
    result = await db.bank_sections.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Section not found")
    if in_use:
        await db.bank_questions.update_many({"section_id": section_id}, {"$set": {"section_id": None}})
    return {"message": "Section deleted", "questions_unassigned": in_use}


# ── Directions ────────────────────────────────────────────────────────────────

@router.get("/directions")
async def list_directions():
    counts = await _counts("direction_id")
    return [
        _ser_direction(d, counts.get(str(d["_id"]), 0))
        async for d in db.bank_directions.find().sort("_id", -1)
    ]


@router.get("/directions/{direction_id}")
async def get_direction(direction_id: str):
    doc = await db.bank_directions.find_one({"_id": _oid(direction_id, "direction ID")})
    if not doc:
        raise HTTPException(status_code=404, detail="Direction not found")
    return _ser_direction(doc, await db.bank_questions.count_documents({"direction_id": direction_id}))


@router.post("/directions", status_code=201)
async def create_direction(payload: DirectionIn):
    doc = {
        "title": payload.title.strip(),
        "text": sanitize_html(payload.text) if payload.text else None,
        "image_url": payload.image_url or None,
        "created_at": _now(),
        "updated_at": _now(),
    }
    doc["_id"] = (await db.bank_directions.insert_one(doc)).inserted_id
    return _ser_direction(doc)


@router.put("/directions/{direction_id}")
async def update_direction(direction_id: str, payload: DirectionUpdate):
    oid = _oid(direction_id, "direction ID")
    if not await db.bank_directions.find_one({"_id": oid}, {"_id": 1}):
        raise HTTPException(status_code=404, detail="Direction not found")
    updates = payload.model_dump(exclude_unset=True)
    if updates.get("title"):
        updates["title"] = updates["title"].strip()
    if updates.get("text"):
        updates["text"] = sanitize_html(updates["text"])
    if updates:
        updates["updated_at"] = _now()
        await db.bank_directions.update_one({"_id": oid}, {"$set": updates})
    doc = await db.bank_directions.find_one({"_id": oid})
    return _ser_direction(doc, await db.bank_questions.count_documents({"direction_id": direction_id}))


@router.delete("/directions/{direction_id}")
async def delete_direction(direction_id: str, unlink_questions: bool = Query(False)):
    oid = _oid(direction_id, "direction ID")
    in_use = await db.bank_questions.count_documents({"direction_id": direction_id})
    if in_use and not unlink_questions:
        raise HTTPException(
            status_code=409,
            detail=f"{in_use} question(s) use this direction. Unlink them first, or pass unlink_questions=true.",
        )
    result = await db.bank_directions.delete_one({"_id": oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Direction not found")
    if in_use:
        await db.bank_questions.update_many({"direction_id": direction_id}, {"$set": {"direction_id": None}})
    return {"message": "Direction deleted", "questions_unlinked": in_use}


# ── Difficulties ──────────────────────────────────────────────────────────────

@router.get("/difficulties")
async def list_difficulties():
    await _ensure_default_difficulties()
    counts = await _counts("difficulty")
    return [
        _ser_difficulty(d, counts.get(d["name"], 0))
        async for d in db.bank_difficulties.find().sort([("weight", 1), ("_id", 1)])
    ]


@router.post("/difficulties", status_code=201)
async def create_difficulty(payload: DifficultyIn):
    await _ensure_default_difficulties()
    await _unique_name(db.bank_difficulties, payload.name)
    doc = {
        "name": payload.name.strip(),
        "name_key": payload.name.strip().lower(),
        "weight": payload.weight,
        "created_at": _now(),
        "updated_at": _now(),
    }
    try:
        doc["_id"] = (await db.bank_difficulties.insert_one(doc)).inserted_id
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail=f"“{doc['name']}” already exists")
    return _ser_difficulty(doc)


@router.put("/difficulties/{difficulty_id}")
async def update_difficulty(difficulty_id: str, payload: DifficultyUpdate):
    """Renaming also renames it on every question that uses it."""
    oid = _oid(difficulty_id, "difficulty ID")
    current = await db.bank_difficulties.find_one({"_id": oid})
    if not current:
        raise HTTPException(status_code=404, detail="Difficulty not found")
    updates = payload.model_dump(exclude_unset=True)
    renamed_to = None
    if updates.get("name"):
        await _unique_name(db.bank_difficulties, updates["name"], oid)
        updates["name"] = updates["name"].strip()
        updates["name_key"] = updates["name"].lower()
        renamed_to = updates["name"]
    if updates:
        updates["updated_at"] = _now()
        try:
            await db.bank_difficulties.update_one({"_id": oid}, {"$set": updates})
        except DuplicateKeyError:
            raise HTTPException(status_code=400, detail="That difficulty name already exists")
        if renamed_to and renamed_to != current["name"]:
            await db.bank_questions.update_many(
                {"difficulty": current["name"]}, {"$set": {"difficulty": renamed_to}}
            )
    doc = await db.bank_difficulties.find_one({"_id": oid})
    return _ser_difficulty(doc, await db.bank_questions.count_documents({"difficulty": doc["name"]}))


@router.delete("/difficulties/{difficulty_id}")
async def delete_difficulty(difficulty_id: str):
    oid = _oid(difficulty_id, "difficulty ID")
    current = await db.bank_difficulties.find_one({"_id": oid})
    if not current:
        raise HTTPException(status_code=404, detail="Difficulty not found")
    in_use = await db.bank_questions.count_documents({"difficulty": current["name"]})
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"{in_use} question(s) use this difficulty. Change them first.",
        )
    await db.bank_difficulties.delete_one({"_id": oid})
    return {"message": "Difficulty deleted"}


# ── Questions ─────────────────────────────────────────────────────────────────

@router.get("/questions")
async def list_questions(
    q: Optional[str] = Query(None, description="Search question text"),
    section_id: Optional[str] = None,
    direction_id: Optional[str] = None,
    difficulty: Optional[str] = None,
    type: Optional[str] = None,
    status: Optional[str] = Query(None, pattern="^(published|draft)$"),
    tag: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
):
    query: dict = {}
    if q and q.strip():
        query["text"] = {"$regex": _escape_regex(q), "$options": "i"}
    if section_id:
        # "none" finds questions that have no section.
        query["section_id"] = None if section_id == "none" else section_id
    if direction_id:
        query["direction_id"] = None if direction_id == "none" else direction_id
    if difficulty:
        query["difficulty"] = difficulty
    if type:
        if type not in TYPE_LABELS:
            raise HTTPException(status_code=400, detail="Unknown question type")
        query["type"] = type
    if status:
        query["status"] = status
    if tag:
        query["tags"] = tag.strip().lower()

    total = await db.bank_questions.count_documents(query)
    sections, directions = await _name_maps()
    items = [
        _ser_question(d, sections, directions)
        async for d in db.bank_questions.find(query)
        .sort("_id", -1)
        .skip((page - 1) * page_size)
        .limit(page_size)
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/questions", status_code=201)
async def create_question(payload: QuestionIn, admin: dict = Depends(get_current_admin)):
    doc = await _build_question_doc(payload)
    doc["created_at"] = doc["updated_at"] = _now()
    doc["created_by"] = admin.get("sub") or admin.get("user_id")
    doc["_id"] = (await db.bank_questions.insert_one(doc)).inserted_id
    sections, directions = await _name_maps()
    return _ser_question(doc, sections, directions)


@router.post("/questions/bulk")
async def bulk_questions(payload: BulkQuestionAction):
    ids = [_oid(i, "question ID") for i in payload.ids]
    flt = {"_id": {"$in": ids}}
    if payload.action == "delete":
        res = await db.bank_questions.delete_many(flt)
        return {"affected": res.deleted_count}
    if payload.action == "move":
        if payload.section_id and not await db.bank_sections.find_one(
            {"_id": _oid(payload.section_id, "section ID")}, {"_id": 1}
        ):
            raise HTTPException(status_code=400, detail="Section not found")
        res = await db.bank_questions.update_many(
            flt, {"$set": {"section_id": payload.section_id or None, "updated_at": _now()}}
        )
    else:
        res = await db.bank_questions.update_many(
            flt,
            {"$set": {"status": "published" if payload.action == "publish" else "draft",
                      "updated_at": _now()}},
        )
    return {"affected": res.matched_count}


@router.get("/questions/export")
async def export_questions(
    section_id: Optional[str] = None,
    status: Optional[str] = Query(None, pattern="^(published|draft)$"),
):
    """CSV in the same layout the importer reads, so an export can be re-imported."""
    query: dict = {}
    if section_id:
        query["section_id"] = None if section_id == "none" else section_id
    if status:
        query["status"] = status
    sections, _ = await _name_maps()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(IMPORT_COLUMNS)
    async for d in db.bank_questions.find(query).sort("_id", 1):
        writer.writerow(_question_to_row(d, sections))
    buf.seek(0)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return StreamingResponse(
        iter(["﻿" + buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="questions-{stamp}.csv"'},
    )


def _csv_safe(value) -> str:
    """Stop spreadsheet formula injection in exported cells."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _question_to_row(d: dict, sections: dict) -> list:
    qtype = d.get("type")
    options = list(d.get("options") or [])
    if qtype in ("true_false", "yes_no"):
        options = []
    cells = (options + [""] * 4)[:4]
    if qtype in ("mcq_radio", "mcq_dropdown", "multiple_correct"):
        answer = ",".join(chr(65 + i) for i in d.get("correct_options", []))
    elif qtype == "all_correct":
        answer = ""
    elif qtype in ("true_false", "yes_no"):
        positive = (d.get("correct_options") or [0])[0] == 0
        answer = ("True" if positive else "False") if qtype == "true_false" else ("Yes" if positive else "No")
    elif qtype == "fill_blank":
        answer = "|".join(";".join(alts) for alts in d.get("blanks", []))
    elif qtype in ("matching", "drag_match"):
        answer = "|".join(f"{p['left']}={p['right']}" for p in d.get("pairs", []))
    else:
        answer = ""
    return [_csv_safe(v) for v in [
        sections.get(d.get("section_id"), ""),
        TYPE_LABELS.get(qtype, qtype),
        d.get("text", ""),
        *cells,
        answer,
        d.get("marks", 1),
        d.get("difficulty") or "",
        d.get("explanation") or "",
        ",".join(d.get("tags", [])),
    ]]


@router.post("/questions/import")
async def import_questions(
    file: UploadFile = File(...),
    publish: bool = Query(False, description="Import as published instead of draft"),
    admin: dict = Depends(get_current_admin),
):
    """Import from CSV or XLSX (columns as in /meta → import_columns).

    Valid rows are saved even when others fail; the response lists each failed
    row with its reason. Unknown sections are created; unknown difficulties
    are rejected. Nothing is saved from a file that has no valid rows.
    """
    raw = await file.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="File is larger than 5 MB")
    rows = _read_table(file.filename or "", raw)
    if not rows:
        raise HTTPException(status_code=400, detail="The file has no data rows")
    if len(rows) > MAX_IMPORT_ROWS:
        raise HTTPException(status_code=400, detail=f"Import at most {MAX_IMPORT_ROWS} rows at a time")

    await _ensure_default_difficulties()
    difficulty_names = {d["name_key"]: d["name"] async for d in db.bank_difficulties.find({}, {"name": 1, "name_key": 1})}
    section_ids = {d["name_key"]: str(d["_id"]) async for d in db.bank_sections.find({}, {"name_key": 1})}

    errors: list[dict] = []
    to_insert: list[dict] = []
    new_sections: dict[str, str] = {}   # name_key -> display name, created if any row survives

    for number, row in rows:
        try:
            payload = row_to_question(row)
            payload.status = "published" if publish else "draft"
            diff = (row.get("Difficulty") or "").strip()
            if diff:
                if diff.lower() not in difficulty_names:
                    raise QuestionError(f"Unknown difficulty “{diff}”")
                payload.difficulty = difficulty_names[diff.lower()]
            doc = normalize_question(payload)
            doc["difficulty"] = payload.difficulty
            section_name = (row.get("Section") or "").strip()
            doc["_section_key"] = section_name.lower() if section_name else None
            if section_name and section_name.lower() not in section_ids:
                new_sections[section_name.lower()] = section_name
            to_insert.append(doc)
        except (QuestionError, ValidationError, ValueError) as exc:
            msg = exc.errors()[0]["msg"] if isinstance(exc, ValidationError) else str(exc)
            errors.append({"row": number, "error": msg})

    if not to_insert:
        return {"imported": 0, "failed": len(errors), "errors": errors[:200]}

    for key, display in new_sections.items():
        try:
            res = await db.bank_sections.insert_one(
                {"name": display, "name_key": key, "description": None, "timer_minutes": None,
                 "created_at": _now(), "updated_at": _now()}
            )
            section_ids[key] = str(res.inserted_id)
        except DuplicateKeyError:
            found = await db.bank_sections.find_one({"name_key": key}, {"_id": 1})
            section_ids[key] = str(found["_id"])

    now = _now()
    admin_id = admin.get("sub") or admin.get("user_id")
    for doc in to_insert:
        key = doc.pop("_section_key")
        doc.update(section_id=section_ids.get(key) if key else None, direction_id=None,
                   created_at=now, updated_at=now, created_by=admin_id)
    await db.bank_questions.insert_many(to_insert)
    return {
        "imported": len(to_insert),
        "failed": len(errors),
        "sections_created": len(new_sections),
        "errors": errors[:200],
    }


def _read_table(filename: str, raw: bytes) -> list[tuple[int, dict]]:
    """[(row number, {header: value})] from a CSV or XLSX upload."""
    name = filename.lower()
    try:
        if name.endswith(".xlsx"):
            from openpyxl import load_workbook

            sheet = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
            grid = [["" if c is None else str(c) for c in r] for r in sheet.iter_rows(values_only=True)]
        elif name.endswith(".csv"):
            grid = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        else:
            raise HTTPException(status_code=400, detail="Upload a .csv or .xlsx file")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the file")

    if not grid:
        return []
    headers = [h.strip() for h in grid[0]]
    missing = [c for c in ("Question Type", "Question") if c not in headers]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing column(s): {', '.join(missing)}")
    out = []
    for i, cells in enumerate(grid[1:], start=2):
        if not any((c or "").strip() for c in cells):
            continue
        out.append((i, {h: (cells[j] if j < len(cells) else "") for j, h in enumerate(headers)}))
    return out


@router.get("/questions/{question_id}")
async def get_question(question_id: str):
    doc = await db.bank_questions.find_one({"_id": _oid(question_id, "question ID")})
    if not doc:
        raise HTTPException(status_code=404, detail="Question not found")
    sections, directions = await _name_maps()
    return _ser_question(doc, sections, directions)


@router.put("/questions/{question_id}")
async def update_question(question_id: str, payload: QuestionUpdate):
    oid = _oid(question_id, "question ID")
    existing = await db.bank_questions.find_one({"_id": oid}, {"_id": 1})
    if not existing:
        raise HTTPException(status_code=404, detail="Question not found")
    doc = await _build_question_doc(payload)
    doc["updated_at"] = _now()
    # Replace the type-specific fields wholesale so a type change leaves no
    # stale answer key; keep who created it and when.
    keep = await db.bank_questions.find_one({"_id": oid}, {"created_at": 1, "created_by": 1})
    doc["created_at"] = keep.get("created_at")
    doc["created_by"] = keep.get("created_by")
    await db.bank_questions.replace_one({"_id": oid}, doc)
    doc["_id"] = oid
    sections, directions = await _name_maps()
    return _ser_question(doc, sections, directions)


@router.post("/questions/{question_id}/duplicate", status_code=201)
async def duplicate_question(question_id: str, admin: dict = Depends(get_current_admin)):
    src = await db.bank_questions.find_one({"_id": _oid(question_id, "question ID")})
    if not src:
        raise HTTPException(status_code=404, detail="Question not found")
    src.pop("_id")
    src.update(status="draft", created_at=_now(), updated_at=_now(),
               created_by=admin.get("sub") or admin.get("user_id"))
    src["_id"] = (await db.bank_questions.insert_one(src)).inserted_id
    sections, directions = await _name_maps()
    return _ser_question(src, sections, directions)


@router.delete("/questions/{question_id}")
async def delete_question(question_id: str):
    result = await db.bank_questions.delete_one({"_id": _oid(question_id, "question ID")})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Question not found")
    return {"message": "Question deleted"}
