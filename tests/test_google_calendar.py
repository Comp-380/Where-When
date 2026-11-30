from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from backend import google_calendar_service as gcal
from backend.auth import create_access_token, create_oauth_state_token
from backend.models import Availability, User
from tests.testing_db import TestingSessionLocal, client


def test_compute_free_intervals_no_busy():
    free = gcal.compute_free_intervals_for_day(
        busy_intervals=[],
        window_start_min=8 * 60,
        window_end_min=22 * 60,
        min_slot_minutes=30,
    )
    assert free == [(8 * 60, 22 * 60)]


def test_compute_free_intervals_merges_busy_and_filters_short_gaps():
    # Busy: 9:00-10:00, 9:30-11:00 (overlaps), 11:15-12:00 (15 min gap < 30 min)
    busy = [(9 * 60, 10 * 60), (9 * 60 + 30, 11 * 60), (11 * 60 + 15, 12 * 60)]
    free = gcal.compute_free_intervals_for_day(
        busy_intervals=busy,
        window_start_min=8 * 60,
        window_end_min=14 * 60,
        min_slot_minutes=30,
    )
    assert free == [(8 * 60, 9 * 60), (12 * 60, 14 * 60)]


def test_split_busy_intervals_across_dates_in_timezone():
    # 2026-11-30 22:00 PST (UTC-8) -> 2026-12-01 06:00 UTC
    # 2026-12-01 02:00 PST (UTC-8) -> 2026-12-01 10:00 UTC
    busy_periods = [
        {"start": "2026-12-01T06:00:00Z", "end": "2026-12-01T10:00:00Z"}
    ]
    by_date = gcal.split_busy_intervals_by_date(
        busy_periods=busy_periods,
        tz_name="America/Los_Angeles",
        start_date=date(2026, 11, 30),
        end_date=date(2026, 12, 1),
    )
    assert by_date[date(2026, 11, 30)] == [(22 * 60, 24 * 60)]
    assert by_date[date(2026, 12, 1)] == [(0, 2 * 60)]


def test_google_login_unconfigured_returns_503(monkeypatch):
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_ID", "")
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_SECRET", "")
    res = client.get("/api/auth/google/login", follow_redirects=False)
    assert res.status_code == 503


def test_google_login_redirects_when_configured(monkeypatch):
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    res = client.get("/api/auth/google/login?tz=America/Los_Angeles", follow_redirects=False)
    assert res.status_code in (302, 307)
    location = res.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth")
    assert "calendar.readonly" in location
    assert "access_type=offline" in location


def test_google_callback_creates_user_and_syncs_free_slots(monkeypatch):
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_SECRET", "test-client-secret")

    monkeypatch.setattr(
        "backend.main.exchange_code_for_tokens",
        lambda code: {
            "access_token": "goog-access-123",
            "refresh_token": "goog-refresh-456",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(
        "backend.main.fetch_google_userinfo",
        lambda access_token: {
            "sub": "google-sub-999",
            "email": "gcal.user@example.com",
            "name": "GCal User",
            "picture": "https://example.com/pic.png",
        },
    )

    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    busy_start = datetime.combine(tomorrow, time(10, 0), tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    busy_end = datetime.combine(tomorrow, time(12, 0), tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(
        gcal,
        "fetch_google_busy_periods",
        lambda access_token, time_min, time_max, tz_name="UTC": [
            {"start": busy_start, "end": busy_end}
        ],
    )

    state = create_oauth_state_token(tz_name="UTC")
    res = client.get(f"/api/auth/google/callback?code=auth-code&state={state}", follow_redirects=False)
    assert res.status_code in (302, 307)

    parsed = urlparse(res.headers["location"])
    qs = parse_qs(parsed.query)
    assert "google_token" in qs

    db = TestingSessionLocal()
    user = db.query(User).filter(User.email == "gcal.user@example.com").first()
    assert user is not None
    assert user.is_verified is True
    assert user.google_sub == "google-sub-999"
    assert user.google_connected is True

    tomorrow_slots = (
        db.query(Availability)
        .filter(
            Availability.user_id == user.id,
            Availability.date == tomorrow,
            Availability.source == "google_calendar",
        )
        .order_by(Availability.start_time.asc())
        .all()
    )
    assert [(s.start_time, s.end_time) for s in tomorrow_slots] == [
        (time(8, 0), time(10, 0)),
        (time(12, 0), time(22, 0)),
    ]
    db.close()


def test_sync_preserves_manual_slots_and_disconnect_clears_google_slots(monkeypatch):
    db = TestingSessionLocal()
    user = User(
        username="sync_tester",
        email="sync@example.com",
        hashed_password="!google-oauth-only!",
        google_sub="sub-sync-1",
        google_access_token="valid-token",
        google_refresh_token="refresh-token",
        google_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        timezone="UTC",
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    manual_slot = Availability(
        user_id=user.id,
        date=tomorrow,
        start_time=time(22, 0),
        end_time=time(23, 0),
        title="Manual Late Slot",
        source="manual",
    )
    db.add(manual_slot)
    db.commit()
    user_id = user.id
    db.close()

    monkeypatch.setattr(
        gcal,
        "fetch_google_busy_periods",
        lambda access_token, time_min, time_max, tz_name="UTC": [],
    )

    token = create_access_token(data={"sub": str(user_id)})
    headers = {"Authorization": f"Bearer {token}"}

    sync_res = client.post(
        "/api/calendar/google/sync",
        json={"days_ahead": 3, "window_start": "09:00", "window_end": "17:00", "timezone": "UTC"},
        headers=headers,
    )
    assert sync_res.status_code == 200, sync_res.text
    assert sync_res.json()["synced_slots"] >= 2

    avail_res = client.get("/api/availability", headers=headers)
    assert avail_res.status_code == 200
    slots = avail_res.json()
    assert any(s["source"] == "manual" and s["title"] == "Manual Late Slot" for s in slots)
    assert any(s["source"] == "google_calendar" for s in slots)

    disc_res = client.delete("/api/calendar/google", headers=headers)
    assert disc_res.status_code == 200

    avail_after = client.get("/api/availability", headers=headers).json()
    assert all(s["source"] == "manual" for s in avail_after)
    assert len(avail_after) == 1


def test_connect_google_to_existing_account_with_different_email(monkeypatch):
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_SECRET", "test-client-secret")

    db = TestingSessionLocal()
    existing_user = User(
        username="yahoo_alice",
        email="alice@yahoo.com",
        hashed_password="hashed_pw_placeholder",
        is_active=True,
        is_verified=True,
    )
    db.add(existing_user)
    db.commit()
    db.refresh(existing_user)
    existing_id = existing_user.id
    db.close()

    token = create_access_token(data={"sub": str(existing_id)})
    url_res = client.post(
        "/api/calendar/google/connect-url?tz=UTC",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert url_res.status_code == 200
    auth_url = url_res.json()["url"]
    state = parse_qs(urlparse(auth_url).query)["state"][0]

    monkeypatch.setattr(
        "backend.main.exchange_code_for_tokens",
        lambda code: {
            "access_token": "goog-access-link",
            "refresh_token": "goog-refresh-link",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(
        "backend.main.fetch_google_userinfo",
        lambda access_token: {
            "sub": "google-sub-different-email",
            "email": "alice.personal@gmail.com",
            "name": "Alice Gmail",
        },
    )
    monkeypatch.setattr(
        gcal,
        "fetch_google_busy_periods",
        lambda access_token, time_min, time_max, tz_name="UTC": [],
    )

    cb_res = client.get(f"/api/auth/google/callback?code=code-1&state={state}", follow_redirects=False)
    assert cb_res.status_code in (302, 307)
    assert "google_token" in parse_qs(urlparse(cb_res.headers["location"]).query)

    db = TestingSessionLocal()
    all_users = db.query(User).all()
    assert len(all_users) == 1
    updated = db.query(User).filter(User.id == existing_id).first()
    assert updated.email == "alice@yahoo.com"
    assert updated.google_sub == "google-sub-different-email"
    assert updated.google_connected is True
    slots = db.query(Availability).filter(Availability.user_id == existing_id, Availability.source == "google_calendar").all()
    assert len(slots) > 0
    db.close()


def test_connect_google_rejects_already_linked_google_sub(monkeypatch):
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(gcal, "GOOGLE_CLIENT_SECRET", "test-client-secret")

    db = TestingSessionLocal()
    user_a = User(
        username="user_a",
        email="a@example.com",
        hashed_password="pw",
        google_sub="shared-google-sub",
        is_active=True,
        is_verified=True,
    )
    user_b = User(
        username="user_b",
        email="b@example.com",
        hashed_password="pw",
        is_active=True,
        is_verified=True,
    )
    db.add_all([user_a, user_b])
    db.commit()
    db.refresh(user_b)
    user_b_id = user_b.id
    db.close()

    token_b = create_access_token(data={"sub": str(user_b_id)})
    url_res = client.post(
        "/api/calendar/google/connect-url",
        headers={"Authorization": f"Bearer {token_b}"},
    )
    state = parse_qs(urlparse(url_res.json()["url"]).query)["state"][0]

    monkeypatch.setattr(
        "backend.main.exchange_code_for_tokens",
        lambda code: {"access_token": "tok", "expires_in": 3600},
    )
    monkeypatch.setattr(
        "backend.main.fetch_google_userinfo",
        lambda access_token: {"sub": "shared-google-sub", "email": "a@example.com"},
    )

    cb_res = client.get(f"/api/auth/google/callback?code=code-2&state={state}", follow_redirects=False)
    assert cb_res.status_code in (302, 307)
    qs = parse_qs(urlparse(cb_res.headers["location"]).query)
    assert "google_error" in qs
    assert "already linked" in qs["google_error"][0].lower()
