"""
FastAPI server for the dynamic agent architecture.

Serves the web UI, runs a `MeetingAgent` per request and streams its progress
to the browser as Server-Sent Events. Email confirmations come back through
POST /confirm/{session_id}.

Run with:  uv run uvicorn src.api.app:app --reload
"""

import asyncio
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.agent.meeting_agent import MeetingAgent
from src.api.common import RunRequest, router, sse
from src.config import AGENT_UI_DIR
from src.session import UISession, close_session, sessions

# Maximum wait between two agent events (including the user's email review).
EVENT_TIMEOUT_SECONDS = 120

app = FastAPI(title="Meeting Workflow Agent", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(AGENT_UI_DIR)), name="static")
app.include_router(router)  # /health, /confirm/{session_id}


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return HTMLResponse((AGENT_UI_DIR / "index.html").read_text(encoding="utf-8"))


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


async def _event_stream(session: UISession, notes: str):
    """
    Run the agent in the background and forward its queued events until "done".

    The agent reports failures (LLM error, iteration budget exceeded) as an
    "error" event followed by "done", so the stream forwards both. When the
    stream itself gives up (timeout, unexpected error) it sends the same pair.
    """
    task: asyncio.Task | None = None
    try:
        yield sse({"type": "session", "session_id": session.session_id})

        agent = MeetingAgent(session_id=session.session_id)
        task = asyncio.create_task(agent.run(notes))

        while True:
            event = await asyncio.wait_for(session.sse_queue.get(), timeout=EVENT_TIMEOUT_SECONDS)
            yield sse(event)
            if event.get("type") == "done":
                break

        await task

    except asyncio.TimeoutError:
        yield sse({"type": "error", "content": "Agent timed out."})
        yield sse({"type": "done"})
    except Exception as exc:
        yield sse({"type": "error", "content": str(exc)})
        yield sse({"type": "done"})
    finally:
        # Runs on completion, error, timeout and client disconnect alike.
        close_session(session, task)
