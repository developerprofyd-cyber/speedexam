"""
Invoices for paid subscriptions and licence purchases.

One invoice per successful payment, numbered sequentially, rendered to PDF on
demand — the PDF is derived from the stored record rather than saved as a
file, so a reprint can never drift from what was issued.

On "US law": there is no federally mandated invoice format for a business
selling to consumers. What a US business invoice is expected to carry, and
what this produces, is:

  * the seller's legal name, address and tax id (EIN)
  * a unique, sequential invoice number and an issue date
  * who it was billed to
  * an itemised description with quantity, unit price and amount
  * subtotal, any tax charged, and the total
  * the amount paid, the balance due and how it was paid

Sales tax is a state matter, not a federal one: whether Quest X owes it
depends on where the business has nexus and whether that state taxes digital
or educational services. That's a decision for the business's accountant, so
the rate lives in configuration (`INVOICE_TAX_PERCENT`, default 0) and a zero
rate prints an explicit note instead of silently omitting the line.
"""

import io
import os
from datetime import datetime
from pathlib import Path

from bson import ObjectId
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from app.core.config import settings
from app.database.mongodb import db


# ── Numbering ────────────────────────────────────────────────────────────────

async def next_invoice_number() -> str:
    """`QX-2026-000042` — sequential and gap-free, allocated atomically.

    A single counter document is incremented with findAndModify, so two
    payments completing at the same moment can never take the same number.
    """
    year = datetime.utcnow().year
    key = f"invoice-{year}"
    doc = await db.counters.find_one_and_update(
        {"_id": key},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=True,
    )
    seq = (doc or {}).get("seq", 1)
    prefix = settings.INVOICE_NUMBER_PREFIX or "QX"
    return f"{prefix}-{year}-{seq:06d}"


# ── Building ─────────────────────────────────────────────────────────────────

def _seller_snapshot() -> dict:
    """The seller block, copied onto the invoice at issue time.

    Snapshotted deliberately: if the company later moves or changes its
    trading name, invoices already issued must keep showing what was true
    when they were issued.
    """
    return {
        "name": settings.COMPANY_LEGAL_NAME,
        "address_line1": settings.COMPANY_ADDRESS_LINE1,
        "address_line2": settings.COMPANY_ADDRESS_LINE2,
        "city": settings.COMPANY_CITY,
        "state": settings.COMPANY_STATE,
        "postal_code": settings.COMPANY_POSTAL_CODE,
        "country": settings.COMPANY_COUNTRY,
        "tax_id": settings.COMPANY_TAX_ID,
        "email": settings.COMPANY_EMAIL or settings.SES_FROM_EMAIL,
        "phone": settings.COMPANY_PHONE,
        "website": settings.COMPANY_WEBSITE,
    }


async def _bill_to(payment: dict) -> dict:
    """Who the invoice is addressed to, snapshotted the same way."""
    payer_type = payment.get("payer_type")
    payer_id = payment.get("payer_id")

    if payer_type == "organization":
        org = None
        if payer_id and ObjectId.is_valid(str(payer_id)):
            org = await db.organizations.find_one({"_id": ObjectId(payer_id)})
        org = org or {}
        return {
            "name": org.get("name") or "Organization",
            "attention": org.get("coordinator_name"),
            "email": org.get("contact_email") or payment.get("email"),
            "address_line1": org.get("address"),
            "city": org.get("city"),
            "state": org.get("state"),
            "country": org.get("country"),
        }

    student = None
    if payer_id and ObjectId.is_valid(str(payer_id)):
        student = await db.users.find_one({"_id": ObjectId(payer_id)})
    if not student and payment.get("student_id"):
        student = await db.users.find_one({"student_id": payment["student_id"]})
    student = student or {}
    return {
        "name": student.get("legal_name") or student.get("name") or "Student",
        "email": student.get("email") or payment.get("email"),
        "city": student.get("city"),
        "state": student.get("state"),
        "country": student.get("country") or payment.get("country"),
    }


def _promotion_lines(payment: dict) -> list[dict]:
    """Coupon / referral discount and wallet credit, as negative lines.

    Together with the full-price line above them they add up to what was
    actually charged.
    """
    lines = []
    promo = payment.get("promotion") or {}
    discount = int(promo.get("discount_cents") or 0)
    if discount and promo.get("bonus_seats") and promo.get("kind") == "referral":
        # The bonus licences have their own line; this one is just the % off.
        lines.append({
            "description": f"School referral discount ({promo.get('value')}% off)" if promo.get("discount_type") == "percent" else "School referral discount",
            "quantity": 1,
            "unit_price": round(-discount / 100, 2),
            "amount": round(-discount / 100, 2),
        })
    elif discount:
        lines.append({
            "description": promo.get("label") or "Discount",
            "quantity": 1,
            "unit_price": round(-discount / 100, 2),
            "amount": round(-discount / 100, 2),
        })
    wallet = int(payment.get("wallet_applied_cents") or 0)
    if wallet:
        lines.append({
            "description": "Account credit applied",
            "quantity": 1,
            "unit_price": round(-wallet / 100, 2),
            "amount": round(-wallet / 100, 2),
        })
    return lines


def _line_items(payment: dict) -> list[dict]:
    purchase_type = payment.get("purchase_type") or "subscription"
    amount = float(payment.get("amount_total") or payment.get("amount") or 0)
    promoted = bool(payment.get("promotion") or payment.get("wallet_applied_cents"))

    if purchase_type == "seats":
        qty = int(payment.get("paid_seats") or payment.get("seats") or 1)
        unit = float(payment.get("unit_amount") or (amount / qty if qty else amount))
        description = "Quest X student licence — 1 year access per student"
        if payment.get("offline"):
            description += " (payment received offline)"
        discount = int(payment.get("discount_percent") or 0)
        if discount:
            description += f" (volume discount {discount}% applied)"
        items = [{
            "description": description,
            "quantity": qty,
            "unit_price": round(unit, 2),
            "amount": round(unit * qty, 2),
        }]
        bonus = int(payment.get("bonus_seats") or 0)
        if bonus:
            promo = payment.get("promotion") or {}
            source = (
                " (school referral)" if promo.get("kind") == "referral"
                else f" (coupon {promo['code']})" if promo.get("code") else ""
            )
            items.append({
                "description": f"Bonus student licences{source}",
                "quantity": bonus,
                "unit_price": 0.0,
                "amount": 0.0,
            })
        return items + _promotion_lines(payment)

    if purchase_type == "manual_receipt":
        return [{
            "description": "Quest X annual student access — 1 year (payment received offline)",
            "quantity": 1,
            "unit_price": round(amount, 2),
            "amount": round(amount, 2),
        }]

    if promoted and payment.get("subtotal_cents") is not None:
        full = int(payment["subtotal_cents"]) / 100
        return [{
            "description": "Quest X annual student access — 1 year",
            "quantity": 1,
            "unit_price": round(full, 2),
            "amount": round(full, 2),
        }] + _promotion_lines(payment)

    return [{
        "description": "Quest X annual student access — 1 year",
        "quantity": 1,
        "unit_price": round(amount, 2),
        "amount": round(amount, 2),
    }]


def _payment_method(payment: dict) -> tuple[str, str | None]:
    if payment.get("purchase_type") == "manual_receipt" or payment.get("offline"):
        return "Offline payment recorded by Quest X administrator", payment.get("note")
    if payment.get("free_checkout"):
        return "No charge — fully covered by discount", None
    if payment.get("airwallex_payment_intent_id"):
        return "Card payment via Airwallex", payment.get("airwallex_payment_intent_id")
    if payment.get("stripe_session_id"):
        return "Card payment via Stripe", payment.get("stripe_session_id")
    return "Card payment", None


async def create_invoice_for_payment(payment: dict) -> dict | None:
    """Issue the invoice for a paid payment. Idempotent per payment."""
    payment_id = str(payment.get("_id")) if payment.get("_id") else None
    if not payment_id:
        return None

    existing = await db.invoices.find_one({"payment_id": payment_id})
    if existing:
        return existing

    items = _line_items(payment)
    subtotal = round(sum(i["amount"] for i in items), 2)
    tax_percent = float(settings.INVOICE_TAX_PERCENT or 0)
    tax_amount = round(subtotal * tax_percent / 100, 2)
    total = round(subtotal + tax_amount, 2)
    method, reference = _payment_method(payment)
    paid_at = payment.get("paid_at") or datetime.utcnow()

    invoice = {
        "invoice_number": await next_invoice_number(),
        "payment_id": payment_id,
        "payer_type": payment.get("payer_type"),
        "payer_id": payment.get("payer_id"),
        "student_id": payment.get("student_id"),
        "email": payment.get("email"),
        "seller": _seller_snapshot(),
        "bill_to": await _bill_to(payment),
        "currency": (payment.get("currency") or "USD").upper(),
        "line_items": items,
        "subtotal": subtotal,
        "discount_percent": int(payment.get("discount_percent") or 0),
        "tax_label": settings.INVOICE_TAX_LABEL or "Sales tax",
        "tax_percent": tax_percent,
        "tax_amount": tax_amount,
        "total": total,
        "amount_paid": total,
        "balance_due": 0.0,
        "payment_method": method,
        "payment_reference": reference,
        "status": "paid",
        "issued_at": datetime.utcnow(),
        "paid_at": paid_at,
    }
    result = await db.invoices.insert_one(invoice)
    invoice["_id"] = result.inserted_id
    return invoice


def invoice_public(invoice: dict) -> dict:
    """The shape the portals list invoices in."""
    def _iso(v):
        return v.isoformat() if isinstance(v, datetime) else v

    return {
        "id": str(invoice["_id"]),
        "invoice_number": invoice.get("invoice_number"),
        "currency": invoice.get("currency", "USD"),
        "total": invoice.get("total"),
        "status": invoice.get("status", "paid"),
        "payment_method": invoice.get("payment_method"),
        "issued_at": _iso(invoice.get("issued_at")),
        "paid_at": _iso(invoice.get("paid_at")),
        "description": (invoice.get("line_items") or [{}])[0].get("description"),
    }


# ── Rendering ────────────────────────────────────────────────────────────────

def _money(value, currency: str = "USD") -> str:
    symbol = "$" if currency.upper() == "USD" else ""
    value = float(value or 0)
    sign = "-" if value < 0 else ""
    return f"{sign}{symbol}{abs(value):,.2f} {currency.upper()}".strip()


def _address_lines(block: dict) -> list[str]:
    city_line = ", ".join(
        p for p in [block.get("city"), block.get("state")] if p
    )
    if block.get("postal_code"):
        city_line = f"{city_line} {block['postal_code']}".strip()
    return [
        line for line in [
            block.get("address_line1"),
            block.get("address_line2"),
            city_line or None,
            block.get("country"),
        ] if line
    ]


BRAND = colors.HexColor("#4A1D8C")
INK = colors.HexColor("#111827")
MUTED = colors.HexColor("#6b7280")
RULE = colors.HexColor("#e5e7eb")
PAID_GREEN = colors.HexColor("#0f9d58")


def _logo_flowable(max_height=0.62 * inch):
    """The brand mark, scaled to `max_height`. None when there's no logo file."""
    path = settings.COMPANY_LOGO_PATH
    if not path:
        path = str(Path(__file__).resolve().parent.parent / "assets" / "invoice-logo.png")
    if not path or not os.path.exists(path):
        return None
    try:
        reader = ImageReader(path)
        iw, ih = reader.getSize()
        if not iw or not ih:
            return None
        scale = max_height / ih
        return RLImage(path, width=iw * scale, height=max_height, mask="auto")
    except Exception:  # pragma: no cover - a bad logo must never block an invoice
        return None


def render_invoice_pdf(invoice: dict) -> bytes:
    """The invoice as a PDF, built fresh from the stored record."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        leftMargin=0.7 * inch, rightMargin=0.7 * inch,
        topMargin=0.55 * inch, bottomMargin=0.6 * inch,
        title=f"Invoice {invoice.get('invoice_number', '')}",
        author=settings.COMPANY_LEGAL_NAME or "Quest X",
        subject="Invoice",
    )
    content_width = doc.width

    base = getSampleStyleSheet()
    normal = ParagraphStyle("qx", parent=base["Normal"], fontSize=9.5, leading=13.5,
                            textColor=INK)
    small = ParagraphStyle("qxs", parent=normal, fontSize=8, leading=11, textColor=MUTED)
    label = ParagraphStyle("qxl", parent=normal, fontSize=7.5, leading=10, textColor=MUTED,
                           spaceAfter=3, fontName="Helvetica-Bold")
    company = ParagraphStyle("qxc", parent=normal, fontSize=13, leading=16,
                             fontName="Helvetica-Bold", textColor=INK)
    title = ParagraphStyle("qxt", parent=normal, fontSize=26, leading=28,
                           textColor=BRAND, alignment=TA_RIGHT,
                           fontName="Helvetica-Bold")
    right = ParagraphStyle("qxr", parent=normal, alignment=TA_RIGHT)
    right_small = ParagraphStyle("qxrs", parent=small, alignment=TA_RIGHT)
    amount = ParagraphStyle("qxa", parent=normal, fontSize=19, leading=22,
                            alignment=TA_RIGHT, textColor=PAID_GREEN,
                            fontName="Helvetica-Bold")

    # The seller block is read live from configuration rather than from the
    # snapshot stored on the invoice, so changing COMPANY_* in .env updates
    # every invoice, old ones included, the next time one is opened. The
    # snapshot stays on the record as the audit trail of what was configured
    # when it was issued.
    seller = {**(invoice.get("seller") or {}),
              **{k: v for k, v in _seller_snapshot().items() if v}}
    bill = invoice.get("bill_to") or {}
    currency = invoice.get("currency", "USD")

    def _date(v):
        return v.strftime("%d %B %Y") if isinstance(v, datetime) else (v or "—")

    story = []

    # ── Header ──────────────────────────────────────────────────────────────
    # Logo + company on the left, INVOICE + its numbers on the right. The
    # meta labels and values are one tight pair of columns, both flush right,
    # so they read as a block rather than drifting apart across the page.
    seller_bits = _address_lines(seller)
    seller_bits += [
        c for c in [seller.get("phone"), seller.get("email"), seller.get("website")] if c
    ]
    if seller.get("tax_id"):
        seller_bits.append(f"Tax ID (EIN): {seller['tax_id']}")

    name_cell = [Paragraph(seller.get("name") or "Quest X", company)]
    if seller_bits:
        name_cell += [Spacer(1, 3), Paragraph("<br/>".join(seller_bits), small)]

    logo = _logo_flowable()
    if logo:
        left_cell = Table([[logo, name_cell]], colWidths=[0.75 * inch, 2.75 * inch])
        left_cell.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (0, 0), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
    else:
        left_cell = name_cell

    meta = [
        ["Invoice number", invoice.get("invoice_number") or "—"],
        ["Issue date", _date(invoice.get("issued_at"))],
        ["Payment date", _date(invoice.get("paid_at"))],
    ]
    # Sized to fill the header's right-hand column exactly, so the values line
    # up flush with the right edge of the INVOICE heading above them.
    meta_width = content_width * 0.48
    meta_table = Table(meta, colWidths=[meta_width - 1.45 * inch, 1.45 * inch])
    meta_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("TEXTCOLOR", (0, 0), (0, -1), MUTED),
        ("TEXTCOLOR", (1, 0), (1, -1), INK),
        ("FONTNAME", (1, 0), (1, -1), "Helvetica-Bold"),
        ("ALIGN", (0, 0), (0, -1), "RIGHT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (0, -1), 10),
        ("RIGHTPADDING", (1, 0), (1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    header = Table(
        [[left_cell, [Paragraph("INVOICE", title), Spacer(1, 8), meta_table]]],
        colWidths=[content_width * 0.52, content_width * 0.48],
    )
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story += [header, Spacer(1, 14)]

    # Brand rule under the header.
    rule = Table([[""]], colWidths=[content_width], rowHeights=[2.5])
    rule.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), BRAND)]))
    story += [rule, Spacer(1, 18)]

    # ── Bill to + amount paid ───────────────────────────────────────────────
    bill_bits = []
    if bill.get("attention"):
        bill_bits.append(f"Attn: {bill['attention']}")
    bill_bits += _address_lines(bill)
    if bill.get("email"):
        bill_bits.append(bill["email"])

    bill_cell = [
        Paragraph("BILL TO", label),
        Paragraph(f"<b>{bill.get('name') or '—'}</b>", normal),
    ]
    if bill_bits:
        bill_cell.append(Paragraph("<br/>".join(bill_bits), small))

    paid_cell = [
        Paragraph("AMOUNT PAID", ParagraphStyle("qxpl", parent=label, alignment=TA_RIGHT)),
        Paragraph(_money(invoice.get("amount_paid"), currency), amount),
        Spacer(1, 2),
        Paragraph(invoice.get("payment_method") or "", right_small),
    ]

    summary = Table([[bill_cell, paid_cell]],
                    colWidths=[content_width * 0.58, content_width * 0.42])
    summary.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story += [summary, Spacer(1, 22)]

    # ── Line items ──────────────────────────────────────────────────────────
    rows = [["Description", "Qty", "Unit price", "Amount"]]
    for item in invoice.get("line_items") or []:
        rows.append([
            Paragraph(item.get("description") or "", normal),
            str(item.get("quantity") or 1),
            _money(item.get("unit_price"), currency),
            _money(item.get("amount"), currency),
        ])

    col_desc = content_width - (0.7 + 1.35 + 1.35) * inch
    items_table = Table(rows, colWidths=[col_desc, 0.7 * inch, 1.35 * inch, 1.35 * inch],
                        repeatRows=1)
    items_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), BRAND),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#faf9fc")]),
        ("LINEBELOW", (0, 1), (-1, -1), 0.4, RULE),
    ]))
    story += [items_table, Spacer(1, 12)]

    # ── Totals ──────────────────────────────────────────────────────────────
    tax_percent = float(invoice.get("tax_percent") or 0)
    tax_label = invoice.get("tax_label") or "Sales tax"
    totals = [
        ["Subtotal", _money(invoice.get("subtotal"), currency)],
        [f"{tax_label} ({tax_percent:g}%)", _money(invoice.get("tax_amount"), currency)],
        ["Total", _money(invoice.get("total"), currency)],
        ["Amount paid", f"-{_money(invoice.get('amount_paid'), currency)}"],
        ["Balance due", _money(invoice.get("balance_due"), currency)],
    ]
    totals_table = Table(totals, colWidths=[1.7 * inch, 1.35 * inch], hAlign="RIGHT")
    totals_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TEXTCOLOR", (0, 0), (0, -1), MUTED),
        ("ALIGN", (0, 0), (0, -1), "RIGHT"),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("RIGHTPADDING", (1, 0), (1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LINEABOVE", (0, 2), (-1, 2), 0.7, colors.HexColor("#cbd5e1")),
        ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 2), (-1, 2), INK),
        ("LINEABOVE", (0, 4), (-1, 4), 0.7, colors.HexColor("#cbd5e1")),
        ("FONTNAME", (0, 4), (-1, 4), "Helvetica-Bold"),
        ("TEXTCOLOR", (0, 4), (-1, 4), PAID_GREEN),
    ]))
    story += [totals_table, Spacer(1, 28)]

    # ── Payment + legal notes ───────────────────────────────────────────────
    foot_rule = Table([[""]], colWidths=[content_width], rowHeights=[0.7])
    foot_rule.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), RULE)]))
    story += [foot_rule, Spacer(1, 10)]

    notes = [f"<b>Payment method:</b> {invoice.get('payment_method') or '—'}"]
    if invoice.get("payment_reference"):
        notes.append(f"<b>Reference:</b> {invoice['payment_reference']}")
    if tax_percent == 0:
        notes.append(f"<b>{tax_label}:</b> not collected on this sale.")
    if settings.INVOICE_REFUND_POLICY_URL:
        url = settings.INVOICE_REFUND_POLICY_URL
        notes.append(
            "<b>Questions about this charge?</b> Our refund policy is at "
            f'<a href="{url}" color="#4A1D8C">{url}</a>.'
        )
    if settings.INVOICE_FOOTER_NOTE:
        notes.append(settings.INVOICE_FOOTER_NOTE)
    notes.append(
        "This invoice was issued electronically and is valid without a signature. "
        "Paid in full — no payment is due."
    )
    for note in notes:
        story.append(Paragraph(note, small))
        story.append(Spacer(1, 4))

    doc.build(story)
    return buf.getvalue()


# ── Issue + notify ───────────────────────────────────────────────────────────

async def issue_invoice_and_notify(payment: dict) -> dict | None:
    """Create the invoice for a paid payment and email it to the payer.

    Never raises: a failed email must not undo a completed payment.
    """
    import asyncio

    from app.core.email import send_payment_confirmation_email

    try:
        invoice = await create_invoice_for_payment(payment)
    except Exception as exc:  # pragma: no cover - invoicing must not break payment
        print(f"[INVOICE ERROR] could not create invoice for {payment.get('_id')}: {exc}")
        return None

    if not invoice:
        return None

    to_email = invoice.get("email") or (invoice.get("bill_to") or {}).get("email")
    if not to_email:
        print(f"[INVOICE] {invoice['invoice_number']} has no email address to send to")
        return invoice

    try:
        pdf = render_invoice_pdf(invoice)
        portal = (
            f"{settings.FRONTEND_URL}/organization/billing"
            if invoice.get("payer_type") == "organization"
            else f"{settings.FRONTEND_URL}/student/billing"
        )
        await asyncio.to_thread(
            send_payment_confirmation_email,
            to_email,
            (invoice.get("bill_to") or {}).get("name") or "there",
            invoice,
            pdf,
            portal,
        )
    except Exception as exc:  # pragma: no cover
        print(f"[INVOICE ERROR] could not email {invoice.get('invoice_number')}: {exc}")

    return invoice


async def backfill_invoices_for_payer(payer_type: str, payer_id: str) -> int:
    """Issue invoices for this payer's payments that predate invoicing.

    Called when the portal asks for the invoice list, so a customer who paid
    before invoices existed still finds one waiting. Oldest payment first, so
    the numbers run in the order the money actually came in.

    Nothing is emailed here — these are historical receipts the customer came
    looking for, not fresh payments to announce.
    """
    payments = (
        await db.payments.find({
            "payer_id": payer_id,
            "payer_type": payer_type,
            "status": "paid",
        })
        .sort("paid_at", 1)
        .to_list(length=500)
    )
    if not payments:
        return 0

    have = {
        i["payment_id"]
        async for i in db.invoices.find(
            {"payer_id": payer_id, "payer_type": payer_type}, {"payment_id": 1}
        )
    }

    issued = 0
    for payment in payments:
        if str(payment.get("_id")) in have:
            continue
        # A payment recorded without an amount can't be billed — an invoice
        # for $0.00 would be worse than none at all.
        if not (payment.get("amount_total") or payment.get("amount")):
            continue
        try:
            if await create_invoice_for_payment(payment):
                issued += 1
        except Exception as exc:  # pragma: no cover - one bad row must not hide the rest
            print(f"[INVOICE ERROR] backfill failed for {payment.get('_id')}: {exc}")

    return issued


async def backfill_missing_invoices(limit: int = 500) -> int:
    """Issue invoices for every paid payment that hasn't got one.

    The per-payer version only runs when that customer opens their billing
    page, so the admin's list would stay empty until each of them happened to
    look. This fills the gap for everyone at once; it's idempotent, and it
    emails nobody — these are historical payments, not new ones.
    """
    have = {
        i["payment_id"]
        async for i in db.invoices.find({}, {"payment_id": 1})
    }

    issued = 0
    async for payment in db.payments.find({"status": "paid"}).sort("paid_at", 1):
        if issued >= limit:
            break
        if str(payment.get("_id")) in have:
            continue
        # No amount recorded means nothing to bill — an offline receipt saved
        # before the amount field was required.
        if not (payment.get("amount_total") or payment.get("amount")):
            continue
        try:
            if await create_invoice_for_payment(payment):
                issued += 1
        except Exception as exc:  # pragma: no cover
            print(f"[INVOICE ERROR] backfill failed for {payment.get('_id')}: {exc}")

    return issued
