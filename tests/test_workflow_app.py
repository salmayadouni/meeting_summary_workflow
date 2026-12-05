"""
Web server of the fixed workflow (src/api/workflow_app.py) and the two web UIs.

The real Graphite pipeline runs with OpenAI and MCP faked. A new workflow is
built for every run, so runs may use different event loops (each test method
has its own) and may overlap.
"""

import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, patch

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
            [preview] = [e for e in events if e.get("type") == "confirm_email"]
            self.assertTrue(preview.pop("approval_id"))   # each preview is identified (see src.session)
            self.assertEqual(preview, {"type": "confirm_email", "name": "Alice", "recipient_type": "attendee",
                                       "subject": "Meeting Summary — Sprint Review — 2026-05-04",
                                       "body": "Hi Alice, summary."})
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

    async def test_regression_concurrent_runs_do_not_reset_each_other(self):
        """Regression: both runs shared the module-level topics and tracker, and each invoke()
        reset all topics, wiping the other run's in-flight events."""
        self.write_memory({})
        first, second = self.new_session(), self.new_session()

        async def consume(session, answer_after: asyncio.Event | None = None):
            events = []
            async for chunk in workflow_app_module._event_stream(session, NOTES):
                event = json.loads(chunk[len("data: "):])
                events.append(event)
                if event.get("type") == "confirm_email":
                    if answer_after:
                        await answer_after.wait()
                    await asyncio.sleep(0)
                    await confirm(session.session_id, ConfirmRequest(answer="C"))
            return events

        second_started = asyncio.Event()

        async def start_second():
            async for chunk in workflow_app_module._event_stream(second, NOTES):
                second_started.set()
                event = json.loads(chunk[len("data: "):])
                if event.get("type") == "confirm_email":
                    await asyncio.sleep(0)
                    await confirm(second.session_id, ConfirmRequest(answer="C"))
                if event.get("type") == "result" and event["content"] == "FINAL SUMMARY":
                    return event

        # The first run waits for its email review while the second one starts and finishes.
        first_events, second_result = await asyncio.wait_for(
            asyncio.gather(consume(first, answer_after=second_started), start_second()), timeout=10)

        self.assertEqual(first_events[-1], {"type": "result", "content": "FINAL SUMMARY"})
        self.assertEqual(second_result["content"], "FINAL SUMMARY")
        self.assertEqual(self.emails_sent(), 0)


class WorkflowLifecycleTests(unittest.TestCase):
    """Runs in separate event loops of one process (e.g. the CLI called twice from a script)."""

    def test_regression_workflow_runs_in_two_event_loops_of_one_process(self):
        """Regression: the module-level workflow hung forever when invoked from a second
        event loop (its topics' asyncio.Condition was bound to the first loop)."""
        from src.workflow.pipeline import build_workflow, invoke_pipeline

        async def one_run() -> list[str]:
            return [m.content async for result in invoke_pipeline(NOTES) for m in result.data]

        with tempfile.TemporaryDirectory() as tmp, \
                patch("grafi.tools.llms.impl.openai_tool.AsyncClient", FakeGraphiOpenAI), \
                patch("src.integrations.mcp_client.call_mcp", AsyncMock(return_value={})), \
                patch("src.config.MEMORY_FILE", f"{tmp}/memory.json"), \
                patch("src.config.CONTACTS_FILE", f"{tmp}/contacts.json"):
            for loop_number in (1, 2):
                with self.subTest(event_loop=loop_number):
                    outputs = asyncio.run(asyncio.wait_for(one_run(), timeout=10))
                    self.assertEqual(outputs, ["FINAL SUMMARY"])

        self.assertIsNot(build_workflow(), build_workflow())


if __name__ == "__main__":
    unittest.main()
