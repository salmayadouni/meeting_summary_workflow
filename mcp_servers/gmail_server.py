"""
mcp_servers/gmail_server.py
Gmail MCP Server — exposes send_email tool via MCP protocol.

Run from the project root with:
    uv run python mcp_servers/gmail_server.py
"""

import asyncio
import base64
import os
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from mcp.server.fastmcp import FastMCP

# Allow `python mcp_servers/gmail_server.py` to import the `src` package.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from googleapiclient.discovery import build  # noqa: E402

from src.config import GMAIL_MCP_PORT, MCP_HOST, MCP_PATH  # noqa: E402
from src.integrations.google_auth import get_google_credentials  # noqa: E402

# Passing a loopback host here (not later via mcp.settings) also makes FastMCP
# enable its DNS-rebinding protection: only Host/Origin headers naming
# 127.0.0.1 / localhost / [::1] are accepted.
mcp = FastMCP("Gmail MCP Server", host=MCP_HOST, port=GMAIL_MCP_PORT, streamable_http_path=MCP_PATH)


def _service():
    return build("gmail", "v1", credentials=get_google_credentials())


@mcp.tool()
async def send_email(
    to_address: str,
    subject: str,
    body: str,
    ics_content: str = "",
) -> dict:
    """
    Send an email via Gmail. If ics_content is provided it is attached as
    a .ics calendar invite so the recipient can add the event with one click.

    Args:
        to_address:  Recipient email address.
        subject:     Email subject line.
        body:        Plain-text email body.
        ics_content: Optional iCalendar (.ics) file content to attach.
    """
    # Blocking Google client calls run in a worker thread (see calendar_server.py).
    service = await asyncio.to_thread(_service)

    message = MIMEMultipart("mixed")
    message["to"]      = to_address
    message["subject"] = subject
    message.attach(MIMEText(body, "plain"))

    # Attach the .ics calendar invite if provided
    if ics_content.strip():
        ics_part = MIMEText(ics_content, "calendar", "utf-8")
        ics_part.add_header("Content-Disposition", 'attachment; filename="invite.ics"')
        ics_part.replace_header("Content-Type", 'text/calendar; method=REQUEST; charset="utf-8"')
        message.attach(ics_part)

    raw    = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = await asyncio.to_thread(service.users().messages().send(
        userId="me",
        body={"raw": raw},
    ).execute)

    return {
        "message_id":    result.get("id"),
        "status":        "sent",
        "to":            to_address,
        "has_ics":       bool(ics_content.strip()),
    }


if __name__ == "__main__":
    print(f"Starting Gmail MCP Server on http://{mcp.settings.host}:{mcp.settings.port}{mcp.settings.streamable_http_path}")
    mcp.run(transport="streamable-http")