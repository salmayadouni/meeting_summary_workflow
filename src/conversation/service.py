"""
One run of a conversation: route the user's message, execute it, record it.

    message → intent (code-enforced) → new meeting | answer | follow-up action | clarification
            → assistant messages + execution records saved on the conversation
            → SSE events to the browser, always ending with "done"

Separation of concerns:
  ConversationStore  conversation state and history (persistent)
  RunRecorder        execution records of this run
  UISession          transport: SSE queue + pending email approval (this stream only)
  MeetingAgent       LLM orchestration and tools
"""

import asyncio
import logging

import openai

from src.agent.meeting_agent import AGENT_MODEL, AgentBudgetExceeded, MeetingAgent
from src.clock import date_context
from src.config import OPENAI_API_KEY
from src.conversation.context import history_messages, state_json
from src.conversation.intent import Decision, classify, new_meeting
from src.conversation.models import ChatMessage, Conversation, Intent, Run, RunStatus
from src.conversation.prompts import ACTION_PROMPT, ANSWER_PROMPT
from src.conversation.recorder import RunRecorder
from src.conversation.store import ConversationStore, store as default_store
from src.session import get_session

logger = logging.getLogger(__name__)

INTERRUPTED_MESSAGE = "The run was interrupted (the page was closed, or nothing happened for too long)."


class ConversationRunner:
    def __init__(
        self,
        conversation: Conversation,
        run: Run,
        session_id: str | None,
        store: ConversationStore = default_store,
        force_intent: str | None = None,
    ):
        self.conversation = conversation
        self.run_record = run
        self.session_id = session_id
        self.store = store
        self.force_intent = force_intent
        self.client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
        self.recorder = RunRecorder(run, save=lambda: store.save(conversation))

    async def emit(self, event: dict) -> None:
        session = get_session(self.session_id)
        if session:
            await session.sse_queue.put(event)

    async def say(self, content: str, kind: str) -> None:
        """A conversational reply: stored in the history and shown as a chat message."""
        self.store.add_message(self.conversation, ChatMessage(
            role="assistant", content=content, kind=kind, run_id=self.run_record.run_id))
        await self.emit({"type": "assistant_message", "kind": kind, "content": content})

    async def run(self, text: str) -> None:
        """Always ends the run (completed / failed / interrupted) and emits "done" unless cancelled."""
        try:
            decision = (new_meeting("api") if self.force_intent == Intent.NEW_MEETING
                        else await classify(self.client, text, self.conversation))
            self.run_record.intent = decision.intent
            self.store.save(self.conversation)
            await self._dispatch(decision, text)

        except asyncio.CancelledError:
            self.store.end_run(self.conversation, self.run_record, RunStatus.INTERRUPTED, INTERRUPTED_MESSAGE)
            raise

        except Exception as exc:
            if isinstance(exc, AgentBudgetExceeded):
                logger.warning("Agent budget exceeded: %s", exc)
                event = {"type": "error", "code": "max_iterations", "content": str(exc)}
            else:
                logger.exception("Run failed")
                event = {"type": "error", "content": str(exc)}
            self.store.add_message(self.conversation, ChatMessage(
                role="assistant", content=str(exc), kind="error", run_id=self.run_record.run_id))
            self.store.end_run(self.conversation, self.run_record, RunStatus.FAILED, str(exc))
            await self.emit(event)
            await self.emit({"type": "done"})

        else:
            self.store.end_run(self.conversation, self.run_record, RunStatus.COMPLETED)
            await self.emit({"type": "done"})

    async def _dispatch(self, decision: Decision, text: str) -> None:
        if decision.intent == Intent.NEW_MEETING:
            await self._process_meeting(text, decision)
        elif decision.intent == Intent.QUESTION:
            await self._answer(text)
        elif decision.intent == Intent.ACTION:
            await self._act(text, decision)
        else:
            await self.say(decision.clarification, kind="clarification")

    def _agent(self, decision: Decision) -> MeetingAgent:
        return MeetingAgent(session_id=self.session_id, recorder=self.recorder, allowed_tools=decision.tools)

    async def _process_meeting(self, notes: str, decision: Decision) -> None:
        agent = self._agent(decision)
        try:
            await agent.process_meeting(notes)
        finally:   # keep the summaries shown so far, even if the run fails later
            for summary in agent.results:
                self.store.add_message(self.conversation, ChatMessage(
                    role="assistant", content=summary, kind="summary", run_id=self.run_record.run_id))

    async def _answer(self, question: str) -> None:
        """Informational question: one LLM call WITHOUT tools, so no external action is possible."""
        system = ANSWER_PROMPT.format(date_context=date_context(), state=state_json(self.conversation))
        response = await self.client.chat.completions.create(
            model=AGENT_MODEL,
            messages=[{"role": "system", "content": system},
                      *history_messages(self.conversation, self.run_record.run_id),
                      {"role": "user", "content": question}],
        )
        answer = (response.choices[0].message.content or "").strip() or "I don't have an answer to that."
        await self.say(answer, kind="answer")

    async def _act(self, request: str, decision: Decision) -> None:
        system = ACTION_PROMPT.format(date_context=date_context(), state=state_json(self.conversation))
        agent = self._agent(decision)
        reply = await agent.perform_actions(
            system, history_messages(self.conversation, self.run_record.run_id), request)
        await self.say((reply or "Done.").strip(), kind="answer")
