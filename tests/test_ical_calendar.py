from datetime import date, datetime, time, timedelta, timezone

from backend import ical_service
from backend.auth import create_access_token
from backend.models import Availability, User
from tests.testing_db import TestingSessionLocal, client


def _build_ics(events_block: str) -> bytes:
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Where-When//Test//EN\r\n"
        f"{events_block}"
        "END:VCALENDAR\r\n"
    ).encode("utf-8")


def _create_verified_user(username="ical_user", email="ical@example.com") -> int:
    db = TestingSessionLocal()
    user = User(
        username=username,
        email=email,
        hashed_password="hashed_pw_placeholder",
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    uid = user.id
    db.close()
    return uid


def test_extract_busy_periods_skips_transparent_and_expands_rrule():
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    day_str = tomorrow.strftime("%Y%m%d")

    ics_bytes = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:busy-recurring\r\n"
        f"DTSTART:{day_str}T100000Z\r\n"
        f"DTEND:{day_str}T120000Z\r\n"
        "RRULE:FREQ=DAILY;COUNT=2\r\n"
        "SUMMARY:Daily Standup\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:free-transparent\r\n"
        f"DTSTART:{day_str}T140000Z\r\n"
        f"DTEND:{day_str}T150000Z\r\n"
        "TRANSP:TRANSPARENT\r\n"
        "SUMMARY:Reminder (Free)\r\n"
        "END:VEVENT\r\n"
    )

    periods = ical_service.extract_busy_periods_from_ics(
        ics_bytes=ics_bytes,
        start_date=tomorrow,
        end_date=tomorrow + timedelta(days=1),
        tz_name="UTC",
    )
    assert len(periods) == 2


def test_ical_url_sync_preserves_manual_and_disconnect_clears(monkeypatch):
    uid = _create_verified_user()
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    day_str = tomorrow.strftime("%Y%m%d")

    db = TestingSessionLocal()
    db.add(
        Availability(
            user_id=uid,
            date=tomorrow,
            start_time=time(22, 0),
            end_time=time(23, 0),
            title="Manual Slot",
            source="manual",
        )
    )
    db.commit()
    db.close()

    ics_bytes = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:meeting-1\r\n"
        f"DTSTART:{day_str}T110000Z\r\n"
        f"DTEND:{day_str}T130000Z\r\n"
        "SUMMARY:Lunch Meeting\r\n"
        "END:VEVENT\r\n"
    )
    monkeypatch.setattr(ical_service, "fetch_ics_bytes", lambda url: ics_bytes)

    token = create_access_token(data={"sub": str(uid)})
    headers = {"Authorization": f"Bearer {token}"}

    res = client.post(
        "/api/calendar/ical/sync",
        json={
            "ical_url": "webcal://calendar.google.com/calendar/ical/test/basic.ics",
            "days_ahead": 3,
            "window_start": "09:00",
            "window_end": "17:00",
            "timezone": "UTC",
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["synced_slots"] >= 2

    slots = client.get("/api/availability", headers=headers).json()
    tomorrow_ical = [s for s in slots if s["date"] == tomorrow.isoformat() and s["source"] == "ical"]
    assert [(s["start_time"][:5], s["end_time"][:5]) for s in tomorrow_ical] == [
        ("09:00", "11:00"),
        ("13:00", "17:00"),
    ]
    assert any(s["source"] == "manual" and s["title"] == "Manual Slot" for s in slots)

    # Disconnect removes iCal slots & saved URL, keeps manual slot
    disc = client.delete("/api/calendar/ical", headers=headers)
    assert disc.status_code == 200
    after = client.get("/api/availability", headers=headers).json()
    assert len(after) == 1
    assert after[0]["source"] == "manual"


def test_ical_file_upload_imports_free_slots():
    uid = _create_verified_user(username="ical_uploader", email="upload@example.com")
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    day_str = tomorrow.strftime("%Y%m%d")

    ics_bytes = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:uploaded-1\r\n"
        f"DTSTART:{day_str}T100000Z\r\n"
        f"DTEND:{day_str}T120000Z\r\n"
        "SUMMARY:Busy Block\r\n"
        "END:VEVENT\r\n"
    )

    token = create_access_token(data={"sub": str(uid)})
    headers = {"Authorization": f"Bearer {token}"}

    res = client.post(
        "/api/calendar/ical/upload",
        files={"file": ("calendar.ics", ics_bytes, "text/calendar")},
        data={"days_ahead": "2", "window_start": "08:00", "window_end": "16:00", "timezone": "UTC"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["synced_slots"] >= 2

    slots = client.get("/api/availability", headers=headers).json()
    tomorrow_ical = [s for s in slots if s["date"] == tomorrow.isoformat() and s["source"] == "ical"]
    assert [(s["start_time"][:5], s["end_time"][:5]) for s in tomorrow_ical] == [
        ("08:00", "10:00"),
        ("12:00", "16:00"),
    ]


def test_multiple_ical_calendars_merge_busy_and_individual_delete(monkeypatch):
    uid = _create_verified_user(username="multi_ical", email="multi_ical@example.com")
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    day_str = tomorrow.strftime("%Y%m%d")

    personal_ics = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:personal-1\r\n"
        f"DTSTART:{day_str}T100000Z\r\n"
        f"DTEND:{day_str}T113000Z\r\n"
        "SUMMARY:Dentist\r\n"
        "END:VEVENT\r\n"
    )
    work_ics = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:work-1\r\n"
        f"DTSTART:{day_str}T110000Z\r\n"
        f"DTEND:{day_str}T130000Z\r\n"
        "SUMMARY:Sprint Review\r\n"
        "END:VEVENT\r\n"
    )
    side_ics = _build_ics(
        "BEGIN:VEVENT\r\n"
        "UID:side-1\r\n"
        f"DTSTART:{day_str}T150000Z\r\n"
        f"DTEND:{day_str}T160000Z\r\n"
        "SUMMARY:Gym\r\n"
        "END:VEVENT\r\n"
    )

    feeds = {
        "https://example.com/personal.ics": personal_ics,
        "https://example.com/work.ics": work_ics,
    }
    monkeypatch.setattr(ical_service, "fetch_ics_bytes", lambda url: feeds[url])

    token = create_access_token(data={"sub": str(uid)})
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Add Personal URL calendar
    res1 = client.post(
        "/api/calendar/ical/sync",
        json={
            "name": "Personal",
            "ical_url": "https://example.com/personal.ics",
            "days_ahead": 2,
            "window_start": "09:00",
            "window_end": "17:00",
            "timezone": "UTC",
        },
        headers=headers,
    )
    assert res1.status_code == 200, res1.text

    # 2. Add Work URL calendar (overlapping busy 11:00-13:00 with Personal 10:00-11:30 -> busy 10:00-13:00)
    res2 = client.post(
        "/api/calendar/ical/sync",
        json={
            "name": "Work",
            "ical_url": "https://example.com/work.ics",
            "days_ahead": 2,
            "window_start": "09:00",
            "window_end": "17:00",
            "timezone": "UTC",
        },
        headers=headers,
    )
    assert res2.status_code == 200, res2.text

    # 3. Upload a third .ics calendar (busy 15:00-16:00)
    res3 = client.post(
        "/api/calendar/ical/upload",
        files={"file": ("fitness.ics", side_ics, "text/calendar")},
        data={"name": "Fitness", "days_ahead": "2", "window_start": "09:00", "window_end": "17:00", "timezone": "UTC"},
        headers=headers,
    )
    assert res3.status_code == 200, res3.text

    # Verify list endpoint returns all 3 calendars
    cals = client.get("/api/calendar/ical", headers=headers).json()
    assert [(c["name"], c["source_type"]) for c in cals] == [
        ("Personal", "url"),
        ("Work", "url"),
        ("Fitness", "upload"),
    ]

    # Merged free slots in [09:00, 17:00] excluding 10:00-13:00 and 15:00-16:00
    slots = client.get("/api/availability", headers=headers).json()
    tomorrow_ical = [s for s in slots if s["date"] == tomorrow.isoformat() and s["source"] == "ical"]
    assert [(s["start_time"][:5], s["end_time"][:5]) for s in tomorrow_ical] == [
        ("09:00", "10:00"),
        ("13:00", "15:00"),
        ("16:00", "17:00"),
    ]

    # 4. Delete Work calendar -> Personal (10:00-11:30) and Fitness (15:00-16:00) remain
    work_id = cals[1]["id"]
    del_res = client.delete(f"/api/calendar/ical/{work_id}", headers=headers)
    assert del_res.status_code == 200, del_res.text

    # Re-sync with remaining calendars using same window to verify Work is gone
    res_resync = client.post(
        "/api/calendar/ical/sync",
        json={"days_ahead": 2, "window_start": "09:00", "window_end": "17:00", "timezone": "UTC"},
        headers=headers,
    )
    assert res_resync.status_code == 200, res_resync.text

    slots_after = client.get("/api/availability", headers=headers).json()
    tomorrow_after = [s for s in slots_after if s["date"] == tomorrow.isoformat() and s["source"] == "ical"]
    assert [(s["start_time"][:5], s["end_time"][:5]) for s in tomorrow_after] == [
        ("09:00", "10:00"),
        ("11:30", "15:00"),
        ("16:00", "17:00"),
    ]

    # Deleting missing calendar returns 404
    missing_res = client.delete("/api/calendar/ical/999999", headers=headers)
    assert missing_res.status_code == 404
