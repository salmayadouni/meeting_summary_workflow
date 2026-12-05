"""
Fixed architecture: an event-driven Graphite pipeline with a fixed order of steps.

    input_topic → Extractor (LLM) → Memory → Calendar → EmailComposer
                → EmailSender (human review) → Formatter (LLM) → output_topic

Each node subscribes to one topic and publishes its result to the next one.

Note: the topics and workflow below are module-level objects. They can be
invoked many times, but only from one asyncio event loop (see README).
"""

import uuid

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

LLM_MODEL = "gpt-4o"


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


# ── Topics (message buses between nodes) ─────────────────────
input_topic     = InputTopic(name="input_topic")
extracted_topic = Topic(name="extracted_topic")
memory_topic    = Topic(name="memory_topic")
calendar_topic  = Topic(name="calendar_topic")
composed_topic  = Topic(name="composed_topic")
email_topic     = Topic(name="email_topic")
output_topic    = OutputTopic(name="output_topic")

# ── Nodes ────────────────────────────────────────────────────
extractor_node      = _node("ExtractorNode", input_topic, _llm("ExtractorLLM", EXTRACTOR_PROMPT), extracted_topic)
memory_node         = _node("MemoryNode", extracted_topic, MemoryTool(name="MemoryTool"), memory_topic)
calendar_node       = _node("CalendarNode", memory_topic, GoogleCalendarTool(name="GoogleCalendarTool"), calendar_topic)
email_composer_node = _node("EmailComposerNode", calendar_topic, EmailComposerTool(name="EmailComposerTool"), composed_topic)
email_sender_node   = _node("EmailSenderNode", composed_topic, EmailSenderTool(name="EmailSenderTool"), email_topic)
formatter_node      = _node("FormatterNode", email_topic, _llm("FormatterLLM", FORMATTER_PROMPT), output_topic)

workflow = (
    EventDrivenWorkflow.builder()
    .name("MeetingNotesWorkflow")
    .node(extractor_node)
    .node(memory_node)
    .node(calendar_node)
    .node(email_composer_node)
    .node(email_sender_node)
    .node(formatter_node)
    .build()
)


async def publish_meeting_notes(meeting_notes: str, conversation_id: str | None = None) -> PublishToTopicEvent:
    """
    Publish the notes to the input topic and return the event to pass to `workflow.invoke`.

    The notes are preceded by today's reference dates (computed now, for this
    run) so the extractor can resolve "Friday" or "May 6" without guessing the year.

    `conversation_id` identifies the run; the web server sets it to the UI
    session id so EmailSenderTool can show its previews in that browser tab.
    """
    invoke_context = InvokeContext(
        user_id=uuid.uuid4().hex,
        conversation_id=conversation_id or uuid.uuid4().hex,
        invoke_id=uuid.uuid4().hex,
        assistant_request_id=uuid.uuid4().hex,
    )
    input_event = PublishToTopicEvent(
        event_id=uuid.uuid4().hex,
        invoke_context=invoke_context,
        publisher_name="user",
        publisher_type="external",
        topic_name=input_topic.name,
        data=[Message(role="user", content=f"{date_context()}\n\nMeeting notes:\n{meeting_notes}")],
        consumed_events=[],
    )
    return await input_topic.publish_data(input_event)
