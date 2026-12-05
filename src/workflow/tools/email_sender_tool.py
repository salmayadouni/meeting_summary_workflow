"""
Workflow node: human-in-the-loop review of each composed email
(Send / Revise / Cancel), sending through the Gmail MCP server and
recording sent emails in memory to avoid duplicates.
"""

import json
import logging
from typing import AsyncGenerator

import openai
from openinference.semconv.trace import OpenInferenceSpanKindValues

from grafi.common.models.invoke_context import InvokeContext
from grafi.common.models.message import Message, Messages
from grafi.tools.tool import Tool

from src.config import OPENAI_API_KEY
from src.services import email_service
from src.services.contacts import AMBIGUOUS, load_contacts, resolve_contact
from src.services.memory import load_memory, memory_transaction
from src.session import ask_email_confirmation
from src.workflow.tools.memory_tool import MemoryTool


logger = logging.getLogger(__name__)


class EmailSenderTool(Tool):
    oi_span_type: OpenInferenceSpanKindValues = OpenInferenceSpanKindValues.TOOL

    model: str = "gpt-4o"
    default_subject: str = "Meeting Summary"

    def openai_client(self) -> openai.OpenAI:
        return openai.OpenAI(api_key=OPENAI_API_KEY)

    def pipeline_context(self, data: dict) -> dict:
        """
        The run's extracted data and calendar results, forwarded by EmailComposerNode
        in this node's input message. (They used to be read from a shared temp file,
        so two concurrent runs could read each other's data.)
        """
        extracted_data = data.get("extracted_data") or {}
        if isinstance(extracted_data, str):
            try:
                extracted_data = json.loads(extracted_data)
            except json.JSONDecodeError:
                extracted_data = {}

        return {
            "extracted_data":    extracted_data if isinstance(extracted_data, dict) else {},
            "calendar_result":   data.get("calendar_result") or {},
            "next_meeting_link": data.get("next_meeting_link"),
        }

    def parse_input(self, input_data: Messages) -> dict:
        raw = input_data[0].content.strip()

        if raw.startswith("```json"):
            raw = raw.removeprefix("```json").removesuffix("```").strip()
        elif raw.startswith("```"):
            raw = raw.removeprefix("```").removesuffix("```").strip()

        return json.loads(raw)

    def revise_email(
        self,
        original_body: str,
        feedback: str,
        name: str,
        recipient_type: str,
    ) -> str:
        prompt = f"""
You wrote this email for {name} ({recipient_type}):

{original_body}

The user gave this feedback:
{feedback}

Rewrite the email while keeping the same purpose.
Use plain text only.
Do not use markdown.
Do not use bullet points.
Keep it under 150 words.
End with: Best regards, Binome

Return only the email body.
""".strip()

        response = self.openai_client().chat.completions.create(
            model=self.model,
            messages=[
                {"role": "user", "content": prompt},
            ],
            max_tokens=400,
        )

        return response.choices[0].message.content.strip()

    async def review_email(
        self,
        name: str,
        address: str,
        recipient_type: str,
        subject: str,
        body: str,
        session_id: str | None = None,
    ) -> dict:
        current_body = body

        while True:
            choice, feedback = await ask_email_confirmation(
                session_id, name, recipient_type, subject, current_body
            )

            if choice == "Y":
                await email_service.send_email(address, subject, current_body)
                return {"name": name, "email": address, "type": recipient_type, "status": "sent"}

            if choice == "N":
                if not feedback:
                    continue
                current_body = self.revise_email(current_body, feedback, name, recipient_type)
                continue

            if choice == "C":
                return {"name": name, "email": address, "status": "cancelled_by_user"}

    async def process_email(
        self,
        contacts: dict,
        subject: str,
        email_data: dict,
        memory_tool: MemoryTool,
        memory: dict,
        meeting_date: str,
        meeting_title: str = "",
        session_id: str | None = None,
    ) -> tuple[str, dict]:
        name = email_data.get("recipient_name") or ""
        body = email_data.get("body") or ""
        recipient_type = email_data.get("recipient_type") or "attendee"
        contact = resolve_contact(name, contacts)
        address = contact.email if contact.found else None

        if memory_tool.email_already_sent(memory, name, meeting_title, meeting_date):
            return "skipped", {
                "name": name,
                "status": "already_sent",
            }

        if not address:
            logger.warning("Contact not resolved for recipient: %s (%s)", name, contact.status)

            return "failed", {
                "name": name,
                "reason": contact.explanation() if contact.status == AMBIGUOUS else "not in contacts file",
            }

        try:
            result = await self.review_email(
                name,
                address,
                recipient_type,
                subject,
                body,
                session_id=session_id,
            )

            if result.get("status") == "sent":
                # Update this run's copy (later recipients) and the file, re-read first so
                # that writes made by other runs during the review are not overwritten.
                memory_tool.record_sent_email(memory, name, meeting_title, meeting_date)
                with memory_transaction() as current:
                    memory_tool.record_sent_email(current, name, meeting_title, meeting_date)

                return "sent", result

            return "failed", result

        except Exception as exc:
            logger.exception("Could not send email to %s", name)

            return "failed", {
                "name": name,
                "email": address,
                "status": "failed",
                "error": str(exc),
            }

    def build_response(
        self,
        pipeline_data: dict,
        sent: list[dict],
        failed: list[dict],
        skipped: list[dict],
    ) -> dict:
        return {
            "extracted_data": pipeline_data.get("extracted_data", {}),
            "calendar_result": pipeline_data.get("calendar_result", {}),
            "next_meeting_link": pipeline_data.get("next_meeting_link"),
            "email_result": {
                "success": True,
                "sent": sent,
                "failed": failed,
                "skipped": skipped,
            },
        }

    async def invoke(
        self,
        invoke_context: InvokeContext,
        input_data: Messages,
    ) -> AsyncGenerator[Messages, None]:

        try:
            data = self.parse_input(input_data)
        except json.JSONDecodeError:
            response = {
                "email_result": {
                    "success": False,
                    "sent": [],
                    "failed": [],
                    "skipped": [],
                    "error": "Invalid JSON",
                }
            }

            yield [Message(role="assistant", content=json.dumps(response))]
            return

        pipeline_data = self.pipeline_context(data)
        extracted_data = pipeline_data.get("extracted_data") or {}
        meeting_date  = extracted_data.get("meeting_date")  or ""
        meeting_title = extracted_data.get("meeting_title") or ""

        # Use conversation_id as the UI session key (for email confirmation modal)
        session_id: str | None = getattr(invoke_context, "conversation_id", None)

        memory_tool = MemoryTool(name="MemoryToolRef")
        memory = load_memory()

        contacts = load_contacts()

        subject = data.get("subject") or self.default_subject
        emails = data.get("emails") or []

        sent = []
        failed = []
        skipped = []

        for email_data in emails:
            status, result = await self.process_email(
                contacts,
                subject,
                email_data,
                memory_tool,
                memory,
                meeting_date,
                meeting_title,
                session_id=session_id,
            )

            if status == "sent":
                sent.append(result)
            elif status == "skipped":
                skipped.append(result)
            else:
                failed.append(result)

        response = self.build_response(
            pipeline_data,
            sent,
            failed,
            skipped,
        )

        yield [Message(role="assistant", content=json.dumps(response))]