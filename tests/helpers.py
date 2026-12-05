"""
Shared test utilities.

Every test that touches the filesystem, MCP servers or OpenAI goes through
`OfflineTestCase`, which:
  - redirects memory / contacts / temp files to a throw-away directory,
  - replaces the MCP client with an AsyncMock (no real email or calendar call),
so the suite can never modify personal data or contact Google services.
"""

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

logging.disable(logging.CRITICAL)  # expected-error tests would otherwise print tracebacks

# Module attributes holding data-file paths, and the MCP entry points to stub.
PATH_TARGETS = {
    "memory":   ["src.agent.meeting_agent.MEMORY_FILE", "src.workflow.tools.memory_tool.MEMORY_FILE"],
    "contacts": ["src.agent.meeting_agent.CONTACTS_FILE", "src.workflow.tools.email_sender_tool.CONTACTS_FILE"],
    "temp":     ["src.workflow.tools.calendar_tool.TEMP_FILE", "src.workflow.tools.email_sender_tool.TEMP_FILE"],
}
MCP_TARGETS = [
    "src.agent.meeting_agent.call_mcp",
    "src.workflow.tools.calendar_tool.call_mcp",
    "src.workflow.tools.email_sender_tool.call_mcp",
]


class OfflineTestCase(unittest.IsolatedAsyncioTestCase):
    """Base class: isolated data files + mocked MCP client."""

    contacts: dict = {"Alice": "alice@example.com", "Bob": "bob@example.com"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)

        self.memory_path   = self.tmp_dir / "company_memory.json"
        self.contacts_path = self.tmp_dir / "contacts.json"
        self.temp_path     = self.tmp_dir / "temp_pipeline_data.json"
        self.contacts_path.write_text(json.dumps(self.contacts), encoding="utf-8")

        paths = {"memory": self.memory_path, "contacts": self.contacts_path, "temp": self.temp_path}
        for key, targets in PATH_TARGETS.items():
            for target in targets:
                self._start(patch(target, str(paths[key])))

        self.mcp = AsyncMock(return_value={})
        for target in MCP_TARGETS:
            self._start(patch(target, self.mcp))

    def _start(self, patcher) -> None:
        patcher.start()
        self.addCleanup(patcher.stop)

    def read_memory(self) -> dict:
        return json.loads(self.memory_path.read_text(encoding="utf-8"))

    def write_memory(self, memory: dict) -> None:
        self.memory_path.write_text(json.dumps(memory), encoding="utf-8")


def fake_completion(content: str | None = None, tool_calls=None, finish_reason: str = "stop"):
    """Build an object shaped like an OpenAI ChatCompletion response."""
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


def fake_tool_call(call_id: str, name: str, args: dict):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def fake_openai_client(*responses) -> SimpleNamespace:
    """An AsyncOpenAI stand-in whose chat.completions.create returns `responses` in order."""
    create = AsyncMock(side_effect=list(responses))
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
