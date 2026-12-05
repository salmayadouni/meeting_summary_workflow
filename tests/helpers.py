"""
Shared test utilities.

Every test that touches the filesystem, MCP servers or OpenAI goes through
`OfflineTestCase`, which:
  - redirects the memory and contacts files and the conversations directory
    to a throw-away directory (and resets the in-process conversation store),
  - replaces the MCP client with an AsyncMock (no real email or calendar call),
so the suite can never modify personal data or contact Google services.
"""

import asyncio
import json
import logging
import time
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

logging.disable(logging.CRITICAL)  # expected-error tests would otherwise print tracebacks

# Every module reads data-file paths from src.config at call time and reaches
# MCP servers through src.integrations.mcp_client, so one patch each is enough.
PATH_TARGETS = {
    "memory":   "src.config.MEMORY_FILE",
    "contacts": "src.config.CONTACTS_FILE",
    "conversations": "src.config.CONVERSATIONS_DIR",
}
MCP_TARGET = "src.integrations.mcp_client.call_mcp"


def reset_conversation_store() -> None:
    """Forget cached conversations and in-progress runs (each test starts clean)."""
    from src.conversation.store import store
    store._cache.clear()
    store._active.clear()


class OfflineTestCase(unittest.IsolatedAsyncioTestCase):
    """Base class: isolated data files + mocked MCP client."""

    contacts: dict = {"Alice": "alice@example.com", "Bob": "bob@example.com"}
    mock_mcp: bool = True  # False only for tests that talk to a local MCP server

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)

        self.memory_path   = self.tmp_dir / "company_memory.json"
        self.contacts_path = self.tmp_dir / "contacts.json"
        self.contacts_path.write_text(json.dumps(self.contacts), encoding="utf-8")

        self.conversations_dir = self.tmp_dir / "conversations"
        paths = {"memory": self.memory_path, "contacts": self.contacts_path,
                 "conversations": self.conversations_dir}
        for key, target in PATH_TARGETS.items():
            self._start(patch(target, str(paths[key])))

        reset_conversation_store()
        self.addCleanup(reset_conversation_store)

        self.mcp = AsyncMock(return_value={})
        if self.mock_mcp:
            self._start(patch(MCP_TARGET, self.mcp))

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


def endless_tool_calls_client(tool_name: str = "format_summary", args: dict | None = None) -> SimpleNamespace:
    """An LLM that never finishes: every response requests another tool call."""
    counter = iter(range(10**9))

    async def create(**_):
        return fake_completion(None, [fake_tool_call(f"call_{next(counter)}", tool_name, args or {"summary": "…"})],
                               finish_reason="tool_calls")

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=create))))


async def max_loop_stall(coro) -> tuple[object, float]:
    """Run `coro` next to a 10 ms heartbeat; return its result and the longest time without a beat."""
    gaps: list[float] = []
    last_beat = time.perf_counter()

    async def heartbeat():
        nonlocal last_beat
        while True:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last_beat)
            last_beat = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    try:
        result = await coro
    finally:
        gaps.append(time.perf_counter() - last_beat)  # a fully blocking call never lets a beat run
        beat.cancel()
    return result, max(gaps)
