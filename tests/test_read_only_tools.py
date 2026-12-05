"""
Read-only tools and tool permissions.

- `list_contacts` / `lookup_contact` have no side effect (no MCP call, no memory write);
- informational questions only ever get read-only tools: a write tool is neither
  offered nor executed, even if the model asks for it;
- every tool is classified (read / write / internal), so a new tool cannot be added
  without deciding which requests may use it.

Fictional data only; OpenAI and MCP are fakes.
"""

import asyncio
import unittest

from src.agent.meeting_agent import MeetingAgent
from src.agent.tool_args import TOOL_ARGS
from src.agent.tool_schemas import INTERNAL, READ, READ_ONLY_TOOLS, TOOL_EFFECTS, TOOLS, WRITE, WRITE_TOOLS
from src.conversation.intent import enforce
from src.conversation.models import ActionStatus
from src.conversation.store import store

from tests.helpers import fake_completion, fake_tool_call
from tests.test_agent import AgentTestCase
from tests.test_conversation import NOTES, ConversationTestCase, calls, offered

CONTACTS = {"Casey Martin": "casey.martin@example.com", "Robin": "robin@example.com"}


class ToolClassificationTests(unittest.TestCase):
    def test_every_tool_has_an_effect_schema_and_argument_model(self):
        names = {t["function"]["name"] for t in TOOLS}
        self.assertEqual(names, set(TOOL_EFFECTS))
        self.assertEqual(names, set(TOOL_ARGS))
        self.assertEqual(set(TOOL_EFFECTS.values()), {READ, WRITE, INTERNAL})

    def test_read_and_write_sets(self):
        self.assertEqual(READ_ONLY_TOOLS, {"list_contacts", "lookup_contact"})
        self.assertEqual(WRITE_TOOLS, {"send_email_with_confirmation", "create_calendar_event",
                                       "delete_calendar_event"})
        self.assertFalse(READ_ONLY_TOOLS & WRITE_TOOLS)

    def test_permission_matrix(self):
        """Which tools each kind of request may use (decided in code, not by the model)."""
        question = enforce({"intent": "question", "actions": ["send_email", "create_calendar_event",
                                                             "delete_calendar_event"]}, True)
        self.assertEqual(question.tools, READ_ONLY_TOOLS)

        action = enforce({"intent": "action", "actions": ["create_calendar_event"]}, True)
        self.assertEqual(action.tools & WRITE_TOOLS, {"create_calendar_event"})
        self.assertLessEqual(READ_ONLY_TOOLS, action.tools)

        unclear = enforce({"intent": "unclear", "actions": ["send_email"]}, True)
        self.assertFalse(unclear.tools & WRITE_TOOLS)


class ReadOnlyToolTests(AgentTestCase):
    contacts = CONTACTS

    async def test_list_contacts_returns_names_only_without_side_effects(self):
        result = await self.agent._execute("list_contacts", {})
        self.assertEqual(result, {"status": "ok", "count": 2, "contacts": ["Casey Martin", "Robin"]})
        self.assertNotIn("@", str(result))           # addresses are not listed
        self.mcp.assert_not_awaited()
        self.assertFalse(self.memory_path.exists())  # nothing written

    async def test_lookup_contact_found_ambiguous_and_missing(self):
        self.assertEqual(await self.agent._execute("lookup_contact", {"name": "  robin "}), {
            "status": "found", "query": "robin", "name": "Robin", "email": "robin@example.com"})
        self.contacts_path.write_text('{"Casey Martin": "a@example.com", "Casey Lee": "b@example.com"}')
        self.assertEqual(await self.agent._execute("lookup_contact", {"name": "casey"}), {
            "status": "ambiguous", "query": "casey", "candidates": ["Casey Lee", "Casey Martin"]})
        self.assertEqual(await self.agent._execute("lookup_contact", {"name": "Taylor"}),
                         {"status": "not_found", "query": "Taylor"})
        self.mcp.assert_not_awaited()

    async def test_a_read_only_agent_refuses_every_write_tool(self):
        agent = MeetingAgent(session_id=self.session.session_id, allowed_tools=READ_ONLY_TOOLS)
        attempts = {
            "send_email_with_confirmation": {"recipient_name": "Robin", "recipient_type": "attendee",
                                             "subject": "s", "body": "b", "meeting_title": "Atlas",
                                             "meeting_date": "2026-03-03"},
            "create_calendar_event": {"title": "Atlas", "date": "2026-03-10", "time": "10:00", "location": "Zoom"},
            "delete_calendar_event": {"title": "Atlas"},
        }
        for tool, args in attempts.items():
            with self.subTest(tool=tool):
                # bounded: if the check were missing, the email would wait for a review forever
                result = await asyncio.wait_for(agent._execute(tool, args), timeout=2)
                self.assertEqual(result["status"], "not_allowed")
        self.mcp.assert_not_awaited()
        self.assertTrue(self.session.sse_queue.empty())   # no email preview either


class InformationalQuestionTests(ConversationTestCase):
    contacts = CONTACTS

    async def asked(self, question: str, *model_turns) -> tuple[list[dict], list]:
        conversation_id = self.new_conversation()
        self.llm.agent += [calls(("format_summary", {"summary": "SUMMARY"})), fake_completion("Done.")]
        await self.send(conversation_id, NOTES)
        before = self.mcp.await_count
        self.llm.intents.append({"intent": "question", "actions": [], "reason": "asks about contacts"})
        self.llm.answers += list(model_turns)
        events = await self.send(conversation_id, question)
        self.assertEqual(self.mcp.await_count, before)   # no email, no calendar call
        return events, store.get(conversation_id).runs[-1].actions

    async def test_listing_contacts_uses_the_read_only_tool(self):
        events, actions = await self.asked(
            "Which contacts do I have?",
            calls(("list_contacts", {})),
            fake_completion("You have **2** contacts: Casey Martin and Robin."),
        )
        self.assertEqual([(a.tool, a.status) for a in actions], [("list_contacts", ActionStatus.COMPLETED)])
        [answer] = [e for e in events if e["type"] == "assistant_message"]
        self.assertIn("Casey Martin", answer["content"])
        self.assertEqual(offered(self.llm.of("answer")[-1]), READ_ONLY_TOOLS)

    async def test_a_question_cannot_send_create_or_delete_even_if_the_model_tries(self):
        events, actions = await self.asked(
            "Did the reminder to Robin go out?",
            calls(("send_email_with_confirmation", {"recipient_name": "Robin", "recipient_type": "attendee",
                                                    "subject": "s", "body": "b", "meeting_title": "Atlas",
                                                    "meeting_date": "2026-03-03"}),
                  ("create_calendar_event", {"title": "Atlas", "date": "2026-03-10", "time": "10:00",
                                             "location": "Zoom"}),
                  ("delete_calendar_event", {"title": "Atlas"})),
            fake_completion("No reminder was sent to Robin."),
        )
        self.assertEqual({(a.tool, a.status) for a in actions}, {
            ("send_email_with_confirmation", ActionStatus.FAILED),
            ("create_calendar_event", ActionStatus.FAILED),
            ("delete_calendar_event", ActionStatus.FAILED),
        })
        self.assertTrue(all("not allowed" in (a.reason or "") for a in actions))
        self.assertNotIn("confirm_email", [e["type"] for e in events])
        for call in self.llm.of("answer"):
            self.assertFalse(offered(call) & WRITE_TOOLS)


if __name__ == "__main__":
    unittest.main()
