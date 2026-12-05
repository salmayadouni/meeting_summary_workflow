"""
Execution records: what each tool call of a run did, kept on the Run.

The agent reports each step (started, preview shown, revised, approved or
cancelled, finished); the recorder maps tool results to one status and keeps
a *compact* copy of the result: raw service responses are not stored, so
records stay small and safe to put back into the LLM's context.
"""

from typing import Any, Callable

from src.conversation.models import ActionRecord, ActionStatus, Approval, Run, utc_now
from src.conversation.sanitize import sanitize

# Result fields worth keeping (everything else, e.g. raw API payloads, is dropped).
RESULT_FIELDS = (
    "status", "name", "to", "reason", "detail", "similarity", "calendar_invite_attached", "warning",
    "title", "date", "time", "location", "meet_link", "was_at", "errors",
    "email_kind", "resend", "previous", "hint",
    "candidates", "count", "contacts", "query", "email", "summary",
)
REJECTED = {"invalid_arguments", "unknown_tool", "not_allowed"}
EMAIL_STATUSES = {
    "sent":              ActionStatus.COMPLETED,
    "skipped":           ActionStatus.SKIPPED,
    "cancelled_by_user": ActionStatus.CANCELLED,
    "failed":            ActionStatus.FAILED,
    "unknown_outcome":   ActionStatus.UNKNOWN_OUTCOME,
}


def compact_result(result: Any) -> Any:
    if isinstance(result, list):
        return [compact_result(item) for item in result[:20]]
    if isinstance(result, dict):
        return sanitize({key: result[key] for key in RESULT_FIELDS if key in result})
    return sanitize(result)


def outcome(tool: str, result: Any) -> tuple[str, str | None]:
    """(status, reason) of a finished tool call, from its result."""
    if isinstance(result, dict) and result.get("status") in REJECTED:
        return ActionStatus.FAILED, "; ".join(result.get("errors") or []) or result.get("detail")

    if tool == "send_email_with_confirmation" and isinstance(result, dict):
        status = EMAIL_STATUSES.get(result.get("status"), ActionStatus.UNKNOWN_OUTCOME)
        if status == ActionStatus.CANCELLED:
            return status, "Cancelled by the user in the review dialog."
        if status == ActionStatus.SKIPPED:
            return status, f"{result.get('reason')}: {result.get('detail')}"
        if status in (ActionStatus.FAILED, ActionStatus.UNKNOWN_OUTCOME):
            return status, result.get("reason") or result.get("detail")
        return status, result.get("warning")

    if tool == "delete_calendar_event" and isinstance(result, list):
        if result and all(item.get("status") == "not_found" for item in result if isinstance(item, dict)):
            return ActionStatus.SKIPPED, "No calendar event with this title was found."
        return ActionStatus.COMPLETED, None

    return ActionStatus.COMPLETED, None


class RunRecorder:
    def __init__(self, run: Run, save: Callable[[], None] = lambda: None):
        self.run = run
        self._save = save

    def _touch(self, action: ActionRecord) -> None:
        action.updated_at = utc_now()
        self._save()

    def start(self, tool: str, args: dict) -> ActionRecord:
        action = ActionRecord(run_id=self.run.run_id, tool=tool, args=sanitize(args))
        if tool == "send_email_with_confirmation":
            action.approval = Approval()
        self.run.actions.append(action)
        self._save()
        return action

    def rejected(self, tool: str, args: Any, result: dict) -> ActionRecord:
        """A call refused before execution (invalid arguments, unknown tool, not allowed)."""
        action = ActionRecord(run_id=self.run.run_id, tool=tool, args=sanitize(args) if isinstance(args, dict) else {})
        action.status, action.reason = outcome(tool, result)
        action.result = compact_result(result)
        self.run.actions.append(action)
        self._save()
        return action

    def awaiting_approval(self, action: ActionRecord) -> None:
        action.status = ActionStatus.AWAITING_APPROVAL
        self._touch(action)

    def revised(self, action: ActionRecord, feedback: str) -> None:
        action.approval.revisions += 1
        action.approval.feedback.append(sanitize(feedback))
        self._touch(action)

    def decided(self, action: ActionRecord, decision: str) -> None:
        """approved → back to pending while sending; cancelled is final (set by finish)."""
        action.approval.decision = decision
        if decision == "approved":
            action.status = ActionStatus.PENDING
        self._touch(action)

    def finish(self, action: ActionRecord, result: Any) -> None:
        action.status, action.reason = outcome(action.tool, result)
        action.result = compact_result(result)
        self._touch(action)

    def fail(self, action: ActionRecord, reason: str) -> None:
        action.status, action.reason = ActionStatus.FAILED, sanitize(reason)
        self._touch(action)
