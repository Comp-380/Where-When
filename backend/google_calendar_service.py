import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy.orm import Session

from backend.availability_service import merge_intervals, minutes_to_time, time_to_minutes
from backend.models import Availability, User

logger = logging.getLogger("google_calendar")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv(
    "GOOGLE_REDIRECT_URI",
    f"{os.getenv('APP_BASE_URL', 'http://localhost:8000')}/api/auth/google/callback",
)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"

GOOGLE_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/calendar.readonly",
]


def is_google_oauth_configured() -> bool:
    """Return True when Google OAuth client credentials are configured."""
    return bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)


def resolve_timezone(tz_name: Optional[str]) -> ZoneInfo:
    """Resolve an IANA timezone name, falling back to UTC if invalid or empty."""
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            logger.warning("Unknown timezone '%s'; falling back to UTC.", tz_name)
    return ZoneInfo("UTC")


def build_google_auth_url(state: str) -> str:
    """Build the Google OAuth2 authorization URL with offline calendar access."""
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def exchange_code_for_tokens(code: str) -> dict:
    """Exchange an authorization code for Google OAuth tokens."""
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        return resp.json()


def refresh_google_access_token(refresh_token: str) -> dict:
    """Refresh an expired Google OAuth access token using a refresh token."""
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        return resp.json()


def fetch_google_userinfo(access_token: str) -> dict:
    """Fetch authenticated Google user profile information."""
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        return resp.json()


def ensure_valid_access_token(user: User, db: Session) -> str:
    """Return a valid Google access token for the user, refreshing it if expired."""
    now = datetime.now(timezone.utc)
    expires_at = user.google_token_expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if user.google_access_token and expires_at and expires_at > now + timedelta(minutes=2):
        return user.google_access_token

    if not user.google_refresh_token:
        if user.google_access_token:
            return user.google_access_token
        raise ValueError("Google account is not connected or missing refresh token.")

    token_data = refresh_google_access_token(user.google_refresh_token)
    user.google_access_token = token_data["access_token"]
    expires_in = int(token_data.get("expires_in", 3600))
    user.google_token_expires_at = now + timedelta(seconds=expires_in)
    if token_data.get("refresh_token"):
        user.google_refresh_token = token_data["refresh_token"]
    db.commit()
    db.refresh(user)
    return user.google_access_token


def fetch_google_busy_periods(
    access_token: str,
    time_min: datetime,
    time_max: datetime,
    tz_name: str = "UTC",
) -> List[dict]:
    """Query Google Calendar FreeBusy API for busy periods on the primary calendar."""
    payload = {
        "timeMin": time_min.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "timeMax": time_max.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "timeZone": tz_name,
        "items": [{"id": "primary"}],
    }
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            GOOGLE_FREEBUSY_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()

    calendars = data.get("calendars", {})
    primary = calendars.get("primary", {})
    return primary.get("busy", [])


def parse_rfc3339(ts: str) -> datetime:
    """Parse an RFC3339 timestamp string into a timezone-aware datetime."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def split_busy_intervals_by_date(
    busy_periods: List[dict],
    tz_name: str,
    start_date: date,
    end_date: date,
) -> Dict[date, List[Tuple[int, int]]]:
    """Convert RFC3339 busy periods into per-day (start_min, end_min) intervals in local time."""
    tz = resolve_timezone(tz_name)
    by_date: Dict[date, List[Tuple[int, int]]] = {}

    for period in busy_periods:
        raw_start = period.get("start")
        raw_end = period.get("end")
        if not raw_start or not raw_end:
            continue

        local_start = parse_rfc3339(raw_start).astimezone(tz)
        local_end = parse_rfc3339(raw_end).astimezone(tz)
        if local_end <= local_start:
            continue

        cur_date = max(local_start.date(), start_date)
        last_date = min(local_end.date(), end_date)

        while cur_date <= last_date:
            day_start_dt = datetime.combine(cur_date, time(0, 0), tzinfo=tz)
            day_end_dt = day_start_dt + timedelta(days=1)

            seg_start_dt = max(local_start, day_start_dt)
            seg_end_dt = min(local_end, day_end_dt)

            start_min = int((seg_start_dt - day_start_dt).total_seconds() // 60)
            end_min = int((seg_end_dt - day_start_dt).total_seconds() // 60)
            if end_min > start_min:
                by_date.setdefault(cur_date, []).append((start_min, end_min))

            cur_date += timedelta(days=1)

    return by_date


def compute_free_intervals_for_day(
    busy_intervals: List[Tuple[int, int]],
    window_start_min: int,
    window_end_min: int,
    min_slot_minutes: int = 30,
) -> List[Tuple[int, int]]:
    """
    Compute free [start_min, end_min] intervals within [window_start_min, window_end_min]
    by subtracting merged busy intervals.
    """
    if window_end_min <= window_start_min:
        return []

    clamped_busy: List[Tuple[int, int]] = []
    for b_start, b_end in busy_intervals:
        s = max(b_start, window_start_min)
        e = min(b_end, window_end_min)
        if e > s:
            clamped_busy.append((s, e))

    merged_busy = merge_intervals(clamped_busy)
    free_slots: List[Tuple[int, int]] = []
    cursor = window_start_min

    for b_start, b_end in merged_busy:
        if b_start > cursor and (b_start - cursor) >= min_slot_minutes:
            free_slots.append((cursor, b_start))
        cursor = max(cursor, b_end)

    if window_end_min > cursor and (window_end_min - cursor) >= min_slot_minutes:
        free_slots.append((cursor, window_end_min))

    return free_slots


def sync_google_calendar_for_user(
    db: Session,
    user: User,
    days_ahead: int = 14,
    window_start: time = time(8, 0),
    window_end: time = time(22, 0),
    min_slot_minutes: int = 30,
    tz_name: Optional[str] = None,
) -> Tuple[int, date, date, str]:
    """
    Fetch Google Calendar busy blocks for `user` and replace their `google_calendar`
    Availability rows over [today, today + days_ahead - 1] with free intervals.
    """
    effective_tz_name = tz_name or user.timezone or "UTC"
    tz = resolve_timezone(effective_tz_name)
    effective_tz_str = tz.key

    if tz_name and user.timezone != effective_tz_str:
        user.timezone = effective_tz_str

    access_token = ensure_valid_access_token(user, db)

    now_local = datetime.now(tz)
    start_date = now_local.date()
    end_date = start_date + timedelta(days=days_ahead - 1)

    query_start = datetime.combine(start_date, time(0, 0), tzinfo=tz)
    query_end = datetime.combine(end_date + timedelta(days=1), time(0, 0), tzinfo=tz)

    busy_periods = fetch_google_busy_periods(
        access_token=access_token,
        time_min=query_start,
        time_max=query_end,
        tz_name=effective_tz_str,
    )
    busy_by_date = split_busy_intervals_by_date(
        busy_periods=busy_periods,
        tz_name=effective_tz_str,
        start_date=start_date,
        end_date=end_date,
    )

    window_start_min = time_to_minutes(window_start)
    window_end_min = min(time_to_minutes(window_end), 24 * 60 - 1)
    now_min = now_local.hour * 60 + now_local.minute

    db.query(Availability).filter(
        Availability.user_id == user.id,
        Availability.source == "google_calendar",
        Availability.date >= start_date,
        Availability.date <= end_date,
    ).delete(synchronize_session=False)

    created_count = 0
    for offset in range(days_ahead):
        cur_date = start_date + timedelta(days=offset)
        day_win_start = max(window_start_min, now_min) if offset == 0 else window_start_min
        free_intervals = compute_free_intervals_for_day(
            busy_intervals=busy_by_date.get(cur_date, []),
            window_start_min=day_win_start,
            window_end_min=window_end_min,
            min_slot_minutes=min_slot_minutes,
        )
        for f_start, f_end in free_intervals:
            slot = Availability(
                user_id=user.id,
                date=cur_date,
                start_time=minutes_to_time(f_start),
                end_time=minutes_to_time(f_end),
                title="Available (Google)",
                source="google_calendar",
            )
            db.add(slot)
            created_count += 1

    user.last_calendar_sync_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user)
    return created_count, start_date, end_date, effective_tz_str
