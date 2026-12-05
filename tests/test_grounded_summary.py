"""
One meeting summary per run, whose "what was done" part comes from the action
records, never from the model's prose; tool results carry their recorded status.

Fictional data only; OpenAI and MCP are fakes.
"""

import unittest

from src.agent.outcomes import HEADING, action_outcomes, with_action_outcomes
from src.conversation.models import ActionRecord, ActionStatus, Approval
from src.conversation.store import store

from tests.helpers import fake_completion, fake_openai_client, fake_tool_call
from tests.test_agent import AgentTestCase
from tests.test_conversation import NOTES, STOP, ConversationTestCase, calls, email

EMAIL, CREATE, DELETE = "send_email_with_confirmation", "create_calendar_event", "delete_calendar_event"


def record(tool, status, reason=None, result=None, decision=None, **args):
    return ActionRecord(run_id="r", tool=tool, args=args, status=status, reason=reason, result=result,
                        approval=Approval(decision=decision) if tool == EMAIL else None)


class OutcomeSectionTests(unittest.TestCase):
    def test_nothing_done_is_said_plainly(self):
        self.assertEqual(action_outcomes([]), "\n".join([
            HEADING,
            "- No email was sent.",
            "- No calendar event was created: a meeting mentioned in the notes is not in your calendar.",
        ]))

    def test_each_status_is_reported_as_recorded(self):
        text = action_outcomes([
            record(EMAIL, ActionStatus.COMPLETED, recipient_name="Robin"),
            record(EMAIL, ActionStatus.CANCELLED, decision="cancelled", recipient_name="Jordan"),
            record(EMAIL, ActionStatus.FAILED, reason="Taylor not found in contacts", recipient_name="Taylor"),
            record(EMAIL, ActionStatus.SKIPPED, result={"reason": "already_sent",
                                                        "previous": {"sent_at": "2026-03-03T10:00:00"}},
                   recipient_name="Casey"),
            record(EMAIL, ActionStatus.UNKNOWN_OUTCOME, recipient_name="Morgan", email_kind="reminder"),
            record(CREATE, ActionStatus.FAILED, reason="Calendar unavailable", title="Atlas sync",
                   date="2026-03-10", time="10:00"),
            record(DELETE, ActionStatus.COMPLETED, title="Friday demo"),
        ])
        for line in [
            "- Email to Robin: **sent**",
            "- Email to Jordan: **not sent** (cancelled in the review)",
            "- Email to Taylor: **not sent** (Taylor not found in contacts)",
            "- Email to Casey: **not sent** (already emailed about this meeting on 2026-03-03)",
            "- Reminder to Morgan: **outcome unknown** (check the Gmail Sent folder)",
            '- Calendar event "Atlas sync" on 2026-03-10 10:00: **not created** (Calendar unavailable)',
            '- Calendar event "Friday demo": **deleted**',
            "- No calendar event was created: a meeting mentioned in the notes is not in your calendar.",
        ]:
            self.assertIn(line, text)

    def test_created_event_removes_the_not_in_calendar_line(self):
        text = action_outcomes([record(CREATE, ActionStatus.COMPLETED, title="Atlas sync", date="2026-03-10")])
        self.assertIn('- Calendar event "Atlas sync" on 2026-03-10: **created**', text)
        self.assertNotIn("No calendar event was created", text)

    def test_with_action_outcomes_appends_after_the_summary(self):
        self.assertEqual(with_action_outcomes("## Summary\n\n", []).split("\n\n")[0], "## Summary")


class SingleGroundedSummaryTests(ConversationTestCase):
    async def run_meeting(self, *agent_turns, approvals=()):
        conversation_id = self.new_conversation()
        self.llm.agent += list(agent_turns)
        events = await self.send(conversation_id, NOTES, approvals=approvals)
        return events, store.get(conversation_id)

    async def test_one_summary_event_and_one_stored_summary(self):
        events, conversation = await self.run_meeting(
            calls(("format_summary", {"summary": "## Atlas\n- split the demo"})),
            fake_completion("Summary ready."),
        )
        results = [e for e in events if e["type"] == "result"]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["content"].startswith("## Atlas\n- split the demo"))
        self.assertNotIn("Summary ready.", results[0]["content"])   # the final chat reply is not a 2nd summary
        stored = [m for m in conversation.messages if m.kind == "summary"]
        self.assertEqual([m.content for m in stored], [results[0]["content"]])
        # the tool result itself is still recorded
        self.assertEqual([a.tool for a in conversation.runs[0].actions], ["format_summary"])

    async def test_without_format_summary_the_final_text_is_the_single_summary(self):
        events, conversation = await self.run_meeting(
            fake_completion("Plain summary."),
        )
        [result] = [e["content"] for e in events if e["type"] == "result"]
        self.assertTrue(result.startswith("Plain summary."))
        self.assertEqual(len([m for m in conversation.messages if m.kind == "summary"]), 1)

    async def test_a_claim_in_the_prose_is_contradicted_by_the_records(self):
        """The model says "scheduled" and "sent"; nothing was created and the email was cancelled."""
        events, _ = await self.run_meeting(
            calls(("send_email_with_confirmation", email("Alice"))),
            calls(("format_summary", {"summary": "Next meeting scheduled for May 11. Email sent to Alice."})),
            STOP,
            approvals=["C"],
        )
        [summary] = [e["content"] for e in events if e["type"] == "result"]
        outcome = summary.split(HEADING, 1)[1]
        self.assertIn("- Email to Alice: **not sent** (cancelled in the review)", outcome)
        self.assertIn("- No calendar event was created", outcome)
        self.assertNotIn("**sent**", outcome)
        self.assertNotIn("**created**", outcome)

    async def test_failed_email_is_reported_as_not_sent(self):
        events, _ = await self.run_meeting(
            calls(("send_email_with_confirmation", email("Taylor"))),   # not a contact
            calls(("format_summary", {"summary": "Summary."})),
            STOP,
        )
        [summary] = [e["content"] for e in events if e["type"] == "result"]
        self.assertIn("- Email to Taylor: **not sent** (Taylor not found in contacts)", summary)

    async def test_tool_results_carry_the_recorded_status_and_no_secret(self):
        events, conversation = await self.run_meeting(
            calls(("create_calendar_event", {"title": "Team Sync", "date": "2026-05-11", "time": "10:00",
                                             "location": "Zoom"})),
            calls(("send_email_with_confirmation", email("Bob", "absent"))),
            calls(("format_summary", {"summary": "Summary."})),
            STOP,
            approvals=["C"],
        )
        call_ids = [e["call_id"] for e in events if e["type"] == "tool_call"]
        results = {e["tool"]: e for e in events if e["type"] == "tool_result"}
        self.assertEqual([results[t]["call_id"] for t in (
            "create_calendar_event", "send_email_with_confirmation", "format_summary")], call_ids)
        actions = {a.tool: a for a in conversation.runs[0].actions}
        self.assertEqual(results["create_calendar_event"]["action"],
                         {"action_id": actions["create_calendar_event"].action_id,
                          "status": ActionStatus.COMPLETED, "reason": None})
        self.assertEqual(results["send_email_with_confirmation"]["action"]["status"], ActionStatus.CANCELLED)
        self.assertNotIn("ya29.", str(events))            # the fake calendar token never reaches the browser
        self.assertNotIn("ya29.", str(conversation.to_dict()))


class LegacyRunTests(AgentTestCase):
    async def test_legacy_run_emits_one_result(self):
        self.agent.client = fake_openai_client(
            fake_completion(None, [fake_tool_call("c1", "format_summary", {"summary": "S."})], "tool_calls"),
            fake_completion("Here is the summary.", finish_reason="stop"),
        )
        await self.agent.run("notes")
        events = []
        while not self.session.sse_queue.empty():
            events.append(self.session.sse_queue.get_nowait())
        self.assertEqual([e["type"] for e in events].count("result"), 1)
        self.assertEqual(self.agent.results, [e["content"] for e in events if e["type"] == "result"])


if __name__ == "__main__":
    unittest.main()
