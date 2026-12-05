"""
Pieces shared by the two web servers (agent: app.py, fixed workflow: workflow_app.py):
request models, the /health and /confirm routes, and SSE formatting.
"""

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.session import sessions


class RunRequest(BaseModel):
    meeting_notes: str


class ConfirmRequest(BaseModel):
    answer:   str  # "Y" send, "N" revise, "C" cancel
    feedback: str = ""


router = APIRouter()


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.post("/confirm/{session_id}")
async def confirm(session_id: str, body: ConfirmRequest):
    """Deliver the user's answer to the email the backend is waiting on."""
    session = sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    future = session.confirm_future
    if future is None or future.done():
        raise HTTPException(status_code=409, detail="No pending confirmation.")
    future.set_result({"answer": body.answer.upper(), "feedback": body.feedback})
    return {"status": "ok"}


def sse(event: dict) -> str:
    """Format one Server-Sent Event."""
    return f"data: {json.dumps(event)}\n\n"
