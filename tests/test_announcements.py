"""Announcement visibility rules and audience filter (no database)."""

from app.services.announcements import state_of, visible_to_student_query


def test_state_follows_dates_and_status():
    assert state_of({"visible_from": "2026-11-20"}, "2026-11-16") == "scheduled"
    assert state_of({"visible_until": "2026-11-15"}, "2026-11-16") == "expired"
    assert state_of({"visible_from": "2026-11-16", "visible_until": "2026-11-16"}, "2026-11-16") == "live"
    assert state_of({"status": "hidden"}, "2026-11-16") == "hidden"
    assert state_of({}, "2026-11-16") == "live"


def test_student_query_covers_all_audiences_they_belong_to():
    q = visible_to_student_query({"year_group": "Grade 3 (Novas)"}, ["g1"], "2026-11-16")
    audiences = q["$and"][0]["$or"]
    assert {"audience.type": "students"} in audiences
    assert {"audience.type": "level", "audience.value": "Novas"} in audiences
    assert {"audience.type": "group", "audience.value": {"$in": ["g1"]}} in audiences
    # a student with no level and no groups only gets "students"
    only = visible_to_student_query({"year_group": None}, [], "2026-11-16")["$and"][0]["$or"]
    assert only == [{"audience.type": "students"}]
