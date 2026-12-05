"""iCalendar (.ics) invite generation, attached to emails so recipients can add an event in one click."""

import re
import uuid
from datetime import datetime, timedelta, timezone

from src.clock import app_timezone

# (strptime format, use date+time?) tried in order.
_DATE_FORMATS = [
    ("%Y-%m-%d %H:%M", True),
    ("%B %d, %Y %H:%M", True),
    ("%b %d, %Y %H:%M", True),
    ("%B %d %Y %H:%M", True),
    ("%Y-%m-%d", False),
    ("%B %d, %Y", False),
    ("%b %d, %Y", False),
    ("%B %d %Y", False),
]


def parse_datetime(date_str: str, time_str: str) -> datetime | None:
    """Parse "2026-05-21", "May 21, 2026", "May 21st 2026"... with an optional HH:MM time."""
    date_clean = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", date_str).strip()

    for fmt, with_time in _DATE_FORMATS:
        value = f"{date_clean} {time_str}" if with_time else date_clean
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None


def generate_ics(title: str, date_str: str, time_str: str, location: str) -> str:
    """
    Return a one-hour VEVENT invite with a 15-minute reminder, or "" if the date
    cannot be parsed. `date_str` / `time_str` are local to APP_TIMEZONE.
    """
    dt = parse_datetime(date_str, time_str)
    if dt is None:
        return ""

    # The meeting time is local to the app's timezone; written in UTC ("Z") so every
    # recipient's calendar shows it at the right moment (a time without zone is
    # "floating" and would be read in each recipient's own timezone).
    start   = dt.replace(tzinfo=app_timezone()).astimezone(timezone.utc)
    dtstart = start.strftime("%Y%m%dT%H%M%SZ")
    dtend   = (start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")

    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Meeting Workflow//EN\r\n"
        "CALSCALE:GREGORIAN\r\n"
        "METHOD:REQUEST\r\n"
        "BEGIN:VEVENT\r\n"
        f"DTSTART:{dtstart}\r\n"
        f"DTEND:{dtend}\r\n"
        f"SUMMARY:{title}\r\n"
        f"LOCATION:{location}\r\n"
        "DESCRIPTION:Meeting invitation from the Meeting Workflow\r\n"
        f"UID:{uuid.uuid4()}@meeting-workflow\r\n"
        "STATUS:CONFIRMED\r\n"
        "SEQUENCE:0\r\n"
        "BEGIN:VALARM\r\n"
        "TRIGGER:-PT15M\r\n"
        "ACTION:DISPLAY\r\n"
        "DESCRIPTION:Reminder\r\n"
        "END:VALARM\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR"
    )
