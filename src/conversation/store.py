"""
Conversation storage: in memory while the server runs, one JSON file per
conversation on disk (`conversations/<conversation_id>.json`), so history and
execution records outlive the SSE stream and a server restart.

Also enforces one run at a time per conversation (overlapping executions in
the same chat are refused), while different conversations run independently.
"""

import json
import os
import re

from src import config
from src.conversation.models import (
    ActionStatus,
    ChatMessage,
    Conversation,
    Run,
    RunStatus,
    utc_now,
)
from src.services.jsonfile import write_json_atomic

_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")

# Tools whose pending call may already have changed something outside the app.
EXTERNAL_TOOLS = {"send_email_with_confirmation", "create_calendar_event", "delete_calendar_event"}


class ConversationNotFound(LookupError):
    pass


class ConversationBusy(RuntimeError):
    """A run is already in progress in this conversation."""


def interrupt_actions(run: Run, reason: str) -> None:
    """Close the actions an interrupted run left open, without guessing their outcome."""
    for action in run.actions:
        if action.status == ActionStatus.AWAITING_APPROVAL:
            action.status = ActionStatus.CANCELLED
            action.reason = f"Run interrupted before the user answered ({reason})."
        elif action.status == ActionStatus.PENDING:
            if action.tool in EXTERNAL_TOOLS:
                action.status = ActionStatus.UNKNOWN_OUTCOME
                action.reason = f"Run interrupted while the action was in progress ({reason}); it may or may not have happened."
            else:
                action.status = ActionStatus.CANCELLED
                action.reason = f"Run interrupted ({reason})."
        else:
            continue
        action.updated_at = utc_now()


class ConversationStore:
    def __init__(self) -> None:
        self._cache: dict[str, Conversation] = {}   # by file path (the directory is configurable)
        self._active: dict[str, str] = {}           # conversation_id -> run_id in progress

    # ── persistence ──────────────────────────────────────────────

    @staticmethod
    def _path(conversation_id: str) -> str:
        if not _ID_PATTERN.match(conversation_id or ""):
            raise ConversationNotFound(conversation_id)   # also prevents path traversal
        return os.path.join(config.CONVERSATIONS_DIR, f"{conversation_id}.json")

    def save(self, conversation: Conversation) -> None:
        os.makedirs(config.CONVERSATIONS_DIR, exist_ok=True)
        write_json_atomic(self._path(conversation.conversation_id), conversation.to_dict())

    def create(self) -> Conversation:
        conversation = Conversation()
        self._cache[self._path(conversation.conversation_id)] = conversation
        self.save(conversation)
        return conversation

    def get(self, conversation_id: str) -> Conversation:
        path = self._path(conversation_id)
        if path in self._cache:
            return self._cache[path]
        if not os.path.exists(path):
            raise ConversationNotFound(conversation_id)
        with open(path, encoding="utf-8") as file:
            conversation = Conversation.from_dict(json.load(file))

        # A run still marked "running" on disk was cut short by a server stop.
        for run in conversation.runs:
            if run.status == RunStatus.RUNNING and self._active.get(conversation_id) != run.run_id:
                run.status, run.finished_at = RunStatus.INTERRUPTED, utc_now()
                run.error = run.error or "The server stopped before the run finished."
                interrupt_actions(run, "server stopped")
        self._cache[path] = conversation
        self.save(conversation)
        return conversation

    # ── runs ─────────────────────────────────────────────────────

    def is_busy(self, conversation_id: str) -> bool:
        return conversation_id in self._active

    def begin_run(self, conversation: Conversation, user_text: str) -> Run:
        """Record the user's message and open a run; refused if one is in progress."""
        if self.is_busy(conversation.conversation_id):
            raise ConversationBusy(conversation.conversation_id)
        run = Run(conversation_id=conversation.conversation_id)
        self._active[conversation.conversation_id] = run.run_id
        conversation.runs.append(run)
        conversation.messages.append(ChatMessage(role="user", content=user_text, run_id=run.run_id))
        if len(conversation.messages) == 1:
            first_line = next((line for line in user_text.splitlines() if line.strip()), user_text)
            conversation.title = first_line.strip()[:60] or "New chat"
        self.save(conversation)
        return run

    def end_run(self, conversation: Conversation, run: Run, status: str, error: str | None = None) -> None:
        if run.status == RunStatus.RUNNING:
            run.status, run.finished_at = status, utc_now()
            run.error = error
            if status == RunStatus.INTERRUPTED:
                interrupt_actions(run, error or "interrupted")
        if self._active.get(conversation.conversation_id) == run.run_id:
            del self._active[conversation.conversation_id]
        self.save(conversation)

    def add_message(self, conversation: Conversation, message: ChatMessage) -> None:
        conversation.messages.append(message)
        self.save(conversation)


store = ConversationStore()
