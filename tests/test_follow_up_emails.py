"""
Intentional follow-up emails (reminders, corrections, resends) vs accidental duplicates.

Regression for a reported conversation: after "The email to <person> was skipped because
they were already emailed", the request "Yeah but now I want to send another email to remind
him" was skipped again by the ledger, with no way for the user to send it.

All data is fictional; Gmail and OpenAI are fakes. Approvals go through the real /confirm handler.
"""

import asyncio
import json
from unittest.mock import patch

from fastapi import HTTPException

from src.agent.meeting_agent import EmailPolicy, MeetingAgent
from src.agent.tool_schemas import READ_ONLY_TOOLS, WRITE_TOOLS
from src.api import app as app_module
from src.api.app import MessageRequest
from src.api.common import ConfirmRequest, confirm
from src.conversation.context import conversation_state
from src.conversation.intent import enforce
from src.conversation.models import ActionStatus, Intent
from src.conversation.prompts import ANSWER_PROMPT, WHICH_RECIPIENT
from src.conversation.store import store
from src.services import email_ledger
from src.session import UISession, sessions

from tests.helpers import OfflineTestCase, fake_completion, fake_openai_client, fake_tool_call
from tests.test_conversation import ConversationTestCase

CONTACTS = {"Casey Martin": "casey@example.com", "Jordan Lee": "jordan@example.com"}
MEETING = {"meeting_title": "Atlas Release Planning", "meeting_date": "2026-03-03"}
ORIGINAL = {
    "email_id": "e-original", "name": "Casey Martin", **MEETING, "status": "sent", "kind": "initial",
    "subject": "Summary — Atlas Release Planning", "to": "casey@example.com",
    "message_id": "gmail-1", "recorded_at": "2026-03-03T15:00:00+00:00",
}
FOLLOW_UP = EmailPolicy(recipients=frozenset({"Casey Martin"}), follow_ups=True, another_requested=True)


def send_args(**overrides) -> dict:
    return {"recipient_name": "Casey Martin", "recipient_type": "attendee",
            "subject": "Reminder: login timeout fix due March 4",
            "body": "Hi Casey, a quick reminder about the login timeout fix due March 4.", **MEETING, **overrides}


async def next_event(session: UISession, event_type: str) -> dict:
    while True:
        event = await asyncio.wait_for(session.sse_queue.get(), timeout=1)
        if event["type"] == event_type:
            return event


class FollowUpTestCase(OfflineTestCase):
    contacts = CONTACTS

    def setUp(self) -> None:
        super().setUp()
        self.mcp.return_value = {"status": "sent", "message_id": "gmail-2"}
        self.addCleanup(email_ledger._in_flight.clear)
        self.session = self.new_session("follow-up-session")

    def new_session(self, session_id: str) -> UISession:
        session = UISession(session_id=session_id)
        sessions[session_id] = session
        self.addCleanup(sessions.pop, session_id, None)
        return session

    def agent(self, policy: EmailPolicy | None = None, session: UISession | None = None) -> MeetingAgent:
        return MeetingAgent(session_id=(session or self.session).session_id, email_policy=policy)

    def ledger(self) -> list[dict]:
        return self.read_memory()["sent_emails"] if self.memory_path.exists() else []

    def gmail_calls(self) -> int:
        return sum(call.args[1] == "send_email" for call in self.mcp.await_args_list)

    async def no_preview(self, agent: MeetingAgent, args: dict) -> dict:
        """Run a send that must end WITHOUT a preview (a preview would wait for an answer: fail fast)."""
        return await asyncio.wait_for(agent._execute("send_email_with_confirmation", args), timeout=2)

    async def answer(self, preview: dict, answer: str, feedback: str = "", resend_confirmed: bool | None = None,
                     approval_id: str | None = "from-preview", session: UISession | None = None) -> None:
        """Answer a preview through the real /confirm handler, like the browser does."""
        approval_id = preview["approval_id"] if approval_id == "from-preview" else approval_id
        if resend_confirmed is None:
            resend_confirmed = answer == "Y" and "resend" in preview
        await asyncio.sleep(0)
        await confirm((session or self.session).session_id, ConfirmRequest(
            answer=answer, feedback=feedback, approval_id=approval_id, resend_confirmed=resend_confirmed))


class AccidentalDuplicateTests(FollowUpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_memory({"sent_emails": [dict(ORIGINAL)]})

    async def test_reprocessing_the_same_meeting_blocks_the_duplicate_even_if_the_llm_calls_it_a_reminder(self):
        # Meeting-notes runs have the default policy: no follow-ups, whatever email_kind the model picks.
        for kind in ("initial", "reminder", "resend"):
            with self.subTest(email_kind=kind):
                result = await self.no_preview(self.agent(), send_args(email_kind=kind))
                self.assertEqual((result["status"], result["reason"]), ("skipped", "already_sent"))
                self.assertTrue(result["detail"].startswith("Nothing was sent now."))
                self.assertEqual(result["previous"], {"sent_at": "2026-03-03T15:00:00+00:00", "kind": "initial",
                                                      "subject": "Summary — Atlas Release Planning",
                                                      "to": "casey@example.com"})
                self.assertIn("ask for it explicitly", result["hint"])
        self.assertTrue(self.session.sse_queue.empty())   # no preview was ever shown
        self.assertEqual((self.gmail_calls(), self.ledger()), (0, [ORIGINAL]))

    async def test_follow_up_run_without_an_explicit_request_still_skips_a_plain_resend(self):
        # "Send the summary to Casey" when it was already sent: not a request for ANOTHER email.
        policy = EmailPolicy(recipients=frozenset({"Casey Martin"}), follow_ups=True, another_requested=False)
        result = await self.no_preview(self.agent(policy), send_args())
        self.assertEqual((result["status"], result["reason"]), ("skipped", "already_sent"))
        self.assertNotIn("hint", result)
        self.assertEqual(self.gmail_calls(), 0)


class ResendApprovalTests(FollowUpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_memory({"sent_emails": [dict(ORIGINAL)]})
        # Revisions call the LLM: a fixed reply instead.
        self._start(patch("openai.AsyncOpenAI", return_value=fake_openai_client(*[fake_completion("Revised body.")] * 5)))

    async def start(self, policy=FOLLOW_UP, **overrides):
        task = asyncio.create_task(self.agent(policy)._execute("send_email_with_confirmation",
                                                               send_args(**overrides)))
        return task, await next_event(self.session, "confirm_email")

    async def test_explicit_reminder_shows_the_previous_email_and_sends_after_explicit_confirmation(self):
        task, preview = await self.start(email_kind="reminder")

        self.assertEqual(preview["resend"], {
            "previous": {"sent_at": "2026-03-03T15:00:00+00:00", "kind": "initial",
                         "subject": "Summary — Atlas Release Planning", "to": "casey@example.com"},
            "previous_count": 1, "email_kind": "reminder"})
        self.assertEqual(preview["subject"], "Reminder: login timeout fix due March 4")
        self.assertTrue(preview["approval_id"])

        await self.answer(preview, "Y")
        result = await task
        self.assertEqual((result["status"], result["email_kind"], result["resend"]), ("sent", "reminder", True))
        self.assertEqual(self.gmail_calls(), 1)

    async def test_the_agent_may_propose_a_follow_up_but_cannot_send_it_without_the_user(self):
        # The classifier did not flag "another email", but the agent proposes a reminder:
        # allowed only as a proposal, behind the same explicit resend approval.
        policy = EmailPolicy(recipients=frozenset({"Casey Martin"}), follow_ups=True, another_requested=False)
        task, preview = await self.start(policy, email_kind="reminder")
        self.assertIn("resend", preview)
        await self.answer(preview, "C")
        self.assertEqual((await task)["status"], "cancelled_by_user")
        self.assertEqual(self.gmail_calls(), 0)

    async def test_plain_send_without_resend_confirmation_is_refused_by_the_backend(self):
        task, preview = await self.start()

        with self.assertRaises(HTTPException) as refused:     # e.g. an older client, or a replayed request
            await self.answer(preview, "Y", resend_confirmed=False)
        self.assertEqual(refused.exception.status_code, 409)
        with self.assertRaises(HTTPException):                # confirmation without this preview's id
            await self.answer(preview, "Y", approval_id=None, resend_confirmed=True)

        # Even if the waiting future is resolved directly, a plain "Y" does not send: the preview is shown again.
        self.session.confirm_future.set_result({"answer": "Y"})
        again = await next_event(self.session, "confirm_email")
        self.assertNotEqual(again["approval_id"], preview["approval_id"])
        self.assertEqual(self.gmail_calls(), 0)

        await self.answer(again, "C")
        await task
        self.assertEqual((self.gmail_calls(), self.ledger()), (0, [ORIGINAL]))

    async def test_an_answer_for_another_preview_is_refused_for_ordinary_emails_too(self):
        self.write_memory({"sent_emails": []})
        task = asyncio.create_task(self.agent()._execute("send_email_with_confirmation", send_args()))
        first = await next_event(self.session, "confirm_email")
        await self.answer(first, "N", feedback="shorter")
        revised = await next_event(self.session, "confirm_email")
        self.assertNotIn("resend", revised)

        for answer in ("Y", "C", "N"):   # a delayed answer to the first preview must not act on the revised one
            with self.subTest(answer=answer), self.assertRaises(HTTPException) as stale:
                await self.answer(revised, answer, feedback="x", approval_id=first["approval_id"])
            self.assertEqual(stale.exception.status_code, 409)
        self.assertEqual(self.gmail_calls(), 0)

        await self.answer(revised, "Y")
        self.assertEqual((await task)["status"], "sent")

    async def test_cancelling_a_resend_sends_nothing_and_records_the_cancellation(self):
        task, preview = await self.start(email_kind="reminder")
        await self.answer(preview, "C")
        self.assertEqual(await task, {"status": "cancelled_by_user", "name": "Casey Martin", "email_kind": "reminder"})
        self.assertEqual((self.gmail_calls(), self.ledger()), (0, [ORIGINAL]))

    async def test_revising_keeps_the_resend_requirement_and_an_approval_cannot_be_reused(self):
        task, preview = await self.start(email_kind="correction")
        await self.answer(preview, "N", feedback="mention the new date")

        revised = await next_event(self.session, "confirm_email")
        self.assertEqual(revised["body"], "Revised body.")
        self.assertEqual(revised["resend"]["email_kind"], "correction")   # still a resend after revision
        self.assertNotEqual(revised["approval_id"], preview["approval_id"])

        with self.assertRaises(HTTPException) as stale:   # the first preview's approval does not apply
            await self.answer(revised, "Y", approval_id=preview["approval_id"], resend_confirmed=True)
        self.assertEqual(stale.exception.status_code, 409)
        with self.assertRaises(HTTPException):            # nor does a plain send
            await self.answer(revised, "Y", resend_confirmed=False)
        self.assertEqual(self.gmail_calls(), 0)

        await self.answer(revised, "Y")
        self.assertEqual((await task)["status"], "sent")
        self.assertEqual(self.mcp.await_args.args[2]["body"], "Revised body.")
        with self.assertRaises(HTTPException):            # and an approval cannot be used twice
            await self.answer(revised, "Y")
        self.assertEqual(self.gmail_calls(), 1)


class LedgerIntegrityTests(FollowUpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_memory({"sent_emails": [dict(ORIGINAL)], "decisions": ["kept"]})

    async def resend(self, kind: str, message_id: str) -> dict:
        self.mcp.return_value = {"status": "sent", "message_id": message_id}
        task = asyncio.create_task(self.agent(FOLLOW_UP)._execute(
            "send_email_with_confirmation", send_args(email_kind=kind)))
        await self.answer(await next_event(self.session, "confirm_email"), "Y")
        return await task

    async def test_each_intentional_email_is_a_separate_entry_linked_to_the_previous_one(self):
        await self.resend("reminder", "gmail-2")
        await self.resend("follow_up", "gmail-3")

        original, reminder, follow_up = self.ledger()
        self.assertEqual(original, ORIGINAL)                                  # never overwritten
        self.assertEqual((reminder["kind"], reminder["status"], reminder["message_id"]), ("reminder", "sent", "gmail-2"))
        self.assertEqual(reminder["follows"], {"email_id": "e-original", "message_id": "gmail-1",
                                               "recorded_at": "2026-03-03T15:00:00+00:00"})
        self.assertEqual((follow_up["kind"], follow_up["follows"]["email_id"]), ("follow_up", reminder["email_id"]))
        self.assertEqual(len({original["email_id"], reminder["email_id"], follow_up["email_id"]}), 3)
        for entry in (reminder, follow_up):
            self.assertEqual((entry["name"], entry["meeting_title"], entry["meeting_date"]),
                             ("Casey Martin", *MEETING.values()))
        self.assertEqual(self.read_memory()["decisions"], ["kept"])          # atomic re-read, nothing lost

        # Reprocessing the meeting afterwards is still blocked as an accidental duplicate.
        again = await self.no_preview(self.agent(), send_args())
        self.assertEqual((again["reason"], again["previous"]["kind"]), ("already_sent", "follow_up"))

    async def test_an_initial_send_records_its_kind_and_id(self):
        self.write_memory({"sent_emails": []})
        task = asyncio.create_task(self.agent()._execute("send_email_with_confirmation", send_args()))
        preview = await next_event(self.session, "confirm_email")
        self.assertNotIn("resend", preview)                      # first email: the usual review
        await self.answer(preview, "Y")
        await task
        [entry] = self.ledger()
        self.assertEqual((entry["kind"], entry["status"]), ("initial", "sent"))
        self.assertNotIn("follows", entry)

    async def test_concurrent_reminders_cannot_both_be_sent(self):
        other = self.new_session("other-tab")
        first = asyncio.create_task(self.agent(FOLLOW_UP)._execute("send_email_with_confirmation",
                                                                   send_args(email_kind="reminder")))
        preview = await next_event(self.session, "confirm_email")    # under review in tab 1

        second = await self.no_preview(self.agent(FOLLOW_UP, other), send_args(email_kind="reminder"))
        self.assertEqual((second["status"], second["reason"]), ("skipped", "in_progress"))
        self.assertTrue(other.sse_queue.empty())

        await self.answer(preview, "Y")
        await first
        self.assertEqual((self.gmail_calls(), len(self.ledger())), (1, 2))
        self.assertEqual(email_ledger._in_flight, [])

    async def test_unknown_outcome_is_never_bypassed_by_a_follow_up_request(self):
        self.write_memory({"sent_emails": [dict(ORIGINAL), {**ORIGINAL, "email_id": "e-2", "status": "unknown",
                                                              "kind": "reminder", "error": "connection lost"}]})
        result = await self.no_preview(self.agent(FOLLOW_UP), send_args(email_kind="resend"))
        self.assertEqual((result["status"], result["reason"]), ("skipped", "outcome_unknown"))
        self.assertIn("Sent", result["detail"])
        self.assertTrue(self.session.sse_queue.empty())
        self.assertEqual(self.gmail_calls(), 0)

    async def test_a_reminder_with_a_lost_connection_is_recorded_as_unknown_and_blocks_the_next_one(self):
        self.mcp.side_effect = ConnectionResetError("connection lost")
        task = asyncio.create_task(self.agent(FOLLOW_UP)._execute("send_email_with_confirmation",
                                                                  send_args(email_kind="reminder")))
        await self.answer(await next_event(self.session, "confirm_email"), "Y")
        self.assertEqual((await task)["status"], "unknown_outcome")
        self.assertEqual((self.ledger()[-1]["status"], self.ledger()[-1]["kind"]), ("unknown", "reminder"))

        retry = await self.no_preview(self.agent(FOLLOW_UP), send_args(email_kind="reminder"))
        self.assertEqual(retry["reason"], "outcome_unknown")    # no automatic retry
        self.assertEqual(self.gmail_calls(), 1)

    async def test_the_agent_cannot_email_someone_the_request_is_not_about(self):
        result = await self.no_preview(self.agent(FOLLOW_UP), send_args(recipient_name="Jordan Lee", email_kind="reminder"))
        self.assertEqual(result["status"], "not_allowed")
        self.assertIn("Nothing was sent", result["detail"])
        self.assertTrue(self.session.sse_queue.empty())
        self.assertEqual(self.gmail_calls(), 0)


# ── Through the conversation: intent, context, SSE, records ──────────────────

NOTES = """Atlas Release Planning — March 3, 2026
Attendees: Casey Martin (engineering), Jordan Lee (design)
Decision: ship the onboarding flow in two phases.
Casey: fix the login timeout bug by March 4. Jordan: final mock-ups by March 5.
Next meeting: March 10 at 10:00 on Zoom.
"""


def calls(*tool_calls):
    return fake_completion(None, [fake_tool_call(f"c{i}", name, args) for i, (name, args) in enumerate(tool_calls)],
                           finish_reason="tool_calls")


class ConversationFollowUpTests(ConversationTestCase):
    contacts = CONTACTS

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(email_ledger._in_flight.clear)

    async def send(self, conversation_id: str, text: str, approvals=()) -> list[dict]:
        """Like the browser: answer each preview with its approval_id (and "send again" for resends)."""
        approvals = list(approvals)
        response = await app_module.post_message(conversation_id, MessageRequest(content=text))
        events, session_id = [], None
        async for chunk in response.body_iterator:
            event = json.loads(chunk[len("data: "):])
            events.append(event)
            if event["type"] == "session":
                session_id = event["session_id"]
            if event["type"] == "confirm_email":
                answer = approvals.pop(0)
                await asyncio.sleep(0)
                await confirm(session_id, ConfirmRequest(answer=answer, approval_id=event["approval_id"],
                                                         resend_confirmed=answer == "Y" and "resend" in event))
        self.assertEqual(events[-1], {"type": "done"})
        return events

    def ledger(self) -> list[dict]:
        return self.read_memory()["sent_emails"]

    def gmail_calls(self) -> int:
        return sum(call.args[1] == "send_email" for call in self.mcp.await_args_list)

    async def meeting_with_casey_emailed(self) -> str:
        conversation_id = store.create().conversation_id
        self.llm.agent += [
            calls(("send_email_with_confirmation", send_args(subject="Summary — Atlas Release Planning",
                                                             body="Hi Casey, here is the summary."))),
            calls(("format_summary", {"summary": "SUMMARY: two-phase onboarding; Casey: login fix by March 4."})),
            fake_completion(None, finish_reason="stop"),
        ]
        await self.send(conversation_id, NOTES, approvals=["Y"])
        return conversation_id

    async def test_regression_reported_conversation_another_reminder_is_reviewed_then_sent(self):
        conversation_id = await self.meeting_with_casey_emailed()
        self.assertEqual(self.gmail_calls(), 1)

        # 1) Reprocessing-style request without asking for ANOTHER email: still an accidental duplicate.
        self.llm.intents.append({"intent": "action", "actions": ["send_email"], "recipients": ["Casey Martin"],
                                 "another_email": False})
        self.llm.agent += [calls(("send_email_with_confirmation", send_args())),
                           fake_completion("Nothing was sent: Casey was already emailed on March 3.",
                                           finish_reason="stop")]
        events = await self.send(conversation_id, "send the summary to Casey")
        self.assertNotIn("confirm_email", [e["type"] for e in events])
        self.assertEqual(self.gmail_calls(), 1)

        # 2) The reported message: explicitly another email, "him" resolved by the classifier.
        self.llm.intents.append({"intent": "action", "actions": ["send_email"], "recipients": ["Casey Martin"],
                                 "another_email": True})
        self.llm.agent += [calls(("send_email_with_confirmation", send_args(email_kind="reminder"))),
                           fake_completion("Sent Casey a reminder about the login timeout fix.", finish_reason="stop")]
        events = await self.send(conversation_id, "Yeah but now I want to send another email to remind him.",
                                 approvals=["Y"])

        [preview] = [e for e in events if e["type"] == "confirm_email"]
        self.assertEqual(preview["resend"]["previous"]["subject"], "Summary — Atlas Release Planning")
        self.assertEqual(preview["resend"]["email_kind"], "reminder")
        self.assertEqual(self.gmail_calls(), 2)
        self.assertEqual([(e["kind"], e["status"]) for e in self.ledger()], [("initial", "sent"), ("reminder", "sent")])
        self.assertEqual(events[-2]["kind"], "answer")

        # The classifier saw the earlier turns and the chat's email records, to resolve "him".
        classifier = self.llm.of("intent")[-1]["messages"]
        self.assertIn('"recipient": "Casey Martin"', classifier[0]["content"])
        self.assertIn("send the summary to Casey", [m["content"] for m in classifier])
        self.assertEqual(classifier[-1]["content"], "Yeah but now I want to send another email to remind him.")

        run = store.get(conversation_id).runs[-1]
        [action] = run.actions
        self.assertEqual((run.intent, action.status, action.approval.decision, action.approval.resend),
                         (Intent.ACTION, ActionStatus.COMPLETED, "approved", True))
        self.assertEqual((action.result["email_kind"], action.result["resend"]), ("reminder", True))

    async def test_reprocessing_the_notes_never_offers_a_resend_even_if_the_agent_proposes_one(self):
        await self.meeting_with_casey_emailed()
        conversation_id = store.create().conversation_id          # same notes, pasted again in a new chat
        self.llm.agent += [calls(("send_email_with_confirmation", send_args(email_kind="reminder"))),
                           fake_completion(None, finish_reason="stop")]
        events = await asyncio.wait_for(self.send(conversation_id, NOTES), timeout=5)

        self.assertNotIn("confirm_email", [e["type"] for e in events])
        [result] = [e["result"] for e in events if e["type"] == "tool_result"]
        self.assertEqual((result["status"], result["reason"]), ("skipped", "already_sent"))
        self.assertEqual((self.gmail_calls(), len(self.ledger())), (1, 1))

    async def test_conversational_requests_resolve_to_one_recipient_and_ask_before_sending(self):
        phrasings = ["Send it again.", "Actually, send him another reminder.", "Email him anyway.",
                     "Can you send another one?", "Send the corrected version.",
                     "Remind him about his deadline.", "Yes, please send another email."]
        conversation_id = await self.meeting_with_casey_emailed()
        for text in phrasings:
            with self.subTest(text=text):
                self.llm.intents.append({"intent": "action", "actions": ["send_email"],
                                         "recipients": ["Casey Martin"], "another_email": True})
                self.llm.agent += [calls(("send_email_with_confirmation", send_args(email_kind="reminder"))),
                                   fake_completion("Cancelled, nothing was sent.", finish_reason="stop")]
                events = await self.send(conversation_id, text, approvals=["C"])
                [preview] = [e for e in events if e["type"] == "confirm_email"]
                self.assertEqual(preview["name"], "Casey Martin")
                self.assertIn("resend", preview)
                offered = {t["function"]["name"] for t in self.llm.of("agent")[-1]["tools"]}
                self.assertEqual(offered & WRITE_TOOLS, {"send_email_with_confirmation"})
        self.assertEqual(self.gmail_calls(), 1)   # only the original email: every resend was cancelled

    async def test_unresolved_or_unknown_recipient_asks_for_clarification(self):
        conversation_id = await self.meeting_with_casey_emailed()
        agent_calls = len(self.llm.of("agent"))
        cases = [
            ({"intent": "action", "actions": ["send_email"], "recipients": [], "another_email": True}, WHICH_RECIPIENT),
            ({"intent": "action", "actions": ["send_email"], "recipients": ["Taylor"]}, "couldn't find Taylor"),
            ({"intent": "unclear", "clarification": "Who should get the reminder: Casey or Jordan?"},
             "Casey or Jordan"),
        ]
        for intent, expected in cases:
            with self.subTest(intent=intent):
                self.llm.intents.append(intent)
                events = await self.send(conversation_id, "send them another one")
                self.assertEqual(events[1]["kind"], "clarification")
                self.assertIn(expected, events[1]["content"])
        self.assertEqual((len(self.llm.of("agent")), self.gmail_calls()), (agent_calls, 1))

    async def test_informational_question_about_a_reminder_never_reaches_a_tool(self):
        conversation_id = await self.meeting_with_casey_emailed()
        self.llm.intents.append({"intent": "question", "recipients": ["Casey Martin"], "another_email": True})
        self.llm.answers.append("Casey was emailed once, on March 3. No reminder was sent.")
        events = await self.send(conversation_id, "Did you already send Casey a reminder?")
        self.assertEqual([e["type"] for e in events], ["session", "assistant_message", "done"])
        offered = {t["function"]["name"] for t in self.llm.of("answer")[-1].get("tools", [])}
        self.assertEqual(offered & WRITE_TOOLS, set())   # read-only tools at most
        self.assertEqual(self.gmail_calls(), 1)

    async def test_answers_get_what_is_needed_to_tell_now_earlier_skipped_cancelled_and_never_apart(self):
        # Casey was emailed in another chat; in this chat the email is skipped, Jordan's is cancelled.
        self.write_memory({"sent_emails": [dict(ORIGINAL)]})
        conversation_id = store.create().conversation_id
        self.llm.agent += [
            calls(("send_email_with_confirmation", send_args())),
            calls(("send_email_with_confirmation", send_args(recipient_name="Jordan Lee"))),
            fake_completion(None, finish_reason="stop"),
        ]
        await self.send(conversation_id, NOTES, approvals=["C"])

        state = conversation_state(store.get(conversation_id))
        casey, jordan = state["actions"]
        self.assertEqual(casey["status"], "skipped")
        self.assertIn("Nothing was sent now", casey["reason"])
        self.assertEqual(casey["result"]["previous"]["sent_at"], "2026-03-03T15:00:00+00:00")   # sent earlier
        self.assertEqual((jordan["status"], jordan["approval"]["decision"]), ("cancelled", "cancelled"))
        # The answer prompt tells the model how to read these records, and that missing ones never happened.
        for rule in ("EARLIER messages", "nothing was sent at that time", "never attempted"):
            self.assertIn(rule, ANSWER_PROMPT)


class RecipientRuleTests(OfflineTestCase):
    def test_enforcement_of_email_requests(self):
        known = {"casey martin", "jordan lee"}.__contains__
        is_known = lambda name: known(name.lower())
        follow_up = {"intent": "action", "actions": ["send_email"], "recipients": ["Casey Martin"], "another_email": True}

        decision = enforce(follow_up, True, is_known)
        self.assertEqual((decision.intent, decision.email_recipients, decision.another_email),
                         (Intent.ACTION, frozenset({"Casey Martin"}), True))
        # another_email must be literally true; anything else is a normal (duplicate-protected) request
        self.assertFalse(enforce({**follow_up, "another_email": "yes"}, True, is_known).another_email)
        self.assertEqual(enforce({**follow_up, "recipients": None}, True, is_known).clarification, WHICH_RECIPIENT)
        self.assertEqual(enforce({**follow_up, "recipients": ["Robin"]}, True, is_known).intent, Intent.UNCLEAR)
        # questions never get write tools, whatever else the classifier says
        question = enforce({"intent": "question", "actions": ["send_email"], "recipients": ["Casey Martin"]}, True)
        self.assertEqual(question.tools, READ_ONLY_TOOLS)
