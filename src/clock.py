"""
The application's notion of "now", in one configured timezone.

LLMs do not know today's date. Prompts get it from `date_context()`, computed
at the start of every run (never at import time, so a server running for days
never works with a stale date). `now()` is the single place to freeze time in
tests.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src import config


def app_timezone() -> ZoneInfo:
    """The configured timezone. Raises ZoneInfoNotFoundError for an invalid APP_TIMEZONE."""
    return ZoneInfo(config.APP_TIMEZONE)


app_timezone()  # fail fast at start-up on a misconfigured APP_TIMEZONE


def now() -> datetime:
    """Current time in the application timezone (patch this in tests)."""
    return datetime.now(app_timezone())


def _day(d: date) -> str:
    return f"{d:%A} {d.isoformat()}"


def date_context(current: datetime | None = None) -> str:
    """
    Reference dates for interpreting the notes, e.g. for 2026-12-05 in Europe/Zurich:

        Today is Saturday 2026-12-05 (timezone Europe/Zurich).
        This week (Monday to Sunday): Monday 2026-11-30 to Sunday 2026-12-06; ...
    """
    today = (current or now()).date()
    monday = today - timedelta(days=today.weekday())
    return (
        f"Reference date: today is {_day(today)} (timezone {config.APP_TIMEZONE}).\n"
        f"Current week (Monday to Sunday): {_day(monday)} to {_day(monday + timedelta(days=6))}; "
        f"its Friday is {(monday + timedelta(days=4)).isoformat()}. "
        f"Next week starts on {_day(monday + timedelta(days=7))}.\n"
        "Date rules: if the notes state the meeting date, interpret relative expressions "
        "(\"tomorrow\", \"Friday\", \"next week\", \"before the weekend\") from the meeting date; "
        "otherwise from today. A date written without a year is the next occurrence of that day "
        "on or after the meeting date (or today if the meeting date is unknown). "
        f"Times are local times in {config.APP_TIMEZONE}."
    )
