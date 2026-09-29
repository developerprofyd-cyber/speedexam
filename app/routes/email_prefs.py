"""
Unsubscribe endpoints.

Deliberately unauthenticated: requiring a login to stop receiving email is
precisely what the rules forbid, so the link carries a signed token naming
the address instead. The POST form exists because RFC 8058 one-click
unsubscribe — what Gmail and Yahoo expect of bulk senders — sends a POST,
not a GET.
"""

from fastapi import APIRouter, Form, HTTPException, Query
from pydantic import BaseModel

from app.services.email_prefs import (
    OPTIONAL_CATEGORIES, is_unsubscribed, read_unsubscribe_token, resubscribe,
    unsubscribe,
)

router = APIRouter(prefix="/email", tags=["Email preferences"])


class UnsubscribeBody(BaseModel):
    token: str
    scopes: list[str] | None = None


@router.get("/unsubscribe")
async def unsubscribe_status(token: str = Query(...)):
    """What the unsubscribe page shows before the person confirms."""
    email = read_unsubscribe_token(token)
    if not email:
        raise HTTPException(status_code=400, detail="This unsubscribe link is not valid.")
    return {
        "email": email,
        "already_unsubscribed": await is_unsubscribed(email, "notifications"),
        "categories": list(OPTIONAL_CATEGORIES),
    }


@router.post("/unsubscribe")
async def unsubscribe_one_click(
    token: str | None = Query(None),
    body: UnsubscribeBody | None = None,
    # RFC 8058 posts this form field and nothing else.
    List_Unsubscribe: str | None = Form(None, alias="List-Unsubscribe"),
):
    """Opt out. Takes effect immediately, not in ten days."""
    raw = (body.token if body else None) or token
    if not raw:
        raise HTTPException(status_code=400, detail="Missing unsubscribe token")

    email = read_unsubscribe_token(raw)
    if not email:
        raise HTTPException(status_code=400, detail="This unsubscribe link is not valid.")

    scopes = (body.scopes if body else None) or ["all"]
    await unsubscribe(email, scopes, source="one-click" if List_Unsubscribe else "link")
    return {
        "message": f"{email} will no longer receive these emails.",
        "email": email,
        "scopes": scopes,
    }


@router.post("/resubscribe")
async def resubscribe_endpoint(body: UnsubscribeBody):
    """Undo, for the person who unsubscribed by accident."""
    email = read_unsubscribe_token(body.token)
    if not email:
        raise HTTPException(status_code=400, detail="This link is not valid.")
    await resubscribe(email)
    return {"message": f"{email} will receive Quest X emails again.", "email": email}
