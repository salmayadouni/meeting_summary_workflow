"""
mcp_servers/calendar_server.py
Google Calendar MCP Server — exposes create/delete event tools via MCP protocol.

Run from the project root with:
    uv run python mcp_servers/calendar_server.py
"""

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from mcp.server.fastmcp import FastMCP

# Allow `python mcp_servers/calendar_server.py` to import the `src` package.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from googleapiclient.discovery import build  # noqa: E402

from src.config import APP_TIMEZONE, CALENDAR_MCP_PORT, MCP_HOST, MCP_PATH  # noqa: E402
from src.integrations.google_auth import get_google_credentials  # noqa: E402
from src.services.contacts import load_contacts, resolve_contact  # noqa: E402

# Passing a loopback host here (not later via mcp.settings) also makes FastMCP
# enable its DNS-rebinding protection: only Host/Origin headers naming
# 127.0.0.1 / localhost / [::1] are accepted.
mcp = FastMCP("Google Calendar MCP Server", host=MCP_HOST, port=CALENDAR_MCP_PORT, streamable_http_path=MCP_PATH)

CALENDAR_ID    = "primary"
TIMEZONE       = APP_TIMEZONE   # events are created in local time of this zone
DURATION_HOURS = 1
MEET_LINK_DELAY_SECONDS = 1  # Google generates the Meet link asynchronously after insert


# ── helpers ────────────────────────────────────────────────────────────

def _service():
    return build("calendar", "v3", credentials=get_google_credentials())


def _resolve_emails(names: list, contacts: dict) -> list[dict]:
    """
    Convert a list of names into Google Calendar attendee dicts. Names are resolved like
    everywhere else (case- and whitespace-insensitive); a name that is missing or matches
    several contacts is left out rather than guessed.
    """
    result, seen = [], set()
    for name in names:
        if "@" in name:
            email = name
        else:
            contact = resolve_contact(name, contacts)
            email = contact.email if contact.found else ""
        if email and email not in seen:
            result.append({"email": email.strip()})
            seen.add(email)
    return result


def _wants_meet_link(location: str) -> bool:
    return (location or "").strip().lower() in {"zoom", "google meet", "meet", "online"}


# ── tools ──────────────────────────────────────────────────────────────
# The Google client is synchronous (OAuth refresh, HTTP requests). FastMCP runs
# tools on its event loop, so every blocking call goes through asyncio.to_thread
# to keep the server responsive to other requests meanwhile.

@mcp.tool()
async def create_calendar_event(
    title: str,
    date: str,
    time: str,
    location: str,
    attendees: str,
) -> dict:
    """
    Create a Google Calendar event and send invitations to all attendees.

    Args:
        title:     Event title.
        date:      Date in YYYY-MM-DD format.
        time:      Start time in HH:MM format.
        location:  Location string (e.g. "Zoom", "Office").
        attendees: JSON array of attendee names, e.g. '["Robin", "Casey"]'.

    Returns a dict with status, Google Calendar link, and Meet link (if any).
    """
    service  = await asyncio.to_thread(_service)
    contacts = load_contacts()

    names         = json.loads(attendees) if attendees else []
    attendee_list = _resolve_emails(names, contacts)

    start_dt = datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M")
    end_dt   = start_dt + timedelta(hours=DURATION_HOURS)

    payload: dict = {
        "summary":  title,
        "location": location or "TBD",
        "start":    {"dateTime": start_dt.isoformat(), "timeZone": TIMEZONE},
        "end":      {"dateTime": end_dt.isoformat(),   "timeZone": TIMEZONE},
        "attendees": attendee_list,
    }

    if _wants_meet_link(location):
        payload["conferenceData"] = {
            "createRequest": {
                "requestId":           uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }

    result = await asyncio.to_thread(service.events().insert(
        calendarId=CALENDAR_ID,
        body=payload,
        conferenceDataVersion=1,
        sendUpdates="all",
    ).execute)

    if _wants_meet_link(location):
        await asyncio.sleep(MEET_LINK_DELAY_SECONDS)
        result = await asyncio.to_thread(service.events().get(
            calendarId=CALENDAR_ID,
            eventId=result["id"],
        ).execute)

    meet_link = next(
        (
            e["uri"]
            for e in result.get("conferenceData", {}).get("entryPoints", [])
            if e.get("entryPointType") == "video"
        ),
        None,
    )

    return {
        "title":     title,
        "date":      date,
        "time":      time,
        "location":  location,
        "status":    "created",
        "link":      result.get("htmlLink"),
        "meet_link": meet_link,
    }


@mcp.tool()
async def delete_calendar_event(title: str) -> list:
    """
    Delete all upcoming Google Calendar events whose title matches exactly.

    Args:
        title: The event title to search for and delete.

    Returns a list of deleted events or [{"title": ..., "status": "not_found"}].
    """
    service = await asyncio.to_thread(_service)
    now     = datetime.now(timezone.utc).isoformat()

    response = await asyncio.to_thread(service.events().list(
        calendarId=CALENDAR_ID,
        timeMin=now,
        maxResults=100,
        singleEvents=True,
        orderBy="startTime",
        q=title,
    ).execute)

    matches = [
        e for e in response.get("items", [])
        if e.get("summary", "").strip().lower() == title.strip().lower()
    ]

    if not matches:
        return [{"title": title, "status": "not_found"}]

    deleted = []
    for event in matches:
        await asyncio.to_thread(service.events().delete(
            calendarId=CALENDAR_ID,
            eventId=event["id"],
        ).execute)
        deleted.append({
            "title":  event.get("summary"),
            "was_at": event.get("start", {}).get("dateTime"),
            "status": "deleted",
        })

    return deleted


# ── entrypoint ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    print(f"Starting Google Calendar MCP Server on http://{mcp.settings.host}:{mcp.settings.port}{mcp.settings.streamable_http_path}")
    mcp.run(transport="streamable-http")