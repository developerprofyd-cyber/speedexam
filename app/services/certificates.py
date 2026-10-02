"""
Certificate of achievement PDFs (student portal and organization portal).

Drawn straight onto a landscape canvas rather than flowed with platypus, so
the frame, seal and signature lines sit at fixed positions and the layout
never spills onto a second page however long the name or quiz title is.
"""

import io
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from app.core.config import settings

PURPLE = colors.HexColor("#4A1D8C")
PURPLE_SOFT = colors.HexColor("#7B2FBE")
GOLD = colors.HexColor("#C9A227")
GOLD_LIGHT = colors.HexColor("#F3E3A1")
PAPER = colors.HexColor("#FFFDF7")
INK = colors.HexColor("#1F2937")
MUTED = colors.HexColor("#6B7280")


def _logo_path() -> Optional[str]:
    path = settings.COMPANY_LOGO_PATH or str(
        Path(__file__).resolve().parent.parent / "assets" / "invoice-logo.png"
    )
    return path if path and os.path.exists(path) else None


def _achievement_label(pct: float) -> str:
    if pct >= 90:
        return "OUTSTANDING"
    if pct >= 75:
        return "EXCELLENT"
    if pct >= 50:
        return "MERIT"
    return "COMPLETED"


def _format_time(seconds) -> str:
    try:
        seconds = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        return "—"
    if seconds <= 0:
        return "—"
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m {s:02d}s" if m else f"{s}s"


def _format_number(value) -> str:
    try:
        f = float(value or 0)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f.is_integer() else f"{f:.1f}"


def _fit_font(text: str, font: str, max_size: float, min_size: float, max_width: float) -> float:
    size = max_size
    while size > min_size and stringWidth(text, font, size) > max_width:
        size -= 1
    return size


def _spaced(text: str) -> str:
    return " ".join(text)


def _corner(c: canvas.Canvas, x: float, y: float, dx: int, dy: int) -> None:
    """An L-shaped gold flourish with a diamond, pointing into the page."""
    c.setStrokeColor(GOLD)
    c.setLineWidth(2)
    c.line(x, y, x + dx * 46, y)
    c.line(x, y, x, y + dy * 46)
    c.setFillColor(GOLD)
    cx, cy = x + dx * 10, y + dy * 10
    p = c.beginPath()
    p.moveTo(cx, cy + 5)
    p.lineTo(cx + 5, cy)
    p.lineTo(cx, cy - 5)
    p.lineTo(cx - 5, cy)
    p.close()
    c.drawPath(p, stroke=0, fill=1)


def _star(c: canvas.Canvas, cx: float, cy: float, r: float) -> None:
    p = c.beginPath()
    for i in range(11):
        rr = r if i % 2 == 0 else r * 0.42
        a = math.pi / 2 + math.pi * i / 5
        x, y = cx + rr * math.cos(a), cy + rr * math.sin(a)
        if i == 0:
            p.moveTo(x, y)
        else:
            p.lineTo(x, y)
    p.close()
    c.drawPath(p, stroke=0, fill=1)


def _seal(c: canvas.Canvas, cx: float, cy: float, label: str) -> None:
    # Ribbon tails behind the seal.
    c.setFillColor(PURPLE)
    for side in (-1, 1):
        p = c.beginPath()
        p.moveTo(cx + side * 10, cy - 20)
        p.lineTo(cx + side * 26, cy - 62)
        p.lineTo(cx + side * 17, cy - 55)
        p.lineTo(cx + side * 8, cy - 64)
        p.lineTo(cx - side * 4, cy - 24)
        p.close()
        c.drawPath(p, stroke=0, fill=1)

    # Scalloped gold rim.
    c.setFillColor(GOLD)
    points = 24
    p = c.beginPath()
    for i in range(points * 2 + 1):
        r = 40 if i % 2 == 0 else 36
        a = math.pi * i / points
        x, y = cx + r * math.cos(a), cy + r * math.sin(a)
        if i == 0:
            p.moveTo(x, y)
        else:
            p.lineTo(x, y)
    p.close()
    c.drawPath(p, stroke=0, fill=1)

    c.setFillColor(PURPLE)
    c.circle(cx, cy, 31, stroke=0, fill=1)
    c.setStrokeColor(GOLD_LIGHT)
    c.setLineWidth(0.8)
    c.circle(cx, cy, 27, stroke=1, fill=0)

    c.setFillColor(GOLD_LIGHT)
    _star(c, cx, cy + 12, 6.5)
    size = _fit_font(label, "Helvetica-Bold", 7, 5, 46)
    c.setFont("Helvetica-Bold", size)
    c.drawCentredString(cx, cy - 4, label)
    c.setFont("Helvetica", 5.5)
    c.drawCentredString(cx, cy - 12, "AWARD")


def render_certificate_pdf(
    *,
    student_name: str,
    quiz_title: str,
    submission: dict,
    org_name: Optional[str] = None,
    rank: Optional[int] = None,
) -> io.BytesIO:
    buf = io.BytesIO()
    width, height = landscape(letter)
    brand = settings.COMPANY_LEGAL_NAME or "Quest X"
    c = canvas.Canvas(buf, pagesize=(width, height))
    c.setTitle(f"Certificate - {quiz_title}")
    c.setAuthor(brand)
    c.setSubject("Certificate of Achievement")

    # Paper + frames.
    c.setFillColor(PAPER)
    c.rect(0, 0, width, height, stroke=0, fill=1)
    c.setFillColor(PURPLE)
    c.rect(18, 18, width - 36, height - 36, stroke=0, fill=1)
    c.setFillColor(PAPER)
    c.rect(28, 28, width - 56, height - 56, stroke=0, fill=1)
    c.setStrokeColor(GOLD)
    c.setLineWidth(1.2)
    c.rect(38, 38, width - 76, height - 76, stroke=1, fill=0)
    c.setLineWidth(0.5)
    c.rect(43, 43, width - 86, height - 86, stroke=1, fill=0)

    m = 52
    _corner(c, m, m, 1, 1)
    _corner(c, width - m, m, -1, 1)
    _corner(c, m, height - m, 1, -1)
    _corner(c, width - m, height - m, -1, -1)

    cx = width / 2
    y = height - 92

    # Logo / brand.
    logo = _logo_path()
    if logo:
        try:
            reader = ImageReader(logo)
            iw, ih = reader.getSize()
            h = 38
            w = iw * h / ih
            c.drawImage(reader, cx - w / 2, y - 6, width=w, height=h, mask="auto")
            y -= 22
        except Exception:  # a bad logo must never block a certificate
            logo = None
    if not logo:
        c.setFillColor(PURPLE)
        c.setFont("Helvetica-Bold", 12)
        c.drawCentredString(cx, y + 8, _spaced(brand.upper()))
        y -= 10

    # Title.
    y -= 40
    c.setFillColor(PURPLE)
    c.setFont("Times-Bold", 40)
    c.drawCentredString(cx, y, _spaced("CERTIFICATE"))
    y -= 24
    c.setFillColor(GOLD)
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(cx, y, _spaced("OF ACHIEVEMENT"))
    c.setStrokeColor(GOLD)
    c.setLineWidth(0.8)
    c.line(cx - 210, y + 4, cx - 105, y + 4)
    c.line(cx + 105, y + 4, cx + 210, y + 4)

    # Recipient.
    y -= 40
    c.setFillColor(MUTED)
    c.setFont("Helvetica-Oblique", 12)
    c.drawCentredString(cx, y, "This certificate is proudly presented to")

    y -= 46
    name_size = _fit_font(student_name, "Times-BoldItalic", 42, 22, width - 220)
    c.setFillColor(INK)
    c.setFont("Times-BoldItalic", name_size)
    c.drawCentredString(cx, y, student_name)
    y -= 14
    c.setStrokeColor(GOLD)
    c.setLineWidth(1.2)
    c.line(cx - 220, y, cx + 220, y)

    # What for.
    y -= 26
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 12)
    c.drawCentredString(cx, y, "for successfully completing")
    y -= 22
    title_lines = simpleSplit(quiz_title, "Helvetica-Bold", 17, width - 240)[:2]
    c.setFillColor(PURPLE)
    c.setFont("Helvetica-Bold", 17)
    for line in title_lines:
        c.drawCentredString(cx, y, line)
        y -= 21
    if org_name:
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 11)
        c.drawCentredString(cx, y + 2, f"at {org_name}")
        y -= 16

    # Stat chips.
    pct = submission.get("percentage", 0) or 0
    stats = [
        ("SCORE", _format_number(submission.get("score", 0))),
        ("PERCENTAGE", f"{_format_number(pct)}%"),
        ("TIME TAKEN", _format_time(submission.get("time_taken"))),
    ]
    if isinstance(rank, int):
        stats.append(("RANK", f"#{rank}"))
    chip_w, chip_h, gap = 110, 42, 14
    total = len(stats) * chip_w + (len(stats) - 1) * gap
    x = cx - total / 2
    chip_y = y - chip_h - 2
    for label, value in stats:
        c.setFillColor(colors.HexColor("#F6F1FF"))
        c.setStrokeColor(colors.HexColor("#DCCDF5"))
        c.setLineWidth(0.8)
        c.roundRect(x, chip_y, chip_w, chip_h, 8, stroke=1, fill=1)
        c.setFillColor(PURPLE)
        c.setFont("Helvetica-Bold", 15)
        c.drawCentredString(x + chip_w / 2, chip_y + 19, value)
        c.setFillColor(MUTED)
        c.setFont("Helvetica-Bold", 7)
        c.drawCentredString(x + chip_w / 2, chip_y + 8, label)
        x += chip_w + gap

    # Footer: date — seal — signature.
    foot_y = 100
    line_w = 170
    left_x, right_x = 150, width - 150

    issued_on = datetime.utcnow().strftime("%B %d, %Y")
    c.setFillColor(INK)
    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(left_x, foot_y + 8, issued_on)
    c.setStrokeColor(INK)
    c.setLineWidth(0.6)
    c.line(left_x - line_w / 2, foot_y, left_x + line_w / 2, foot_y)
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 9)
    c.drawCentredString(left_x, foot_y - 13, "Date of Issue")

    c.setFillColor(PURPLE)
    c.setFont("Times-BoldItalic", 17)
    c.drawCentredString(right_x, foot_y + 8, org_name or brand)
    c.setStrokeColor(INK)
    c.line(right_x - line_w / 2, foot_y, right_x + line_w / 2, foot_y)
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 9)
    c.drawCentredString(right_x, foot_y - 13, "Authorized Signature")

    _seal(c, cx, foot_y + 10, _achievement_label(float(pct)))

    sub_id = submission.get("_id")
    if sub_id:
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 6.5)
        c.drawCentredString(left_x, foot_y - 28, f"Certificate ID: {str(sub_id).upper()}")

    c.showPage()
    c.save()
    buf.seek(0)
    return buf
