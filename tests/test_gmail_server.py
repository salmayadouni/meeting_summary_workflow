"""Gmail MCP server tool, with the Gmail client replaced by a fake (no email is sent)."""

import base64
import email
import time
import unittest
from unittest.mock import patch

from mcp_servers import gmail_server

from tests.helpers import max_loop_stall

LATENCY = 0.2


class FakeGmail:
    def __init__(self):
        self.sent: list[dict] = []

    def users(self):
        return self

    def messages(self):
        return self

    def send(self, userId, body):
        self.sent.append(body)
        return self

    def execute(self):
        time.sleep(LATENCY)  # blocking HTTP call
        return {"id": "msg-1"}


class GmailServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.gmail = FakeGmail()

        def blocking_service():
            time.sleep(LATENCY)
            return self.gmail

        patcher = patch.object(gmail_server, "_service", blocking_service)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sent_message(self) -> email.message.Message:
        return email.message_from_bytes(base64.urlsafe_b64decode(self.gmail.sent[0]["raw"]))

    async def test_send_does_not_block_the_event_loop(self):
        result, stall = await max_loop_stall(gmail_server.send_email("a@example.com", "Subj", "Body"))
        self.assertLess(stall, LATENCY / 2, f"event loop blocked for {stall:.2f}s")
        self.assertEqual(result, {"message_id": "msg-1", "status": "sent", "to": "a@example.com", "has_ics": False})

    async def test_ics_is_attached_as_calendar_invite(self):
        await gmail_server.send_email("a@example.com", "Subj", "Body", ics_content="BEGIN:VCALENDAR\r\nEND:VCALENDAR")

        message = self.sent_message()
        self.assertEqual(message["to"], "a@example.com")
        parts = [p for p in message.walk() if not p.is_multipart()]
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/calendar"])
        self.assertIn('filename="invite.ics"', parts[1]["Content-Disposition"])
        self.assertIn("method=REQUEST", parts[1]["Content-Type"])


if __name__ == "__main__":
    unittest.main()
