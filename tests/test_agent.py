"""
Dynamic agent: tool dispatch, human-in-the-loop email flow, memory and the agent loop.

The OpenAI client and the MCP client are always replaced by fakes.
"""

import asyncio
import unittest

from src.agent.meeting_agent import MeetingAgent
from src.session import UISession, sessions

from tests.helpers import (
    OfflineTestCase,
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


# What the LLM typically passes to record_email_sent after a successful send.
FULL_RECORD = {
    "name": "Alice",
    "meeting_title": "Binome team meeting",
    "meeting_date": "2026-05-04",
    "attendees": ["Alice", "Robin"],
    "absent_people": ["Casey"],
    "decisions": ["Split the demo presentation in two parts"],
    "action_items": ["Robin: slides by May 7", "Casey: pipeline docs by May 6"],
}


class CheckAndRecordEmailTests(AgentTestCase):
    async def record(self, **overrides) -> dict:
        return await self.agent._execute("record_email_sent", {**FULL_RECORD, **overrides})

    async def check(self, name="Alice", title="Binome team meeting", date="2026-05-04") -> dict:
        return await self.agent._execute(
            "check_email_sent", {"name": name, "meeting_title": title, "meeting_date": date}
        )

    async def test_no_previous_email(self):
        result = await self.check()
        self.assertFalse(result["already_sent"])
        self.assertEqual(result["similarity"], 0)
        self.assertIsNone(result["best_match"])

    async def test_record_persists_meeting_and_snapshot(self):
        self.assertEqual(await self.record(), {"status": "recorded", "name": "Alice"})

        stored = self.read_memory()["sent_emails"][0]
        self.assertEqual(stored["meeting_title"], "Binome team meeting")
        self.assertEqual(stored["meeting_date"], "2026-05-04")
        self.assertEqual(stored["snapshot"]["absent_people"], ["Casey"])

    # ── identical meeting ────────────────────────────────────────────

    async def test_regression_identical_meeting_is_detected(self):
        """Regression: the record's fingerprint included attendees/decisions/tasks while the
        check (name, title, date only) did not, so the same meeting scored ~0.25 and was missed."""
        await self.record()
        result = await self.check(name=" alice ")

        self.assertTrue(result["already_sent"])
        self.assertEqual(result["similarity"], 1.0)
        self.assertEqual(result["reason"], "Similar meeting already processed")

    # ── reformulated notes of the same meeting ───────────────────────

    async def test_reformulated_title_or_date_is_still_the_same_meeting(self):
        await self.record()
        variants = [
            ("Binome Team Meeting", "2026-05-04"),           # casing
            ("Binome team meeting — May 4", "2026-05-04"),   # extra words
            ("Binome weekly team meeting", "2026-05-04"),    # inserted word
            ("Binome team mtg", "May 4, 2026"),              # abbreviation + written date
            ("Binome team meeting", "May 4th 2026"),         # ordinal date
        ]
        for title, date in variants:
            with self.subTest(title=title, date=date):
                self.assertTrue((await self.check(title=title, date=date))["already_sent"])

    # ── genuinely different meetings ─────────────────────────────────

    async def test_regression_same_title_on_another_day_is_a_different_meeting(self):
        """Regression: the date was ignored, so a recurring meeting was only ever emailed once."""
        await self.record()
        self.assertFalse((await self.check(date="2026-05-11"))["already_sent"])

    async def test_different_meeting_on_the_same_day_is_not_a_duplicate(self):
        await self.record(meeting_title="Sprint Planning")
        self.assertFalse((await self.check(title="Design Review"))["already_sent"])

    async def test_other_person_is_not_a_duplicate(self):
        await self.record()
        self.assertFalse((await self.check(name="Bob"))["already_sent"])

    # ── memory written by older versions / the CLI workflow ──────────

    async def test_existing_memory_entries_are_matched_on_title_and_date(self):
        self.write_memory({"sent_emails": [
            # old agent entry: content-based fingerprint, now ignored
            {"name": "Alice", "meeting_title": "Binome team meeting", "meeting_date": "2026-05-04",
             "fingerprint": "binome team meeting alice robin casey split the demo", "snapshot": {}},
            # CLI workflow entry
            {"name": "Bob", "meeting_title": "Binome team meeting", "meeting_date": "2026-05-04"},
        ]})
        self.assertTrue((await self.check(name="Alice"))["already_sent"])
        self.assertTrue((await self.check(name="Bob"))["already_sent"])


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
        self.assertIn("DTSTART:20260511T100000", payload["ics_content"])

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
        self.assertIn("DTSTART:20260511T150000", ics)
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
        self.assertIn("DTSTART:20260511T090000", ics)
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
        self.assertEqual(await self.agent._execute("launch_rocket", {}), {"error": "Unknown tool: launch_rocket"})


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
        self.assertEqual(events[3]["content"], "All good.")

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
            ["check_email_sent", "send_email_with_confirmation", "record_email_sent",
             "create_calendar_event", "delete_calendar_event", "format_summary"],
        )
        self.assertEqual([e["type"] for e in await self.drain()], ["result", "done"])

    async def test_llm_error_is_reported_then_done(self):
        self.agent.client = fake_openai_client(RuntimeError("rate limited"))
        await self.agent.run("Some notes")
        self.assertEqual(await self.drain(), [{"type": "error", "content": "rate limited"}, {"type": "done"}])


if __name__ == "__main__":
    unittest.main()
