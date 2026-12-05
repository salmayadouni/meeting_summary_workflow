"""
Fixed architecture: an event-driven Graphite pipeline with a fixed order of steps.

    input_topic → Extractor (LLM) → Memory → Calendar → EmailComposer
                → EmailSender (human review) → Formatter (LLM) → output_topic

Each node subscribes to one topic and publishes its result to the next one.

A new workflow (topics, nodes, tools) is built for every run by
`build_workflow()`. Graphite's topics hold asyncio primitives that bind to the
first event loop that uses them, and `invoke()` resets every topic of the
workflow it runs: shared module-level objects therefore hung when used from a
second event loop, and two concurrent runs on one server reset each other's
topics. Building the graph takes about a millisecond; nothing is shared.
"""
import uuid
from typing import AsyncIterator

from grafi.common.events.topic_events.consume_from_topic_event import ConsumeFromTopicEvent
from grafi.common.events.topic_events.publish_to_topic_event import PublishToTopicEvent
from grafi.common.models.invoke_context import InvokeContext
from grafi.common.models.message import Message
from grafi.nodes.node import Node
from grafi.tools.llms.impl.openai_tool import OpenAITool
from grafi.tools.tool import Tool
from grafi.topics.topic_base import TopicBase
from grafi.topics.topic_impl.input_topic import InputTopic
from grafi.topics.topic_impl.output_topic import OutputTopic
from grafi.topics.topic_impl.topic import Topic
from grafi.workflows.impl.event_driven_workflow import EventDrivenWorkflow

from src.clock import date_context
from src.config import OPENAI_API_KEY
from src.workflow.prompts import EXTRACTOR_PROMPT, FORMATTER_PROMPT
from src.workflow.tools import EmailComposerTool, EmailSenderTool, GoogleCalendarTool, MemoryTool

LLM_MODEL   = "gpt-4o"
INPUT_TOPIC = "input_topic"


def _llm(name: str, system_prompt: str) -> OpenAITool:
    return (
        OpenAITool.builder()
        .name(name)
        .api_key(OPENAI_API_KEY)
        .model(LLM_MODEL)
        .system_message(system_prompt)
        .build()
    )


def _node(name: str, subscribe_to: TopicBase, tool: Tool, publish_to: TopicBase) -> Node:
    return Node.builder().name(name).subscribe(subscribe_to).tool(tool).publish_to(publish_to).build()


def build_workflow() -> EventDrivenWorkflow:
    """A fresh, independent pipeline for one run."""
    # ── Topics (message buses between nodes) ─────────────────────
    input_topic     = InputTopic(name=INPUT_TOPIC)
    extracted_topic = Topic(name="extracted_topic")
    memory_topic    = Topic(name="memory_topic")
    calendar_topic  = Topic(name="calendar_topic")
    composed_topic  = Topic(name="composed_topic")
    email_topic     = Topic(name="email_topic")
    output_topic    = OutputTopic(name="output_topic")

    # ── Nodes ────────────────────────────────────────────────────
    nodes = [
        _node("ExtractorNode", input_topic, _llm("ExtractorLLM", EXTRACTOR_PROMPT), extracted_topic),
        _node("MemoryNode", extracted_topic, MemoryTool(name="MemoryTool"), memory_topic),
        _node("CalendarNode", memory_topic, GoogleCalendarTool(name="GoogleCalendarTool"), calendar_topic),
        _node("EmailComposerNode", calendar_topic, EmailComposerTool(name="EmailComposerTool"), composed_topic),
        _node("EmailSenderNode", composed_topic, EmailSenderTool(name="EmailSenderTool"), email_topic),
        _node("FormatterNode", email_topic, _llm("FormatterLLM", FORMATTER_PROMPT), output_topic),
    ]

    builder = EventDrivenWorkflow.builder().name("MeetingNotesWorkflow")
    for node in nodes:
        builder = builder.node(node)
    return builder.build()


def meeting_notes_event(meeting_notes: str, conversation_id: str | None = None) -> PublishToTopicEvent:
    """
    The input event of one run: the notes, preceded by today's reference dates
    (computed now, for this run) so the extractor can resolve "Friday" or
    "May 6" without guessing the year.

    `conversation_id` identifies the run; the web server sets it to the UI
    session id so EmailSenderTool can show its previews in that browser tab.
    """
    invoke_context = InvokeContext(
        user_id=uuid.uuid4().hex,
        conversation_id=conversation_id or uuid.uuid4().hex,
        invoke_id=uuid.uuid4().hex,
        assistant_request_id=uuid.uuid4().hex,
    )
    return PublishToTopicEvent(
        event_id=uuid.uuid4().hex,
        invoke_context=invoke_context,
        publisher_name="user",
        publisher_type="external",
        topic_name=INPUT_TOPIC,
        data=[Message(role="user", content=f"{date_context()}\n\nMeeting notes:\n{meeting_notes}")],
        consumed_events=[],
    )


async def invoke_pipeline(meeting_notes: str, conversation_id: str | None = None) -> AsyncIterator[ConsumeFromTopicEvent]:
    """Run the pipeline on a freshly built workflow and yield its outputs."""
    workflow = build_workflow()
    # invoke() publishes the event to the input topic itself.
    async for result in workflow.invoke(meeting_notes_event(meeting_notes, conversation_id), is_sequential=False):
        yield result
