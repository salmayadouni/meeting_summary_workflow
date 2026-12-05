"""
Validation of the arguments the LLM passes to each tool.

The JSON schemas in `tool_schemas.py` tell the model what to send; nothing
guarantees it does. Every tool call is therefore parsed and validated here
*before* its handler runs, so malformed JSON, missing fields, wrong types or
invalid values never reach Gmail or Google Calendar. The model receives a
structured error instead and can correct the call (each retry still counts
against the iteration budget).

Models mirror the JSON schemas (a test keeps the two in sync). Unknown extra
fields are ignored, strings are stripped, and required strings must be non-empty.
"""

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from src.services.email_ledger import EMAIL_KINDS
from src.services.ics import parse_datetime

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True)] | None

MAX_ERRORS_REPORTED = 5


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _iso_date(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ValueError("must be a date in YYYY-MM-DD format") from None
    return value


def _hh_mm(value: str) -> str:
    try:
        datetime.strptime(value, "%H:%M")
    except ValueError:
        raise ValueError("must be a time in HH:MM (24 h) format") from None
    return value


class SendEmailArgs(ToolArgs):
    recipient_name: Text
    recipient_type: Literal["attendee", "absent"]
    subject:        Text
    body:           Text
    meeting_title:  Text
    meeting_date:   Text
    # Why this email is sent. Only a label: whether a second email to the same person
    # about the same meeting may be sent is decided by the ledger, the run's policy and the user.
    email_kind: Literal[EMAIL_KINDS] = "initial"
    next_meeting_title:    OptionalText = None
    next_meeting_date:     OptionalText = None
    next_meeting_time:     OptionalText = None
    next_meeting_location: OptionalText = None

    @field_validator("next_meeting_date")
    @classmethod
    def _next_date(cls, value: str | None) -> str | None:
        if value and parse_datetime(value, "") is None:
            raise ValueError("must be a date such as 2026-05-11")
        return value

    @field_validator("next_meeting_time")
    @classmethod
    def _next_time(cls, value: str | None) -> str | None:
        return _hh_mm(value) if value else value


class CreateCalendarEventArgs(ToolArgs):
    title:     Text
    date:      Text
    time:      Text
    location:  Text
    attendees: list[Text] = Field(default_factory=list)

    @field_validator("date")
    @classmethod
    def _date(cls, value: str) -> str:
        return _iso_date(value)   # the Calendar MCP server only accepts YYYY-MM-DD

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        return _hh_mm(value)


class DeleteCalendarEventArgs(ToolArgs):
    title: Text


class FormatSummaryArgs(ToolArgs):
    summary: Text


class ListContactsArgs(ToolArgs):
    pass


class LookupContactArgs(ToolArgs):
    name: Text


TOOL_ARGS: dict[str, type[ToolArgs]] = {
    "send_email_with_confirmation": SendEmailArgs,
    "create_calendar_event":        CreateCalendarEventArgs,
    "delete_calendar_event":        DeleteCalendarEventArgs,
    "format_summary":               FormatSummaryArgs,
    "list_contacts":                ListContactsArgs,
    "lookup_contact":               LookupContactArgs,
}


class InvalidToolCall(Exception):
    """A tool call that must not be executed. `result` is what the LLM is told."""

    def __init__(self, tool_name: str, status: str, errors: list[str]):
        super().__init__(f"{tool_name}: {status}: {'; '.join(errors)}")
        self.result = {
            "status": status,   # unknown_tool | invalid_arguments
            "tool":   tool_name,
            "errors": errors[:MAX_ERRORS_REPORTED],
            "detail": "No action was taken. Correct the call and try again.",
        }


def parse_arguments(raw: str | None) -> dict:
    """Decode the JSON object the model sent as a tool call's arguments."""
    try:
        args = json.loads(raw or "")
    except json.JSONDecodeError as exc:
        raise ValueError(f"arguments are not valid JSON ({exc.msg} at position {exc.pos})") from None
    if not isinstance(args, dict):
        raise ValueError("arguments must be a JSON object")
    return args


def validate_tool_args(tool_name: str, args: dict) -> dict:
    """Return the validated, normalised arguments, or raise InvalidToolCall."""
    model = TOOL_ARGS.get(tool_name)
    if model is None:
        raise InvalidToolCall(tool_name, "unknown_tool",
                              [f"Unknown tool {tool_name!r}. Available: {', '.join(TOOL_ARGS)}"])
    try:
        return model.model_validate(args).model_dump()
    except ValidationError as exc:
        errors = [
            f"{'.'.join(str(part) for part in error['loc']) or 'arguments'}: {error['msg']}"
            for error in exc.errors()
        ]
        raise InvalidToolCall(tool_name, "invalid_arguments", errors) from None
