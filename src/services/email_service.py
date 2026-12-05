"""Sending email through the Gmail MCP server."""

from src import config
from src.integrations import mcp_client


async def send_email(to_address: str, subject: str, body: str, ics_content: str = "") -> dict:
    """Send a plain-text email, optionally with an .ics calendar invite attached."""
    return await mcp_client.call_mcp(config.GMAIL_MCP_URL, "send_email", {
        "to_address":  to_address,
        "subject":     subject,
        "body":        body,
        "ics_content": ics_content,
    })
