"""
JSON schemas (OpenAI function-calling format) of the tools the agent can call.

Each name must have a matching handler in `MeetingAgent`, and an entry in
TOOL_EFFECTS. The effect is what permissions are based on (conversation.intent,
MeetingAgent._execute), so a new tool cannot be used before it is classified:

    read      only reads local data; no external side effect (allowed for questions)
    write     changes something outside the app: email, calendar (never for questions)
    internal  part of processing meeting notes (the final summary)
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "send_email_with_confirmation",
            "description": (
                "Compose and send a personalised email to a meeting participant. The user will review and "
                "approve it before sending. Duplicates are handled by the tool: if this person was already "
                "emailed about this meeting it returns status 'skipped' without sending, unless the user "
                "explicitly asked for another email (then the user is shown the previous email and must "
                "confirm sending again). Possible statuses: sent, skipped, cancelled_by_user, failed, "
                "unknown_outcome, not_allowed."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "recipient_name":  {"type": "string"},
                    "recipient_type":  {"type": "string", "enum": ["attendee", "absent"]},
                    "subject":         {"type": "string"},
                    "body":            {"type": "string", "description": "Plain text email body, max 150 words, end with 'Best regards, The Binome Team'"},
                    "meeting_title":        {"type": "string"},
                    "meeting_date":         {"type": "string"},
                    "email_kind":           {"type": "string", "enum": ["initial", "reminder", "follow_up", "update", "correction", "resend"],
                                             "description": "Why this email is sent. 'initial' (default) for the meeting summary; "
                                                            "another kind only when the user explicitly asked for another email."},
                    "next_meeting_title":   {"type": "string", "description": "Title of the NEXT meeting to attach as calendar invite (optional)"},
                    "next_meeting_date":    {"type": "string", "description": "Date of the next meeting in YYYY-MM-DD format (optional)"},
                    "next_meeting_time":    {"type": "string", "description": "Time of the next meeting in HH:MM format (optional)"},
                    "next_meeting_location":{"type": "string", "description": "Location of the next meeting (optional)"},
                },
                "required": ["recipient_name", "recipient_type", "subject", "body", "meeting_title", "meeting_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_calendar_event",
            "description": "Create a Google Calendar event and send invitations to all attendees.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title":     {"type": "string"},
                    "date":      {"type": "string", "description": "YYYY-MM-DD"},
                    "time":      {"type": "string", "description": "HH:MM"},
                    "location":  {"type": "string"},
                    "attendees": {"type": "array", "items": {"type": "string"}, "description": "List of attendee names"},
                },
                "required": ["title", "date", "time", "location", "attendees"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_calendar_event",
            "description": "Delete a Google Calendar event by title.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_contacts",
            "description": ("Read-only. List the NAMES of the people in the user's contacts file (no addresses). "
                            "Use it to check who is in the contacts."),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_contact",
            "description": ("Read-only. Look up one person in the contacts file, case-insensitively. Returns "
                            "found (with the address), not_found, or ambiguous (with the matching names)."),
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "format_summary",
            "description": "Return the final formatted meeting summary. Call this as the very last step.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Complete structured meeting summary"},
                },
                "required": ["summary"],
            },
        },
    },
]

READ, WRITE, INTERNAL = "read", "write", "internal"

TOOL_EFFECTS: dict[str, str] = {
    "send_email_with_confirmation": WRITE,
    "create_calendar_event":        WRITE,
    "delete_calendar_event":        WRITE,
    "list_contacts":                READ,
    "lookup_contact":               READ,
    "format_summary":               INTERNAL,
}
READ_ONLY_TOOLS = frozenset(name for name, effect in TOOL_EFFECTS.items() if effect == READ)
WRITE_TOOLS     = frozenset(name for name, effect in TOOL_EFFECTS.items() if effect == WRITE)
