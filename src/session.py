"""
UI sessions and human-in-the-loop email confirmation.

Each web request to /run creates a `UISession` registered under its id. The
backend pushes Server-Sent Events into `sse_queue`; when an email needs review,
it stores a Future in `confirm_future`, which the /confirm endpoint resolves
with the user's choice. Without a session (CLI), confirmation uses the terminal.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class UISession:
    session_id: str
    sse_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    confirm_future: Optional[asyncio.Future] = None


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
) -> tuple[str, str]:
    """
    Show an email preview and wait for the user's decision.

    Returns (choice, feedback): choice is "Y" (send), "N" (revise, with
    feedback) or "C" (cancel). Uses the browser modal when a UI session
    exists, otherwise the terminal.
    """
    session = get_session(session_id)

    if session is not None:
        await session.sse_queue.put({
            "type":           "confirm_email",
            "name":           name,
            "recipient_type": recipient_type,
            "subject":        subject,
            "body":           body,
        })
        future = asyncio.get_running_loop().create_future()
        session.confirm_future = future
        response = await future
        return response.get("answer", "C").strip().upper(), response.get("feedback", "").strip()

    _print_email_preview(name, recipient_type, subject, body)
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
