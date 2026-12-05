"""
Conversation state, separate from the transport (UISession) and from the LLM loop.

    Conversation  (stable conversation_id, one per chat)
      ├── messages: what the user and the assistant said, in order
      └── runs:     one per user message (run_id)
            └── actions: one record per tool call, with its validated
                arguments, status, approval history and compact result
"""

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex


class Intent:
    NEW_MEETING = "new_meeting"   # process meeting notes (all tools)
    QUESTION    = "question"      # answer from stored context (no tools at all)
    ACTION      = "action"        # explicit follow-up action (only the requested tools)
    UNCLEAR     = "unclear"       # ask a clarification question (no tools)


class RunStatus:
    RUNNING     = "running"
    COMPLETED   = "completed"
    FAILED      = "failed"        # error, or iteration budget exceeded
    INTERRUPTED = "interrupted"   # stream closed / timed out / server stopped mid-run


class ActionStatus:
    PENDING           = "pending"             # running, or approved and being sent
    AWAITING_APPROVAL = "awaiting_approval"   # email preview shown, no answer yet
    COMPLETED         = "completed"
    SKIPPED           = "skipped"             # e.g. duplicate email, event not found
    CANCELLED         = "cancelled"           # by the user, or run interrupted before approval
    FAILED            = "failed"              # invalid arguments, not allowed, service error
    UNKNOWN_OUTCOME   = "unknown_outcome"     # attempted, result unknown (see email_ledger)


@dataclass
class Approval:
    decision: str | None = None               # approved | cancelled | None (not decided)
    revisions: int = 0
    feedback: list[str] = field(default_factory=list)
    resend: bool = False                      # an explicit "send again" approval was required


@dataclass
class ActionRecord:
    run_id: str
    tool: str
    args: dict
    status: str = ActionStatus.PENDING
    result: Any = None
    reason: str | None = None
    approval: Approval | None = None
    action_id: str = field(default_factory=new_id)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)


@dataclass
class Run:
    conversation_id: str
    intent: str | None = None
    status: str = RunStatus.RUNNING
    error: str | None = None
    actions: list[ActionRecord] = field(default_factory=list)
    run_id: str = field(default_factory=new_id)
    started_at: str = field(default_factory=utc_now)
    finished_at: str | None = None


@dataclass
class ChatMessage:
    role: str                    # user | assistant
    content: str
    kind: str = "text"           # text | notes | summary | answer | clarification | error
    run_id: str | None = None
    created_at: str = field(default_factory=utc_now)


@dataclass
class Conversation:
    conversation_id: str = field(default_factory=new_id)
    title: str = "New chat"
    messages: list[ChatMessage] = field(default_factory=list)
    runs: list[Run] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Conversation":
        runs = []
        for run in data.get("runs", []):
            actions = []
            for action in run.get("actions", []):
                approval = action.get("approval")
                actions.append(ActionRecord(**{**action, "approval": Approval(**approval) if approval else None}))
            runs.append(Run(**{**run, "actions": actions}))
        return cls(
            conversation_id=data["conversation_id"],
            title=data.get("title", "New chat"),
            messages=[ChatMessage(**m) for m in data.get("messages", [])],
            runs=runs,
            created_at=data.get("created_at", utc_now()),
        )

    def meeting_run(self) -> Run | None:
        """The latest run that processed meeting notes (the meeting follow-ups refer to)."""
        return next((r for r in reversed(self.runs) if r.intent == Intent.NEW_MEETING), None)

    def run_messages(self, run_id: str) -> list[ChatMessage]:
        return [m for m in self.messages if m.run_id == run_id]
