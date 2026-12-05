"""Creating and deleting Google Calendar events through the Calendar MCP server."""

import json

from src import config
from src.integrations import mcp_client


async def create_event(title: str, date: str, time: str, location: str, attendees: list[str]) -> dict:
    """Create an event (date YYYY-MM-DD, time HH:MM) and invite the attendees by name."""
    return await mcp_client.call_mcp(config.CALENDAR_MCP_URL, "create_calendar_event", {
        "title":     title,
        "date":      date,
        "time":      time,
        "location":  location,
        "attendees": json.dumps(attendees),
    })


async def delete_event(title: str) -> list[dict]:
    """Delete upcoming events with this exact title; always returns a list of results."""
    result = await mcp_client.call_mcp(config.CALENDAR_MCP_URL, "delete_calendar_event", {"title": title})
    return result if isinstance(result, list) else [result]
