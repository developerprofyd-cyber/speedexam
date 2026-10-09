"""SMS opt-in consent captured at sign-up.

The sign-up form shows an optional, unticked checkbox with the disclosure
below. Whatever the visitor chose is stored on their account together with
the time and the disclosure version they saw, so we can prove exactly what
each contact agreed to.

Only contacts with `sms_consent.opted_in == True` (and a phone number) may be
enrolled in SMS messaging — build any SMS audience with `opted_in_filter()`.
Replying STOP must flip `opted_in` to False via `record_opt_out()`.

When the wording changes, update DISCLOSURE_TEXT here and in the frontend
(lib/smsConsent.ts) and bump DISCLOSURE_VERSION, so old consents stay tied to
the text the person actually saw.
"""
from datetime import datetime
from typing import Optional

DISCLOSURE_VERSION = "2026-10-09"

DISCLOSURE_TEXT = (
    "I agree to receive SMS messages from QuestX (operated by Math Make Smart LLC) "
    "regarding my registration, competition schedules, reminders, results, and "
    "account support. Message frequency varies. Message and data rates may apply. "
    "Reply STOP to unsubscribe or HELP for assistance. Consent is optional and is "
    "not a condition of purchase."
)


def consent_record(opted_in: bool, phone: Optional[str], source: str) -> dict:
    """The `sms_consent` sub-document stored on a user / organization.

    Consent without a phone number is meaningless, so it's recorded as not
    opted in.
    """
    opted = bool(opted_in and phone and phone.strip())
    return {
        "opted_in": opted,
        "phone": phone.strip() if opted else None,
        "consented_at": datetime.utcnow() if opted else None,
        "recorded_at": datetime.utcnow(),
        "disclosure_version": DISCLOSURE_VERSION,
        "source": source,
    }


def opted_in_filter() -> dict:
    """Mongo filter for contacts who may be sent SMS. Use it for every SMS audience."""
    return {"sms_consent.opted_in": True, "sms_consent.phone": {"$nin": [None, ""]}}


def record_opt_out(source: str = "stop_reply") -> dict:
    """`$set` fields for a STOP reply or an opt-out from account settings."""
    return {
        "sms_consent.opted_in": False,
        "sms_consent.opted_out_at": datetime.utcnow(),
        "sms_consent.opt_out_source": source,
    }
