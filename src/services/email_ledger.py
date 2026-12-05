"""
Deterministic duplicate protection for outgoing summary emails.

The LLM decides *whom* to email and *what* to write. Whether an email may be
sent, and what gets remembered afterwards, is decided here, in code, around
every send:

    claim = email_ledger.claim(name, meeting_title, meeting_date, follow_up=...)
    with claim:
        if claim.duplicate:            # already sent, outcome unknown, or in progress
            ...skip, without asking the user
        if claim.previous:             # an intentional follow-up to an email already sent
            ...the user must explicitly approve sending again (resend approval)
        ...human review, then the Gmail MCP call...
        claim.record(SENT, ...)        # only once Gmail confirmed the send
        claim.record(UNKNOWN, ...)     # the send was attempted, its outcome is unknown
    # leaving the block releases the in-flight reservation

A meeting is identified as in `deduplication`: same person, same date, title
similarity >= DUPLICATE_SIMILARITY_THRESHOLD.

Accidental duplicates vs intentional follow-ups
-----------------------------------------------
By default (`follow_up=False`, e.g. when meeting notes are processed again), an
email already sent to this person about this meeting blocks the new one.
`follow_up=True` is only passed when the *user* asked for another email in a
follow-up request; the email already sent then does not block, but is returned
as `claim.previous` so the caller can require an explicit resend approval.
Nothing lifts the other two blocks: an unknown delivery outcome (never retried
automatically) and an email to the same person/meeting in progress elsewhere.

Every send is a new, append-only entry (initial email, reminder, follow-up,
update, correction or resend), linked to the email it follows; entries are
never overwritten.

Concurrency (one process, one event loop, which is how the app runs):
`claim()` checks memory and reserves the email without awaiting, so two
coroutines cannot both pass the check for the same person and meeting; the
second sees the first one's reservation ("in_progress"). The reservation lives
until the attempt ends (sent, cancelled, failed), including the time the user
spends reviewing. Records are written with `memory_transaction`, which re-reads
the file first, so a long review never overwrites newer memory with a stale copy.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.services.deduplication import (
    DUPLICATE_SIMILARITY_THRESHOLD,
    fingerprint_similarity,
    meeting_fingerprint,
    normalise,
)
from src.services.memory import load_memory, memory_transaction

SENT    = "sent"      # Gmail confirmed the send
UNKNOWN = "unknown"   # the send was attempted, but whether it went out is unknown

ALREADY_SENT    = "already_sent"
OUTCOME_UNKNOWN = "outcome_unknown"
IN_PROGRESS     = "in_progress"

# Why an email is sent. Entries recorded before kinds existed are initial emails.
INITIAL    = "initial"
EMAIL_KINDS = (INITIAL, "reminder", "follow_up", "update", "correction", "resend")

EXPLANATIONS = {
    ALREADY_SENT:    "This person was already emailed about this meeting.",
    OUTCOME_UNKNOWN: ("A previous attempt to email this person about this meeting may or may not "
                      "have been delivered; check the Gmail 'Sent' folder before sending it again."),
    IN_PROGRESS:     "An email to this person about this meeting is already being reviewed or sent in another run.",
}

# Emails currently being reviewed or sent, in this process.
_in_flight: list[dict] = []


def previous_summary(entry: dict) -> dict:
    """What the user is shown about an email already sent (only the fields that were recorded)."""
    summary = {
        "sent_at": entry.get("recorded_at"),
        "subject": entry.get("subject"),
        "kind":    entry.get("kind") or INITIAL,
        "to":      entry.get("to"),
    }
    return {key: value for key, value in summary.items() if value}


@dataclass(frozen=True)
class Duplicate:
    reason: str        # ALREADY_SENT | OUTCOME_UNKNOWN | IN_PROGRESS
    similarity: float
    match: dict        # the entry that blocks (for ALREADY_SENT: the latest email sent)
    sent_count: int = 0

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
    previous: dict | None = None       # latest email already sent (intentional follow-up only)
    previous_count: int = 0
    _entry: dict = field(default_factory=dict, repr=False)

    def record(self, status: str, kind: str = INITIAL, **details) -> bool:
        """
        Append the outcome of the send as a new entry (never overwriting another).
        Returns False (and keeps going) if the memory file cannot be written: the
        email is already out, so the failure is reported to the caller rather than raised.
        """
        entry = {
            "email_id":      uuid.uuid4().hex,
            "name":          self.name,
            "meeting_title": self.meeting_title,
            "meeting_date":  self.meeting_date,
            "status":        status,
            "kind":          kind,
            "recorded_at":   datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **details,
        }
        if self.previous:
            # Link to the email this one follows (older entries may lack an email_id).
            entry["follows"] = {key: self.previous[key] for key in ("email_id", "message_id", "recorded_at")
                                if self.previous.get(key)}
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


def _matches(entries: list[dict], name: str, fingerprint: tuple[str, str]) -> list[tuple[float, dict]]:
    """Entries for this person and this meeting (similarity >= threshold), in their original order."""
    found = []
    for entry in entries:
        if normalise(entry.get("name")) != normalise(name):
            continue
        stored = meeting_fingerprint(entry.get("meeting_title"), entry.get("meeting_date"))
        score = fingerprint_similarity(fingerprint, stored)
        if score >= DUPLICATE_SIMILARITY_THRESHOLD:
            found.append((score, entry))
    return found


def find_duplicate(name: str, meeting_title: str, meeting_date: str) -> Duplicate | None:
    """
    Return why this email must not be sent as an initial email, or None if it may be.
    Precedence: an unknown outcome, then an email in progress, then an email already sent.
    """
    fingerprint = meeting_fingerprint(meeting_title, meeting_date)
    recorded = _matches(load_memory()["sent_emails"], name, fingerprint)

    # Entries written before statuses existed (or by the CLI workflow) mean "sent".
    unknown = [(score, entry) for score, entry in recorded if entry.get("status") == UNKNOWN]
    if unknown:
        score, entry = max(unknown, key=lambda item: item[0])
        return Duplicate(OUTCOME_UNKNOWN, round(score, 2), entry)

    in_flight = _matches(_in_flight, name, fingerprint)
    if in_flight:
        score, entry = max(in_flight, key=lambda item: item[0])
        return Duplicate(IN_PROGRESS, round(score, 2), entry)

    if recorded:
        best = max(score for score, _ in recorded)
        latest = recorded[-1][1]   # entries are appended, so the last one is the most recent
        return Duplicate(ALREADY_SENT, round(best, 2), latest, sent_count=len(recorded))

    return None


def claim(name: str, meeting_title: str, meeting_date: str, follow_up: bool = False) -> EmailClaim:
    """
    Check for a duplicate and, if the email may go ahead, reserve it.

    `follow_up=True` (the user explicitly asked for another email): an email
    already sent does not block; it is returned as `previous`, and the caller
    must obtain an explicit resend approval. Unknown outcomes and emails in
    progress still block.

    Synchronous on purpose: check and reservation happen without yielding to
    other coroutines.
    """
    duplicate = find_duplicate(name, meeting_title, meeting_date)
    result = EmailClaim(name, meeting_title, meeting_date)

    if duplicate and duplicate.reason == ALREADY_SENT and follow_up:
        result.previous, result.previous_count = duplicate.match, duplicate.sent_count
    elif duplicate:
        result.duplicate = duplicate
        return result

    result._entry = {"name": name, "meeting_title": meeting_title, "meeting_date": meeting_date}
    _in_flight.append(result._entry)
    return result
