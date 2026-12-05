"""
UI sessions and human-in-the-loop email confirmation.

Each web request to /run creates a `UISession` registered under its id. The
backend pushes Server-Sent Events into `sse_queue`; when an email needs review,
it stores a Future in `confirm_future`, which the /confirm endpoint resolves
with the user's choice. Without a session (CLI), confirmation uses the terminal.

Every preview carries a fresh `approval_id`: an answer is accepted only for the
preview it was given for, so a stale or replayed answer cannot approve another
email (or a revised version of the same one). Sending again to someone already
emailed about the meeting (a resend) additionally needs `resend_confirmed`.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class PendingApproval:
    approval_id: str
    resend: bool = False        # True: a "send again" approval is required


@dataclass
class UISession:
    session_id: str
    sse_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    confirm_future: Optional[asyncio.Future] = None
    pending_approval: Optional[PendingApproval] = None


class ApprovalRejected(ValueError):
    """An answer that does not approve the email currently shown."""


def check_answer(pending: PendingApproval | None, answer: str, approval_id: str | None,
                 resend_confirmed: bool) -> None:
    """
    Raise ApprovalRejected unless the answer may be applied to the pending preview.

    - An approval_id, when given, must be the one of the preview being shown.
    - Sending a resend needs that approval_id AND resend_confirmed: a plain "Y"
      (an older client, a replayed request) never sends an email twice.
    Revise and Cancel never send, so they are not restricted further.
    """
    if pending is None:
        return
    if approval_id is not None and approval_id != pending.approval_id:
        raise ApprovalRejected("This answer is for another email preview; it was not applied.")
    if pending.resend and answer == "Y" and not (approval_id == pending.approval_id and resend_confirmed):
        raise ApprovalRejected("Sending this email again requires explicit confirmation of this preview.")


# session_id -> UISession. Populated by the API before running the agent and
# cleaned up when the SSE stream closes.
sessions: dict[str, UISession] = {}


def get_session(session_id: str | None) -> UISession | None:
    return sessions.get(session_id) if session_id else None


def close_session(session: UISession, task: asyncio.Task | None) -> None:
    """
    Stop the background run if it is still going and forget the session.

    Without this, a run waiting for an email confirmation would wait forever
    once nobody is listening (the session is gone, so /confirm returns 404).
    Synchronous on purpose: it must not await inside a cancelled generator.
    """
    if task is not None and not task.done():
        task.cancel()
    future = session.confirm_future
    if future is not None and not future.done():
        future.cancel()
    sessions.pop(session.session_id, None)


async def ask_email_confirmation(
    session_id: str | None,
    name: str,
    recipient_type: str,
    subject: str,
    body: str,
    resend: dict | None = None,
) -> tuple[str, str]:
    """
    Show an email preview and wait for the user's decision.

    Returns (choice, feedback): choice is "Y" (send), "N" (revise, with
    feedback), "C" (cancel), or "" when the answer was not valid for this
    preview (the caller shows it again). Uses the browser modal when a UI
    session exists, otherwise the terminal.

    `resend` (previous email metadata) marks an email to someone already emailed
    about this meeting: the preview says so, and only an explicit "send again"
    confirmation of this very preview is accepted as "Y".
    """
    session = get_session(session_id)

    if session is not None:
        pending = PendingApproval(approval_id=uuid.uuid4().hex, resend=resend is not None)
        event = {
            "type":           "confirm_email",
            "name":           name,
            "recipient_type": recipient_type,
            "subject":        subject,
            "body":           body,
            "approval_id":    pending.approval_id,
        }
        if resend is not None:
            event["resend"] = resend
        future = asyncio.get_running_loop().create_future()
        session.confirm_future, session.pending_approval = future, pending
        await session.sse_queue.put(event)
        try:
            response = await future
        finally:
            if session.pending_approval is pending:
                session.pending_approval = None
        choice = str(response.get("answer", "C")).strip().upper()
        try:   # enforced here too, whoever resolved the future
            check_answer(pending, choice, response.get("approval_id"), bool(response.get("resend_confirmed")))
        except ApprovalRejected:
            return "", ""
        return choice, str(response.get("feedback", "")).strip()

    _print_email_preview(name, recipient_type, subject, body)
    if resend is not None:
        print(f"Already emailed about this meeting: {resend}. Answering Y sends it AGAIN.")
    choice = (await _terminal_input("\nSend, revise, or cancel? [Y/N/C]: ")).strip().upper()
    if choice == "N":
        return "N", await _terminal_input("What should change? ")
    return choice, ""


async def _terminal_input(prompt: str) -> str:
    """Read a line from stdin without blocking the event loop."""
    return await asyncio.get_running_loop().run_in_executor(None, input, prompt)


def _print_email_preview(name: str, recipient_type: str, subject: str, body: str) -> None:
    separator = "-" * 60
    print()
    print(separator)
    print(f"Email preview for {name} ({recipient_type})")
    print(separator)
    print(f"To: {name}")
    print(f"Subject: {subject}")
    print(separator)
    print(body)
    print(separator)
