"""
Helpers for file downloads (exports, certificates, invoices).
"""

import re
from urllib.parse import quote
from xml.sax.saxutils import escape


def content_disposition(filename: str, disposition: str = "attachment") -> str:
    """A Content-Disposition header value that is safe for any file name.

    HTTP headers must be latin-1, and a quote or semicolon in a quiz title
    would break the header — a non-Latin title crashed the download with a
    500. The ASCII `filename=` is a sanitised fallback; `filename*=` (RFC 5987)
    carries the real name for every modern browser.
    """
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "download"
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


def pdf_text(value) -> str:
    """Escape text for a reportlab Paragraph, which parses a markup subset —
    a raw '&' or '<' in a name or title made PDF generation fail."""
    return escape("" if value is None else str(value))


# Fields that never leave the server, for any caller (admin included).
SENSITIVE_USER_FIELDS = (
    "password",
    "otp", "otp_expiry", "otp_attempts", "otp_sent_at",
    "reset_otp", "reset_otp_expiry", "reset_otp_attempts", "reset_otp_sent_at",
)


def strip_sensitive(doc: dict) -> dict:
    for field in SENSITIVE_USER_FIELDS:
        doc.pop(field, None)
    return doc
