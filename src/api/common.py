"""
Pieces shared by the two web servers (agent: app.py, fixed workflow: workflow_app.py):
request models, the /health and /confirm routes, and SSE formatting.
"""

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.session import ApprovalRejected, check_answer, sessions


class RunRequest(BaseModel):
    meeting_notes: str


class ConfirmRequest(BaseModel):
    answer:   str  # "Y" send, "N" revise, "C" cancel
    feedback: str = ""
    approval_id: str | None = None   # the preview this answer is for (from the confirm_email event)
    resend_confirmed: bool = False   # explicit "send again" (required to approve a resend)


router = APIRouter()


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.post("/confirm/{session_id}")
async def confirm(session_id: str, body: ConfirmRequest):
    """
    Deliver the user's answer to the email the backend is waiting on.
    409 if nothing is pending, or if the answer is not valid for the preview shown
    (another preview's approval_id, or a resend approved without explicit confirmation).
    """
    session = sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    future = session.confirm_future
    if future is None or future.done():
        raise HTTPException(status_code=409, detail="No pending confirmation.")
    answer = body.answer.strip().upper()
    try:
        check_answer(session.pending_approval, answer, body.approval_id, body.resend_confirmed)
    except ApprovalRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    result = {"answer": answer, "feedback": body.feedback}
    if body.approval_id is not None:
        result["approval_id"] = body.approval_id
    if body.resend_confirmed:
        result["resend_confirmed"] = True
    future.set_result(result)
    return {"status": "ok"}


def sse(event: dict) -> str:
    """Format one Server-Sent Event."""
    return f"data: {json.dumps(event)}\n\n"
