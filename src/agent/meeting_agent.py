"""
Dynamic architecture: an LLM agent that decides which tools to call.

Instead of a fixed pipeline, GPT-4o receives the raw meeting notes and calls
tools (email people, create/delete calendar events, summarise)
in whatever order the notes require. `MeetingAgent` runs that loop, dispatches
each tool call to a handler, and streams progress to the browser as SSE events.
The handlers stay thin: the actual work lives in `src.services`.

The same loop serves follow-up action requests (`perform_actions`), with only
the tools the request allows. Each tool call is reported to a `RunRecorder`,
which keeps the conversation's execution records.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

import openai

from src.agent.outcomes import with_action_outcomes
from src.agent.prompts import EMAIL_REVISION_PROMPT, SYSTEM_PROMPT
from src.agent.tool_args import InvalidToolCall, parse_arguments, validate_tool_args
from src.agent.tool_schemas import TOOLS
from src import config
from src.clock import date_context
from src.config import OPENAI_API_KEY
from src.conversation.models import ActionRecord, Run
from src.conversation.recorder import RunRecorder, compact_result
from src.conversation.sanitize import sanitize
from src.integrations.mcp_client import McpToolError
from src.services import calendar_service, email_ledger, email_service
from src.services.contacts import AMBIGUOUS, load_contacts, resolve_contact
from src.services.deduplication import normalise
from src.services.ics import generate_ics
from src.services.memory import memory_transaction
from src.session import ask_email_confirmation, get_session

logger = logging.getLogger(__name__)

AGENT_MODEL    = "gpt-4o"
REVISION_MODEL = "gpt-4o-mini"

ToolResult = dict | list
ToolHandler = Callable[[dict], Awaitable[ToolResult]]


class AgentBudgetExceeded(RuntimeError):
    """The LLM was still requesting tools when the iteration budget ran out."""


@dataclass(frozen=True)
class EmailPolicy:
    """
    What the email tool may do in this run, decided by code (see conversation.intent), not by the agent.

    recipients        None: anyone (processing meeting notes). Otherwise only these people
                      (the ones the user's follow-up request refers to).
    follow_ups        The run is a user's follow-up request, so an email already sent to the same
                      person about the same meeting may be followed by another one (reminder,
                      correction, resend...), always behind an explicit resend approval.
                      Never True when meeting notes are processed: re-processing the same
                      meeting must not email anyone twice.
    another_requested The user's message explicitly asked for another email (from the intent
                      classifier); the agent may also propose one with email_kind.
    """
    recipients: frozenset[str] | None = None
    follow_ups: bool = False
    another_requested: bool = False


def same_person(a: str, b: str) -> bool:
    """"Casey" and "casey martin" are the same person; "Casey" and "Cassie" are not."""
    a, b = normalise(a), normalise(b)
    return bool(a and b) and (a == b or a.startswith(b + " ") or b.startswith(a + " "))


class MeetingAgent:
    """Runs the tool-calling loop for one run (one UI session)."""

    def __init__(
        self,
        session_id: str | None = None,
        max_iterations: int | None = None,
        recorder: RunRecorder | None = None,
        allowed_tools: Iterable[str] | None = None,
        email_policy: EmailPolicy | None = None,
    ):
        self.session_id = session_id
        self.max_iterations = max_iterations or config.AGENT_MAX_ITERATIONS
        self.client     = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
        # Execution records (a throw-away run when the caller does not keep them).
        self.recorder   = recorder or RunRecorder(Run(conversation_id=""))
        # Calendar events created by this agent run (used for email invites).
        self._events_created_this_run: list[dict] = []
        self._handlers: dict[str, ToolHandler] = {
            "send_email_with_confirmation": self._send_email_with_confirmation,
            "create_calendar_event":        self._create_calendar_event,
            "delete_calendar_event":        self._delete_calendar_event,
            "format_summary":               self._format_summary,
            "list_contacts":                self._list_contacts,
            "lookup_contact":               self._lookup_contact,
        }
        # Permission check: tools this run may execute (enforced in _execute, not only offered).
        self.allowed_tools = frozenset(self._handlers if allowed_tools is None else allowed_tools)
        self.email_policy = email_policy or EmailPolicy()
        self._action: ActionRecord | None = None   # record of the tool call in progress
        self._last_record: ActionRecord | None = None   # record of the last finished tool call
        self._summary: str | None = None           # the format_summary text of this run
        self.results: list[str] = []               # summaries shown to the user ("result" events)

    # ── Entry points ──────────────────────────────────────────────────

    async def run(self, meeting_notes: str) -> None:
        """
        Process one set of meeting notes, for at most `max_iterations` LLM
        calls. All progress is pushed to the session's SSE queue; a final
        "done" event is always emitted, after an "error" event if the run
        failed or ran out of budget.
        """
        try:
            await self.process_meeting(meeting_notes)

        except AgentBudgetExceeded as exc:
            logger.warning("Agent budget exceeded: %s", exc)
            await self.emit({"type": "error", "code": "max_iterations", "content": str(exc)})

        except Exception as exc:
            logger.exception("Agent error")
            await self.emit({"type": "error", "content": str(exc)})

        finally:
            await self.emit({"type": "done"})

    async def process_meeting(self, meeting_notes: str) -> None:
        """
        The meeting-notes loop. Raises on failure (no "done" event).

        Exactly one summary is published per run, at the end: the format_summary text
        (or, if the model never called it, its final reply), followed by an outcome
        section generated from this run's execution records, so the summary never
        relies on the model to say what was actually sent, created or deleted.
        The model's closing reply after format_summary is not shown: it would repeat
        the summary.
        """
        messages: list[Any] = [
            {"role": "system", "content": f"{SYSTEM_PROMPT}\n{date_context()}"},
            {"role": "user",   "content": meeting_notes},
        ]
        final = await self._loop(messages)
        summary = self._summary or final
        if summary:
            await self.emit_result(with_action_outcomes(summary, self.recorder.run.actions))

    async def perform_actions(self, system_prompt: str, history: list[dict], request: str) -> str | None:
        """A follow-up action request, with only `allowed_tools`. Returns the closing reply."""
        messages: list[Any] = [{"role": "system", "content": system_prompt}, *history,
                               {"role": "user", "content": request}]
        return await self._loop(messages)

    # ── Agent loop ────────────────────────────────────────────────────

    async def _loop(self, messages: list) -> str | None:
        """Call the LLM and its tools until it stops; return its final text."""
        tools = [t for t in TOOLS if t["function"]["name"] in self.allowed_tools]
        tool_params = {"tools": tools, "tool_choice": "auto"} if tools else {}
        for _ in range(self.max_iterations):
            response = await self.client.chat.completions.create(
                model=AGENT_MODEL,
                messages=messages,
                **tool_params,
            )
            msg    = response.choices[0].message
            reason = response.choices[0].finish_reason
            messages.append(msg)

            if reason == "stop" or not msg.tool_calls:
                return msg.content

            if msg.content:
                await self.emit({"type": "agent_thinking", "content": msg.content})

            for tool_call in msg.tool_calls:
                messages.append(await self._run_tool_call(tool_call))

        raise AgentBudgetExceeded(
            f"Stopped after {self.max_iterations} agent steps without a final answer "
            f"(limit AGENT_MAX_ITERATIONS={self.max_iterations}). Actions already completed "
            f"are kept; no further tool was called."
        )

    async def _run_tool_call(self, tool_call) -> dict:
        """Execute one tool call, report it to the UI and return the `tool` message for the LLM."""
        name = tool_call.function.name
        raw  = tool_call.function.arguments
        call = {"call_id": tool_call.id, "tool": name}
        self._last_record = None

        try:
            args = parse_arguments(raw)
        except ValueError as exc:
            # Malformed JSON: nothing is executed; the model is told why and may retry.
            await self.emit({"type": "tool_call", **call, "args": {"_raw": (raw or "")[:200]}})
            result: ToolResult = InvalidToolCall(name, "invalid_arguments", [str(exc)]).result
            self._last_record = self.recorder.rejected(name, {"_raw": (raw or "")[:200]}, result)
        else:
            await self.emit({"type": "tool_call", **call, "args": sanitize(args)})
            result = await self._execute(name, args)

        # The browser gets the business outcome from the execution record (sent, skipped,
        # failed...), not just "the tool returned", and only the compact, sanitised result.
        event = {"type": "tool_result", **call, "result": compact_result(result)}
        if self._last_record is not None:
            record = self._last_record
            event["action"] = {"action_id": record.action_id, "status": record.status, "reason": record.reason}
        await self.emit(event)

        if name == "format_summary" and isinstance(result, dict) and "summary" in result:
            self._summary = result["summary"]   # published once, with the outcomes, at the end of the run

        return {"role": "tool", "tool_call_id": tool_call.id, "content": json.dumps(result)}

    async def _execute(self, tool_name: str, args: dict) -> ToolResult:
        """
        Validate the arguments and check the tool is allowed for this run, then
        dispatch to the handler and record the outcome. Refused calls have no side effect.
        """
        try:
            valid_args = validate_tool_args(tool_name, args)
        except InvalidToolCall as exc:
            logger.warning("Rejected tool call: %s", exc)
            self._last_record = self.recorder.rejected(tool_name, args, exc.result)
            return exc.result

        if tool_name not in self.allowed_tools:
            result = InvalidToolCall(tool_name, "not_allowed", [
                f"{tool_name} is not allowed for this request. Allowed: {', '.join(sorted(self.allowed_tools)) or 'none'}"
            ]).result
            self._last_record = self.recorder.rejected(tool_name, valid_args, result)
            return result

        action = self._action = self._last_record = self.recorder.start(tool_name, valid_args)
        try:
            result = await self._handlers[tool_name](valid_args)
        except asyncio.CancelledError:
            raise   # the run is interrupted; the conversation store closes open records
        except Exception as exc:
            self.recorder.fail(action, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self._action = None
        self.recorder.finish(action, result)
        return result

    async def emit(self, event: dict) -> None:
        """Push an SSE event to the browser (no-op without a UI session)."""
        session = get_session(self.session_id)
        if session:
            await session.sse_queue.put(event)

    async def emit_result(self, content: str) -> None:
        self.results.append(content)
        await self.emit({"type": "result", "content": content})

    # ── Email tool (deduplication + human in the loop) ────────────────

    async def _send_email_with_confirmation(self, args: dict) -> dict:
        """
        Send one summary email, enforcing the duplicate rules in code:
        check → (skip | human review → send → record). The LLM cannot skip
        the check or forget the record: there is no separate tool for either.

        Another email to someone already emailed about the meeting is only possible
        in a user's follow-up request (EmailPolicy.follow_ups), and only after the
        user explicitly approves sending again, with the previous email shown.
        """
        name = args["recipient_name"]
        kind = args.get("email_kind") or email_ledger.INITIAL
        policy = self.email_policy

        if policy.recipients is not None and not any(same_person(name, r) for r in policy.recipients):
            return {
                "status": "not_allowed",
                "name":   name,
                "detail": (f"{name} is not one of the people this request is about "
                           f"({', '.join(sorted(policy.recipients))}). Nothing was sent."),
            }

        follow_up = policy.follow_ups and (policy.another_requested or kind != email_ledger.INITIAL)
        with email_ledger.claim(name, args["meeting_title"], args["meeting_date"], follow_up=follow_up) as claim:
            if claim.duplicate:
                result = {
                    "status":     "skipped",
                    "name":       name,
                    "reason":     claim.duplicate.reason,
                    "detail":     f"Nothing was sent now. {claim.duplicate.explanation}",
                    "similarity": claim.duplicate.similarity,
                }
                if claim.duplicate.reason == email_ledger.ALREADY_SENT:
                    result["previous"] = email_ledger.previous_summary(claim.duplicate.match)
                    if not policy.follow_ups:
                        result["hint"] = ("To send another email (a reminder, correction or resend), "
                                          "the user can ask for it explicitly in the chat.")
                return result

            contact = resolve_contact(name)
            if contact.status == AMBIGUOUS:
                return {"status": "failed", "name": name, "reason": contact.explanation(),
                        "candidates": contact.candidates}
            if not contact.found:
                return {"status": "failed", "reason": f"{name} not found in contacts"}
            address = contact.email

            if claim.previous and kind == email_ledger.INITIAL:
                kind = "resend"   # the user asked for another email; record it as such
            return await self._review_and_send(claim, args, address, kind)

    async def _review_and_send(self, claim: email_ledger.EmailClaim, args: dict, address: str, kind: str) -> dict:
        """
        Ask the user to Send / Revise / Cancel; revise with the LLM until sent or cancelled.
        For a resend (claim.previous), every preview, including each revision, needs its own
        explicit "send again" approval (enforced in src.session, not by the browser).
        """
        name           = args["recipient_name"]
        recipient_type = args["recipient_type"]
        subject        = args["subject"]
        body           = args["body"]
        resend = None
        if claim.previous:
            resend = {"previous": email_ledger.previous_summary(claim.previous),
                      "previous_count": claim.previous_count, "email_kind": kind}

        action = self._action
        if action and resend:
            action.approval.resend = True
        while True:
            if action:
                self.recorder.awaiting_approval(action)
            choice, feedback = await ask_email_confirmation(
                self.session_id, name, recipient_type, subject, body, resend=resend
            )

            if choice == "Y":
                if action:
                    self.recorder.decided(action, "approved")
                return await self._deliver(claim, address, subject, body, self._next_meeting_invite(args), kind)

            if choice == "C":
                if action:
                    self.recorder.decided(action, "cancelled")
                return self._with_kind({"status": "cancelled_by_user", "name": name}, kind)

            if choice == "N" and feedback:
                if action:
                    self.recorder.revised(action, feedback)
                await self.emit({"type": "agent_thinking", "content": f"Revising email for {name}…"})
                body = await self._revise_email(body, feedback)
            # Any other answer: show the same email again.

    async def _deliver(self, claim: email_ledger.EmailClaim, address: str, subject: str, body: str, ics: str,
                       kind: str = email_ledger.INITIAL) -> dict:
        """
        Call the Gmail MCP server and record the outcome.

        - Gmail confirms (status "sent")   → recorded as sent.
        - Gmail reports an error           → nothing recorded: the email was not sent, a later run may retry.
        - Anything else (connection lost, timeout, run cancelled mid-send, unexpected reply)
          → the email may or may not have gone out: recorded as "unknown", so no run
          re-sends it automatically. Sending twice is judged worse than not at all.
        """
        name = claim.name
        unknown = self._with_kind({
            "status": "unknown_outcome",
            "name":   name,
            "detail": email_ledger.EXPLANATIONS[email_ledger.OUTCOME_UNKNOWN],
        }, kind)
        try:
            response = await email_service.send_email(address, subject, body, ics_content=ics)
        except McpToolError as exc:
            return {"status": "failed", "name": name, "reason": f"Gmail did not send the email: {exc}"}
        except asyncio.CancelledError:
            claim.record(email_ledger.UNKNOWN, kind, to=address, subject=subject, error="run cancelled while sending")
            raise
        except Exception as exc:
            logger.exception("Outcome of the email to %s is unknown", name)
            claim.record(email_ledger.UNKNOWN, kind, to=address, subject=subject, error=f"{type(exc).__name__}: {exc}")
            return unknown

        if not (isinstance(response, dict) and response.get("status") == "sent"):
            claim.record(email_ledger.UNKNOWN, kind, to=address, subject=subject, error="unexpected Gmail response")
            return unknown

        result = self._with_kind({"status": "sent", "name": name, "to": address,
                                  "calendar_invite_attached": bool(ics)}, kind)
        if claim.previous:
            result["resend"] = True
        if not claim.record(email_ledger.SENT, kind, to=address, subject=subject, message_id=response.get("message_id")):
            logger.error("Email to %s was sent but could not be recorded in memory", name)
            result["warning"] = "Sent, but could not be saved to memory: a later run may not know it was sent."
        return result

    @staticmethod
    def _with_kind(result: dict, kind: str) -> dict:
        """Results of initial emails keep their original shape; other kinds say what they were."""
        return result if kind == email_ledger.INITIAL else {**result, "email_kind": kind}

    async def _revise_email(self, body: str, feedback: str) -> str:
        response = await self.client.chat.completions.create(
            model=REVISION_MODEL,
            messages=[{"role": "user", "content": EMAIL_REVISION_PROMPT.format(body=body, feedback=feedback)}],
            max_tokens=400,
        )
        return response.choices[0].message.content.strip()

    def _next_meeting_invite(self, args: dict) -> str:
        """
        Build the .ics invite for the next meeting from the tool arguments.

        If the LLM did not pass both a title and a date, fall back to the last
        event created *during this run* (never to older events in memory, which
        may belong to another meeting). Defaults (09:00, TBD) are applied last,
        so they never hide the event's own time and location.
        Returns "" when there is nothing reliable to attach.
        """
        meeting = {
            field: (args.get(f"next_meeting_{field}") or "").strip()
            for field in ("title", "date", "time", "location")
        }
        if not (meeting["title"] and meeting["date"]):
            if not self._events_created_this_run:
                return ""
            meeting = self._events_created_this_run[-1]

        return generate_ics(
            meeting["title"],
            meeting["date"],
            meeting.get("time") or "09:00",
            meeting.get("location") or "TBD",
        )

    # ── Calendar tools ────────────────────────────────────────────────

    async def _create_calendar_event(self, args: dict) -> dict:
        result = await calendar_service.create_event(
            args["title"], args["date"], args["time"], args["location"], args.get("attendees", [])
        )
        event = {key: args[key] for key in ("title", "date", "time", "location")}
        self._events_created_this_run.append(event)  # see _next_meeting_invite

        # Also persist it: the workflow's MemoryTool uses this list to skip known events.
        try:
            with memory_transaction() as memory:
                memory["created_calendar_events"].append(event)
        except Exception:
            logger.warning("Could not cache the created event in memory", exc_info=True)
        return result

    async def _delete_calendar_event(self, args: dict) -> list:
        return await calendar_service.delete_event(args["title"])

    # ── Final answer ──────────────────────────────────────────────────

    async def _format_summary(self, args: dict) -> dict:
        return {"summary": args["summary"]}

    # ── Read-only tools (no external side effect) ─────────────────────

    async def _list_contacts(self, args: dict) -> dict:
        """Names only: enough to check who is in the contacts, without exposing every address."""
        names = sorted(load_contacts(), key=str.casefold)
        return {"status": "ok", "count": len(names), "contacts": names}

    async def _lookup_contact(self, args: dict) -> dict:
        match = resolve_contact(args["name"])
        result = {"status": match.status, "query": match.query}
        if match.found:
            result.update(name=match.name, email=match.email)
        elif match.candidates:
            result["candidates"] = match.candidates
        return result
