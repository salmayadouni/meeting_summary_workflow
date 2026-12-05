"""Calendar-invite (.ics) generation attached to agent emails."""

import unittest
from unittest.mock import patch

from src.services.ics import generate_ics


class GenerateIcsTests(unittest.TestCase):
    def test_iso_date_and_time(self):
        ics = generate_ics("Team Sync", "2026-05-11", "10:00", "Zoom")
        self.assertTrue(ics.startswith("BEGIN:VCALENDAR"))
        # 10:00 in Zurich (CEST, UTC+2) written in UTC
        self.assertIn("DTSTART:20260511T080000Z", ics)
        self.assertIn("DTEND:20260511T090000Z", ics)  # one-hour event
        self.assertIn("SUMMARY:Team Sync", ics)
        self.assertIn("LOCATION:Zoom", ics)
        self.assertTrue(ics.endswith("END:VCALENDAR"))

    def test_written_date_with_ordinal_suffix(self):
        ics = generate_ics("Demo", "May 21st, 2026", "14:30", "Room A")
        self.assertIn("DTSTART:20260521T123000Z", ics)

    def test_date_without_valid_time_falls_back_to_midnight(self):
        ics = generate_ics("Demo", "2026-05-21", "not-a-time", "TBD")
        self.assertIn("DTSTART:20260520T220000Z", ics)   # local midnight

    def test_unparseable_date_returns_empty_string(self):
        self.assertEqual(generate_ics("Demo", "next Tuesday", "10:00", "TBD"), "")

    def test_regression_invite_time_is_anchored_to_the_app_timezone(self):
        """Regression: DTSTART had no timezone ("floating"), so a 10:00 Zurich meeting
        appeared at 10:00 in each recipient's own timezone."""
        winter = generate_ics("Demo", "2026-12-07", "10:00", "Zoom")
        self.assertIn("DTSTART:20261207T090000Z", winter)   # CET, UTC+1
        with patch("src.config.APP_TIMEZONE", "America/New_York"):
            self.assertIn("DTSTART:20261207T150000Z", generate_ics("Demo", "2026-12-07", "10:00", "Zoom"))


if __name__ == "__main__":
    unittest.main()
