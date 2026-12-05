"""
FastAPI server for the dynamic agent architecture.

Serves the web UI and the conversations API. Each message starts one run,
whose progress streams to the browser as Server-Sent Events; email
confirmations come back through POST /confirm/{session_id}.

    POST /conversations                     → {"conversation_id"}       (New chat)
    GET  /conversations/{id}                → messages, runs and action records
    POST /conversations/{id}/messages       → SSE stream of one run (409 if one is running)
    POST /run                               → one-shot: new conversation + meeting notes

Run with:  uv run uvicorn src.api.app:app --reload
"""

import asyncio
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.api.common import RunRequest, router, sse
from src.config import AGENT_UI_DIR
from src.conversation.models import Conversation, Intent, Run, RunStatus
from src.conversation.service import INTERRUPTED_MESSAGE, ConversationRunner
from src.conversation.store import ConversationBusy, ConversationNotFound, store
from src.session import UISession, close_session, sessions

# Maximum wait between two agent events (including the user's email review).
EVENT_TIMEOUT_SECONDS = 120

app = FastAPI(title="Meeting Workflow Agent", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(AGENT_UI_DIR)), name="static")
app.include_router(router)  # /health, /confirm/{session_id}


class MessageRequest(BaseModel):
    content: str


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return HTMLResponse((AGENT_UI_DIR / "index.html").read_text(encoding="utf-8"))


@app.post("/conversations", status_code=201)
async def create_conversation():
    return {"conversation_id": store.create().conversation_id}


@app.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    conversation = _load(conversation_id)
    return {**conversation.to_dict(), "busy": store.is_busy(conversation_id)}


@app.post("/conversations/{conversation_id}/messages")
async def post_message(conversation_id: str, request: MessageRequest):
    """
    Send a chat message (meeting notes, a question or a request) and stream its run.

    Event types: everything listed for /run, plus
      {"type": "assistant_message", "kind": "answer" | "clarification", "content": "..."}
    """
    text = request.content.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message is empty.")
    return _start_run(_load(conversation_id), text)


@app.post("/run")
async def run_agent(request: RunRequest):
    """
    Process meeting notes in a new conversation and stream all events as SSE.

    Event types:
      {"type": "session",        "session_id": "...", "conversation_id": "...", "run_id": "..."}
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
    return _start_run(store.create(), notes, force_intent=Intent.NEW_MEETING)


def _load(conversation_id: str) -> Conversation:
    try:
        return store.get(conversation_id)
    except ConversationNotFound:
        raise HTTPException(status_code=404, detail="Conversation not found.") from None


def _start_run(conversation: Conversation, text: str, force_intent: str | None = None) -> StreamingResponse:
    # Accepting the message (recording it, opening the run) happens before streaming,
    # so a second message during a run is refused with 409 instead of overlapping.
    try:
        run = store.begin_run(conversation, text)
    except ConversationBusy:
        raise HTTPException(status_code=409, detail="A run is already in progress in this conversation.") from None

    session = UISession(session_id=uuid.uuid4().hex)
    sessions[session.session_id] = session
    return StreamingResponse(
        _event_stream(session, conversation, run, text, force_intent),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _event_stream(session: UISession, conversation: Conversation, run: Run, text: str,
                        force_intent: str | None = None):
    """
    Run the message in the background and forward its queued events until "done".

    Failures are reported as an "error" event followed by "done". If the stream
    stops early (timeout, page closed), the run is cancelled and recorded as
    interrupted; the conversation and its records stay.
    """
    task: asyncio.Task | None = None
    try:
        yield sse({"type": "session", "session_id": session.session_id,
                   "conversation_id": conversation.conversation_id, "run_id": run.run_id})

        runner = ConversationRunner(conversation, run, session.session_id, force_intent=force_intent)
        task = asyncio.create_task(runner.run(text))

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
        if run.status == RunStatus.RUNNING:   # e.g. cancelled before the runner could record it
            store.end_run(conversation, run, RunStatus.INTERRUPTED, INTERRUPTED_MESSAGE)
