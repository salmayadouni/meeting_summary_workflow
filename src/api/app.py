"""
FastAPI server for the dynamic agent architecture.

Serves the web UI, runs a `MeetingAgent` per request and streams its progress
to the browser as Server-Sent Events. Email confirmations come back through
POST /confirm/{session_id}.

Run with:  uv run uvicorn src.api.app:app --reload
"""

import asyncio
import json
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.agent.meeting_agent import MeetingAgent
from src.config import FRONTEND_DIR
from src.session import UISession, sessions

# Maximum wait between two agent events (including the user's email review).
EVENT_TIMEOUT_SECONDS = 120

app = FastAPI(title="Meeting Workflow Agent", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# ── Request models ──────────────────────────────────────────────────

class RunRequest(BaseModel):
    meeting_notes: str


class ConfirmRequest(BaseModel):
    answer:   str  # "Y" send, "N" revise, "C" cancel
    feedback: str = ""


# ── Routes ──────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return HTMLResponse((FRONTEND_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/confirm/{session_id}")
async def confirm(session_id: str, body: ConfirmRequest):
    """Deliver the user's answer to the email the agent is waiting on."""
    session = sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    future = session.confirm_future
    if future is None or future.done():
        raise HTTPException(status_code=409, detail="No pending confirmation.")
    future.set_result({"answer": body.answer.upper(), "feedback": body.feedback})
    return {"status": "ok"}


@app.post("/run")
async def run_agent(request: RunRequest):
    """
    Run the meeting agent and stream all events as SSE.

    Event types:
      {"type": "session",        "session_id": "..."}
      {"type": "agent_thinking", "content": "..."}
      {"type": "tool_call",      "tool": "...", "args": {...}}
      {"type": "tool_result",    "tool": "...", "result": {...}}
      {"type": "confirm_email",  "name":..., "subject":..., "body":..., "recipient_type":...}
      {"type": "result",         "content": "..."}
      {"type": "error",          "content": "..."}
      {"type": "done"}
    """
    notes = request.meeting_notes.strip()
    if not notes:
        raise HTTPException(status_code=400, detail="meeting_notes is empty.")

    session_id = uuid.uuid4().hex
    session    = UISession(session_id=session_id)
    sessions[session_id] = session

    return StreamingResponse(
        _event_stream(session, notes),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def _event_stream(session: UISession, notes: str):
    """Run the agent in the background and forward its queued events until done or error."""
    task: asyncio.Task | None = None
    try:
        yield _sse({"type": "session", "session_id": session.session_id})

        agent = MeetingAgent(session_id=session.session_id)
        task = asyncio.create_task(agent.run(notes))

        while True:
            event = await asyncio.wait_for(session.sse_queue.get(), timeout=EVENT_TIMEOUT_SECONDS)
            yield _sse(event)
            if event.get("type") in ("done", "error"):
                break

        await task

    except asyncio.TimeoutError:
        yield _sse({"type": "error", "content": "Agent timed out."})
    except Exception as exc:
        yield _sse({"type": "error", "content": str(exc)})
    finally:
        # Runs on completion, error, timeout and client disconnect alike.
        _close_session(session, task)


def _close_session(session: UISession, task: asyncio.Task | None) -> None:
    """
    Stop the agent if it is still running and forget the session.

    Without this, an agent waiting for an email confirmation would wait forever
    once nobody is listening (the session is gone, so /confirm returns 404).
    Synchronous on purpose: it must not await inside a cancelled generator.
    """
    if task is not None and not task.done():
        task.cancel()
    future = session.confirm_future
    if future is not None and not future.done():
        future.cancel()
    sessions.pop(session.session_id, None)
