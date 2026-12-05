"""
What the LLM sees of a conversation on a follow-up (the context budget).

Kept:    the latest meeting's notes and summary, every action record (tool,
         validated arguments, status, reason, approval, compact result), the
         status of recent runs, and the last few chat messages.
Dropped: raw tool/service responses (records only keep a few fields), long
         email bodies (excerpt), old messages, and anything secret-looking
         (see sanitize). Every part has a size limit.
"""

import json

from src.conversation.models import ActionRecord, Conversation, Intent
from src.conversation.sanitize import sanitize, truncate

NOTES_LIMIT       = 6000
SUMMARY_LIMIT     = 3000
BODY_EXCERPT      = 400
MAX_ACTIONS       = 40
MAX_RUNS          = 10
HISTORY_MESSAGES  = 10
MESSAGE_LIMIT     = 1500


def _action(action: ActionRecord) -> dict:
    args = dict(action.args)
    if isinstance(args.get("body"), str):
        args["body"] = truncate(args["body"], BODY_EXCERPT)
    entry = {"run_id": action.run_id, "tool": action.tool, "status": action.status, "args": args,
             "at": action.updated_at}
    if action.reason:
        entry["reason"] = action.reason
    if action.approval:
        entry["approval"] = {"decision": action.approval.decision, "revisions": action.approval.revisions}
        if action.approval.resend:
            entry["approval"]["resend"] = True   # the user had to confirm sending again
    if action.result is not None:
        entry["result"] = action.result
    return entry


def conversation_state(conversation: Conversation) -> dict:
    meeting = None
    meeting_run = conversation.meeting_run()
    if meeting_run:
        messages = conversation.run_messages(meeting_run.run_id)
        notes = next((m.content for m in messages if m.role == "user"), "")
        summaries = [m.content for m in messages if m.kind == "summary"]
        meeting = {
            "run_id":    meeting_run.run_id,
            "status":    meeting_run.status,
            "notes":     truncate(notes, NOTES_LIMIT),
            "summary":   truncate(summaries[-1], SUMMARY_LIMIT) if summaries else None,
        }

    actions = [
        _action(action)
        for run in conversation.runs
        for action in run.actions
        if action.tool != "format_summary"       # its content is the summary above
    ][-MAX_ACTIONS:]
    runs = [
        {"run_id": r.run_id, "intent": r.intent, "status": r.status, "error": r.error}
        for r in conversation.runs[-MAX_RUNS:]
    ]
    return sanitize({"meeting": meeting, "actions": actions, "runs": runs}, max_string=max(NOTES_LIMIT, SUMMARY_LIMIT) + 100)


def state_json(conversation: Conversation) -> str:
    return json.dumps(conversation_state(conversation), ensure_ascii=False)


def history_messages(conversation: Conversation, current_run_id: str) -> list[dict]:
    """Previous chat turns as LLM messages (notes are referenced, not repeated)."""
    turns = []
    notes_runs = {r.run_id for r in conversation.runs if r.intent == Intent.NEW_MEETING}
    for message in conversation.messages:
        if message.run_id == current_run_id:
            continue
        if message.role == "user" and message.run_id in notes_runs:
            content = "[Meeting notes submitted: see meeting.notes in the conversation state]"
        else:
            content = truncate(message.content, MESSAGE_LIMIT)
        turns.append({"role": message.role, "content": sanitize(content)})
    return turns[-HISTORY_MESSAGES:]
