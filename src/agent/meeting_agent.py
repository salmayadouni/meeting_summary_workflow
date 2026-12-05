"""
Dynamic architecture: an LLM agent that decides which tools to call.

Instead of a fixed pipeline, GPT-4o receives the raw meeting notes and calls
tools (check memory, email people, create/delete calendar events, summarise)
in whatever order the notes require. `MeetingAgent` runs that loop, dispatches
each tool call to a handler, and streams progress to the browser as SSE events.
The handlers stay thin: the actual work lives in `src.services`.
"""

import json
import logging
from typing import Any, Awaitable, Callable

import openai

from src.agent.prompts import EMAIL_REVISION_PROMPT, SYSTEM_PROMPT
from src.agent.tool_schemas import TOOLS
from src.config import OPENAI_API_KEY
from src.services import calendar_service, email_service
from src.services.contacts import load_contacts
from src.services.deduplication import (
    DUPLICATE_SIMILARITY_THRESHOLD,
    find_most_similar_email,
    meeting_fingerprint,
)
from src.services.ics import generate_ics
from src.services.memory import load_memory, save_memory
from src.session import ask_email_confirmation, get_session

logger = logging.getLogger(__name__)

AGENT_MODEL    = "gpt-4o"
REVISION_MODEL = "gpt-4o-mini"

ToolResult = dict | list
ToolHandler = Callable[[dict], Awaitable[ToolResult]]


class MeetingAgent:
    """Runs the tool-calling loop for one set of meeting notes (one UI session)."""

    def __init__(self, session_id: str | None = None):
        self.session_id = session_id
        self.client     = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
        self._handlers: dict[str, ToolHandler] = {
            "check_email_sent":             self._check_email_sent,
            "send_email_with_confirmation": self._send_email_with_confirmation,
            "record_email_sent":            self._record_email_sent,
            "create_calendar_event":        self._create_calendar_event,
            "delete_calendar_event":        self._delete_calendar_event,
            "format_summary":               self._format_summary,
        }

    # ── Agent loop ────────────────────────────────────────────────────

    async def run(self, meeting_notes: str) -> None:
        """
        Run the agent until the LLM stops calling tools. All progress is pushed
        to the session's SSE queue; a final "done" event is always emitted.
        """
        messages: list[Any] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": meeting_notes},
        ]

        try:
            while True:
                response = await self.client.chat.completions.create(
                    model=AGENT_MODEL,
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                )
                msg    = response.choices[0].message
                reason = response.choices[0].finish_reason
                messages.append(msg)

                if reason == "stop":
                    if msg.content:
                        await self.emit({"type": "result", "content": msg.content})
                    break

                if not msg.tool_calls:
                    break

                if msg.content:
                    await self.emit({"type": "agent_thinking", "content": msg.content})

                for tool_call in msg.tool_calls:
                    messages.append(await self._run_tool_call(tool_call))

        except Exception as exc:
            logger.exception("Agent error")
            await self.emit({"type": "error", "content": str(exc)})

        finally:
            await self.emit({"type": "done"})

    async def _run_tool_call(self, tool_call) -> dict:
        """Execute one tool call, report it to the UI and return the `tool` message for the LLM."""
        name = tool_call.function.name
        args = json.loads(tool_call.function.arguments)

        await self.emit({"type": "tool_call", "tool": name, "args": args})
        result = await self._execute(name, args)
        await self.emit({"type": "tool_result", "tool": name, "result": result})

        if name == "format_summary":
            await self.emit({"type": "result", "content": args.get("summary", "")})

        return {"role": "tool", "tool_call_id": tool_call.id, "content": json.dumps(result)}

    async def _execute(self, tool_name: str, args: dict) -> ToolResult:
        """Dispatch a tool call to its handler."""
        handler = self._handlers.get(tool_name)
        if handler is None:
            return {"error": f"Unknown tool: {tool_name}"}
        return await handler(args)

    async def emit(self, event: dict) -> None:
        """Push an SSE event to the browser (no-op without a UI session)."""
        session = get_session(self.session_id)
        if session:
            await session.sse_queue.put(event)

    # ── Memory tools ──────────────────────────────────────────────────

    async def _check_email_sent(self, args: dict) -> dict:
        fingerprint = meeting_fingerprint(args.get("meeting_title"), args.get("meeting_date"))
        best_score, best_match = find_most_similar_email(
            load_memory()["sent_emails"], args["name"], fingerprint
        )
        already_sent = best_score >= DUPLICATE_SIMILARITY_THRESHOLD

        return {
            "already_sent": already_sent,
            "similarity":   round(best_score, 2),
            "name":         args["name"],
            "reason":       "Similar meeting already processed" if already_sent else "No similar previous email found",
            "best_match":   best_match,
        }

    async def _record_email_sent(self, args: dict) -> dict:
        memory = load_memory()
        memory["sent_emails"].append({
            "name":          args["name"],
            "meeting_title": args["meeting_title"],
            "meeting_date":  args.get("meeting_date", ""),
            # The fingerprint is derived from meeting_title + meeting_date when checking,
            # exactly as for the check itself; the snapshot is kept for context only.
            "snapshot": {
                "attendees":     args.get("attendees", []),
                "absent_people": args.get("absent_people", []),
                "decisions":     args.get("decisions", []),
                "action_items":  args.get("action_items", []),
            },
        })
        save_memory(memory)
        return {"status": "recorded", "name": args["name"]}

    # ── Email tool (human in the loop) ────────────────────────────────

    async def _send_email_with_confirmation(self, args: dict) -> dict:
        """Ask the user to Send / Revise / Cancel; revise with the LLM until sent or cancelled."""
        name           = args["recipient_name"]
        recipient_type = args["recipient_type"]
        subject        = args["subject"]
        body           = args["body"]

        address = load_contacts().get(name)
        if not address:
            return {"status": "failed", "reason": f"{name} not found in contacts"}

        while True:
            choice, feedback = await ask_email_confirmation(
                self.session_id, name, recipient_type, subject, body
            )

            if choice == "Y":
                ics = self._next_meeting_invite(args)
                await email_service.send_email(address, subject, body, ics_content=ics)
                return {"status": "sent", "name": name, "to": address, "calendar_invite_attached": bool(ics)}

            if choice == "C":
                return {"status": "cancelled_by_user", "name": name}

            if choice == "N" and feedback:
                await self.emit({"type": "agent_thinking", "content": f"Revising email for {name}…"})
                body = await self._revise_email(body, feedback)
            # Any other answer: show the same email again.

    async def _revise_email(self, body: str, feedback: str) -> str:
        response = await self.client.chat.completions.create(
            model=REVISION_MODEL,
            messages=[{"role": "user", "content": EMAIL_REVISION_PROMPT.format(body=body, feedback=feedback)}],
            max_tokens=400,
        )
        return response.choices[0].message.content.strip()

    @staticmethod
    def _next_meeting_invite(args: dict) -> str:
        """
        Build the .ics invite for the next meeting from the tool arguments,
        falling back to the last calendar event cached in memory if the LLM
        did not pass a title and date. Returns "" if there is nothing to attach.
        """
        title    = args.get("next_meeting_title", "").strip()
        date     = args.get("next_meeting_date", "").strip()
        time     = args.get("next_meeting_time", "09:00").strip() or "09:00"
        location = args.get("next_meeting_location", "TBD").strip() or "TBD"

        if not (title and date):
            try:
                events = load_memory().get("created_calendar_events", [])
                if events:
                    last = events[-1]
                    title    = title    or last.get("title", "")
                    date     = date     or last.get("date", "")
                    time     = time     or last.get("time", "09:00")
                    location = location or last.get("location", "TBD")
            except Exception:
                logger.warning("Could not read memory for the calendar invite fallback", exc_info=True)

        return generate_ics(title, date, time, location) if title and date else ""

    # ── Calendar tools ────────────────────────────────────────────────

    async def _create_calendar_event(self, args: dict) -> dict:
        result = await calendar_service.create_event(
            args["title"], args["date"], args["time"], args["location"], args.get("attendees", [])
        )
        # Remember the event so emails can attach it as an invite (see _next_meeting_invite).
        try:
            memory = load_memory()
            memory["created_calendar_events"].append({
                "title":    args["title"],
                "date":     args["date"],
                "time":     args["time"],
                "location": args["location"],
            })
            save_memory(memory)
        except Exception:
            logger.warning("Could not cache the created event in memory", exc_info=True)
        return result

    async def _delete_calendar_event(self, args: dict) -> list:
        return await calendar_service.delete_event(args["title"])

    # ── Final answer ──────────────────────────────────────────────────

    async def _format_summary(self, args: dict) -> dict:
        return {"summary": args["summary"]}
