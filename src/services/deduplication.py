"""
Text normalisation and duplicate-email detection.

The agent decides whether a person was already emailed about a meeting by
comparing a "fingerprint" (normalised text of the meeting's key fields) with
the fingerprints stored in memory, using fuzzy string similarity.
"""

from difflib import SequenceMatcher

# Minimum similarity between two fingerprints for an email to count as already sent.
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


def meeting_fingerprint(data: dict) -> str:
    """Normalised text built from a meeting's title, people, decisions, tasks and next meeting."""
    parts = [
        data.get("meeting_title", ""),
        " ".join(data.get("attendees", [])),
        " ".join(data.get("absentees", [])),
        " ".join(data.get("key_decisions", [])),
        " ".join(data.get("action_items", [])),
        data.get("next_meeting", ""),
    ]
    return normalize_text(" ".join(parts))


def fingerprint_fields(source: dict, next_meeting: str = "") -> dict:
    """
    Map agent tool arguments (or a stored snapshot) onto the fields used by
    `meeting_fingerprint`.
    """
    return {
        "meeting_title": source.get("meeting_title", ""),
        "attendees":     source.get("attendees", []),
        "absentees":     source.get("absent_people", []),
        "key_decisions": source.get("decisions", []),
        "action_items":  source.get("action_items", []),
        "next_meeting":  next_meeting,
    }


def stored_fingerprint(entry: dict) -> str:
    """Fingerprint of a `sent_emails` memory entry, rebuilt from its snapshot for older entries."""
    if entry.get("fingerprint"):
        return entry["fingerprint"]
    snapshot = entry.get("snapshot", {})
    return meeting_fingerprint(fingerprint_fields({**snapshot, "meeting_title": entry.get("meeting_title", "")}))


def find_most_similar_email(sent_emails: list[dict], name: str, fingerprint: str) -> tuple[float, dict | None]:
    """Return (best similarity score, best matching entry) among the emails sent to `name`."""
    best_score: float = 0
    best_match = None

    for entry in sent_emails:
        if normalise(entry.get("name", "")) != normalise(name):
            continue
        score = similarity(fingerprint, stored_fingerprint(entry))
        if score > best_score:
            best_score, best_match = score, entry

    return best_score, best_match
