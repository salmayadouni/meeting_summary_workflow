"""
FastAPI server for the fixed workflow architecture (pipeline web UI).

Restored from the original web server (commit 4437221) that was replaced by
the agent server in f562cc1, adapted to the src/ layout. It serves the
pipeline UI, runs the Graphite workflow per request and streams its progress
as Server-Sent Events. Email previews come from EmailSenderTool through the
UI session (keyed by the run's conversation_id) and are answered through
POST /confirm/{session_id}.

Run with:  uv run uvicorn src.api.workflow_app:app --port 8001
"""

import asyncio
import json
import logging
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from src.api.common import RunRequest, router, sse
from src.config import WORKFLOW_UI_DIR
from src.session import UISession, close_session, sessions
from src.workflow.pipeline import publish_meeting_notes, workflow

logging.getLogger("grafi").setLevel(logging.WARNING)
logger.disable("grafi")

# Node names shown in the UI's pipeline panel, in execution order.
NODES = [
    "ExtractorNode", "MemoryNode", "CalendarNode",
    "EmailComposerNode", "EmailSenderNode", "FormatterNode",
]

app = FastAPI(title="Meeting Summary Workflow", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(WORKFLOW_UI_DIR)), name="static")
app.include_router(router)  # /health, /confirm/{session_id}


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return HTMLResponse((WORKFLOW_UI_DIR / "index.html").read_text(encoding="utf-8"))


def summarize_node_output(node_name: str, content: str) -> str:
    """Generate a one-line human-readable summary of a node's output."""
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        lines = [l for l in content.strip().split("\n") if l.strip()]
        return f"Summary ready · {len(lines)} lines"

    if node_name == "ExtractorNode":
        attendees = data.get("attendees", [])
        absent    = data.get("absent_people", [])
        actions   = data.get("action_items", [])
        decisions = data.get("decisions", [])
        cal_events= data.get("calendar_events", [])
        parts = []
        if attendees: parts.append(f"{len(attendees)} attendee(s)")
        if absent:    parts.append(f"{len(absent)} absent")
        if actions:   parts.append(f"{len(actions)} action item(s)")
        if decisions: parts.append(f"{len(decisions)} decision(s)")
        if cal_events:parts.append(f"{len(cal_events)} calendar event(s)")
        return " · ".join(parts) or "Extraction complete"

    if node_name == "MemoryNode":
        attendees = data.get("attendees", [])
        contacts  = data.get("contacts_found", [])
        if contacts:
            return f"Contacts resolved for {len(contacts)} people"
        return f"Memory enriched for {len(attendees)} people"

    if node_name == "CalendarNode":
        cal     = data.get("calendar_result", {})
        created = cal.get("created_events", [])
        deleted = cal.get("deleted_events", [])
        parts = []
        if created: parts.append(f"{len(created)} event(s) created")
        if deleted: parts.append(f"{len(deleted)} cancelled")
        return " · ".join(parts) or "No calendar changes"

    if node_name == "EmailComposerNode":
        emails = data.get("emails", [])
        return f"{len(emails)} email(s) composed" if emails else "No emails to compose"

    if node_name == "EmailSenderNode":
        er     = data.get("email_result", {})
        sent   = len(er.get("sent", []))
        skip   = len(er.get("skipped", []))
        failed = len(er.get("failed", []))
        parts  = []
        if sent:   parts.append(f"{sent} sent")
        if skip:   parts.append(f"{skip} skipped")
        if failed: parts.append(f"{failed} failed")
        return " · ".join(parts) or "No emails processed"

    if node_name == "FormatterNode":
        lines = [l for l in content.strip().split("\n") if l.strip()]
        return f"Summary ready · {len(lines)} lines"

    return "Completed"


@app.post("/run")
async def run_workflow(request: RunRequest):
    """
    Run the fixed workflow and stream SSE events:
      {"type": "session",       "session_id": "..."}
      {"node": "...",           "status": "pending|running|done"}
      {"type": "node_summary",  "node": "...", "summary": "..."}
      {"type": "confirm_email", "name":..., "subject":..., "body":..., "recipient_type":...}
      {"type": "result",        "content": "..."}
      {"type": "error",         "content": "..."}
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
    Run the pipeline in the background and forward its events until it finishes.

    The pipeline's own events and EmailSenderTool's email previews share the
    session's queue. There is no timeout: the user can take as long as they need
    to review an email; closing the tab cancels the run.
    """
    task: asyncio.Task | None = None
    try:
        yield sse({"type": "session", "session_id": session.session_id})
        for node in NODES:
            yield sse({"node": node, "status": "pending"})

        task = asyncio.create_task(_run_pipeline(session, notes))

        while True:
            event = await session.sse_queue.get()
            if event.get("type") == "done":  # internal end-of-run marker, not sent
                break
            yield sse(event)
            if event.get("type") == "error":
                break

    except Exception as exc:
        yield sse({"type": "error", "content": str(exc)})
    finally:
        close_session(session, task)


async def _run_pipeline(session: UISession, notes: str) -> None:
    """Invoke the workflow and translate its outputs into UI events on the session queue."""
    queue = session.sse_queue
    try:
        input_event = await publish_meeting_notes(notes, conversation_id=session.session_id)

        node_idx = 0
        async for result in workflow.invoke(input_event, is_sequential=False):
            messages = list(result.data)

            # Mark the corresponding node as running → done
            if node_idx < len(NODES):
                node_name = NODES[node_idx]
                await queue.put({"node": node_name, "status": "running"})
                for msg in messages:
                    summary = summarize_node_output(node_name, msg.content)
                    await queue.put({"type": "node_summary", "node": node_name, "summary": summary})
                await queue.put({"node": node_name, "status": "done"})
                node_idx += 1

            # Always forward the latest output: the UI keeps only the last one (the summary).
            for msg in messages:
                await queue.put({"type": "result", "content": msg.content})

    except Exception as exc:
        await queue.put({"type": "error", "content": str(exc)})
    finally:
        await queue.put({"type": "done"})
