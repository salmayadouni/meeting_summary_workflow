"""
Text normalisation and duplicate-email detection.

The agent decides whether a person was already emailed about a meeting by
comparing the meeting's fingerprint (date + title) with those of the emails
recorded in memory: same person, same date and similar title (fuzzy match,
to tolerate the LLM wording the title slightly differently).
"""

from difflib import SequenceMatcher

from src.services.ics import parse_datetime

# Minimum title similarity (same person, same date) for an email to count as already sent.
DUPLICATE_SIMILARITY_THRESHOLD = 0.75


def normalise(value: str | None) -> str:
    """Case- and padding-insensitive form of a name or title (None-safe)."""
    return (value or "").strip().lower()


def normalize_text(text: str) -> str:
    """Lowercase, unify em-dashes and collapse all whitespace to single spaces."""
    return " ".join(text.lower().replace("—", "-").split())


def similarity(a: str, b: str) -> float:
    """Similarity ratio in [0, 1] between two strings, ignoring case and padding."""
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def normalize_date(value: str | None) -> str:
    """ISO date (YYYY-MM-DD) for "2026-05-04", "May 4, 2026", "May 4th 2026"...; normalised text otherwise."""
    parsed = parse_datetime(value or "", "")
    return parsed.date().isoformat() if parsed else normalize_text(value or "")


def meeting_fingerprint(meeting_title: str | None, meeting_date: str | None) -> tuple[str, str]:
    """
    Identity of a meeting: (normalised date, normalised title).

    Built from the same two fields when checking and when recording, so a
    meeting is always represented the same way. Attendees, decisions and tasks
    are deliberately left out: the LLM may phrase them differently every time.
    """
    return normalize_date(meeting_date), normalize_text(meeting_title or "")


def fingerprint_similarity(a: tuple[str, str], b: tuple[str, str]) -> float:
    """0 for meetings on two different known dates, otherwise the similarity of their titles."""
    (date_a, title_a), (date_b, title_b) = a, b
    if date_a and date_b and date_a != date_b:
        return 0.0
    return similarity(title_a, title_b)


def find_most_similar_email(
    sent_emails: list[dict], name: str, fingerprint: tuple[str, str]
) -> tuple[float, dict | None]:
    """Return (best score, best matching entry) among the emails already sent to `name`."""
    best_score: float = 0
    best_match = None

    for entry in sent_emails:
        if normalise(entry.get("name", "")) != normalise(name):
            continue
        stored = meeting_fingerprint(entry.get("meeting_title"), entry.get("meeting_date"))
        score = fingerprint_similarity(fingerprint, stored)
        if score > best_score:
            best_score, best_match = score, entry

    return best_score, best_match
