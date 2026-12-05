"""FastAPI layer: input validation, confirmation endpoint, SSE streaming, frontend serving."""

import asyncio
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api import app as app_module
from src.api.app import app
from src.conversation.models import Intent
from src.conversation.store import store
from src.session import UISession, ask_email_confirmation, sessions

from tests.helpers import reset_conversation_store

AGENT_CLASS_TARGET = "src.conversation.service.MeetingAgent"


def legacy_stream(session: UISession, notes: str):
    """The stream POST /run produces: a new conversation, the notes processed as a meeting."""
    conversation = store.create()
    run = store.begin_run(conversation, notes)
    return app_module._event_stream(session, conversation, run, notes, force_intent=Intent.NEW_MEETING)


def parse_sse(body: str) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in body.splitlines() if line.startswith("data: ")]


class FakeAgent:
    """Stands in for MeetingAgent: emits a fixed sequence of events (the runner adds "done")."""

    received_notes: list[str] = []

    def __init__(self, session_id: str | None = None, **_):
        self.session_id = session_id
        self.results: list[str] = []

    async def process_meeting(self, meeting_notes: str) -> None:
        FakeAgent.received_notes.append(meeting_notes)
        queue = sessions[self.session_id].sse_queue
        await queue.put({"type": "tool_call", "tool": "format_summary", "args": {"summary": "ok"}})
        await queue.put({"type": "result", "content": "ok"})
        self.results.append("ok")


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        reset_conversation_store()
        self.addCleanup(reset_conversation_store)

    def test_frontend_is_served(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("fetch(`/conversations/${currentConversationId}/messages`", response.text)

    def test_health(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})

    def test_run_rejects_blank_notes(self):
        response = self.client.post("/run", json={"meeting_notes": "   \n "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "meeting_notes is empty.")

    def test_run_rejects_missing_field(self):
        self.assertEqual(self.client.post("/run", json={}).status_code, 422)

    def test_confirm_unknown_session(self):
        response = self.client.post("/confirm/does-not-exist", json={"answer": "Y"})
        self.assertEqual(response.status_code, 404)

    def test_confirm_without_pending_question(self):
        sessions["idle"] = UISession(session_id="idle")
        self.addCleanup(sessions.pop, "idle", None)
        self.assertEqual(self.client.post("/confirm/idle", json={"answer": "Y"}).status_code, 409)

    def test_confirm_resolves_pending_future_with_uppercased_answer(self):
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        session = UISession(session_id="waiting", confirm_future=loop.create_future())
        sessions["waiting"] = session
        self.addCleanup(sessions.pop, "waiting", None)

        response = self.client.post("/confirm/waiting", json={"answer": "n", "feedback": "shorter"})

        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(session.confirm_future.result(), {"answer": "N", "feedback": "shorter"})

    def test_run_streams_agent_events_and_cleans_up_session(self):
        FakeAgent.received_notes = []
        with patch(AGENT_CLASS_TARGET, FakeAgent):
            response = self.client.post("/run", json={"meeting_notes": "  Notes here  "})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = parse_sse(response.text)
        self.assertEqual([e["type"] for e in events], ["session", "tool_call", "result", "done"])
        self.assertEqual(FakeAgent.received_notes, ["Notes here"])
        self.assertNotIn(events[0]["session_id"], sessions)



class WaitingAgent:
    """An agent that asks for an email confirmation and waits for the answer (as the real one does)."""

    task: asyncio.Task | None = None

    def __init__(self, session_id: str | None = None, **_):
        self.session_id = session_id
        self.results: list[str] = []

    async def process_meeting(self, meeting_notes: str) -> None:
        WaitingAgent.task = asyncio.current_task()
        await ask_email_confirmation(self.session_id, "Alice", "attendee", "Subject", "Body")


class StreamCleanupTests(unittest.IsolatedAsyncioTestCase):
    """What happens to the agent when the SSE stream stops before the agent is done."""

    def setUp(self) -> None:
        WaitingAgent.task = None
        self.session = UISession(session_id="slow-user")
        sessions[self.session.session_id] = self.session
        self.addCleanup(sessions.pop, self.session.session_id, None)
        reset_conversation_store()
        self.addCleanup(reset_conversation_store)
        for patcher in [patch(AGENT_CLASS_TARGET, WaitingAgent),
                        patch.object(app_module, "EVENT_TIMEOUT_SECONDS", 0.05)]:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def assert_agent_stopped_and_session_closed(self) -> None:
        done, _ = await asyncio.wait({WaitingAgent.task}, timeout=1)
        self.assertTrue(done, "agent task is still waiting for a confirmation that can never arrive")
        self.assertTrue(WaitingAgent.task.cancelled())
        self.assertTrue(self.session.confirm_future.cancelled())
        self.assertNotIn(self.session.session_id, sessions)

    async def test_regression_timeout_cancels_agent_and_pending_confirmation(self):
        events = [json.loads(chunk[len("data: "):]) async for chunk in legacy_stream(self.session, "notes")]

        self.assertEqual([e["type"] for e in events], ["session", "confirm_email", "error", "done"])
        self.assertEqual(events[-2]["content"], "Agent timed out.")
        await self.assert_agent_stopped_and_session_closed()

    async def test_regression_client_disconnect_cancels_agent(self):
        stream = legacy_stream(self.session, "notes")
        await anext(stream)  # session
        await anext(stream)  # confirm_email: the user closes the tab instead of answering

        await stream.aclose()

        await self.assert_agent_stopped_and_session_closed()


class AgentBudgetStreamTests(unittest.IsolatedAsyncioTestCase):
    """End to end through the SSE stream, with the real MeetingAgent and an LLM that never stops."""

    async def test_budget_exceeded_reaches_the_browser_as_error_then_done(self):
        from src.agent import meeting_agent
        from tests.helpers import endless_tool_calls_client

        session = UISession(session_id="looping")
        sessions[session.session_id] = session
        self.addCleanup(sessions.pop, session.session_id, None)
        client = endless_tool_calls_client()

        with patch.object(meeting_agent.openai, "AsyncOpenAI", return_value=client), \
             patch("src.config.AGENT_MAX_ITERATIONS", 4):
            events = [json.loads(chunk[len("data: "):])
                      async for chunk in legacy_stream(session, "notes")]

        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        self.assertEqual(events[-2]["code"], "max_iterations")
        self.assertEqual(client.chat.completions.create.await_count, 4)
        self.assertNotIn(session.session_id, sessions)   # session cleaned up
        self.assertEqual([t for t in asyncio.all_tasks() if "MeetingAgent.run" in repr(t)], [])


if __name__ == "__main__":
    unittest.main()
