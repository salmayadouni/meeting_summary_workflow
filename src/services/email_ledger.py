"""
Deterministic duplicate protection for outgoing summary emails.

The LLM decides *whom* to email and *what* to write. Whether an email may be
sent, and what gets remembered afterwards, is decided here, in code, around
every send:

    claim = email_ledger.claim(name, meeting_title, meeting_date)
    with claim:
        if claim.duplicate:            # already sent, outcome unknown, or in progress
            ...skip, without asking the user
        ...human review, then the Gmail MCP call...
        claim.record(SENT, ...)        # only once Gmail confirmed the send
        claim.record(UNKNOWN, ...)     # the send was attempted, its outcome is unknown
    # leaving the block releases the in-flight reservation

A meeting is identified as in `deduplication`: same person, same date, title
similarity >= DUPLICATE_SIMILARITY_THRESHOLD.

Concurrency (one process, one event loop, which is how the app runs):
`claim()` checks memory and reserves the email without awaiting, so two
coroutines cannot both pass the check for the same person and meeting; the
second sees the first one's reservation ("in_progress"). The reservation lives
until the attempt ends (sent, cancelled, failed), including the time the user
spends reviewing. Records are written with `memory_transaction`, which re-reads
the file first, so a long review never overwrites newer memory with a stale copy.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.services.deduplication import (
    DUPLICATE_SIMILARITY_THRESHOLD,
    find_most_similar_email,
    meeting_fingerprint,
)
from src.services.memory import load_memory, memory_transaction

SENT    = "sent"      # Gmail confirmed the send
UNKNOWN = "unknown"   # the send was attempted, but whether it went out is unknown

ALREADY_SENT    = "already_sent"
OUTCOME_UNKNOWN = "outcome_unknown"
IN_PROGRESS     = "in_progress"

EXPLANATIONS = {
    ALREADY_SENT:    "This person was already emailed about this meeting.",
    OUTCOME_UNKNOWN: ("A previous attempt to email this person about this meeting may or may not "
                      "have been delivered; check the Gmail 'Sent' folder before sending it again."),
    IN_PROGRESS:     "An email to this person about this meeting is already being reviewed or sent in another run.",
}

# Emails currently being reviewed or sent, in this process.
_in_flight: list[dict] = []


@dataclass(frozen=True)
class Duplicate:
    reason: str        # ALREADY_SENT | OUTCOME_UNKNOWN | IN_PROGRESS
    similarity: float
    match: dict

    @property
    def explanation(self) -> str:
        return EXPLANATIONS[self.reason]


@dataclass
class EmailClaim:
    """The right to send one email (or the reason it must not be sent)."""

    name: str
    meeting_title: str
    meeting_date: str
    duplicate: Duplicate | None = None
    _entry: dict = field(default_factory=dict, repr=False)

    def record(self, status: str, **details) -> bool:
        """
        Persist the outcome of the send. Returns False (and keeps going) if the
        memory file cannot be written: the email is already out, so the failure
        is reported to the caller rather than raised.
        """
        entry = {
            "name":          self.name,
            "meeting_title": self.meeting_title,
            "meeting_date":  self.meeting_date,
            "status":        status,
            "recorded_at":   datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **details,
        }
        try:
            with memory_transaction() as memory:
                memory["sent_emails"].append(entry)
        except OSError:
            return False
        return True

    def release(self) -> None:
        _in_flight[:] = [entry for entry in _in_flight if entry is not self._entry]

    def __enter__(self) -> "EmailClaim":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def find_duplicate(name: str, meeting_title: str, meeting_date: str) -> Duplicate | None:
    """Return why this email must not be sent, or None if it may be."""
    fingerprint = meeting_fingerprint(meeting_title, meeting_date)

    score, match = find_most_similar_email(load_memory()["sent_emails"], name, fingerprint)
    if score >= DUPLICATE_SIMILARITY_THRESHOLD:
        # Entries written before statuses existed (or by the CLI workflow) mean "sent".
        reason = OUTCOME_UNKNOWN if match.get("status") == UNKNOWN else ALREADY_SENT
        return Duplicate(reason, round(score, 2), match)

    score, match = find_most_similar_email(_in_flight, name, fingerprint)
    if score >= DUPLICATE_SIMILARITY_THRESHOLD:
        return Duplicate(IN_PROGRESS, round(score, 2), match)

    return None


def claim(name: str, meeting_title: str, meeting_date: str) -> EmailClaim:
    """
    Check for a duplicate and, if there is none, reserve the email.
    Synchronous on purpose: check and reservation happen without yielding to
    other coroutines.
    """
    duplicate = find_duplicate(name, meeting_title, meeting_date)
    result = EmailClaim(name, meeting_title, meeting_date, duplicate=duplicate)
    if duplicate is None:
        result._entry = {"name": name, "meeting_title": meeting_title, "meeting_date": meeting_date}
        _in_flight.append(result._entry)
    return result
