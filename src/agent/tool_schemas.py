"""
JSON schemas (OpenAI function-calling format) of the tools the agent can call.

Each name must have a matching handler in `MeetingAgent`.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "check_email_sent",
            "description": "Check if an email was already sent to a person for this specific meeting. Always call this before send_email_with_confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name":          {"type": "string", "description": "Full name of the person"},
                    "meeting_title": {"type": "string", "description": "Title of the meeting"},
                    "meeting_date":  {"type": "string", "description": "Date of the meeting (YYYY-MM-DD or as written)"},
                },
                "required": ["name", "meeting_title", "meeting_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email_with_confirmation",
            "description": "Compose and send a personalised email to a meeting participant. The user will review and approve it before sending.",
            "parameters": {
                "type": "object",
                "properties": {
                    "recipient_name":  {"type": "string"},
                    "recipient_type":  {"type": "string", "enum": ["attendee", "absent"]},
                    "subject":         {"type": "string"},
                    "body":            {"type": "string", "description": "Plain text email body, max 150 words, end with 'Best regards, The Binome Team'"},
                    "meeting_title":        {"type": "string"},
                    "meeting_date":         {"type": "string"},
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
            "name": "record_email_sent",
            "description": "Record that an email was successfully sent. Call this after every successful send.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name":           {"type": "string"},
                    "meeting_title":  {"type": "string"},
                    "meeting_date":   {"type": "string"},
                    "attendees":      {"type": "array", "items": {"type": "string"}},
                    "absent_people":  {"type": "array", "items": {"type": "string"}},
                    "decisions":      {"type": "array", "items": {"type": "string"}},
                    "action_items":   {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "meeting_title", "meeting_date"],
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
