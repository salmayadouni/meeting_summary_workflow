"""
Calendar MCP server tools, with the Google Calendar client replaced by a fake.

The fake simulates network latency with time.sleep, so the tests can check
that the server's event loop keeps running while Google is being called.
"""

import time
import unittest
from unittest.mock import patch

from mcp_servers import calendar_server

from tests.helpers import OfflineTestCase, max_loop_stall

LATENCY = 0.2  # simulated duration of each blocking Google call (seconds)


class FakeRequest:
    def __init__(self, result: dict):
        self.result = result

    def execute(self) -> dict:
        time.sleep(LATENCY)  # blocking, like googleapiclient over httplib2
        return self.result


class FakeEvents:
    def __init__(self, existing: list[dict] | None = None):
        self.existing = existing or []
        self.calls: list[tuple[str, dict]] = []

    def insert(self, **kwargs):
        self.calls.append(("insert", kwargs))
        return FakeRequest({"id": "evt1", "htmlLink": "https://calendar.example/evt1"})

    def get(self, **kwargs):
        self.calls.append(("get", kwargs))
        return FakeRequest({"id": "evt1", "htmlLink": "https://calendar.example/evt1", "conferenceData": {
            "entryPoints": [{"entryPointType": "video", "uri": "https://meet.google.com/abc-defg-hij"}],
        }})

    def list(self, **kwargs):
        self.calls.append(("list", kwargs))
        return FakeRequest({"items": self.existing})

    def delete(self, **kwargs):
        self.calls.append(("delete", kwargs))
        return FakeRequest({})


class FakeCalendarService:
    def __init__(self, events: FakeEvents):
        self._events = events

    def events(self) -> FakeEvents:
        return self._events


class CalendarServerTests(OfflineTestCase):
    contacts = {"Alice": "alice@example.com", "Bob": "bob@example.com"}

    def use_fake_google(self, existing: list[dict] | None = None) -> FakeEvents:
        events = FakeEvents(existing)

        def blocking_service():
            time.sleep(LATENCY)  # credential loading/refresh is blocking too
            return FakeCalendarService(events)

        self._start(patch.object(calendar_server, "_service", blocking_service))
        self._start(patch.object(calendar_server, "MEET_LINK_DELAY_SECONDS", 0.1, create=True))
        return events

    async def test_regression_create_event_does_not_block_the_event_loop(self):
        """Regression: time.sleep(1) and synchronous Google calls froze the whole MCP server."""
        self.use_fake_google()

        result, stall = await max_loop_stall(calendar_server.create_calendar_event(
            "Team Sync", "2026-05-11", "10:00", "Zoom", '["Alice", "Bob"]'
        ))

        self.assertLess(stall, LATENCY / 2, f"event loop blocked for {stall:.2f}s")
        self.assertEqual(result["meet_link"], "https://meet.google.com/abc-defg-hij")

    async def test_regression_delete_event_does_not_block_the_event_loop(self):
        self.use_fake_google(existing=[{"id": "e1", "summary": "Weekly Check-in"}])

        _, stall = await max_loop_stall(calendar_server.delete_calendar_event("Weekly Check-in"))

        self.assertLess(stall, LATENCY / 2, f"event loop blocked for {stall:.2f}s")

    async def test_create_event_payload_and_result(self):
        events = self.use_fake_google()

        result = await calendar_server.create_calendar_event(
            "Team Sync", "2026-05-11", "10:00", "Zoom", '["Alice", "carol@example.com", "Unknown"]'
        )

        (_, insert), (_, get) = events.calls
        body = insert["body"]
        self.assertEqual(insert["sendUpdates"], "all")
        self.assertEqual(body["summary"], "Team Sync")
        self.assertEqual(body["start"], {"dateTime": "2026-05-11T10:00:00", "timeZone": "Europe/Zurich"})
        self.assertEqual(body["end"]["dateTime"], "2026-05-11T11:00:00")
        self.assertEqual(body["attendees"], [{"email": "alice@example.com"}, {"email": "carol@example.com"}])
        self.assertIn("conferenceData", body)  # "Zoom" → Google Meet link requested
        self.assertEqual(get["eventId"], "evt1")
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["link"], "https://calendar.example/evt1")

    async def test_physical_location_creates_no_meet_link(self):
        events = self.use_fake_google()

        result = await calendar_server.create_calendar_event("Demo", "2026-05-08", "14:00", "Room A", "[]")

        self.assertEqual([name for name, _ in events.calls], ["insert"])
        self.assertNotIn("conferenceData", events.calls[0][1]["body"])
        self.assertIsNone(result["meet_link"])

    async def test_delete_matches_exact_title_case_insensitively(self):
        events = self.use_fake_google(existing=[
            {"id": "e1", "summary": "weekly check-in", "start": {"dateTime": "2026-05-06T09:00:00"}},
            {"id": "e2", "summary": "Weekly Check-in Prep"},
        ])

        result = await calendar_server.delete_calendar_event("Weekly Check-in")

        self.assertEqual(result, [{"title": "weekly check-in", "was_at": "2026-05-06T09:00:00", "status": "deleted"}])
        self.assertEqual([kw["eventId"] for name, kw in events.calls if name == "delete"], ["e1"])
        list_call = events.calls[0][1]
        self.assertTrue(list_call["timeMin"].endswith(("Z", "+00:00")))  # UTC timestamp

    async def test_delete_unknown_title(self):
        self.use_fake_google(existing=[])
        self.assertEqual(await calendar_server.delete_calendar_event("Nope"), [{"title": "Nope", "status": "not_found"}])


if __name__ == "__main__":
    unittest.main()
