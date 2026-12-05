"""
The "what was actually done" section of a meeting summary, generated from the run's
execution records, never from the model's prose.

The model writes the meeting content (decisions, tasks, the next meeting *as mentioned in
the notes*). Whether an email went out or a calendar event exists is only known from the
tool results, so that part is appended here, deterministically:

    mentioned in the notes      → only in the model's summary ("Next meeting: ...")
    proposed / attempted         → an action record exists
    actually done                → the record's status is "completed"
    failed / cancelled / skipped → said so, with the recorded reason
"""

from src.conversation.models import ActionRecord, ActionStatus

HEADING = "**Actions taken by the assistant**"
EMAIL, CREATE, DELETE = "send_email_with_confirmation", "create_calendar_event", "delete_calendar_event"


def _reason(action: ActionRecord, limit: int = 140) -> str:
    result = action.result if isinstance(action.result, dict) else {}
    if action.status == ActionStatus.SKIPPED and result.get("reason") == "already_sent":
        when = (result.get("previous") or {}).get("sent_at", "")[:10]
        return "already emailed about this meeting" + (f" on {when}" if when else "")
    if action.status == ActionStatus.SKIPPED and result.get("reason") == "in_progress":
        return "an email to this person is already being reviewed or sent elsewhere"
    if action.status == ActionStatus.SKIPPED and result.get("reason") == "outcome_unknown":
        return "a previous attempt may or may not have been delivered"
    if action.status == ActionStatus.CANCELLED:
        return "cancelled in the review" if (action.approval and action.approval.decision) else "the run was interrupted"
    text = (action.reason or "no reason recorded").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _email_line(action: ActionRecord) -> str:
    who = action.args.get("recipient_name") or "unknown recipient"
    kind = action.args.get("email_kind") or "initial"
    label = "Email" if kind == "initial" else kind.replace("_", "-").capitalize()
    if action.status == ActionStatus.COMPLETED:
        return f"- {label} to {who}: **sent**"
    if action.status == ActionStatus.UNKNOWN_OUTCOME:
        return f"- {label} to {who}: **outcome unknown** (check the Gmail Sent folder)"
    if action.status in (ActionStatus.PENDING, ActionStatus.AWAITING_APPROVAL):
        return f"- {label} to {who}: **not sent** (no decision was made)"
    return f"- {label} to {who}: **not sent** ({_reason(action)})"


def _event_line(action: ActionRecord) -> str:
    title = action.args.get("title") or "untitled"
    if action.tool == CREATE:
        when = " ".join(filter(None, [action.args.get("date"), action.args.get("time")]))
        what = f'Calendar event "{title}"' + (f" on {when}" if when else "")
        if action.status == ActionStatus.COMPLETED:
            return f"- {what}: **created**"
        return f"- {what}: **not created** ({_reason(action)})"
    if action.status == ActionStatus.COMPLETED:
        return f'- Calendar event "{title}": **deleted**'
    return f'- Calendar event "{title}": **not deleted** ({_reason(action)})'


def action_outcomes(actions: list[ActionRecord]) -> str:
    """Markdown list of every email and calendar action of the run, with its real outcome."""
    lines = []
    emails = [a for a in actions if a.tool == EMAIL]
    events = [a for a in actions if a.tool in (CREATE, DELETE)]
    lines += [_email_line(a) for a in emails] or ["- No email was sent."]
    lines += [_event_line(a) for a in events]
    if not any(a.tool == CREATE and a.status == ActionStatus.COMPLETED for a in events):
        lines.append("- No calendar event was created: a meeting mentioned in the notes is not in your calendar.")
    return "\n".join([HEADING, *lines])


def with_action_outcomes(summary: str, actions: list[ActionRecord]) -> str:
    return f"{summary.rstrip()}\n\n{action_outcomes(actions)}"
