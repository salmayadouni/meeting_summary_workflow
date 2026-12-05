"""
MCP servers listen on the loopback interface only, and the client still reaches them.

These servers act with the user's Google credentials and have no authentication,
so they must not be reachable from the network (regression: both bound to 0.0.0.0).
"""

import ipaddress
import unittest
from urllib.parse import urlsplit

from mcp_servers import calendar_server, gmail_server
from src import config


class McpBindAddressTests(unittest.TestCase):
    servers = {
        "calendar": (calendar_server.mcp, config.CALENDAR_MCP_PORT, config.CALENDAR_MCP_URL),
        "gmail":    (gmail_server.mcp, config.GMAIL_MCP_PORT, config.GMAIL_MCP_URL),
    }

    def test_regression_servers_bind_to_loopback_only(self):
        for name, (mcp, port, _url) in self.servers.items():
            with self.subTest(name):
                self.assertEqual(mcp.settings.host, "127.0.0.1")
                self.assertTrue(ipaddress.ip_address(mcp.settings.host).is_loopback)
                self.assertEqual(mcp.settings.port, port)

    def test_dns_rebinding_protection_is_enabled(self):
        for name, (mcp, _port, _url) in self.servers.items():
            with self.subTest(name):
                security = mcp.settings.transport_security
                self.assertIsNotNone(security)
                self.assertTrue(security.enable_dns_rebinding_protection)
                self.assertNotIn("*", security.allowed_hosts)

    def test_client_urls_match_where_the_servers_listen(self):
        for name, (mcp, port, url) in self.servers.items():
            with self.subTest(name):
                parts = urlsplit(url)
                self.assertEqual((parts.hostname, parts.port, parts.path),
                                 (mcp.settings.host, port, mcp.settings.streamable_http_path))

    def test_ports_are_distinct(self):
        self.assertNotEqual(config.CALENDAR_MCP_PORT, config.GMAIL_MCP_PORT)


if __name__ == "__main__":
    unittest.main()
