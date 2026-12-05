"""
Conversations: multi-turn chat with persistent history and execution records.

Messages go through the real endpoint functions, runner, agent, recorder and
store; only OpenAI (a scripted fake) and the MCP client are replaced. Email
approvals are answered through the real /confirm handler.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from src.api import app as app_module
from src.api.app import MessageRequest
from src.agent.tool_schemas import READ_ONLY_TOOLS
from src.api.common import ConfirmRequest, confirm
from src.conversation import intent as intent_module
from src.conversation.context import conversation_state, history_messages, state_json
from src.conversation.intent import Decision, enforce, looks_like_meeting_notes
from src.conversation.models import ActionStatus, Intent, RunStatus
from src.conversation.prompts import NO_MEETING_YET, WHICH_ACTION
from src.conversation.sanitize import sanitize
from src.conversation.store import store

from tests.helpers import OfflineTestCase, fake_completion, fake_tool_call, reset_conversation_store

NOTES = """Binome team meeting - May 4, 2026
Attendees: Alice. Absent: Bob.
Decision: split the demo in two parts.
Alice: slides by May 7. Bob: docs by May 6.
Next team sync: May 11 at 10:00 on Zoom.
"""
MEETING = {"meeting_title": "Binome team meeting", "meeting_date": "2026-05-04"}


def email(name: str, recipient_type: str = "attendee", body: str = "Hi, here is the summary.") -> dict:
    return {"recipient_name": name, "recipient_type": recipient_type, "subject": "Meeting Summary",
            "body": body, **MEETING}


def calls(*tool_calls):
    return fake_completion(None, [fake_tool_call(f"c{i}-{name}", name, args) for i, (name, args) in
                                  enumerate(tool_calls)], finish_reason="tool_calls")


STOP = fake_completion(None, finish_reason="stop")


def offered(call: dict) -> set[str]:
    return {t["function"]["name"] for t in call.get("tools", [])}


def is_answer(call: dict) -> bool:
    """A follow-up answer: no tools, or only read-only ones (questions never get write tools)."""
    return "response_format" not in call and "max_tokens" not in call and offered(call) <= READ_ONLY_TOOLS


class ScriptedLLM:
    """One fake OpenAI client for every call, routed by the shape of the request."""

    def __init__(self):
        self.intents: list = []   # classifier replies (dict, or an exception to raise)
        self.agent: list = []     # agent-loop completions (requests with tools)
        self.answers: list = []   # plain completions (follow-up answers)
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        # Snapshot the messages: the agent loop keeps appending to the same list after the call.
        self.calls.append({**kwargs, "messages": list(kwargs.get("messages", []))})
        if "response_format" in kwargs:
            item = self.intents.pop(0)
            if isinstance(item, Exception):
                raise item
            return fake_completion(json.dumps(item))
        if "tools" in kwargs and not is_answer(kwargs):
            item = self.agent.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if "max_tokens" in kwargs:   # email revision
            return fake_completion("Revised body.")
        item = self.answers.pop(0)
        return item if not isinstance(item, str) else fake_completion(item)

    def of(self, kind: str) -> list[dict]:
        if kind == "intent":
            return [c for c in self.calls if "response_format" in c]
        if kind == "agent":
            return [c for c in self.calls if "tools" in c and not is_answer(c)]
        return [c for c in self.calls if is_answer(c)]


class ConversationTestCase(OfflineTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.llm = ScriptedLLM()
        self._start(patch("openai.AsyncOpenAI", return_value=self.llm))

        async def mcp(url, tool, args):
            if tool == "send_email":
                return {"status": "sent", "message_id": "m-1", "to": args["to_address"]}
            if tool == "create_calendar_event":
                return {"title": args["title"], "date": args["date"], "time": args["time"], "status": "created",
                        "meet_link": "https://meet.example/abc", "link": "https://calendar.example/" + "x" * 3000,
                        "access_token": "ya29.should-never-be-shown"}
            return {"title": args["title"], "status": "deleted"}

        self.mcp.side_effect = mcp

    def new_conversation(self) -> str:
        return store.create().conversation_id

    async def send(self, conversation_id: str, text: str, approvals=()) -> list[dict]:
        """POST a message and consume its SSE stream, answering email previews in order."""
        approvals = list(approvals)
        response = await app_module.post_message(conversation_id, MessageRequest(content=text))
        events, session_id = [], None
        async for chunk in response.body_iterator:
            event = json.loads(chunk[len("data: "):])
            events.append(event)
            if event["type"] == "session":
                session_id = event["session_id"]
            if event["type"] == "confirm_email":
                answer, feedback = (approvals.pop(0), "") if isinstance(approvals[0], str) else approvals.pop(0)
                await asyncio.sleep(0)
                await confirm(session_id, ConfirmRequest(answer=answer, feedback=feedback))
        self.assertEqual(events[-1], {"type": "done"})
        return events

    async def process_meeting(self, conversation_id: str) -> list[dict]:
        """First message: notes. Alice's email is sent, Bob's cancelled, one event created, summary."""
        self.llm.agent += [
            calls(("send_email_with_confirmation", email("Alice"))),
            calls(("send_email_with_confirmation", email("Bob", "absent"))),
            calls(("create_calendar_event", {"title": "Team Sync", "date": "2026-05-11", "time": "10:00",
                                             "location": "Zoom", "attendees": ["Alice", "Bob"]})),
            calls(("format_summary", {"summary": "SUMMARY: demo split in two; Alice slides; Bob docs."})),
            STOP,
        ]
        return await self.send(conversation_id, NOTES, approvals=["Y", "C"])

    def gmail_and_calendar_calls(self) -> int:
        return self.mcp.await_count


class MeetingThenFollowUpTests(ConversationTestCase):
    async def test_existing_processing_and_approval_still_work_and_are_recorded(self):
        conversation_id = self.new_conversation()
        events = await self.process_meeting(conversation_id)

        self.assertEqual(self.llm.of("intent"), [])   # long first message: meeting notes, no classifier call
        self.assertEqual([e["type"] for e in events].count("confirm_email"), 2)
        [summary] = [e["content"] for e in events if e["type"] == "result"]   # one summary per run
        self.assertTrue(summary.startswith("SUMMARY: demo split in two; Alice slides; Bob docs."))
        self.assertIn("- Email to Bob: **not sent** (cancelled in the review)", summary)

        run = store.get(conversation_id).runs[0]
        self.assertEqual((run.intent, run.status), (Intent.NEW_MEETING, RunStatus.COMPLETED))
        actions = [(a.tool, a.status, a.approval.decision if a.approval else None) for a in run.actions]
        self.assertEqual(actions, [
            ("send_email_with_confirmation", ActionStatus.COMPLETED, "approved"),
            ("send_email_with_confirmation", ActionStatus.CANCELLED, "cancelled"),
            ("create_calendar_event", ActionStatus.COMPLETED, None),
            ("format_summary", ActionStatus.COMPLETED, None),
        ])
        self.assertEqual(run.actions[0].args["recipient_name"], "Alice")   # validated args are kept

    async def test_follow_up_question_is_answered_from_previous_context_without_side_effects(self):
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)
        external_calls = self.gmail_and_calendar_calls()

        self.llm.intents.append({"intent": "question"})
        self.llm.answers.append("No. Bob's email was cancelled by you in the review dialog, so it was not sent.")
        events = await self.send(conversation_id, "Did Bob get the summary email?")

        self.assertEqual([e["type"] for e in events], ["session", "assistant_message", "done"])
        self.assertEqual(events[1]["kind"], "answer")
        self.assertEqual(self.gmail_and_calendar_calls(), external_calls)   # no Gmail / Calendar action

        [answer_call] = self.llm.of("answer")
        self.assertEqual(offered(answer_call), READ_ONLY_TOOLS)   # only read-only tools could be requested
        system = answer_call["messages"][0]["content"]
        state = json.loads(system.split("CONVERSATION STATE (JSON):\n", 1)[1])
        bob = next(a for a in state["actions"] if a["args"].get("recipient_name") == "Bob")
        self.assertEqual((bob["status"], bob["reason"]),
                         ("cancelled", "Cancelled by the user in the review dialog."))
        self.assertIn("Alice: slides by May 7", state["meeting"]["notes"])
        self.assertIn("SUMMARY: demo split", state["meeting"]["summary"])
        # previous turns are part of the request, the notes only by reference
        self.assertIn("[Meeting notes submitted", answer_call["messages"][1]["content"])
        self.assertEqual(answer_call["messages"][-1], {"role": "user", "content": "Did Bob get the summary email?"})

        stored = store.get(conversation_id).messages
        self.assertEqual([(m.role, m.kind) for m in stored],
                         [("user", "text"), ("assistant", "summary"), ("user", "text"), ("assistant", "answer")])

    async def test_skipped_email_is_explained_with_its_recorded_reason(self):
        self.write_memory({"sent_emails": [{"name": "Alice", **MEETING, "status": "sent"}]})
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)   # Alice is skipped: only Bob's preview (cancelled) is shown

        alice = store.get(conversation_id).runs[0].actions[0]
        self.assertEqual(alice.status, ActionStatus.SKIPPED)
        self.assertIn("already_sent", alice.reason)
        self.assertIn("already emailed about this meeting", alice.reason)

        state = conversation_state(store.get(conversation_id))
        self.assertEqual(state["actions"][0]["status"], "skipped")
        self.assertIn("already emailed", state["actions"][0]["reason"])

    async def test_action_request_gets_only_the_requested_tools(self):
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)
        self.mcp.reset_mock()

        self.llm.intents.append({"intent": "action", "actions": ["send_email"], "recipients": ["Bob"]})
        self.llm.agent += [
            calls(("delete_calendar_event", {"title": "Team Sync"})),        # not requested: refused
            calls(("send_email_with_confirmation", email("Bob", "absent"))),  # requested: review → sent
            fake_completion("Sent the summary to Bob.", finish_reason="stop"),
        ]
        events = await self.send(conversation_id, "Please send the summary to Bob after all.", approvals=["Y"])

        self.assertEqual(offered(self.llm.of("agent")[-1]) - READ_ONLY_TOOLS, {"send_email_with_confirmation"})
        self.assertEqual([c.args[1] for c in self.mcp.await_args_list], ["send_email"])   # no deletion
        self.assertEqual(events[-2], {"type": "assistant_message", "kind": "answer", "content": "Sent the summary to Bob."})

        run = store.get(conversation_id).runs[1]
        self.assertEqual(run.intent, Intent.ACTION)
        self.assertEqual([(a.tool, a.status) for a in run.actions], [
            ("delete_calendar_event", ActionStatus.FAILED),
            ("send_email_with_confirmation", ActionStatus.COMPLETED),
        ])
        self.assertIn("not allowed", run.actions[0].reason)
        # The action agent was given the recorded meeting title/date to reuse (dedup).
        self.assertIn('"meeting_title": "Binome team meeting"', self.llm.of("agent")[-1]["messages"][0]["content"])

    async def test_ambiguous_request_gets_a_clarification_question(self):
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)
        external_calls, agent_calls = self.gmail_and_calendar_calls(), len(self.llm.of("agent"))

        self.llm.intents.append({"intent": "unclear", "clarification": "Should I resend Bob's email, or just tell you its status?"})
        events = await self.send(conversation_id, "what about Bob")

        self.assertEqual(events[1], {"type": "assistant_message", "kind": "clarification",
                                     "content": "Should I resend Bob's email, or just tell you its status?"})
        self.assertEqual((self.gmail_and_calendar_calls(), len(self.llm.of("agent"))), (external_calls, agent_calls))
        self.assertEqual(store.get(conversation_id).runs[-1].intent, Intent.UNCLEAR)

    async def test_classifier_failure_fails_closed(self):
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)
        external_calls = self.gmail_and_calendar_calls()

        self.llm.intents.append(RuntimeError("rate limited"))
        events = await self.send(conversation_id, "send it again to everyone")

        self.assertEqual(events[1]["kind"], "clarification")
        self.assertEqual(self.gmail_and_calendar_calls(), external_calls)

    async def test_records_and_history_persist_after_the_stream_and_a_restart(self):
        conversation_id = self.new_conversation()
        await self.process_meeting(conversation_id)

        response = await app_module.get_conversation(conversation_id)
        self.assertFalse(response["busy"])
        self.assertEqual(len(response["runs"][0]["actions"]), 4)

        reset_conversation_store()   # simulates a server restart: only the file remains
        reloaded = store.get(conversation_id)
        self.assertEqual([a.status for a in reloaded.runs[0].actions],
                         ["completed", "cancelled", "completed", "completed"])
        self.assertEqual(reloaded.messages[1].kind, "summary")
        self.assertEqual(reloaded.runs[0].actions[0].approval.decision, "approved")


class IsolationAndLifecycleTests(ConversationTestCase):
    async def test_conversations_are_isolated_and_a_new_chat_starts_fresh(self):
        first = self.new_conversation()
        await self.process_meeting(first)

        second = self.new_conversation()   # "New chat"
        self.assertNotEqual(first, second)
        self.llm.intents.append({"intent": "question"})
        self.llm.answers.append("No meeting has been processed in this chat yet.")
        await self.send(second, "Who was absent?")

        [answer_call] = self.llm.of("answer")
        prompt = json.dumps(answer_call["messages"])
        self.assertNotIn("Alice", prompt)
        self.assertNotIn("Binome team meeting", prompt)
        self.assertEqual(conversation_state(store.get(second)), {
            "meeting": None, "actions": [],
            "runs": [{"run_id": store.get(second).runs[0].run_id, "intent": "question",
                      "status": "completed", "error": None}],
        })

    async def test_overlapping_message_in_one_conversation_is_refused_but_others_run(self):
        busy, other = self.new_conversation(), self.new_conversation()
        self.llm.agent.append(calls(("send_email_with_confirmation", email("Alice"))))
        response = await app_module.post_message(busy, MessageRequest(content=NOTES))
        stream = response.body_iterator
        async for chunk in stream:   # wait until the run is waiting for the email review
            if '"confirm_email"' in chunk:
                break

        with self.assertRaises(HTTPException) as ctx:
            await app_module.post_message(busy, MessageRequest(content="And Bob?"))
        self.assertEqual(ctx.exception.status_code, 409)

        self.llm.intents.append({"intent": "question"})
        self.llm.answers.append("Nothing processed yet.")
        await self.send(other, "Anything new?")   # another conversation is not blocked

        await stream.aclose()   # the user closes the tab
        await asyncio.sleep(0.05)
        self.assertFalse(store.is_busy(busy))

    async def test_interrupted_run_is_recorded_accurately_and_the_chat_can_continue(self):
        conversation_id = self.new_conversation()
        self.llm.agent.append(calls(("send_email_with_confirmation", email("Alice"))))
        response = await app_module.post_message(conversation_id, MessageRequest(content=NOTES))
        stream = response.body_iterator
        async for chunk in stream:
            if '"confirm_email"' in chunk:
                break
        await stream.aclose()
        await asyncio.sleep(0.05)

        run = store.get(conversation_id).runs[0]
        self.assertEqual(run.status, RunStatus.INTERRUPTED)
        self.assertEqual(run.actions[0].status, ActionStatus.CANCELLED)
        self.assertIn("interrupted before the user answered", run.actions[0].reason)
        self.mcp.assert_not_awaited()

        self.llm.intents.append({"intent": "question"})
        self.llm.answers.append("Alice's email was not sent: the run was interrupted before you approved it.")
        await self.send(conversation_id, "Was Alice emailed?")
        state = conversation_state(store.get(conversation_id))
        self.assertEqual(state["runs"][0]["status"], "interrupted")

    async def test_failed_run_is_recorded_with_its_error(self):
        conversation_id = self.new_conversation()
        self.llm.agent.append(RuntimeError("OpenAI unavailable"))
        events = await self.send(conversation_id, NOTES)

        self.assertEqual([e["type"] for e in events[-2:]], ["error", "done"])
        run = store.get(conversation_id).runs[0]
        self.assertEqual((run.status, run.error), (RunStatus.FAILED, "OpenAI unavailable"))
        self.assertEqual(store.get(conversation_id).messages[-1].kind, "error")
        self.assertFalse(store.is_busy(conversation_id))

    async def test_budget_exceeded_is_a_failed_run(self):
        conversation_id = self.new_conversation()
        with patch("src.config.AGENT_MAX_ITERATIONS", 2):
            self.llm.agent += [calls(("format_summary", {"summary": "s"}))] * 2
            events = await self.send(conversation_id, NOTES)
        self.assertEqual(events[-2]["code"], "max_iterations")
        self.assertEqual(store.get(conversation_id).runs[0].status, RunStatus.FAILED)

    async def test_run_left_running_by_a_server_stop_is_marked_interrupted(self):
        conversation_id = self.new_conversation()
        conversation = store.get(conversation_id)
        run = store.begin_run(conversation, NOTES)
        run.intent = Intent.NEW_MEETING
        from src.conversation.recorder import RunRecorder
        recorder = RunRecorder(run)
        waiting = recorder.start("send_email_with_confirmation", email("Alice"))
        recorder.awaiting_approval(waiting)
        sending = recorder.start("send_email_with_confirmation", email("Bob"))
        recorder.decided(sending, "approved")
        store.save(conversation)

        reset_conversation_store()   # the server stopped mid-run
        recovered = store.get(conversation_id).runs[0]

        self.assertEqual(recovered.status, RunStatus.INTERRUPTED)
        self.assertEqual([a.status for a in recovered.actions], [ActionStatus.CANCELLED, ActionStatus.UNKNOWN_OUTCOME])
        self.assertFalse(store.is_busy(conversation_id))

    async def test_validation_errors(self):
        conversation_id = self.new_conversation()
        for target, text, status in [(conversation_id, "  ", 400), ("0" * 32, "hi", 404), ("../../etc", "hi", 404)]:
            with self.subTest(target=target), self.assertRaises(HTTPException) as ctx:
                await app_module.post_message(target, MessageRequest(content=text))
            self.assertEqual(ctx.exception.status_code, status)

    async def test_legacy_run_endpoint_keeps_working_and_creates_a_conversation(self):
        self.llm.agent += [calls(("format_summary", {"summary": "S"})), STOP]
        response = await app_module.run_agent(app_module.RunRequest(meeting_notes="short notes"))
        events = [json.loads(c[len("data: "):]) async for c in response.body_iterator]

        self.assertEqual([e["type"] for e in events], ["session", "tool_call", "tool_result", "result", "done"])
        self.assertEqual(self.llm.of("intent"), [])   # /run is meeting notes by contract
        conversation = store.get(events[0]["conversation_id"])
        self.assertEqual(conversation.runs[0].intent, Intent.NEW_MEETING)


class ContextBudgetTests(ConversationTestCase):
    async def test_large_responses_and_secrets_stay_out_of_the_context(self):
        conversation_id = self.new_conversation()
        long_body = "Hello Alice. " + "Details. " * 400
        self.llm.agent += [
            calls(("create_calendar_event", {"title": "Team Sync", "date": "2026-05-11", "time": "10:00",
                                             "location": "Zoom", "attendees": []})),
            calls(("send_email_with_confirmation", email("Alice", body=long_body))),
            STOP,
        ]
        await self.send(conversation_id, NOTES + "x" * 9000, approvals=["Y"])

        state = state_json(store.get(conversation_id))
        self.assertNotIn("calendar.example", state)   # raw service fields are not kept
        self.assertNotIn("ya29.", state)              # nor secret-looking values
        self.assertIn("https://meet.example/abc", state)
        self.assertLess(len(state), 12000)            # long notes and email body are cut
        self.assertIn("more characters omitted", state)

        stored = store.get(conversation_id).runs[0].actions[0].result
        self.assertNotIn("access_token", stored)

    def test_sanitize_redacts_secret_keys_and_values(self):
        cleaned = sanitize({"refresh_token": "1//abc", "note": "key sk-abcdefghijklmnop and Bearer xyz.123",
                            "nested": [{"client_secret": "GOCSPX-zzz"}]})
        self.assertEqual(cleaned["refresh_token"], "[redacted]")
        self.assertEqual(cleaned["note"], "key [redacted] and [redacted]")
        self.assertEqual(cleaned["nested"][0]["client_secret"], "[redacted]")

    def test_history_keeps_only_recent_turns(self):
        conversation = store.create()
        for i in range(30):
            run = store.begin_run(conversation, f"question {i}")
            store.end_run(conversation, run, RunStatus.COMPLETED)
        history = history_messages(conversation, current_run_id="none")
        self.assertEqual(len(history), 10)
        self.assertEqual(history[-1]["content"], "question 29")


class IntentRuleTests(unittest.TestCase):
    def test_enforcement(self):
        cases = [
            ({"intent": "question"}, True, Decision(Intent.QUESTION, READ_ONLY_TOOLS)),
            ({"intent": "action", "actions": ["send_email", "launch_rocket"], "recipients": ["Bob"]}, True,
             Decision(Intent.ACTION, frozenset({"send_email_with_confirmation"}) | READ_ONLY_TOOLS,
                      email_recipients=frozenset({"Bob"}))),
            ({"intent": "action", "actions": ["create_calendar_event"]}, True,
             Decision(Intent.ACTION, frozenset({"create_calendar_event"}) | READ_ONLY_TOOLS)),
            ({"intent": "action", "actions": []}, True, Decision(Intent.UNCLEAR, clarification=WHICH_ACTION)),
            ({"intent": "action", "actions": ["send_email"]}, False, Decision(Intent.UNCLEAR, clarification=NO_MEETING_YET)),
            ({"intent": "do-anything"}, True, intent_module.unclear(intent_module.DEFAULT_CLARIFICATION)),
            ("not a dict", True, intent_module.unclear(intent_module.DEFAULT_CLARIFICATION)),
        ]
        for data, has_meeting, expected in cases:
            with self.subTest(data=data, has_meeting=has_meeting):
                self.assertEqual(enforce(data, has_meeting), expected)

        self.assertEqual(enforce({"intent": "new_meeting"}, True).tools, intent_module.MEETING_TOOLS)

    def test_meeting_notes_heuristic_for_a_first_message(self):
        self.assertTrue(looks_like_meeting_notes(NOTES))
        self.assertTrue(looks_like_meeting_notes("x" * 200))
        self.assertFalse(looks_like_meeting_notes("What was decided?"))


if __name__ == "__main__":
    unittest.main()
