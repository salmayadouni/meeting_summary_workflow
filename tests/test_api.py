"""FastAPI layer: input validation, confirmation endpoint, SSE streaming, frontend serving."""

import asyncio
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import tests.helpers  # noqa: F401  (sets a dummy OPENAI_API_KEY)
from app import app
from ui_context import UISession, sessions

AGENT_CLASS_TARGET = "agent.MeetingAgent"


def parse_sse(body: str) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in body.splitlines() if line.startswith("data: ")]


class FakeAgent:
    """Stands in for MeetingAgent: emits a fixed sequence of events."""

    received_notes: list[str] = []

    def __init__(self, session_id: str | None = None):
        self.session_id = session_id

    async def run(self, meeting_notes: str) -> None:
        FakeAgent.received_notes.append(meeting_notes)
        queue = sessions[self.session_id].sse_queue
        await queue.put({"type": "tool_call", "tool": "format_summary", "args": {"summary": "ok"}})
        await queue.put({"type": "result", "content": "ok"})
        await queue.put({"type": "done"})


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_frontend_is_served(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("fetch('/run'", response.text)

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


if __name__ == "__main__":
    unittest.main()
