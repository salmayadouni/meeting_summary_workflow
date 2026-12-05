"""
Decide what a chat message may do, and enforce it in code.

The model only *classifies* the message. What each class is allowed to do is
decided here and enforced by the runner and the agent:

    new_meeting → the meeting tools (as for the first message)
    question    → READ-ONLY tools only (contacts lookup): nothing can be sent, created or deleted
    action      → only the tools for the operations the user named; an email
                  only to the people the request refers to ("him", "her",
                  "another one" are resolved by the classifier from the chat)
    unclear     → no tools: a clarification question is returned

Unsafe or uncertain results fall back to "unclear" (fail closed): a classifier
error, an action without a named operation, an action before any meeting, an
email request whose recipient could not be resolved, or a recipient nobody in
this chat or the contacts is called.

"another_email" (the user explicitly wants an additional email to someone who
may already have been emailed: reminder, follow-up, correction, resend) does
not send anything by itself: the email tool still requires the user's explicit
"send again" approval, with the previous email shown.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from src.agent.tool_schemas import READ_ONLY_TOOLS, TOOLS
from src.conversation.models import Conversation, Intent
from src.conversation.prompts import (
    DEFAULT_CLARIFICATION,
    INTENT_PROMPT,
    NO_MEETING_YET,
    UNKNOWN_RECIPIENT,
    WHICH_ACTION,
    WHICH_RECIPIENT,
)
from src.conversation.sanitize import truncate
from src.services.contacts import NOT_FOUND, load_contacts, resolve_contact

logger = logging.getLogger(__name__)

INTENT_MODEL = "gpt-4o-mini"

MEETING_TOOLS = frozenset(tool["function"]["name"] for tool in TOOLS)
# Read-only tools are allowed for every intent that runs tools: they have no external side effect.
ACTION_TOOLS = {
    "send_email":            "send_email_with_confirmation",
    "create_calendar_event": "create_calendar_event",
    "delete_calendar_event": "delete_calendar_event",
}

# A first message this long, or with this many lines, is meeting notes (no model call needed).
NOTES_MIN_CHARS = 200
NOTES_MIN_LINES = 4

RECENT_TURNS    = 6    # previous messages the classifier sees (to resolve "him", "it", "yes")
MAX_RECIPIENTS  = 10
MAX_EMAIL_RECORDS = 20
SEND_EMAIL = "send_email"


@dataclass(frozen=True)
class Decision:
    intent: str
    tools: frozenset[str] = field(default_factory=frozenset)
    clarification: str | None = None
    source: str = "model"        # rule | model | fallback | api
    email_recipients: frozenset[str] | None = None   # None: not restricted (meeting notes)
    another_email: bool = False  # the user explicitly asked for an additional email


def new_meeting(source: str) -> Decision:
    return Decision(Intent.NEW_MEETING, MEETING_TOOLS, source=source)


def unclear(text: str, source: str = "model") -> Decision:
    return Decision(Intent.UNCLEAR, clarification=text, source=source)


def looks_like_meeting_notes(text: str) -> bool:
    return len(text) >= NOTES_MIN_CHARS or len(text.strip().splitlines()) >= NOTES_MIN_LINES


def _recipients(data: dict) -> list[str]:
    value = data.get("recipients")
    names = value if isinstance(value, list) else []
    return [n.strip() for n in names if isinstance(n, str) and n.strip()][:MAX_RECIPIENTS]


def enforce(data: dict, has_meeting: bool, is_known: Callable[[str], bool] | None = None) -> Decision:
    """
    Turn the classifier's JSON into a Decision, applying the rules above.
    `is_known(name)` says whether a recipient is someone this chat or the contacts know.
    """
    intent = data.get("intent") if isinstance(data, dict) else None

    if intent == Intent.QUESTION:
        return Decision(Intent.QUESTION, READ_ONLY_TOOLS)
    if intent == Intent.NEW_MEETING:
        return new_meeting("model")
    if intent == Intent.ACTION:
        requested = data.get("actions") if isinstance(data.get("actions"), list) else []
        tools = frozenset(ACTION_TOOLS[a] for a in requested if a in ACTION_TOOLS)
        if not tools:
            return unclear(WHICH_ACTION)
        if not has_meeting:
            return unclear(NO_MEETING_YET)
        tools |= READ_ONLY_TOOLS
        if SEND_EMAIL not in requested:
            return Decision(Intent.ACTION, tools)
        recipients = _recipients(data)
        if not recipients:
            return unclear(WHICH_RECIPIENT)
        unknown = [name for name in recipients if is_known is not None and not is_known(name)]
        if unknown:
            return unclear(UNKNOWN_RECIPIENT.format(names=", ".join(unknown)))
        return Decision(Intent.ACTION, tools, email_recipients=frozenset(recipients),
                        another_email=data.get("another_email") is True)

    clarification = data.get("clarification") if isinstance(data, dict) else None
    if isinstance(clarification, str) and clarification.strip():
        return unclear(truncate(clarification.strip(), 300))
    return unclear(DEFAULT_CLARIFICATION)


def _recent_turns(conversation: Conversation, limit: int = RECENT_TURNS) -> list[dict]:
    """The last few messages before the current one (lets "yes, do it" or "him" be understood)."""
    previous = conversation.messages[:-1][-limit:]
    return [{"role": m.role, "content": truncate(m.content, 300)} for m in previous]


def _email_records(conversation: Conversation) -> list[dict]:
    """Who was emailed (or not) in this chat, latest first: names to resolve "him" / "her" against."""
    records = []
    for run in reversed(conversation.runs):
        for action in reversed(run.actions):
            if action.tool == "send_email_with_confirmation" and action.args.get("recipient_name"):
                records.append({"recipient": action.args["recipient_name"],
                                "recipient_type": action.args.get("recipient_type"),
                                "status": action.status,
                                "email_kind": action.args.get("email_kind", "initial")})
    return records[:MAX_EMAIL_RECORDS]


def known_people(conversation: Conversation) -> Callable[[str], bool]:
    """A name is known if it was emailed in this chat, is in the meeting notes, or is a contact."""
    meeting = conversation.meeting_run()
    notes = next((m.content for m in conversation.run_messages(meeting.run_id) if m.role == "user"), "") if meeting else ""
    names = {" ".join(r["recipient"].lower().split()) for r in _email_records(conversation)}
    try:
        contacts = load_contacts()
    except Exception:
        logger.warning("Could not read contacts while resolving recipients", exc_info=True)
        contacts = {}

    def is_known(name: str) -> bool:
        lowered = " ".join(name.lower().split())
        first = lowered.split()[0] if lowered else ""
        return bool(lowered) and (
            lowered in names
            or any(n.split()[0] == first for n in names if n)
            or resolve_contact(name, contacts).status != NOT_FOUND   # an ambiguous name is asked about later
            or re.search(rf"(?<!\w){re.escape(first)}(?!\w)", notes.lower()) is not None
        )
    return is_known


async def classify(client, text: str, conversation: Conversation) -> Decision:
    has_meeting = conversation.meeting_run() is not None
    if not has_meeting and looks_like_meeting_notes(text):
        return new_meeting("rule")

    status = ("A meeting has already been processed in this chat." if has_meeting
              else "No meeting has been processed in this chat yet.")
    emails = _email_records(conversation)
    status += "\nEmail records in this chat (latest first): " + (json.dumps(emails) if emails else "none")
    try:
        response = await client.chat.completions.create(
            model=INTENT_MODEL,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": INTENT_PROMPT.format(meeting_status=status)},
                *_recent_turns(conversation),
                {"role": "user", "content": truncate(text, 4000)},
            ],
        )
        data = json.loads(response.choices[0].message.content or "")
    except Exception:
        logger.warning("Intent classification failed; asking for clarification", exc_info=True)
        return unclear(DEFAULT_CLARIFICATION, source="fallback")
    return enforce(data, has_meeting, known_people(conversation))
