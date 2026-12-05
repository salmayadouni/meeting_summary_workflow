"""
Dynamic agent: tool dispatch, human-in-the-loop email flow, memory and the agent loop.

The OpenAI client and the MCP client are always replaced by fakes.
"""

import asyncio
import unittest
from unittest.mock import patch

from src.agent.meeting_agent import MeetingAgent
from src.agent.tool_schemas import TOOLS
from src.integrations.mcp_client import McpToolError
from src.services import email_ledger
from src.session import UISession, sessions

from tests.helpers import (
    OfflineTestCase,
    endless_tool_calls_client,
    fake_completion,
    fake_openai_client,
    fake_tool_call,
)

CALENDAR_URL = "http://127.0.0.1:8082/mcp"
GMAIL_URL    = "http://127.0.0.1:8083/mcp"

EMAIL_ARGS = {
    "recipient_name": "Alice",
    "recipient_type": "attendee",
    "subject": "Meeting Summary — Sprint Review",
    "body": "Hi Alice, here is the summary.",
    "meeting_title": "Sprint Review",
    "meeting_date": "2026-05-04",
    "next_meeting_title": "Team Sync",
    "next_meeting_date": "2026-05-11",
    "next_meeting_time": "10:00",
    "next_meeting_location": "Zoom",
}


async def next_event(session: UISession, event_type: str) -> dict:
    """Read SSE events until one of `event_type` arrives."""
    while True:
        event = await asyncio.wait_for(session.sse_queue.get(), timeout=1)
        if event["type"] == event_type:
            return event


async def reply(session: UISession, answer: str, feedback: str = "") -> None:
    """Simulate the browser answering the pending confirmation modal."""
    for _ in range(100):
        future = session.confirm_future
        if future is not None and not future.done():
            future.set_result({"answer": answer, "feedback": feedback})
            return
        await asyncio.sleep(0)
    raise AssertionError("No pending confirmation")


class AgentTestCase(OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.session = UISession(session_id="test-session")
        sessions[self.session.session_id] = self.session
        self.addCleanup(sessions.pop, self.session.session_id, None)
        self.agent = MeetingAgent(session_id=self.session.session_id)
        self.mcp.return_value = {"status": "sent", "message_id": "m-1"}   # Gmail MCP confirmation
        self.addCleanup(email_ledger._in_flight.clear)


# A sent email as recorded in memory.
SENT_RECORD = {
    "name": "Alice",
    "meeting_title": "Binome team meeting",
    "meeting_date": "2026-05-04",
    "status": "sent",
}


class DuplicateRuleTests(AgentTestCase):
    """The rule itself (email_ledger.find_duplicate): same person, same date, similar title."""

    def record(self, **overrides) -> None:
        memory = self.read_memory() if self.memory_path.exists() else {}
        memory.setdefault("sent_emails", []).append({**SENT_RECORD, **overrides})
        self.write_memory(memory)

    def check(self, name="Alice", title="Binome team meeting", date="2026-05-04"):
        return email_ledger.find_duplicate(name, title, date)

    def test_no_previous_email(self):
        self.assertIsNone(self.check())

    def test_regression_identical_meeting_is_detected(self):
        """Regression: the record's fingerprint included attendees/decisions/tasks while the
        check (name, title, date only) did not, so the same meeting scored ~0.25 and was missed."""
        self.record()
        duplicate = self.check(name=" alice ")
        self.assertEqual((duplicate.reason, duplicate.similarity), ("already_sent", 1.0))

    def test_reformulated_title_or_date_is_still_the_same_meeting(self):
        self.record()
        variants = [
            ("Binome Team Meeting", "2026-05-04"),           # casing
            ("Binome team meeting — May 4", "2026-05-04"),   # extra words
            ("Binome weekly team meeting", "2026-05-04"),    # inserted word
            ("Binome team mtg", "May 4, 2026"),              # abbreviation + written date
            ("Binome team meeting", "May 4th 2026"),         # ordinal date
        ]
        for title, date in variants:
            with self.subTest(title=title, date=date):
                self.assertIsNotNone(self.check(title=title, date=date))

    def test_regression_same_title_on_another_day_is_a_different_meeting(self):
        """Regression: the date was ignored, so a recurring meeting was only ever emailed once."""
        self.record()
        self.assertIsNone(self.check(date="2026-05-11"))

    def test_different_meeting_on_the_same_day_is_not_a_duplicate(self):
        self.record(meeting_title="Sprint Planning")
        self.assertIsNone(self.check(title="Design Review"))

    def test_other_person_is_not_a_duplicate(self):
        self.record()
        self.assertIsNone(self.check(name="Bob"))

    def test_entries_without_status_from_older_versions_and_the_cli_count_as_sent(self):
        self.write_memory({"sent_emails": [
            {"name": "Alice", "meeting_title": "Binome team meeting", "meeting_date": "2026-05-04",
             "fingerprint": "binome team meeting alice robin casey split the demo", "snapshot": {}},
            {"name": "Bob", "meeting_title": "Binome team meeting", "meeting_date": "2026-05-04"},
        ]})
        self.assertEqual(self.check(name="Alice").reason, "already_sent")
        self.assertEqual(self.check(name="Bob").reason, "already_sent")

    def test_unknown_outcome_blocks_with_its_own_reason(self):
        self.record(status="unknown")
        self.assertEqual(self.check().reason, "outcome_unknown")


SEND_ARGS = dict(EMAIL_ARGS, meeting_title="Binome team meeting", meeting_date="2026-05-04")


class EnforcedDeduplicationTests(AgentTestCase):
    """The check → review → send → record sequence is enforced by the send tool, not by the LLM."""

    def sent_emails(self) -> list[dict]:
        return self.read_memory()["sent_emails"] if self.memory_path.exists() else []

    def gmail_calls(self) -> int:
        return sum(call.args[1] == "send_email" for call in self.mcp.await_args_list)

    async def start_send(self, agent=None, session=None):
        agent, session = agent or self.agent, session or self.session
        task = asyncio.create_task(agent._execute("send_email_with_confirmation", dict(SEND_ARGS)))
        await next_event(session, "confirm_email")
        return task

    def test_llm_has_no_tool_to_skip_or_fake_the_bookkeeping(self):
        names = [tool["function"]["name"] for tool in TOOLS]
        self.assertNotIn("check_email_sent", names)
        self.assertNotIn("record_email_sent", names)
        self.assertEqual(set(names), set(self.agent._handlers))

    async def test_success_is_recorded_after_gmail_confirms(self):
        task = await self.start_send()
        self.assertEqual(self.sent_emails(), [])   # nothing recorded while under review
        await reply(self.session, "Y")
        self.assertEqual((await task)["status"], "sent")

        [entry] = self.sent_emails()
        self.assertEqual((entry["name"], entry["meeting_title"], entry["meeting_date"], entry["status"]),
                         ("Alice", "Binome team meeting", "2026-05-04", "sent"))
        self.assertEqual(entry["message_id"], "m-1")
        self.assertEqual(entry["to"], "alice@example.com")

    async def test_regression_second_request_is_skipped_without_review_or_send(self):
        """Regression: deduplication depended on the LLM calling check_email_sent and
        record_email_sent; if it forgot either, the person was emailed again."""
        task = await self.start_send()
        await reply(self.session, "Y")
        await task

        result = await self.agent._execute("send_email_with_confirmation", dict(SEND_ARGS, subject="Reworded"))

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "already_sent")
        self.assertTrue(self.session.sse_queue.empty())   # no preview shown
        self.assertEqual(self.gmail_calls(), 1)

    async def test_cancel_records_nothing_and_allows_a_later_attempt(self):
        task = await self.start_send()
        await reply(self.session, "C")
        self.assertEqual((await task)["status"], "cancelled_by_user")
        self.assertEqual(self.sent_emails(), [])

        task = await self.start_send()   # previewed again: cancellation is not "sent"
        await reply(self.session, "C")
        await task

    async def test_gmail_error_records_nothing(self):
        self.mcp.side_effect = McpToolError("MCP tool 'send_email' returned error: quota exceeded")
        task = await self.start_send()
        await reply(self.session, "Y")
        result = await task

        self.assertEqual(result["status"], "failed")
        self.assertIn("quota exceeded", result["reason"])
        self.assertEqual(self.sent_emails(), [])
        self.assertIsNone(email_ledger.find_duplicate("Alice", "Binome team meeting", "2026-05-04"))

    async def test_lost_connection_is_an_unknown_outcome_that_blocks_resending(self):
        self.mcp.side_effect = ConnectionResetError("connection lost")
        task = await self.start_send()
        await reply(self.session, "Y")
        result = await task

        self.assertEqual(result["status"], "unknown_outcome")
        [entry] = self.sent_emails()
        self.assertEqual(entry["status"], "unknown")
        self.assertIn("connection lost", entry["error"])

        retry = await self.agent._execute("send_email_with_confirmation", dict(SEND_ARGS))
        self.assertEqual((retry["status"], retry["reason"]), ("skipped", "outcome_unknown"))
        self.assertIn("Sent", retry["detail"])

    async def test_unexpected_gmail_response_is_an_unknown_outcome(self):
        self.mcp.return_value = {"raw": "???"}
        task = await self.start_send()
        await reply(self.session, "Y")
        self.assertEqual((await task)["status"], "unknown_outcome")
        self.assertEqual(self.sent_emails()[0]["status"], "unknown")

    async def test_run_cancelled_while_sending_is_recorded_as_unknown(self):
        gmail_called = asyncio.Event()

        async def hanging_send(*_):
            gmail_called.set()
            await asyncio.sleep(10)

        self.mcp.side_effect = hanging_send
        task = await self.start_send()
        await reply(self.session, "Y")
        await gmail_called.wait()
        task.cancel()   # e.g. the browser tab was closed
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(self.sent_emails()[0]["status"], "unknown")
        self.assertEqual(email_ledger._in_flight, [])

    async def test_concurrent_runs_cannot_both_email_the_same_person(self):
        other_session = UISession(session_id="other-session")
        sessions[other_session.session_id] = other_session
        self.addCleanup(sessions.pop, other_session.session_id, None)
        other_agent = MeetingAgent(session_id=other_session.session_id)

        first = await self.start_send()   # under review in tab 1
        second = await other_agent._execute("send_email_with_confirmation", dict(SEND_ARGS))
        self.assertEqual((second["status"], second["reason"]), ("skipped", "in_progress"))

        await reply(self.session, "Y")
        await first
        self.assertEqual(self.gmail_calls(), 1)
        self.assertEqual(email_ledger._in_flight, [])

    async def test_reservation_is_released_when_the_review_is_cancelled(self):
        first = await self.start_send()
        first.cancel()   # tab closed during review
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(email_ledger._in_flight, [])
        self.assertEqual(self.sent_emails(), [])

    async def test_memory_written_during_review_is_not_overwritten(self):
        task = await self.start_send()
        self.write_memory({"created_calendar_events": [{"title": "Team Sync"}]})   # another run
        await reply(self.session, "Y")
        await task
        memory = self.read_memory()
        self.assertEqual(memory["created_calendar_events"], [{"title": "Team Sync"}])
        self.assertEqual(len(memory["sent_emails"]), 1)

    async def test_sent_but_unrecordable_is_reported_not_raised(self):
        task = await self.start_send()
        with patch("src.services.email_ledger.memory_transaction", side_effect=OSError("disk full")):
            await reply(self.session, "Y")
            result = await task
        self.assertEqual(result["status"], "sent")
        self.assertIn("could not be saved", result["warning"])


class SendEmailTests(AgentTestCase):
    async def test_confirm_sends_via_gmail_mcp_with_calendar_invite(self):
        task = asyncio.create_task(self.agent._execute("send_email_with_confirmation", dict(EMAIL_ARGS)))

        preview = await next_event(self.session, "confirm_email")
        self.assertEqual(preview["name"], "Alice")
        self.assertEqual(preview["body"], EMAIL_ARGS["body"])
        await reply(self.session, "Y")
        result = await task

        self.assertEqual(result, {
            "status": "sent", "name": "Alice", "to": "alice@example.com", "calendar_invite_attached": True,
        })
        url, tool, payload = self.mcp.await_args.args
        self.assertEqual((url, tool), (GMAIL_URL, "send_email"))
        self.assertEqual(payload["to_address"], "alice@example.com")
        self.assertEqual(payload["body"], EMAIL_ARGS["body"])
        self.assertIn("DTSTART:20260511T080000Z", payload["ics_content"])

    async def test_cancel_does_not_send(self):
        task = asyncio.create_task(self.agent._execute("send_email_with_confirmation", dict(EMAIL_ARGS)))
        await next_event(self.session, "confirm_email")
        await reply(self.session, "C")

        self.assertEqual(await task, {"status": "cancelled_by_user", "name": "Alice"})
        self.mcp.assert_not_awaited()

    async def test_revise_rewrites_body_then_sends_revised_version(self):
        self.agent.client = fake_openai_client(fake_completion("  Revised body.  "))
        task = asyncio.create_task(self.agent._execute("send_email_with_confirmation", dict(EMAIL_ARGS)))

        await next_event(self.session, "confirm_email")
        await reply(self.session, "N", "make it shorter")
        thinking = await next_event(self.session, "agent_thinking")
        self.assertIn("Revising email for Alice", thinking["content"])

        second_preview = await next_event(self.session, "confirm_email")
        self.assertEqual(second_preview["body"], "Revised body.")
        await reply(self.session, "Y")
        result = await task

        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.mcp.await_args.args[2]["body"], "Revised body.")
        revision_call = self.agent.client.chat.completions.create.await_args.kwargs
        self.assertEqual(revision_call["model"], "gpt-4o-mini")
        self.assertIn("make it shorter", revision_call["messages"][0]["content"])

    async def test_unknown_recipient_fails_without_asking(self):
        args = dict(EMAIL_ARGS, recipient_name="Mallory")
        result = await self.agent._execute("send_email_with_confirmation", args)
        self.assertEqual(result, {"status": "failed", "reason": "Mallory not found in contacts"})
        self.assertTrue(self.session.sse_queue.empty())
        self.mcp.assert_not_awaited()

    async def send_and_confirm(self, args: dict) -> dict:
        task = asyncio.create_task(self.agent._execute("send_email_with_confirmation", args))
        await next_event(self.session, "confirm_email")
        await reply(self.session, "Y")
        return await task

    async def test_regression_stale_event_from_previous_run_is_not_attached(self):
        """Regression: the fallback took the last event in memory, possibly from another meeting."""
        self.write_memory({"created_calendar_events": [
            {"title": "Retro", "date": "2026-04-01", "time": "15:00", "location": "Room B"},
        ]})
        args = {k: v for k, v in EMAIL_ARGS.items() if not k.startswith("next_meeting")}

        result = await self.send_and_confirm(args)

        self.assertFalse(result["calendar_invite_attached"])
        self.assertEqual(self.mcp.await_args.args[2]["ics_content"], "")

    async def test_regression_fallback_uses_event_created_in_this_run_with_its_time_and_place(self):
        """Regression: defaults (09:00 / TBD) were applied before the fallback, hiding the event's own values."""
        await self.agent._execute("create_calendar_event", {
            "title": "Team Sync", "date": "2026-05-11", "time": "15:00", "location": "Room B", "attendees": [],
        })
        args = {k: v for k, v in EMAIL_ARGS.items() if not k.startswith("next_meeting")}

        result = await self.send_and_confirm(args)

        self.assertTrue(result["calendar_invite_attached"])
        ics = self.mcp.await_args.args[2]["ics_content"]
        self.assertIn("SUMMARY:Team Sync", ics)
        self.assertIn("DTSTART:20260511T130000Z", ics)
        self.assertIn("LOCATION:Room B", ics)

    async def test_partial_next_meeting_args_are_not_mixed_with_another_event(self):
        await self.agent._execute("create_calendar_event", {
            "title": "Team Sync", "date": "2026-05-11", "time": "15:00", "location": "Room B", "attendees": [],
        })
        args = {k: v for k, v in EMAIL_ARGS.items() if not k.startswith("next_meeting")}
        args["next_meeting_title"] = "Something else"  # title without a date

        await self.send_and_confirm(args)

        ics = self.mcp.await_args.args[2]["ics_content"]
        self.assertIn("SUMMARY:Team Sync", ics)
        self.assertNotIn("Something else", ics)

    async def test_missing_time_and_location_default_to_9am_and_tbd(self):
        args = dict(EMAIL_ARGS, next_meeting_time="", next_meeting_location=None)
        await self.send_and_confirm(args)
        ics = self.mcp.await_args.args[2]["ics_content"]
        self.assertIn("DTSTART:20260511T070000Z", ics)
        self.assertIn("LOCATION:TBD", ics)

    async def test_no_next_meeting_sends_without_invite(self):
        args = {k: v for k, v in EMAIL_ARGS.items() if not k.startswith("next_meeting")}
        task = asyncio.create_task(self.agent._execute("send_email_with_confirmation", args))
        await next_event(self.session, "confirm_email")
        await reply(self.session, "Y")
        result = await task

        self.assertFalse(result["calendar_invite_attached"])
        self.assertEqual(self.mcp.await_args.args[2]["ics_content"], "")


class CalendarToolTests(AgentTestCase):
    async def test_create_event_calls_mcp_and_caches_event(self):
        self.mcp.return_value = {"status": "created", "meet_link": "https://meet.example/abc"}
        args = {"title": "Team Sync", "date": "2026-05-11", "time": "10:00",
                "location": "Zoom", "attendees": ["Alice", "Bob"]}

        result = await self.agent._execute("create_calendar_event", args)

        self.assertEqual(result["meet_link"], "https://meet.example/abc")
        self.mcp.assert_awaited_once_with(CALENDAR_URL, "create_calendar_event", {
            "title": "Team Sync", "date": "2026-05-11", "time": "10:00",
            "location": "Zoom", "attendees": '["Alice", "Bob"]',
        })
        self.assertEqual(self.read_memory()["created_calendar_events"], [
            {"title": "Team Sync", "date": "2026-05-11", "time": "10:00", "location": "Zoom"},
        ])

    async def test_delete_event_always_returns_a_list(self):
        self.mcp.return_value = {"title": "Weekly", "status": "not_found"}
        result = await self.agent._execute("delete_calendar_event", {"title": "Weekly"})
        self.assertEqual(result, [{"title": "Weekly", "status": "not_found"}])
        self.mcp.assert_awaited_once_with(CALENDAR_URL, "delete_calendar_event", {"title": "Weekly"})


class DispatchTests(AgentTestCase):
    async def test_format_summary_echoes_summary(self):
        self.assertEqual(await self.agent._execute("format_summary", {"summary": "Done."}), {"summary": "Done."})

    async def test_unknown_tool_returns_error(self):
        result = await self.agent._execute("launch_rocket", {})
        self.assertEqual((result["status"], result["tool"]), ("unknown_tool", "launch_rocket"))


class AgentLoopTests(AgentTestCase):
    async def drain(self) -> list[dict]:
        events = []
        while not self.session.sse_queue.empty():
            events.append(self.session.sse_queue.get_nowait())
        return events

    async def test_tool_call_round_trip_then_stop(self):
        self.agent.client = fake_openai_client(
            fake_completion("Summarising.", [fake_tool_call("call_1", "format_summary", {"summary": "All good."})],
                            finish_reason="tool_calls"),
            fake_completion(None, finish_reason="stop"),
        )
        await self.agent.run("Some notes")

        events = await self.drain()
        self.assertEqual([e["type"] for e in events],
                         ["agent_thinking", "tool_call", "tool_result", "result", "done"])
        self.assertTrue(events[3]["content"].startswith("All good.\n\n**Actions taken by the assistant**"))

        second_call = self.agent.client.chat.completions.create.await_args_list[1].kwargs
        self.assertEqual(second_call["model"], "gpt-4o")
        tool_message = second_call["messages"][3]  # system, user, assistant, tool
        self.assertEqual(tool_message["role"], "tool")
        self.assertEqual(tool_message["tool_call_id"], "call_1")

    async def test_first_request_contains_system_prompt_notes_and_tools(self):
        self.agent.client = fake_openai_client(fake_completion("Nothing to do.", finish_reason="stop"))
        await self.agent.run("Some notes")

        call = self.agent.client.chat.completions.create.await_args.kwargs
        self.assertEqual(call["messages"][0]["role"], "system")
        self.assertIn("meeting summary agent", call["messages"][0]["content"])
        self.assertEqual(call["messages"][1], {"role": "user", "content": "Some notes"})
        self.assertEqual(
            [t["function"]["name"] for t in call["tools"]],
            ["send_email_with_confirmation", "create_calendar_event", "delete_calendar_event",
             "list_contacts", "lookup_contact", "format_summary"],
        )
        self.assertEqual([e["type"] for e in await self.drain()], ["result", "done"])

    async def test_llm_error_is_reported_then_done(self):
        self.agent.client = fake_openai_client(RuntimeError("rate limited"))
        await self.agent.run("Some notes")
        self.assertEqual(await self.drain(), [{"type": "error", "content": "rate limited"}, {"type": "done"}])


class IterationBudgetTests(AgentTestCase):
    """A model that keeps requesting tools is stopped after AGENT_MAX_ITERATIONS LLM calls."""

    async def drain(self) -> list[dict]:
        events = []
        while not self.session.sse_queue.empty():
            events.append(self.session.sse_queue.get_nowait())
        return events

    async def test_regression_endless_tool_calls_stop_at_the_budget(self):
        """Regression: `while True` let a looping model call tools (and the paid API) forever."""
        self.agent = MeetingAgent(session_id=self.session.session_id, max_iterations=3)
        self.agent.client = endless_tool_calls_client()

        await asyncio.wait_for(self.agent.run("notes"), timeout=2)

        self.assertEqual(self.agent.client.chat.completions.create.await_count, 3)
        events = await self.drain()
        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        self.assertEqual(events[-2]["code"], "max_iterations")
        self.assertIn("Stopped after 3 agent steps", events[-2]["content"])
        self.assertEqual(sum(e["type"] == "tool_call" for e in events), 3)

    async def test_no_side_effect_after_the_budget(self):
        self.agent = MeetingAgent(session_id=self.session.session_id, max_iterations=2)
        self.agent.client = endless_tool_calls_client("delete_calendar_event", {"title": "Weekly"})
        self.mcp.return_value = []

        await self.agent.run("notes")

        self.assertEqual(self.mcp.await_count, 2)

    async def test_finishing_on_the_last_allowed_step_is_not_an_error(self):
        self.agent = MeetingAgent(session_id=self.session.session_id, max_iterations=2)
        self.agent.client = fake_openai_client(
            fake_completion(None, [fake_tool_call("c1", "format_summary", {"summary": "S"})], finish_reason="tool_calls"),
            fake_completion("Done.", finish_reason="stop"),
        )
        await self.agent.run("notes")
        self.assertNotIn("error", [e["type"] for e in await self.drain()])

    def test_default_budget_comes_from_config(self):
        with patch("src.config.AGENT_MAX_ITERATIONS", 7):
            self.assertEqual(MeetingAgent().max_iterations, 7)

    def test_budget_setting_is_validated(self):
        from src.config import _positive_int
        for raw, expected in [(None, 20), ("", 20), ("5", 5)]:
            with self.subTest(raw=raw), patch.dict("os.environ", {} if raw is None else {"X_LIMIT": raw}, clear=False):
                self.assertEqual(_positive_int("X_LIMIT", 20), expected)
        for raw in ["0", "-3", "ten"]:
            with self.subTest(raw=raw), patch.dict("os.environ", {"X_LIMIT": raw}):
                with self.assertRaisesRegex(ValueError, "X_LIMIT must be a positive integer"):
                    _positive_int("X_LIMIT", 20)


if __name__ == "__main__":
    unittest.main()
