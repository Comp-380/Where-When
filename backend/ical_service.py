from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
import icalendar
import recurring_ical_events
from sqlalchemy.orm import Session

from backend.availability_service import minutes_to_time, time_to_minutes
from backend.google_calendar_service import (
    compute_free_intervals_for_day,
    resolve_timezone,
    split_busy_intervals_by_date,
)
from backend.models import Availability, User


def normalize_ical_url(raw_url: str) -> str:
    """Validate and normalize an iCal subscription URL (converting webcal:// to https://)."""
    url = raw_url.strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Invalid iCal URL. Must start with http://, https://, or webcal://.")
    return url


def fetch_ics_bytes(url: str) -> bytes:
    """Download an .ics calendar feed from the given URL."""
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.content


def extract_busy_periods_from_ics(
    ics_bytes: bytes,
    start_date: date,
    end_date: date,
    tz_name: str = "UTC",
) -> List[dict]:
    """
    Parse an .ics payload, expand recurring events within [start_date, end_date],
    and return busy periods as [{"start": iso, "end": iso}, ...] skipping TRANSPARENT events.
    """
    tz = resolve_timezone(tz_name)
    cal = icalendar.Calendar.from_ical(ics_bytes)

    query_start = datetime.combine(start_date, time(0, 0), tzinfo=tz)
    query_end = datetime.combine(end_date + timedelta(days=1), time(0, 0), tzinfo=tz)

    events = recurring_ical_events.of(cal).between(query_start, query_end)
    busy_periods: List[dict] = []

    for event in events:
        transp = str(event.get("TRANSP", "OPAQUE")).upper()
        if transp == "TRANSPARENT":
            continue
        status_val = str(event.get("STATUS", "")).upper()
        if status_val == "CANCELLED":
            continue

        dtstart_prop = event.get("DTSTART")
        if not dtstart_prop:
            continue
        dtstart = dtstart_prop.dt

        dtend_prop = event.get("DTEND")
        if dtend_prop:
            dtend = dtend_prop.dt
        else:
            duration_prop = event.get("DURATION")
            if duration_prop:
                dtend = dtstart + duration_prop.dt
            elif isinstance(dtstart, date) and not isinstance(dtstart, datetime):
                dtend = dtstart + timedelta(days=1)
            else:
                dtend = dtstart + timedelta(hours=1)

        # Normalize date-only (all-day) values to timezone-aware datetimes
        if isinstance(dtstart, date) and not isinstance(dtstart, datetime):
            start_dt = datetime.combine(dtstart, time(0, 0), tzinfo=tz)
        else:
            start_dt = dtstart if dtstart.tzinfo is not None else dtstart.replace(tzinfo=tz)

        if isinstance(dtend, date) and not isinstance(dtend, datetime):
            end_dt = datetime.combine(dtend, time(0, 0), tzinfo=tz)
        else:
            end_dt = dtend if dtend.tzinfo is not None else dtend.replace(tzinfo=tz)

        if end_dt <= start_dt:
            continue

        busy_periods.append({
            "start": start_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "end": end_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        })

    return busy_periods


def sync_ical_for_user(
    db: Session,
    user: User,
    ics_bytes: Optional[bytes] = None,
    ical_url: Optional[str] = None,
    days_ahead: int = 14,
    window_start: time = time(8, 0),
    window_end: time = time(22, 0),
    min_slot_minutes: int = 30,
    tz_name: Optional[str] = None,
) -> Tuple[int, date, date, str]:
    """
    Sync free availability intervals for `user` from either uploaded `.ics` bytes
    or a saved/provided iCal feed URL.
    """
    effective_tz_name = tz_name or user.timezone or "UTC"
    tz = resolve_timezone(effective_tz_name)
    effective_tz_str = tz.key

    if tz_name and user.timezone != effective_tz_str:
        user.timezone = effective_tz_str

    if ics_bytes is None:
        target_url = ical_url or user.ical_url
        if not target_url:
            raise ValueError("No iCal URL provided or saved for this account.")
        normalized_url = normalize_ical_url(target_url)
        ics_bytes = fetch_ics_bytes(normalized_url)
        user.ical_url = normalized_url

    now_local = datetime.now(tz)
    start_date = now_local.date()
    end_date = start_date + timedelta(days=days_ahead - 1)

    busy_periods = extract_busy_periods_from_ics(
        ics_bytes=ics_bytes,
        start_date=start_date,
        end_date=end_date,
        tz_name=effective_tz_str,
    )
    busy_by_date: Dict[date, List[Tuple[int, int]]] = split_busy_intervals_by_date(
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
        Availability.source == "ical",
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
            db.add(
                Availability(
                    user_id=user.id,
                    date=cur_date,
                    start_time=minutes_to_time(f_start),
                    end_time=minutes_to_time(f_end),
                    title="Available (iCal)",
                    source="ical",
                )
            )
            created_count += 1

    user.last_calendar_sync_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user)
    return created_count, start_date, end_date, effective_tz_str
