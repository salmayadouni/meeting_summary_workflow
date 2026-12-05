"""
Fixed workflow: the Graphite tools that make up the pipeline nodes.

LLM nodes (extractor / formatter / composer) are not exercised: they would
need a real OpenAI call. MCP calls are mocked.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from grafi.common.models.invoke_context import InvokeContext
from grafi.common.models.message import Message

from src.workflow.tools.calendar_tool import GoogleCalendarTool
from src.workflow.tools.email_composer_tool import EmailComposerTool
from src.workflow.tools.email_sender_tool import EmailSenderTool
from src.workflow.tools.memory_tool import MemoryTool
from src.services.memory import empty_memory
from src.session import UISession, sessions

from tests.helpers import OfflineTestCase

class FakeComposerOpenAI:
    """Synchronous OpenAI client stand-in for EmailComposerTool."""

    def __init__(self, **_):
        self.chat = self.completions = self

    def create(self, **_):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hi, summary."))])


CALENDAR_URL = "http://127.0.0.1:8082/mcp"
GMAIL_URL    = "http://127.0.0.1:8083/mcp"


def invoke_context(conversation_id: str = "conv") -> InvokeContext:
    return InvokeContext(conversation_id=conversation_id, invoke_id="i", assistant_request_id="a", user_id="u")


async def invoke_tool(tool, payload, conversation_id: str = "conv") -> dict:
    content = payload if isinstance(payload, str) else json.dumps(payload)
    outputs = [m async for m in tool.invoke(invoke_context(conversation_id), [Message(role="user", content=content)])]
    return json.loads(outputs[-1][0].content)


EXTRACTED = {
    "meeting_date": "2026-05-04",
    "meeting_title": "Sprint Review",
    "attendees": ["Alice"],
    "absent_people": ["Bob"],
    "decisions": [{"what": "Ship v2", "why": "Customers asked"}],
    "action_items": [{"owner": "Alice", "task": "Write docs", "deadline": "2026-05-06"}],
    "calendar_events": [{"title": "Demo", "date": "2026-05-08", "time": "TBD", "location": "Room A", "attendees": []}],
    "cancelled_events": [{"title": "Weekly Check-in"}],
    "next_meeting": {"title": "Team Sync", "date": "2026-05-11", "time": "10:00", "location": "Zoom"},
}


class MemoryToolTests(OfflineTestCase):
    async def test_invoke_stores_decisions_tasks_and_dedupes_events(self):
        self.write_memory({"created_calendar_events": [{"title": "demo", "date": "2026-05-08"}]})

        output = await invoke_tool(MemoryTool(name="MemoryTool"), EXTRACTED)

        self.assertEqual(output["calendar_events"], [])
        self.assertEqual(output["skipped_events"], ["Demo"])
        memory = self.read_memory()
        self.assertEqual(memory["decisions"], [{"meeting_date": "2026-05-04", "what": "Ship v2", "why": "Customers asked"}])
        self.assertEqual(memory["action_items"][0]["owner"], "Alice")
        self.assertEqual(memory["sent_emails"], [])

    async def test_new_event_is_kept_and_remembered(self):
        output = await invoke_tool(MemoryTool(name="MemoryTool"), EXTRACTED)
        self.assertEqual([e["title"] for e in output["calendar_events"]], ["Demo"])
        self.assertEqual(self.read_memory()["created_calendar_events"], [{"title": "Demo", "date": "2026-05-08"}])

    async def test_non_json_input_is_passed_through(self):
        tool = MemoryTool(name="MemoryTool")
        outputs = [m async for m in tool.invoke(invoke_context(), [Message(role="user", content="not json")])]
        self.assertEqual(outputs[0][0].content, "not json")
        self.assertFalse(self.memory_path.exists())

    def test_email_already_sent_matches_name_title_and_date(self):
        tool = MemoryTool(name="MemoryTool")
        memory = empty_memory()
        tool.record_sent_email(memory, "Alice", "Sprint Review", "2026-05-04")
        self.assertTrue(tool.email_already_sent(memory, " alice", "SPRINT REVIEW", "2026-05-04"))
        self.assertFalse(tool.email_already_sent(memory, "Alice", "Design Review", "2026-05-04"))
        self.assertFalse(tool.email_already_sent(memory, "Alice", "Sprint Review", "2026-05-05"))


class CalendarToolTests(OfflineTestCase):
    async def test_creates_events_including_next_meeting_and_deletes_cancelled(self):
        self.mcp.side_effect = [
            {"title": "Demo", "status": "created"},
            {"title": "Team Sync", "status": "created", "meet_link": "https://meet.example/x"},
            {"title": "Weekly Check-in", "status": "deleted"},
        ]

        output = await invoke_tool(GoogleCalendarTool(name="GoogleCalendarTool"), EXTRACTED)

        create_demo, create_sync, delete = [c.args for c in self.mcp.await_args_list]
        self.assertEqual(create_demo[:2], (CALENDAR_URL, "create_calendar_event"))
        self.assertEqual(create_demo[2]["time"], "09:00")  # "TBD" -> default time
        self.assertEqual(create_sync[2]["attendees"], '["Alice", "Bob"]')  # attendees + absent
        self.assertEqual(delete, (CALENDAR_URL, "delete_calendar_event", {"title": "Weekly Check-in"}))

        self.assertEqual(output["next_meeting_link"], "https://meet.example/x")
        self.assertEqual(output["calendar_result"]["deleted_events"], [{"title": "Weekly Check-in", "status": "deleted"}])
        self.assertEqual(output["extracted_data"]["meeting_title"], "Sprint Review")
        # Regression: the node also wrote temp_pipeline_data.json, shared by all runs.
        self.assertEqual([p.name for p in self.tmp_dir.iterdir()], ["contacts.json"])

    async def test_mcp_failure_is_reported_per_event(self):
        self.mcp.side_effect = RuntimeError("server down")
        data = dict(EXTRACTED, next_meeting=None, cancelled_events=[])

        output = await invoke_tool(GoogleCalendarTool(name="GoogleCalendarTool"), data)

        self.assertEqual(output["calendar_result"]["created_events"],
                         [{"title": "Demo", "status": "failed", "error": "server down"}])

    def test_next_meeting_not_duplicated(self):
        tool = GoogleCalendarTool(name="GoogleCalendarTool")
        data = {"next_meeting": {"title": "Demo", "date": "2026-05-08", "time": "10:00"},
                "calendar_events": [{"title": "demo"}]}
        tool.include_next_meeting(data)
        self.assertEqual(len(data["calendar_events"]), 1)


class EmailComposerToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = EmailComposerTool(name="EmailComposerTool")

    def test_tasks_are_filtered_by_owner(self):
        self.assertEqual(self.tool.format_tasks("alice", EXTRACTED["action_items"]), "- Write docs by 2026-05-06")
        self.assertEqual(self.tool.format_tasks("Bob", EXTRACTED["action_items"]),
                         "No specific tasks assigned to you from this meeting.")

    def test_subject(self):
        self.assertEqual(self.tool.email_subject(EXTRACTED), "Meeting Summary — Sprint Review — 2026-05-04")

    def test_absent_people_get_a_different_opening(self):
        self.assertIn("you missed today's meeting", self.tool.email_opening("Bob", "absent"))

    def test_parse_pipeline_data_accepts_code_fences(self):
        raw = "```json\n" + json.dumps({"extracted_data": EXTRACTED, "next_meeting_link": "L"}) + "\n```"
        data, link = self.tool.parse_pipeline_data([Message(role="user", content=raw)])
        self.assertEqual((data["meeting_title"], link), ("Sprint Review", "L"))


class EmailSenderToolTests(OfflineTestCase):
    async def review(self, *answers):
        session = UISession(session_id="conv")
        sessions["conv"] = session
        self.addCleanup(sessions.pop, "conv", None)
        tool = EmailSenderTool(name="EmailSenderTool")
        task = asyncio.create_task(
            tool.review_email("Alice", "alice@example.com", "attendee", "Subj", "Body", session_id="conv")
        )
        for answer in answers:
            await asyncio.wait_for(session.sse_queue.get(), timeout=1)
            await asyncio.sleep(0)
            session.confirm_future.set_result({"answer": answer, "feedback": ""})
        return await task

    async def test_confirm_sends_via_gmail_mcp(self):
        result = await self.review("Y")
        self.assertEqual(result["status"], "sent")
        self.mcp.assert_awaited_once_with(
            GMAIL_URL, "send_email",
            # ics_content="" is the Gmail server's default: same request as before the refactor
            {"to_address": "alice@example.com", "subject": "Subj", "body": "Body", "ics_content": ""},
        )

    async def test_cancel_skips_recipient(self):
        result = await self.review("C")
        self.assertEqual(result, {"name": "Alice", "email": "alice@example.com", "status": "cancelled_by_user"})
        self.mcp.assert_not_awaited()

    async def run_sender_node(self, *answers, during_review=lambda: None, extracted=EXTRACTED,
                              conversation_id="conv") -> dict:
        """Run the EmailSenderNode as the pipeline does, answering each preview in turn."""
        session = UISession(session_id=conversation_id)
        sessions[conversation_id] = session
        self.addCleanup(sessions.pop, conversation_id, None)

        # What EmailComposerNode publishes: the emails plus the run's context.
        composed = {"subject": "Meeting Summary", "emails": [
            {"recipient_name": "Alice", "recipient_type": "attendee", "body": "Hi Alice"},
        ], "extracted_data": extracted, "calendar_result": {"created_events": []}, "next_meeting_link": None}
        task = asyncio.create_task(invoke_tool(EmailSenderTool(name="EmailSenderTool"), composed, conversation_id))
        for answer in answers:
            preview = asyncio.ensure_future(session.sse_queue.get())
            done, _ = await asyncio.wait({preview, task}, timeout=1, return_when=asyncio.FIRST_COMPLETED)
            if task in done:  # the node finished or crashed before asking: surface its exception
                preview.cancel()
                await task
            await asyncio.sleep(0)
            during_review()
            session.confirm_future.set_result({"answer": answer, "feedback": ""})
        return (await asyncio.wait_for(task, timeout=1))["email_result"]

    async def test_regression_sender_node_sends_and_records_email(self):
        """Regression: process_email used to pass an unsupported `current_data` argument (TypeError)."""
        result = await self.run_sender_node("Y")

        self.assertEqual([r["name"] for r in result["sent"]], ["Alice"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(self.read_memory()["sent_emails"],
                         [{"name": "Alice", "meeting_title": "Sprint Review", "meeting_date": "2026-05-04"}])

    async def test_regression_second_run_skips_already_emailed_person(self):
        await self.run_sender_node("Y")
        self.mcp.reset_mock()

        result = await self.run_sender_node()  # no preview expected

        self.assertEqual(result["skipped"], [{"name": "Alice", "status": "already_sent"}])
        self.mcp.assert_not_awaited()

    async def test_regression_memory_written_during_review_is_kept(self):
        """Regression: the node saved the memory it had loaded before the (possibly minutes-long)
        review, erasing anything another run wrote in the meantime."""
        other_run = {"created_calendar_events": [{"title": "Team Sync"}],
                     "sent_emails": [{"name": "Bob", "meeting_title": "Retro", "meeting_date": "2026-05-01"}]}

        await self.run_sender_node("Y", during_review=lambda: self.write_memory(other_run))

        memory = self.read_memory()
        self.assertEqual(memory["created_calendar_events"], [{"title": "Team Sync"}])
        self.assertEqual([e["name"] for e in memory["sent_emails"]], ["Bob", "Alice"])

    async def test_regression_concurrent_runs_keep_their_own_meeting_data(self):
        """Regression: EmailSenderNode read the meeting title/date from temp_pipeline_data.json,
        which the last CalendarNode to run had overwritten: run A could record run B's meeting."""
        sprint = dict(EXTRACTED, meeting_title="Sprint Review", meeting_date="2026-05-04")
        retro = dict(EXTRACTED, meeting_title="Retro", meeting_date="2026-05-05")

        results = await asyncio.gather(
            self.run_sender_node("Y", extracted=sprint, conversation_id="run-a"),
            self.run_sender_node("Y", extracted=retro, conversation_id="run-b"),
        )

        self.assertEqual([r["sent"][0]["name"] for r in results], ["Alice", "Alice"])
        recorded = {(e["meeting_title"], e["meeting_date"]) for e in self.read_memory()["sent_emails"]}
        self.assertEqual(recorded, {("Sprint Review", "2026-05-04"), ("Retro", "2026-05-05")})

    async def test_context_flows_from_calendar_to_composer_to_sender_output(self):
        calendar_output = {"extracted_data": EXTRACTED, "next_meeting_link": "https://meet.example/x",
                           "calendar_result": {"created_events": [{"title": "Team Sync"}]}}
        with patch("openai.OpenAI", FakeComposerOpenAI):
            composed = await invoke_tool(EmailComposerTool(name="EmailComposerTool"), calendar_output)
        self.assertEqual({k: composed[k] for k in calendar_output}, calendar_output)

        sent = await invoke_tool(EmailSenderTool(name="EmailSenderTool"), dict(composed, emails=[]))
        self.assertEqual(sent["calendar_result"], calendar_output["calendar_result"])
        self.assertEqual(sent["next_meeting_link"], "https://meet.example/x")


if __name__ == "__main__":
    unittest.main()
