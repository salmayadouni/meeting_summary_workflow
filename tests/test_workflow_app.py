"""
Web server of the fixed workflow (src/api/workflow_app.py) and the two web UIs.

The real Graphite pipeline runs with OpenAI and MCP faked. The pipeline's
module-level objects can only be used from one asyncio event loop per process,
so every scenario that invokes the workflow runs inside a single test method.
"""

import asyncio
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import patch

from fastapi.testclient import TestClient
from openai.types.chat import ChatCompletion

from src.api import app as agent_app_module
from src.api import workflow_app as workflow_app_module
from src.api.common import ConfirmRequest, confirm
from src.config import AGENT_UI_DIR, WORKFLOW_UI_DIR
from src.session import sessions

from tests.helpers import OfflineTestCase

NOTES = "Sprint Review — May 4, 2026. Alice attended."
EXTRACTED = {
    "meeting_date": "2026-05-04", "meeting_title": "Sprint Review", "attendees": ["Alice"],
    "absent_people": [], "decisions": [], "action_items": [], "calendar_events": [],
    "cancelled_events": [], "next_meeting": None,
}


def chat_completion(text: str) -> ChatCompletion:
    return ChatCompletion.model_validate({
        "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-4o",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
    })


class FakeGraphiOpenAI:
    """Replaces the AsyncClient used by Graphite's OpenAITool (extractor and formatter nodes)."""

    extractor_inputs: list[str] = []

    def __init__(self, **_):
        self.chat = self.completions = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def create(self, messages, **_):
        is_extractor = "meeting analyst" in messages[0]["content"]
        if is_extractor:
            FakeGraphiOpenAI.extractor_inputs.append(messages[-1]["content"])
        return chat_completion(json.dumps(EXTRACTED) if is_extractor else "FINAL SUMMARY")


class FakeComposerOpenAI:
    """Replaces the synchronous OpenAI client used by EmailComposerTool."""

    def __init__(self, **_):
        self.chat = self.completions = self

    def create(self, **_):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hi Alice, summary."))])


class InterfaceTests(unittest.TestCase):
    """Each server serves its own, unmodified interface."""

    def test_agent_server_serves_agent_ui(self):
        client = TestClient(agent_app_module.app)
        expected = (AGENT_UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertEqual(client.get("/").text, expected)
        self.assertEqual(client.get("/static/index.html").text, expected)
        self.assertIn("<title>Meeting Workflow</title>", expected)

    def test_workflow_server_serves_workflow_ui(self):
        client = TestClient(workflow_app_module.app)
        expected = (WORKFLOW_UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertEqual(client.get("/").text, expected)
        self.assertEqual(client.get("/static/index.html").text, expected)
        self.assertIn("<title>Meeting Summary Workflow</title>", expected)

    def test_workflow_server_validation_and_shared_routes(self):
        client = TestClient(workflow_app_module.app)
        self.assertEqual(client.post("/run", json={"meeting_notes": "  "}).status_code, 400)
        self.assertEqual(client.post("/run", json={}).status_code, 422)
        self.assertEqual(client.get("/health").json(), {"status": "ok"})
        self.assertEqual(client.post("/confirm/unknown", json={"answer": "Y"}).status_code, 404)


class WorkflowServerRunTests(OfflineTestCase):
    contacts = {"Alice": "alice@example.com"}

    def setUp(self) -> None:
        super().setUp()
        self._start(patch("grafi.tools.llms.impl.openai_tool.AsyncClient", FakeGraphiOpenAI))
        self._start(patch("openai.OpenAI", FakeComposerOpenAI))
        self.mcp.return_value = {"status": "sent"}
        self._start(patch("src.clock.now", return_value=datetime(2026, 12, 5, 9, 0, tzinfo=ZoneInfo("Europe/Zurich"))))
        FakeGraphiOpenAI.extractor_inputs = []

    def new_session(self):
        session = workflow_app_module.UISession(session_id=f"run-{len(sessions)}-{id(self)}")
        sessions[session.session_id] = session
        self.addCleanup(sessions.pop, session.session_id, None)
        return session

    async def run_stream(self, answer: str | None = None) -> list[dict]:
        """Consume one /run stream, answering the email preview through the /confirm handler."""
        session = self.new_session()
        events = []
        async for chunk in workflow_app_module._event_stream(session, NOTES):
            event = json.loads(chunk[len("data: "):])
            events.append(event)
            if event.get("type") == "confirm_email":
                await asyncio.sleep(0)
                await confirm(session.session_id, ConfirmRequest(answer=answer))
        self.assertNotIn(session.session_id, sessions)
        return events

    def emails_sent(self) -> int:
        return sum(call.args[1] == "send_email" for call in self.mcp.await_args_list)

    async def test_pipeline_runs_repeatedly_on_one_server(self):
        with self.subTest("first run: preview, confirmation, email sent, summary"):
            events = await self.run_stream(answer="y")

            self.assertEqual(events[0]["type"], "session")
            self.assertEqual([e["status"] for e in events[1:7]], ["pending"] * 6)
            self.assertIn({"type": "confirm_email", "name": "Alice", "recipient_type": "attendee",
                           "subject": "Meeting Summary — Sprint Review — 2026-05-04",
                           "body": "Hi Alice, summary."}, events)
            self.assertEqual(events[-1], {"type": "result", "content": "FINAL SUMMARY"})
            self.assertEqual(self.emails_sent(), 1)
            self.assertEqual(self.read_memory()["sent_emails"][0]["name"], "Alice")

            # The extractor received today's reference date, computed for this run, before the notes.
            extractor_input = FakeGraphiOpenAI.extractor_inputs[0]
            self.assertTrue(extractor_input.startswith("Reference date: today is Saturday 2026-12-05"))
            self.assertTrue(extractor_input.endswith("Meeting notes:\n" + NOTES))

        with self.subTest("second run on the same event loop: already emailed, skipped"):
            events = await self.run_stream()

            self.assertNotIn("confirm_email", [e.get("type") for e in events])
            self.assertEqual(events[-1]["type"], "result")
            self.assertEqual(self.emails_sent(), 1)

        with self.subTest("closing the tab during review cancels the run"):
            self.write_memory({})  # Alice not emailed yet, so a preview is shown
            session = self.new_session()
            stream = workflow_app_module._event_stream(session, NOTES)
            async for chunk in stream:
                if '"confirm_email"' in chunk:
                    break
            future = session.confirm_future

            await stream.aclose()
            await asyncio.sleep(0.05)

            self.assertTrue(future.cancelled())
            self.assertNotIn(session.session_id, sessions)
            self.assertEqual(self.emails_sent(), 1)


if __name__ == "__main__":
    unittest.main()
