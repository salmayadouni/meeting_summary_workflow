"""
Local integration test over the real MCP protocol.

The real MCP client (src.integrations.mcp_client) talks streamable HTTP to the
real Calendar MCP server running in-process on a free localhost port. Only the
Google client inside the server is faked: no Google API call is made.
"""

import asyncio
import socket
import unittest
from unittest.mock import patch

import httpx
import uvicorn

from mcp_servers import calendar_server
from src import config
from src.services import calendar_service

from tests.helpers import OfflineTestCase
from tests.test_calendar_server import FakeCalendarService, FakeEvents


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class CalendarMcpTransportTests(OfflineTestCase):
    """One test on purpose: a FastMCP server's session manager can only be started once per process."""

    mock_mcp = False

    async def start_server(self) -> None:
        port = free_port()
        self.url = f"http://127.0.0.1:{port}/mcp"
        self._start(patch.object(config, "CALENDAR_MCP_URL", self.url))
        server = uvicorn.Server(uvicorn.Config(
            calendar_server.mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="error",
        ))
        serve_task = asyncio.create_task(server.serve())

        async def stop() -> None:
            server.should_exit = True
            await asyncio.wait_for(serve_task, timeout=5)

        self.addAsyncCleanup(stop)
        for _ in range(250):  # up to 5 s
            if server.started:
                return
            if serve_task.done():
                break
            await asyncio.sleep(0.02)
        self.fail("local MCP server did not start")

    async def test_mcp_client_and_calendar_server_round_trips(self):
        events = FakeEvents(existing=[{"id": "e1", "summary": "Weekly Check-in"}])
        self._start(patch.object(calendar_server, "_service", lambda: FakeCalendarService(events)))
        self._start(patch.object(calendar_server, "MEET_LINK_DELAY_SECONDS", 0))
        await self.start_server()

        with self.subTest("create_calendar_event"):
            result = await calendar_service.create_event("Team Sync", "2026-05-11", "10:00", "Zoom", ["Alice"])
            self.assertEqual(result["status"], "created")
            self.assertEqual(result["meet_link"], "https://meet.google.com/abc-defg-hij")
            self.assertEqual(events.calls[0][1]["body"]["attendees"], [{"email": "alice@example.com"}])

        with self.subTest("delete_calendar_event returns a list"):
            result = await calendar_service.delete_event("Weekly Check-in")
            self.assertEqual(result[0]["status"], "deleted")

        with self.subTest("a tool error is raised by the client"):
            # Regression: the RuntimeError used to arrive wrapped in an ExceptionGroup.
            with self.assertRaisesRegex(RuntimeError, "MCP tool 'create_calendar_event' returned error: .*not-a-date"):
                await calendar_service.create_event("Bad", "not-a-date", "10:00", "Room", [])

        with self.subTest("DNS-rebinding protection: a foreign Host header is refused"):
            # A web page on evil.example that rebinds its name to 127.0.0.1 would send this Host.
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    self.url, headers={"Host": "evil.example:80", "Content-Type": "application/json",
                                       "Accept": "application/json, text/event-stream"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                )
            self.assertEqual(response.status_code, 421)


if __name__ == "__main__":
    unittest.main()
