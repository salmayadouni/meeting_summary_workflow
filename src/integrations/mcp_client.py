"""
mcp_client.py — Thin async helper for calling tools on a FastMCP server.

Usage:
    from src.integrations.mcp_client import call_mcp

    result = await call_mcp("http://127.0.0.1:8082/mcp", "create_calendar_event", {
        "title": "Sprint Review",
        "date":  "2026-05-12",
        ...
    })
"""

import json
import logging

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

logger = logging.getLogger(__name__)


class McpToolError(RuntimeError):
    """
    The MCP server ran the tool and reported that it failed.

    Distinct from transport errors (connection lost, timeout...): here the server
    answered, so the caller knows the outcome. For send_email it means the email
    was not sent.
    """


async def call_mcp(server_url: str, tool_name: str, arguments: dict) -> dict | list:
    """
    Connect to an MCP server, call one tool, and return the parsed result.

    Args:
        server_url: Full URL of the MCP server, e.g. "http://127.0.0.1:8082/mcp".
        tool_name:  Name of the tool to call.
        arguments:  Dict of arguments to pass to the tool.

    Returns:
        Parsed JSON result from the tool (dict or list).

    Raises:
        McpToolError (a RuntimeError) if the tool reports an error. Transport
        problems (server down, connection lost, timeout) raise other exceptions.
    """
    async with streamablehttp_client(server_url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()

            logger.debug("MCP call → %s::%s(%s)", server_url, tool_name, arguments)
            result = await session.call_tool(tool_name, arguments)

    # Raise only after the client's task groups have closed: an exception raised
    # inside them would reach the caller wrapped in an ExceptionGroup.
    if result.isError:
        error_text = result.content[0].text if result.content else "unknown error"
        raise McpToolError(f"MCP tool '{tool_name}' returned error: {error_text}")

    if not result.content:
        return {}

    raw = result.content[0].text
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {"raw": raw}
