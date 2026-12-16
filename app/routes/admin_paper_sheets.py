"""
Admin: register Google Sheets as paper sources and sync them into Papers.

Routes (`/admin/paper-sheets`, admin auth):
  GET    /                 list registered sheets (with last sync summary)
  POST   /                 add a sheet  (url/id, name, default_category, ...)
  PUT    /{id}             edit a sheet's settings
  DELETE /{id}             remove a sheet (imported papers are kept)
  POST   /{id}/preview     dry-run: parse the sheet and show the rows it would import
  POST   /{id}/sync        import this sheet now
  POST   /sync-all         import every enabled sheet now

The imported papers appear in the normal Papers list and on KeenBean via
/public/papers, so there is no separate surface for them.
"""
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.security import get_current_admin
from app.database.mongodb import db
from app.routes.papers import CATEGORIES
from app.services import paper_sheets

router = APIRouter(prefix="/admin/paper-sheets", tags=["Admin Paper Sheets"],
                   dependencies=[Depends(get_current_admin)])

SHEETS = db.paper_sheets


class SheetIn(BaseModel):
    url: str = Field(..., description="Google Sheet share URL or spreadsheet id")
    name: Optional[str] = Field(None, max_length=120)
    default_category: str = "other"
    preview_pages: int = Field(3, ge=1, le=10)
    default_price: Optional[float] = Field(None, ge=0, le=10000)
    currency: str = "AUD"
    paper_status: str = "published"
    enabled: bool = True


def _clean(data: SheetIn) -> dict:
    sid = paper_sheets.sheet_id_from(data.url)
    if not sid:
        raise HTTPException(400, "That doesn't look like a Google Sheet link or id.")
    if data.default_category not in CATEGORIES:
        raise HTTPException(400, "Choose a valid default category.")
    if data.paper_status not in ("published", "draft"):
        raise HTTPException(400, "Status must be published or draft.")
    return {
        "sheet_id": sid,
        "url": data.url.strip(),
        "name": (data.name or "").strip() or f"Sheet {sid[:8]}",
        "default_category": data.default_category,
        "preview_pages": data.preview_pages,
        "default_price": data.default_price,
        "currency": (data.currency or "AUD").upper()[:3],
        "paper_status": data.paper_status,
        "enabled": data.enabled,
    }


def _out(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "sheet_id": doc.get("sheet_id"),
        "url": doc.get("url"),
        "name": doc.get("name"),
        "default_category": doc.get("default_category"),
        "preview_pages": doc.get("preview_pages"),
        "default_price": doc.get("default_price"),
        "currency": doc.get("currency"),
        "paper_status": doc.get("paper_status"),
        "enabled": doc.get("enabled", True),
        "last_synced_at": doc.get("last_synced_at").isoformat().replace("+00:00", "Z")
        if isinstance(doc.get("last_synced_at"), datetime) else None,
        "last_summary": doc.get("last_summary"),
    }


async def _get(sheet_id: str) -> dict:
    if not ObjectId.is_valid(sheet_id):
        raise HTTPException(404, "Sheet not found")
    doc = await SHEETS.find_one({"_id": ObjectId(sheet_id)})
    if not doc:
        raise HTTPException(404, "Sheet not found")
    return doc


@router.get("")
async def list_sheets():
    return [_out(d) async for d in SHEETS.find().sort("_id", -1)]


@router.post("", status_code=201)
async def add_sheet(data: SheetIn):
    fields = _clean(data)
    existing = await SHEETS.find_one({"sheet_id": fields["sheet_id"]})
    if existing:
        raise HTTPException(409, "That sheet is already registered.")
    fields["created_at"] = datetime.now(timezone.utc)
    res = await SHEETS.insert_one(fields)
    return _out({**fields, "_id": res.inserted_id})


@router.put("/{sheet_id}")
async def edit_sheet(sheet_id: str, data: SheetIn):
    doc = await _get(sheet_id)
    fields = _clean(data)
    # Don't let an edit collide with another registered sheet.
    clash = await SHEETS.find_one({"sheet_id": fields["sheet_id"], "_id": {"$ne": doc["_id"]}})
    if clash:
        raise HTTPException(409, "Another registered sheet already uses that spreadsheet.")
    await SHEETS.update_one({"_id": doc["_id"]}, {"$set": fields})
    return _out({**doc, **fields})


@router.delete("/{sheet_id}")
async def delete_sheet(sheet_id: str):
    doc = await _get(sheet_id)
    await SHEETS.delete_one({"_id": doc["_id"]})
    return {"message": "Sheet removed. Papers already imported from it were kept."}


@router.post("/{sheet_id}/preview")
async def preview_sheet(sheet_id: str):
    doc = await _get(sheet_id)
    try:
        return await paper_sheets.import_sheet(doc, dry_run=True)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/{sheet_id}/sync")
async def sync_sheet(sheet_id: str, admin: dict = Depends(get_current_admin)):
    doc = await _get(sheet_id)
    try:
        return await paper_sheets.import_sheet(doc, admin_id=admin.get("user_id"))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/sync-all")
async def sync_all(admin: dict = Depends(get_current_admin)):
    results = []
    async for doc in SHEETS.find({"enabled": True}):
        try:
            s = await paper_sheets.import_sheet(doc, admin_id=admin.get("user_id"))
        except Exception as e:  # noqa: BLE001
            s = {"error": str(e)}
        results.append({"sheet": _out(doc)["name"], "id": str(doc["_id"]), **s})
    return {"synced": len(results), "results": results}
