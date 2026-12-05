"""
Fixed architecture: an event-driven Graphite pipeline with a fixed order of steps.

    input_topic → Extractor (LLM) → Memory → Calendar → EmailComposer
                → EmailSender (human review) → Formatter (LLM) → output_topic

Each node subscribes to one topic and publishes its result to the next one.
"""

from grafi.nodes.node import Node
from grafi.tools.llms.impl.openai_tool import OpenAITool
from grafi.tools.tool import Tool
from grafi.topics.topic_base import TopicBase
from grafi.topics.topic_impl.input_topic import InputTopic
from grafi.topics.topic_impl.output_topic import OutputTopic
from grafi.topics.topic_impl.topic import Topic
from grafi.workflows.impl.event_driven_workflow import EventDrivenWorkflow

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
