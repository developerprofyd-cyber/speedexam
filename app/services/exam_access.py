"""Access rules an exam can add on top of the platform's own: a daily time slot and an IP allow-list."""

import ipaddress
from datetime import datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException


def _parse_hhmm(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def in_daily_slot(slot: Optional[dict], now: Optional[datetime] = None) -> bool:
    """True when the exam has no daily slot, or `now` falls inside it (in the slot's own time zone).

    A slot may run past midnight: 22:00 to 02:00 is open late evening and early morning.
    """
    if not slot or not slot.get("enabled"):
        return True
    zone = ZoneInfo(slot.get("timezone") or "UTC")
    local = (now.astimezone(zone) if now and now.tzinfo else datetime.now(zone)).time().replace(second=0, microsecond=0)
    start, end = _parse_hhmm(slot["start"]), _parse_hhmm(slot["end"])
    if start < end:
        return start <= local < end
    return local >= start or local < end


def ensure_in_daily_slot(quiz: dict) -> None:
    slot = quiz.get("daily_slot")
    if not in_daily_slot(slot):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "outside_daily_slot",
                "message": (
                    f"This exam can only be started between {slot['start']} and {slot['end']} "
                    f"({slot.get('timezone') or 'UTC'}) each day."
                ),
            },
        )


def ip_allowed(allowed: Optional[list], ip: Optional[str]) -> bool:
    """True when there is no allow-list, or `ip` is one of the addresses / networks on it."""
    if not allowed:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowed:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def ensure_ip_allowed(quiz: dict, ip: Optional[str]) -> None:
    if not ip_allowed(quiz.get("allowed_ips"), ip):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ip_not_allowed",
                "message": "This exam can only be started from an approved network.",
            },
        )
