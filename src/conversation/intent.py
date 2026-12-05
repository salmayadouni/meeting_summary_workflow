"""
Decide what a chat message may do, and enforce it in code.

The model only *classifies* the message. What each class is allowed to do is
decided here and enforced by the runner and the agent:

    new_meeting → the meeting tools (as for the first message)
    question    → no tools at all: nothing can be sent, created or deleted
    action      → only the tools for the operations the user named
    unclear     → no tools: a clarification question is returned

Unsafe or uncertain results fall back to "unclear" (fail closed): a classifier
error, an action without a named operation, or an action before any meeting.
"""

import json
import logging
from dataclasses import dataclass, field

from src.agent.tool_schemas import TOOLS
from src.conversation.models import Conversation, Intent
from src.conversation.prompts import DEFAULT_CLARIFICATION, INTENT_PROMPT, NO_MEETING_YET, WHICH_ACTION
from src.conversation.sanitize import truncate

logger = logging.getLogger(__name__)

INTENT_MODEL = "gpt-4o-mini"

MEETING_TOOLS = frozenset(tool["function"]["name"] for tool in TOOLS)
ACTION_TOOLS = {
    "send_email":            "send_email_with_confirmation",
    "create_calendar_event": "create_calendar_event",
    "delete_calendar_event": "delete_calendar_event",
}

# A first message this long, or with this many lines, is meeting notes (no model call needed).
NOTES_MIN_CHARS = 200
NOTES_MIN_LINES = 4


@dataclass(frozen=True)
class Decision:
    intent: str
    tools: frozenset[str] = field(default_factory=frozenset)
    clarification: str | None = None
    source: str = "model"        # rule | model | fallback | api


def new_meeting(source: str) -> Decision:
    return Decision(Intent.NEW_MEETING, MEETING_TOOLS, source=source)


def unclear(text: str, source: str = "model") -> Decision:
    return Decision(Intent.UNCLEAR, clarification=text, source=source)


def looks_like_meeting_notes(text: str) -> bool:
    return len(text) >= NOTES_MIN_CHARS or len(text.strip().splitlines()) >= NOTES_MIN_LINES


def enforce(data: dict, has_meeting: bool) -> Decision:
    """Turn the classifier's JSON into a Decision, applying the rules above."""
    intent = data.get("intent") if isinstance(data, dict) else None

    if intent == Intent.QUESTION:
        return Decision(Intent.QUESTION)
    if intent == Intent.NEW_MEETING:
        return new_meeting("model")
    if intent == Intent.ACTION:
        requested = data.get("actions") if isinstance(data.get("actions"), list) else []
        tools = frozenset(ACTION_TOOLS[a] for a in requested if a in ACTION_TOOLS)
        if not tools:
            return unclear(WHICH_ACTION)
        if not has_meeting:
            return unclear(NO_MEETING_YET)
        return Decision(Intent.ACTION, tools)

    clarification = data.get("clarification") if isinstance(data, dict) else None
    if isinstance(clarification, str) and clarification.strip():
        return unclear(truncate(clarification.strip(), 300))
    return unclear(DEFAULT_CLARIFICATION)


def _recent_turns(conversation: Conversation, limit: int = 4) -> list[dict]:
    """The last few messages before the current one (lets "yes, do it" be understood)."""
    previous = conversation.messages[:-1][-limit:]
    return [{"role": m.role, "content": truncate(m.content, 300)} for m in previous]


async def classify(client, text: str, conversation: Conversation) -> Decision:
    has_meeting = conversation.meeting_run() is not None
    if not has_meeting and looks_like_meeting_notes(text):
        return new_meeting("rule")

    status = ("A meeting has already been processed in this chat." if has_meeting
              else "No meeting has been processed in this chat yet.")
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
    return enforce(data, has_meeting)
